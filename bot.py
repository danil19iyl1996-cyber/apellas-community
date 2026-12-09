import asyncio
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from html import escape

import aiohttp

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.client.default import DefaultBotProperties
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ChatPermissions,
)


# =========================================================
# 1. НАСТРОЙКИ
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
    "OPENROUTER_MODEL",
    "openai/gpt-4o-mini"
)

# Необязательно. Нужен для распознавания голосовых.
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")

VOTING_MINUTES = int(os.getenv("VOTING_MINUTES", "30"))
WARN_LIMIT = int(os.getenv("WARN_LIMIT", "3"))
AUTO_MUTE_MINUTES = int(os.getenv("AUTO_MUTE_MINUTES", "60"))

BLOCK_LINKS = os.getenv("BLOCK_LINKS", "true").lower() == "true"

FORBIDDEN_WORDS = [
    x.strip().lower()
    for x in os.getenv("FORBIDDEN_WORDS", "").split(",")
    if x.strip()
]

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = os.getenv(
    "DB_PATH",
    str(DATA_DIR / "community_bot.sqlite3")
)

# Стикер при старте
STICKER_START = (
    "CAACAgIAAxkBAAFZB-drGa0itsj6Blvh49SkDpetJk_p9wAChJAAArIYwEi4foAj07bz4j0E"
)

# Стикер после подачи заявки
STICKER_APPLICATION = (
    "CAACAgIAAxkBAAFZB-trGa5LrhPrUNLkRRomxOLi6nhCXAACPpgAAszkuUiURVHEESVqdj0E"
)

if not BOT_TOKEN:
    raise RuntimeError("В Railway не задан BOT_TOKEN")

if not COMMUNITY_CHAT_ID:
    raise RuntimeError("В Railway не задан COMMUNITY_CHAT_ID")


# =========================================================
# 2. ЗАПУСК
# =========================================================

logging.basicConfig(level=logging.INFO)

log = logging.getLogger("APELLAS")

bot = Bot(
    BOT_TOKEN,
    default=DefaultBotProperties(
        parse_mode=ParseMode.HTML
    )
)

dp = Dispatcher(storage=MemoryStorage())

BOT_ID = None
BOT_USERNAME = None

db = sqlite3.connect(
    DB_PATH,
    check_same_thread=False
)

db.row_factory = sqlite3.Row


# =========================================================
# 3. БАЗА ДАННЫХ
# =========================================================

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
    created INTEGER,
    notified INTEGER DEFAULT 0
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

CREATE TABLE IF NOT EXISTS ai_history (
    user_id INTEGER PRIMARY KEY,
    history TEXT
);
""")

# Миграция старой базы
columns = {
    row["name"]
    for row in db.execute(
        "PRAGMA table_info(applications)"
    ).fetchall()
}

if "notified" not in columns:
    db.execute(
        "ALTER TABLE applications ADD COLUMN notified INTEGER DEFAULT 0"
    )

db.commit()


def sql(query, params=(), fetch=False):
    cur = db.execute(query, params)
    db.commit()

    if fetch:
        return cur.fetchall()

    return cur.lastrowid


def register_user(user):
    sql(
        """
        INSERT INTO users(user_id, name)
        VALUES(?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET name=excluded.name
        """,
        (user.id, user.full_name)
    )


def is_admin(user_id):
    return user_id in ADMIN_IDS


def is_blacklisted(user_id):
    result = sql(
        "SELECT blacklisted FROM users WHERE user_id=?",
        (user_id,),
        fetch=True
    )

    return bool(result and result[0]["blacklisted"])


# =========================================================
# 4. МЕНЮ
# =========================================================

def main_menu(user_id):
    buttons = [
        [KeyboardButton(text="📝 Подать заявку")],
        [KeyboardButton(text="🤖 Общение с ИИ")],
        [
            KeyboardButton(text="📢 Жалоба"),
            KeyboardButton(text="⚖️ Апелляция")
        ],
        [
            KeyboardButton(text="⭐ Репутация"),
            KeyboardButton(text="ℹ️ Помощь")
        ]
    ]

    if is_admin(user_id):
        buttons.append([
            KeyboardButton(text="🛠 Панель администратора")
        ])

    return ReplyKeyboardMarkup(
        keyboard=buttons,
        resize_keyboard=True
    )


def admin_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="📋 Заявки"),
                KeyboardButton(text="📊 Статистика")
            ],
            [
                KeyboardButton(text="📢 Жалобы"),
                KeyboardButton(text="⚖️ Апелляции")
            ],
            [
                KeyboardButton(text="🔗 Новая ссылка"),
                KeyboardButton(text="🚫 Чёрный список")
            ],
            [KeyboardButton(text="⬅️ Главное меню")]
        ],
        resize_keyboard=True
    )


# =========================================================
# 5. АНИМАЦИЯ ПЕЧАТИ
# =========================================================

async def send_animated(message, text):
    try:
        await bot.send_chat_action(
            message.chat.id,
            "typing"
        )
    except Exception:
        pass

    await asyncio.sleep(
        min(len(text) * 0.008, 1.5)
    )

    await message.answer(text)


# =========================================================
# 6. СОСТОЯНИЯ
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


# =========================================================
# 7. СТАРТ
# =========================================================

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()

    register_user(message.from_user)

    try:
        await message.answer_sticker(STICKER_START)
    except Exception:
        log.exception("Ошибка стартового стикера")

    await send_animated(
        message,
        f"привет {escape(message.from_user.first_name)} 👋\n\n"
        "добро пожаловать в apellas community"
    )

    await message.answer(
        "выбирай нужный раздел 👇",
        reply_markup=main_menu(message.from_user.id)
    )


@dp.message(F.text == "ℹ️ Помощь")
async def help_handler(message: Message):
    await message.answer(
        "ℹ️ <b>помощь</b>\n\n"
        "📝 подать заявку — заполнить анкету\n"
        "🤖 общение с ии — поговорить с ботом\n"
        "📢 жалоба — написать администрации\n"
        "⚖️ апелляция — обжаловать наказание\n"
        "⭐ репутация — посмотреть репутацию\n\n"
        "в группе можешь написать «апелас привет» "
        "или ответить на сообщение бота"
    )


@dp.message(F.text == "🛠 Панель администратора")
async def admin_panel(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        "🛠 панель администратора",
        reply_markup=admin_menu()
    )


@dp.message(F.text == "⬅️ Главное меню")
async def back_menu(message: Message):
    await message.answer(
        "главное меню",
        reply_markup=main_menu(message.from_user.id)
    )


# =========================================================
# 8. ЗАЯВКИ
# =========================================================

@dp.message(F.text == "📝 Подать заявку")
async def application_start(message: Message, state: FSMContext):
    register_user(message.from_user)

    if is_blacklisted(message.from_user.id):
        await message.answer(
            "⛔ тебе запрещено подавать заявки"
        )
        return

    active = sql(
        """
        SELECT id FROM applications
        WHERE user_id=? AND status='voting'
        """,
        (message.from_user.id,),
        fetch=True
    )

    if active:
        await message.answer(
            "у тебя уже есть заявка на рассмотрении"
        )
        return

    await state.set_state(ApplicationState.answering)

    await state.update_data(
        question=0,
        answers=[]
    )

    await message.answer(
        "<b>начинаем заполнение анкеты</b>\n\n"
        f"<b>вопрос 1 из 10</b>\n{QUESTIONS[0]}"
    )


@dp.message(ApplicationState.answering)
async def application_answer(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("ответь пожалуйста текстом")
        return

    data = await state.get_data()

    number = data.get("question", 0)
    answers = data.get("answers", [])

    answers.append(message.text.strip())
    number += 1

    if number < len(QUESTIONS):
        await state.update_data(
            question=number,
            answers=answers
        )

        await message.answer(
            f"<b>вопрос {number + 1} из 10</b>\n"
            f"{QUESTIONS[number]}"
        )
        return

    await state.clear()

    # Формируем анкету
    formatted = []

    for i, (question, answer) in enumerate(
        zip(QUESTIONS, answers),
        1
    ):
        formatted.append(
            f"<b>{i}. {escape(question)}</b>\n"
            f"{escape(answer)}"
        )

    application_text = (
        "📩 <b>ВНИМАНИЕ! НОВАЯ ЗАЯВКА</b>\n\n"
        f"<b>Кандидат:</b> {escape(message.from_user.full_name)}\n"
        f"<b>ID:</b> <code>{message.from_user.id}</code>\n\n"
        + "\n\n".join(formatted)
        + "\n\n🗳 <b>Голосование длится 30 минут.</b>"
    )

    # Сначала создаём заявку в БД
    app_id = sql(
        """
        INSERT INTO applications
        (user_id, answers, created)
        VALUES (?, ?, ?)
        """,
        (
            message.from_user.id,
            "\n".join(answers),
            int(time.time())
        )
    )

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="👍 Берём (0)",
                    callback_data=f"vote:{app_id}:1"
                ),
                InlineKeyboardButton(
                    text="👎 Не нужен (0)",
                    callback_data=f"vote:{app_id}:-1"
                )
            ]
        ]
    )

    # Отправляем в группу
    try:
        sent = await bot.send_message(
            COMMUNITY_CHAT_ID,
            application_text,
            reply_markup=keyboard
        )

        sql(
            "UPDATE applications SET message_id=? WHERE id=?",
            (sent.message_id, app_id)
        )

    except Exception:
        log.exception("Ошибка отправки заявки в группу")

        sql(
            "UPDATE applications SET status='error' WHERE id=?",
            (app_id,)
        )

        await message.answer(
            "⚠️ не получилось отправить заявку в комьюнити. "
            "попробуй позже"
        )
        return

    # Отправляем копию администраторам
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                "📩 <b>НОВАЯ ЗАЯВКА</b>\n\n"
                + application_text
            )
        except Exception:
            log.warning(
                "Администратор %s не открыл личный чат с ботом",
                admin_id
            )

    # Подтверждение пользователю
    try:
        await message.answer_sticker(STICKER_APPLICATION)
    except Exception:
        log.exception("Ошибка стикера заявки")

    await message.answer(
        "✅ твоя заявка успешно отправлена!\n\n"
        "теперь ожидай решения комьюнити\n"
        "голосование продлится 30 минут\n"
        "мы обязательно сообщим тебе результат",
        reply_markup=main_menu(message.from_user.id)
    )

    asyncio.create_task(close_application(app_id))


# =========================================================
# 9. ГОЛОСОВАНИЕ
# =========================================================

async def close_application(app_id):
    app = sql(
        "SELECT * FROM applications WHERE id=?",
        (app_id,),
        fetch=True
    )

    if not app or app[0]["status"] != "voting":
        return

    end_time = app[0]["created"] + VOTING_MINUTES * 60

    await asyncio.sleep(
        max(0, end_time - int(time.time()))
    )

    app = sql(
        "SELECT * FROM applications WHERE id=?",
        (app_id,),
        fetch=True
    )

    if not app or app[0]["status"] != "voting":
        return

    votes = sql(
        """
        SELECT vote, COUNT(*) AS amount
        FROM votes
        WHERE application_id=?
        GROUP BY vote
        """,
        (app_id,),
        fetch=True
    )

    positive = sum(
        x["amount"] for x in votes if x["vote"] == 1
    )

    negative = sum(
        x["amount"] for x in votes if x["vote"] == -1
    )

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
                expire_date=datetime.now(timezone.utc)
                + timedelta(days=1)
            )

            await bot.send_message(
                user_id,
                "🎉 твою заявку одобрили!\n\n"
                f"вот твоя одноразовая ссылка:\n{invite.invite_link}"
            )

        except Exception:
            log.exception("Ошибка создания ссылки")

            try:
                await bot.send_message(
                    user_id,
                    "🎉 твою заявку одобрили! "
                    "напиши администрации для получения ссылки"
                )
            except Exception:
                pass

    else:
        try:
            await bot.send_message(
                user_id,
                "к сожалению твою заявку не одобрили"
            )
        except Exception:
            pass

    try:
        await bot.send_message(
            COMMUNITY_CHAT_ID,
            f"🏁 <b>ГОЛОСОВАНИЕ ЗАВЕРШЕНО</b>\n\n"
            f"заявка #{app_id}\n"
            f"👍 за: {positive}\n"
            f"👎 против: {negative}\n\n"
            f"результат: {'одобрена' if accepted else 'отклонена'}"
        )
    except Exception:
        log.exception("Ошибка объявления результата")


@dp.callback_query(F.data.startswith("vote:"))
async def vote_handler(callback: CallbackQuery):
    try:
        _, app_id, vote = callback.data.split(":")
        app_id = int(app_id)
        vote = int(vote)
    except Exception:
        await callback.answer("ошибка голосования")
        return

    app = sql(
        "SELECT * FROM applications WHERE id=?",
        (app_id,),
        fetch=True
    )

    if not app or app[0]["status"] != "voting":
        await callback.answer(
            "голосование уже завершено",
            show_alert=True
        )
        return

    if callback.from_user.id == app[0]["user_id"]:
        await callback.answer(
            "нельзя голосовать за свою заявку",
            show_alert=True
        )
        return

    if callback.message.chat.id != COMMUNITY_CHAT_ID:
        await callback.answer("голосовать можно только в комьюнити")
        return

    existing = sql(
        """
        SELECT vote FROM votes
        WHERE application_id=? AND voter_id=?
        """,
        (app_id, callback.from_user.id),
        fetch=True
    )

    if existing:
        await callback.answer(
            "ты уже проголосовал",
            show_alert=True
        )
        return

    try:
        sql(
            """
            INSERT INTO votes(application_id, voter_id, vote)
            VALUES (?, ?, ?)
            """,
            (app_id, callback.from_user.id, vote)
        )
    except sqlite3.IntegrityError:
        await callback.answer("ты уже проголосовал")
        return

    votes = sql(
        """
        SELECT vote, COUNT(*) AS amount
        FROM votes
        WHERE application_id=?
        GROUP BY vote
        """,
        (app_id,),
        fetch=True
    )

    positive = sum(
        x["amount"] for x in votes if x["vote"] == 1
    )

    negative = sum(
        x["amount"] for x in votes if x["vote"] == -1
    )

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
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
        ]
    )

    try:
        await callback.message.edit_reply_markup(
            reply_markup=keyboard
        )
    except Exception:
        pass

    await callback.answer("твой голос учтён")


# =========================================================
# 10. ВОССТАНОВЛЕНИЕ ГОЛОСОВАНИЙ
# =========================================================

async def restore_applications():
    rows = sql(
        "SELECT id FROM applications WHERE status='voting'",
        fetch=True
    )

    for row in rows:
        asyncio.create_task(
            close_application(row["id"])
        )


# =========================================================
# 11. ЖАЛОБЫ
# =========================================================

@dp.message(F.text == "📢 Жалоба")
async def report_start(message: Message, state: FSMContext):
    await state.set_state(TextState.report)

    await message.answer(
        "напиши свою жалобу одним сообщением"
    )


@dp.message(TextState.report)
async def report_receive(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("отправь жалобу текстом")
        return

    report_id = sql(
        """
        INSERT INTO reports(user_id, text, created)
        VALUES (?, ?, ?)
        """,
        (
            message.from_user.id,
            message.text,
            int(time.time())
        )
    )

    await state.clear()

    await message.answer(
        "✅ жалоба отправлена администрации"
    )

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"📢 <b>НОВАЯ ЖАЛОБА #{report_id}</b>\n\n"
                f"от: <code>{message.from_user.id}</code>\n"
                f"{escape(message.text)}\n\n"
                f"/closereport {report_id}"
            )
        except Exception:
            pass


# =========================================================
# 12. АПЕЛЛЯЦИИ
# =========================================================

@dp.message(F.text == "⚖️ Апелляция")
async def appeal_start(message: Message, state: FSMContext):
    await state.set_state(TextState.appeal)

    await message.answer(
        "напиши свою апелляцию одним сообщением"
    )


@dp.message(TextState.appeal)
async def appeal_receive(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("отправь апелляцию текстом")
        return

    appeal_id = sql(
        """
        INSERT INTO appeals(user_id, text, created)
        VALUES (?, ?, ?)
        """,
        (
            message.from_user.id,
            message.text,
            int(time.time())
        )
    )

    await state.clear()

    await message.answer(
        "✅ апелляция отправлена администрации"
    )

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"⚖️ <b>НОВАЯ АПЕЛЛЯЦИЯ #{appeal_id}</b>\n\n"
                f"от: <code>{message.from_user.id}</code>\n"
                f"{escape(message.text)}\n\n"
                f"/closeappeal {appeal_id}"
            )
        except Exception:
            pass


# =========================================================
# 13. АДМИНСКОЕ МЕНЮ
# =========================================================

@dp.message(F.text == "📋 Заявки")
async def admin_applications(message: Message):
    if not is_admin(message.from_user.id):
        return

    rows = sql(
        """
        SELECT * FROM applications
        ORDER BY id DESC LIMIT 20
        """,
        fetch=True
    )

    if not rows:
        await message.answer("заявок пока нет")
        return

    for app in rows:
        await message.answer(
            f"📋 заявка #{app['id']}\n"
            f"пользователь: <code>{app['user_id']}</code>\n"
            f"статус: {app['status']}"
        )


@dp.message(F.text == "📢 Жалобы")
async def admin_reports(message: Message):
    if not is_admin(message.from_user.id):
        return

    rows = sql(
        """
        SELECT * FROM reports
        WHERE status='open'
        ORDER BY id DESC LIMIT 20
        """,
        fetch=True
    )

    if not rows:
        await message.answer("открытых жалоб нет")
        return

    for row in rows:
        await message.answer(
            f"📢 жалоба #{row['id']}\n"
            f"от: <code>{row['user_id']}</code>\n"
            f"{escape(row['text'])}\n\n"
            f"/closereport {row['id']}"
        )


@dp.message(F.text == "⚖️ Апелляции")
async def admin_appeals(message: Message):
    if not is_admin(message.from_user.id):
        return

    rows = sql(
        """
        SELECT * FROM appeals
        WHERE status='open'
        ORDER BY id DESC LIMIT 20
        """,
        fetch=True
    )

    if not rows:
        await message.answer("открытых апелляций нет")
        return

    for row in rows:
        await message.answer(
            f"⚖️ апелляция #{row['id']}\n"
            f"от: <code>{row['user_id']}</code>\n"
            f"{escape(row['text'])}\n\n"
            f"/closeappeal {row['id']}"
        )


@dp.message(F.text == "📊 Статистика")
async def admin_stats(message: Message):
    if not is_admin(message.from_user.id):
        return

    users = sql(
        "SELECT COUNT(*) AS n FROM users",
        fetch=True
    )[0]["n"]

    apps = sql(
        "SELECT COUNT(*) AS n FROM applications",
        fetch=True
    )[0]["n"]

    reports = sql(
        "SELECT COUNT(*) AS n FROM reports WHERE status='open'",
        fetch=True
    )[0]["n"]

    await message.answer(
        "📊 <b>СТАТИСТИКА</b>\n\n"
        f"пользователей: {users}\n"
        f"заявок: {apps}\n"
        f"открытых жалоб: {reports}"
    )


@dp.message(Command("closereport"))
async def close_report(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("использование: /closereport ID")
        return

    sql(
        "UPDATE reports SET status='closed' WHERE id=?",
        (int(parts[1]),)
    )

    await message.answer("жалоба закрыта")


@dp.message(Command("closeappeal"))
async def close_appeal(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("использование: /closeappeal ID")
        return

    sql(
        "UPDATE appeals SET status='closed' WHERE id=?",
        (int(parts[1]),)
    )

    await message.answer("апелляция закрыта")


# =========================================================
# 14. ЧЁРНЫЙ СПИСОК
# =========================================================

@dp.message(F.text == "🚫 Чёрный список")
async def blacklist_help(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        "управление чёрным списком:\n\n"
        "/blacklist ID — добавить\n"
        "/unblacklist ID — убрать"
    )


@dp.message(Command("blacklist"))
async def blacklist_add(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("использование: /blacklist ID")
        return

    user_id = int(parts[1])

    sql(
        """
        INSERT INTO users(user_id, blacklisted)
        VALUES (?, 1)
        ON CONFLICT(user_id)
        DO UPDATE SET blacklisted=1
        """,
        (user_id,)
    )

    await message.answer("пользователь добавлен в чёрный список")


@dp.message(Command("unblacklist"))
async def blacklist_remove(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("использование: /unblacklist ID")
        return

    sql(
        "UPDATE users SET blacklisted=0 WHERE user_id=?",
        (int(parts[1]),)
    )

    await message.answer("пользователь удалён из чёрного списка")


# =========================================================
# 15. ПРИГЛАСИТЕЛЬНЫЕ ССЫЛКИ
# =========================================================

@dp.message(F.text == "🔗 Новая ссылка")
async def new_invite(message: Message):
    if not is_admin(message.from_user.id):
        return

    try:
        invite = await bot.create_chat_invite_link(
            COMMUNITY_CHAT_ID,
            member_limit=1,
            expire_date=datetime.now(timezone.utc)
            + timedelta(days=1)
        )

        await message.answer(
            f"🔗 одноразовая ссылка:\n{invite.invite_link}"
        )

    except Exception as e:
        await message.answer(
            f"не удалось создать ссылку: {escape(str(e))}"
        )


# =========================================================
# 16. РЕПУТАЦИЯ
# =========================================================

@dp.message(F.text == "⭐ Репутация")
async def reputation_menu(message: Message):
    result = sql(
        "SELECT reputation FROM users WHERE user_id=?",
        (message.from_user.id,),
        fetch=True
    )

    value = result[0]["reputation"] if result else 0

    await message.answer(
        f"⭐ твоя репутация: {value}"
    )


@dp.message(Command("rep"))
async def reputation_add(message: Message):
    if not message.reply_to_message:
        await message.answer(
            "ответь на сообщение пользователя командой /rep"
        )
        return

    target = message.reply_to_message.from_user

    if target.id == message.from_user.id or target.is_bot:
        await message.answer("нельзя повысить репутацию этому пользователю")
        return

    register_user(target)

    sql(
        """
        UPDATE users
        SET reputation=reputation+1
        WHERE user_id=?
        """,
        (target.id,)
    )

    await message.answer(
        f"⭐ репутация {escape(target.full_name)} повышена"
    )


# =========================================================
# 17. МОДЕРАЦИЯ
# =========================================================

def parse_duration(value):
    match = re.fullmatch(
        r"(\d+)(м|мин|ч|д)",
        value.lower()
    )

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


async def handle_moderation(message: Message):
    if not message.reply_to_message:
        return False

    if not is_admin(message.from_user.id):
        return False

    text = (message.text or "").strip()

    parts = text.split(maxsplit=2)

    if not parts:
        return False

    command = parts[0].lower()

    if command not in {
        "бан", "банить", "разбан", "разбанить",
        "мут", "размут", "варн", "снятьварн"
    }:
        return False

    target = message.reply_to_message.from_user

    if not target or target.is_bot:
        await message.reply("нельзя применить действие к этому пользователю")
        return True

    reason = " ".join(parts[1:]) if len(parts) > 1 else "без причины"

    try:

        if command in ("бан", "банить"):
            await bot.ban_chat_member(
                COMMUNITY_CHAT_ID,
                target.id
            )

            await message.reply(
                f"🔨 {escape(target.full_name)} заблокирован\n"
                f"причина: {escape(reason)}"
            )

        elif command in ("разбан", "разбанить"):
            await bot.unban_chat_member(
                COMMUNITY_CHAT_ID,
                target.id,
                only_if_banned=True
            )

            await message.reply("разбан выполнен")

        elif command == "мут":
            duration = 3600
            reason_text = reason

            first = reason.split()[0] if reason else ""

            parsed = parse_duration(first)

            if parsed:
                duration = parsed
                reason_text = " ".join(reason.split()[1:]) or "без причины"

            until = datetime.now(timezone.utc) + timedelta(
                seconds=duration
            )

            await bot.restrict_chat_member(
                COMMUNITY_CHAT_ID,
                target.id,
                permissions=ChatPermissions(
                    can_send_messages=False
                ),
                until_date=until
            )

            await message.reply(
                f"🔇 мут выдан пользователю {escape(target.full_name)}\n"
                f"причина: {escape(reason_text)}"
            )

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

            await message.reply("🔊 мут снят")

        elif command == "варн":
            sql(
                """
                INSERT INTO warnings(user_id, admin_id, reason, created)
                VALUES (?, ?, ?, ?)
                """,
                (
                    target.id,
                    message.from_user.id,
                    reason,
                    int(time.time())
                )
            )

            count = sql(
                "SELECT COUNT(*) AS n FROM warnings WHERE user_id=?",
                (target.id,),
                fetch=True
            )[0]["n"]

            await message.reply(
                f"⚠️ предупреждение выдано\n"
                f"пользователь: {escape(target.full_name)}\n"
                f"причина: {escape(reason)}\n"
                f"предупреждений: {count}/{WARN_LIMIT}"
            )

            if count >= WARN_LIMIT:
                until = datetime.now(timezone.utc) + timedelta(
                    minutes=AUTO_MUTE_MINUTES
                )

                await bot.restrict_chat_member(
                    COMMUNITY_CHAT_ID,
                    target.id,
                    permissions=ChatPermissions(
                        can_send_messages=False
                    ),
                    until_date=until
                )

                await message.reply(
                    f"автоматический мут на {AUTO_MUTE_MINUTES} минут"
                )

        elif command == "снятьварн":
            latest = sql(
                """
                SELECT id FROM warnings
                WHERE user_id=?
                ORDER BY id DESC LIMIT 1
                """,
                (target.id,),
                fetch=True
            )

            if not latest:
                await message.reply("предупреждений нет")
                return True

            sql(
                "DELETE FROM warnings WHERE id=?",
                (latest[0]["id"],)
            )

            await message.reply("последний варн снят")

    except Exception as e:
        log.exception("Ошибка модерации")

        await message.reply(
            f"ошибка Telegram: {escape(str(e))}"
        )

    return True


# =========================================================
# 18. ИИ
# =========================================================

AI_SYSTEM_PROMPT = """
ты апелас — участник apellas community

ты общаешься как обычный человек
пиши преимущественно маленькими буквами
отвечай коротко — обычно одним или двумя предложениями
не злоупотребляй запятыми и точками
можешь шутить и использовать разговорный стиль
не будь официальным и не говори канцеляритом
не повторяй постоянно что ты искусственный интеллект
спокойно относись к мату
не выдумывай факты
если человек просит подробный ответ — объясни подробнее
"""


def load_history(user_id):
    rows = sql(
        "SELECT history FROM ai_history WHERE user_id=?",
        (user_id,),
        fetch=True
    )

    if not rows:
        return []

    import json

    try:
        return json.loads(rows[0]["history"])
    except Exception:
        return []


def save_history(user_id, history):
    import json

    sql(
        """
        INSERT INTO ai_history(user_id, history)
        VALUES (?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET history=excluded.history
        """,
        (
            user_id,
            json.dumps(history[-12:], ensure_ascii=False)
        )
    )


async def ask_ai(user_id, text):
    if not OPENROUTER_API_KEY:
        return "ии пока не подключён"

    history = load_history(user_id)

    messages = [
        {
            "role": "system",
            "content": AI_SYSTEM_PROMPT
        }
    ]

    messages.extend(history[-10:])

    messages.append({
        "role": "user",
        "content": text
    })

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://railway.app",
        "X-Title": "APELLAS COMMUNITY"
    }

    payload = {
        "model": OPENROUTER_MODEL,
        "messages": messages,
        "temperature": 0.9,
        "max_tokens": 220
    }

    try:
        timeout = aiohttp.ClientTimeout(total=60)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers=headers,
                json=payload
            ) as response:

                data = await response.json()

                if response.status != 200:
                    log.error("OpenRouter error: %s", data)
                    return "что-то ии сейчас тупит попробуй ещё раз"

                answer = data["choices"][0]["message"]["content"].strip()

        history.append({
            "role": "user",
            "content": text
        })

        history.append({
            "role": "assistant",
            "content": answer
        })

        save_history(user_id, history)

        return answer

    except Exception:
        log.exception("Ошибка ИИ")
        return "не получилось ответить попробуй ещё раз"


async def handle_ai_message(message: Message, prompt: str):
    try:
        await bot.send_chat_action(
            message.chat.id,
            "typing"
        )
    except Exception:
        pass

    answer = await ask_ai(
        message.from_user.id,
        prompt
    )

    await send_animated(message, answer)


@dp.message(F.text == "🤖 Общение с ИИ")
async def ai_menu(message: Message):
    await message.answer(
        "🤖 теперь можешь просто написать мне сообщение\n\n"
        "в группе начни с «апелас привет»\n"
        "дальше отвечай на мои сообщения и продолжай разговор"
    )


# =========================================================
# 19. ГОЛОСОВЫЕ
# =========================================================

async def transcribe_voice(file_id):
    if not GROQ_API_KEY:
        return None

    file = await bot.get_file(file_id)

    if not file.file_path:
        return None

    url = (
        f"https://api.telegram.org/file/bot"
        f"{BOT_TOKEN}/{file.file_path}"
    )

    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            audio = await response.read()

    form = aiohttp.FormData()

    form.add_field(
        "file",
        audio,
        filename="voice.ogg",
        content_type="audio/ogg"
    )

    form.add_field(
        "model",
        "whisper-large-v3"
    )

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}"
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers=headers,
            data=form,
            timeout=aiohttp.ClientTimeout(total=90)
        ) as response:

            data = await response.json()

            if response.status != 200:
                log.error("Groq error: %s", data)
                return None

            return data.get("text")


@dp.message(F.voice)
async def voice_handler(message: Message):
    # В группе отвечаем на голосовое только при ответе боту
    # или если пользователь добавил подпись с обращением.
    if message.chat.type in (
        ChatType.GROUP,
        ChatType.SUPERGROUP
    ):
        replied_to_bot = (
            message.reply_to_message
            and message.reply_to_message.from_user
            and message.reply_to_message.from_user.id == BOT_ID
        )

        caption = (message.caption or "").lower()

        if not replied_to_bot and not any(
            x in caption for x in ("апелас", "апеллас", "apellas")
        ):
            return

    await message.answer("🎤 слушаю...")

    try:
        recognized = await transcribe_voice(
            message.voice.file_id
        )

        if not recognized:
            await message.answer(
                "не удалось распознать голосовое. "
                "проверь настройку GROQ_API_KEY"
            )
            return

        await handle_ai_message(
            message,
            recognized
        )

    except Exception:
        log.exception("Ошибка голосового")
        await message.answer("ошибка обработки голосового")


# =========================================================
# 20. ПРИВЕТСТВИЕ
# =========================================================

@dp.message(F.new_chat_members)
async def welcome_handler(message: Message):
    for member in message.new_chat_members:
        if member.is_bot:
            continue

        register_user(member)

        await message.answer(
            f"👋 добро пожаловать {member.mention_html()}!"
        )


# =========================================================
# 21. ГРУППОВЫЕ СООБЩЕНИЯ
# =========================================================

@dp.message(F.chat.id == COMMUNITY_CHAT_ID)
async def group_handler(message: Message):
    if not message.from_user:
        return

    if message.from_user.is_bot:
        return

    register_user(message.from_user)

    sql(
        """
        UPDATE users
        SET messages=messages+1, last_seen=?
        WHERE user_id=?
        """,
        (
            int(time.time()),
            message.from_user.id
        )
    )

    if not message.text:
        return

    text = message.text.strip()

    # Сначала обрабатываем модерацию
    moderation_done = await handle_moderation(message)

    if moderation_done:
        return

    # Автомодерация ссылок
    if BLOCK_LINKS and not is_admin(message.from_user.id):
        if re.search(
            r"(https?://|www\.|t\.me/)",
            text,
            re.I
        ):
            try:
                await message.delete()
                await message.answer(
                    f"{message.from_user.mention_html()}, "
                    "ссылки запрещены"
                )
            except Exception:
                log.exception("Ошибка удаления ссылки")

            return

    # Запрещённые слова
    if not is_admin(message.from_user.id):
        lowered = text.lower()

        if any(word in lowered for word in FORBIDDEN_WORDS):
            try:
                await message.delete()
            except Exception:
                pass

            return

    # Проверяем обращение к боту
    mentioned = False

    if BOT_USERNAME:
        mentioned = (
            f"@{BOT_USERNAME.lower()}" in text.lower()
        )

    replied_to_bot = (
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == BOT_ID
    )

    starts_with_name = bool(
        re.match(
            r"^(апелас|апеллас|apellas|бот)"
            r"[\s,:!?.-]+",
            text,
            re.I
        )
    )

    if not (
        mentioned
        or replied_to_bot
        or starts_with_name
    ):
        return

    prompt = text

    if BOT_USERNAME:
        prompt = re.sub(
            rf"@{re.escape(BOT_USERNAME)}",
            "",
            prompt,
            flags=re.I
        )

    prompt = re.sub(
        r"^(апелас|апеллас|apellas|бот)"
        r"[\s,:!?.-]+",
        "",
        prompt,
        flags=re.I
    ).strip()

    # Если это ответ боту без текста — используем текст сообщения
    if not prompt and message.reply_to_message:
        prompt = (
            message.reply_to_message.text
            or "продолжи разговор"
        )

    if prompt:
        await handle_ai_message(
            message,
            prompt
        )


# =========================================================
# 22. ЛИЧНЫЕ СООБЩЕНИЯ ИИ
# =========================================================

@dp.message(F.chat.type == ChatType.PRIVATE, F.text)
async def private_ai_handler(
    message: Message,
    state: FSMContext
):
    current_state = await state.get_state()

    if current_state:
        return

    if (message.text or "").startswith("/"):
        return

    menu_buttons = {
        "📝 Подать заявку",
        "🤖 Общение с ИИ",
        "📢 Жалоба",
        "⚖️ Апелляция",
        "⭐ Репутация",
        "ℹ️ Помощь",
        "🛠 Панель администратора",
        "📋 Заявки",
        "📊 Статистика",
        "📢 Жалобы",
        "⚖️ Апелляции",
        "🔗 Новая ссылка",
        "🚫 Чёрный список",
        "⬅️ Главное меню"
    }

    if message.text in menu_buttons:
        return

    await handle_ai_message(
        message,
        message.text
    )


# =========================================================
# 23. ЗАПУСК
# =========================================================

async def main():
    global BOT_ID, BOT_USERNAME

    me = await bot.get_me()

    BOT_ID = me.id
    BOT_USERNAME = me.username

    log.info("APELLAS COMMUNITY запущен")
    log.info("Bot username: @%s", BOT_USERNAME)

    # Восстанавливаем незавершённые голосования
    await restore_applications()

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
