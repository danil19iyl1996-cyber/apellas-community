# ============================================================
# APELLAS COMMUNITY BOT
# Полноценный Telegram-бот для закрытого музыкального сообщества
# Python 3.11+ | aiogram 3 | SQLite
# ============================================================

import asyncio
import csv
import html
import io
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

# ============================================================
# CONFIGURATION
# ============================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
GROUP_ID = int(os.getenv("GROUP_ID", "0"))
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

DATABASE = os.getenv("DATABASE_PATH", "apellas.sqlite3")
INVITE_HOURS = int(os.getenv("INVITE_TTL_HOURS", "24"))
COOLDOWN_DAYS = int(os.getenv("REAPPLY_COOLDOWN_DAYS", "7"))

if not BOT_TOKEN:
    raise RuntimeError("Укажи BOT_TOKEN в файле .env")

if not OWNER_ID or not GROUP_ID:
    raise RuntimeError("Укажи OWNER_ID и GROUP_ID в .env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("Apellas")

router = Router()

# ============================================================
# TEXTS
# ============================================================

WELCOME = """
<b>✦ APELLAS COMMUNITY ✦</b>

Добро пожаловать в наше творческое пространство!

Apellas Community — закрытое сообщество артистов,
музыкантов, ремиксеров, DJ и продюсеров.

Здесь мы:

🎧 Делимся собственным творчеством.
🤝 Находим людей для коллабораций.
🎼 Обмениваемся опытом.
🚀 Развиваем музыкальную индустрию.
💎 Поддерживаем друг друга.

<b>Хочешь стать частью сообщества?</b>

Подай заявку и расскажи немного о себе.
После рассмотрения администрация сообщит результат.
"""

ABOUT = """
<b>✦ ОБ APELLAS COMMUNITY ✦</b>

Творческое сообщество для людей,
которые живут музыкой.

Наши направления:

🎹 Продюсирование
🎧 DJ и ремиксы
🎤 Вокал
🎼 Создание музыки
🎛️ Саунд-дизайн
🤝 Совместные проекты

Мы ценим творчество, активность
и уважение друг к другу.
"""

RULES = """
<b>📜 ПРАВИЛА СООБЩЕСТВА</b>

1. Уважай каждого участника.
2. Не допускаются оскорбления и травля.
3. Запрещён спам.
4. Реклама — только с разрешения администрации.
5. Соблюдай авторские права.
6. Не распространяй чужие личные данные.
7. Поддерживай творческую атмосферу.
8. Решения администрации обязательны.

Нарушение правил может привести к исключению.
"""

QUESTIONS = [
    ("nickname", "🎭 Как тебя зовут или какой у тебя творческий псевдоним?"),
    ("location", "🌍 Из какой ты страны и города?"),
    ("profession", "🎧 Чем занимаешься в музыке?"),
    ("experience", "⏳ Как давно занимаешься творчеством?"),
    ("genres", "🎼 В каких музыкальных жанрах работаешь?"),
    ("portfolio", "🔗 Пришли ссылку на своё портфолио.\n\nПодойдут SoundCloud, YouTube, Spotify, VK Музыка, Яндекс Музыка, Bandcamp и другие площадки.\n\nПортфолио обязательно."),
    ("motivation", "💭 Почему хочешь вступить в Apellas Community?"),
    ("contribution", "🤝 Чем можешь быть полезен сообществу? Какие проекты интересуют?")
]

FIELD_LABELS = {
    "nickname": "Псевдоним",
    "location": "Местоположение",
    "profession": "Направление",
    "experience": "Опыт",
    "genres": "Жанры",
    "portfolio": "Портфолио",
    "motivation": "Мотивация",
    "contribution": "Вклад в сообщество"
}

# ============================================================
# STATES
# ============================================================

class Application(StatesGroup):
    answering = State()

class Reject(StatesGroup):
    reason = State()

class Broadcast(StatesGroup):
    message = State()

class Staff(StatesGroup):
    user_id = State()

# ============================================================
# DATABASE
# ============================================================

async def db():
    connection = await aiosqlite.connect(DATABASE)
    connection.row_factory = aiosqlite.Row
    return connection


async def init_db():
    async with await db() as con:
        await con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            joined_bot TEXT
        );

        CREATE TABLE IF NOT EXISTS applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            username TEXT,
            full_name TEXT,
            answers TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT,
            reviewed_at TEXT,
            reviewed_by INTEGER,
            reason TEXT,
            invite_link TEXT,
            joined_at TEXT
        );

        CREATE TABLE IF NOT EXISTS staff (
            user_id INTEGER PRIMARY KEY,
            role TEXT
        );

        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor INTEGER,
            action TEXT,
            target INTEGER,
            created_at TEXT
        );

        CREATE INDEX IF NOT EXISTS app_user_idx
        ON applications(user_id);

        CREATE INDEX IF NOT EXISTS app_status_idx
        ON applications(status);
        """)

        await con.execute(
            "INSERT OR REPLACE INTO staff(user_id,role) VALUES(?,?)",
            (OWNER_ID, "owner")
        )

        for admin in ADMIN_IDS:
            await con.execute(
                "INSERT OR IGNORE INTO staff(user_id,role) VALUES(?,?)",
                (admin, "admin")
            )

        await con.commit()


async def log_action(actor, action, target=None):
    async with await db() as con:
        await con.execute(
            "INSERT INTO logs(actor,action,target,created_at) VALUES(?,?,?,?)",
            (actor, action, target, datetime.now(timezone.utc).isoformat())
        )
        await con.commit()


async def get_role(user_id):
    async with await db() as con:
        cur = await con.execute(
            "SELECT role FROM staff WHERE user_id=?", (user_id,)
        )
        row = await cur.fetchone()
        return row["role"] if row else None


async def is_staff(user_id):
    return await get_role(user_id) is not None


async def active_application(user_id):
    async with await db() as con:
        cur = await con.execute("""
            SELECT * FROM applications
            WHERE user_id=?
            AND status IN ('pending','approved')
            ORDER BY id DESC LIMIT 1
        """, (user_id,))
        return await cur.fetchone()


async def get_application(app_id):
    async with await db() as con:
        cur = await con.execute(
            "SELECT * FROM applications WHERE id=?", (app_id,)
        )
        return await cur.fetchone()


async def save_application(user, answers):
    async with await db() as con:
        cur = await con.execute("""
            INSERT INTO applications
            (user_id,username,full_name,answers,status,created_at)
            VALUES(?,?,?,?,?,?)
        """, (
            user.id,
            user.username,
            user.full_name,
            str(answers),
            "pending",
            datetime.now(timezone.utc).isoformat()
        ))
        await con.commit()
        return cur.lastrowid


# ============================================================
# KEYBOARDS
# ============================================================

def main_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📝 Подать заявку",
            callback_data="apply"
        )],
        [
            InlineKeyboardButton(
                text="📋 Моя заявка",
                callback_data="status"
            ),
            InlineKeyboardButton(
                text="👤 Профиль",
                callback_data="profile"
            )
        ],
        [
            InlineKeyboardButton(
                text="ℹ️ О сообществе",
                callback_data="about"
            ),
            InlineKeyboardButton(
                text="📜 Правила",
                callback_data="rules"
            )
        ]
    ])


def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📥 Очередь заявок",
            callback_data="admin_queue"
        )],
        [
            InlineKeyboardButton(
                text="📊 Статистика",
                callback_data="admin_stats"
            ),
            InlineKeyboardButton(
                text="👥 Участники",
                callback_data="admin_members"
            )
        ],
        [
            InlineKeyboardButton(
                text="🛡️ Команда",
                callback_data="admin_staff"
            ),
            InlineKeyboardButton(
                text="📢 Рассылка",
                callback_data="admin_broadcast"
            )
        ],
        [InlineKeyboardButton(
            text="📁 Экспорт заявок",
            callback_data="admin_export"
        )]
    ])


def review_keyboard(app_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Одобрить",
                callback_data=f"approve:{app_id}"
            ),
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"reject:{app_id}"
            )
        ],
        [InlineKeyboardButton(
            text="🔍 Полная анкета",
            callback_data=f"view:{app_id}"
        )]
    ])


# ============================================================
# HELPERS
# ============================================================

def valid_portfolio(text):
    links = re.findall(r"https?://[^\s]+", text)

    for link in links:
        try:
            parsed = urlparse(link.rstrip(".,)"))
            if parsed.scheme in ("http", "https") and parsed.netloc:
                return True
        except ValueError:
            pass

    return False


def safe(text):
    return html.escape(str(text or ""))


def parse_answers(raw):
    import ast
    try:
        return ast.literal_eval(raw)
    except Exception:
        return {}


async def notify_staff(bot, text, markup):
    async with await db() as con:
        cur = await con.execute("SELECT user_id FROM staff")
        staff = await cur.fetchall()

    for member in staff:
        try:
            await bot.send_message(
                member["user_id"],
                text,
                reply_markup=markup
            )
        except Exception as error:
            log.warning("Не удалось уведомить %s: %s", member["user_id"], error)


# ============================================================
# USER COMMANDS
# ============================================================

@router.message(Command("start"))
async def start(message: Message, state: FSMContext):
    await state.clear()

    async with await db() as con:
        await con.execute("""
            INSERT OR REPLACE INTO users
            (user_id,username,full_name,joined_bot)
            VALUES(?,?,?,COALESCE(
                (SELECT joined_bot FROM users WHERE user_id=?),?
            ))
        """, (
            message.from_user.id,
            message.from_user.username,
            message.from_user.full_name,
            message.from_user.id,
            datetime.now(timezone.utc).isoformat()
        ))
        await con.commit()

    await message.answer(
        WELCOME,
        reply_markup=main_keyboard()
    )


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Действие отменено.",
        reply_markup=main_keyboard()
    )


@router.message(Command("id"))
async def get_id(message: Message):
    await message.answer(
        f"Ваш ID: <code>{message.from_user.id}</code>\n"
        f"ID чата: <code>{message.chat.id}</code>"
    )


@router.callback_query(F.data == "about")
async def about(callback: CallbackQuery):
    await callback.message.answer(ABOUT, reply_markup=main_keyboard())
    await callback.answer()


@router.callback_query(F.data == "rules")
async def rules(callback: CallbackQuery):
    await callback.message.answer(RULES, reply_markup=main_keyboard())
    await callback.answer()


@router.callback_query(F.data == "profile")
async def profile(callback: CallbackQuery):
    user = callback.from_user

    await callback.message.answer(
        "<b>👤 ТВОЙ ПРОФИЛЬ</b>\n\n"
        f"Имя: {safe(user.full_name)}\n"
        f"Username: @{safe(user.username or 'не указан')}\n"
        f"Telegram ID: <code>{user.id}</code>",
        reply_markup=main_keyboard()
    )

    await callback.answer()


# ============================================================
# APPLICATION SYSTEM
# ============================================================

@router.callback_query(F.data == "apply")
async def apply(callback: CallbackQuery, state: FSMContext):
    existing = await active_application(callback.from_user.id)

    if existing:
        await callback.answer(
            "У тебя уже есть активная заявка!",
            show_alert=True
        )
        return

    async with await db() as con:
        cur = await con.execute("""
            SELECT created_at FROM applications
            WHERE user_id=? AND status='rejected'
            ORDER BY id DESC LIMIT 1
        """, (callback.from_user.id,))
        last = await cur.fetchone()

    if last and COOLDOWN_DAYS:
        rejected = datetime.fromisoformat(last["created_at"])
        if datetime.now(timezone.utc) - rejected < timedelta(days=COOLDOWN_DAYS):
            await callback.answer(
                "После отказа нужно подождать перед повторной подачей.",
                show_alert=True
            )
            return

    await state.clear()
    await state.set_state(Application.answering)
    await state.update_data(index=0, answers={})

    await callback.message.answer(
        "<b>✦ ЗАЯВКА APELLAS COMMUNITY ✦</b>\n\n"
        "Ответь на 8 вопросов.\n"
        "Портфолио обязательно.\n\n"
        + QUESTIONS[0][1]
    )

    await callback.answer()


@router.message(Application.answering)
async def application_answer(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Пожалуйста, отправь ответ текстом.")
        return

    answer = message.text.strip()

    if not answer or len(answer) > 1500:
        await message.answer("Ответ должен содержать до 1500 символов.")
        return

    data = await state.get_data()
    index = data["index"]
    answers = data["answers"]

    key, question = QUESTIONS[index]

    if key == "portfolio" and not valid_portfolio(answer):
        await message.answer(
            "❗ Портфолио обязательно.\n"
            "Пришли ссылку, начинающуюся с http:// или https://."
        )
        return

    answers[key] = answer
    index += 1

    if index < len(QUESTIONS):
        await state.update_data(
            index=index,
            answers=answers
        )

        await message.answer(QUESTIONS[index][1])
        return

    existing = await active_application(message.from_user.id)

    if existing:
        await state.clear()
        await message.answer(
            "У тебя уже есть активная заявка.",
            reply_markup=main_keyboard()
        )
        return

    app_id = await save_application(message.from_user, answers)
    await state.clear()

    lines = [
        f"<b>📥 НОВАЯ ЗАЯВКА №{app_id}</b>",
        f"Имя: {safe(message.from_user.full_name)}",
        f"Username: @{safe(message.from_user.username or 'не указан')}",
        f"ID: <code>{message.from_user.id}</code>",
        ""
    ]

    for field, label in FIELD_LABELS.items():
        lines.append(
            f"<b>{label}:</b>\n{safe(answers[field])}\n"
        )

    await notify_staff(
        message.bot,
        "\n".join(lines),
        review_keyboard(app_id)
    )

    await log_action(message.from_user.id, "application_submitted", app_id)

    await message.answer(
        f"✅ <b>Заявка №{app_id} отправлена!</b>\n\n"
        "Теперь дождись решения администрации.\n"
        "Уведомление придёт сюда в Telegram.",
        reply_markup=main_keyboard()
    )


# ============================================================
# APPLICATION STATUS
# ============================================================

@router.callback_query(F.data == "status")
async def status(callback: CallbackQuery):
    app = await active_application(callback.from_user.id)

    if not app:
        await callback.message.answer(
            "У тебя нет активной заявки.",
            reply_markup=main_keyboard()
        )
        await callback.answer()
        return

    statuses = {
        "pending": "🟡 Ожидает рассмотрения",
        "approved": "🟢 Одобрена"
    }

    text = (
        f"<b>ЗАЯВКА №{app['id']}</b>\n\n"
        f"Статус: {statuses.get(app['status'], app['status'])}"
    )

    if app["status"] == "approved" and app["invite_link"]:
        text += f"\n\n🔗 Ссылка для вступления:\n{app['invite_link']}"

    await callback.message.answer(text, reply_markup=main_keyboard())
    await callback.answer()


# ============================================================
# ADMIN PANEL
# ============================================================

@router.message(Command("admin"))
async def admin(message: Message):
    if not await is_staff(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return

    await message.answer(
        "<b>✦ APELLAS CONTROL PANEL ✦</b>\n\n"
        "Панель управления сообществом.",
        reply_markup=admin_keyboard()
    )


@router.callback_query(F.data == "admin_queue")
async def admin_queue(callback: CallbackQuery):
    if not await is_staff(callback.from_user.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return

    async with await db() as con:
        cur = await con.execute("""
            SELECT id,user_id,full_name,created_at
            FROM applications
            WHERE status='pending'
            ORDER BY id ASC LIMIT 20
        """)
        rows = await cur.fetchall()

    if not rows:
        await callback.message.answer("📭 Новых заявок нет.")
    else:
        await callback.message.answer(
            f"<b>📥 ОЧЕРЕДЬ ЗАЯВОК: {len(rows)}</b>"
        )

        for row in rows:
            await callback.message.answer(
                f"Заявка №{row['id']}\n"
                f"Имя: {safe(row['full_name'])}\n"
                f"ID: <code>{row['user_id']}</code>",
                reply_markup=review_keyboard(row["id"])
            )

    await callback.answer()


@router.callback_query(F.data == "admin_stats")
async def admin_stats(callback: CallbackQuery):
    if not await is_staff(callback.from_user.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return

    async with await db() as con:
        cur = await con.execute(
            "SELECT COUNT(*) AS n FROM users"
        )
        users = (await cur.fetchone())["n"]

        cur = await con.execute("""
            SELECT status,COUNT(*) AS n
            FROM applications GROUP BY status
        """)
        counts = {r["status"]: r["n"] for r in await cur.fetchall()}

        cur = await con.execute("""
            SELECT COUNT(*) AS n FROM applications
            WHERE joined_at IS NOT NULL
        """)
        joined = (await cur.fetchone())["n"]

    await callback.message.answer(
        "<b>📊 СТАТИСТИКА APELLAS</b>\n\n"
        f"Пользователи бота: {users}\n"
        f"Ожидают: {counts.get('pending', 0)}\n"
        f"Одобрено: {counts.get('approved', 0)}\n"
        f"Отклонено: {counts.get('rejected', 0)}\n"
        f"Вступили в группу: {joined}"
    )

    await callback.answer()


@router.callback_query(F.data == "admin_members")
async def admin_members(callback: CallbackQuery):
    if not await is_staff(callback.from_user.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return

    async with await db() as con:
        cur = await con.execute("""
            SELECT COUNT(DISTINCT user_id) AS n
            FROM applications WHERE status='approved'
        """)
        approved = (await cur.fetchone())["n"]

        cur = await con.execute("""
            SELECT COUNT(DISTINCT user_id) AS n
            FROM applications WHERE joined_at IS NOT NULL
        """)
        joined = (await cur.fetchone())["n"]

    await callback.message.answer(
        "<b>👥 УЧАСТНИКИ</b>\n\n"
        f"Одобрено заявок: {approved}\n"
        f"Вступили в группу: {joined}"
    )

    await callback.answer()


# ============================================================
# VIEW APPLICATION
# ============================================================

@router.callback_query(F.data.startswith("view:"))
async def view_application(callback: CallbackQuery):
    if not await is_staff(callback.from_user.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return

    app_id = int(callback.data.split(":")[1])
    app = await get_application(app_id)

    if not app:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return

    answers = parse_answers(app["answers"])

    lines = [
        f"<b>ЗАЯВКА №{app_id}</b>",
        f"Статус: {safe(app['status'])}",
        f"Имя: {safe(app['full_name'])}",
        f"ID: <code>{app['user_id']}</code>",
        ""
    ]

    for key, label in FIELD_LABELS.items():
        lines.append(
            f"<b>{label}:</b>\n{safe(answers.get(key, '—'))}\n"
        )

    markup = (
        review_keyboard(app_id)
        if app["status"] == "pending"
        else None
    )

    await callback.message.answer("\n".join(lines), reply_markup=markup)
    await callback.answer()


# ============================================================
# APPROVE APPLICATION
# ============================================================

@router.callback_query(F.data.startswith("approve:"))
async def approve(callback: CallbackQuery):
    if not await is_staff(callback.from_user.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return

    app_id = int(callback.data.split(":")[1])
    app = await get_application(app_id)

    if not app or app["status"] != "pending":
        await callback.answer("Заявка уже обработана.", show_alert=True)
        return

    try:
        invite = await callback.bot.create_chat_invite_link(
            chat_id=GROUP_ID,
            member_limit=1,
            expire_date=datetime.now(timezone.utc)
            + timedelta(hours=INVITE_HOURS),
            name=f"Apellas application {app_id}"
        )
    except Exception as error:
        log.exception("Invite creation failed")
        await callback.answer(
            "Не удалось создать приглашение. Проверь права бота в группе.",
            show_alert=True
        )
        return

    async with await db() as con:
        cur = await con.execute("""
            UPDATE applications
            SET status='approved',
                reviewed_by=?,
                reviewed_at=?,
                invite_link=?
            WHERE id=? AND status='pending'
        """, (
            callback.from_user.id,
            datetime.now(timezone.utc).isoformat(),
            invite.invite_link,
            app_id
        ))
        await con.commit()

    if cur.rowcount != 1:
        await callback.answer("Заявка уже обработана.", show_alert=True)
        return

    try:
        await callback.bot.send_message(
            app["user_id"],
            "🎉 <b>ТВОЯ ЗАЯВКА ОДОБРЕНА!</b>\n\n"
            "Добро пожаловать в Apellas Community!\n\n"
            "Твоя персональная ссылка:\n"
            f"{invite.invite_link}\n\n"
            f"Ссылка действует {INVITE_HOURS} часов и рассчитана на одно использование."
        )
    except Exception:
        pass

    await log_action(callback.from_user.id, "approved", app_id)

    await callback.message.answer(
        f"✅ Заявка №{app_id} одобрена."
    )

    await callback.answer("Одобрено!")


# ============================================================
# REJECT APPLICATION
# ============================================================

@router.callback_query(F.data.startswith("reject:"))
async def reject_start(callback: CallbackQuery, state: FSMContext):
    if not await is_staff(callback.from_user.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return

    app_id = int(callback.data.split(":")[1])
    app = await get_application(app_id)

    if not app or app["status"] != "pending":
        await callback.answer("Заявка уже обработана.", show_alert=True)
        return

    await state.set_state(Reject.reason)
    await state.update_data(app_id=app_id)

    await callback.message.answer(
        f"Напиши причину отказа для заявки №{app_id}."
    )

    await callback.answer()


@router.message(Reject.reason)
async def reject_finish(message: Message, state: FSMContext):
    if not await is_staff(message.from_user.id):
        await state.clear()
        return

    reason = (message.text or "").strip()

    if not reason or len(reason) > 1000:
        await message.answer("Напиши причину до 1000 символов.")
        return

    data = await state.get_data()
    app_id = data["app_id"]
    app = await get_application(app_id)

    if not app or app["status"] != "pending":
        await state.clear()
        await message.answer("Заявка уже обработана.")
        return

    async with await db() as con:
        cur = await con.execute("""
            UPDATE applications
            SET status='rejected',
                reviewed_by=?,
                reviewed_at=?,
                reason=?
            WHERE id=? AND status='pending'
        """, (
            message.from_user.id,
            datetime.now(timezone.utc).isoformat(),
            reason,
            app_id
        ))
        await con.commit()

    await state.clear()

    if cur.rowcount != 1:
        await message.answer("Заявка уже обработана.")
        return

    try:
        await message.bot.send_message(
            app["user_id"],
            "Спасибо за интерес к Apellas Community.\n\n"
            "К сожалению, заявка не одобрена.\n\n"
            f"<b>Причина:</b>\n{safe(reason)}\n\n"
            "Ты сможешь подать заявку повторно после установленного срока."
        )
    except Exception:
        pass

    await log_action(message.from_user.id, "rejected", app_id)
    await message.answer(f"❌ Заявка №{app_id} отклонена.")


# ============================================================
# STAFF MANAGEMENT
# ============================================================

@router.callback_query(F.data == "admin_staff")
async def staff_list(callback: CallbackQuery):
    if callback.from_user.id != OWNER_ID:
        await callback.answer("Только владелец может управлять командой.", show_alert=True)
        return

    async with await db() as con:
        cur = await con.execute("SELECT * FROM staff ORDER BY role")
        rows = await cur.fetchall()

    lines = ["<b>🛡️ КОМАНДА APELLAS</b>\n"]

    for row in rows:
        lines.append(
            f"• {safe(row['role'])}: <code>{row['user_id']}</code>"
        )

    lines += [
        "",
        "Добавить администратора:",
        "/staff_add ID admin",
        "",
        "Добавить модератора:",
        "/staff_add ID moderator",
        "",
        "Удалить участника команды:",
        "/staff_remove ID"
    ]

    await callback.message.answer("\n".join(lines))
    await callback.answer()


@router.message(Command("staff_add"))
async def staff_add(message: Message):
    if message.from_user.id != OWNER_ID:
        await message.answer("⛔ Только владелец.")
        return

    parts = (message.text or "").split()

    if len(parts) != 3 or not parts[1].isdigit():
        await message.answer("Формат: /staff_add ID admin|moderator")
        return

    if parts[2] not in ("admin", "moderator"):
        await message.answer("Допустимые роли: admin, moderator.")
        return

    user_id = int(parts[1])

    async with await db() as con:
        await con.execute(
            "INSERT OR REPLACE INTO staff(user_id,role) VALUES(?,?)",
            (user_id, parts[2])
        )
        await con.commit()

    await log_action(message.from_user.id, "staff_added", user_id)

    await message.answer(
        f"✅ Роль {parts[2]} назначена: <code>{user_id}</code>"
    )


@router.message(Command("staff_remove"))
async def staff_remove(message: Message):
    if message.from_user.id != OWNER_ID:
        await message.answer("⛔ Только владелец.")
        return

    parts = (message.text or "").split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /staff_remove ID")
        return

    user_id = int(parts[1])

    if user_id == OWNER_ID:
        await message.answer("Нельзя удалить владельца.")
        return

    async with await db() as con:
        await con.execute(
            "DELETE FROM staff WHERE user_id=?",
            (user_id,)
        )
        await con.commit()

    await log_action(message.from_user.id, "staff_removed", user_id)
    await message.answer("✅ Участник удалён из команды.")


# ============================================================
# BROADCAST
# ============================================================

@router.callback_query(F.data == "admin_broadcast")
async def broadcast_start(callback: CallbackQuery, state: FSMContext):
    if not await is_staff(callback.from_user.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return

    await state.set_state(Broadcast.message)

    await callback.message.answer(
        "📢 Отправь текст рассылки.\n\n"
        "Рассылка будет отправлена пользователям с одобренными заявками."
    )

    await callback.answer()


@router.message(Broadcast.message)
async def broadcast_send(message: Message, state: FSMContext):
    if not await is_staff(message.from_user.id):
        await state.clear()
        return

    text = (message.text or "").strip()

    if not text or len(text) > 3500:
        await message.answer("Текст должен содержать до 3500 символов.")
        return

    await state.clear()

    async with await db() as con:
        cur = await con.execute("""
            SELECT DISTINCT user_id
            FROM applications
            WHERE status='approved'
        """)
        recipients = await cur.fetchall()

    sent = 0
    failed = 0

    await message.answer(
        f"📢 Начинаю рассылку для {len(recipients)} пользователей..."
    )

    for recipient in recipients:
        try:
            await message.bot.send_message(
                recipient["user_id"],
                "📢 <b>НОВОСТИ APELLAS COMMUNITY</b>\n\n"
                + safe(text)
            )
            sent += 1
        except Exception:
            failed += 1

        await asyncio.sleep(0.05)

    await log_action(message.from_user.id, "broadcast", None)

    await message.answer(
        "<b>РАССЫЛКА ЗАВЕРШЕНА</b>\n\n"
        f"Успешно: {sent}\n"
        f"Ошибок: {failed}"
    )


# ============================================================
# CSV EXPORT
# ============================================================

@router.callback_query(F.data == "admin_export")
async def export_applications(callback: CallbackQuery):
    if callback.from_user.id != OWNER_ID:
        await callback.answer("Только владелец может экспортировать данные.", show_alert=True)
        return

    async with await db() as con:
        cur = await con.execute(
            "SELECT * FROM applications ORDER BY id DESC"
        )
        rows = await cur.fetchall()

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "ID", "User ID", "Username", "Name",
        "Status", "Created", "Answers", "Reason"
    ])

    for row in rows:
        writer.writerow([
            row["id"],
            row["user_id"],
            row["username"],
            row["full_name"],
            row["status"],
            row["created_at"],
            row["answers"],
            row["reason"]
        ])

    file = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    file.name = "apellas_applications.csv"

    from aiogram.types import BufferedInputFile

    await callback.message.answer_document(
        BufferedInputFile(file.getvalue(), filename=file.name),
        caption="📁 Экспорт заявок Apellas Community"
    )

    await callback.answer()


# ============================================================
# TRACK MEMBERS JOINING PRIVATE GROUP
# ============================================================

@router.chat_member()
async def track_join(event: ChatMemberUpdated):
    if event.chat.id != GROUP_ID:
        return

    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status

    members = {"member", "administrator", "creator"}

    if new_status in members and old_status not in members:
        user_id = event.new_chat_member.user.id

        async with await db() as con:
            await con.execute("""
                UPDATE applications
                SET joined_at=?
                WHERE id=(
                    SELECT id FROM applications
                    WHERE user_id=? AND status='approved'
                    ORDER BY id DESC LIMIT 1
                )
            """, (
                datetime.now(timezone.utc).isoformat(),
                user_id
            ))
            await con.commit()

        await log_action(user_id, "joined_group")

        try:
            await event.bot.send_message(
                OWNER_ID,
                "🎉 <b>НОВЫЙ УЧАСТНИК APELLAS!</b>\n\n"
                f"Telegram ID: <code>{user_id}</code>"
            )
        except Exception:
            pass


# ============================================================
# BOT STARTUP
# ============================================================

async def main():
    await init_db()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML
        )
    )

    dp = Dispatcher()
    dp.include_router(router)

    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="cancel", description="Отменить действие"),
        BotCommand(command="id", description="Узнать Telegram ID"),
        BotCommand(command="admin", description="Панель администрации")
    ])

    log.info("APELLAS COMMUNITY BOT STARTED")

    try:
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types()
        )
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
