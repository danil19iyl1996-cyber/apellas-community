
import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timezone

import aiohttp
import aiosqlite

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatType
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton, ReplyKeyboardMarkup,
    KeyboardButton, ChatPermissions, ChatJoinRequest,
    ChatMemberUpdated
)


# ============================================================
# НАСТРОЙКИ
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CHAT_ID = int(os.getenv("COMMUNITY_CHAT_ID", "0"))

ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

DB_PATH = os.getenv("DB_PATH", "/data/apelas.db")
if not os.path.isdir("/data"):
    DB_PATH = os.getenv("DB_PATH", "apelas.db")

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = os.getenv(
    "OPENROUTER_MODEL", "openai/gpt-4o-mini"
)
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
YANDEX_MUSIC_TOKEN = os.getenv("YANDEX_MUSIC_TOKEN", "")

BLOCK_LINKS = os.getenv("BLOCK_LINKS", "true").lower() == "true"

FORBIDDEN_WORDS = [
    x.strip().lower()
    for x in os.getenv("FORBIDDEN_WORDS", "").split(",")
    if x.strip()
]

WARN_LIMIT = 10
WARN_MUTE_MINUTES = 1440

START_STICKER = (
    "CAACAgIAAxkBAAFZB-drGa0itsj6Blvh49SkDpetJk_p9wAChJAAArIYwEi4foAj07bz4j0E"
)
APPLICATION_STICKER = (
    "CAACAgIAAxkBAAFZB-trGa5LrhPrUNLkRRomxOLi6nhCXAACPpgAAszkuUiURVHEESVqdj0E"
)

QUESTIONS = [
    "Как тебя зовут и как к тебе обращаться?",
    "Сколько тебе лет?",
    "В каком городе и стране ты живёшь?",
    "Какие у тебя интересы и увлечения?",
    "Почему ты хочешь вступить в наше сообщество?",
    "Как часто планируешь участвовать в жизни сообщества?",
    "Был ли у тебя опыт общения в других сообществах?",
    "Как ты обычно решаешь конфликты?",
    "Чем ты можешь быть полезен нашему сообществу?",
    "Есть ли у тебя знакомые среди участников сообщества?"
]

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("Apelas")

bot = Bot(
    BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
dp = Dispatcher(storage=MemoryStorage())
db = None

group_history = {}
last_ai_reply = {}


# ============================================================
# СОСТОЯНИЯ
# ============================================================

class ApplicationState(StatesGroup):
    answering = State()


class ReportState(StatesGroup):
    waiting = State()


class AppealState(StatesGroup):
    waiting = State()


# ============================================================
# БАЗА ДАННЫХ
# ============================================================

async def init_db():
    global db
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row

    await db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        name TEXT,
        reputation INTEGER DEFAULT 0,
        messages INTEGER DEFAULT 0,
        joined TEXT
    );

    CREATE TABLE IF NOT EXISTS applications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        answers TEXT,
        status TEXT DEFAULT 'pending',
        created TEXT
    );

    CREATE TABLE IF NOT EXISTS warns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        admin_id INTEGER,
        reason TEXT,
        created TEXT
    );

    CREATE TABLE IF NOT EXISTS punishments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        admin_id INTEGER,
        action TEXT,
        reason TEXT,
        until_time TEXT,
        created TEXT
    );

    CREATE TABLE IF NOT EXISTS reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        target_id INTEGER,
        reason TEXT,
        status TEXT DEFAULT 'pending',
        created TEXT
    );

    CREATE TABLE IF NOT EXISTS appeals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        reason TEXT,
        status TEXT DEFAULT 'pending',
        created TEXT
    );

    CREATE TABLE IF NOT EXISTS blacklist (
        user_id INTEGER PRIMARY KEY,
        reason TEXT
    );

    CREATE TABLE IF NOT EXISTS tracks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT,
        file_id TEXT,
        added_by INTEGER
    );
    """)
    await db.commit()


async def execute(query, params=()):
    await db.execute(query, params)
    await db.commit()


async def fetch(query, params=()):
    async with db.execute(query, params) as cur:
        return await cur.fetchall()


async def one(query, params=()):
    async with db.execute(query, params) as cur:
        return await cur.fetchone()


def is_admin(user_id):
    return user_id in ADMIN_IDS


def now_text():
    return datetime.now(timezone.utc).isoformat()


async def register_user(user):
    await execute("""
        INSERT INTO users(user_id, username, name, joined)
        VALUES(?,?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            name=excluded.name
    """, (
        user.id, user.username or "",
        user.full_name, now_text()
    ))


async def notify_admins(text):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            log.exception("Admin notification failed")


async def warn_count(user_id):
    row = await one(
        "SELECT COUNT(*) AS n FROM warns WHERE user_id=?",
        (user_id,)
    )
    return row["n"] if row else 0


# ============================================================
# МЕНЮ
# ============================================================

def user_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📝 Подать заявку")],
            [KeyboardButton(text="🤖 Общение с ИИ")],
            [
                KeyboardButton(text="📢 Жалоба"),
                KeyboardButton(text="⚖️ Апелляция")
            ],
            [
                KeyboardButton(text="⭐ Репутация"),
                KeyboardButton(text="ℹ️ Помощь")
            ],
            [KeyboardButton(text="🎵 Музыка")]
        ],
        resize_keyboard=True,
        is_persistent=True
    )


def admin_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📨 Заявки")],
            [
                KeyboardButton(text="🚨 Жалобы"),
                KeyboardButton(text="⚖️ Апелляции")
            ],
            [
                KeyboardButton(text="📊 Статистика"),
                KeyboardButton(text="🔨 Наказания")
            ],
            [
                KeyboardButton(text="🎵 Музыка"),
                KeyboardButton(text="⚙️ Настройки ИИ")
            ]
        ],
        resize_keyboard=True,
        is_persistent=True
    )


def application_keyboard(complete=False):
    if complete:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="📨 Отправить заявку",
                callback_data="application_submit"
            )
        ]])

    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✏️ Ответить",
            callback_data="application_answer"
        )
    ]])


def admin_application_keyboard(app_id):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Одобрить",
            callback_data=f"app_approve:{app_id}"
        ),
        InlineKeyboardButton(
            text="❌ Отказать",
            callback_data=f"app_reject:{app_id}"
        )
    ]])


# ============================================================
# АНКЕТА
# ============================================================

def application_text(answers):
    lines = ["<b>📝 АНКЕТА НА ВСТУПЛЕНИЕ</b>\n"]

    for i, question in enumerate(QUESTIONS):
        lines.append(f"<b>{i + 1}. {question}</b>")

        if i < len(answers):
            lines.append(f"{answers[i]}\n")
        elif i == len(answers):
            lines.append("<i>Ожидает ответа</i>\n")
        else:
            lines.append("<i>Ожидает заполнения</i>\n")

    lines.append(f"<b>Заполнено: {len(answers)}/10</b>")
    return "\n".join(lines)


async def begin_application(message, state):
    user_id = message.from_user.id

    black = await one(
        "SELECT user_id FROM blacklist WHERE user_id=?",
        (user_id,)
    )
    if black:
        await message.answer("⛔ Тебе запрещено подавать заявку.")
        return

    pending = await one("""
        SELECT id FROM applications
        WHERE user_id=? AND status='pending'
        LIMIT 1
    """, (user_id,))

    if pending:
        await message.answer("У тебя уже есть заявка на рассмотрении.")
        return

    await state.set_state(ApplicationState.answering)
    await state.update_data(
        answers=[],
        waiting_answer=False,
        prompt_message_id=None,
        application_message_id=None
    )

    msg = await message.answer(
        application_text([]),
        reply_markup=application_keyboard()
    )
    await state.update_data(application_message_id=msg.message_id)


@dp.message(CommandStart())
async def start_handler(message: Message, state: FSMContext):
    await state.clear()
    await register_user(message.from_user)

    if START_STICKER:
        try:
            await message.answer_sticker(START_STICKER)
        except Exception:
            pass

    if is_admin(message.from_user.id):
        await message.answer(
            "🔐 <b>Панель администратора Апеласа</b>",
            reply_markup=admin_menu()
        )
    else:
        await message.answer(
            "Привет! Я Апелас. Выбери нужный раздел:",
            reply_markup=user_menu()
        )


@dp.message(Command("menu"))
async def menu_handler(message: Message):
    if is_admin(message.from_user.id):
        await message.answer("Панель администратора:", reply_markup=admin_menu())
    else:
        await message.answer("Главное меню:", reply_markup=user_menu())


@dp.message(Command("admin"))
async def admin_handler(message: Message):
    if is_admin(message.from_user.id):
        await message.answer("Панель администратора:", reply_markup=admin_menu())


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "📝 Подать заявку")
async def application_menu(message: Message, state: FSMContext):
    await begin_application(message, state)


@dp.callback_query(F.data == "application_answer")
async def application_answer(call: CallbackQuery, state: FSMContext):
    if await state.get_state() != ApplicationState.answering.state:
        await call.answer("Анкета не активна.", show_alert=True)
        return

    data = await state.get_data()
    answers = data.get("answers", [])

    if len(answers) >= 10:
        await call.answer("Анкета уже заполнена.")
        return

    if data.get("waiting_answer"):
        await call.answer("Сначала отправь текущий ответ.")
        return

    prompt = await call.message.answer(
        "✏️ Напишите ответ на вопрос:\n\n"
        f"<b>{QUESTIONS[len(answers)]}</b>"
    )

    await state.update_data(
        waiting_answer=True,
        prompt_message_id=prompt.message_id
    )
    await call.answer()


@dp.message(ApplicationState.answering, F.chat.type == ChatType.PRIVATE, F.text)
async def application_receive(message: Message, state: FSMContext):
    data = await state.get_data()

    if not data.get("waiting_answer"):
        await message.answer("Нажми «Ответить» под сообщением анкеты.")
        return

    answer = message.text.strip()
    if not answer or len(answer) > 1500:
        await message.answer("Ответ должен содержать от 1 до 1500 символов.")
        return

    answers = data.get("answers", [])
    answers.append(answer)

    prompt_id = data.get("prompt_message_id")
    application_id = data.get("application_message_id")

    if prompt_id:
        try:
            await bot.delete_message(message.chat.id, prompt_id)
        except Exception:
            pass

    try:
        await message.delete()
    except Exception:
        pass

    complete = len(answers) == 10

    await state.update_data(
        answers=answers,
        waiting_answer=False,
        prompt_message_id=None
    )

    try:
        await bot.edit_message_text(
            chat_id=message.chat.id,
            message_id=application_id,
            text=application_text(answers),
            reply_markup=application_keyboard(complete)
        )
    except Exception:
        log.exception("Не удалось обновить анкету")


@dp.callback_query(F.data == "application_submit")
async def application_submit(call: CallbackQuery, state: FSMContext):
    if await state.get_state() != ApplicationState.answering.state:
        await call.answer("Анкета не активна.", show_alert=True)
        return

    data = await state.get_data()
    answers = data.get("answers", [])

    if len(answers) != 10:
        await call.answer("Ответь на все 10 вопросов.", show_alert=True)
        return

    user_id = call.from_user.id

    black = await one(
        "SELECT user_id FROM blacklist WHERE user_id=?",
        (user_id,)
    )
    if black:
        await call.answer("Тебе запрещено подавать заявку.", show_alert=True)
        await state.clear()
        return

    await execute("""
        INSERT INTO applications(user_id, answers, status, created)
        VALUES(?,?,?,?)
    """, (
        user_id,
        json.dumps(answers, ensure_ascii=False),
        "pending",
        now_text()
    ))

    app = await one(
        "SELECT id FROM applications WHERE user_id=? ORDER BY id DESC LIMIT 1",
        (user_id,)
    )
    app_id = app["id"]

    await state.clear()

    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    # Стикер отправляется только после отправки анкеты.
    if APPLICATION_STICKER:
        try:
            await bot.send_sticker(user_id, APPLICATION_STICKER)
        except Exception:
            pass

    await bot.send_message(
        user_id,
        "✅ <b>Ваша заявка отправлена!</b>\n\n"
        "Ожидайте одобрения администрации. "
        "Мы сообщим вам о результате."
    )

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"<b>📨 НОВАЯ ЗАЯВКА №{app_id}</b>\n\n"
                f"Имя: {call.from_user.full_name}\n"
                f"ID: <code>{user_id}</code>\n\n"
                f"{application_text(answers)}",
                reply_markup=admin_application_keyboard(app_id)
            )
        except Exception:
            log.exception("Не удалось отправить заявку админу")

    await call.answer("Заявка отправлена!")


# ============================================================
# ОДОБРЕНИЕ И ОТКАЗ
# ============================================================

@dp.callback_query(F.data.startswith("app_approve:"))
async def approve_application(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    app_id = int(call.data.split(":")[1])
    app = await one(
        "SELECT * FROM applications WHERE id=?",
        (app_id,)
    )

    if not app or app["status"] != "pending":
        await call.answer("Заявка уже обработана.")
        return

    if not CHAT_ID:
        await call.answer("Не задан COMMUNITY_CHAT_ID.", show_alert=True)
        return

    user_id = app["user_id"]

    try:
        # Создаём персональную ссылку с заявкой на вступление.
        invite = await bot.create_chat_invite_link(
            chat_id=CHAT_ID,
            name=f"Apelas-{user_id}",
            creates_join_request=True
        )
    except Exception:
        log.exception("Не удалось создать ссылку")
        await call.answer("Не удалось создать ссылку. Проверь права бота.", show_alert=True)
        return

    await execute(
        "UPDATE applications SET status='approved' WHERE id=?",
        (app_id,)
    )

    # Сохраняем точную ссылку, чтобы принять только нужного кандидата.
    await execute("""
        CREATE TABLE IF NOT EXISTS approved_invites (
            user_id INTEGER PRIMARY KEY,
            invite_link TEXT
        )
    """)
    await execute("""
        INSERT OR REPLACE INTO approved_invites(user_id, invite_link)
        VALUES(?,?)
    """, (user_id, invite.invite_link))

    try:
        await bot.send_message(
            user_id,
            "🎉 <b>Ваша заявка одобрена!</b>\n\n"
            "Нажмите на ссылку ниже и подайте заявку на вступление.\n"
            "Бот примет вас сразу после подачи заявки.\n\n"
            f"🔗 {invite.invite_link}"
        )
    except Exception:
        await call.message.answer(
            f"Не удалось написать кандидату {user_id}.\n"
            f"Ссылка: {invite.invite_link}"
        )

    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    await call.answer("Заявка одобрена.")


@dp.callback_query(F.data.startswith("app_reject:"))
async def reject_application(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    app_id = int(call.data.split(":")[1])
    app = await one(
        "SELECT * FROM applications WHERE id=?",
        (app_id,)
    )

    if not app or app["status"] != "pending":
        await call.answer("Заявка уже обработана.")
        return

    await execute(
        "UPDATE applications SET status='rejected' WHERE id=?",
        (app_id,)
    )

    try:
        await bot.send_message(
            app["user_id"],
            "❌ К сожалению, ваша заявка отклонена администрацией."
        )
    except Exception:
        pass

    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    await call.answer("Заявка отклонена.")


# ============================================================
# НЕМЕДЛЕННОЕ ПРИНЯТИЕ ЗАЯВКИ В ЧАТ
# ============================================================

@dp.chat_join_request()
async def join_request_handler(request: ChatJoinRequest):
    if request.chat.id != CHAT_ID:
        return

    user_id = request.from_user.id

    black = await one(
        "SELECT user_id FROM blacklist WHERE user_id=?",
        (user_id,)
    )

    if black:
        await bot.decline_chat_join_request(
            chat_id=request.chat.id,
            user_id=user_id
        )
        return

    approved = await one(
        "SELECT invite_link FROM approved_invites WHERE user_id=?",
        (user_id,)
    )

    if not approved:
        await bot.decline_chat_join_request(
            chat_id=request.chat.id,
            user_id=user_id
        )
        return

    actual_link = (
        request.invite_link.invite_link
        if request.invite_link else ""
    )

    if actual_link != approved["invite_link"]:
        await bot.decline_chat_join_request(
            chat_id=request.chat.id,
            user_id=user_id
        )
        return

    # Принимаем кандидата сразу, без ожидания.
    try:
        await bot.approve_chat_join_request(
            chat_id=request.chat.id,
            user_id=user_id
        )

        await execute(
            "DELETE FROM approved_invites WHERE user_id=?",
            (user_id,)
        )

        try:
            await bot.send_message(
                user_id,
                "🎉 Добро пожаловать в наше сообщество!"
            )
        except Exception:
            pass

    except Exception:
        log.exception("Не удалось принять заявку на вступление")


# ============================================================
# ИИ: ЗАПРОС К OPENROUTER
# ============================================================

async def ask_ai(messages, temperature=0.7):
    if not OPENROUTER_API_KEY:
        return None

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://railway.app",
        "X-Title": "Apelas Telegram Bot"
    }

    payload = {
        "model": OPENROUTER_MODEL,
        "messages": messages,
        "temperature": temperature
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=40)
            ) as response:
                if response.status != 200:
                    log.error("OpenRouter: %s", await response.text())
                    return None

                result = await response.json()
                return result["choices"][0]["message"]["content"].strip()

    except Exception:
        log.exception("Ошибка ИИ")
        return None


# ============================================================
# ИИ-МОДЕРАЦИЯ
# ============================================================

async def ai_moderate(text):
    result = await ask_ai([
        {
            "role": "system",
            "content": (
                "Ты модератор сообщества. Проверяй спам, травлю, угрозы, "
                "мошенничество и серьёзные оскорбления. "
                "Дружеский мат, шутки, спор и несогласие сами по себе "
                "не являются нарушением. Не выдумывай нарушения. "
                "Верни только JSON: "
                '{"violation":true,"reason":"причина"} '
                "или "
                '{"violation":false,"reason":""}'
            )
        },
        {"role": "user", "content": text[:2000]}
    ], temperature=0.1)

    if not result:
        return None

    try:
        match = re.search(r"\{.*\}", result, re.S)
        return json.loads(match.group(0)) if match else None
    except Exception:
        return None


# ============================================================
# НАКАЗАНИЯ
# ============================================================

async def mute_user(user_id, minutes, reason, admin_id=0):
    until = int(time.time()) + minutes * 60

    await bot.restrict_chat_member(
        chat_id=CHAT_ID,
        user_id=user_id,
        permissions=ChatPermissions(can_send_messages=False),
        until_date=until
    )

    await execute("""
        INSERT INTO punishments
        (user_id, admin_id, action, reason, until_time, created)
        VALUES(?,?,?,?,?,?)
    """, (
        user_id, admin_id, "mute", reason,
        datetime.fromtimestamp(until, timezone.utc).isoformat(),
        now_text()
    ))

    try:
        await bot.send_message(
            user_id,
            f"🔇 Ты получил мут на {minutes} минут.\nПричина: {reason}"
        )
    except Exception:
        pass

    await notify_admins(
        f"🔇 Мут пользователя {user_id}\n"
        f"Срок: {minutes} минут\nПричина: {reason}"
    )


async def ban_user(user_id, reason, admin_id=0):
    await bot.ban_chat_member(CHAT_ID, user_id)

    await execute("""
        INSERT INTO punishments
        (user_id, admin_id, action, reason, created)
        VALUES(?,?,?,?,?)
    """, (user_id, admin_id, "ban", reason, now_text()))

    try:
        await bot.send_message(
            user_id,
            f"⛔ Ты заблокирован в сообществе.\nПричина: {reason}"
        )
    except Exception:
        pass

    await notify_admins(
        f"⛔ Пользователь {user_id} заблокирован.\nПричина: {reason}"
    )


async def issue_warn(user_id, reason, admin_id=0):
    count = await warn_count(user_id)

    if count >= WARN_LIMIT:
        return count

    await execute("""
        INSERT INTO warns(user_id, admin_id, reason, created)
        VALUES(?,?,?,?)
    """, (user_id, admin_id, reason, now_text()))

    count += 1

    try:
        await bot.send_message(
            user_id,
            f"⚠️ <b>Тебе выдано предупреждение.</b>\n"
            f"Причина: {reason}\n"
            f"Варны: {count}/{WARN_LIMIT}"
        )
    except Exception:
        pass

    await notify_admins(
        f"⚠️ Варн пользователю {user_id}\n"
        f"Причина: {reason}\n"
        f"Варны: {count}/{WARN_LIMIT}"
    )

    if CHAT_ID:
        try:
            await bot.send_message(
                CHAT_ID,
                f"⚠️ Пользователь <code>{user_id}</code> получил варн.\n"
                f"Причина: {reason}\n"
                f"Варны: {count}/{WARN_LIMIT}"
            )
        except Exception:
            pass

    if count >= WARN_LIMIT:
        await mute_user(
            user_id,
            WARN_MUTE_MINUTES,
            "Достигнут лимит в 10 предупреждений",
            0
        )

    return count


# ============================================================
# ГРУППА: МОДЕРАЦИЯ, КОМАНДЫ, ОБЩЕНИЕ С ИИ
# ============================================================

@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def group_handler(message: Message):
    if message.chat.id != CHAT_ID:
        return

    if not message.from_user or message.from_user.is_bot:
        return

    user = message.from_user
    user_id = user.id
    text = message.text or message.caption or ""

    await register_user(user)
    await execute(
        "UPDATE users SET messages=messages+1 WHERE user_id=?",
        (user_id,)
    )

    # Администраторские команды по ответу на сообщение
    if is_admin(user_id) and message.reply_to_message:
        target = message.reply_to_message.from_user

        if target and target.id != user_id:
            command = text.lower().strip()

            if command.startswith("варн"):
                reason = text[4:].strip() or "Нарушение правил"
                await issue_warn(target.id, reason, user_id)
                return

            if command.startswith("мут"):
                parts = text.split(maxsplit=2)
                minutes = 60
                reason = "Нарушение правил"

                if len(parts) > 1:
                    match = re.fullmatch(r"(\d+)(м|ч|д)?", parts[1].lower())
                    if match:
                        amount = int(match.group(1))
                        unit = match.group(2)
                        minutes = amount * (
                            60 if unit == "ч" else
                            1440 if unit == "д" else 1
                        )

                if len(parts) > 2:
                    reason = parts[2]

                await mute_user(target.id, minutes, reason, user_id)
                return

            if command.startswith("бан"):
                reason = text[3:].strip() or "Нарушение правил"
                await ban_user(target.id, reason, user_id)
                return

            if command == "размут":
                await bot.restrict_chat_member(
                    CHAT_ID,
                    target.id,
                    permissions=ChatPermissions(
                        can_send_messages=True,
                        can_send_audios=True,
                        can_send_documents=True,
                        can_send_photos=True,
                        can_send_videos=True,
                        can_send_video_notes=True,
                        can_send_voice_notes=True,
                        can_send_polls=True,
                        can_send_other_messages=True,
                        can_add_web_page_previews=True
                    )
                )
                await message.reply("✅ Мут снят.")
                return

            if command == "разбан":
                await bot.unban_chat_member(
                    CHAT_ID,
                    target.id,
                    only_if_banned=True
                )
                await message.reply("✅ Бан снят.")
                return

            if command == "снятьварн":
                row = await one(
                    "SELECT id FROM warns WHERE user_id=? ORDER BY id DESC LIMIT 1",
                    (target.id,)
                )
                if row:
                    await execute("DELETE FROM warns WHERE id=?", (row["id"],))
                    await message.reply("✅ Последний варн снят.")
                else:
                    await message.reply("У пользователя нет варнов.")
                return

    # Фильтр ссылок
    if not is_admin(user_id) and BLOCK_LINKS and text:
        if re.search(r"(https?://|t\.me/|www\.)", text, re.I):
            try:
                await message.delete()
            except Exception:
                pass
            await issue_warn(user_id, "Запрещённая ссылка")
            return

    # Запрещённые слова
    if not is_admin(user_id) and text:
        for word in FORBIDDEN_WORDS:
            if word in text.lower():
                try:
                    await message.delete()
                except Exception:
                    pass
                await issue_warn(user_id, f"Запрещённое слово: {word}")
                return

    # ИИ-модерация
    if not is_admin(user_id) and text:
        moderation = await ai_moderate(text)

        if moderation and moderation.get("violation"):
            reason = moderation.get("reason") or "Нарушение правил"
            try:
                await message.delete()
            except Exception:
                pass
            await issue_warn(user_id, reason)
            return

    # История сообщений группы
    history = group_history.setdefault(message.chat.id, [])
    history.append({
        "name": user.full_name,
        "text": text[:1000]
    })
    del history[:-15]

    me = await bot.get_me()

    is_reply = (
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == me.id
    )

    mentioned = (
        f"@{me.username}".lower() in text.lower()
        if me.username else False
    )

    if not (is_reply or mentioned):
        return

    if time.time() - last_ai_reply.get(message.chat.id, 0) < 8:
        return

    conversation = "\n".join(
        f"{item['name']}: {item['text']}"
        for item in history
    )

    reply = await ask_ai([
        {
            "role": "system",
            "content": (
                "Ты Апелас, бот сообщества. Общайся естественно, "
                "неформально и коротко, преимущественно маленькими буквами. "
                "Поддерживай разговор, шути уместно, не будь навязчивым. "
                "Не утверждай, что ты реальный человек."
            )
        },
        {"role": "user", "content": conversation}
    ])

    if reply:
        last_ai_reply[message.chat.id] = time.time()
        await message.reply(reply[:3500])


# ============================================================
# ЛИЧНЫЕ СООБЩЕНИЯ И МЕНЮ
# ============================================================

@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "⭐ Репутация")
async def reputation_menu(message: Message):
    row = await one(
        "SELECT reputation FROM users WHERE user_id=?",
        (message.from_user.id,)
    )
    value = row["reputation"] if row else 0
    await message.answer(f"⭐ Твоя репутация: {value}")


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "ℹ️ Помощь")
async def help_menu(message: Message):
    await message.answer(
        "<b>Апелас — помощь</b>\n\n"
        "📝 Подать заявку — заполнить анкету.\n"
        "🤖 Общение с ИИ — поговорить с ботом.\n"
        "📢 Жалоба — сообщить администрации о проблеме.\n"
        "⚖️ Апелляция — обжаловать наказание.\n"
        "⭐ Репутация — посмотреть репутацию.\n"
        "🎵 Музыка — найти трек."
    )


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "🤖 Общение с ИИ")
async def ai_menu(message: Message):
    await message.answer("Напиши мне сообщение, и я отвечу.")


# ============================================================
# ЖАЛОБЫ
# ============================================================

@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "📢 Жалоба")
async def report_start(message: Message, state: FSMContext):
    await state.set_state(ReportState.waiting)
    await message.answer(
        "Напиши ID участника и причину жалобы одним сообщением."
    )


@dp.message(ReportState.waiting, F.chat.type == ChatType.PRIVATE, F.text)
async def report_receive(message: Message, state: FSMContext):
    await execute("""
        INSERT INTO reports(user_id, target_id, reason, created)
        VALUES(?,?,?,?)
    """, (
        message.from_user.id,
        0,
        message.text,
        now_text()
    ))

    await state.clear()
    await message.answer("✅ Жалоба отправлена администрации.")
    await notify_admins(
        f"🚨 Новая жалоба от {message.from_user.id}\n\n{message.text}"
    )


# ============================================================
# АПЕЛЛЯЦИИ
# ============================================================

@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "⚖️ Апелляция")
async def appeal_start(message: Message, state: FSMContext):
    await state.set_state(AppealState.waiting)
    await message.answer(
        "Напиши, какое наказание хочешь обжаловать и почему."
    )


@dp.message(AppealState.waiting, F.chat.type == ChatType.PRIVATE, F.text)
async def appeal_receive(message: Message, state: FSMContext):
    await execute("""
        INSERT INTO appeals(user_id, reason, created)
        VALUES(?,?,?)
    """, (
        message.from_user.id,
        message.text,
        now_text()
    ))

    await state.clear()
    await message.answer("✅ Апелляция отправлена администрации.")
    await notify_admins(
        f"⚖️ Новая апелляция от {message.from_user.id}\n\n"
        f"{message.text}"
    )


# ============================================================
# АДМИНСКИЕ РАЗДЕЛЫ
# ============================================================

@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "📨 Заявки")
async def admin_applications(message: Message):
    if not is_admin(message.from_user.id):
        return

    rows = await fetch("""
        SELECT * FROM applications
        WHERE status='pending'
        ORDER BY id DESC LIMIT 20
    """)

    if not rows:
        await message.answer("Новых заявок нет.")
        return

    for app in rows:
        answers = json.loads(app["answers"])
        await message.answer(
            f"<b>Заявка №{app['id']}</b>\n"
            f"ID: <code>{app['user_id']}</code>\n\n"
            f"{application_text(answers)}",
            reply_markup=admin_application_keyboard(app["id"])
        )


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "🚨 Жалобы")
async def admin_reports(message: Message):
    if not is_admin(message.from_user.id):
        return

    rows = await fetch(
        "SELECT * FROM reports WHERE status='pending' ORDER BY id DESC LIMIT 20"
    )

    if not rows:
        await message.answer("Новых жалоб нет.")
        return

    for row in rows:
        await message.answer(
            f"🚨 Жалоба №{row['id']}\n"
            f"От: {row['user_id']}\n"
            f"{row['reason']}"
        )


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "⚖️ Апелляции")
async def admin_appeals(message: Message):
    if not is_admin(message.from_user.id):
        return

    rows = await fetch(
        "SELECT * FROM appeals WHERE status='pending' ORDER BY id DESC LIMIT 20"
    )

    if not rows:
        await message.answer("Новых апелляций нет.")
        return

    for row in rows:
        await message.answer(
            f"⚖️ Апелляция №{row['id']}\n"
            f"От: {row['user_id']}\n"
            f"{row['reason']}"
        )


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "📊 Статистика")
async def admin_stats(message: Message):
    if not is_admin(message.from_user.id):
        return

    users = await one("SELECT COUNT(*) AS n FROM users")
    apps = await one(
        "SELECT COUNT(*) AS n FROM applications WHERE status='pending'"
    )
    warns = await one("SELECT COUNT(*) AS n FROM warns")

    await message.answer(
        "<b>📊 Статистика Апеласа</b>\n\n"
        f"Пользователей: {users['n']}\n"
        f"Заявок на рассмотрении: {apps['n']}\n"
        f"Всего варнов: {warns['n']}"
    )


@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "🔨 Наказания")
async def admin_punishments(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        "Для управления наказаниями ответь в группе на сообщение участника:\n\n"
        "варн причина\n"
        "мут 30м причина\n"
        "мут 2ч причина\n"
        "бан причина\n"
        "размут\n"
        "разбан\n"
        "снятьварн\n"
        "Команда /warns в ответ на сообщение покажет варны."
    )


# ============================================================
# МУЗЫКА: БИБЛИОТЕКА MP3 И ПОИСК ЯНДЕКСА
# ============================================================

@dp.message(F.chat.type == ChatType.PRIVATE, F.text == "🎵 Музыка")
async def music_menu(message: Message):
    await message.answer(
        "🎵 Напиши:\n"
        "найди трек название\n"
        "кинь трек название\n\n"
        "MP3-файлы отправляются из библиотеки бота."
    )


@dp.message(F.chat.type == ChatType.PRIVATE, F.audio)
async def add_track(message: Message):
    if not is_admin(message.from_user.id):
        return

    caption = message.caption or ""
    if not caption.lower().startswith("/addtrack"):
        return

    title = caption[len("/addtrack"):].strip()
    if not title:
        title = message.audio.file_name or "Без названия"

    await execute("""
        INSERT INTO tracks(title, file_id, added_by)
        VALUES(?,?,?)
    """, (title, message.audio.file_id, message.from_user.id))

    await message.answer(f"✅ MP3 добавлен в библиотеку: {title}")


async def search_yandex(query):
    if not YANDEX_MUSIC_TOKEN:
        return None

    try:
        from yandex_music import Client

        client = Client(YANDEX_MUSIC_TOKEN).init()
        result = client.search(query)

        if not result or not result.tracks or not result.tracks.results:
            return None

        track = result.tracks.results[0]
        artists = ", ".join(x.name for x in track.artists)

        return {
            "title": track.title,
            "artists": artists,
            "url": f"https://music.yandex.ru/track/{track.id}"
        }

    except Exception:
        log.exception("Ошибка Яндекс Музыки")
        return None


async def find_local_track(query):
    rows = await fetch(
        "SELECT * FROM tracks WHERE title LIKE ? LIMIT 1",
        (f"%{query}%",)
    )
    return rows[0] if rows else None


# ============================================================
# ЛИЧНЫЙ ИИ И ПОИСК ТРЕКОВ
# ============================================================

@dp.message(F.chat.type == ChatType.PRIVATE, F.text)
async def private_text_handler(message: Message, state: FSMContext):
    if await state.get_state():
        return

    text = message.text.strip()
    lowered = text.lower()

    if lowered.startswith((
        "найди трек", "кинь трек",
        "апелас найди трек", "апелас кинь трек"
    )):
        query = re.sub(
            r"^(апелас\s+)?(найди|кинь)\s+трек\s*",
            "",
            text,
            flags=re.I
        ).strip()

        if not query:
            await message.answer("Напиши название трека.")
            return

        local = await find_local_track(query)

        if local:
            await message.answer_audio(
                local["file_id"],
                caption=f"🎵 {local['title']}"
            )
            return

        result = await search_yandex(query)

        if result:
            await message.answer(
                f"🎵 <b>{result['artists']} — {result['title']}</b>\n"
                f"{result['url']}\n\n"
                "Яндекс Музыка не предоставляет боту MP3-файл "
                "для свободной отправки. Это ссылка на найденный трек."
            )
        else:
            await message.answer(
                "Не удалось найти трек. Проверь название "
                "или добавь MP3 в библиотеку."
            )
        return

    answer = await ask_ai([
        {
            "role": "system",
            "content": (
                "Ты Апелас, дружелюбный бот сообщества. "
                "Общайся естественно, коротко и неформально. "
                "Пиши преимущественно маленькими буквами. "
                "Не утверждай, что ты реальный человек."
            )
        },
        {"role": "user", "content": text}
    ])

    await message.answer(
        answer or "Сейчас не могу ответить. Попробуй позже."
    )


# ============================================================
# ГОЛОСОВЫЕ СООБЩЕНИЯ
# ============================================================

async def transcribe_voice(file_id):
    if not GROQ_API_KEY:
        return None

    try:
        file = await bot.get_file(file_id)
        downloaded = await bot.download_file(file.file_path)

        headers = {
            "Authorization": f"Bearer {GROQ_API_KEY}"
        }

        form = aiohttp.FormData()
        form.add_field(
            "file",
            downloaded.read(),
            filename="voice.ogg",
            content_type="audio/ogg"
        )
        form.add_field("model", "whisper-large-v3")
        form.add_field("language", "ru")

        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers=headers,
                data=form,
                timeout=60
            ) as response:
                if response.status != 200:
                    log.error("Groq: %s", await response.text())
                    return None

                data = await response.json()
                return data.get("text")

    except Exception:
        log.exception("Ошибка распознавания голоса")
        return None


@dp.message(F.chat.type == ChatType.PRIVATE, F.voice)
async def voice_handler(message: Message):
    await message.answer("🎙 Распознаю голосовое сообщение...")

    recognized = await transcribe_voice(message.voice.file_id)

    if not recognized:
        await message.answer(
            "Не получилось распознать голос. Проверь GROQ_API_KEY."
        )
        return

    answer = await ask_ai([
        {
            "role": "system",
            "content": "Ты Апелас. Ответь коротко и естественно."
        },
        {"role": "user", "content": recognized}
    ])

    await message.answer(
        f"🎙 <i>Распознано:</i> {recognized}\n\n"
        f"{answer or 'Не удалось подготовить ответ.'}"
    )


# ============================================================
# ЧЁРНЫЙ СПИСОК
# ============================================================

@dp.message(Command("blacklist"))
async def blacklist_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.reply_to_message:
        await message.answer("Ответь на сообщение пользователя.")
        return

    target = message.reply_to_message.from_user

    await execute(
        "INSERT OR REPLACE INTO blacklist(user_id, reason) VALUES(?,?)",
        (target.id, "Добавлен администратором")
    )

    try:
        await bot.ban_chat_member(CHAT_ID, target.id)
    except Exception:
        pass

    await message.answer(
        f"⛔ Пользователь {target.id} добавлен в чёрный список."
    )


@dp.message(Command("unblacklist"))
async def unblacklist_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.reply_to_message:
        await message.answer("Ответь на сообщение пользователя.")
        return

    target = message.reply_to_message.from_user

    await execute(
        "DELETE FROM blacklist WHERE user_id=?",
        (target.id,)
    )

    await message.answer("Пользователь удалён из чёрного списка.")


@dp.message(Command("warns"))
async def warns_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.reply_to_message:
        await message.answer("Ответь на сообщение участника.")
        return

    target = message.reply_to_message.from_user
    rows = await fetch(
        "SELECT * FROM warns WHERE user_id=? ORDER BY id DESC",
        (target.id,)
    )

    if not rows:
        await message.answer("У участника нет варнов.")
        return

    text = f"<b>Варны пользователя {target.id}</b>\n\n"
    for index, row in enumerate(rows, 1):
        text += f"{index}. {row['reason']}\n"

    await message.answer(text)


# ============================================================
# РЕПУТАЦИЯ В ГРУППЕ
# ============================================================

@dp.message(
    F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}),
    F.text.in_({"+реп", "-реп"})
)
async def reputation_command(message: Message):
    if not message.reply_to_message:
        await message.reply("Ответь на сообщение участника.")
        return

    target = message.reply_to_message.from_user

    if not target or target.id == message.from_user.id:
        return

    amount = 1 if message.text == "+реп" else -1

    await execute(
        "UPDATE users SET reputation=reputation+? WHERE user_id=?",
        (amount, target.id)
    )

    await message.reply("⭐ Репутация обновлена.")


# ============================================================
# ПРИВЕТСТВИЕ НОВЫХ УЧАСТНИКОВ
# ============================================================

@dp.chat_member()
async def welcome_member(event: ChatMemberUpdated):
    if event.chat.id != CHAT_ID:
        return

    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status

    if old_status in ("left", "kicked") and new_status == "member":
        user = event.new_chat_member.user
        await register_user(user)

        try:
            await bot.send_message(
                CHAT_ID,
                f"👋 Добро пожаловать, {user.full_name}!"
            )
        except Exception:
            pass


# ============================================================
# ЗАПУСК
# ============================================================

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN")

    if not CHAT_ID:
        raise RuntimeError("Не задан COMMUNITY_CHAT_ID")

    await init_db()

    # Таблица персональных ссылок для одобренных кандидатов.
    await execute("""
        CREATE TABLE IF NOT EXISTS approved_invites (
            user_id INTEGER PRIMARY KEY,
            invite_link TEXT
        )
    """)

    log.info("Апелас запускается")

    await dp.start_polling(
        bot,
        allowed_updates=dp.resolve_used_update_types()
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Апелас остановлен")
