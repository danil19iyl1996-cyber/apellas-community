
import asyncio
import logging
import os
import re
import sqlite3
import time
import json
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
    "OPENROUTER_MODEL",
    "openai/gpt-4o-mini"
)
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")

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

STICKER_START = (
    "CAACAgIAAxkBAAFZB-drGa0itsj6Blvh49SkDpetJk_p9wAChJAAArIYwEi4foAj07bz4j0E"
)

STICKER_APPLICATION = (
    "CAACAgIAAxkBAAFZB-trGa5LrhPrUNLkRRomxOLi6nhCXAACPpgAAszkuUiURVHEESVqdj0E"
)

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN")

if not COMMUNITY_CHAT_ID:
    raise RuntimeError("Не задан COMMUNITY_CHAT_ID")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("APELLAS")

bot = Bot(
    BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)

dp = Dispatcher(storage=MemoryStorage())

BOT_ID = None
BOT_USERNAME = None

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
    status TEXT DEFAULT 'pending',
    created INTEGER
);

CREATE TABLE IF NOT EXISTS application_invites (
    user_id INTEGER PRIMARY KEY,
    invite_link TEXT,
    created INTEGER,
    status TEXT DEFAULT 'pending'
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
db.commit()


def sql(query, params=(), fetch=False):
    cur = db.execute(query, params)
    db.commit()
    return cur.fetchall() if fetch else cur.lastrowid


def register_user(user):
    sql(
        """
        INSERT INTO users(user_id, name)
        VALUES (?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET name=excluded.name
        """,
        (user.id, user.full_name)
    )


def is_admin(user_id):
    return user_id in ADMIN_IDS


def is_blacklisted(user_id):
    rows = sql(
        "SELECT blacklisted FROM users WHERE user_id=?",
        (user_id,),
        fetch=True
    )
    return bool(rows and rows[0]["blacklisted"])


# =========================================================
# МЕНЮ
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


async def send_animated(message, text):
    try:
        await bot.send_chat_action(message.chat.id, "typing")
    except Exception:
        pass

    await asyncio.sleep(min(len(text) * 0.008, 1.5))
    await message.answer(text)


# =========================================================
# СОСТОЯНИЯ И АНКЕТА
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
# СТАРТ
# =========================================================

@dp.message(CommandStart())
async def start_handler(message: Message, state: FSMContext):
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
        "<b>помощь</b>\n\n"
        "📝 подать заявку — заполнить анкету\n"
        "🤖 общение с ии — поговорить с ботом\n"
        "📢 жалоба — написать администрации\n"
        "⚖️ апелляция — обжаловать наказание\n"
        "⭐ репутация — посмотреть репутацию\n\n"
        "в группе можешь написать «апелас привет» "
        "и продолжить разговор ответами на сообщения бота"
    )


@dp.message(F.text == "🛠 Панель администратора")
async def admin_panel(message: Message):
    if is_admin(message.from_user.id):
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
# ЗАЯВКИ — ТОЛЬКО АДМИНИСТРАТОРАМ, НЕ В ГРУППУ
# =========================================================

@dp.message(F.text == "📝 Подать заявку")
async def application_start(message: Message, state: FSMContext):
    register_user(message.from_user)

    if is_blacklisted(message.from_user.id):
        await message.answer("⛔ тебе запрещено подавать заявки")
        return

    active = sql(
        """
        SELECT id FROM applications
        WHERE user_id=? AND status IN ('pending', 'approved')
        """,
        (message.from_user.id,),
        fetch=True
    )

    if active:
        await message.answer("у тебя уже есть заявка на рассмотрении")
        return

    await state.set_state(ApplicationState.answering)
    await state.update_data(question=0, answers=[])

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

    formatted = []

    for i, (question, answer) in enumerate(
        zip(QUESTIONS, answers), 1
    ):
        formatted.append(
            f"<b>{i}. {escape(question)}</b>\n{escape(answer)}"
        )

    application_text = (
        "📩 <b>ВНИМАНИЕ! НОВАЯ ЗАЯВКА</b>\n\n"
        f"<b>Кандидат:</b> {escape(message.from_user.full_name)}\n"
        f"<b>ID:</b> <code>{message.from_user.id}</code>\n\n"
        + "\n\n".join(formatted)
    )

    app_id = sql(
        """
        INSERT INTO applications(user_id, answers, status, created)
        VALUES (?, ?, 'pending', ?)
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
                    text="✅ Одобрить",
                    callback_data=f"appdecision:{app_id}:approve"
                ),
                InlineKeyboardButton(
                    text="❌ Отклонить",
                    callback_data=f"appdecision:{app_id}:reject"
                )
            ]
        ]
    )

    sent_count = 0

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                application_text,
                reply_markup=keyboard
            )
            sent_count += 1
        except Exception:
            log.exception(
                "Не удалось отправить заявку админу %s",
                admin_id
            )

    try:
        await message.answer_sticker(STICKER_APPLICATION)
    except Exception:
        pass

    if sent_count == 0:
        await message.answer(
            "⚠️ заявка сохранена, но сейчас не удалось "
            "доставить её администраторам.\n"
            "администрация проверит её позже.",
            reply_markup=main_menu(message.from_user.id)
        )
        return

    await message.answer(
        "✅ твоя заявка успешно отправлена!\n\n"
        "теперь ожидай решения администрации\n"
        "мы обязательно сообщим тебе результат",
        reply_markup=main_menu(message.from_user.id)
    )


# =========================================================
# СОЗДАНИЕ ПЕРСОНАЛЬНОГО ПРИГЛАШЕНИЯ
# =========================================================

async def create_personal_join_link(user_id):
    invite = await bot.create_chat_invite_link(
        COMMUNITY_CHAT_ID,
        name=f"application_{user_id}",
        creates_join_request=True
    )

    sql(
        """
        INSERT INTO application_invites(user_id, invite_link, created, status)
        VALUES (?, ?, ?, 'pending')
        ON CONFLICT(user_id)
        DO UPDATE SET
            invite_link=excluded.invite_link,
            created=excluded.created,
            status='pending'
        """,
        (
            user_id,
            invite.invite_link,
            int(time.time())
        )
    )

    return invite.invite_link


# =========================================================
# ОТПРАВКА ПРИГЛАШЕНИЯ КАНДИДАТУ
# =========================================================

async def send_candidate_invite(user_id):
    invite_link = await create_personal_join_link(user_id)

    await bot.send_message(
        user_id,
        "🎉 <b>ТВОЯ ЗАЯВКА ОДОБРЕНА!</b>\n\n"
        "администрация приняла положительное решение.\n\n"
        "вот твоя персональная ссылка для вступления:\n\n"
        f"{invite_link}\n\n"
        "нажми на ссылку и отправь запрос на вступление.\n"
        "бот проверит твой Telegram ID и одобрит вход.\n"
        "не пересылай ссылку другим людям."
    )

    return invite_link


# =========================================================
# УВЕДОМЛЕНИЕ АДМИНИСТРАТОРАМ ОБ ОШИБКЕ
# =========================================================

async def notify_admins_invite_failed(user_id, app_id, error):
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔗 Отправить ссылку кандидату",
                    callback_data=f"appinvite:{user_id}"
                )
            ]
        ]
    )

    text = (
        "⚠️ <b>НЕ УДАЛОСЬ ОТПРАВИТЬ ПРИГЛАШЕНИЕ</b>\n\n"
        f"Кандидат: <code>{user_id}</code>\n"
        f"Заявка: #{app_id}\n\n"
        "возможно, у пользователя запрещено добавление "
        "в чаты или он ещё не запускал бота.\n\n"
        "нажми кнопку ниже, чтобы повторить отправку "
        "персональной ссылки.\n\n"
        f"<i>Ошибка: {escape(str(error)[:500])}</i>"
    )

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                text,
                reply_markup=keyboard
            )
        except Exception:
            log.exception(
                "Не удалось уведомить администратора %s",
                admin_id
            )


# =========================================================
# ОДОБРЕНИЕ И ОТКЛОНЕНИЕ ЗАЯВКИ
# =========================================================

@dp.callback_query(F.data.startswith("appdecision:"))
async def application_decision(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("нет доступа", show_alert=True)
        return

    try:
        _, app_id, decision = callback.data.split(":")
        app_id = int(app_id)
    except Exception:
        await callback.answer("ошибка")
        return

    rows = sql(
        "SELECT * FROM applications WHERE id=?",
        (app_id,),
        fetch=True
    )

    if not rows:
        await callback.answer(
            "заявка не найдена",
            show_alert=True
        )
        return

    app = rows[0]

    if app["status"] != "pending":
        await callback.answer(
            "по этой заявке уже принято решение",
            show_alert=True
        )
        return

    user_id = app["user_id"]

    if decision == "reject":
        sql(
            "UPDATE applications SET status='rejected' WHERE id=?",
            (app_id,)
        )

        await callback.message.edit_reply_markup(
            reply_markup=None
        )

        try:
            await bot.send_message(
                user_id,
                "❌ к сожалению твою заявку не одобрили"
            )
        except Exception:
            log.exception("Не удалось уведомить кандидата об отказе")

        await callback.message.answer(
            f"❌ заявка #{app_id} отклонена"
        )

        await callback.answer("заявка отклонена")
        return

    if decision == "approve":
        sql(
            "UPDATE applications SET status='approved' WHERE id=?",
            (app_id,)
        )

        await callback.message.edit_reply_markup(
            reply_markup=None
        )

        try:
            await send_candidate_invite(user_id)

            await callback.message.answer(
                f"✅ заявка #{app_id} одобрена.\n"
                "персональное приглашение отправлено кандидату."
            )

        except Exception as error:
            log.exception("Ошибка отправки приглашения")

            await notify_admins_invite_failed(
                user_id,
                app_id,
                error
            )

            await callback.message.answer(
                f"⚠️ заявка #{app_id} одобрена, "
                "но отправить приглашение не удалось.\n"
                "администраторам отправлено сообщение "
                "с кнопкой повторной отправки."
            )

        await callback.answer("заявка одобрена")


# =========================================================
# ПОВТОРНАЯ ОТПРАВКА ССЫЛКИ АДМИНИСТРАТОРОМ
# =========================================================

@dp.callback_query(F.data.startswith("appinvite:"))
async def resend_application_invite(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("нет доступа", show_alert=True)
        return

    try:
        user_id = int(callback.data.split(":")[1])
    except Exception:
        await callback.answer("ошибка ID")
        return

    rows = sql(
        """
        SELECT id FROM applications
        WHERE user_id=? AND status='approved'
        ORDER BY id DESC LIMIT 1
        """,
        (user_id,),
        fetch=True
    )

    if not rows:
        await callback.answer(
            "одобренная заявка не найдена",
            show_alert=True
        )
        return

    app_id = rows[0]["id"]

    try:
        await send_candidate_invite(user_id)

        await callback.answer(
            "персональная ссылка отправлена кандидату"
        )

        await callback.message.answer(
            f"✅ приглашение для пользователя {user_id} отправлено."
        )

    except Exception as error:
        log.exception("Повторная отправка приглашения не удалась")

        await callback.answer(
            "не удалось отправить ссылку",
            show_alert=True
        )

        await callback.message.answer(
            "⚠️ повторная отправка не удалась.\n"
            "проверь, нажал ли кандидат /start в личном чате с ботом.\n"
            f"ошибка: {escape(str(error)[:400])}"
        )


# =========================================================
# ПРОВЕРКА ЗАПРОСА НА ВСТУПЛЕНИЕ
# =========================================================

@dp.chat_join_request()
async def approve_join_request(join_request):
    user_id = join_request.from_user.id
    invite = join_request.invite_link

    if not invite:
        return

    rows = sql(
        """
        SELECT * FROM application_invites
        WHERE user_id=?
        AND invite_link=?
        AND status='pending'
        """,
        (user_id, invite.invite_link),
        fetch=True
    )

    if not rows:
        try:
            await bot.decline_chat_join_request(
                COMMUNITY_CHAT_ID,
                user_id
            )
        except Exception:
            log.exception("Не удалось отклонить чужой запрос")
        return

    try:
        await bot.approve_chat_join_request(
            COMMUNITY_CHAT_ID,
            user_id
        )

        sql(
            """
            UPDATE application_invites
            SET status='used'
            WHERE user_id=?
            """,
            (user_id,)
        )

        await bot.send_message(
            user_id,
            "🎉 добро пожаловать в apellas community!\n\n"
            "твой запрос подтверждён"
        )

    except Exception:
        log.exception("Не удалось одобрить запрос на вступление")


# =========================================================
# ЖАЛОБЫ
# =========================================================

@dp.message(F.text == "📢 Жалоба")
async def report_start(message: Message, state: FSMContext):
    await state.set_state(TextState.report)
    await message.answer("напиши свою жалобу одним сообщением")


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
    await message.answer("✅ жалоба отправлена администрации")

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
# АПЕЛЛЯЦИИ
# =========================================================

@dp.message(F.text == "⚖️ Апелляция")
async def appeal_start(message: Message, state: FSMContext):
    await state.set_state(TextState.appeal)
    await message.answer("напиши свою апелляцию одним сообщением")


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
    await message.answer("✅ апелляция отправлена администрации")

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
# АДМИНСКОЕ МЕНЮ
# =========================================================

@dp.message(F.text == "📋 Заявки")
async def admin_applications(message: Message):
    if not is_admin(message.from_user.id):
        return

    rows = sql(
        "SELECT * FROM applications ORDER BY id DESC LIMIT 20",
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
        "SELECT * FROM reports WHERE status='open' ORDER BY id DESC LIMIT 20",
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
        "SELECT * FROM appeals WHERE status='open' ORDER BY id DESC LIMIT 20",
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
# ЧЁРНЫЙ СПИСОК
# =========================================================

@dp.message(F.text == "🚫 Чёрный список")
async def blacklist_help(message: Message):
    if is_admin(message.from_user.id):
        await message.answer(
            "/blacklist ID — добавить пользователя\n"
            "/unblacklist ID — убрать пользователя"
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
# СОЗДАНИЕ ССЫЛКИ АДМИНИСТРАТОРОМ
# =========================================================

@dp.message(F.text == "🔗 Новая ссылка")
async def new_invite(message: Message):
    if not is_admin(message.from_user.id):
        return

    try:
        invite = await bot.create_chat_invite_link(
            COMMUNITY_CHAT_ID,
            creates_join_request=True,
            name="admin_invite"
        )

        await message.answer(
            "🔗 ссылка для запросов на вступление:\n\n"
            f"{invite.invite_link}"
        )

    except Exception as error:
        await message.answer(
            f"не удалось создать ссылку: {escape(str(error))}"
        )


# =========================================================
# РЕПУТАЦИЯ
# =========================================================

@dp.message(F.text == "⭐ Репутация")
async def reputation_menu(message: Message):
    rows = sql(
        "SELECT reputation FROM users WHERE user_id=?",
        (message.from_user.id,),
        fetch=True
    )

    value = rows[0]["reputation"] if rows else 0
    await message.answer(f"⭐ твоя репутация: {value}")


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
        "UPDATE users SET reputation=reputation+1 WHERE user_id=?",
        (target.id,)
    )

    await message.answer(
        f"⭐ репутация {escape(target.full_name)} повышена"
    )


# =========================================================
# МОДЕРАЦИЯ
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

    allowed = {
        "бан", "банить", "разбан", "разбанить",
        "мут", "размут", "варн", "снятьварн"
    }

    if command not in allowed:
        return False

    target = message.reply_to_message.from_user

    if not target or target.is_bot:
        await message.reply("нельзя применить действие к этому пользователю")
        return True

    reason = " ".join(parts[1:]) if len(parts) > 1 else "без причины"

    try:
        if command in ("бан", "банить"):
            await bot.ban_chat_member(COMMUNITY_CHAT_ID, target.id)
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

            until = datetime.now(timezone.utc) + timedelta(seconds=duration)

            await bot.restrict_chat_member(
                COMMUNITY_CHAT_ID,
                target.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until
            )

            await message.reply(
                f"🔇 мут выдан {escape(target.full_name)}\n"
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
                    permissions=ChatPermissions(can_send_messages=False),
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

    except Exception as error:
        log.exception("Ошибка модерации")
        await message.reply(f"ошибка Telegram: {escape(str(error))}")

    return True


# =========================================================
# ИИ
# =========================================================

AI_SYSTEM_PROMPT = """
ты апелас — участник apellas community

общайся как обычный человек
пиши преимущественно маленькими буквами
отвечай коротко — обычно одним или двумя предложениями
не злоупотребляй запятыми и точками
можешь шутить и использовать разговорный стиль
не будь официальным и не говори канцеляритом
спокойно относись к мату
не выдумывай факты
если человек просит подробный ответ — объясни подробнее
не повторяй постоянно что ты искусственный интеллект
"""


def load_history(user_id):
    rows = sql(
        "SELECT history FROM ai_history WHERE user_id=?",
        (user_id,),
        fetch=True
    )

    if not rows:
        return []

    try:
        return json.loads(rows[0]["history"])
    except Exception:
        return []


def save_history(user_id, history):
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
        {"role": "system", "content": AI_SYSTEM_PROMPT}
    ]

    messages.extend(history[-10:])
    messages.append({"role": "user", "content": text})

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

        history.append({"role": "user", "content": text})
        history.append({"role": "assistant", "content": answer})

        save_history(user_id, history)
        return answer

    except Exception:
        log.exception("Ошибка ИИ")
        return "не получилось ответить попробуй ещё раз"


async def handle_ai_message(message: Message, prompt: str):
    try:
        await bot.send_chat_action(message.chat.id, "typing")
    except Exception:
        pass

    answer = await ask_ai(message.from_user.id, prompt)
    await send_animated(message, answer)


@dp.message(F.text == "🤖 Общение с ИИ")
async def ai_menu(message: Message):
    await message.answer(
        "🤖 можешь просто написать мне сообщение\n\n"
        "в группе начни с «апелас привет»\n"
        "дальше отвечай на мои сообщения и продолжай разговор"
    )


# =========================================================
# ГОЛОСОВЫЕ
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
    form.add_field("model", "whisper-large-v3")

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
    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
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

    if not GROQ_API_KEY:
        await message.answer("распознавание голосовых пока не подключено")
        return

    await message.answer("🎤 слушаю...")

    try:
        recognized = await transcribe_voice(message.voice.file_id)

        if not recognized:
            await message.answer("не удалось распознать голосовое")
            return

        await handle_ai_message(message, recognized)

    except Exception:
        log.exception("Ошибка голосового")
        await message.answer("ошибка обработки голосового")


# =========================================================
# ПРИВЕТСТВИЕ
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
# ГРУППА: МОДЕРАЦИЯ И ИИ
# =========================================================

@dp.message(F.chat.id == COMMUNITY_CHAT_ID, F.text)
async def group_handler(message: Message):
    if not message.from_user or message.from_user.is_bot:
        return

    register_user(message.from_user)

    sql(
        """
        UPDATE users
        SET messages=messages+1, last_seen=?
        WHERE user_id=?
        """,
        (int(time.time()), message.from_user.id)
    )

    text = message.text.strip()

    if await handle_moderation(message):
        return

    if BLOCK_LINKS and not is_admin(message.from_user.id):
        if re.search(r"(https?://|www\.|t\.me/)", text, re.I):
            try:
                await message.delete()
                await message.answer(
                    f"{message.from_user.mention_html()}, ссылки запрещены"
                )
            except Exception:
                log.exception("Ошибка удаления ссылки")
            return

    if not is_admin(message.from_user.id):
        lowered = text.lower()

        if any(word in lowered for word in FORBIDDEN_WORDS):
            try:
                await message.delete()
            except Exception:
                pass
            return

    mentioned = bool(
        BOT_USERNAME and f"@{BOT_USERNAME.lower()}" in text.lower()
    )

    replied_to_bot = (
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == BOT_ID
    )

    starts_with_name = bool(
        re.match(
            r"^(апелас|апеллас|apellas|бот)[\s,:!?.-]+",
            text,
            re.I
        )
    )

    if not (mentioned or replied_to_bot or starts_with_name):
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
        r"^(апелас|апеллас|apellas|бот)[\s,:!?.-]+",
        "",
        prompt,
        flags=re.I
    ).strip()

    if not prompt and message.reply_to_message:
        prompt = message.reply_to_message.text or "продолжи разговор"

    if prompt:
        await handle_ai_message(message, prompt)


# =========================================================
# ЛИЧНЫЕ СООБЩЕНИЯ ИИ
# =========================================================

@dp.message(F.chat.type == ChatType.PRIVATE, F.text)
async def private_ai_handler(message: Message, state: FSMContext):
    if await state.get_state():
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

    await handle_ai_message(message, message.text)


# =========================================================
# ЗАПУСК
# =========================================================

async def main():
    global BOT_ID, BOT_USERNAME

    me = await bot.get_me()
    BOT_ID = me.id
    BOT_USERNAME = me.username

    log.info("APELLAS COMMUNITY запущен")
    log.info("Bot username: @%s", BOT_USERNAME)

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
