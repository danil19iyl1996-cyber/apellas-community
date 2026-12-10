
import asyncio
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton, ChatPermissions
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ================= НАСТРОЙКИ =================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
COMMUNITY_CHAT_ID = int(os.getenv("COMMUNITY_CHAT_ID", "0"))
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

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
    "OPENROUTER_MODEL", "openai/gpt-4o-mini"
)
YANDEX_MUSIC_TOKEN = os.getenv("YANDEX_MUSIC_TOKEN", "")

DATA_DIR = os.getenv("DATA_DIR", "/data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.getenv(
    "DB_PATH", os.path.join(DATA_DIR, "community_bot.sqlite3")
)

START_STICKER = (
    "CAACAgIAAxkBAAFZB-drGa0itsj6Blvh49SkDpetJk_p9wAChJAA"
    "ArIYwEi4foAj07bz4j0E"
)
APP_STICKER = (
    "CAACAgIAAxkBAAFZB-trGa5LrhPrUNLkRRomxOLi6nhCXAACPpgA"
    "AszkuUiURVHEESVqdj0E"
)

logging.basicConfig(level=logging.INFO)
bot = Bot(BOT_TOKEN)
dp = Dispatcher()

# ================= БАЗА ДАННЫХ =================

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row


def init_db():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        name TEXT,
        reputation INTEGER DEFAULT 0,
        messages INTEGER DEFAULT 0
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

    CREATE TABLE IF NOT EXISTS blacklist (
        user_id INTEGER PRIMARY KEY,
        reason TEXT
    );

    CREATE TABLE IF NOT EXISTS reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        text TEXT,
        status TEXT DEFAULT 'open',
        created TEXT
    );

    CREATE TABLE IF NOT EXISTS appeals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        text TEXT,
        status TEXT DEFAULT 'open',
        created TEXT
    );

    CREATE TABLE IF NOT EXISTS invite_links (
        user_id INTEGER PRIMARY KEY,
        invite_link TEXT,
        created TEXT
    );

    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    """)
    db.commit()


def is_admin(user_id):
    return user_id in ADMIN_IDS


def get_warn_count(user_id):
    return db.execute(
        "SELECT COUNT(*) FROM warns WHERE user_id=?",
        (user_id,)
    ).fetchone()[0]


def save_user(user):
    db.execute("""
        INSERT INTO users(user_id, username, name)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
        username=excluded.username,
        name=excluded.name
    """, (user.id, user.username or "", user.full_name or ""))
    db.commit()


def mention(user_id):
    return f'<a href="tg://user?id={user_id}">пользователь</a>'


async def notify_admins(text, reply_markup=None):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id, text,
                reply_markup=reply_markup,
                parse_mode="HTML"
            )
        except Exception:
            pass


# ================= СОСТОЯНИЯ =================

class ApplicationState(StatesGroup):
    answering = State()


class TextState(StatesGroup):
    report = State()
    appeal = State()


QUESTIONS = [
    "Как тебя зовут и как к тебе обращаться?",
    "Сколько тебе лет?",
    "Из какого ты города или страны?",
    "Какие у тебя интересы и увлечения?",
    "Почему хочешь вступить в наше сообщество?",
    "Как часто планируешь проявлять активность?",
    "Был ли опыт в других сообществах?",
    "Как поступаешь, если возникает конфликт?",
    "Чем ты можешь быть полезен сообществу?",
    "Есть ли у тебя знакомые в нашем сообществе?"
]


# ================= КЛАВИАТУРЫ =================

def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📨 Заявки", callback_data="admin_apps"
        )],
        [InlineKeyboardButton(
            text="📢 Жалобы", callback_data="admin_reports"
        )],
        [InlineKeyboardButton(
            text="⚖️ Апелляции", callback_data="admin_appeals"
        )],
        [InlineKeyboardButton(
            text="📊 Статистика", callback_data="admin_stats"
        )],
    ])


# ================= СТАРТ =================

@dp.message(Command("start"))
async def start(message: Message, state: FSMContext):
    await state.clear()
    save_user(message.from_user)

    try:
        await message.answer_sticker(START_STICKER)
    except Exception:
        pass

    await message.answer(
        "привет! я апелас 🤝\n\n"
        "могу помочь с заявкой, сообществом и музыкой.\n"
        "напиши «подать заявку», чтобы вступить."
    )


@dp.message(Command("admin"))
async def admin_command(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("админ-панель:", reply_markup=admin_keyboard())


@dp.message(Command("id"))
async def id_command(message: Message):
    await message.answer(
        f"твой ID: <code>{message.from_user.id}</code>",
        parse_mode="HTML"
    )


# ================= АНКЕТА =================

@dp.message(F.text.lower() == "подать заявку")
async def application_start(message: Message, state: FSMContext):
    user_id = message.from_user.id

    if db.execute(
        "SELECT 1 FROM blacklist WHERE user_id=?", (user_id,)
    ).fetchone():
        await message.answer("к сожалению, ты находишься в чёрном списке.")
        return

    existing = db.execute("""
        SELECT status FROM applications
        WHERE user_id=? AND status IN ('pending', 'approved')
        ORDER BY id DESC LIMIT 1
    """, (user_id,)).fetchone()

    if existing:
        await message.answer("твоя заявка уже существует.")
        return

    await state.set_state(ApplicationState.answering)
    await state.update_data(question=0, answers=[])

    await message.answer(
        "давай заполним анкету.\n\n" + QUESTIONS[0]
    )


@dp.message(ApplicationState.answering)
async def application_answer(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("пожалуйста, отправь ответ текстом.")
        return

    data = await state.get_data()
    answers = data.get("answers", [])
    question = data.get("question", 0)

    answers.append(message.text.strip())
    question += 1

    if question < len(QUESTIONS):
        await state.update_data(
            question=question, answers=answers
        )
        await message.answer(QUESTIONS[question])
        return

    answers_text = "\n\n".join(
        f"{i + 1}. {answer}" for i, answer in enumerate(answers)
    )

    db.execute("""
        INSERT INTO applications(user_id, answers, status, created)
        VALUES (?, ?, 'pending', ?)
    """, (
        message.from_user.id,
        answers_text,
        datetime.now(timezone.utc).isoformat()
    ))
    db.commit()

    app_id = db.execute(
        "SELECT last_insert_rowid()"
    ).fetchone()[0]

    await state.clear()

    try:
        await message.answer_sticker(APP_STICKER)
    except Exception:
        pass

    await message.answer(
        "заявка отправлена, ожидай одобрения ❤️"
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Одобрить",
                callback_data=f"approve_{app_id}"
            ),
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"reject_{app_id}"
            )
        ]
    ])

    await notify_admins(
        f"📨 <b>Новая заявка №{app_id}</b>\n"
        f"Пользователь: {message.from_user.full_name}\n"
        f"ID: <code>{message.from_user.id}</code>\n\n"
        f"{answers_text}",
        keyboard
    )


# ================= ОДОБРЕНИЕ ЗАЯВКИ =================

async def create_personal_join_link(user_id):
    invite = await bot.create_chat_invite_link(
        chat_id=COMMUNITY_CHAT_ID,
        name=f"candidate_{user_id}",
        expire_date=datetime.now(timezone.utc) + timedelta(days=2),
        creates_join_request=True
    )

    db.execute("""
        INSERT INTO invite_links(user_id, invite_link, created)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
        invite_link=excluded.invite_link,
        created=excluded.created
    """, (
        user_id,
        invite.invite_link,
        datetime.now(timezone.utc).isoformat()
    ))
    db.commit()
    return invite.invite_link


@dp.callback_query(F.data.startswith("approve_"))
async def approve_application(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("нет доступа", show_alert=True)
        return

    app_id = int(call.data.split("_")[1])
    app = db.execute(
        "SELECT * FROM applications WHERE id=?", (app_id,)
    ).fetchone()

    if not app:
        await call.answer("заявка не найдена")
        return

    user_id = app["user_id"]

    db.execute(
        "UPDATE applications SET status='approved' WHERE id=?",
        (app_id,)
    )
    db.commit()

    try:
        link = await create_personal_join_link(user_id)
        await bot.send_message(
            user_id,
            "твоя заявка одобрена! 🎉\n\n"
            "перейди по персональной ссылке и отправь запрос на вступление:\n"
            f"{link}"
        )
        await call.message.answer("заявка одобрена, ссылка отправлена кандидату.")
    except Exception as e:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="🔗 Отправить ссылку кандидату",
                callback_data=f"retry_invite_{user_id}"
            )
        ]])
        await call.message.answer(
            f"не удалось отправить ссылку кандидату.\n"
            f"ошибка: {str(e)[:250]}",
            reply_markup=keyboard
        )

    await call.answer()


@dp.callback_query(F.data.startswith("retry_invite_"))
async def retry_invite(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("нет доступа", show_alert=True)
        return

    user_id = int(call.data.split("_")[2])

    try:
        link = await create_personal_join_link(user_id)
        await bot.send_message(
            user_id,
            "вот твоя персональная ссылка для вступления:\n" + link
        )
        await call.message.answer("ссылка отправлена.")
    except Exception as e:
        await call.message.answer(
            "не удалось отправить ссылку: " + str(e)[:250]
        )

    await call.answer()


@dp.callback_query(F.data.startswith("reject_"))
async def reject_application(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("нет доступа", show_alert=True)
        return

    app_id = int(call.data.split("_")[1])
    app = db.execute(
        "SELECT user_id FROM applications WHERE id=?", (app_id,)
    ).fetchone()

    if not app:
        await call.answer("заявка не найдена")
        return

    db.execute(
        "UPDATE applications SET status='rejected' WHERE id=?",
        (app_id,)
    )
    db.commit()

    try:
        await bot.send_message(
            app["user_id"],
            "к сожалению, твоя заявка отклонена."
        )
    except Exception:
        pass

    await call.message.answer("заявка отклонена.")
    await call.answer()


# ================= ЗАПРОСЫ НА ВСТУПЛЕНИЕ =================

@dp.chat_join_request()
async def approve_join_request(request):
    if request.chat.id != COMMUNITY_CHAT_ID:
        return

    user_id = request.from_user.id
    invite = request.invite_link.invite_link if request.invite_link else None

    row = db.execute(
        "SELECT invite_link FROM invite_links WHERE user_id=?",
        (user_id,)
    ).fetchone()

    if row and invite and row["invite_link"] == invite:
        await bot.approve_chat_join_request(
            COMMUNITY_CHAT_ID, user_id
        )
        db.execute(
            "DELETE FROM invite_links WHERE user_id=?", (user_id,)
        )
        db.commit()
        await notify_admins(
            f"✅ Пользователь {mention(user_id)} вступил в сообщество."
        )


# ================= МОДЕРАЦИЯ =================

def parse_duration(value):
    match = re.fullmatch(r"(\d+)(м|мин|ч|д)", value.lower())
    if not match:
        return MUTE_DEFAULT_MINUTES

    amount = int(match.group(1))
    unit = match.group(2)

    if unit in ("м", "мин"):
        return amount
    if unit == "ч":
        return amount * 60
    if unit == "д":
        return amount * 1440
    return MUTE_DEFAULT_MINUTES


async def handle_moderation(message: Message):
    if not message.text or not message.reply_to_message:
        return False

    if not is_admin(message.from_user.id):
        return False

    parts = message.text.strip().split(maxsplit=2)
    command = parts[0].lower()
    target = message.reply_to_message.from_user

    if target.is_bot:
        await message.reply("нельзя применять наказания к боту.")
        return True

    reason = parts[1] if len(parts) > 1 else "не указана"
    if len(parts) > 2:
        reason += " " + parts[2]

    if command == "варн":
        db.execute("""
            INSERT INTO warns(user_id, admin_id, reason, created)
            VALUES (?, ?, ?, ?)
        """, (
            target.id,
            message.from_user.id,
            reason,
            datetime.now(timezone.utc).isoformat()
        ))
        db.commit()

        count = get_warn_count(target.id)

        await message.reply(
            f"⚠️ предупреждение выдано. Всего: {count}/{WARN_LIMIT}"
        )

        if count >= WARN_LIMIT:
            until = datetime.now(timezone.utc) + timedelta(
                minutes=AUTO_MUTE_MINUTES
            )
            await bot.restrict_chat_member(
                message.chat.id,
                target.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until
            )
            await message.answer(
                f"пользователь получил мут на {AUTO_MUTE_MINUTES} минут."
            )
        return True

    if command == "снятьварн":
        row = db.execute(
            "SELECT id FROM warns WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (target.id,)
        ).fetchone()
        if row:
            db.execute("DELETE FROM warns WHERE id=?", (row["id"],))
            db.commit()
        await message.reply("последнее предупреждение снято.")
        return True

    if command == "бан":
        await bot.ban_chat_member(message.chat.id, target.id)
        await message.reply(f"пользователь заблокирован. причина: {reason}")
        return True

    if command == "разбан":
        await bot.unban_chat_member(
            message.chat.id, target.id, only_if_banned=True
        )
        await message.reply("пользователь разблокирован.")
        return True

    if command == "мут":
        duration = parse_duration(
            parts[1] if len(parts) > 1 else f"{MUTE_DEFAULT_MINUTES}м"
        )
        until = datetime.now(timezone.utc) + timedelta(minutes=duration)
        await bot.restrict_chat_member(
            message.chat.id,
            target.id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=until
        )
        await message.reply(f"мут выдан на {duration} минут.")
        return True

    if command == "размут":
        await bot.restrict_chat_member(
            message.chat.id,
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
        await message.reply("мут снят.")
        return True

    return False


# ================= АВТОМОДЕРАЦИЯ =================

@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}), F.text)
async def group_text_handler(message: Message, state: FSMContext):
    if message.chat.id != COMMUNITY_CHAT_ID:
        return

    save_user(message.from_user)

    if await handle_moderation(message):
        return

    db.execute(
        "UPDATE users SET messages=messages+1 WHERE user_id=?",
        (message.from_user.id,)
    )
    db.commit()

    if not is_admin(message.from_user.id):
        text = message.text.lower()

        if BLOCK_LINKS and re.search(
            r"(https?://|t\.me/|www\.)", text
        ):
            try:
                await message.delete()
            except Exception:
                pass
            return

        if any(word in text for word in FORBIDDEN_WORDS):
            try:
                await message.delete()
            except Exception:
                pass
            return

    # Музыка: команда начинается с "апелас найди" или "апелас кинь"
    music_match = re.match(
        r"^\s*апелас\s+(найди|кинь)\s+трек\s+(.+)$",
        message.text,
        re.IGNORECASE
    )
    if music_match:
        query = music_match.group(2).strip()
        await search_yandex_music(message, query)
        return

    # ИИ: имя бота, упоминание или ответ на сообщение бота
    bot_info = await bot.get_me()
    triggered = (
        "апелас" in message.text.lower()
        or (message.reply_to_message and
            message.reply_to_message.from_user.id == bot_info.id)
    )

    if triggered:
        prompt = re.sub(
            r"(?i)апелас[:,]?\s*", "", message.text
        ).strip()
        if not prompt and message.reply_to_message:
            prompt = message.text.strip()

        if prompt:
            await answer_ai(message, prompt)


# ================= ПРИВЕТСТВИЕ =================

@dp.message(F.new_chat_members)
async def welcome(message: Message):
    for member in message.new_chat_members:
        if member.is_bot:
            continue
        await message.answer(
            f"добро пожаловать, {member.full_name}! ❤️"
        )


# ================= ЯНДЕКС МУЗЫКА =================

async def search_yandex_music(message: Message, query: str):
    if not YANDEX_MUSIC_TOKEN:
        await message.reply(
            "поиск музыки пока не подключён. "
            "добавь YANDEX_MUSIC_TOKEN в Railway Variables."
        )
        return

    try:
        from yandex_music import Client

        client = Client(YANDEX_MUSIC_TOKEN).init()
        result = await asyncio.to_thread(
            client.search, query, type_="track"
        )

        tracks = []
        if result and result.tracks and result.tracks.results:
            tracks = result.tracks.results[:5]

        if not tracks:
            await message.reply("ничего не нашёл 😕")
            return

        builder = InlineKeyboardBuilder()
        lines = ["🎵 <b>Нашёл в Яндекс Музыке:</b>\n"]

        for index, track in enumerate(tracks, 1):
            title = track.title or "Без названия"
            artists = ", ".join(
                artist.name for artist in (track.artists or [])
            ) or "Неизвестный исполнитель"

            album = track.albums[0] if track.albums else None
            if album:
                url = (
                    f"https://music.yandex.ru/album/"
                    f"{album.id}/track/{track.id}"
                )
            else:
                url = "https://music.yandex.ru/"

            lines.append(f"{index}. <b>{title}</b> — {artists}")
            builder.row(
                InlineKeyboardButton(
                    text=f"▶️ {index}. {title[:35]}",
                    url=url
                )
            )

        await message.reply(
            "\n".join(lines),
            reply_markup=builder.as_markup(),
            parse_mode="HTML"
        )

    except Exception as e:
        logging.exception("Yandex Music error")
        await message.reply(
            "не получилось выполнить поиск в Яндекс Музыке.\n"
            "проверь токен и попробуй ещё раз."
        )


# ================= ИИ =================

async def ask_openrouter(prompt: str):
    if not OPENROUTER_API_KEY:
        return "пока не подключён мой искусственный интеллект."

    system_prompt = (
        "ты апелас, дружелюбный участник телеграм-сообщества. "
        "общайся естественно, коротко, в основном маленькими буквами. "
        "можешь использовать разговорный стиль и лёгкий юмор. "
        "не выдумывай факты и не говори, что ты человек."
    )

    payload = {
        "model": OPENROUTER_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt}
        ],
        "max_tokens": 350,
        "temperature": 0.8
    }

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json"
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://openrouter.ai/api/v1/chat/completions",
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=40)
        ) as response:
            data = await response.json()

            if response.status != 200:
                logging.error("OpenRouter error: %s", data)
                return "сейчас не могу ответить, попробуй чуть позже."

            return data["choices"][0]["message"]["content"].strip()


async def answer_ai(message: Message, prompt: str):
    status = await message.answer("печатает...")

    try:
        await bot.send_chat_action(
            message.chat.id, "typing"
        )
        answer = await ask_openrouter(prompt)

        try:
            await status.delete()
        except Exception:
            pass

        await message.reply(answer[:4000])

    except Exception:
        logging.exception("AI error")
        await message.reply("что-то пошло не так 😕")


@dp.message(F.chat.type == ChatType.PRIVATE, F.text)
async def private_ai_handler(message: Message, state: FSMContext):
    if await state.get_state():
        return

    save_user(message.from_user)

    music_match = re.match(
        r"^\s*апелас\s+(найди|кинь)\s+трек\s+(.+)$",
        message.text,
        re.IGNORECASE
    )
    if music_match:
        await search_yandex_music(message, music_match.group(2).strip())
        return

    prompt = re.sub(
        r"(?i)^апелас[:,]?\s*", "", message.text
    ).strip()

    if prompt:
        await answer_ai(message, prompt)


# ================= ЖАЛОБЫ =================

@dp.message(F.text.lower() == "пожаловаться")
async def report_start(message: Message, state: FSMContext):
    await state.set_state(TextState.report)
    await message.answer("опиши жалобу одним сообщением.")


@dp.message(TextState.report)
async def report_save(message: Message, state: FSMContext):
    db.execute("""
        INSERT INTO reports(user_id, text, created)
        VALUES (?, ?, ?)
    """, (
        message.from_user.id,
        message.text or "",
        datetime.now(timezone.utc).isoformat()
    ))
    db.commit()

    report_id = db.execute(
        "SELECT last_insert_rowid()"
    ).fetchone()[0]

    await state.clear()
    await message.answer("жалоба отправлена администраторам.")

    await notify_admins(
        f"📢 <b>Жалоба №{report_id}</b>\n"
        f"От: {mention(message.from_user.id)}\n\n"
        f"{message.text or ''}"
    )


@dp.message(F.text.lower() == "апелляция")
async def appeal_start(message: Message, state: FSMContext):
    await state.set_state(TextState.appeal)
    await message.answer("напиши текст апелляции.")


@dp.message(TextState.appeal)
async def appeal_save(message: Message, state: FSMContext):
    db.execute("""
        INSERT INTO appeals(user_id, text, created)
        VALUES (?, ?, ?)
    """, (
        message.from_user.id,
        message.text or "",
        datetime.now(timezone.utc).isoformat()
    ))
    db.commit()

    appeal_id = db.execute(
        "SELECT last_insert_rowid()"
    ).fetchone()[0]

    await state.clear()
    await message.answer("апелляция отправлена администраторам.")

    await notify_admins(
        f"⚖️ <b>Апелляция №{appeal_id}</b>\n"
        f"От: {mention(message.from_user.id)}\n\n"
        f"{message.text or ''}"
    )


# ================= АДМИНКА И СТАТИСТИКА =================

@dp.callback_query(F.data == "admin_stats")
async def admin_stats(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("нет доступа", show_alert=True)
        return

    users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    apps = db.execute(
        "SELECT COUNT(*) FROM applications WHERE status='pending'"
    ).fetchone()[0]
    reports = db.execute(
        "SELECT COUNT(*) FROM reports WHERE status='open'"
    ).fetchone()[0]
    appeals = db.execute(
        "SELECT COUNT(*) FROM appeals WHERE status='open'"
    ).fetchone()[0]

    await call.message.answer(
        f"📊 <b>Статистика</b>\n\n"
        f"Пользователей: {users}\n"
        f"Заявок на рассмотрении: {apps}\n"
        f"Открытых жалоб: {reports}\n"
        f"Открытых апелляций: {appeals}",
        parse_mode="HTML"
    )
    await call.answer()


@dp.callback_query(F.data == "admin_apps")
async def admin_apps(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("нет доступа", show_alert=True)
        return

    rows = db.execute("""
        SELECT id, user_id, answers FROM applications
        WHERE status='pending' ORDER BY id DESC LIMIT 10
    """).fetchall()

    if not rows:
        await call.message.answer("новых заявок нет.")
        await call.answer()
        return

    for row in rows:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="✅ Одобрить",
                callback_data=f"approve_{row['id']}"
            ),
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"reject_{row['id']}"
            )
        ]])
        await call.message.answer(
            f"Заявка №{row['id']}\n"
            f"ID: <code>{row['user_id']}</code>\n\n"
            f"{row['answers']}",
            reply_markup=keyboard,
            parse_mode="HTML"
        )

    await call.answer()


@dp.callback_query(F.data == "admin_reports")
async def admin_reports(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("нет доступа", show_alert=True)
        return

    rows = db.execute("""
        SELECT id, user_id, text FROM reports
        WHERE status='open' ORDER BY id DESC LIMIT 10
    """).fetchall()

    if not rows:
        await call.message.answer("открытых жалоб нет.")
    else:
        for row in rows:
            await call.message.answer(
                f"Жалоба №{row['id']}\n"
                f"ID: {row['user_id']}\n\n{row['text']}"
            )

    await call.answer()


@dp.callback_query(F.data == "admin_appeals")
async def admin_appeals(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("нет доступа", show_alert=True)
        return

    rows = db.execute("""
        SELECT id, user_id, text FROM appeals
        WHERE status='open' ORDER BY id DESC LIMIT 10
    """).fetchall()

    if not rows:
        await call.message.answer("открытых апелляций нет.")
    else:
        for row in rows:
            await call.message.answer(
                f"Апелляция №{row['id']}\n"
                f"ID: {row['user_id']}\n\n{row['text']}"
            )

    await call.answer()


# ================= РЕПУТАЦИЯ =================

@dp.message(F.text.lower().in_({"+rep", "репутация"}))
async def reputation(message: Message):
    if not message.reply_to_message:
        await message.reply("ответь на сообщение пользователя командой +rep.")
        return

    target = message.reply_to_message.from_user
    if target.id == message.from_user.id:
        await message.reply("нельзя повышать репутацию самому себе.")
        return

    save_user(target)
    db.execute(
        "UPDATE users SET reputation=reputation+1 WHERE user_id=?",
        (target.id,)
    )
    db.commit()

    score = db.execute(
        "SELECT reputation FROM users WHERE user_id=?",
        (target.id,)
    ).fetchone()["reputation"]

    await message.reply(
        f"⭐ репутация повышена! теперь: {score}"
    )


# ================= ЗАКРЫТИЕ ЖАЛОБ И АПЕЛЛЯЦИЙ =================

@dp.message(Command("closereport"))
async def close_report(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.text or len(message.text.split()) < 2:
        await message.answer("использование: /closereport ID")
        return

    report_id = int(message.text.split()[1])
    db.execute(
        "UPDATE reports SET status='closed' WHERE id=?",
        (report_id,)
    )
    db.commit()
    await message.answer("жалоба закрыта.")


@dp.message(Command("closeappeal"))
async def close_appeal(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.text or len(message.text.split()) < 2:
        await message.answer("использование: /closeappeal ID")
        return

    appeal_id = int(message.text.split()[1])
    db.execute(
        "UPDATE appeals SET status='closed' WHERE id=?",
        (appeal_id,)
    )
    db.commit()
    await message.answer("апелляция закрыта.")


# ================= ЧЁРНЫЙ СПИСОК =================

@dp.message(Command("blacklist"))
async def blacklist_user(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.reply_to_message:
        await message.answer("ответь на сообщение пользователя.")
        return

    target = message.reply_to_message.from_user
    reason = " ".join(message.text.split()[1:]) or "не указана"

    db.execute("""
        INSERT INTO blacklist(user_id, reason)
        VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET reason=excluded.reason
    """, (target.id, reason))
    db.commit()

    await message.answer("пользователь добавлен в чёрный список.")


@dp.message(Command("unblacklist"))
async def unblacklist_user(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not message.reply_to_message:
        await message.answer("ответь на сообщение пользователя.")
        return

    target = message.reply_to_message.from_user
    db.execute(
        "DELETE FROM blacklist WHERE user_id=?", (target.id,)
    )
    db.commit()
    await message.answer("пользователь удалён из чёрного списка.")


# ================= ЗАПУСК =================

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в Railway Variables")

    init_db()
    logging.info("Apelas started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
