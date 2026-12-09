import asyncio
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import (
    Message, CallbackQuery, ChatPermissions,
    InlineKeyboardMarkup, InlineKeyboardButton
)

# =====================================================
# НАСТРОЙКИ ИЗ RAILWAY VARIABLES
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
COMMUNITY_CHAT_ID = int(os.getenv("COMMUNITY_CHAT_ID", "0"))

ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().lstrip("-").isdigit()
}

VOTING_MINUTES = int(os.getenv("VOTING_MINUTES", "30"))
WARN_LIMIT = int(os.getenv("WARN_LIMIT", "3"))
AUTO_MUTE_MINUTES = int(os.getenv("AUTO_MUTE_MINUTES", "60"))
MUTE_DEFAULT_MINUTES = int(os.getenv("MUTE_DEFAULT_MINUTES", "60"))

BLOCK_LINKS = os.getenv("BLOCK_LINKS", "true").lower() in (
    "true", "1", "yes"
)

FORBIDDEN_WORDS = [
    word.strip().lower()
    for word in os.getenv("FORBIDDEN_WORDS", "").split(",")
    if word.strip()
]

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = Path(
    os.getenv("DB_PATH", str(DATA_DIR / "community_bot.sqlite3"))
)

if not BOT_TOKEN:
    raise RuntimeError("В Railway не задан BOT_TOKEN")

if not COMMUNITY_CHAT_ID:
    raise RuntimeError("В Railway не задан COMMUNITY_CHAT_ID")

if not ADMIN_IDS:
    raise RuntimeError("В Railway не задан ADMIN_IDS")


# =====================================================
# ЗАПУСК
# =====================================================

logging.basicConfig(level=logging.INFO)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

user_flows = {}
vote_tasks = {}

QUESTIONS = [
    "1/10. Как тебя зовут и как к тебе обращаться?",
    "2/10. Сколько тебе лет?",
    "3/10. Из какого ты города и страны?",
    "4/10. Какие у тебя интересы и увлечения?",
    "5/10. Почему ты хочешь вступить в наше комьюнити?",
    "6/10. Насколько активно планируешь участвовать в жизни сообщества?",
    "7/10. Был ли у тебя опыт в других сообществах?",
    "8/10. Как ты обычно решаешь конфликты?",
    "9/10. Чем ты можешь быть полезен нашему комьюнити?",
    "10/10. Есть ли у тебя знакомые внутри сообщества?"
]


# =====================================================
# БАЗА ДАННЫХ
# =====================================================

def connect_db():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_db():
    with connect_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            joined_at INTEGER,
            last_seen INTEGER,
            messages INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            admin_id INTEGER,
            reason TEXT,
            created_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS blacklist (
            user_id INTEGER PRIMARY KEY,
            reason TEXT,
            admin_id INTEGER,
            created_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            answers TEXT,
            status TEXT,
            message_id INTEGER,
            created_at INTEGER,
            decided_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS votes (
            application_id INTEGER,
            voter_id INTEGER,
            vote INTEGER,
            created_at INTEGER,
            PRIMARY KEY(application_id, voter_id)
        );

        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER,
            target_id INTEGER,
            text TEXT,
            status TEXT DEFAULT 'open',
            created_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS appeals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            text TEXT,
            status TEXT DEFAULT 'open',
            created_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS reputation (
            user_id INTEGER PRIMARY KEY,
            points INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS rep_given (
            giver_id INTEGER,
            target_id INTEGER,
            created_at INTEGER,
            PRIMARY KEY(giver_id, target_id)
        );

        CREATE TABLE IF NOT EXISTS activity (
            user_id INTEGER,
            day TEXT,
            messages INTEGER DEFAULT 0,
            PRIMARY KEY(user_id, day)
        );
        """)
        db.commit()


def current_time():
    return int(time.time())


def is_admin(user_id):
    return user_id in ADMIN_IDS


def escape_html(value):
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def user_name(user):
    name = escape_html(user.full_name or "Пользователь")
    username = f" (@{escape_html(user.username)})" if user.username else ""
    return f"{name}{username} [<code>{user.id}</code>]"


async def save_user(user, count_message=False):
    if not user:
        return

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    with connect_db() as db:
        db.execute("""
            INSERT INTO users
            (user_id, username, full_name, joined_at, last_seen, messages)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                full_name=excluded.full_name,
                last_seen=excluded.last_seen,
                messages=users.messages + excluded.messages
        """, (
            user.id,
            user.username or "",
            user.full_name or "",
            current_time(),
            current_time(),
            1 if count_message else 0
        ))

        if count_message:
            db.execute("""
                INSERT INTO activity(user_id, day, messages)
                VALUES (?, ?, 1)
                ON CONFLICT(user_id, day)
                DO UPDATE SET messages=messages+1
            """, (user.id, day))

        db.commit()


# =====================================================
# ОБЩИЕ ФУНКЦИИ
# =====================================================

async def notify_admins(text):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except (TelegramForbiddenError, TelegramBadRequest):
            pass


async def typing_message(chat_id, text):
    message = await bot.send_message(chat_id, "⌨️")

    step = max(1, len(text) // 30)

    for i in range(step, len(text) + step, step):
        try:
            await message.edit_text(text[:i])
            await asyncio.sleep(0.08)
        except TelegramBadRequest:
            break

    try:
        await message.edit_text(text)
    except TelegramBadRequest:
        pass

    return message


def get_reply_user(message):
    if message.reply_to_message:
        return message.reply_to_message.from_user
    return None


def parse_duration(value):
    value = value.strip().lower()

    match = re.fullmatch(r"(\d+)\s*(м|мин|ч|час|д|дн)?", value)

    if not match:
        return None

    number = int(match.group(1))
    unit = match.group(2) or "м"

    if unit in ("ч", "час"):
        number *= 60
    elif unit in ("д", "дн"):
        number *= 1440

    return max(1, min(number, 525600))


async def mute_member(user_id, minutes):
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)

    await bot.restrict_chat_member(
        COMMUNITY_CHAT_ID,
        user_id,
        ChatPermissions(can_send_messages=False),
        until_date=until
    )


async def warn_member(user_id, admin_id, reason):
    with connect_db() as db:
        db.execute("""
            INSERT INTO warnings(user_id, admin_id, reason, created_at)
            VALUES (?, ?, ?, ?)
        """, (user_id, admin_id, reason, current_time()))

        count = db.execute(
            "SELECT COUNT(*) AS total FROM warnings WHERE user_id=?",
            (user_id,)
        ).fetchone()["total"]

        db.commit()

    try:
        await bot.send_message(
            user_id,
            f"⚠️ Тебе выдано предупреждение.\n"
            f"Причина: {escape_html(reason)}\n"
            f"Предупреждений: {count}/{WARN_LIMIT}"
        )
    except (TelegramForbiddenError, TelegramBadRequest):
        pass

    if count >= WARN_LIMIT:
        await mute_member(user_id, AUTO_MUTE_MINUTES)

        await notify_admins(
            f"🔇 Пользователь <code>{user_id}</code> "
            f"автоматически заглушён на {AUTO_MUTE_MINUTES} минут."
        )

        return count, True

    return count, False


# =====================================================
# МОДЕРАЦИЯ ОТВЕТОМ НА СООБЩЕНИЕ
# =====================================================

async def moderation_command(message):
    if message.chat.id != COMMUNITY_CHAT_ID:
        return False

    if not is_admin(message.from_user.id):
        return False

    target = get_reply_user(message)

    if not target:
        return False

    text = (message.text or "").strip()

    if not text:
        return False

    parts = text.split(maxsplit=1)

    command = parts[0].lower()
    reason = parts[1] if len(parts) > 1 else "Причина не указана"

    try:

        # БАН
        if command in ("бан", "/бан", "ban"):
            await bot.ban_chat_member(
                COMMUNITY_CHAT_ID,
                target.id
            )

            await message.reply(
                f"⛔ {user_name(target)} заблокирован.\n"
                f"Причина: {escape_html(reason)}"
            )

        # МУТ
        elif command in ("мут", "/мут", "mute"):
            duration_text = reason.split()[0]

            duration = parse_duration(
                duration_text
            ) if reason != "Причина не указана" else MUTE_DEFAULT_MINUTES

            if duration is None:
                await message.reply(
                    "Формат: мут 30м, мут 2ч или мут 1д"
                )
                return True

            await mute_member(target.id, duration)

            await message.reply(
                f"🔇 {user_name(target)} получил мут на {duration} минут."
            )

        # ПРЕДУПРЕЖДЕНИЕ
        elif command in ("варн", "/варн", "warn"):
            count, muted = await warn_member(
                target.id,
                message.from_user.id,
                reason
            )

            result = f"⚠️ Предупреждение выдано: {count}/{WARN_LIMIT}"

            if muted:
                result += f"\nАвтоматически выдан мут на {AUTO_MUTE_MINUTES} минут."

            await message.reply(result)

        # СНЯТИЕ МУТА
        elif command in ("размут", "/размут", "unmute"):
            await bot.restrict_chat_member(
                COMMUNITY_CHAT_ID,
                target.id,
                ChatPermissions(
                    can_send_messages=True,
                    can_send_audios=True,
                    can_send_documents=True,
                    can_send_photos=True,
                    can_send_videos=True,
                    can_send_video_notes=True,
                    can_send_voice_notes=True,
                    can_send_polls=True,
                    can_send_other_messages=True,
                    can_add_web_page_previews=True,
                    can_invite_users=True
                )
            )

            await message.reply("🔊 Мут снят.")

        # СНЯТИЕ БАНА
        elif command in ("разбан", "/разбан", "unban"):
            await bot.unban_chat_member(
                COMMUNITY_CHAT_ID,
                target.id,
                only_if_banned=True
            )

            await message.reply("✅ Бан снят.")

        # СНЯТИЕ ПОСЛЕДНЕГО ПРЕДУПРЕЖДЕНИЯ
        elif command in ("снятьварн", "/снятьварн"):
            with connect_db() as db:
                warning = db.execute("""
                    SELECT id FROM warnings
                    WHERE user_id=?
                    ORDER BY id DESC LIMIT 1
                """, (target.id,)).fetchone()

                if warning:
                    db.execute(
                        "DELETE FROM warnings WHERE id=?",
                        (warning["id"],)
                    )
                    db.commit()

            await message.reply(
                "✅ Последнее предупреждение снято."
                if warning else
                "У пользователя нет предупреждений."
            )

        # ЧЁРНЫЙ СПИСОК
        elif command in ("чс", "/чс", "blacklist"):
            with connect_db() as db:
                db.execute("""
                    INSERT OR REPLACE INTO blacklist
                    (user_id, reason, admin_id, created_at)
                    VALUES (?, ?, ?, ?)
                """, (
                    target.id,
                    reason,
                    message.from_user.id,
                    current_time()
                ))
                db.commit()

            await message.reply("🚫 Пользователь добавлен в чёрный список.")

        # УДАЛЕНИЕ ИЗ ЧЁРНОГО СПИСКА
        elif command in ("изчс", "/изчс", "unblacklist"):
            with connect_db() as db:
                db.execute(
                    "DELETE FROM blacklist WHERE user_id=?",
                    (target.id,)
                )
                db.commit()

            await message.reply("✅ Пользователь удалён из чёрного списка.")

        else:
            return False

    except (TelegramBadRequest, TelegramForbiddenError) as error:
        await message.reply(
            f"Не удалось выполнить действие: {escape_html(error)}"
        )

    return True


# =====================================================
# СТАРТ И ПОМОЩЬ
# =====================================================

@dp.message(CommandStart())
async def start_handler(message: Message):
    await save_user(message.from_user)

    await typing_message(
        message.chat.id,
        "Привет! 👋 Я бот нашего комьюнити.\n\n"
        "Доступные команды:\n"
        "/apply — подать заявку\n"
        "/report — отправить жалобу\n"
        "/appeal — подать апелляцию\n"
        "/rep — посмотреть репутацию\n"
        "/help — помощь"
    )


@dp.message(Command("help"))
async def help_handler(message: Message):
    await message.answer(
        "📌 <b>Команды участников</b>\n"
        "/apply — анкета на вступление\n"
        "/report текст — жалоба\n"
        "/appeal текст — апелляция\n"
        "/rep — репутация\n"
        "+rep — выдать репутацию ответом на сообщение\n\n"
        "🛠 <b>Команды администрации</b>\n"
        "/admin — панель\n"
        "/stats — статистика\n"
        "/openreports — жалобы\n"
        "/openappeals — апелляции\n\n"
        "Модерация выполняется ответом на сообщение участника:\n"
        "бан причина\n"
        "мут 30м\n"
        "мут 2ч\n"
        "варн причина\n"
        "размут\n"
        "разбан\n"
        "снятьварн\n"
        "чс причина\n"
        "изчс"
    )


# =====================================================
# АНКЕТА НА ВСТУПЛЕНИЕ
# =====================================================

@dp.message(Command("apply"))
async def application_start(message: Message):
    user_id = message.from_user.id

    if message.chat.type != ChatType.PRIVATE:
        await message.reply("Анкету нужно заполнять в личных сообщениях бота.")
        return

    with connect_db() as db:
        blocked = db.execute(
            "SELECT 1 FROM blacklist WHERE user_id=?",
            (user_id,)
        ).fetchone()

        pending = db.execute("""
            SELECT 1 FROM applications
            WHERE user_id=? AND status='voting'
        """, (user_id,)).fetchone()

    if blocked:
        await message.answer(
            "🚫 Ты находишься в чёрном списке и не можешь подать заявку."
        )
        return

    if pending:
        await message.answer(
            "У тебя уже есть заявка на рассмотрении."
        )
        return

    user_flows[user_id] = {
        "step": 0,
        "answers": []
    }

    await message.answer(
        "📝 Начинаем заполнение анкеты.\n"
        "Ответь последовательно на 10 вопросов.\n\n"
        + QUESTIONS[0]
    )


@dp.message(F.chat.type == ChatType.PRIVATE)
async def private_messages(message: Message):
    await save_user(message.from_user, count_message=True)

    user_id = message.from_user.id

    if user_id not in user_flows:
        return

    if not message.text or message.text.startswith("/"):
        return

    flow = user_flows[user_id]

    flow["answers"].append(message.text.strip())
    flow["step"] += 1

    if flow["step"] < len(QUESTIONS):
        await message.answer(
            QUESTIONS[flow["step"]]
        )
        return

    answers = "\n\n".join(
        f"<b>{i + 1}.</b> {escape_html(answer)}"
        for i, answer in enumerate(flow["answers"])
    )

    del user_flows[user_id]

    with connect_db() as db:
        cursor = db.execute("""
            INSERT INTO applications
            (user_id, answers, status, created_at)
            VALUES (?, ?, 'voting', ?)
        """, (
            user_id,
            answers,
            current_time()
        ))

        application_id = cursor.lastrowid
        db.commit()

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="👍 Берём",
                callback_data=f"vote:{application_id}:1"
            ),
            InlineKeyboardButton(
                text="👎 Не нужен",
                callback_data=f"vote:{application_id}:-1"
            )
        ]]
    )

    application_text = (
        f"📨 <b>НОВАЯ ЗАЯВКА №{application_id}</b>\n\n"
        f"Кандидат: {escape_html(message.from_user.full_name)}\n"
        f"Username: @{escape_html(message.from_user.username or 'нет')}\n"
        f"ID: <code>{user_id}</code>\n\n"
        f"{answers}\n\n"
        f"🗳 Голосование длится {VOTING_MINUTES} минут."
    )

    try:
        sent = await bot.send_message(
            COMMUNITY_CHAT_ID,
            application_text,
            reply_markup=keyboard
        )

        with connect_db() as db:
            db.execute(
                "UPDATE applications SET message_id=? WHERE id=?",
                (sent.message_id, application_id)
            )
            db.commit()

        vote_tasks[application_id] = asyncio.create_task(
            schedule_vote_finish(application_id, VOTING_MINUTES * 60)
        )

        await message.answer(
            "✅ Заявка отправлена, ожидай одобрения — "
            "мы отправили её в чат комьюнити."
        )

    except Exception:
        logging.exception("Ошибка отправки заявки")

        await message.answer(
            "Не удалось отправить заявку. Сообщи администратору."
        )

        with connect_db() as db:
            db.execute(
                "UPDATE applications SET status='error' WHERE id=?",
                (application_id,)
            )
            db.commit()


# =====================================================
# ГОЛОСОВАНИЕ
# =====================================================

@dp.callback_query(F.data.startswith("vote:"))
async def vote_handler(callback: CallbackQuery):
    try:
        _, application_id, vote = callback.data.split(":")
        application_id = int(application_id)
        vote = int(vote)
    except Exception:
        await callback.answer("Некорректный голос.", show_alert=True)
        return

    if callback.message.chat.id != COMMUNITY_CHAT_ID:
        await callback.answer("Голосование доступно только в чате.", show_alert=True)
        return

    with connect_db() as db:
        application = db.execute(
            "SELECT * FROM applications WHERE id=?",
            (application_id,)
        ).fetchone()

        if not application or application["status"] != "voting":
            await callback.answer("Голосование уже закрыто.", show_alert=True)
            return

        if callback.from_user.id == application["user_id"]:
            await callback.answer(
                "Нельзя голосовать за собственную заявку.",
                show_alert=True
            )
            return

        exists = db.execute("""
            SELECT 1 FROM votes
            WHERE application_id=? AND voter_id=?
        """, (
            application_id,
            callback.from_user.id
        )).fetchone()

        if exists:
            await callback.answer(
                "Ты уже проголосовал. Изменить голос нельзя.",
                show_alert=True
            )
            return

        db.execute("""
            INSERT INTO votes
            (application_id, voter_id, vote, created_at)
            VALUES (?, ?, ?, ?)
        """, (
            application_id,
            callback.from_user.id,
            vote,
            current_time()
        ))

        db.commit()

    await callback.answer(
        "Твой голос учтён: " + ("👍" if vote == 1 else "👎")
    )


async def finish_vote(application_id):
    with connect_db() as db:
        application = db.execute(
            "SELECT * FROM applications WHERE id=?",
            (application_id,)
        ).fetchone()

        if not application or application["status"] != "voting":
            return

        yes = db.execute("""
            SELECT COUNT(*) AS total FROM votes
            WHERE application_id=? AND vote=1
        """, (application_id,)).fetchone()["total"]

        no = db.execute("""
            SELECT COUNT(*) AS total FROM votes
            WHERE application_id=? AND vote=-1
        """, (application_id,)).fetchone()["total"]

        approved = yes > no

        status = "approved" if approved else "rejected"

        db.execute("""
            UPDATE applications
            SET status=?, decided_at=?
            WHERE id=?
        """, (
            status,
            current_time(),
            application_id
        ))

        db.commit()

    try:
        await bot.edit_message_reply_markup(
            chat_id=COMMUNITY_CHAT_ID,
            message_id=application["message_id"],
            reply_markup=None
        )
    except TelegramBadRequest:
        pass

    result = (
        f"🗳 Голосование по заявке №{application_id} завершено.\n"
        f"👍 За: {yes}\n"
        f"👎 Против: {no}\n\n"
    )

    if approved:
        result += "✅ Кандидат одобрен."
    else:
        result += "❌ Заявка отклонена."

        if yes == no:
            result += "\nПри равенстве голосов решение — отказ."

    await bot.send_message(
        COMMUNITY_CHAT_ID,
        result
    )

    candidate_id = application["user_id"]

    if approved:
        try:
            invite = await bot.create_chat_invite_link(
                chat_id=COMMUNITY_CHAT_ID,
                member_limit=1,
                name=f"application-{application_id}"
            )

            await bot.send_message(
                candidate_id,
                "🎉 Поздравляем! Твоя заявка одобрена.\n\n"
                "Вот твоя одноразовая ссылка для вступления:\n"
                f"{invite.invite_link}"
            )

        except (TelegramForbiddenError, TelegramBadRequest):
            await notify_admins(
                f"⚠️ Заявка №{application_id} одобрена, "
                f"но не удалось отправить приглашение.\n"
                f"ID кандидата: <code>{candidate_id}</code>\n"
                "Попроси кандидата открыть бота через /start."
            )

    else:
        try:
            await bot.send_message(
                candidate_id,
                "Спасибо за интерес к нашему комьюнити. "
                "К сожалению, заявка не одобрена."
            )
        except (TelegramForbiddenError, TelegramBadRequest):
            pass

    vote_tasks.pop(application_id, None)


async def schedule_vote_finish(application_id, seconds):
    await asyncio.sleep(max(0, seconds))
    await finish_vote(application_id)


async def restore_votes():
    with connect_db() as db:
        applications = db.execute("""
            SELECT id, created_at
            FROM applications
            WHERE status='voting'
        """).fetchall()

    for application in applications:
        elapsed = current_time() - application["created_at"]
        remaining = VOTING_MINUTES * 60 - elapsed

        vote_tasks[application["id"]] = asyncio.create_task(
            schedule_vote_finish(application["id"], remaining)
        )


# =====================================================
# ЖАЛОБЫ
# =====================================================

@dp.message(Command("report"))
async def report_handler(message: Message):
    if message.chat.type != ChatType.PRIVATE:
        await message.reply(
            "Отправь жалобу мне в личные сообщения командой:\n"
            "/report текст жалобы"
        )
        return

    text = message.text.partition(" ")[2].strip()

    if not text:
        await message.answer(
            "Напиши так:\n/report текст жалобы"
        )
        return

    target = None

    if message.reply_to_message and message.reply_to_message.from_user:
        target = message.reply_to_message.from_user.id

    with connect_db() as db:
        cursor = db.execute("""
            INSERT INTO reports
            (reporter_id, target_id, text, created_at)
            VALUES (?, ?, ?, ?)
        """, (
            message.from_user.id,
            target,
            text,
            current_time()
        ))

        report_id = cursor.lastrowid
        db.commit()

    await message.answer(
        f"✅ Жалоба №{report_id} отправлена администрации."
    )

    await notify_admins(
        f"🚨 <b>НОВАЯ ЖАЛОБА №{report_id}</b>\n"
        f"От пользователя: <code>{message.from_user.id}</code>\n"
        f"На пользователя: <code>{target or 'не указан'}</code>\n\n"
        f"{escape_html(text)}"
    )


# =====================================================
# АПЕЛЛЯЦИИ
# =====================================================

@dp.message(Command("appeal"))
async def appeal_handler(message: Message):
    text = message.text.partition(" ")[2].strip()

    if not text:
        await message.answer(
            "Напиши так:\n/appeal текст апелляции"
        )
        return

    with connect_db() as db:
        cursor = db.execute("""
            INSERT INTO appeals(user_id, text, created_at)
            VALUES (?, ?, ?)
        """, (
            message.from_user.id,
            text,
            current_time()
        ))

        appeal_id = cursor.lastrowid
        db.commit()

    await message.answer(
        f"✅ Апелляция №{appeal_id} отправлена администрации."
    )

    await notify_admins(
        f"📨 <b>НОВАЯ АПЕЛЛЯЦИЯ №{appeal_id}</b>\n"
        f"Пользователь: <code>{message.from_user.id}</code>\n\n"
        f"{escape_html(text)}"
    )


# =====================================================
# РАБОТА С ЖАЛОБАМИ И АПЕЛЛЯЦИЯМИ
# =====================================================

@dp.message(Command("openreports"))
async def open_reports(message: Message):
    if not is_admin(message.from_user.id):
        return

    with connect_db() as db:
        rows = db.execute("""
            SELECT * FROM reports
            WHERE status='open'
            ORDER BY id DESC LIMIT 30
        """).fetchall()

    if not rows:
        await message.answer("Открытых жалоб нет.")
        return

    for row in rows:
        await message.answer(
            f"🚨 Жалоба №{row['id']}\n"
            f"От: {row['reporter_id']}\n"
            f"На: {row['target_id'] or 'не указан'}\n"
            f"Текст: {escape_html(row['text'])}\n\n"
            f"Закрыть: /closereport {row['id']}"
        )


@dp.message(Command("openappeals"))
async def open_appeals(message: Message):
    if not is_admin(message.from_user.id):
        return

    with connect_db() as db:
        rows = db.execute("""
            SELECT * FROM appeals
            WHERE status='open'
            ORDER BY id DESC LIMIT 30
        """).fetchall()

    if not rows:
        await message.answer("Открытых апелляций нет.")
        return

    for row in rows:
        await message.answer(
            f"📨 Апелляция №{row['id']}\n"
            f"Пользователь: {row['user_id']}\n"
            f"Текст: {escape_html(row['text'])}\n\n"
            f"Закрыть: /closeappeal {row['id']}"
        )


@dp.message(Command("closereport"))
async def close_report(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /closereport ID")
        return

    with connect_db() as db:
        db.execute(
            "UPDATE reports SET status='closed' WHERE id=?",
            (int(parts[1]),)
        )
        db.commit()

    await message.answer("✅ Жалоба закрыта.")


@dp.message(Command("closeappeal"))
async def close_appeal(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /closeappeal ID")
        return

    with connect_db() as db:
        db.execute(
            "UPDATE appeals SET status='closed' WHERE id=?",
            (int(parts[1]),)
        )
        db.commit()

    await message.answer("✅ Апелляция закрыта.")


# =====================================================
# РЕПУТАЦИЯ
# =====================================================

@dp.message(Command("rep"))
async def reputation_handler(message: Message):
    target = get_reply_user(message) or message.from_user

    with connect_db() as db:
        row = db.execute(
            "SELECT points FROM reputation WHERE user_id=?",
            (target.id,)
        ).fetchone()

    points = row["points"] if row else 0

    await message.answer(
        f"⭐ Репутация {user_name(target)}: {points}"
    )


@dp.message(F.text.regexp(r"^\+rep$"))
async def give_reputation(message: Message):
    target = get_reply_user(message)

    if not target:
        await message.reply(
            "Чтобы выдать репутацию, ответь на сообщение пользователя командой +rep."
        )
        return

    if target.id == message.from_user.id:
        await message.reply("Нельзя повышать репутацию самому себе.")
        return

    with connect_db() as db:
        exists = db.execute("""
            SELECT 1 FROM rep_given
            WHERE giver_id=? AND target_id=?
        """, (
            message.from_user.id,
            target.id
        )).fetchone()

        if exists:
            await message.reply(
                "Ты уже выдавал этому пользователю репутацию."
            )
            return

        db.execute("""
            INSERT INTO rep_given(giver_id, target_id, created_at)
            VALUES (?, ?, ?)
        """, (
            message.from_user.id,
            target.id,
            current_time()
        ))

        db.execute("""
            INSERT INTO reputation(user_id, points)
            VALUES (?, 1)
            ON CONFLICT(user_id)
            DO UPDATE SET points=points+1
        """, (target.id,))

        db.commit()

    await message.reply(
        f"⭐ Репутация повышена для {user_name(target)}."
    )


# =====================================================
# СТАТИСТИКА И АДМИН-ПАНЕЛЬ
# =====================================================

@dp.message(Command("stats"))
async def statistics_handler(message: Message):
    if not is_admin(message.from_user.id):
        return

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    with connect_db() as db:
        users = db.execute(
            "SELECT COUNT(*) AS n FROM users"
        ).fetchone()["n"]

        applications = db.execute(
            "SELECT COUNT(*) AS n FROM applications"
        ).fetchone()["n"]

        pending = db.execute("""
            SELECT COUNT(*) AS n FROM applications
            WHERE status='voting'
        """).fetchone()["n"]

        reports = db.execute("""
            SELECT COUNT(*) AS n FROM reports
            WHERE status='open'
        """).fetchone()["n"]

        appeals = db.execute("""
            SELECT COUNT(*) AS n FROM appeals
            WHERE status='open'
        """).fetchone()["n"]

        warnings = db.execute(
            "SELECT COUNT(*) AS n FROM warnings"
        ).fetchone()["n"]

        active = db.execute("""
            SELECT COUNT(DISTINCT user_id) AS n
            FROM activity WHERE day=?
        """, (today,)).fetchone()["n"]

    await message.answer(
        "📊 <b>СТАТИСТИКА КОМЬЮНИТИ</b>\n\n"
        f"👥 Пользователей в базе: {users}\n"
        f"🔥 Активных сегодня: {active}\n"
        f"📝 Заявок всего: {applications}\n"
        f"🗳 Заявок на голосовании: {pending}\n"
        f"🚨 Открытых жалоб: {reports}\n"
        f"📨 Открытых апелляций: {appeals}\n"
        f"⚠️ Выдано предупреждений: {warnings}"
    )


@dp.message(Command("admin"))
async def admin_handler(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        "🛠 <b>ПАНЕЛЬ АДМИНИСТРАТОРА</b>\n\n"
        "/stats — статистика\n"
        "/openreports — открытые жалобы\n"
        "/openappeals — открытые апелляции\n"
        "/closereport ID — закрыть жалобу\n"
        "/closeappeal ID — закрыть апелляцию\n\n"
        "<b>Модерация ответом на сообщение:</b>\n"
        "бан причина\n"
        "мут 30м\n"
        "мут 2ч\n"
        "варн причина\n"
        "размут\n"
        "разбан\n"
        "снятьварн\n"
        "чс причина\n"
        "изчс"
    )


# =====================================================
# ПРИВЕТСТВИЕ НОВЫХ УЧАСТНИКОВ
# =====================================================

@dp.message(F.new_chat_members)
async def welcome_handler(message: Message):
    if message.chat.id != COMMUNITY_CHAT_ID:
        return

    for member in message.new_chat_members:
        if member.is_bot:
            continue

        await save_user(member)

        await message.answer(
            f"👋 Добро пожаловать, {user_name(member)}!\n\n"
            "Рады видеть тебя в нашем комьюнити ❤️\n"
            "Ознакомься с правилами и участвуй в жизни сообщества!"
        )


# =====================================================
# АВТОМОДЕРАЦИЯ И АКТИВНОСТЬ
# =====================================================

@dp.message(F.chat.id == COMMUNITY_CHAT_ID)
async def group_handler(message: Message):
    if not message.from_user or message.from_user.is_bot:
        return

    await save_user(
        message.from_user,
        count_message=True
    )

    # Команды администраторов обрабатываются ответом на сообщение.
    if is_admin(message.from_user.id) and message.reply_to_message:
        handled = await moderation_command(message)

        if handled:
            return

    # Администраторов автомодерация не ограничивает.
    if is_admin(message.from_user.id):
        return

    text = message.text or message.caption or ""
    lower = text.lower()

    violation = None

    if BLOCK_LINKS and re.search(
        r"(https?://|www\.|t\.me/|telegram\.me/)",
        lower
    ):
        violation = "Запрещённые ссылки"

    elif any(word in lower for word in FORBIDDEN_WORDS):
        violation = "Запрещённое слово"

    if violation:
        try:
            await message.delete()
        except TelegramBadRequest:
            pass

        count, muted = await warn_member(
            message.from_user.id,
            0,
            violation
        )

        result = (
            f"⚠️ {escape_html(message.from_user.full_name)}, "
            f"сообщение удалено: {violation}.\n"
            f"Предупреждения: {count}/{WARN_LIMIT}"
        )

        if muted:
            result += (
                f"\n🔇 Выдан автоматический мут на "
                f"{AUTO_MUTE_MINUTES} минут."
            )

        await bot.send_message(
            COMMUNITY_CHAT_ID,
            result
        )


# =====================================================
# ВОССТАНОВЛЕНИЕ ГОЛОСОВАНИЙ И ЗАПУСК
# =====================================================

async def main():
    init_db()

    await restore_votes()

    bot_info = await bot.get_me()

    logging.info(
        "Бот запущен: @%s",
        bot_info.username
    )

    try:
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types()
        )
    finally:
        for task in vote_tasks.values():
            task.cancel()

        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
