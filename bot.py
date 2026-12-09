import asyncio
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton, ReplyKeyboardMarkup,
    KeyboardButton, ChatPermissions
)
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode


# =========================================================
# НАСТРОЙКИ
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
COMMUNITY_CHAT_ID = int(os.getenv("COMMUNITY_CHAT_ID", "0"))
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = os.getenv(
    "OPENROUTER_MODEL", "openai/gpt-4o-mini"
)

VOTING_MINUTES = int(os.getenv("VOTING_MINUTES", "30"))
WARN_LIMIT = int(os.getenv("WARN_LIMIT", "3"))
AUTO_MUTE_MINUTES = int(os.getenv("AUTO_MUTE_MINUTES", "60"))

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "community_bot.sqlite3"

STICKER_START = (
    "CAACAgIAAxkBAAFZB-drGa0itsj6Blvh49SkDpetJk_p9wAChJAAArIYwEi4foAj07bz4j0E"
)
STICKER_APPLICATION = (
    "CAACAgIAAxkBAAFZB-trGa5LrhPrUNLkRRomxOLi6nhCXAACPpgAAszkuUiURVHEESVqdj0E"
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("community-bot")

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN")
if not COMMUNITY_CHAT_ID:
    raise RuntimeError("Не задан COMMUNITY_CHAT_ID")


bot = Bot(
    BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
dp = Dispatcher(storage=MemoryStorage())


# =========================================================
# БАЗА ДАННЫХ
# =========================================================

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row

db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    name TEXT,
    reputation INTEGER DEFAULT 0,
    messages INTEGER DEFAULT 0,
    last_seen INTEGER DEFAULT 0,
    blacklisted INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    answers TEXT,
    message_id INTEGER,
    status TEXT DEFAULT 'voting',
    created INTEGER
);

CREATE TABLE IF NOT EXISTS votes (
    application_id INTEGER,
    voter_id INTEGER,
    vote INTEGER,
    PRIMARY KEY(application_id, voter_id)
);

CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    admin_id INTEGER,
    reason TEXT,
    created INTEGER
);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    text TEXT,
    status TEXT DEFAULT 'open',
    created INTEGER
);

CREATE TABLE IF NOT EXISTS appeals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    text TEXT,
    status TEXT DEFAULT 'open',
    created INTEGER
);
""")
db.commit()


def sql(query, params=(), fetch=False):
    cur = db.execute(query, params)
    db.commit()
    if fetch:
        return cur.fetchall()
    return cur.lastrowid


def is_admin(user_id):
    return user_id in ADMIN_IDS


def register_user(user):
    sql(
        """INSERT OR IGNORE INTO users(user_id, name)
           VALUES(?, ?)""",
        (user.id, user.full_name)
    )
    sql(
        "UPDATE users SET name=? WHERE user_id=?",
        (user.full_name, user.id)
    )


def main_menu(user_id):
    rows = [
        [KeyboardButton(text="📝 Подать заявку")],
        [KeyboardButton(text="🤖 Общение с ИИ")],
        [KeyboardButton(text="📢 Жалоба"), KeyboardButton(text="⚖️ Апелляция")],
        [KeyboardButton(text="⭐ Репутация"), KeyboardButton(text="ℹ️ Помощь")]
    ]

    if is_admin(user_id):
        rows.append([KeyboardButton(text="🛠 Панель администратора")])

    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True
    )


def admin_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📋 Заявки"), KeyboardButton(text="📊 Статистика")],
            [KeyboardButton(text="📢 Жалобы"), KeyboardButton(text="⚖️ Апелляции")],
            [KeyboardButton(text="🔗 Новая ссылка")],
            [KeyboardButton(text="⬅️ Главное меню")]
        ],
        resize_keyboard=True
    )


# =========================================================
# ПЕЧАТЬ / ИМИТАЦИЯ НАБОРА
# =========================================================

async def send_animated(message, text, delay=0.025):
    await bot.send_chat_action(message.chat.id, "typing")
    await asyncio.sleep(min(len(text) * delay, 2.5))
    await message.answer(text)


# =========================================================
# СОСТОЯНИЯ АНКЕТЫ И ОБРАЩЕНИЙ
# =========================================================

QUESTIONS = [
    "Как тебя зовут и как к тебе обращаться?",
    "Сколько тебе лет?",
    "Из какого ты города и страны?",
    "Какие у тебя интересы и увлечения?",
    "Почему ты хочешь вступить в наше комьюнити?",
    "Какую активность планируешь проявлять?",
    "Был ли у тебя опыт в других сообществах?",
    "Как ты обычно решаешь конфликты?",
    "Чем ты можешь быть полезен комьюнити?",
    "Есть ли у тебя знакомые в нашем комьюнити?"
]


class ApplicationState(StatesGroup):
    answering = State()


class TextState(StatesGroup):
    report = State()
    appeal = State()


application_data = {}


# =========================================================
# СТАРТ И МЕНЮ
# =========================================================

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    register_user(message.from_user)

    try:
        await message.answer_sticker(STICKER_START)
    except Exception:
        log.exception("Не удалось отправить стартовый стикер")

    await send_animated(
        message,
        f"Привет, {message.from_user.first_name}! 👋\n\n"
        "Добро пожаловать! Выбирай нужный раздел в меню."
    )
    await message.answer(
        "Главное меню:",
        reply_markup=main_menu(message.from_user.id)
    )


@dp.message(F.text == "ℹ️ Помощь")
async def help_button(message: Message):
    await message.answer(
        "ℹ️ <b>Помощь</b>\n\n"
        "📝 Подать заявку — заполнить анкету.\n"
        "🤖 Общение с ИИ — перейти к личному общению с ботом.\n"
        "📢 Жалоба — сообщить администрации о проблеме.\n"
        "⚖️ Апелляция — обжаловать наказание.\n"
        "⭐ Репутация — посмотреть свою репутацию.\n\n"
        "В групповом чате можно обратиться к боту по имени, "
        "упомянуть его или ответить на его сообщение."
    )


@dp.message(F.text == "🛠 Панель администратора")
async def admin_panel(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("Панель администратора:", reply_markup=admin_menu())


@dp.message(F.text == "⬅️ Главное меню")
async def back_menu(message: Message):
    await message.answer(
        "Главное меню:",
        reply_markup=main_menu(message.from_user.id)
    )


# =========================================================
# ЗАЯВКИ
# =========================================================

@dp.message(F.text == "📝 Подать заявку")
async def application_start(message: Message, state: FSMContext):
    register_user(message.from_user)

    row = sql(
        "SELECT blacklisted FROM users WHERE user_id=?",
        (message.from_user.id,),
        fetch=True
    )
    if row and row[0]["blacklisted"]:
        await message.answer("⛔ Тебе запрещено подавать заявки.")
        return

    active = sql(
        """SELECT id FROM applications
           WHERE user_id=? AND status='voting'""",
        (message.from_user.id,),
        fetch=True
    )
    if active:
        await message.answer("У тебя уже есть заявка на рассмотрении.")
        return

    application_data[message.from_user.id] = []
    await state.set_state(ApplicationState.answering)
    await state.update_data(question=0)

    await message.answer(
        "📝 Начинаем заполнение анкеты.\n\n"
        f"<b>Вопрос 1 из {len(QUESTIONS)}</b>\n{QUESTIONS[0]}"
    )


@dp.message(ApplicationState.answering)
async def application_answer(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Пожалуйста, отправь ответ текстом.")
        return

    data = await state.get_data()
    number = data.get("question", 0)

    answers = application_data.setdefault(message.from_user.id, [])
    answers.append(message.text.strip())

    number += 1

    if number < len(QUESTIONS):
        await state.update_data(question=number)
        await message.answer(
            f"<b>Вопрос {number + 1} из {len(QUESTIONS)}</b>\n"
            f"{QUESTIONS[number]}"
        )
        return

    await state.clear()
    application_data.pop(message.from_user.id, None)

    formatted = []
    for i, (question, answer) in enumerate(zip(QUESTIONS, answers), 1):
        formatted.append(
            f"<b>{i}. {question}</b>\n{answer}"
        )

    text = (
        "📩 <b>ВНИМАНИЕ! НОВАЯ ЗАЯВКА</b>\n\n"
        f"<b>Кандидат:</b> {message.from_user.full_name}\n"
        f"<b>ID:</b> <code>{message.from_user.id}</code>\n\n"
        + "\n\n".join(formatted)
        + "\n\n🗳 <b>Голосование длится 30 минут.</b>"
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="👍 Берём (0)",
                callback_data="vote:0:1"
            ),
            InlineKeyboardButton(
                text="👎 Не нужен (0)",
                callback_data="vote:0:-1"
            )
        ]
    ])

    sent = await bot.send_message(
        COMMUNITY_CHAT_ID,
        text,
        reply_markup=keyboard
    )

    app_id = sql(
        """INSERT INTO applications
           (user_id, answers, message_id, created)
           VALUES (?, ?, ?, ?)""",
        (
            message.from_user.id,
            "\n".join(answers),
            sent.message_id,
            int(time.time())
        )
    )

    keyboard.inline_keyboard[0][0].callback_data = f"vote:{app_id}:1"
    keyboard.inline_keyboard[0][1].callback_data = f"vote:{app_id}:-1"

    await bot.edit_message_reply_markup(
        COMMUNITY_CHAT_ID,
        sent.message_id,
        reply_markup=keyboard
    )

    try:
        await message.answer_sticker(STICKER_APPLICATION)
    except Exception:
        log.exception("Не удалось отправить стикер заявки")

    await message.answer(
        "✅ Заявка отправлена, ожидай одобрения — "
        "мы отправили заявку в чат комьюнити.",
        reply_markup=main_menu(message.from_user.id)
    )

    asyncio.create_task(close_application(app_id))


async def close_application(app_id):
    await asyncio.sleep(VOTING_MINUTES * 60)

    app = sql(
        "SELECT * FROM applications WHERE id=?",
        (app_id,),
        fetch=True
    )
    if not app or app[0]["status"] != "voting":
        return

    votes = sql(
        """SELECT vote, COUNT(*) AS amount FROM votes
           WHERE application_id=? GROUP BY vote""",
        (app_id,),
        fetch=True
    )

    positive = sum(x["amount"] for x in votes if x["vote"] == 1)
    negative = sum(x["amount"] for x in votes if x["vote"] == -1)

    accepted = positive > negative
    status = "accepted" if accepted else "rejected"

    sql(
        "UPDATE applications SET status=? WHERE id=?",
        (status, app_id)
    )

    user_id = app[0]["user_id"]

    if accepted:
        try:
            invite = await bot.create_chat_invite_link(
                COMMUNITY_CHAT_ID,
                member_limit=1,
                expire_date=datetime.now(timezone.utc) + timedelta(days=1)
            )
            await bot.send_message(
                user_id,
                f"🎉 Твою заявку одобрили!\n\nВот твоя одноразовая ссылка:\n"
                f"{invite.invite_link}"
            )
        except Exception:
            log.exception("Не удалось отправить приглашение кандидату")
            try:
                await bot.send_message(
                    user_id,
                    "🎉 Твою заявку одобрили! Напиши администрации, "
                    "чтобы получить приглашение."
                )
            except Exception:
                pass
    else:
        try:
            await bot.send_message(
                user_id,
                "К сожалению, твою заявку не одобрили."
            )
        except Exception:
            pass

    try:
        await bot.send_message(
            COMMUNITY_CHAT_ID,
            f"🏁 Голосование по заявке #{app_id} завершено.\n"
            f"👍 За: {positive}\n👎 Против: {negative}\n"
            f"Результат: {'одобрена' if accepted else 'отклонена'}."
        )
    except Exception:
        log.exception("Не удалось отправить результат голосования")


@dp.callback_query(F.data.startswith("vote:"))
async def vote_handler(callback: CallbackQuery):
    try:
        _, app_id, vote = callback.data.split(":")
        app_id = int(app_id)
        vote = int(vote)
    except Exception:
        await callback.answer("Ошибка голосования.", show_alert=True)
        return

    if callback.from_user.id in ADMIN_IDS:
        pass

    app = sql(
        "SELECT * FROM applications WHERE id=?",
        (app_id,),
        fetch=True
    )
    if not app or app[0]["status"] != "voting":
        await callback.answer("Голосование уже завершено.", show_alert=True)
        return

    if callback.from_user.id == app[0]["user_id"]:
        await callback.answer("Нельзя голосовать за свою заявку.", show_alert=True)
        return

    if callback.message.chat.id != COMMUNITY_CHAT_ID:
        await callback.answer("Голосовать можно только в комьюнити.")
        return

    existing = sql(
        """SELECT vote FROM votes
           WHERE application_id=? AND voter_id=?""",
        (app_id, callback.from_user.id),
        fetch=True
    )
    if existing:
        await callback.answer("Ты уже проголосовал.", show_alert=True)
        return

    sql(
        """INSERT INTO votes(application_id, voter_id, vote)
           VALUES(?, ?, ?)""",
        (app_id, callback.from_user.id, vote)
    )

    votes = sql(
        """SELECT vote, COUNT(*) AS amount FROM votes
           WHERE application_id=? GROUP BY vote""",
        (app_id,),
        fetch=True
    )
    positive = sum(x["amount"] for x in votes if x["vote"] == 1)
    negative = sum(x["amount"] for x in votes if x["vote"] == -1)

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"👍 Берём ({positive})",
                callback_data=f"vote:{app_id}:1"
            ),
            InlineKeyboardButton(
                text=f"👎 Не нужен ({negative})",
                callback_data=f"vote:{app_id}:-1"
            )
        ]
    ])

    await callback.message.edit_reply_markup(reply_markup=keyboard)
    await callback.answer("Твой голос учтён!")


# =========================================================
# ЖАЛОБЫ И АПЕЛЛЯЦИИ
# =========================================================

@dp.message(F.text == "📢 Жалоба")
async def report_start(message: Message, state: FSMContext):
    await state.set_state(TextState.report)
    await message.answer("Опиши свою жалобу одним сообщением.")


@dp.message(TextState.report)
async def report_receive(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Отправь жалобу текстом.")
        return

    sql(
        "INSERT INTO reports(user_id, text, created) VALUES(?, ?, ?)",
        (message.from_user.id, message.text, int(time.time()))
    )
    await state.clear()
    await message.answer("✅ Жалоба отправлена администрации.")


@dp.message(F.text == "⚖️ Апелляция")
async def appeal_start(message: Message, state: FSMContext):
    await state.set_state(TextState.appeal)
    await message.answer("Опиши, какое наказание хочешь обжаловать и почему.")


@dp.message(TextState.appeal)
async def appeal_receive(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Отправь апелляцию текстом.")
        return

    sql(
        "INSERT INTO appeals(user_id, text, created) VALUES(?, ?, ?)",
        (message.from_user.id, message.text, int(time.time()))
    )
    await state.clear()
    await message.answer("✅ Апелляция отправлена администрации.")


# =========================================================
# РЕПУТАЦИЯ И СТАТИСТИКА
# =========================================================

@dp.message(F.text == "⭐ Репутация")
async def reputation(message: Message):
    row = sql(
        "SELECT reputation FROM users WHERE user_id=?",
        (message.from_user.id,),
        fetch=True
    )
    score = row[0]["reputation"] if row else 0
    await message.answer(f"⭐ Твоя репутация: {score}")


@dp.message(Command("rep"))
async def reputation_command(message: Message):
    if not message.reply_to_message:
        await message.answer("Ответь на сообщение пользователя командой /rep.")
        return

    target = message.reply_to_message.from_user
    if target.is_bot or target.id == message.from_user.id:
        await message.answer("Нельзя изменить репутацию этому пользователю.")
        return

    register_user(target)
    sql(
        "UPDATE users SET reputation=reputation+1 WHERE user_id=?",
        (target.id,)
    )
    await message.answer(f"⭐ Репутация пользователя {target.full_name} повышена.")


@dp.message(F.text == "📊 Статистика")
async def stats_button(message: Message):
    if not is_admin(message.from_user.id):
        return

    users = sql("SELECT COUNT(*) AS n FROM users", fetch=True)[0]["n"]
    apps = sql("SELECT COUNT(*) AS n FROM applications", fetch=True)[0]["n"]
    reports = sql(
        "SELECT COUNT(*) AS n FROM reports WHERE status='open'",
        fetch=True
    )[0]["n"]

    await message.answer(
        f"📊 <b>Статистика</b>\n\n"
        f"Пользователей: {users}\n"
        f"Заявок всего: {apps}\n"
        f"Открытых жалоб: {reports}"
    )


# =========================================================
# АДМИНСКИЕ СПИСКИ
# =========================================================

@dp.message(F.text == "📋 Заявки")
async def admin_applications(message: Message):
    if not is_admin(message.from_user.id):
        return

    rows = sql(
        "SELECT * FROM applications ORDER BY id DESC LIMIT 15",
        fetch=True
    )
    if not rows:
        await message.answer("Заявок пока нет.")
        return

    for app in rows:
        await message.answer(
            f"Заявка #{app['id']}\n"
            f"Пользователь: <code>{app['user_id']}</code>\n"
            f"Статус: {app['status']}"
        )


@dp.message(F.text == "📢 Жалобы")
async def admin_reports(message: Message):
    if not is_admin(message.from_user.id):
        return

    rows = sql(
        "SELECT * FROM reports WHERE status='open' ORDER BY id DESC LIMIT 15",
        fetch=True
    )
    if not rows:
        await message.answer("Открытых жалоб нет.")
        return

    for row in rows:
        await message.answer(
            f"Жалоба #{row['id']}\n"
            f"От: <code>{row['user_id']}</code>\n"
            f"{row['text']}\n\n"
            f"/closereport {row['id']}"
        )


@dp.message(F.text == "⚖️ Апелляции")
async def admin_appeals(message: Message):
    if not is_admin(message.from_user.id):
        return

    rows = sql(
        "SELECT * FROM appeals WHERE status='open' ORDER BY id DESC LIMIT 15",
        fetch=True
    )
    if not rows:
        await message.answer("Открытых апелляций нет.")
        return

    for row in rows:
        await message.answer(
            f"Апелляция #{row['id']}\n"
            f"От: <code>{row['user_id']}</code>\n"
            f"{row['text']}\n\n"
            f"/closeappeal {row['id']}"
        )


@dp.message(Command("closereport"))
async def close_report(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /closereport ID")
        return
    sql(
        "UPDATE reports SET status='closed' WHERE id=?",
        (int(parts[1]),)
    )
    await message.answer("Жалоба закрыта.")


@dp.message(Command("closeappeal"))
async def close_appeal(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /closeappeal ID")
        return
    sql(
        "UPDATE appeals SET status='closed' WHERE id=?",
        (int(parts[1]),)
    )
    await message.answer("Апелляция закрыта.")


# =========================================================
# ССЫЛКИ-ПРИГЛАШЕНИЯ
# =========================================================

@dp.message(F.text == "🔗 Новая ссылка")
async def new_invite_button(message: Message):
    if not is_admin(message.from_user.id):
        return

    try:
        invite = await bot.create_chat_invite_link(
            COMMUNITY_CHAT_ID,
            member_limit=1,
            expire_date=datetime.now(timezone.utc) + timedelta(days=1)
        )
        await message.answer(
            f"🔗 Одноразовая ссылка:\n{invite.invite_link}"
        )
    except Exception as e:
        await message.answer(f"Не удалось создать ссылку: {e}")


# =========================================================
# МОДЕРАЦИЯ ОТВЕТОМ НА СООБЩЕНИЕ
# =========================================================

def parse_duration(value):
    match = re.fullmatch(r"(\d+)(м|мин|ч|д)", value.lower())
    if not match:
        return None

    amount = int(match.group(1))
    unit = match.group(2)

    multiplier = {
        "м": 60,
        "мин": 60,
        "ч": 3600,
        "д": 86400
    }[unit]

    return amount * multiplier


@dp.message(F.chat.id == COMMUNITY_CHAT_ID, F.reply_to_message)
async def moderation_reply(message: Message):
    if not is_admin(message.from_user.id):
        return

    target = message.reply_to_message.from_user
    if not target or target.is_bot:
        return

    text = (message.text or "").strip()
    parts = text.split(maxsplit=2)
    command = parts[0].lower() if parts else ""
    reason = parts[1] if len(parts) > 1 else "Без причины"

    try:
        if command in ("бан", "банить"):
            await bot.ban_chat_member(COMMUNITY_CHAT_ID, target.id)
            await message.reply(f"🔨 {target.full_name} заблокирован. Причина: {reason}")

        elif command in ("разбан", "разбанить"):
            await bot.unban_chat_member(
                COMMUNITY_CHAT_ID,
                target.id,
                only_if_banned=True
            )
            await message.reply(f"Разбанен: {target.full_name}")

        elif command == "мут":
            seconds = parse_duration(reason)
            if seconds is None:
                seconds = 3600
                reason = "60м"

            until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
            await bot.restrict_chat_member(
                COMMUNITY_CHAT_ID,
                target.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until
            )
            await message.reply(f"🔇 {target.full_name} получил мут на {reason}.")

        elif command == "размут":
            await bot.restrict_chat_member(
                COMMUNITY_CHAT_ID,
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
            await message.reply(f"🔊 Мут снят с {target.full_name}.")

        elif command == "варн":
            sql(
                "INSERT INTO warnings(user_id, admin_id, reason, created) VALUES(?, ?, ?, ?)",
                (target.id, message.from_user.id, reason, int(time.time()))
            )
            count = sql(
                "SELECT COUNT(*) AS n FROM warnings WHERE user_id=?",
                (target.id,),
                fetch=True
            )[0]["n"]

            await message.reply(
                f"⚠️ Предупреждение {target.full_name}: {reason}\n"
                f"Всего предупреждений: {count}/{WARN_LIMIT}"
            )

            if count >= WARN_LIMIT:
                until = datetime.now(timezone.utc) + timedelta(
                    minutes=AUTO_MUTE_MINUTES
                )
                await bot.restrict_chat_member(
                    COMMUNITY_CHAT_ID,
                    target.id,
                    permissions=ChatPermissions(can_send_messages=False),
                    until_date=until
                )
                await message.reply(
                    f"Автоматический мут на {AUTO_MUTE_MINUTES} минут."
                )

        elif command == "снятьварн":
            row = sql(
                """SELECT id FROM warnings WHERE user_id=?
                   ORDER BY id DESC LIMIT 1""",
                (target.id,),
                fetch=True
            )
            if row:
                sql("DELETE FROM warnings WHERE id=?", (row[0]["id"],))
                await message.reply("Последнее предупреждение снято.")
            else:
                await message.reply("У пользователя нет предупреждений.")

    except Exception as e:
        log.exception("Ошибка модерации")
        await message.reply(f"Ошибка Telegram: {e}")


# =========================================================
# ИИ: OPENROUTER
# =========================================================

AI_SYSTEM_PROMPT = """
Ты — дружелюбный ИИ-бот Telegram-комьюнити.
Общайся естественно, с юмором, можешь поддержать разговор.
Не осуждай пользователя за мат и не требуй формального общения.
Отвечай на русском, если пользователь пишет по-русски.
Не притворяйся человеком и не выдумывай факты.
"""


async def ask_ai(text, history=None):
    if not OPENROUTER_API_KEY:
        return "ИИ пока не настроен: администратор не добавил OPENROUTER_API_KEY."

    messages = [{"role": "system", "content": AI_SYSTEM_PROMPT}]

    if history:
        messages.extend(history[-8:])

    messages.append({"role": "user", "content": text})

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://railway.app",
        "X-Title": "Community Telegram Bot"
    }

    payload = {
        "model": OPENROUTER_MODEL,
        "messages": messages,
        "temperature": 0.8,
        "max_tokens": 700
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=60)
        ) as response:
            data = await response.json()

            if response.status != 200:
                log.error("OpenRouter error: %s", data)
                return "Не получилось получить ответ от ИИ. Попробуй чуть позже."

            try:
                return data["choices"][0]["message"]["content"].strip()
            except Exception:
                return "ИИ вернул непонятный ответ. Попробуй ещё раз."


# Простая память диалогов в оперативной памяти
ai_history = {}


@dp.message(F.text == "🤖 Общение с ИИ")
async def ai_private_start(message: Message):
    await message.answer(
        "🤖 Можешь писать мне здесь обычными сообщениями. "
        "Я отвечу на вопросы и поддержу разговор."
    )


async def handle_ai_message(message: Message, prompt: str):
    user_id = message.from_user.id
    history = ai_history.setdefault(user_id, [])

    await bot.send_chat_action(message.chat.id, "typing")
    answer = await ask_ai(prompt, history)

    history.append({"role": "user", "content": prompt})
    history.append({"role": "assistant", "content": answer})
    ai_history[user_id] = history[-12:]

    await send_animated(message, answer)


# =========================================================
# ГОЛОСОВЫЕ: РАСПОЗНАВАНИЕ ЧЕРЕЗ OPENROUTER
# =========================================================

async def transcribe_voice(file_id):
    if not OPENROUTER_API_KEY:
        return None

    file = await bot.get_file(file_id)
    if not file.file_path:
        return None

    file_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file.file_path}"

    async with aiohttp.ClientSession() as session:
        async with session.get(file_url) as response:
            audio_data = await response.read()

    form = aiohttp.FormData()
    form.add_field(
        "file",
        audio_data,
        filename="voice.ogg",
        content_type="audio/ogg"
    )
    form.add_field("model", "openai/whisper-large-v3")

    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}"}

    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://openrouter.ai/api/v1/audio/transcriptions",
            headers=headers,
            data=form,
            timeout=aiohttp.ClientTimeout(total=90)
        ) as response:
            data = await response.json()
            if response.status != 200:
                log.error("Transcription error: %s", data)
                return None
            return data.get("text")


@dp.message(F.voice)
async def voice_message(message: Message):
    if message.chat.type == ChatType.GROUP or message.chat.type == ChatType.SUPERGROUP:
        await message.answer("🎤 Сейчас попробую распознать голосовое...")
    else:
        await message.answer("🎤 Распознаю голосовое...")

    try:
        recognized = await transcribe_voice(message.voice.file_id)
        if not recognized:
            await message.answer("Не получилось распознать голосовое.")
            return

        await message.answer(f"📝 Я услышал:\n{recognized}")
        await handle_ai_message(message, recognized)

    except Exception:
        log.exception("Ошибка обработки голосового")
        await message.answer("Ошибка обработки голосового сообщения.")


# =========================================================
# УЧЁТ АКТИВНОСТИ И ПРИВЕТСТВИЕ
# =========================================================

@dp.message(F.new_chat_members)
async def welcome_new_members(message: Message):
    for member in message.new_chat_members:
        if member.is_bot:
            continue
        register_user(member)
        await message.answer(
            f"👋 Добро пожаловать, {member.mention_html()}! "
            "Рады видеть тебя в комьюнити."
        )


# =========================================================
# ГРУППОВЫЕ СООБЩЕНИЯ, АНТИССПАМ И ИИ
# =========================================================

BOT_USERNAME = None


@dp.message(F.chat.id == COMMUNITY_CHAT_ID)
async def group_messages(message: Message):
    if not message.from_user or message.from_user.is_bot:
        return

    register_user(message.from_user)

    sql(
        """UPDATE users SET messages=messages+1, last_seen=?
           WHERE user_id=?""",
        (int(time.time()), message.from_user.id)
    )

    if not message.text:
        return

    text = message.text.strip()

    # Простая блокировка ссылок для обычных участников
    if not is_admin(message.from_user.id):
        if re.search(r"(https?://|t\.me/|www\.)", text, re.I):
            try:
                await message.delete()
                await message.answer(
                    f"{message.from_user.mention_html()}, ссылки запрещены."
                )
            except Exception:
                log.exception("Не удалось удалить сообщение со ссылкой")
            return

    # Бот отвечает, если его упомянули, ответили на него
    # или написали слово "бот" в начале сообщения.
    mentioned = False

    if BOT_USERNAME:
        mentioned = f"@{BOT_USERNAME.lower()}" in text.lower()

    replied_to_bot = (
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == (await bot.me()).id
    )

    starts_with_bot = bool(re.match(r"^бот[\s,:!?.-]+", text, re.I))

    if mentioned or replied_to_bot or starts_with_bot:
        prompt = text

        if BOT_USERNAME:
            prompt = prompt.replace(f"@{BOT_USERNAME}", "")

        prompt = re.sub(r"^бот[\s,:!?.-]+", "", prompt, flags=re.I).strip()

        if not prompt and message.reply_to_message:
            prompt = message.reply_to_message.text or "Ответь на моё сообщение."

        if prompt:
            await handle_ai_message(message, prompt)


# =========================================================
# ЛИЧНЫЕ СООБЩЕНИЯ ДЛЯ ИИ
# =========================================================

@dp.message(F.chat.type == ChatType.PRIVATE, F.text)
async def private_ai_messages(message: Message, state: FSMContext):
    current_state = await state.get_state()
    if current_state:
        return

    if (message.text or "").startswith("/"):
        return

    if message.text in (
        "📝 Подать заявку", "🤖 Общение с ИИ",
        "📢 Жалоба", "⚖️ Апелляция",
        "⭐ Репутация", "ℹ️ Помощь",
        "🛠 Панель администратора"
    ):
        return

    await handle_ai_message(message, message.text)


# =========================================================
# ЗАПУСК
# =========================================================

async def main():
    global BOT_USERNAME

    me = await bot.get_me()
    BOT_USERNAME = me.username

    log.info("Бот запущен: @%s", BOT_USERNAME)

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
