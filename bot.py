import asyncio
import json
import os
import random
import secrets
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import urlparse

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    BotCommand,
)

# ============================================================
# APellas COMMUNITY 2.0 — настройки
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
GROUP_ID = int(os.getenv("GROUP_ID", "0"))
DATABASE_PATH = os.getenv("DATABASE_PATH", "apellas.db")
INVITE_TTL_HOURS = int(os.getenv("INVITE_TTL_HOURS", "24"))
REAPPLY_COOLDOWN_DAYS = int(os.getenv("REAPPLY_COOLDOWN_DAYS", "7"))

ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в переменных Railway")

if OWNER_ID:
    ADMIN_IDS.add(OWNER_ID)

router = Router()
dp = Dispatcher()
dp.include_router(router)

# ============================================================
# Вопросы анкеты
# ============================================================

QUESTIONS = [
    ("nickname", "Как тебя называть? Напиши свой творческий псевдоним."),
    ("location", "Из какого ты города или страны?"),
    ("role", "Чем занимаешься? Например: исполнитель, битмейкер, продюсер, автор, звукорежиссёр."),
    ("experience", "Как давно ты занимаешься музыкой?"),
    ("genres", "В каких жанрах работаешь или какие жанры любишь?"),
    ("portfolio", "Пришли ссылку на портфолио, трек, SoundCloud, YouTube, Spotify или другой пример работ."),
    ("motivation", "Почему хочешь попасть в Apellas Community?"),
    ("contribution", "Чем можешь быть полезен сообществу?"),
]

class ApplicationForm(StatesGroup):
    answering = State()

# ============================================================
# Клавиатуры
# ============================================================

def main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📝 Подать заявку"), KeyboardButton(text="👤 Мой профиль")],
            [KeyboardButton(text="🎮 Игры"), KeyboardButton(text="🏆 Рейтинг")],
            [KeyboardButton(text="🎁 Ежедневная награда"), KeyboardButton(text="📜 Правила")],
        ],
        resize_keyboard=True,
    )

def games_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✊ Камень–ножницы–бумага", callback_data="game_rps"),
        ],
        [
            InlineKeyboardButton(text="🎵 Музыкальная викторина", callback_data="game_quiz"),
        ],
        [
            InlineKeyboardButton(text="🎯 Ежедневное задание", callback_data="game_task"),
        ],
    ])

def review_keyboard(app_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Одобрить",
                callback_data=f"review:approve:{app_id}",
            ),
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"review:reject:{app_id}",
            ),
        ]
    ])

# ============================================================
# База данных
# ============================================================

async def init_db():
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                xp INTEGER DEFAULT 0,
                coins INTEGER DEFAULT 0,
                streak INTEGER DEFAULT 0,
                last_daily TEXT,
                last_task TEXT,
                created_at TEXT
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                data TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TEXT NOT NULL,
                reviewed_at TEXT,
                reviewer_id INTEGER,
                invite_link TEXT
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS game_sessions (
                session_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                answer TEXT NOT NULL,
                used INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS staff (
                user_id INTEGER PRIMARY KEY,
                added_by INTEGER,
                created_at TEXT NOT NULL
            )
        """)

        await db.commit()

async def ensure_user(user):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("""
            INSERT INTO users (user_id, username, full_name, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name
        """, (
            user.id,
            user.username or "",
            user.full_name or "",
            datetime.now(timezone.utc).isoformat(),
        ))
        await db.commit()

async def get_user(user_id):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM users WHERE user_id = ?",
            (user_id,),
        )
        return await cur.fetchone()

async def reward(user_id, xp=0, coins=0, action="activity"):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("""
            UPDATE users
            SET xp = xp + ?, coins = coins + ?
            WHERE user_id = ?
        """, (xp, coins, user_id))

        await db.execute("""
            INSERT INTO activity (user_id, action, created_at)
            VALUES (?, ?, ?)
        """, (
            user_id,
            action,
            datetime.now(timezone.utc).isoformat(),
        ))
        await db.commit()

async def latest_application(user_id):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT * FROM applications
            WHERE user_id = ?
            ORDER BY id DESC LIMIT 1
        """, (user_id,))
        return await cur.fetchone()

async def is_staff(user_id):
    if user_id in ADMIN_IDS:
        return True

    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute(
            "SELECT user_id FROM staff WHERE user_id = ?",
            (user_id,),
        )
        return await cur.fetchone() is not None

async def new_game(user_id, kind, answer):
    session_id = secrets.token_hex(5)

    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("""
            INSERT INTO game_sessions
            (session_id, user_id, kind, answer, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (
            session_id,
            user_id,
            kind,
            str(answer),
            datetime.now(timezone.utc).isoformat(),
        ))
        await db.commit()

    return session_id

async def use_game(session_id, user_id, kind):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT * FROM game_sessions
            WHERE session_id = ? AND user_id = ? AND kind = ? AND used = 0
        """, (session_id, user_id, kind))

        session = await cur.fetchone()

        if not session:
            return None

        await db.execute(
            "UPDATE game_sessions SET used = 1 WHERE session_id = ?",
            (session_id,),
        )
        await db.commit()
        return session

# ============================================================
# Уровни, профили и достижения
# ============================================================

def level_info(xp):
    level = xp // 100 + 1
    current = xp % 100
    return level, current

def achievements_for(xp, coins):
    achievements = []

    if xp >= 10:
        achievements.append("🌱 Первый шаг")
    if xp >= 100:
        achievements.append("🎧 Музыкальный энтузиаст")
    if xp >= 300:
        achievements.append("🔥 Активный участник")
    if xp >= 700:
        achievements.append("💎 Звезда сообщества")
    if xp >= 1500:
        achievements.append("👑 Легенда Apellas")
    if coins >= 100:
        achievements.append("🪙 Коллекционер")

    return achievements or ["Пока нет достижений — начни играть!"]

async def profile_text(user_id):
    user = await get_user(user_id)

    if not user:
        return "Профиль пока пуст."

    level, progress = level_info(user["xp"])
    achievements = achievements_for(user["xp"], user["coins"])

    return (
        "👤 <b>ТВОЙ ПРОФИЛЬ APellas</b>\n\n"
        f"⭐ Уровень: <b>{level}</b>\n"
        f"✨ Опыт: <b>{user['xp']} XP</b>\n"
        f"📊 До следующего уровня: <b>{100 - progress} XP</b>\n"
        f"🪙 Монеты: <b>{user['coins']}</b>\n"
        f"🔥 Серия наград: <b>{user['streak']} дн.</b>\n\n"
        "<b>🏅 Достижения:</b>\n"
        + "\n".join(achievements)
    )

# ============================================================
# Старт и меню
# ============================================================

@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await ensure_user(message.from_user)

    await message.answer(
        "🎧 <b>Добро пожаловать в Apellas Community!</b>\n\n"
        "Это пространство музыки, творчества, знакомств и коллабораций.\n\n"
        "Здесь ты можешь:\n"
        "📝 Подать заявку в закрытое сообщество\n"
        "🎮 Играть и зарабатывать XP и монеты\n"
        "🏆 Поднимать уровень и получать достижения\n"
        "👤 Следить за своим профилем\n\n"
        "Выбирай действие в меню ниже.",
        reply_markup=main_keyboard(),
    )

@router.message(Command("help"))
async def help_command(message: Message):
    await message.answer(
        "<b>Команды Apellas Community</b>\n\n"
        "/start — главное меню\n"
        "/apply — подать заявку\n"
        "/profile — твой профиль\n"
        "/bonus — ежедневная награда\n"
        "/quiz — музыкальная викторина\n"
        "/rps — камень–ножницы–бумага\n"
        "/task — ежедневное задание\n"
        "/top — рейтинг участников\n"
        "/rules — правила сообщества\n"
        "/id — узнать ID чата\n"
        "/admin — панель модерации",
        reply_markup=main_keyboard(),
    )

@router.message(Command("id"))
async def get_id(message: Message):
    await message.answer(
        f"🆔 ID этого чата: <code>{message.chat.id}</code>\n"
        f"Твой Telegram ID: <code>{message.from_user.id}</code>"
    )

@router.message(F.text == "📜 Правила")
@router.message(Command("rules"))
async def rules(message: Message):
    await message.answer(
        "📜 <b>ПРАВИЛА APELLAS COMMUNITY</b>\n\n"
        "1. Уважай участников и их творчество.\n"
        "2. Не спамь и не рекламируйся без разрешения.\n"
        "3. Не выдавай чужую музыку за свою.\n"
        "4. Критикуй конструктивно, без оскорблений.\n"
        "5. Не публикуй чужие личные данные.\n"
        "6. Не отправляй вредоносные ссылки и файлы.\n"
        "7. Поддерживай атмосферу сотрудничества.\n\n"
        "🎧 Создаём музыку и комьюнити вместе."
    )

# ============================================================
# Анкета участника
# ============================================================

async def begin_application(message: Message, state: FSMContext):
    user = message.from_user
    await ensure_user(user)

    previous = await latest_application(user.id)

    if previous and previous["status"] == "pending":
        await message.answer("⏳ Твоя заявка уже находится на рассмотрении.")
        return

    if previous and previous["status"] == "approved":
        await message.answer("✨ Ты уже принят в Apellas Community!")
        return

    if previous and previous["status"] == "rejected":
        reviewed_at = previous["reviewed_at"]

        if reviewed_at:
            try:
                reviewed = datetime.fromisoformat(reviewed_at)
                allowed = reviewed + timedelta(days=REAPPLY_COOLDOWN_DAYS)

                if datetime.now(timezone.utc) < allowed:
                    await message.answer(
                        "❌ Пока нельзя отправить новую заявку.\n"
                        f"Повторная подача будет доступна после "
                        f"<b>{allowed.strftime('%d.%m.%Y %H:%M UTC')}</b>."
                    )
                    return
            except ValueError:
                pass

    await state.clear()
    await state.update_data(answers=[], question=0)
    await state.set_state(ApplicationForm.answering)

    await message.answer(
        "📝 <b>Заявка в Apellas Community</b>\n\n"
        "Ответь на 8 вопросов. Отменить заполнение можно командой /cancel.\n\n"
        f"<b>1/8.</b> {QUESTIONS[0][1]}"
    )

@router.message(Command("apply"))
async def apply_command(message: Message, state: FSMContext):
    await begin_application(message, state)

@router.message(F.text == "📝 Подать заявку")
async def apply_button(message: Message, state: FSMContext):
    await begin_application(message, state)

@router.message(ApplicationForm.answering)
async def application_answer(message: Message, state: FSMContext, bot: Bot):
    if not message.text:
        await message.answer("Пожалуйста, отправь ответ текстом.")
        return

    answer = message.text.strip()

    if answer.startswith("/"):
        await message.answer("Сначала ответь на вопрос или используй /cancel.")
        return

    data = await state.get_data()
    answers = data.get("answers", [])
    question = data.get("question", 0)

    if question == 5:
        parsed = urlparse(answer)

        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            await message.answer(
                "🔗 Нужна полноценная ссылка, начинающаяся с https://"
            )
            return

    answers.append(answer)
    question += 1

    if question < len(QUESTIONS):
        await state.update_data(answers=answers, question=question)
        await message.answer(
            f"<b>{question + 1}/8.</b> {QUESTIONS[question][1]}"
        )
        return

    await state.clear()

    application_data = {
        QUESTIONS[i][0]: answers[i]
        for i in range(len(QUESTIONS))
    }

    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute("""
            INSERT INTO applications (user_id, data, status, created_at)
            VALUES (?, ?, 'pending', ?)
        """, (
            message.from_user.id,
            json.dumps(application_data, ensure_ascii=False),
            datetime.now(timezone.utc).isoformat(),
        ))
        app_id = cur.lastrowid
        await db.commit()

    await reward(message.from_user.id, xp=10, coins=5, action="application")

    await message.answer(
        "✅ <b>Заявка отправлена!</b>\n\n"
        "Администрация рассмотрит её вручную.\n"
        "Когда решение будет принято, я пришлю тебе сообщение.",
        reply_markup=main_keyboard(),
    )

    staff_ids = set(ADMIN_IDS)

    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute("SELECT user_id FROM staff")
        staff_ids.update(row[0] for row in await cur.fetchall())

    username = (
        f"@{message.from_user.username}"
        if message.from_user.username
        else "не указан"
    )

    text = (
        f"📥 <b>НОВАЯ ЗАЯВКА №{app_id}</b>\n\n"
        f"👤 Имя: {escape(message.from_user.full_name)}\n"
        f"🔗 Username: {escape(username)}\n"
        f"🆔 ID: <code>{message.from_user.id}</code>\n\n"
    )

    for key, label in QUESTIONS:
        text += f"<b>{label}</b>\n{escape(application_data[key])}\n\n"

    for staff_id in staff_ids:
        try:
            await bot.send_message(
                staff_id,
                text,
                reply_markup=review_keyboard(app_id),
            )
        except Exception:
            pass

@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Заполнение отменено.",
        reply_markup=main_keyboard(),
    )

# ============================================================
# Одобрение и отклонение заявок
# ============================================================

@router.callback_query(F.data.startswith("review:"))
async def review_application(call: CallbackQuery, bot: Bot):
    if not await is_staff(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    try:
        _, action, app_id_text = call.data.split(":")
        app_id = int(app_id_text)
    except (ValueError, AttributeError):
        await call.answer("Некорректная заявка.")
        return

    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM applications WHERE id = ?",
            (app_id,),
        )
        app = await cur.fetchone()

    if not app:
        await call.answer("Заявка не найдена.")
        return

    if app["status"] != "pending":
        await call.answer("Эта заявка уже обработана.")
        return

    now = datetime.now(timezone.utc).isoformat()

    if action == "approve":
        if not GROUP_ID:
            await call.answer(
                "Не задан GROUP_ID в Railway.",
                show_alert=True,
            )
            return

        try:
            invite = await bot.create_chat_invite_link(
                chat_id=GROUP_ID,
                name=f"Apellas application {app_id}",
                member_limit=1,
                expire_date=datetime.now(timezone.utc)
                + timedelta(hours=INVITE_TTL_HOURS),
            )
        except Exception as error:
            await call.answer(
                "Не удалось создать ссылку. Проверь права бота в группе.",
                show_alert=True,
            )
            print("Invite error:", repr(error))
            return

        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute("""
                UPDATE applications
                SET status = 'approved',
                    reviewed_at = ?,
                    reviewer_id = ?,
                    invite_link = ?
                WHERE id = ? AND status = 'pending'
            """, (now, call.from_user.id, invite.invite_link, app_id))
            await db.commit()

        try:
            await bot.send_message(
                app["user_id"],
                "🎉 <b>ТВОЯ ЗАЯВКА ОДОБРЕНА!</b>\n\n"
                "Добро пожаловать в Apellas Community.\n"
                "Вот твоя персональная ссылка для входа:\n\n"
                f"{invite.invite_link}\n\n"
                "Ссылка одноразовая и ограничена по времени.",
            )
        except Exception:
            pass

        await call.message.edit_reply_markup(reply_markup=None)
        await call.message.answer(
            f"✅ Заявка №{app_id} одобрена модератором "
            f"{call.from_user.id}."
        )
        await call.answer("Участник принят!")

    elif action == "reject":
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute("""
                UPDATE applications
                SET status = 'rejected',
                    reviewed_at = ?,
                    reviewer_id = ?
                WHERE id = ? AND status = 'pending'
            """, (now, call.from_user.id, app_id))
            await db.commit()

        try:
            await bot.send_message(
                app["user_id"],
                "Спасибо за интерес к Apellas Community.\n\n"
                "К сожалению, сейчас мы не можем одобрить твою заявку.\n"
                f"Повторно подать её можно через {REAPPLY_COOLDOWN_DAYS} дней.",
            )
        except Exception:
            pass

        await call.message.edit_reply_markup(reply_markup=None)
        await call.message.answer(f"❌ Заявка №{app_id} отклонена.")
        await call.answer("Заявка отклонена.")

# ============================================================
# Панель администрации
# ============================================================

@router.message(Command("admin"))
async def admin_panel(message: Message):
    if not await is_staff(message.from_user.id):
        await message.answer("⛔ Эта команда доступна только администрации.")
        return

    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT * FROM applications
            WHERE status = 'pending'
            ORDER BY id ASC LIMIT 20
        """)
        applications = await cur.fetchall()

    await message.answer(
        "🛡️ <b>ПАНЕЛЬ APELLAS</b>\n\n"
        f"Заявок на рассмотрении: <b>{len(applications)}</b>\n\n"
        "Команды:\n"
        "/stats — статистика\n"
        "/broadcast текст — рассылка\n"
        "/staff_add ID — добавить модератора\n"
        "/staff_remove ID — убрать модератора"
    )

    if not applications:
        await message.answer("📭 Новых заявок нет.")
        return

    for app in applications:
        data = json.loads(app["data"])
        text = (
            f"📥 <b>Заявка №{app['id']}</b>\n"
            f"🆔 ID: <code>{app['user_id']}</code>\n\n"
        )

        for key, label in QUESTIONS:
            text += f"<b>{label}</b>\n{escape(data.get(key, ''))}\n\n"

        await message.answer(
            text,
            reply_markup=review_keyboard(app["id"]),
        )

@router.message(Command("stats"))
async def stats(message: Message):
    if not await is_staff(message.from_user.id):
        return

    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM users")
        users_count = (await cur.fetchone())[0]

        cur = await db.execute(
            "SELECT COUNT(*) FROM applications WHERE status='pending'"
        )
        pending = (await cur.fetchone())[0]

        cur = await db.execute(
            "SELECT COUNT(*) FROM applications WHERE status='approved'"
        )
        approved = (await cur.fetchone())[0]

        cur = await db.execute(
            "SELECT COUNT(*) FROM applications WHERE status='rejected'"
        )
        rejected = (await cur.fetchone())[0]

    await message.answer(
        "📊 <b>СТАТИСТИКА APELLAS</b>\n\n"
        f"👥 Пользователей бота: <b>{users_count}</b>\n"
        f"⏳ Заявок на рассмотрении: <b>{pending}</b>\n"
        f"✅ Одобрено: <b>{approved}</b>\n"
        f"❌ Отклонено: <b>{rejected}</b>"
    )

@router.message(Command("staff_add"))
async def staff_add(message: Message):
    if message.from_user.id != OWNER_ID:
        await message.answer("⛔ Только владелец может управлять модераторами.")
        return

    parts = (message.text or "").split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /staff_add ID")
        return

    staff_id = int(parts[1])

    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("""
            INSERT OR IGNORE INTO staff (user_id, added_by, created_at)
            VALUES (?, ?, ?)
        """, (
            staff_id,
            message.from_user.id,
            datetime.now(timezone.utc).isoformat(),
        ))
        await db.commit()

    await message.answer(f"✅ Пользователь <code>{staff_id}</code> добавлен в модераторы.")

@router.message(Command("staff_remove"))
async def staff_remove(message: Message):
    if message.from_user.id != OWNER_ID:
        await message.answer("⛔ Только владелец может управлять модераторами.")
        return

    parts = (message.text or "").split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /staff_remove ID")
        return

    staff_id = int(parts[1])

    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("DELETE FROM staff WHERE user_id = ?", (staff_id,))
        await db.commit()

    await message.answer(f"Модератор <code>{staff_id}</code> удалён.")

@router.message(Command("broadcast"))
async def broadcast(message: Message, bot: Bot):
    if not await is_staff(message.from_user.id):
        return

    parts = (message.text or "").split(maxsplit=1)

    if len(parts) < 2:
        await message.answer("Использование: /broadcast текст сообщения")
        return

    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute("SELECT user_id FROM users")
        users = await cur.fetchall()

    sent = 0

    for row in users:
        try:
            await bot.send_message(row[0], parts[1])
            sent += 1
            await asyncio.sleep(0.04)
        except Exception:
            pass

    await message.answer(f"📢 Рассылка завершена. Отправлено: {sent}.")

# ============================================================
# Профиль и рейтинг
# ============================================================

@router.message(Command("profile"))
@router.message(F.text == "👤 Мой профиль")
async def profile(message: Message):
    await ensure_user(message.from_user)
    await message.answer(await profile_text(message.from_user.id))

@router.message(Command("top"))
@router.message(F.text == "🏆 Рейтинг")
async def leaderboard(message: Message):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT full_name, username, xp, coins
            FROM users
            ORDER BY xp DESC, coins DESC
            LIMIT 10
        """)
        rows = await cur.fetchall()

    if not rows:
        await message.answer("Пока рейтинг пуст.")
        return

    text = "🏆 <b>ТОП-10 APELLAS COMMUNITY</b>\n\n"
    medals = ["🥇", "🥈", "🥉"]

    for i, row in enumerate(rows):
        medal = medals[i] if i < 3 else f"{i + 1}."
        name = escape(row["full_name"] or row["username"] or "Участник")
        level, _ = level_info(row["xp"])
        text += (
            f"{medal} <b>{name}</b>\n"
            f"   ⭐ Уровень {level} · {row['xp']} XP · "
            f"🪙 {row['coins']}\n"
        )

    await message.answer(text)

# ============================================================
# Ежедневная награда и задания
# ============================================================

@router.message(Command("bonus"))
@router.message(F.text == "🎁 Ежедневная награда")
async def daily_bonus(message: Message):
    await ensure_user(message.from_user)
    today = datetime.now(timezone.utc).date().isoformat()

    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM users WHERE user_id = ?",
            (message.from_user.id,),
        )
        user = await cur.fetchone()

        if user["last_daily"] == today:
            await message.answer("🎁 Ты уже забрал сегодняшнюю награду. Возвращайся завтра!")
            return

        yesterday = (
            datetime.now(timezone.utc).date() - timedelta(days=1)
        ).isoformat()

        streak = user["streak"] + 1 if user["last_daily"] == yesterday else 1
        coins = min(10 + streak * 2, 50)

        await db.execute("""
            UPDATE users
            SET last_daily = ?, streak = ?, coins = coins + ?, xp = xp + 15
            WHERE user_id = ?
        """, (today, streak, coins, message.from_user.id))
        await db.commit()

    await message.answer(
        "🎁 <b>ЕЖЕДНЕВНАЯ НАГРАДА!</b>\n\n"
        "✨ +15 XP\n"
        f"🪙 +{coins} монет\n"
        f"🔥 Серия: {streak} дн.\n\n"
        "Заглядывай завтра за новой наградой!"
    )

@router.message(Command("task"))
@router.message(F.text == "🎯 Ежедневное задание")
async def daily_task(message: Message):
    await ensure_user(message.from_user)
    today = datetime.now(timezone.utc).date().isoformat()

    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT last_task FROM users WHERE user_id = ?",
            (message.from_user.id,),
        )
        user = await cur.fetchone()

        if user["last_task"] == today:
            await message.answer("🎯 Сегодняшнее задание уже выполнено. Новое будет завтра!")
            return

        await db.execute("""
            UPDATE users
            SET last_task = ?, xp = xp + 20, coins = coins + 10
            WHERE user_id = ?
        """, (today, message.from_user.id))
        await db.commit()

    tasks = [
        "Послушай новый трек и поддержи его автора.",
        "Познакомься с другим участником сообщества.",
        "Поделись идеей для музыкальной коллаборации.",
        "Напиши, какой музыкальный навык хочешь прокачать.",
        "Расскажи о музыке, которая вдохновляет тебя сейчас.",
    ]

    await message.answer(
        "🎯 <b>ЗАДАНИЕ ДНЯ ВЫПОЛНЕНО!</b>\n\n"
        f"{random.choice(tasks)}\n\n"
        "Награда:\n✨ +20 XP\n🪙 +10 монет\n\n"
        "Выполняй задания и развивай свой профиль!"
    )

# ============================================================
# Игры: камень–ножницы–бумага
# ============================================================

@router.message(Command("rps"))
@router.message(F.text == "🎮 Игры")
async def games_menu(message: Message):
    await message.answer(
        "🎮 <b>АРКАДА APELLAS</b>\n\n"
        "Играй, зарабатывай опыт и монеты!\n"
        "Выбирай игру:",
        reply_markup=games_keyboard(),
    )

@router.callback_query(F.data == "game_rps")
async def start_rps(call: CallbackQuery):
    await call.answer()

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✊ Камень", callback_data="rps:rock"),
            InlineKeyboardButton(text="✌️ Ножницы", callback_data="rps:scissors"),
            InlineKeyboardButton(text="📄 Бумага", callback_data="rps:paper"),
        ]
    ])

    await call.message.answer(
        "✊ <b>КАМЕНЬ — НОЖНИЦЫ — БУМАГА</b>\n\n"
        "Выбирай свой ход. Победа приносит XP и монеты!",
        reply_markup=keyboard,
    )

@router.callback_query(F.data.startswith("rps:"))
async def play_rps(call: CallbackQuery):
    choice = call.data.split(":")[1]
    options = ["rock", "scissors", "paper"]
    names = {
        "rock": "✊ Камень",
        "scissors": "✌️ Ножницы",
        "paper": "📄 Бумага",
    }

    if choice not in options:
        await call.answer("Неизвестный ход.")
        return

    bot_choice = random.choice(options)

    if choice == bot_choice:
        result = "🤝 Ничья!"
        xp, coins = 5, 2
    elif (
        (choice == "rock" and bot_choice == "scissors")
        or (choice == "scissors" and bot_choice == "paper")
        or (choice == "paper" and bot_choice == "rock")
    ):
        result = "🏆 Ты победил!"
        xp, coins = 15, 10
    else:
        result = "😈 На этот раз бот победил!"
        xp, coins = 2, 1

    await ensure_user(call.from_user)
    await reward(call.from_user.id, xp, coins, "rps")

    await call.message.edit_text(
        "✊ <b>РЕЗУЛЬТАТ ИГРЫ</b>\n\n"
        f"Ты: {names[choice]}\n"
        f"Бот: {names[bot_choice]}\n\n"
        f"{result}\n\n"
        f"✨ +{xp} XP\n"
        f"🪙 +{coins} монет"
    )
    await call.answer()

# ============================================================
# Игры: музыкальная викторина
# ============================================================

QUIZZES = [
    {
        "question": "Как называется скорость музыкального произведения?",
        "options": ["BPM", "EQ", "Reverb", "Stereo"],
        "answer": 0,
        "explanation": "BPM — количество ударов в минуту.",
    },
    {
        "question": "Что обычно делает эквалайзер?",
        "options": [
            "Меняет тональный баланс частот",
            "Добавляет текст песни",
            "Ускоряет интернет",
            "Создаёт обложку",
        ],
        "answer": 0,
        "explanation": "Эквалайзер позволяет менять уровень отдельных частот.",
    },
    {
        "question": "Как называется повторяющаяся часть песни?",
        "options": ["Припев", "Мастеринг", "Панорама", "Сэмплер"],
        "answer": 0,
        "explanation": "Припев — повторяющаяся часть композиции.",
    },
    {
        "question": "Что такое мастеринг?",
        "options": [
            "Финальная обработка готового микса",
            "Написание текста",
            "Запись видео",
            "Создание логотипа",
        ],
        "answer": 0,
        "explanation": "Мастеринг — финальный этап подготовки аудио к выпуску.",
    },
    {
        "question": "Что такое семпл?",
        "options": [
            "Фрагмент звука или записи",
            "Название микрофона",
            "Музыкальный жанр",
            "Тип наушников",
        ],
        "answer": 0,
        "explanation": "Семпл — фрагмент аудио, который используют в музыке.",
    },
    {
        "question": "Как называется наложение нескольких звуковых дорожек?",
        "options": ["Многодорожечная запись", "Клиппинг", "Тюнинг", "Пауза"],
        "answer": 0,
        "explanation": "Многодорожечная запись позволяет работать с отдельными дорожками.",
    },
]

@router.message(Command("quiz"))
async def quiz_command(message: Message):
    await send_quiz(message)

@router.callback_query(F.data == "game_quiz")
async def quiz_button(call: CallbackQuery):
    await call.answer()
    await send_quiz(call.message, user_id=call.from_user.id)

async def send_quiz(message: Message, user_id=None):
    if user_id is None:
        user_id = message.from_user.id

    quiz = random.choice(QUIZZES)
    session_id = await new_game(
        user_id,
        "quiz",
        quiz["answer"],
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=option,
                callback_data=f"quiz:{session_id}:{i}",
            )
        ]
        for i, option in enumerate(quiz["options"])
    ])

    await message.answer(
        f"🎵 <b>МУЗЫКАЛЬНАЯ ВИКТОРИНА</b>\n\n"
        f"{quiz['question']}",
        reply_markup=keyboard,
    )

@router.callback_query(F.data.startswith("quiz:"))
async def quiz_answer(call: CallbackQuery):
    try:
        _, session_id, choice_text = call.data.split(":")
        choice = int(choice_text)
    except ValueError:
        await call.answer("Некорректный ответ.")
        return

    session = await use_game(session_id, call.from_user.id, "quiz")

    if not session:
        await call.answer("Эта викторина уже завершена или создана не для тебя.", show_alert=True)
        return

    quiz_answer_index = int(session["answer"])
    correct = choice == quiz_answer_index

    if correct:
        xp, coins = 20, 12
        result = "🎉 <b>Правильно! Отличная работа!</b>"
    else:
        xp, coins = 3, 1
        result = "🙂 Не совсем! Но теперь ты знаешь правильный ответ."

    await ensure_user(call.from_user)
    await reward(call.from_user.id, xp, coins, "quiz")

    quiz_explanation = (
        "Вопрос был о музыкальных знаниях. "
        "Продолжай играть, чтобы прокачивать свой уровень!"
    )

    await call.message.edit_text(
        f"{result}\n\n"
        f"✨ +{xp} XP\n"
        f"🪙 +{coins} монет\n\n"
        f"Твой профиль становится сильнее!"
    )
    await call.answer()

# ============================================================
# Приветствие новых участников группы
# ============================================================

@router.chat_member()
async def welcome_new_member(event: ChatMemberUpdated, bot: Bot):
    if GROUP_ID and event.chat.id != GROUP_ID:
        return

    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status

    if new_status in ("member", "administrator", "creator") and old_status in (
        "left",
        "kicked",
    ):
        user = event.new_chat_member.user
        await ensure_user(user)

        try:
            await bot.send_message(
                event.chat.id,
                f"🎧 Добро пожаловать, <b>{escape(user.full_name)}</b>!\n\n"
                "Ты теперь часть Apellas Community.\n"
                "Знакомься, делись творчеством и находи коллаборации!",
            )
        except Exception:
            pass

# ============================================================
# Обработка кнопок меню
# ============================================================

@router.callback_query(F.data == "game_task")
async def task_from_game(call: CallbackQuery):
    await call.answer()
    await daily_task_for_callback(call)

async def daily_task_for_callback(call: CallbackQuery):
    today = datetime.now(timezone.utc).date().isoformat()
    await ensure_user(call.from_user)

    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute(
            "SELECT last_task FROM users WHERE user_id = ?",
            (call.from_user.id,),
        )
        row = await cur.fetchone()

        if row and row[0] == today:
            await call.message.answer("🎯 Сегодняшнее задание уже выполнено. Возвращайся завтра!")
            return

        await db.execute("""
            UPDATE users
            SET last_task = ?, xp = xp + 20, coins = coins + 10
            WHERE user_id = ?
        """, (today, call.from_user.id))
        await db.commit()

    await call.message.answer(
        "🎯 <b>ЗАДАНИЕ ДНЯ</b>\n\n"
        "Расскажи в сообществе о музыкальной идее, которую хочешь реализовать.\n\n"
        "Награда за отметку выполнения:\n✨ +20 XP\n🪙 +10 монет"
    )

# ============================================================
# Запуск
# ============================================================

async def main():
    await init_db()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="apply", description="Подать заявку"),
        BotCommand(command="profile", description="Мой профиль"),
        BotCommand(command="bonus", description="Ежедневная награда"),
        BotCommand(command="quiz", description="Музыкальная викторина"),
        BotCommand(command="rps", description="Камень–ножницы–бумага"),
        BotCommand(command="task", description="Задание дня"),
        BotCommand(command="top", description="Рейтинг участников"),
        BotCommand(command="rules", description="Правила"),
        BotCommand(command="help", description="Помощь"),
        BotCommand(command="admin", description="Панель модерации"),
    ])

    me = await bot.get_me()
    print(f"Apellas Community запущен: @{me.username}")

    await dp.start_polling(
        bot,
        allowed_updates=dp.resolve_used_update_types(),
    )

if __name__ == "__main__":
    asyncio.run(main())
