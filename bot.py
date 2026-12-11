
import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

import aiohttp
import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatType
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton, ChatPermissions,
    ChatJoinRequest, ChatMemberUpdated
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage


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

WARN_LIMIT = 10
WARN_MUTE_MINUTES = 24 * 60
JOIN_DELAY_MINUTES = int(os.getenv("JOIN_DELAY_MINUTES", "60"))

BLOCK_LINKS = os.getenv("BLOCK_LINKS", "true").lower() == "true"

FORBIDDEN_WORDS = [
    x.strip().lower()
    for x in os.getenv("FORBIDDEN_WORDS", "").split(",")
    if x.strip()
]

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

# ============================================================
# СОСТОЯНИЯ
# ============================================================

class Application(StatesGroup):
    answering = State()

class Appeal(StatesGroup):
    waiting = State()

class Report(StatesGroup):
    waiting = State()

class AddTrack(StatesGroup):
    waiting = State()


# ============================================================
# БАЗА ДАННЫХ
# ============================================================

db = None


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

    CREATE TABLE IF NOT EXISTS join_queue (
        user_id INTEGER PRIMARY KEY,
        chat_id INTEGER,
        invite_link TEXT,
        approve_at TEXT
    );

    CREATE TABLE IF NOT EXISTS tracks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT,
        file_id TEXT,
        added_by INTEGER
    );

    CREATE TABLE IF NOT EXISTS settings (
        name TEXT PRIMARY KEY,
        value TEXT
    );
    """)
    await db.commit()


async def db_execute(query, params=()):
    await db.execute(query, params)
    await db.commit()


async def db_fetch(query, params=()):
    async with db.execute(query, params) as cursor:
        return await cursor.fetchall()


async def db_one(query, params=()):
    async with db.execute(query, params) as cursor:
        return await cursor.fetchone()


def now():
    return datetime.now(timezone.utc)


def now_text():
    return now().isoformat()


def is_admin(user_id):
    return user_id in ADMIN_IDS


async def get_warn_count(user_id):
    row = await db_one(
        "SELECT COUNT(*) AS n FROM warns WHERE user_id=?",
        (user_id,)
    )
    return row["n"] if row else 0


async def register_user(user):
    await db_execute("""
        INSERT INTO users(user_id, username, name, joined)
        VALUES(?,?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
        username=excluded.username,
        name=excluded.name
    """, (
        user.id,
        user.username or "",
        user.full_name,
        now_text()
    ))


# ============================================================
# КЛАВИАТУРЫ
# ============================================================

def user_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📝 Подать заявку",
            callback_data="apply"
        )],
        [
            InlineKeyboardButton(
                text="⭐ Моя репутация",
                callback_data="myrep"
            ),
            InlineKeyboardButton(
                text="📊 Моя активность",
                callback_data="mystats"
            )
        ],
        [
            InlineKeyboardButton(
                text="🚨 Жалоба",
                callback_data="report"
            ),
            InlineKeyboardButton(
                text="⚖️ Апелляция",
                callback_data="appeal"
            )
        ],
        [InlineKeyboardButton(
            text="🎵 Музыка",
            callback_data="music"
        )],
        [InlineKeyboardButton(
            text="ℹ️ Помощь",
            callback_data="help"
        )]
    ])


def admin_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="📨 Заявки",
                callback_data="admin_apps"
            ),
            InlineKeyboardButton(
                text="🚨 Жалобы",
                callback_data="admin_reports"
            )
        ],
        [
            InlineKeyboardButton(
                text="⚖️ Апелляции",
                callback_data="admin_appeals"
            ),
            InlineKeyboardButton(
                text="📊 Статистика",
                callback_data="admin_stats"
            )
        ],
        [
            InlineKeyboardButton(
                text="🔨 Наказания",
                callback_data="admin_punish"
            ),
            InlineKeyboardButton(
                text="🎵 Музыка",
                callback_data="admin_music"
            )
        ],
        [
            InlineKeyboardButton(
                text="⚙️ Настройки ИИ",
                callback_data="admin_ai"
            )
        ]
    ])


def answer_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="✏️ Ответить",
            callback_data="answer_question"
        )]
    ])


def submit_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📨 Отправить заявку",
            callback_data="submit_application"
        )]
    ])


def application_admin_keyboard(app_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Одобрить",
                callback_data=f"approve:{app_id}"
            ),
            InlineKeyboardButton(
                text="❌ Отказать",
                callback_data=f"reject:{app_id}"
            )
        ]
    ])


# ============================================================
# АНКЕТА
# ============================================================

def application_text(answers):
    lines = ["<b>📝 Анкета на вступление</b>\n"]

    for i, question in enumerate(QUESTIONS):
        answer = answers[i] if i < len(answers) else None

        lines.append(
            f"<b>{i + 1}. {question}</b>\n"
            f"{answer if answer else '<i>Ожидает ответа</i>'}\n"
        )

    lines.append(
        f"\n<b>Заполнено: {len(answers)}/10</b>"
    )
    return "\n".join(lines)


@dp.callback_query(F.data == "apply")
async def start_application(call: CallbackQuery, state: FSMContext):
    user_id = call.from_user.id

    black = await db_one(
        "SELECT * FROM blacklist WHERE user_id=?",
        (user_id,)
    )

    if black:
        await call.answer(
            "Тебе запрещено подавать заявку.",
            show_alert=True
        )
        return

    existing = await db_one(
        "SELECT * FROM applications WHERE user_id=? AND status='pending'",
        (user_id,)
    )

    if existing:
        await call.answer(
            "У тебя уже есть заявка на рассмотрении.",
            show_alert=True
        )
        return

    await state.set_state(Application.answering)
    await state.update_data(answers=[], question_message=None)

    message = await call.message.answer(
        application_text([]),
        reply_markup=answer_keyboard()
    )

    await state.update_data(question_message=message.message_id)
    await call.answer()


@dp.callback_query(F.data == "answer_question")
async def answer_question(call: CallbackQuery, state: FSMContext):
    if await state.get_state() != Application.answering.state:
        await call.answer("Анкета не активна.", show_alert=True)
        return

    data = await state.get_data()
    answers = data.get("answers", [])

    if len(answers) >= 10:
        await call.answer("Анкета уже заполнена.")
        return

    await state.update_data(waiting_answer=True)
    await call.message.answer(
        f"✏️ Ответь на вопрос:\n\n<b>{QUESTIONS[len(answers)]}</b>"
    )
    await call.answer("Жду твой ответ.")


@dp.message(Application.answering, F.text)
async def receive_application_answer(message: Message, state: FSMContext):
    data = await state.get_data()

    if not data.get("waiting_answer"):
        await message.answer(
            "Нажми кнопку «Ответить» под сообщением анкеты."
        )
        return

    answer = message.text.strip()

    if len(answer) < 1 or len(answer) > 1500:
        await message.answer("Ответ должен содержать от 1 до 1500 символов.")
        return

    answers = data.get("answers", [])
    answers.append(answer)

    await state.update_data(
        answers=answers,
        waiting_answer=False
    )

    markup = submit_keyboard() if len(answers) == 10 else answer_keyboard()

    try:
        await bot.edit_message_text(
            application_text(answers),
            chat_id=message.chat.id,
            message_id=data["question_message"],
            reply_markup=markup
        )
    except Exception:
        log.exception("Не удалось изменить сообщение анкеты")

    if APPLICATION_STICKER:
        try:
            await message.answer_sticker(APPLICATION_STICKER)
        except Exception:
            pass


@dp.callback_query(F.data == "submit_application")
async def submit_application(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    answers = data.get("answers", [])

    if len(answers) != 10:
        await call.answer("Сначала ответь на все вопросы.", show_alert=True)
        return

    user_id = call.from_user.id

    await db_execute("""
        INSERT INTO applications(user_id, answers, status, created)
        VALUES(?,?,?,?)
    """, (
        user_id,
        json.dumps(answers, ensure_ascii=False),
        "pending",
        now_text()
    ))

    app = await db_one(
        "SELECT id FROM applications WHERE user_id=? ORDER BY id DESC LIMIT 1",
        (user_id,)
    )

    app_id = app["id"]

    await state.clear()

    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.answer(
        "✅ Заявка отправлена!\n\n"
        "Ожидай одобрения администрации. "
        "Мы сообщим тебе о результате."
    )

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"<b>📨 Новая заявка №{app_id}</b>\n\n"
                f"От: {call.from_user.full_name}\n"
                f"ID: <code>{user_id}</code>\n\n"
                f"{application_text(answers)}",
                reply_markup=application_admin_keyboard(app_id)
            )
        except Exception:
            log.exception("Не удалось отправить заявку админу")

    await call.answer("Заявка отправлена!")


# ============================================================
# ОДОБРЕНИЕ И ОТКАЗ
# ============================================================

@dp.callback_query(F.data.startswith("approve:"))
async def approve_application(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    app_id = int(call.data.split(":")[1])

    app = await db_one(
        "SELECT * FROM applications WHERE id=?",
        (app_id,)
    )

    if not app or app["status"] != "pending":
        await call.answer("Заявка уже обработана.")
        return

    user_id = app["user_id"]

    if CHAT_ID == 0:
        await call.answer("Не задан COMMUNITY_CHAT_ID.", show_alert=True)
        return

    try:
        invite = await bot.create_chat_invite_link(
            chat_id=CHAT_ID,
            name=f"Apelas-{user_id}",
            creates_join_request=True
        )
    except Exception:
        log.exception("Ошибка создания ссылки")
        await call.answer(
            "Не удалось создать ссылку. Проверь права бота.",
            show_alert=True
        )
        return

    await db_execute(
        "UPDATE applications SET status='approved' WHERE id=?",
        (app_id,)
    )

    try:
        await bot.send_message(
            user_id,
            "🎉 <b>Ваша заявка одобрена!</b>\n\n"
            "Чтобы вступить в наше сообщество, подайте заявку "
            "на вступление в чат по ссылке ниже.\n\n"
            f"После подачи заявки ожидание составит "
            f"{JOIN_DELAY_MINUTES} минут.\n\n"
            f"Ссылка: {invite.invite_link}"
        )
    except Exception:
        await call.message.answer(
            f"Не удалось написать кандидату в личные сообщения. "
            f"ID: {user_id}\n"
            f"Ссылка: {invite.invite_link}"
        )

    await call.message.edit_reply_markup(reply_markup=None)
    await call.answer("Заявка одобрена.")


@dp.callback_query(F.data.startswith("reject:"))
async def reject_application(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    app_id = int(call.data.split(":")[1])

    app = await db_one(
        "SELECT * FROM applications WHERE id=?",
        (app_id,)
    )

    if not app or app["status"] != "pending":
        await call.answer("Заявка уже обработана.")
        return

    await db_execute(
        "UPDATE applications SET status='rejected' WHERE id=?",
        (app_id,)
    )

    try:
        await bot.send_message(
            app["user_id"],
            "К сожалению, твоя заявка на вступление отклонена администрацией."
        )
    except Exception:
        pass

    await call.message.edit_reply_markup(reply_markup=None)
    await call.answer("Заявка отклонена.")


# ============================================================
# ОТЛОЖЕННОЕ ПРИНЯТИЕ В ЧАТ
# ============================================================

@dp.chat_join_request()
async def join_request_handler(request: ChatJoinRequest):
    if request.chat.id != CHAT_ID:
        return

    user_id = request.from_user.id

    black = await db_one(
        "SELECT * FROM blacklist WHERE user_id=?",
        (user_id,)
    )

    if black:
        await bot.decline_chat_join_request(
            chat_id=request.chat.id,
            user_id=user_id
        )
        return

    app = await db_one(
        "SELECT * FROM applications WHERE user_id=? AND status='approved' "
        "ORDER BY id DESC LIMIT 1",
        (user_id,)
    )

    if not app:
        await bot.decline_chat_join_request(
            chat_id=request.chat.id,
            user_id=user_id
        )
        return

    invite_link = (
        request.invite_link.invite_link
        if request.invite_link else ""
    )

    queue = await db_one(
        "SELECT * FROM join_queue WHERE user_id=?",
        (user_id,)
    )

    if queue and queue["invite_link"] != invite_link:
        await bot.decline_chat_join_request(
            chat_id=request.chat.id,
            user_id=user_id
        )
        return

    approve_at = now() + timedelta(minutes=JOIN_DELAY_MINUTES)

    await db_execute("""
        INSERT OR REPLACE INTO join_queue
        (user_id, chat_id, invite_link, approve_at)
        VALUES(?,?,?,?)
    """, (
        user_id,
        request.chat.id,
        invite_link,
        approve_at.isoformat()
    ))

    try:
        await bot.send_message(
            user_id,
            f"Заявка на вступление получена. "
            f"Ожидай примерно {JOIN_DELAY_MINUTES} минут."
        )
    except Exception:
        pass


async def join_approval_worker():
    while True:
        try:
            rows = await db_fetch(
                "SELECT * FROM join_queue"
            )

            for row in rows:
                try:
                    approve_at = datetime.fromisoformat(row["approve_at"])

                    if now() < approve_at:
                        continue

                    await bot.approve_chat_join_request(
                        chat_id=row["chat_id"],
                        user_id=row["user_id"]
                    )

                    await db_execute(
                        "DELETE FROM join_queue WHERE user_id=?",
                        (row["user_id"],)
                    )

                    await bot.send_message(
                        row["user_id"],
                        "🎉 Добро пожаловать в наше сообщество!"
                    )

                except Exception:
                    log.exception("Ошибка отложенного вступления")

        except Exception:
            log.exception("Ошибка worker вступления")

        await asyncio.sleep(30)


# ============================================================
# ИИ: ОБЩЕНИЕ И МОДЕРАЦИЯ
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
                timeout=aiohttp.ClientTimeout(total=35)
            ) as response:
                if response.status != 200:
                    log.error("OpenRouter error: %s", await response.text())
                    return None

                data = await response.json()
                return data["choices"][0]["message"]["content"].strip()

    except Exception:
        log.exception("Ошибка ИИ")
        return None


async def ai_moderate(message):
    prompt = [
        {
            "role": "system",
            "content": (
                "Ты модератор Telegram-сообщества. "
                "Анализируй контекст сообщения. "
                "Не считай обычные шутки, дружеский мат, цитаты "
                "и несогласие нарушениями автоматически. "
                "Не наказывай за мнение. "
                "Нарушения: спам, травля, серьёзные оскорбления, "
                "угрозы, мошенничество, опасные ссылки. "
                "Верни только JSON: "
                '{"violation":true/false,"reason":"причина",'
                '"severity":"low/medium/high"}'
            )
        },
        {
            "role": "user",
            "content": message.text or ""
        }
    ]

    result = await ask_ai(prompt, temperature=0.1)

    if not result:
        return None

    try:
        match = re.search(r"\{.*\}", result, re.S)
        if not match:
            return None
        return json.loads(match.group(0))
    except Exception:
        return None


async def issue_warn(user_id, reason, admin_id=0):
    count = await get_warn_count(user_id)

    if count >= WARN_LIMIT:
        return count

    await db_execute("""
        INSERT INTO warns(user_id, admin_id, reason, created)
        VALUES(?,?,?,?)
    """, (user_id, admin_id, reason, now_text()))

    count += 1

    await db_execute("""
        INSERT INTO punishments
        (user_id, admin_id, action, reason, created)
        VALUES(?,?,?,?,?)
    """, (user_id, admin_id, "warn", reason, now_text()))

    try:
        await bot.send_message(
            user_id,
            f"⚠️ <b>Тебе выдано предупреждение.</b>\n\n"
            f"Причина: {reason}\n"
            f"Твои варны: {count}/{WARN_LIMIT}"
        )
    except Exception:
        pass

    if CHAT_ID:
        try:
            await bot.send_message(
                CHAT_ID,
                f"⚠️ <b>Апелас — предупреждение</b>\n"
                f"Участник: <code>{user_id}</code>\n"
                f"Причина: {reason}\n"
                f"Варны: {count}/{WARN_LIMIT}"
            )
        except Exception:
            pass

    for admin in ADMIN_IDS:
        try:
            await bot.send_message(
                admin,
                f"⚠️ ИИ выдал варн пользователю {user_id}\n"
                f"Причина: {reason}\n"
                f"Варны: {count}/{WARN_LIMIT}"
            )
        except Exception:
            pass

    if count >= WARN_LIMIT:
        await mute_user(
            user_id,
            WARN_MUTE_MINUTES,
            "Достигнут лимит 10 предупреждений",
            0
        )

    return count


async def mute_user(user_id, minutes, reason, admin_id):
    until = now() + timedelta(minutes=minutes)

    await bot.restrict_chat_member(
        chat_id=CHAT_ID,
        user_id=user_id,
        permissions=ChatPermissions(
            can_send_messages=False,
            can_send_audios=False,
            can_send_documents=False,
            can_send_photos=False,
            can_send_videos=False,
            can_send_video_notes=False,
            can_send_voice_notes=False,
            can_send_polls=False,
            can_send_other_messages=False,
            can_add_web_page_previews=False
        ),
        until_date=until
    )

    await db_execute("""
        INSERT INTO punishments
        (user_id, admin_id, action, reason, until_time, created)
        VALUES(?,?,?,?,?,?)
    """, (
        user_id, admin_id, "mute", reason,
        until.isoformat(), now_text()
    ))

    try:
        await bot.send_message(
            user_id,
            f"🔇 Ты получил мут на {minutes} минут.\n"
            f"Причина: {reason}"
        )
    except Exception:
        pass

    await notify_admins(
        f"🔇 Мут пользователя {user_id}\n"
        f"Срок: {minutes} минут\nПричина: {reason}"
    )


async def ban_user(user_id, reason, admin_id):
    await bot.ban_chat_member(
        chat_id=CHAT_ID,
        user_id=user_id
    )

    await db_execute("""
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


async def notify_admins(text):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            pass


# ============================================================
# ОБРАБОТКА СООБЩЕНИЙ В ГРУППЕ
# ============================================================

group_history = {}
last_ai_reply = {}


@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def group_messages(message: Message):
    if message.chat.id != CHAT_ID:
        return

    if not message.from_user or message.from_user.is_bot:
        return

    user_id = message.from_user.id
    text = message.text or message.caption or ""

    await register_user(message.from_user)

    await db_execute(
        "UPDATE users SET messages=messages+1 WHERE user_id=?",
        (user_id,)
    )

    # Команды модерации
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

                if len(parts) >= 2:
                    match = re.match(r"(\d+)(м|ч|д)?", parts[1].lower())
                    if match:
                        amount = int(match.group(1))
                        unit = match.group(2)
                        minutes = amount * (
                            60 if unit == "ч" else
                            1440 if unit == "д" else 1
                        )

                if len(parts) == 3:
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
                row = await db_one(
                    "SELECT id FROM warns WHERE user_id=? "
                    "ORDER BY id DESC LIMIT 1",
                    (target.id,)
                )
                if row:
                    await db_execute(
                        "DELETE FROM warns WHERE id=?",
                        (row["id"],)
                    )
                    await message.reply("✅ Последний варн снят.")
                else:
                    await message.reply("У пользователя нет варнов.")
                return

        if text.lower().startswith("варн") or text.lower().startswith("мут"):
            await message.reply("Ответь на сообщение участника.")
            return

    # Фильтр ссылок
    if not is_admin(user_id) and BLOCK_LINKS:
        if re.search(r"(https?://|t\.me/|www\.)", text, re.I):
            await message.delete()
            await issue_warn(user_id, "Запрещённая ссылка", 0)
            return

    # Запрещённые слова
    if not is_admin(user_id):
        lowered = text.lower()
        for word in FORBIDDEN_WORDS:
            if word in lowered:
                await message.delete()
                await issue_warn(
                    user_id,
                    f"Использование запрещённого слова: {word}",
                    0
                )
                return

    # ИИ-модерация
    if text and not is_admin(user_id):
        result = await ai_moderate(text)

        if result and result.get("violation"):
            reason = result.get("reason", "Нарушение правил")
            try:
                await message.delete()
            except Exception:
                pass

            await issue_warn(user_id, reason, 0)
            return

    # История общения
    history = group_history.setdefault(message.chat.id, [])
    history.append({
        "user": message.from_user.full_name,
        "text": text[:1000]
    })
    del history[:-15]

    # Ответ на бота или обращение к нему
    bot_username = (await bot.me()).username or ""
    is_reply = (
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == (await bot.me()).id
    )

    mentioned = (
        f"@{bot_username}".lower() in text.lower()
        if bot_username else False
    )

    # Не отвечать на каждое сообщение: только на обращение,
    # ответ боту или подходящий момент беседы.
    should_reply = is_reply or mentioned

    if not should_reply and len(history) >= 3:
        if time.time() - last_ai_reply.get(message.chat.id, 0) > 180:
            should_reply = False

    if not should_reply:
        return

    if time.time() - last_ai_reply.get(message.chat.id, 0) < 8:
        return

    conversation = "\n".join(
        f"{item['user']}: {item['text']}"
        for item in history
    )

    reply = await ask_ai([
        {
            "role": "system",
            "content": (
                "Ты Апелас, участник дружеского Telegram-сообщества. "
                "Общайся естественно, коротко, преимущественно маленькими "
                "буквами. Шути, поддерживай разговор, не говори постоянно, "
                "что ты ИИ. Не притворяйся реальным человеком и не выдумывай "
                "личный опыт. Не оскорбляй участников."
            )
        },
        {
            "role": "user",
            "content": conversation
        }
    ])

    if reply:
        last_ai_reply[message.chat.id] = time.time()
        await message.reply(reply[:3500])


# ============================================================
# ЛИЧНЫЕ СООБЩЕНИЯ, МЕНЮ И КОМАНДЫ
# ============================================================

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await register_user(message.from_user)

    if START_STICKER:
        try:
            await message.answer_sticker(START_STICKER)
        except Exception:
            pass

    await message.answer(
        "Привет! Я Апелас.\n"
        "Выбери нужный раздел:",
        reply_markup=user_menu()
    )

    if is_admin(message.from_user.id):
        await message.answer(
            "🔐 Панель администратора:",
            reply_markup=admin_menu()
        )


@dp.message(Command("admin"))
async def admin_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        "🔐 Панель администратора",
        reply_markup=admin_menu()
    )


@dp.message(Command("menu"))
async def menu_command(message: Message):
    await message.answer(
        "Главное меню:",
        reply_markup=user_menu()
    )


@dp.callback_query(F.data == "help")
async def help_menu(call: CallbackQuery):
    await call.message.answer(
        "<b>Команды Апеласа</b>\n\n"
        "бан — заблокировать участника (ответом)\n"
        "мут 30м — мут на 30 минут\n"
        "мут 2ч — мут на 2 часа\n"
        "варн причина — выдать предупреждение\n"
        "размут — снять мут\n"
        "разбан — снять бан\n"
        "снятьварн — снять последний варн\n\n"
        "Для модерации отвечай на сообщение участника."
    )
    await call.answer()


@dp.callback_query(F.data == "myrep")
async def my_rep(call: CallbackQuery):
    row = await db_one(
        "SELECT reputation FROM users WHERE user_id=?",
        (call.from_user.id,)
    )
    value = row["reputation"] if row else 0

    await call.message.answer(f"⭐ Твоя репутация: {value}")
    await call.answer()


@dp.callback_query(F.data == "mystats")
async def my_stats(call: CallbackQuery):
    row = await db_one(
        "SELECT messages FROM users WHERE user_id=?",
        (call.from_user.id,)
    )
    messages = row["messages"] if row else 0
    warns = await get_warn_count(call.from_user.id)

    await call.message.answer(
        f"📊 <b>Твоя статистика</b>\n"
        f"Сообщений: {messages}\n"
        f"Варнов: {warns}/{WARN_LIMIT}"
    )
    await call.answer()


# ============================================================
# РЕПУТАЦИЯ
# ============================================================

@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}), F.text)
async def reputation_command(message: Message):
    if not message.text:
        return

    if message.text.lower() == "+реп":
        if not message.reply_to_message:
            return

        target = message.reply_to_message.from_user
        if not target or target.id == message.from_user.id:
            return

        await db_execute(
            "UPDATE users SET reputation=reputation+1 WHERE user_id=?",
            (target.id,)
        )
        await message.reply("⭐ Репутация повышена.")

    elif message.text.lower() == "-реп":
        if not message.reply_to_message:
            return

        target = message.reply_to_message.from_user
        if not target or target.id == message.from_user.id:
            return

        await db_execute(
            "UPDATE users SET reputation=reputation-1 WHERE user_id=?",
            (target.id,)
        )
        await message.reply("Репутация снижена.")


# ============================================================
# ЖАЛОБЫ И АПЕЛЛЯЦИИ
# ============================================================

@dp.callback_query(F.data == "report")
async def report_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(Report.waiting)
    await call.message.answer(
        "Напиши ID участника и причину жалобы.\n"
        "Например: 123456789 — оскорбления."
    )
    await call.answer()


@dp.message(Report.waiting, F.text)
async def report_receive(message: Message, state: FSMContext):
    await db_execute("""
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
        f"🚨 Новая жалоба от {message.from_user.id}\n\n"
        f"{message.text}"
    )


@dp.callback_query(F.data == "appeal")
async def appeal_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(Appeal.waiting)
    await call.message.answer(
        "Напиши причину апелляции. "
        "Укажи, какое наказание хочешь обжаловать."
    )
    await call.answer()


@dp.message(Appeal.waiting, F.text)
async def appeal_receive(message: Message, state: FSMContext):
    await db_execute("""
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

@dp.callback_query(F.data == "admin_stats")
async def admin_stats(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    users = await db_one("SELECT COUNT(*) AS n FROM users")
    apps = await db_one(
        "SELECT COUNT(*) AS n FROM applications WHERE status='pending'"
    )
    warns = await db_one("SELECT COUNT(*) AS n FROM warns")

    await call.message.answer(
        "<b>📊 Статистика Апеласа</b>\n\n"
        f"Пользователей: {users['n']}\n"
        f"Заявок на рассмотрении: {apps['n']}\n"
        f"Всего варнов: {warns['n']}"
    )
    await call.answer()


@dp.callback_query(F.data == "admin_apps")
async def admin_apps(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    rows = await db_fetch(
        "SELECT * FROM applications WHERE status='pending' ORDER BY id DESC LIMIT 20"
    )

    if not rows:
        await call.message.answer("Новых заявок нет.")
        await call.answer()
        return

    for app in rows:
        answers = json.loads(app["answers"])
        await call.message.answer(
            f"<b>Заявка №{app['id']}</b>\n"
            f"ID: <code>{app['user_id']}</code>\n\n"
            f"{application_text(answers)}",
            reply_markup=application_admin_keyboard(app["id"])
        )

    await call.answer()


@dp.callback_query(F.data == "admin_reports")
async def admin_reports(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    rows = await db_fetch(
        "SELECT * FROM reports WHERE status='pending' ORDER BY id DESC LIMIT 20"
    )

    if not rows:
        await call.message.answer("Новых жалоб нет.")
    else:
        for row in rows:
            await call.message.answer(
                f"🚨 Жалоба №{row['id']}\n"
                f"От: {row['user_id']}\n"
                f"Текст: {row['reason']}"
            )

    await call.answer()


@dp.callback_query(F.data == "admin_appeals")
async def admin_appeals(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    rows = await db_fetch(
        "SELECT * FROM appeals WHERE status='pending' ORDER BY id DESC LIMIT 20"
    )

    if not rows:
        await call.message.answer("Новых апелляций нет.")
    else:
        for row in rows:
            await call.message.answer(
                f"⚖️ Апелляция №{row['id']}\n"
                f"От: {row['user_id']}\n"
                f"Текст: {row['reason']}"
            )

    await call.answer()


# ============================================================
# МУЗЫКА: ПОИСК И БИБЛИОТЕКА MP3
# ============================================================

@dp.callback_query(F.data == "music")
async def music_menu(call: CallbackQuery):
    await call.message.answer(
        "🎵 Напиши:\n"
        "найди трек название\n"
        "кинь трек название\n\n"
        "Также я могу отправлять MP3 из своей библиотеки."
    )
    await call.answer()


@dp.callback_query(F.data == "admin_music")
async def admin_music_menu(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    await call.message.answer(
        "Отправь MP3-файл с подписью:\n"
        "/addtrack Название исполнителя — трек"
    )
    await call.answer()


@dp.message(F.audio, F.caption.startswith("/addtrack"))
async def add_track(message: Message):
    if not is_admin(message.from_user.id):
        return

    title = message.caption.replace("/addtrack", "", 1).strip()

    if not title:
        title = message.audio.file_name or "Без названия"

    await db_execute("""
        INSERT INTO tracks(title, file_id, added_by)
        VALUES(?,?,?)
    """, (
        title,
        message.audio.file_id,
        message.from_user.id
    ))

    await message.answer(
        f"✅ Трек добавлен в библиотеку:\n{title}"
    )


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

        artists = ", ".join(
            artist.name for artist in track.artists
        )

        return {
            "title": track.title,
            "artists": artists,
            "url": f"https://music.yandex.ru/track/{track.id}"
        }

    except Exception:
        log.exception("Ошибка поиска Яндекс Музыки")
        return None


async def find_local_track(query):
    rows = await db_fetch(
        "SELECT * FROM tracks WHERE title LIKE ? LIMIT 1",
        (f"%{query}%",)
    )
    return rows[0] if rows else None


@dp.message(F.chat.type == ChatType.PRIVATE, F.text)
async def private_text(message: Message, state: FSMContext):
    current_state = await state.get_state()

    if current_state:
        return

    text = message.text.strip()
    lowered = text.lower()

    if lowered.startswith(("апелас найди трек", "найди трек",
                           "апелас кинь трек", "кинь трек")):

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
                "Яндекс не предоставляет этому боту MP3-файл "
                "для отправки. Это ссылка на найденный трек."
            )
        else:
            await message.answer(
                "Не удалось найти трек. Проверь название "
                "или добавь MP3 в библиотеку."
            )
        return

    if lowered.startswith("/addtrack"):
        await message.answer(
            "Прикрепи MP3 и напиши в подписи "
            "/addtrack Название трека."
        )
        return

    # ИИ-диалог в личных сообщениях
    answer = await ask_ai([
        {
            "role": "system",
            "content": (
                "Ты Апелас, дружелюбный Telegram-бот сообщества. "
                "Общайся естественно и коротко, преимущественно "
                "маленькими буквами. Не выдавай себя за человека."
            )
        },
        {"role": "user", "content": text}
    ])

    if answer:
        await message.answer(answer)
    else:
        await message.answer(
            "Сейчас не могу ответить. Попробуй немного позже."
        )


# ============================================================
# ГОЛОСОВЫЕ СООБЩЕНИЯ
# ============================================================

async def transcribe_voice(file_id):
    if not GROQ_API_KEY:
        return None

    try:
        file = await bot.get_file(file_id)
        file_data = await bot.download_file(file.file_path)

        headers = {
            "Authorization": f"Bearer {GROQ_API_KEY}"
        }

        form = aiohttp.FormData()
        form.add_field(
            "file",
            file_data.read(),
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
                    log.error("Groq error: %s", await response.text())
                    return None

                data = await response.json()
                return data.get("text")

    except Exception:
        log.exception("Ошибка распознавания голоса")
        return None


@dp.message(F.voice, F.chat.type == ChatType.PRIVATE)
async def voice_message(message: Message):
    await message.answer("🎙 Распознаю голосовое сообщение...")

    text = await transcribe_voice(message.voice.file_id)

    if not text:
        await message.answer(
            "Не получилось распознать голос. "
            "Проверь GROQ_API_KEY."
        )
        return

    answer = await ask_ai([
        {
            "role": "system",
            "content": (
                "Ты Апелас. Ответь коротко и естественно "
                "на сообщение пользователя."
            )
        },
        {"role": "user", "content": text}
    ])

    await message.answer(
        f"🎙 <i>Распознано:</i> {text}\n\n"
        f"{answer or 'Не удалось подготовить ответ.'}"
    )


# ============================================================
# АДМИНСКИЕ КОМАНДЫ
# ============================================================

@dp.message(Command("blacklist"))
async def blacklist_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.reply_to_message:
        await message.answer("Ответь на сообщение пользователя.")
        return

    target = message.reply_to_message.from_user

    await db_execute(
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

    await db_execute(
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
    rows = await db_fetch(
        "SELECT * FROM warns WHERE user_id=? ORDER BY id DESC",
        (target.id,)
    )

    if not rows:
        await message.answer("У участника нет варнов.")
        return

    text = f"<b>Варны пользователя {target.id}</b>\n\n"

    for i, row in enumerate(rows, 1):
        text += f"{i}. {row['reason']}\n"

    await message.answer(text)


# ============================================================
# ЗАЩИТА ОТ ПОВТОРНЫХ ВХОДОВ И ПРИВЕТСТВИЕ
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

    if CHAT_ID == 0:
        raise RuntimeError("Не задан COMMUNITY_CHAT_ID")

    await init_db()

    asyncio.create_task(join_approval_worker())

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
