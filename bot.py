import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatMemberStatus
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton, ReplyKeyboardMarkup,
    KeyboardButton, ChatPermissions
)
from dotenv import load_dotenv


# =========================================================
# CONFIG
# =========================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
GROUP_ID = int(os.getenv("GROUP_ID", "0"))
DATABASE_PATH = os.getenv("DATABASE_PATH", "apellas.db")

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в Railway Variables")

if not OWNER_ID:
    raise RuntimeError("Не задан OWNER_ID в Railway Variables")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("apellas")

bot = Bot(
    BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
dp = Dispatcher()


# =========================================================
# TEXTS / BUTTONS
# =========================================================

WELCOME = (
    "🎧 <b>APELLAS COMMUNITY</b>\n\n"
    "Добро пожаловать в творческое музыкальное сообщество.\n"
    "Здесь встречаются артисты, продюсеры, вокалисты "
    "и люди, которые живут музыкой.\n\n"
    "Подай заявку, расскажи о себе и покажи свои работы."
)

RULES = (
    "📜 <b>ПРАВИЛА APELLAS COMMUNITY</b>\n\n"
    "1. Уважай участников сообщества.\n"
    "2. Не допускай оскорблений, травли и угроз.\n"
    "3. Не публикуй спам и мошеннические ссылки.\n"
    "4. Не присваивай чужие работы.\n"
    "5. Соблюдай авторские права.\n"
    "6. Не засоряй чаты рекламой.\n"
    "7. Конфликты решай спокойно или обращайся к администрации.\n\n"
    "Администрация может выдавать предупреждения, муты и баны."
)

main_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="📝 Подать заявку"),
            KeyboardButton(text="👤 Мой профиль")
        ],
        [
            KeyboardButton(text="📜 Правила"),
            KeyboardButton(text="ℹ️ Помощь")
        ]
    ],
    resize_keyboard=True
)

admin_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(
                text="📥 Заявки",
                callback_data="admin:applications"
            )
        ],
        [
            InlineKeyboardButton(
                text="🔗 Установить ссылку",
                callback_data="admin:setlink"
            )
        ],
        [
            InlineKeyboardButton(
                text="👥 Участники",
                callback_data="admin:members"
            )
        ],
        [
            InlineKeyboardButton(
                text="🛡 Модерация",
                callback_data="admin:moderation"
            )
        ],
        [
            InlineKeyboardButton(
                text="📊 Статистика",
                callback_data="admin:stats"
            ),
            InlineKeyboardButton(
                text="📋 Журнал",
                callback_data="admin:logs"
            )
        ]
    ]
)


# =========================================================
# FSM
# =========================================================

class ApplicationForm(StatesGroup):
    nickname = State()
    location = State()
    role = State()
    experience = State()
    genres = State()
    portfolio = State()
    motivation = State()
    contribution = State()


class AdminStates(StatesGroup):
    invite_link = State()
    moderation_user = State()
    moderation_reason = State()
    moderation_duration = State()
    rejection_reason = State()


# =========================================================
# DATABASE
# =========================================================

async def db_execute(query, params=()):
    async with aiosqlite.connect(DATABASE_PATH) as con:
        await con.execute(query, params)
        await con.commit()


async def db_fetchone(query, params=()):
    async with aiosqlite.connect(DATABASE_PATH) as con:
        con.row_factory = aiosqlite.Row
        cur = await con.execute(query, params)
        return await cur.fetchone()


async def db_fetchall(query, params=()):
    async with aiosqlite.connect(DATABASE_PATH) as con:
        con.row_factory = aiosqlite.Row
        cur = await con.execute(query, params)
        return await cur.fetchall()


async def init_db():
    async with aiosqlite.connect(DATABASE_PATH) as con:
        await con.execute("""
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                nickname TEXT,
                location TEXT,
                role TEXT,
                experience TEXT,
                genres TEXT,
                portfolio TEXT,
                motivation TEXT,
                contribution TEXT,
                status TEXT DEFAULT 'pending',
                created_at TEXT,
                reviewed_at TEXT,
                reviewed_by INTEGER
            )
        """)

        await con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                nickname TEXT,
                joined_at TEXT
            )
        """)

        await con.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        await con.execute("""
            CREATE TABLE IF NOT EXISTS warnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                admin_id INTEGER NOT NULL,
                reason TEXT,
                created_at TEXT,
                active INTEGER DEFAULT 1
            )
        """)

        await con.execute("""
            CREATE TABLE IF NOT EXISTS moderation (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                admin_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                reason TEXT,
                until_time TEXT,
                created_at TEXT
            )
        """)

        await con.execute("""
            CREATE TABLE IF NOT EXISTS staff (
                user_id INTEGER PRIMARY KEY,
                role TEXT NOT NULL
            )
        """)

        await con.execute("""
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER,
                action TEXT,
                details TEXT,
                created_at TEXT
            )
        """)

        await con.commit()

    await db_execute(
        "INSERT OR IGNORE INTO staff(user_id, role) VALUES(?, ?)",
        (OWNER_ID, "owner")
    )

    for admin_id in ADMIN_IDS:
        await db_execute(
            "INSERT OR IGNORE INTO staff(user_id, role) VALUES(?, ?)",
            (admin_id, "admin")
        )


# =========================================================
# HELPERS
# =========================================================

def now():
    return datetime.now(timezone.utc).isoformat()


def is_admin_id(user_id):
    return user_id == OWNER_ID or user_id in ADMIN_IDS


async def is_staff(user_id):
    if is_admin_id(user_id):
        return True

    row = await db_fetchone(
        "SELECT user_id FROM staff WHERE user_id = ?",
        (user_id,)
    )
    return row is not None


async def is_owner(user_id):
    return user_id == OWNER_ID


async def log_action(admin_id, action, details=""):
    await db_execute(
        """
        INSERT INTO logs(admin_id, action, details, created_at)
        VALUES(?, ?, ?, ?)
        """,
        (admin_id, action, details, now())
    )


async def get_invite_link():
    row = await db_fetchone(
        "SELECT value FROM settings WHERE key = 'invite_link'"
    )
    return row["value"] if row else None


async def set_invite_link(link):
    await db_execute(
        """
        INSERT INTO settings(key, value)
        VALUES('invite_link', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (link,)
    )


async def send_to_staff(text, reply_markup=None):
    rows = await db_fetchall("SELECT user_id FROM staff")
    ids = {int(row["user_id"]) for row in rows}
    ids.add(OWNER_ID)

    for admin_id in ids:
        try:
            await bot.send_message(
                admin_id,
                text,
                reply_markup=reply_markup
            )
        except Exception as e:
            logger.warning("Не удалось отправить админу %s: %s", admin_id, e)


async def notify_user(user_id, text):
    try:
        await bot.send_message(user_id, text)
    except Exception:
        pass


def valid_invite_link(link):
    link = link.strip()
    return (
        link.startswith("https://t.me/+")
        or link.startswith("http://t.me/+")
        or link.startswith("https://t.me/joinchat/")
        or link.startswith("http://t.me/joinchat/")
    )


def parse_target(message):
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user.id

    parts = (message.text or "").split()
    if len(parts) >= 2 and parts[1].isdigit():
        return int(parts[1])

    return None


async def get_application(application_id):
    return await db_fetchone(
        "SELECT * FROM applications WHERE id = ?",
        (application_id,)
    )


def application_keyboard(application_id):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Одобрить",
                    callback_data=f"app:approve:{application_id}"
                ),
                InlineKeyboardButton(
                    text="❌ Отклонить",
                    callback_data=f"app:reject:{application_id}"
                )
            ]
        ]
    )


# =========================================================
# START / MENU
# =========================================================

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()

    user = message.from_user
    await db_execute(
        """
        INSERT INTO users(user_id, username, joined_at)
        VALUES(?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET username = excluded.username
        """,
        (user.id, user.username or "", now())
    )

    await message.answer(WELCOME, reply_markup=main_keyboard)


@dp.message(Command("help"))
@dp.message(F.text == "ℹ️ Помощь")
async def help_command(message: Message):
    await message.answer(
        "ℹ️ <b>Помощь Apellas Community</b>\n\n"
        "/start — главное меню\n"
        "/profile — твой профиль\n"
        "/rules — правила сообщества\n"
        "/cancel — отменить действие\n\n"
        "Для связи с администрацией напиши сообщение владельцу сообщества."
    )


@dp.message(Command("rules"))
@dp.message(F.text == "📜 Правила")
async def rules_command(message: Message):
    await message.answer(RULES)


@dp.message(Command("cancel"))
async def cancel_command(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Действие отменено.",
        reply_markup=main_keyboard
    )


# =========================================================
# APPLICATION FORM
# =========================================================

QUESTIONS = [
    ("nickname", "Как тебя зовут или какой у тебя творческий псевдоним?"),
    ("location", "Из какого ты города или страны?"),
    ("role", "Чем занимаешься в музыке? Например: артист, битмейкер, звукорежиссёр."),
    ("experience", "Как давно ты занимаешься музыкой?"),
    ("genres", "В каких жанрах работаешь или какие жанры любишь?"),
    ("portfolio", "Пришли ссылку на портфолио, трек, SoundCloud, YouTube, Spotify или другой пример работ."),
    ("motivation", "Почему хочешь попасть в Apellas Community?"),
    ("contribution", "Чем ты можешь быть полезен сообществу?")
]


async def ask_question(message, state, index):
    field, question = QUESTIONS[index]
    await state.set_state(getattr(ApplicationForm, field))
    await message.answer(f"🎧 <b>Вопрос {index + 1}/8</b>\n\n{question}")


@dp.message(Command("apply"))
@dp.message(F.text == "📝 Подать заявку")
async def apply_start(message: Message, state: FSMContext):
    if message.chat.type != "private":
        await message.answer("Подать заявку можно только в личных сообщениях с ботом.")
        return

    existing = await db_fetchone(
        """
        SELECT id, status FROM applications
        WHERE user_id = ? AND status IN ('pending', 'approved')
        ORDER BY id DESC LIMIT 1
        """,
        (message.from_user.id,)
    )

    if existing:
        if existing["status"] == "pending":
            await message.answer("⏳ Твоя заявка уже находится на рассмотрении.")
        else:
            await message.answer("✅ Твоя заявка уже была одобрена.")
        return

    await state.clear()
    await state.update_data(answers={})
    await message.answer(
        "📝 <b>Заявка в Apellas Community</b>\n\n"
        "Ответь на 8 вопросов. Портфолио обязательно.\n"
        "В любой момент можно написать /cancel."
    )
    await ask_question(message, state, 0)


async def save_answer(message: Message, state: FSMContext, field, next_index):
    value = (message.text or "").strip()

    if not value:
        await message.answer("Пожалуйста, отправь текстовый ответ.")
        return

    data = await state.get_data()
    answers = data.get("answers", {})
    answers[field] = value
    await state.update_data(answers=answers)

    if next_index < len(QUESTIONS):
        await ask_question(message, state, next_index)
        return

    user = message.from_user
    await db_execute(
        """
        INSERT INTO applications(
            user_id, username, nickname, location, role, experience,
            genres, portfolio, motivation, contribution, status, created_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
        (
            user.id,
            user.username or "",
            answers.get("nickname", ""),
            answers.get("location", ""),
            answers.get("role", ""),
            answers.get("experience", ""),
            answers.get("genres", ""),
            answers.get("portfolio", ""),
            answers.get("motivation", ""),
            answers.get("contribution", ""),
            now()
        )
    )

    row = await db_fetchone(
        "SELECT id FROM applications WHERE user_id = ? ORDER BY id DESC LIMIT 1",
        (user.id,)
    )
    application_id = row["id"]

    await state.clear()
    await message.answer(
        "✅ <b>Заявка отправлена!</b>\n\n"
        "Администрация рассмотрит её и сообщит тебе результат.",
        reply_markup=main_keyboard
    )

    application = await get_application(application_id)
    text = (
        f"📥 <b>НОВАЯ ЗАЯВКА #{application_id}</b>\n\n"
        f"👤 Пользователь: {application['nickname']}\n"
        f"🆔 ID: <code>{application['user_id']}</code>\n"
        f"Username: @{application['username'] or 'не указан'}\n\n"
        f"🌍 Город: {application['location']}\n"
        f"🎤 Роль: {application['role']}\n"
        f"⏳ Опыт: {application['experience']}\n"
        f"🎵 Жанры: {application['genres']}\n"
        f"🔗 Портфолио: {application['portfolio']}\n\n"
        f"💬 Почему хочет вступить:\n{application['motivation']}\n\n"
        f"🤝 Чем будет полезен:\n{application['contribution']}"
    )

    await send_to_staff(text, application_keyboard(application_id))


@dp.message(ApplicationForm.nickname)
async def answer_nickname(message: Message, state: FSMContext):
    await save_answer(message, state, "nickname", 1)


@dp.message(ApplicationForm.location)
async def answer_location(message: Message, state: FSMContext):
    await save_answer(message, state, "location", 2)


@dp.message(ApplicationForm.role)
async def answer_role(message: Message, state: FSMContext):
    await save_answer(message, state, "role", 3)


@dp.message(ApplicationForm.experience)
async def answer_experience(message: Message, state: FSMContext):
    await save_answer(message, state, "experience", 4)


@dp.message(ApplicationForm.genres)
async def answer_genres(message: Message, state: FSMContext):
    await save_answer(message, state, "genres", 5)


@dp.message(ApplicationForm.portfolio)
async def answer_portfolio(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if not re.match(r"^https?://", value, re.I):
        await message.answer("Нужна ссылка, начинающаяся с https:// или http://")
        return
    await save_answer(message, state, "portfolio", 6)


@dp.message(ApplicationForm.motivation)
async def answer_motivation(message: Message, state: FSMContext):
    await save_answer(message, state, "motivation", 7)


@dp.message(ApplicationForm.contribution)
async def answer_contribution(message: Message, state: FSMContext):
    await save_answer(message, state, "contribution", 8)


# =========================================================
# PROFILE
# =========================================================

@dp.message(Command("profile"))
@dp.message(F.text == "👤 Мой профиль")
async def profile(message: Message):
    row = await db_fetchone(
        """
        SELECT * FROM applications
        WHERE user_id = ?
        ORDER BY id DESC LIMIT 1
        """,
        (message.from_user.id,)
    )

    if not row:
        await message.answer("У тебя пока нет анкеты. Нажми «📝 Подать заявку».")
        return

    status_names = {
        "pending": "⏳ На рассмотрении",
        "approved": "✅ Одобрена",
        "rejected": "❌ Отклонена"
    }

    await message.answer(
        f"👤 <b>ТВОЙ ПРОФИЛЬ</b>\n\n"
        f"Псевдоним: {row['nickname']}\n"
        f"Город: {row['location']}\n"
        f"Деятельность: {row['role']}\n"
        f"Опыт: {row['experience']}\n"
        f"Жанры: {row['genres']}\n"
        f"Портфолио: {row['portfolio']}\n\n"
        f"Статус заявки: {status_names.get(row['status'], row['status'])}"
    )


# =========================================================
# ADMIN PANEL
# =========================================================

@dp.message(Command("admin"))
async def admin_command(message: Message):
    if not await is_staff(message.from_user.id):
        return

    await message.answer(
        "🛡 <b>APELLAS — ПАНЕЛЬ АДМИНИСТРАТОРА</b>\n\n"
        "Выбери нужный раздел:",
        reply_markup=admin_keyboard
    )


@dp.callback_query(F.data == "admin:applications")
async def admin_applications(call: CallbackQuery):
    if not await is_staff(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    rows = await db_fetchall(
        """
        SELECT id, nickname, user_id, created_at
        FROM applications
        WHERE status = 'pending'
        ORDER BY id DESC LIMIT 20
        """
    )

    if not rows:
        await call.message.answer("📭 Новых заявок нет.")
        await call.answer()
        return

    await call.message.answer("📥 <b>Заявки на рассмотрении:</b>")

    for row in rows:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Открыть заявку",
                        callback_data=f"app:view:{row['id']}"
                    )
                ]
            ]
        )
        await call.message.answer(
            f"Заявка #{row['id']}\n"
            f"Псевдоним: {row['nickname']}\n"
            f"ID: <code>{row['user_id']}</code>\n"
            f"Дата: {row['created_at']}",
            reply_markup=keyboard
        )

    await call.answer()


@dp.callback_query(F.data.startswith("app:view:"))
async def view_application(call: CallbackQuery):
    if not await is_staff(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    application_id = int(call.data.split(":")[2])
    row = await get_application(application_id)

    if not row:
        await call.answer("Заявка не найдена", show_alert=True)
        return

    text = (
        f"📥 <b>ЗАЯВКА #{application_id}</b>\n\n"
        f"👤 {row['nickname']}\n"
        f"🆔 <code>{row['user_id']}</code>\n"
        f"Username: @{row['username'] or 'не указан'}\n"
        f"🌍 {row['location']}\n"
        f"🎤 {row['role']}\n"
        f"⏳ {row['experience']}\n"
        f"🎵 {row['genres']}\n"
        f"🔗 {row['portfolio']}\n\n"
        f"💬 {row['motivation']}\n\n"
        f"🤝 {row['contribution']}\n\n"
        f"Статус: {row['status']}"
    )

    await call.message.answer(
        text,
        reply_markup=application_keyboard(application_id)
    )
    await call.answer()


@dp.callback_query(F.data.startswith("app:approve:"))
async def approve_application(call: CallbackQuery):
    if not await is_staff(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    application_id = int(call.data.split(":")[2])
    row = await get_application(application_id)

    if not row or row["status"] != "pending":
        await call.answer("Заявка уже обработана или не найдена.", show_alert=True)
        return

    link = await get_invite_link()

    if not link:
        await call.answer(
            "Сначала установи ссылку в админ-панели!",
            show_alert=True
        )
        return

    await db_execute(
        """
        UPDATE applications
        SET status = 'approved', reviewed_at = ?, reviewed_by = ?
        WHERE id = ? AND status = 'pending'
        """,
        (now(), call.from_user.id, application_id)
    )

    await db_execute(
        """
        INSERT INTO users(user_id, username, nickname, joined_at)
        VALUES(?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET nickname = excluded.nickname
        """,
        (
            row["user_id"],
            row["username"] or "",
            row["nickname"] or "",
            now()
        )
    )

    await notify_user(
        row["user_id"],
        "🎉 <b>ТВОЯ ЗАЯВКА ОДОБРЕНА!</b>\n\n"
        "Добро пожаловать в Apellas Community.\n\n"
        f"🔗 <b>Ссылка для вступления:</b>\n{link}\n\n"
        "Пожалуйста, ознакомься с правилами сообщества."
    )

    await log_action(
        call.from_user.id,
        "APPROVE",
        f"Заявка #{application_id}, пользователь {row['user_id']}"
    )

    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.answer(
        f"✅ Заявка #{application_id} одобрена.\n"
        f"Ссылка отправлена пользователю."
    )
    await call.answer("Одобрено")


@dp.callback_query(F.data.startswith("app:reject:"))
async def reject_application(call: CallbackQuery, state: FSMContext):
    if not await is_staff(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    application_id = int(call.data.split(":")[2])
    row = await get_application(application_id)

    if not row or row["status"] != "pending":
        await call.answer("Заявка уже обработана.", show_alert=True)
        return

    await state.set_state(AdminStates.rejection_reason)
    await state.update_data(reject_application_id=application_id)

    await call.message.answer(
        f"Напиши причину отклонения заявки #{application_id}.\n"
        "Для отмены отправь /cancel."
    )
    await call.answer()


@dp.message(AdminStates.rejection_reason)
async def reject_reason(message: Message, state: FSMContext):
    if not await is_staff(message.from_user.id):
        await state.clear()
        return

    data = await state.get_data()
    application_id = data["reject_application_id"]
    row = await get_application(application_id)
    reason = (message.text or "").strip()

    if not row or row["status"] != "pending":
        await message.answer("Заявка уже обработана.")
        await state.clear()
        return

    await db_execute(
        """
        UPDATE applications
        SET status = 'rejected', reviewed_at = ?, reviewed_by = ?
        WHERE id = ?
        """,
        (now(), message.from_user.id, application_id)
    )

    await notify_user(
        row["user_id"],
        "❌ <b>Твоя заявка в Apellas Community отклонена.</b>\n\n"
        f"Причина: {reason}"
    )

    await log_action(
        message.from_user.id,
        "REJECT",
        f"Заявка #{application_id}: {reason}"
    )

    await message.answer(f"❌ Заявка #{application_id} отклонена.")
    await state.clear()


# =========================================================
# INVITE LINK MANAGEMENT
# =========================================================

@dp.callback_query(F.data == "admin:setlink")
async def admin_setlink(call: CallbackQuery, state: FSMContext):
    if not await is_owner(call.from_user.id):
        await call.answer("Только владелец может менять ссылку.", show_alert=True)
        return

    await state.set_state(AdminStates.invite_link)
    await call.message.answer(
        "🔗 <b>УСТАНОВКА ССЫЛКИ</b>\n\n"
        "Отправь новую пригласительную ссылку Telegram.\n"
        "Поддерживаются ссылки вида:\n"
        "<code>https://t.me/+XXXXX</code>\n\n"
        "Старая ссылка будет заменена.\n"
        "Для отмены отправь /cancel."
    )
    await call.answer()


@dp.message(AdminStates.invite_link)
async def save_new_link(message: Message, state: FSMContext):
    if not await is_owner(message.from_user.id):
        await state.clear()
        return

    link = (message.text or "").strip()

    if not valid_invite_link(link):
        await message.answer(
            "❌ Не похоже на пригласительную ссылку Telegram.\n"
            "Отправь ссылку формата https://t.me/+XXXXX"
        )
        return

    await set_invite_link(link)
    await log_action(message.from_user.id, "SET_LINK", "Ссылка приглашения изменена")

    await message.answer(
        "✅ <b>Ссылка сохранена!</b>\n\n"
        "Теперь при одобрении заявки бот будет отправлять эту ссылку."
    )
    await state.clear()


@dp.message(Command("setlink"))
async def setlink_command(message: Message):
    if not await is_owner(message.from_user.id):
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not valid_invite_link(parts[1]):
        await message.answer(
            "Использование:\n/setlink https://t.me/+XXXXX"
        )
        return

    await set_invite_link(parts[1].strip())
    await log_action(message.from_user.id, "SET_LINK", "Ссылка изменена командой")
    await message.answer("✅ Пригласительная ссылка обновлена.")


# =========================================================
# MODERATION MENU
# =========================================================

@dp.callback_query(F.data == "admin:moderation")
async def moderation_menu(call: CallbackQuery):
    if not await is_staff(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚠️ Выдать варн", callback_data="mod:warn"),
                InlineKeyboardButton(text="🔇 Выдать мут", callback_data="mod:mute")
            ],
            [
                InlineKeyboardButton(text="🔨 Забанить", callback_data="mod:ban"),
                InlineKeyboardButton(text="♻️ Разбанить", callback_data="mod:unban")
            ],
            [
                InlineKeyboardButton(text="🔊 Снять мут", callback_data="mod:unmute"),
                InlineKeyboardButton(text="📋 Варны", callback_data="mod:warns")
            ]
        ]
    )

    await call.message.answer(
        "🛡 <b>МОДЕРАЦИЯ</b>\n\n"
        "Выбери действие. Для команд можно использовать ID пользователя "
        "или ответить на его сообщение.",
        reply_markup=keyboard
    )
    await call.answer()


@dp.callback_query(F.data.startswith("mod:"))
async def moderation_action(call: CallbackQuery, state: FSMContext):
    if not await is_staff(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    action = call.data.split(":")[1]

    if action == "warns":
        await call.message.answer(
            "Используй команду:\n/warns USER_ID"
        )
        await call.answer()
        return

    await state.set_state(AdminStates.moderation_user)
    await state.update_data(moderation_action=action)

    names = {
        "warn": "выдать предупреждение",
        "mute": "выдать мут",
        "ban": "забанить",
        "unban": "разбанить",
        "unmute": "снять мут"
    }

    await call.message.answer(
        f"Отправь Telegram ID пользователя, которого нужно {names.get(action, action)}.\n"
        "Можно также ответить командой на сообщение пользователя.\n"
        "Для отмены отправь /cancel."
    )
    await call.answer()


@dp.message(AdminStates.moderation_user)
async def moderation_get_user(message: Message, state: FSMContext):
    if not await is_staff(message.from_user.id):
        await state.clear()
        return

    target = parse_target(message)

    if target is None:
        await message.answer("Не удалось определить ID. Отправь числовой Telegram ID.")
        return

    if target == OWNER_ID:
        await message.answer("Нельзя применять наказания к владельцу бота.")
        await state.clear()
        return

    data = await state.get_data()
    action = data["moderation_action"]

    await state.update_data(target_user=target)

    if action in ("unban", "unmute"):
        await execute_moderation(message, state, action, target, "Снято администрацией", None)
        return

    await state.set_state(AdminStates.moderation_reason)
    await message.answer("Напиши причину действия:")


@dp.message(AdminStates.moderation_reason)
async def moderation_get_reason(message: Message, state: FSMContext):
    if not await is_staff(message.from_user.id):
        await state.clear()
        return

    reason = (message.text or "").strip()
    if not reason:
        await message.answer("Укажи причину.")
        return

    data = await state.get_data()
    action = data["moderation_action"]
    target = data["target_user"]

    await state.update_data(moderation_reason=reason)

    if action == "warn" or action == "ban":
        await execute_moderation(message, state, action, target, reason, None)
        return

    await state.set_state(AdminStates.moderation_duration)
    await message.answer(
        "Укажи длительность в минутах.\n"
        "Например: 60 — час, 1440 — сутки, 10080 — неделя."
    )


@dp.message(AdminStates.moderation_duration)
async def moderation_get_duration(message: Message, state: FSMContext):
    if not await is_staff(message.from_user.id):
        await state.clear()
        return

    if not (message.text or "").strip().isdigit():
        await message.answer("Отправь длительность числом в минутах.")
        return

    minutes = int(message.text.strip())
    if minutes < 1 or minutes > 525600:
        await message.answer("Укажи от 1 минуты до 525600 минут.")
        return

    data = await state.get_data()
    await execute_moderation(
        message,
        state,
        data["moderation_action"],
        data["target_user"],
        data["moderation_reason"],
        minutes
    )


async def execute_moderation(message, state, action, target, reason, minutes):
    admin_id = message.from_user.id

    if GROUP_ID == 0:
        await message.answer("❌ Не задан GROUP_ID в Railway Variables.")
        await state.clear()
        return

    until = None
    until_iso = None

    try:
        if action == "warn":
            await db_execute(
                """
                INSERT INTO warnings(user_id, admin_id, reason, created_at)
                VALUES(?, ?, ?, ?)
                """,
                (target, admin_id, reason, now())
            )

            active = await db_fetchone(
                "SELECT COUNT(*) AS total FROM warnings WHERE user_id = ? AND active = 1",
                (target,)
            )
            count = active["total"]

            await db_execute(
                """
                INSERT INTO moderation(user_id, admin_id, action, reason, created_at)
                VALUES(?, ?, 'WARN', ?, ?)
                """,
                (target, admin_id, reason, now())
            )

            await notify_user(
                target,
                f"⚠️ <b>ТЕБЕ ВЫДАНО ПРЕДУПРЕЖДЕНИЕ</b>\n\n"
                f"Причина: {reason}\n"
                f"Активных предупреждений: {count}/3"
            )

            if count >= 3:
                until = datetime.now(timezone.utc) + timedelta(hours=24)
                until_iso = until.isoformat()
                await bot.restrict_chat_member(
                    GROUP_ID,
                    target,
                    permissions=ChatPermissions(can_send_messages=False),
                    until_date=until
                )
                await db_execute(
                    """
                    INSERT INTO moderation(user_id, admin_id, action, reason, until_time, created_at)
                    VALUES(?, ?, 'AUTO_MUTE', ?, ?, ?)
                    """,
                    (target, admin_id, "3 предупреждения", until_iso, now())
                )
                await notify_user(
                    target,
                    "🔇 У тебя 3 активных предупреждения. "
                    "Выдан автоматический мут на 24 часа."
                )

            await log_action(admin_id, "WARN", f"{target}: {reason}; всего {count}")
            await message.answer(f"⚠️ Варн выдан пользователю <code>{target}</code>.\nАктивных варнов: {count}/3")

        elif action == "ban":
            await bot.ban_chat_member(GROUP_ID, target)
            await db_execute(
                """
                INSERT INTO moderation(user_id, admin_id, action, reason, created_at)
                VALUES(?, ?, 'BAN', ?, ?)
                """,
                (target, admin_id, reason, now())
            )
            await notify_user(target, f"🔨 Ты заблокирован в Apellas Community.\nПричина: {reason}")
            await log_action(admin_id, "BAN", f"{target}: {reason}")
            await message.answer(f"🔨 Пользователь <code>{target}</code> заблокирован.")

        elif action == "mute":
            until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
            until_iso = until.isoformat()

            await bot.restrict_chat_member(
                GROUP_ID,
                target,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until
            )
            await db_execute(
                """
                INSERT INTO moderation(user_id, admin_id, action, reason, until_time, created_at)
                VALUES(?, ?, 'MUTE', ?, ?, ?)
                """,
                (target, admin_id, reason, until_iso, now())
            )
            await notify_user(
                target,
                f"🔇 Тебе выдан мут на {minutes} минут.\nПричина: {reason}"
            )
            await log_action(admin_id, "MUTE", f"{target}: {minutes} минут; {reason}")
            await message.answer(f"🔇 Мут выдан пользователю <code>{target}</code> на {minutes} минут.")

        elif action == "unban":
            await bot.unban_chat_member(GROUP_ID, target, only_if_banned=True)
            await db_execute(
                """
                INSERT INTO moderation(user_id, admin_id, action, reason, created_at)
                VALUES(?, ?, 'UNBAN', ?, ?)
                """,
                (target, admin_id, reason, now())
            )
            await log_action(admin_id, "UNBAN", str(target))
            await message.answer(f"♻️ Бан пользователя <code>{target}</code> снят.")

        elif action == "unmute":
            await bot.restrict_chat_member(
                GROUP_ID,
                target,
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
            await db_execute(
                """
                INSERT INTO moderation(user_id, admin_id, action, reason, created_at)
                VALUES(?, ?, 'UNMUTE', ?, ?)
                """,
                (target, admin_id, reason, now())
            )
            await log_action(admin_id, "UNMUTE", str(target))
            await message.answer(f"🔊 Мут пользователя <code>{target}</code> снят.")

    except Exception as e:
        logger.exception("Ошибка модерации")
        await message.answer(
            "❌ Не удалось выполнить действие.\n\n"
            f"<code>{str(e)[:700]}</code>\n\n"
            "Проверь, что бот является администратором группы и имеет "
            "права блокировать участников и ограничивать участников."
        )

    await state.clear()


# =========================================================
# MODERATION COMMANDS
# =========================================================

@dp.message(Command("warn"))
async def cmd_warn(message: Message):
    if not await is_staff(message.from_user.id):
        return
    target = parse_target(message)
    parts = (message.text or "").split(maxsplit=2)
    if not target or len(parts) < 3:
        await message.answer("Использование: /warn USER_ID причина\nИли ответь на сообщение: /warn причина")
        return
    reason = parts[2] if parts[1].isdigit() else parts[1]
    await direct_moderation(message, "warn", target, reason)


@dp.message(Command("ban"))
async def cmd_ban(message: Message):
    if not await is_staff(message.from_user.id):
        return
    target = parse_target(message)
    parts = (message.text or "").split(maxsplit=2)
    if not target:
        await message.answer("Использование: /ban USER_ID причина")
        return
    reason = parts[2] if len(parts) > 2 and parts[1].isdigit() else (
        parts[1] if len(parts) > 1 and not parts[1].isdigit() else "Причина не указана"
    )
    await direct_moderation(message, "ban", target, reason)


@dp.message(Command("unban"))
async def cmd_unban(message: Message):
    if not await is_staff(message.from_user.id):
        return
    target = parse_target(message)
    if not target:
        await message.answer("Использование: /unban USER_ID")
        return
    await direct_moderation(message, "unban", target, "Снято администрацией")


@dp.message(Command("mute"))
async def cmd_mute(message: Message):
    if not await is_staff(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=3)
    target = parse_target(message)
    if not target:
        await message.answer("Использование: /mute USER_ID минуты причина")
        return

    if len(parts) >= 3 and parts[1].isdigit():
        minutes = int(parts[2]) if parts[2].isdigit() else 60
        reason = parts[3] if len(parts) > 3 else "Причина не указана"
    else:
        await message.answer("Использование: /mute USER_ID минуты причина")
        return

    await direct_moderation(message, "mute", target, reason, minutes)


@dp.message(Command("unmute"))
async def cmd_unmute(message: Message):
    if not await is_staff(message.from_user.id):
        return
    target = parse_target(message)
    if not target:
        await message.answer("Использование: /unmute USER_ID")
        return
    await direct_moderation(message, "unmute", target, "Снято администрацией")


async def direct_moderation(message, action, target, reason, minutes=None):
    if target == OWNER_ID:
        await message.answer("Нельзя применять наказания к владельцу.")
        return

    # Повторно используем ту же логику модерации
    class DummyState:
        async def clear(self):
            pass

    await execute_moderation(message, DummyState(), action, target, reason, minutes)


@dp.message(Command("warns"))
async def cmd_warns(message: Message):
    if not await is_staff(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: /warns USER_ID")
        return

    target = int(parts[1])
    rows = await db_fetchall(
        """
        SELECT id, reason, created_at FROM warnings
        WHERE user_id = ? AND active = 1
        ORDER BY id DESC
        """,
        (target,)
    )

    if not rows:
        await message.answer("У пользователя нет активных предупреждений.")
        return

    text = f"⚠️ <b>Активные предупреждения {target}</b>\n\n"
    for row in rows:
        text += f"#{row['id']} — {row['reason']}\nДата: {row['created_at']}\n\n"

    await message.answer(text)


@dp.message(Command("unwarn"))
async def cmd_unwarn(message: Message):
    if not await is_staff(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: /unwarn ID_ПРЕДУПРЕЖДЕНИЯ")
        return

    warning_id = int(parts[1])
    row = await db_fetchone(
        "SELECT * FROM warnings WHERE id = ? AND active = 1",
        (warning_id,)
    )
    if not row:
        await message.answer("Активное предупреждение не найдено.")
        return

    await db_execute(
        "UPDATE warnings SET active = 0 WHERE id = ?",
        (warning_id,)
    )
    await log_action(
        message.from_user.id,
        "UNWARN",
        f"Предупреждение #{warning_id} пользователя {row['user_id']}"
    )
    await message.answer(f"✅ Предупреждение #{warning_id} снято.")


# =========================================================
# MEMBERS / STATS / LOGS
# =========================================================

@dp.callback_query(F.data == "admin:members")
async def admin_members(call: CallbackQuery):
    if not await is_staff(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    rows = await db_fetchall(
        "SELECT user_id, username, nickname, joined_at FROM users ORDER BY joined_at DESC LIMIT 30"
    )

    if not rows:
        await call.message.answer("Пока нет сохранённых участников.")
    else:
        text = "👥 <b>ПОСЛЕДНИЕ УЧАСТНИКИ</b>\n\n"
        for row in rows:
            text += (
                f"• {row['nickname'] or 'Без имени'} "
                f"— <code>{row['user_id']}</code> "
                f"@{row['username'] or 'нет username'}\n"
            )
        await call.message.answer(text)

    await call.answer()


@dp.callback_query(F.data == "admin:stats")
async def admin_stats(call: CallbackQuery):
    if not await is_staff(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    users = await db_fetchone("SELECT COUNT(*) AS n FROM users")
    pending = await db_fetchone("SELECT COUNT(*) AS n FROM applications WHERE status='pending'")
    approved = await db_fetchone("SELECT COUNT(*) AS n FROM applications WHERE status='approved'")
    rejected = await db_fetchone("SELECT COUNT(*) AS n FROM applications WHERE status='rejected'")
    warnings = await db_fetchone("SELECT COUNT(*) AS n FROM warnings WHERE active=1")
    link = await get_invite_link()

    await call.message.answer(
        "📊 <b>СТАТИСТИКА APELLAS</b>\n\n"
        f"👥 Пользователей в базе: {users['n']}\n"
        f"⏳ Заявок на рассмотрении: {pending['n']}\n"
        f"✅ Одобрено: {approved['n']}\n"
        f"❌ Отклонено: {rejected['n']}\n"
        f"⚠️ Активных варнов: {warnings['n']}\n"
        f"🔗 Ссылка: {'установлена' if link else 'не установлена'}"
    )
    await call.answer()


@dp.callback_query(F.data == "admin:logs")
async def admin_logs(call: CallbackQuery):
    if not await is_owner(call.from_user.id):
        await call.answer("Только владелец может просматривать журнал.", show_alert=True)
        return

    rows = await db_fetchall(
        "SELECT * FROM logs ORDER BY id DESC LIMIT 20"
    )

    if not rows:
        await call.message.answer("Журнал пока пуст.")
    else:
        text = "📋 <b>ПОСЛЕДНИЕ ДЕЙСТВИЯ</b>\n\n"
        for row in rows:
            text += (
                f"#{row['id']} | {row['action']}\n"
                f"Админ: <code>{row['admin_id']}</code>\n"
                f"{row['details']}\n"
                f"{row['created_at']}\n\n"
            )
        await call.message.answer(text)

    await call.answer()


# =========================================================
# STAFF MANAGEMENT — OWNER ONLY
# =========================================================

@dp.message(Command("staff_add"))
async def staff_add(message: Message):
    if not await is_owner(message.from_user.id):
        return

    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or parts[2] not in ("admin", "moderator"):
        await message.answer(
            "Использование:\n"
            "/staff_add USER_ID admin\n"
            "/staff_add USER_ID moderator"
        )
        return

    user_id = int(parts[1])
    role = parts[2]

    await db_execute(
        """
        INSERT INTO staff(user_id, role)
        VALUES(?, ?)
        ON CONFLICT(user_id) DO UPDATE SET role = excluded.role
        """,
        (user_id, role)
    )

    await log_action(message.from_user.id, "STAFF_ADD", f"{user_id}: {role}")
    await message.answer(f"✅ Пользователь <code>{user_id}</code> добавлен в команду: {role}.")


@dp.message(Command("staff_remove"))
async def staff_remove(message: Message):
    if not await is_owner(message.from_user.id):
        return

    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /staff_remove USER_ID")
        return

    user_id = int(parts[1])
    if user_id == OWNER_ID:
        await message.answer("Нельзя удалить владельца.")
        return

    await db_execute("DELETE FROM staff WHERE user_id = ?", (user_id,))
    await log_action(message.from_user.id, "STAFF_REMOVE", str(user_id))
    await message.answer(f"✅ Пользователь <code>{user_id}</code> удалён из команды.")


@dp.message(Command("staff"))
async def staff_list(message: Message):
    if not await is_staff(message.from_user.id):
        return

    rows = await db_fetchall("SELECT user_id, role FROM staff ORDER BY role, user_id")
    text = "🛡 <b>КОМАНДА APELLAS</b>\n\n"

    for row in rows:
        text += f"• <code>{row['user_id']}</code> — {row['role']}\n"

    await message.answer(text)


# =========================================================
# ID HELPER
# =========================================================

@dp.message(Command("id"))
async def id_command(message: Message):
    await message.answer(
        f"🆔 ID этого чата: <code>{message.chat.id}</code>\n"
        f"Твой Telegram ID: <code>{message.from_user.id}</code>"
    )


# =========================================================
# FALLBACK
# =========================================================

@dp.message()
async def fallback(message: Message):
    if message.chat.type == "private":
        await message.answer(
            "Выбери действие в меню ниже или отправь /start.",
            reply_markup=main_keyboard
        )


# =========================================================
# STARTUP
# =========================================================

async def main():
    await init_db()

    me = await bot.get_me()
    logger.info("Bot started: @%s", me.username)

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(
        bot,
        allowed_updates=dp.resolve_used_update_types()
    )


if __name__ == "__main__":
    asyncio.run(main())
