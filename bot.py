import asyncio
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Optional

import aiohttp
import aiosqlite

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    ChatPermissions,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ChatJoinRequest,
)

# ============================================================
# НАСТРОЙКИ
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
COMMUNITY_CHAT_ID = int(os.getenv("COMMUNITY_CHAT_ID", "0"))

ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

DATA_DIR = os.getenv("DATA_DIR", "/data")
DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "apelas.db"))

WARN_LIMIT = int(os.getenv("WARN_LIMIT", "3"))
AUTO_MUTE_MINUTES = int(os.getenv("AUTO_MUTE_MINUTES", "60"))
MUTE_DEFAULT_MINUTES = int(os.getenv("MUTE_DEFAULT_MINUTES", "60"))

BLOCK_LINKS = os.getenv("BLOCK_LINKS", "true").lower() == "true"

FORBIDDEN_WORDS = [
    x.strip().lower()
    for x in os.getenv("FORBIDDEN_WORDS", "").split(",")
    if x.strip()
]

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = os.getenv(
    "OPENROUTER_MODEL",
    "openai/gpt-4o-mini"
)

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
YANDEX_MUSIC_TOKEN = os.getenv("YANDEX_MUSIC_TOKEN", "")

START_STICKER_ID = (
    "CAACAgIAAxkBAAFZB-drGa0itsj6Blvh49SkDpetJk_p9wAChJAAArIYwEi4foAj07bz4j0E"
)

APPLICATION_STICKER_ID = (
    "CAACAgIAAxkBAAFZB-trGa5LrhPrUNLkRRomxOLi6nhCXAACPpgAAszkuUiURVHEESVqdj0E"
)

# ============================================================
# ЛОГИ
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("apelas")

# ============================================================
# BOT / DISPATCHER
# ============================================================

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная BOT_TOKEN")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

BOT_ID = 0
BOT_USERNAME = ""

db: Optional[aiosqlite.Connection] = None

# Антифлуд в оперативной памяти
message_times = {}

# ============================================================
# СОСТОЯНИЯ АНКЕТЫ
# ============================================================

APPLICATION_QUESTIONS = [
    "Как тебя зовут и как к тебе обращаться?",
    "Сколько тебе лет?",
    "Из какого ты города или страны?",
    "Какие у тебя интересы и увлечения?",
    "Почему хочешь вступить в наше сообщество?",
    "Как часто планируешь быть активным?",
    "Был ли у тебя опыт в других сообществах?",
    "Как обычно решаешь конфликты?",
    "Чем ты можешь быть полезен нашему сообществу?",
    "Есть ли у тебя знакомые в нашем сообществе?"
]


class ApplicationForm(StatesGroup):
    answering = State()


class AppealForm(StatesGroup):
    answering = State()


# ============================================================
# БАЗА ДАННЫХ
# ============================================================

async def db_exec(query, params=()):
    await db.execute(query, params)
    await db.commit()


async def db_fetchone(query, params=()):
    async with db.execute(query, params) as cursor:
        return await cursor.fetchone()


async def db_fetchall(query, params=()):
    async with db.execute(query, params) as cursor:
        return await cursor.fetchall()


async def ensure_column(table, column, definition):
    columns = await db_fetchall(f"PRAGMA table_info({table})")
    names = {row[1] for row in columns}

    if column not in names:
        await db_exec(
            f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
        )


async def init_db():
    global db

    os.makedirs(DATA_DIR, exist_ok=True)

    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row

    await db_exec("PRAGMA journal_mode=WAL")
    await db_exec("PRAGMA foreign_keys=ON")

    await db_exec("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            joined_at TEXT,
            last_seen TEXT,
            messages INTEGER DEFAULT 0,
            reputation INTEGER DEFAULT 0,
            blacklisted INTEGER DEFAULT 0
        )
    """)

    await db_exec("""
        CREATE TABLE IF NOT EXISTS applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            answers TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT,
            reviewed_by INTEGER,
            reviewed_at TEXT
        )
    """)

    await db_exec("""
        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            admin_id INTEGER,
            reason TEXT,
            created_at TEXT
        )
    """)

    await db_exec("""
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER,
            target_id INTEGER,
            text TEXT,
            status TEXT DEFAULT 'open',
            created_at TEXT,
            closed_by INTEGER
        )
    """)

    await db_exec("""
        CREATE TABLE IF NOT EXISTS appeals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            text TEXT,
            status TEXT DEFAULT 'open',
            created_at TEXT,
            closed_by INTEGER
        )
    """)

    await db_exec("""
        CREATE TABLE IF NOT EXISTS pending_invites (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            chat_id INTEGER,
            invite_link TEXT,
            application_id INTEGER,
            used INTEGER DEFAULT 0,
            created_at TEXT
        )
    """)

    await db_exec("""
        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER,
            user_id INTEGER,
            role TEXT,
            content TEXT,
            created_at TEXT
        )
    """)

    await db_exec("""
        CREATE TABLE IF NOT EXISTS audio_library (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            performer TEXT,
            file_id TEXT NOT NULL,
            added_by INTEGER,
            created_at TEXT
        )
    """)

    await db_exec("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    # Безопасное расширение старых таблиц
    await ensure_column("users", "username", "TEXT")
    await ensure_column("users", "full_name", "TEXT")
    await ensure_column("users", "joined_at", "TEXT")
    await ensure_column("users", "last_seen", "TEXT")
    await ensure_column("users", "messages", "INTEGER DEFAULT 0")
    await ensure_column("users", "reputation", "INTEGER DEFAULT 0")
    await ensure_column("users", "blacklisted", "INTEGER DEFAULT 0")

    await ensure_column("applications", "answers", "TEXT")
    await ensure_column("applications", "status", "TEXT DEFAULT 'pending'")
    await ensure_column("applications", "created_at", "TEXT")
    await ensure_column("applications", "reviewed_by", "INTEGER")
    await ensure_column("applications", "reviewed_at", "TEXT")

    await ensure_column("warnings", "admin_id", "INTEGER")
    await ensure_column("warnings", "reason", "TEXT")
    await ensure_column("warnings", "created_at", "TEXT")

    await ensure_column("reports", "status", "TEXT DEFAULT 'open'")
    await ensure_column("appeals", "status", "TEXT DEFAULT 'open'")

    log.info("База данных готова")


# ============================================================
# ОБЩИЕ ФУНКЦИИ
# ============================================================

def now_iso():
    return datetime.now(timezone.utc).isoformat()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def mention(user_id: int, name="пользователь"):
    return f'<a href="tg://user?id={user_id}">{name}</a>'


async def save_user(user):
    await db_exec("""
        INSERT INTO users (
            user_id, username, full_name, joined_at, last_seen
        )
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            full_name=excluded.full_name,
            last_seen=excluded.last_seen
    """, (
        user.id,
        user.username or "",
        user.full_name or "",
        now_iso(),
        now_iso()
    ))


async def update_activity(user_id):
    await db_exec("""
        INSERT INTO users (user_id, last_seen, messages)
        VALUES (?, ?, 1)
        ON CONFLICT(user_id) DO UPDATE SET
            last_seen=excluded.last_seen,
            messages=COALESCE(users.messages, 0) + 1
    """, (user_id, now_iso()))


async def is_blacklisted(user_id):
    row = await db_fetchone(
        "SELECT blacklisted FROM users WHERE user_id=?",
        (user_id,)
    )
    return bool(row and row["blacklisted"])


async def notify_admins(text, reply_markup=None):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                text,
                reply_markup=reply_markup,
                parse_mode="HTML"
            )
        except Exception as e:
            log.warning("Не удалось отправить сообщение админу %s: %s", admin_id, e)


async def safe_answer(message, text, **kwargs):
    try:
        await message.answer(text, **kwargs)
    except Exception as e:
        log.warning("Ошибка отправки сообщения: %s", e)


# ============================================================
# АДМИНСКАЯ КЛАВИАТУРА
# ============================================================

def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="📨 Заявки",
                callback_data="admin:applications"
            ),
            InlineKeyboardButton(
                text="🚨 Жалобы",
                callback_data="admin:reports"
            )
        ],
        [
            InlineKeyboardButton(
                text="⚖️ Апелляции",
                callback_data="admin:appeals"
            ),
            InlineKeyboardButton(
                text="📊 Статистика",
                callback_data="admin:stats"
            )
        ],
        [
            InlineKeyboardButton(
                text="🎵 Аудиотека",
                callback_data="admin:audio"
            )
        ]
    ])


# ============================================================
# СТАРТ И ПОМОЩЬ
# ============================================================

@dp.message(Command("start"))
async def start_handler(message: Message, state: FSMContext):
    await state.clear()
    await save_user(message.from_user)

    try:
        await message.answer_sticker(START_STICKER_ID)
    except Exception:
        pass

    await message.bot.send_chat_action(
        message.chat.id,
        "typing"
    )

    await asyncio.sleep(0.5)

    text = (
        f"привет, {message.from_user.first_name} 👋\n\n"
        "я апелас — бот нашего сообщества.\n\n"
        "здесь можно подать заявку, обратиться к администрации, "
        "пообщаться с ии и найти музыку.\n\n"
        "команды:\n"
        "/apply — подать заявку\n"
        "/appeal — отправить апелляцию\n"
        "/help — помощь"
    )

    if is_admin(message.from_user.id):
        text += "\n/admin — панель администратора"

    await message.answer(text)


@dp.message(Command("help"))
async def help_handler(message: Message):
    await message.answer(
        "📌 **Команды Апеласа**\n\n"
        "/apply — анкета для вступления\n"
        "/appeal — апелляция\n\n"
        "В группе:\n"
        "• `пожаловаться` — ответом на сообщение\n"
        "• `+rep` — повысить репутацию ответом на сообщение\n"
        "• `апелас найди трек название` — поиск музыки\n"
        "• `апелас кинь трек название` — поиск MP3 в аудиотеке\n\n"
        "Модераторы могут использовать команды наказаний "
        "ответом на сообщение участника.",
        parse_mode="Markdown"
    )


# ============================================================
# ЗАЯВКИ
# ============================================================

@dp.message(Command("apply"))
async def apply_handler(message: Message, state: FSMContext):
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Напиши мне в личные сообщения и отправь /apply.")
        return

    if await is_blacklisted(message.from_user.id):
        await message.answer(
            "Твоя возможность подавать заявки ограничена администрацией."
        )
        return

    existing = await db_fetchone("""
        SELECT id FROM applications
        WHERE user_id=? AND status='pending'
        ORDER BY id DESC LIMIT 1
    """, (message.from_user.id,))

    if existing:
        await message.answer("У тебя уже есть заявка на рассмотрении.")
        return

    await state.set_state(ApplicationForm.answering)
    await state.update_data(
        application_answers=[],
        question_index=0
    )

    await message.answer(
        "Давай заполним анкету. Ответь на 10 вопросов.\n\n"
        f"1/10. {APPLICATION_QUESTIONS[0]}"
    )


@dp.message(ApplicationForm.answering)
async def application_answer_handler(
    message: Message,
    state: FSMContext
):
    if message.chat.type != ChatType.PRIVATE:
        return

    if not message.text:
        await message.answer("Пожалуйста, отправь ответ текстом.")
        return

    data = await state.get_data()
    answers = data.get("application_answers", [])
    index = data.get("question_index", 0)

    answers.append(message.text.strip())
    index += 1

    if index < len(APPLICATION_QUESTIONS):
        await state.update_data(
            application_answers=answers,
            question_index=index
        )

        await message.answer(
            f"{index + 1}/10. {APPLICATION_QUESTIONS[index]}"
        )
        return

    answers_text = "\n\n".join(
        f"{i + 1}. {answer}"
        for i, answer in enumerate(answers)
    )

    await db_exec("""
        INSERT INTO applications (
            user_id, answers, status, created_at
        )
        VALUES (?, ?, 'pending', ?)
    """, (
        message.from_user.id,
        answers_text,
        now_iso()
    ))

    app = await db_fetchone(
        "SELECT last_insert_rowid() AS id"
    )
    app_id = app["id"]

    await state.clear()

    try:
        await message.answer_sticker(APPLICATION_STICKER_ID)
    except Exception:
        pass

    await message.answer(
        "заявка отправлена, ожидай одобрения ❤️"
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Одобрить",
                callback_data=f"app:approve:{app_id}"
            ),
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"app:reject:{app_id}"
            )
        ]
    ])

    await notify_admins(
        f"📨 <b>Новая заявка №{app_id}</b>\n"
        f"От: {mention(message.from_user.id, message.from_user.full_name)}\n"
        f"ID: <code>{message.from_user.id}</code>\n\n"
        f"{answers_text}",
        keyboard
    )


# ============================================================
# ОДОБРЕНИЕ И ОТКЛОНЕНИЕ ЗАЯВОК
# ============================================================

async def create_candidate_invite(application_id):
    app = await db_fetchone(
        "SELECT * FROM applications WHERE id=?",
        (application_id,)
    )

    if not app:
        return None

    user_id = app["user_id"]

    if not COMMUNITY_CHAT_ID:
        return None

    try:
        invite = await bot.create_chat_invite_link(
            chat_id=COMMUNITY_CHAT_ID,
            name=f"application_{application_id}",
            creates_join_request=True
        )

        await db_exec("""
            INSERT INTO pending_invites (
                user_id, chat_id, invite_link,
                application_id, used, created_at
            )
            VALUES (?, ?, ?, ?, 0, ?)
        """, (
            user_id,
            COMMUNITY_CHAT_ID,
            invite.invite_link,
            application_id,
            now_iso()
        ))

        return invite.invite_link

    except Exception as e:
        log.exception("Ошибка создания ссылки: %s", e)
        return None


@dp.callback_query(F.data.startswith("app:"))
async def application_decision_handler(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Недостаточно прав", show_alert=True)
        return

    parts = callback.data.split(":")
    action = parts[1]
    app_id = int(parts[2])

    app = await db_fetchone(
        "SELECT * FROM applications WHERE id=?",
        (app_id,)
    )

    if not app:
        await callback.answer("Заявка не найдена", show_alert=True)
        return

    user_id = app["user_id"]

    if action == "approve":
        await db_exec("""
            UPDATE applications
            SET status='approved', reviewed_by=?, reviewed_at=?
            WHERE id=?
        """, (callback.from_user.id, now_iso(), app_id))

        link = await create_candidate_invite(app_id)

        if link:
            try:
                await bot.send_message(
                    user_id,
                    "🎉 Твоя заявка одобрена!\n\n"
                    "Перейди по ссылке и отправь запрос на вступление:\n"
                    f"{link}"
                )

                await callback.message.edit_reply_markup(
                    reply_markup=None
                )
                await callback.message.answer(
                    f"Заявка №{app_id} одобрена. Ссылка отправлена кандидату."
                )

            except Exception:
                retry_keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[[
                        InlineKeyboardButton(
                            text="📩 Отправить ссылку кандидату",
                            callback_data=f"app:invite:{app_id}"
                        )
                    ]]
                )

                await callback.message.answer(
                    "Заявка одобрена, но кандидат не открыл личку с ботом. "
                    "Попроси его отправить /start, затем нажми кнопку.",
                    reply_markup=retry_keyboard
                )
        else:
            await callback.message.answer(
                "Не удалось создать ссылку. Проверь права бота в группе."
            )

        await callback.answer("Одобрено")

    elif action == "reject":
        await db_exec("""
            UPDATE applications
            SET status='rejected', reviewed_by=?, reviewed_at=?
            WHERE id=?
        """, (callback.from_user.id, now_iso(), app_id))

        try:
            await bot.send_message(
                user_id,
                "К сожалению, администрация отклонила твою заявку."
            )
        except Exception:
            pass

        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(f"Заявка №{app_id} отклонена.")
        await callback.answer("Отклонено")

    elif action == "invite":
        link = await create_candidate_invite(app_id)

        if not link:
            await callback.answer(
                "Не удалось создать ссылку",
                show_alert=True
            )
            return

        try:
            await bot.send_message(
                user_id,
                "Твоя заявка одобрена! Отправь запрос на вступление:\n"
                f"{link}"
            )
            await callback.message.answer("Ссылка отправлена.")
        except Exception:
            await callback.message.answer(
                "Кандидат ещё не запустил бота. Пусть отправит /start."
            )

        await callback.answer()


# ============================================================
# ЗАЯВКИ НА ВСТУПЛЕНИЕ В ГРУППУ
# ============================================================

@dp.chat_join_request()
async def join_request_handler(request: ChatJoinRequest):
    row = await db_fetchone("""
        SELECT * FROM pending_invites
        WHERE user_id=? AND chat_id=? AND used=0
        ORDER BY id DESC LIMIT 1
    """, (
        request.from_user.id,
        request.chat.id
    ))

    if not row:
        return

    try:
        await bot.approve_chat_join_request(
            chat_id=request.chat.id,
            user_id=request.from_user.id
        )

        await db_exec(
            "UPDATE pending_invites SET used=1 WHERE id=?",
            (row["id"],)
        )

        await db_exec(
            "UPDATE applications SET status='joined' WHERE id=?",
            (row["application_id"],)
        )

        await bot.send_message(
            request.from_user.id,
            "Добро пожаловать в сообщество! ❤️"
        )

    except Exception as e:
        log.exception("Ошибка одобрения вступления: %s", e)


# ============================================================
# ПРИВЕТСТВИЕ
# ============================================================

@dp.message(F.new_chat_members)
async def welcome_handler(message: Message):
    for user in message.new_chat_members:
        if user.is_bot:
            continue

        await save_user(user)

        await message.answer(
            f"Добро пожаловать, {mention(user.id, user.full_name)}! ❤️\n"
            "Рады видеть тебя в нашем сообществе.",
            parse_mode="HTML"
        )


# ============================================================
# МУТ / РАЗМУТ / БАН / РАЗБАН / ВАРНЫ
# ============================================================

def parse_duration(value):
    value = value.lower().strip()

    match = re.fullmatch(r"(\d+)\s*(м|мин|минут|ч|час|д|дн|дней)?", value)

    if not match:
        return MUTE_DEFAULT_MINUTES

    amount = int(match.group(1))
    unit = match.group(2) or "м"

    if unit.startswith("ч"):
        return amount * 60

    if unit.startswith("д"):
        return amount * 1440

    return amount


async def get_warn_count(user_id):
    row = await db_fetchone(
        "SELECT COUNT(*) AS amount FROM warnings WHERE user_id=?",
        (user_id,)
    )
    return row["amount"] if row else 0


async def mute_user(user_id, minutes):
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)

    permissions = ChatPermissions(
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
    )

    await bot.restrict_chat_member(
        chat_id=COMMUNITY_CHAT_ID,
        user_id=user_id,
        permissions=permissions,
        until_date=until
    )


async def unmute_user(user_id):
    permissions = ChatPermissions(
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

    await bot.restrict_chat_member(
        chat_id=COMMUNITY_CHAT_ID,
        user_id=user_id,
        permissions=permissions
    )


async def process_moderation(message: Message, text: str):
    if not is_admin(message.from_user.id):
        return False

    if not message.reply_to_message:
        return False

    target = message.reply_to_message.from_user

    if not target or target.is_bot:
        await message.reply("Не могу применить наказание к этому пользователю.")
        return True

    parts = text.strip().split(maxsplit=1)
    command = parts[0].lower()
    argument = parts[1] if len(parts) > 1 else ""

    try:
        if command == "бан":
            await bot.ban_chat_member(
                COMMUNITY_CHAT_ID,
                target.id
            )
            await message.reply(
                f"🔨 {mention(target.id, target.full_name)} забанен.\n"
                f"Причина: {argument or 'не указана'}",
                parse_mode="HTML"
            )
            return True

        if command == "разбан":
            await bot.unban_chat_member(
                COMMUNITY_CHAT_ID,
                target.id,
                only_if_banned=True
            )
            await message.reply("Пользователь разбанен.")
            return True

        if command == "мут":
            minutes = parse_duration(argument)
            await mute_user(target.id, minutes)
            await message.reply(
                f"🔇 Пользователь замьючен на {minutes} мин."
            )
            return True

        if command == "размут":
            await unmute_user(target.id)
            await message.reply("🔊 Мут снят.")
            return True

        if command == "варн":
            await db_exec("""
                INSERT INTO warnings (
                    user_id, admin_id, reason, created_at
                )
                VALUES (?, ?, ?, ?)
            """, (
                target.id,
                message.from_user.id,
                argument or "не указана",
                now_iso()
            ))

            count = await get_warn_count(target.id)

            await message.reply(
                f"⚠️ Выдано предупреждение.\n"
                f"У пользователя {count}/{WARN_LIMIT} предупреждений."
            )

            try:
                await bot.send_message(
                    target.id,
                    f"Тебе выдано предупреждение.\nПричина: {argument or 'не указана'}"
                )
            except Exception:
                pass

            if count >= WARN_LIMIT:
                await mute_user(target.id, AUTO_MUTE_MINUTES)
                await message.reply(
                    f"Порог предупреждений достигнут. "
                    f"Автоматический мут на {AUTO_MUTE_MINUTES} минут."
                )

            return True

        if command == "снятьварн":
            row = await db_fetchone("""
                SELECT id FROM warnings
                WHERE user_id=?
                ORDER BY id DESC LIMIT 1
            """, (target.id,))

            if not row:
                await message.reply("У пользователя нет предупреждений.")
                return True

            await db_exec(
                "DELETE FROM warnings WHERE id=?",
                (row["id"],)
            )

            count = await get_warn_count(target.id)
            await message.reply(
                f"Последний варн снят. Осталось: {count}."
            )
            return True

    except Exception as e:
        log.exception("Ошибка модерации: %s", e)
        await message.reply(
            "Не удалось выполнить действие. Проверь права бота в группе."
        )
        return True

    return False


# ============================================================
# ЖАЛОБЫ
# ============================================================

@dp.message(Command("report"))
async def report_command(message: Message):
    await message.answer(
        "Чтобы пожаловаться, ответь на сообщение участника словом "
        "`пожаловаться` и добавь причину.",
        parse_mode="Markdown"
    )


async def create_report(message: Message, reason: str):
    target = message.reply_to_message.from_user

    if not target:
        await message.reply("Не удалось определить пользователя.")
        return

    await db_exec("""
        INSERT INTO reports (
            reporter_id, target_id, text, status, created_at
        )
        VALUES (?, ?, ?, 'open', ?)
    """, (
        message.from_user.id,
        target.id,
        reason or "Причина не указана",
        now_iso()
    ))

    row = await db_fetchone(
        "SELECT last_insert_rowid() AS id"
    )
    report_id = row["id"]

    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Закрыть жалобу",
            callback_data=f"report:close:{report_id}"
        )
    ]])

    await notify_admins(
        f"🚨 <b>Жалоба №{report_id}</b>\n"
        f"От: {mention(message.from_user.id)}\n"
        f"На: {mention(target.id, target.full_name)}\n"
        f"Причина: {reason or 'не указана'}",
        keyboard
    )

    await message.reply("Жалоба отправлена администрации.")


@dp.callback_query(F.data.startswith("report:close:"))
async def close_report_handler(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    report_id = int(callback.data.split(":")[2])

    await db_exec("""
        UPDATE reports SET status='closed', closed_by=?
        WHERE id=?
    """, (callback.from_user.id, report_id))

    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Жалоба закрыта")


# ============================================================
# АПЕЛЛЯЦИИ
# ============================================================

@dp.message(Command("appeal"))
async def appeal_start(message: Message, state: FSMContext):
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Напиши мне в личку и отправь /appeal.")
        return

    await state.set_state(AppealForm.answering)
    await message.answer(
        "Опиши ситуацию и объясни, почему администрация должна пересмотреть решение."
    )


@dp.message(AppealForm.answering)
async def appeal_receive(message: Message, state: FSMContext):
    if message.chat.type != ChatType.PRIVATE or not message.text:
        return

    await db_exec("""
        INSERT INTO appeals (user_id, text, status, created_at)
        VALUES (?, ?, 'open', ?)
    """, (
        message.from_user.id,
        message.text,
        now_iso()
    ))

    row = await db_fetchone(
        "SELECT last_insert_rowid() AS id"
    )
    appeal_id = row["id"]

    await state.clear()

    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Закрыть апелляцию",
            callback_data=f"appeal:close:{appeal_id}"
        )
    ]])

    await notify_admins(
        f"⚖️ <b>Апелляция №{appeal_id}</b>\n"
        f"От: {mention(message.from_user.id)}\n"
        f"ID: <code>{message.from_user.id}</code>\n\n"
        f"{message.text}",
        keyboard
    )

    await message.answer("Апелляция отправлена администрации.")


@dp.callback_query(F.data.startswith("appeal:close:"))
async def close_appeal_handler(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    appeal_id = int(callback.data.split(":")[2])

    await db_exec("""
        UPDATE appeals SET status='closed', closed_by=?
        WHERE id=?
    """, (callback.from_user.id, appeal_id))

    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Апелляция закрыта")


# ============================================================
# РЕПУТАЦИЯ
# ============================================================

async def add_reputation(message: Message):
    if not message.reply_to_message:
        await message.reply("Используй +rep ответом на сообщение участника.")
        return

    target = message.reply_to_message.from_user

    if not target or target.id == message.from_user.id:
        await message.reply("Нельзя повышать репутацию самому себе.")
        return

    await save_user(target)

    await db_exec("""
        UPDATE users
        SET reputation=COALESCE(reputation, 0) + 1
        WHERE user_id=?
    """, (target.id,))

    await message.reply(
        f"⭐ Репутация пользователя {target.full_name} повышена."
    )


# ============================================================
# СТАТИСТИКА И АДМИН-ПАНЕЛЬ
# ============================================================

async def get_statistics():
    users = await db_fetchone("SELECT COUNT(*) AS n FROM users")
    apps = await db_fetchone(
        "SELECT COUNT(*) AS n FROM applications WHERE status='pending'"
    )
    reports = await db_fetchone(
        "SELECT COUNT(*) AS n FROM reports WHERE status='open'"
    )
    appeals = await db_fetchone(
        "SELECT COUNT(*) AS n FROM appeals WHERE status='open'"
    )
    warnings = await db_fetchone("SELECT COUNT(*) AS n FROM warnings")

    return (
        f"👥 Пользователей в базе: {users['n']}\n"
        f"📨 Заявок на рассмотрении: {apps['n']}\n"
        f"🚨 Открытых жалоб: {reports['n']}\n"
        f"⚖️ Открытых апелляций: {appeals['n']}\n"
        f"⚠️ Всего предупреждений: {warnings['n']}"
    )


@dp.message(Command("admin"))
async def admin_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        "🛠 Панель администратора",
        reply_markup=admin_keyboard()
    )


@dp.message(Command("stats"))
async def stats_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(await get_statistics())


@dp.callback_query(F.data.startswith("admin:"))
async def admin_menu_handler(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    section = callback.data.split(":")[1]

    if section == "stats":
        await callback.message.answer(await get_statistics())

    elif section == "applications":
        rows = await db_fetchall("""
            SELECT id, user_id, created_at
            FROM applications
            WHERE status='pending'
            ORDER BY id DESC LIMIT 10
        """)

        if not rows:
            await callback.message.answer("Открытых заявок нет.")
        else:
            for row in rows:
                await callback.message.answer(
                    f"Заявка №{row['id']}\n"
                    f"Пользователь: <code>{row['user_id']}</code>\n"
                    f"Создана: {row['created_at']}",
                    parse_mode="HTML"
                )

    elif section == "reports":
        rows = await db_fetchall("""
            SELECT id, reporter_id, target_id, text
            FROM reports
            WHERE status='open'
            ORDER BY id DESC LIMIT 10
        """)

        if not rows:
            await callback.message.answer("Открытых жалоб нет.")
        else:
            for row in rows:
                await callback.message.answer(
                    f"Жалоба №{row['id']}\n"
                    f"От: {row['reporter_id']}\n"
                    f"На: {row['target_id']}\n"
                    f"Причина: {row['text']}"
                )

    elif section == "appeals":
        rows = await db_fetchall("""
            SELECT id, user_id, text
            FROM appeals
            WHERE status='open'
            ORDER BY id DESC LIMIT 10
        """)

        if not rows:
            await callback.message.answer("Открытых апелляций нет.")
        else:
            for row in rows:
                await callback.message.answer(
                    f"Апелляция №{row['id']}\n"
                    f"Пользователь: {row['user_id']}\n\n"
                    f"{row['text']}"
                )

    elif section == "audio":
        rows = await db_fetchall(
            "SELECT id, title, performer FROM audio_library ORDER BY id DESC LIMIT 20"
        )

        if not rows:
            await callback.message.answer(
                "Аудиотека пока пустая.\n\n"
                "Чтобы добавить разрешённый MP3, отправь боту аудиофайл "
                "с подписью:\n"
                "/addtrack Исполнитель - Название"
            )
        else:
            text = "🎵 Аудиотека:\n\n"
            for row in rows:
                text += (
                    f"№{row['id']}: {row['performer']} — {row['title']}\n"
                )
            await callback.message.answer(text)

    await callback.answer()


# ============================================================
# ЧЁРНЫЙ СПИСОК
# ============================================================

@dp.message(Command("blacklist"))
async def blacklist_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.reply_to_message:
        await message.answer(
            "Ответь на сообщение пользователя командой /blacklist"
        )
        return

    target = message.reply_to_message.from_user

    await save_user(target)

    await db_exec(
        "UPDATE users SET blacklisted=1 WHERE user_id=?",
        (target.id,)
    )

    await message.answer(
        f"{target.full_name} добавлен в чёрный список."
    )


@dp.message(Command("unblacklist"))
async def unblacklist_command(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.reply_to_message:
        await message.answer(
            "Ответь на сообщение пользователя командой /unblacklist"
        )
        return

    target = message.reply_to_message.from_user

    await db_exec(
        "UPDATE users SET blacklisted=0 WHERE user_id=?",
        (target.id,)
    )

    await message.answer("Пользователь удалён из чёрного списка.")


# ============================================================
# ИИ: ИСТОРИЯ И ОТВЕТЫ
# ============================================================

AI_SYSTEM_PROMPT = """
Ты — Апелас, дружелюбный бот сообщества.
Общайся естественно, как живой собеседник.
Пиши коротко, преимущественно строчными буквами.
Не будь чрезмерно официальным.
Можешь спокойно воспринимать разговорный мат, но не оскорбляй людей.
Не выдумывай факты и не утверждай, что выполнял действия, которых не выполнял.
Если не знаешь ответ — скажи об этом.
"""


async def get_ai_history(chat_id, user_id):
    rows = await db_fetchall("""
        SELECT role, content
        FROM chat_history
        WHERE chat_id=? AND user_id=?
        ORDER BY id DESC LIMIT 12
    """, (chat_id, user_id))

    return list(reversed(rows))


async def save_ai_message(chat_id, user_id, role, content):
    await db_exec("""
        INSERT INTO chat_history (
            chat_id, user_id, role, content, created_at
        )
        VALUES (?, ?, ?, ?, ?)
    """, (
        chat_id,
        user_id,
        role,
        content[:5000],
        now_iso()
    ))

    await db_exec("""
        DELETE FROM chat_history
        WHERE chat_id=? AND user_id=?
        AND id NOT IN (
            SELECT id FROM chat_history
            WHERE chat_id=? AND user_id=?
            ORDER BY id DESC LIMIT 20
        )
    """, (
        chat_id, user_id, chat_id, user_id
    ))


async def ask_ai(chat_id, user_id, prompt):
    if not OPENROUTER_API_KEY:
        return "ии пока не подключён."

    history = await get_ai_history(chat_id, user_id)

    messages = [
        {"role": "system", "content": AI_SYSTEM_PROMPT}
    ]

    for item in history:
        messages.append({
            "role": item["role"],
            "content": item["content"]
        })

    messages.append({
        "role": "user",
        "content": prompt
    })

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json"
    }

    payload = {
        "model": OPENROUTER_MODEL,
        "messages": messages,
        "temperature": 0.8,
        "max_tokens": 500
    }

    try:
        timeout = aiohttp.ClientTimeout(total=45)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers=headers,
                json=payload
            ) as response:

                data = await response.json()

                if response.status != 200:
                    log.error("OpenRouter error: %s", data)
                    return "не получилось получить ответ от ии."

                answer = data["choices"][0]["message"]["content"].strip()

        await save_ai_message(chat_id, user_id, "user", prompt)
        await save_ai_message(chat_id, user_id, "assistant", answer)

        return answer[:4000]

    except Exception as e:
        log.exception("AI error: %s", e)
        return "что-то пошло не так, попробуй ещё раз."


# ============================================================
# РАСПОЗНАВАНИЕ ГОЛОСОВЫХ ЧЕРЕЗ GROQ
# ============================================================

async def transcribe_voice(message: Message):
    if not GROQ_API_KEY:
        return None

    voice = message.voice or message.audio

    if not voice:
        return None

    try:
        file = await bot.get_file(voice.file_id)

        buffer = BytesIO()
        await bot.download_file(
            file.file_path,
            destination=buffer
        )

        buffer.seek(0)

        form = aiohttp.FormData()
        form.add_field(
            "file",
            buffer,
            filename="voice.ogg",
            content_type="audio/ogg"
        )
        form.add_field(
            "model",
            "whisper-large-v3-turbo"
        )
        form.add_field(
            "response_format",
            "json"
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

                return data.get("text", "").strip()

    except Exception as e:
        log.exception("Voice transcription error: %s", e)
        return None


@dp.message(F.voice | F.audio)
async def voice_handler(message: Message):
    if message.chat.type != ChatType.PRIVATE:
        return

    await message.bot.send_chat_action(
        message.chat.id,
        "typing"
    )

    text = await transcribe_voice(message)

    if not text:
        await message.answer(
            "Не удалось распознать голосовое. "
            "Проверь GROQ_API_KEY в Railway."
        )
        return

    answer = await ask_ai(
        message.chat.id,
        message.from_user.id,
        text
    )

    await message.answer(
        f"🎙 Я распознал:\n{text}\n\n{answer}"
    )


# ============================================================
# ЯНДЕКС МУЗЫКА: ПОИСК
# ============================================================

def yandex_search_sync(query):
    if not YANDEX_MUSIC_TOKEN:
        return []

    try:
        from yandex_music import Client

        client = Client(YANDEX_MUSIC_TOKEN).init()
        result = client.search(query)

        tracks = []

        if result and result.tracks and result.tracks.results:
            for track in result.tracks.results[:5]:
                title = getattr(track, "title", "Без названия")

                artists = getattr(track, "artists", []) or []
                artist_names = [
                    getattr(artist, "name", "")
                    for artist in artists
                ]
                artist = ", ".join(x for x in artist_names if x)

                albums = getattr(track, "albums", []) or []
                album_id = (
                    getattr(albums[0], "id", None)
                    if albums else None
                )

                track_id = getattr(track, "id", None)

                if album_id and track_id:
                    url = (
                        "https://music.yandex.ru/album/"
                        f"{album_id}/track/{track_id}"
                    )
                else:
                    url = "https://music.yandex.ru"

                tracks.append({
                    "title": title,
                    "artist": artist,
                    "url": url
                })

        return tracks

    except Exception as e:
        log.exception("Yandex Music error: %s", e)
        return []


async def search_yandex(query):
    return await asyncio.to_thread(
        yandex_search_sync,
        query
    )


# ============================================================
# СОБСТВЕННАЯ АУДИОТЕКА: MP3
# ============================================================

def split_artist_title(value):
    if " - " in value:
        artist, title = value.split(" - ", 1)
        return artist.strip(), title.strip()

    return "", value.strip()


async def find_library_track(query):
    pattern = f"%{query.lower()}%"

    return await db_fetchone("""
        SELECT * FROM audio_library
        WHERE lower(title) LIKE ?
           OR lower(performer) LIKE ?
        ORDER BY id DESC LIMIT 1
    """, (pattern, pattern))


@dp.message(F.audio, F.caption.startswith("/addtrack"))
async def add_audio_handler(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.audio:
        return

    caption = message.caption or ""
    name = caption.replace("/addtrack", "", 1).strip()

    if not name:
        await message.reply(
            "Добавь подпись к MP3:\n"
            "/addtrack Исполнитель - Название"
        )
        return

    artist, title = split_artist_title(name)

    await db_exec("""
        INSERT INTO audio_library (
            title, performer, file_id, added_by, created_at
        )
        VALUES (?, ?, ?, ?, ?)
    """, (
        title,
        artist,
        message.audio.file_id,
        message.from_user.id,
        now_iso()
    ))

    await message.reply(
        f"🎵 Добавлено в аудиотеку:\n{artist} — {title}"
    )


async def send_requested_track(message: Message, query: str):
    track = await find_library_track(query)

    if track:
        await message.answer_audio(
            audio=track["file_id"],
            title=track["title"],
            performer=track["performer"] or None,
            caption=(
                f"🎵 {track['performer']} — {track['title']}\n"
                "Трек из аудиотеки сообщества."
            )
        )
        return

    results = await search_yandex(query)

    if not results:
        await message.reply(
            "Не нашёл этот трек в аудиотеке и не смог получить "
            "результаты поиска Яндекс Музыки."
        )
        return

    text = "🎵 Нашёл в Яндекс Музыке:\n\n"

    for index, item in enumerate(results[:5], start=1):
        text += (
            f"{index}. {item['artist']} — {item['title']}\n"
            f"{item['url']}\n\n"
        )

    text += (
        "В аудиотеке сообщества этого MP3 пока нет. "
        "Если у вас есть разрешённый аудиофайл, администратор "
        "может добавить его в библиотеку."
    )

    await message.reply(text)


async def process_music_command(message: Message, text: str):
    match = re.match(
        r"^\s*апелас\s+(найди трек|кинь трек)\s+(.+)$",
        text,
        flags=re.IGNORECASE
    )

    if not match:
        return False

    query = match.group(2).strip()

    if not query:
        await message.reply("Напиши название трека.")
        return True

    await message.bot.send_chat_action(
        message.chat.id,
        "typing"
    )

    await send_requested_track(message, query)
    return True


# ============================================================
# АНТИСПАМ
# ============================================================

def is_flood(user_id):
    current = time.time()
    times = message_times.setdefault(user_id, [])

    times[:] = [
        timestamp
        for timestamp in times
        if current - timestamp < 8
    ]

    times.append(current)

    return len(times) > 6


def contains_forbidden_word(text):
    lower = text.lower()

    for word in FORBIDDEN_WORDS:
        if word in lower:
            return True

    return False


def contains_link(text):
    return bool(
        re.search(
            r"(https?://|www\.|t\.me/|telegram\.me/)",
            text,
            flags=re.IGNORECASE
        )
    )


# ============================================================
# ОБРАБОТКА СООБЩЕНИЙ В ГРУППЕ
# ============================================================

@dp.message(
    F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}),
    F.text
)
async def group_text_handler(message: Message):
    if not message.from_user or message.from_user.is_bot:
        return

    user_id = message.from_user.id
    text = message.text.strip()

    await save_user(message.from_user)
    await update_activity(user_id)

    # 1. Команды модерации
    if is_admin(user_id):
        handled = await process_moderation(message, text)

        if handled:
            return

    # 2. Репутация
    if text.lower().startswith("+rep"):
        await add_reputation(message)
        return

    # 3. Жалоба ответом на сообщение
    if text.lower().startswith("пожаловаться"):
        if not message.reply_to_message:
            await message.reply(
                "Чтобы пожаловаться, ответь на сообщение участника."
            )
            return

        reason = text[len("пожаловаться"):].strip()
        await create_report(message, reason)
        return

    # 4. Музыкальные команды
    if await process_music_command(message, text):
        return

    # 5. Антиспам
    if is_flood(user_id) and not is_admin(user_id):
        try:
            await message.delete()
            await mute_user(user_id, 2)
        except Exception:
            pass
        return

    # 6. Запрещённые слова
    if contains_forbidden_word(text) and not is_admin(user_id):
        try:
            await message.delete()
        except Exception:
            pass
        return

    # 7. Ссылки
    if BLOCK_LINKS and contains_link(text) and not is_admin(user_id):
        try:
            await message.delete()
            await message.answer(
                f"{mention(user_id, message.from_user.full_name)}, "
                "ссылки в чате запрещены."
            )
        except Exception:
            pass
        return

    # 8. ИИ
    if not OPENROUTER_API_KEY:
        return

    reply_to_bot = (
        message.reply_to_message is not None
        and message.reply_to_message.from_user is not None
        and message.reply_to_message.from_user.id == BOT_ID
    )

    lowered = text.lower()

    invoked = (
        "апелас" in lowered
        or "апелас" in lowered.replace(",", " ")
    )

    if not invoked and not reply_to_bot:
        return

    prompt = text

    if invoked:
        prompt = re.sub(
            r"^\s*апелас[:,]?\s*",
            "",
            text,
            flags=re.IGNORECASE
        ).strip()

        if not prompt:
            prompt = text

    await message.bot.send_chat_action(
        message.chat.id,
        "typing"
    )

    answer = await ask_ai(
        message.chat.id,
        user_id,
        prompt
    )

    await message.reply(
        answer,
        reply_to_message_id=message.message_id
    )


# ============================================================
# ИИ В ЛИЧНЫХ СООБЩЕНИЯХ
# ============================================================

@dp.message(
    F.chat.type == ChatType.PRIVATE,
    F.text,
    StateFilter(None)
)
async def private_ai_handler(message: Message):
    text = message.text.strip()

    if text.startswith("/"):
        return

    if await process_music_command(message, text):
        return

    await message.bot.send_chat_action(
        message.chat.id,
        "typing"
    )

    answer = await ask_ai(
        message.chat.id,
        message.from_user.id,
        text
    )

    await message.answer(answer)


# ============================================================
# ДОБАВЛЕНИЕ АУДИО И УДАЛЕНИЕ АУДИО ИЗ БИБЛИОТЕКИ
# ============================================================

@dp.message(Command("delaudio"))
async def delete_audio_handler(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split(maxsplit=1)

    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: /delaudio ID")
        return

    audio_id = int(parts[1])

    await db_exec(
        "DELETE FROM audio_library WHERE id=?",
        (audio_id,)
    )

    await message.answer(f"Запись №{audio_id} удалена из аудиотеки.")


# ============================================================
# УЧЁТ АКТИВНОСТИ
# ============================================================

@dp.message(
    F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}),
    ~F.text
)
async def group_media_activity(message: Message):
    if message.from_user and not message.from_user.is_bot:
        await save_user(message.from_user)
        await update_activity(message.from_user.id)


# ============================================================
# ЗАПУСК
# ============================================================

async def main():
    global BOT_ID, BOT_USERNAME

    await init_db()

    me = await bot.get_me()
    BOT_ID = me.id
    BOT_USERNAME = me.username or ""

    log.info("Апелас запущен как @%s", BOT_USERNAME)

    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types()
        )
    finally:
        if db:
            await db.close()

        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
