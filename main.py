"""Ostoewell AI Telegram boti uchun to‘liq va uzluksiz main.py kodi."""

import asyncio
import logging
import os
import sqlite3

from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    KeyboardButton, Message, ReplyKeyboardMarkup,
)
from google import genai

# =============================================================================
# 1. ENVIRONMENT & CONFIGURATION
# =============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
ADMIN_ID_RAW = os.getenv(
    "ADMIN_ID", "0"
).strip()
OPERATOR_PHONE = os.getenv(
    "OPERATOR_PHONE", "+998 90 000 00 00"
).strip()
DATABASE_PATH = os.getenv(
    "DATABASE_PATH", "/data/ostoewell_data.sqlite3"
).strip()
GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL", "gemini-2.5-flash-lite"
).strip()
PHARMACY_CACHE_TTL_HOURS = int(
    os.getenv("PHARMACY_CACHE_TTL_HOURS", "12")
)
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "30"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

if not BOT_TOKEN:
    raise RuntimeError(
        "BOT_TOKEN muhit o'zgaruvchisi topilmadi!"
    )
if not GEMINI_API_KEY:
    raise RuntimeError(
        "GEMINI_API_KEY muhit o'zgaruvchisi topilmadi!"
    )

try:
    ADMIN_ID = (
        int(ADMIN_ID_RAW) if ADMIN_ID_RAW else 0
    )  # pylint: disable=invalid-name
except ValueError:
    raise RuntimeError("ADMIN_ID butun son bo'lishi kerak!")

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("ostoewell")

# Gemini client (created once)
gemini_client = genai.Client(api_key=GEMINI_API_KEY)
PRODUCT_NAME = "WellNor (Osteowell)"

# =============================================================================
# 2. SQLITE DATABASE INITIALIZATION
# =============================================================================


def get_db_connection() -> sqlite3.Connection:
    db_file = Path(DATABASE_PATH)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """SQLite ma'lumotlar bazasi va jadvallarini yaratadi."""
    with get_db_connection() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT,
                username TEXT,
                phone TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                last_active TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS consultations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            );
            CREATE TABLE IF NOT EXISTS pharmacy_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cache_key TEXT UNIQUE NOT NULL,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)
        conn.commit()
    log.info("SQLite bazasi muvaffaqiyatli tayyorlandi: %s", DATABASE_PATH)


def upsert_user(
    user_id: int, full_name: Optional[str], username: Optional[str]
) -> None:
    now = datetime.utcnow().isoformat()
    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, full_name, username, created_at, last_active)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                full_name = excluded.full_name,
                username = excluded.username,
                last_active = excluded.last_active
        """,
            (user_id, full_name, username, now, now),
        )
        conn.commit()


def save_consultation(user_id: int, question: str, answer: str) -> None:
    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO consultations (user_id, question, answer) VALUES (?, ?, ?)",
            (user_id, question, answer),
        )
        conn.commit()


def get_user_stats(user_id: int) -> dict:  # pylint: disable=too-many-locals
    with get_db_connection() as conn:
        user = conn.execute(
            "SELECT user_id, full_name, username, created_at FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        count_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM consultations WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return {
        "full_name": user["full_name"] if user else "Foydalanuvchi",
        "username": (
            f"@{user['username']}"
            if user and user.get("username")
            else "kiritilmagan"
        ),
        "created_at": (
            user["created_at"][:10]
            if user and user.get("created_at")
            else "noma'lum"
        ),
        "consultations": count_row["cnt"] if count_row else 0,
    }


def get_cached_pharmacies(cache_key: str) -> Optional[str]:
    cutoff = datetime.utcnow() - timedelta(hours=PHARMACY_CACHE_TTL_HOURS)
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT payload, updated_at FROM pharmacy_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
    if not row:
        return None
    try:
        updated_at = datetime.fromisoformat(row["updated_at"])
    except ValueError:
        return None
    if updated_at >= cutoff:
        return row["payload"]
    return None


def set_cached_pharmacies(cache_key: str, payload: str) -> None:
    now = datetime.utcnow().isoformat()
    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO pharmacy_cache (cache_key, payload, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                payload = excluded.payload,
                updated_at = excluded.updated_at
        """,
            (cache_key, payload, now),
        )
        conn.commit()


# =============================================================================
# 3. GEMINI AI HELPER
# =============================================================================
SYSTEM_PROMPT = (
    f"Siz {PRODUCT_NAME} AI yordamchisisiz. Foydalanuvchilarga o'zbek"
    " tilida, lo'nda, tushunarli va professional tarzda javob bering. Tibbiy"
    " tashxis qo'ymang; kerak bo'lsa shifokor bilan maslahatlashishni tavsiya"
    " eting."
)


async def ask_gemini(prompt: str) -> str:
    """Gemini API orqali javob oladi."""

    def _call() -> str:
        response = gemini_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=f"{SYSTEM_PROMPT}\n\nSavol: {prompt}",
        )
        return (response.text or "").strip()

    try:
        text = await asyncio.wait_for(
            asyncio.to_thread(_call), timeout=HTTP_TIMEOUT
        )
        return (
            text or "Kechirasiz, hozircha javob shakllantirib bo'lmadi."
        )
    except asyncio.TimeoutError:
        log.warning("Gemini API timeout (%ss)", HTTP_TIMEOUT)
        return (
            "So'rov vaqti tugadi. Iltimos, birozdan so'ng qayta urinib"
            " ko'ring."
        )
    except Exception as exc:
        log.exception("Gemini API xatosi: %s", exc)
        return (
            "AI xizmatida vaqtinchalik xatolik yuz berdi. Iltimos, keyinroq"
            " urinib ko'ring."
        )


# =============================================================================
# 4. KEYBOARDS & BOT SETUP
# =============================================================================
MAIN_MENU_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Mahsulot"), KeyboardButton(text="Dorixona")],
        [KeyboardButton(text="Maslahat"), KeyboardButton(text="Taqqoslash")],
        [
            KeyboardButton(text="Ovozli yordam"),
            KeyboardButton(text="Yo'riqnoma"),
        ],
        [KeyboardButton(text="Operator"), KeyboardButton(text="Kabinet")],
    ],
    resize_keyboard=True,
    input_field_placeholder="Kerakli bo'limni tanlang yoki savol yozing...",
)

LOCATION_KB = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(
                text="Joylashuvni yuborish", request_location=True
            )
        ],
        [KeyboardButton(text="Orqaga")],
    ],
    resize_keyboard=True,
    one_time_keyboard=True,
)

user_modes: dict[int, str] = {}
dp = Dispatcher()  # pylint: disable=invalid-name

# =============================================================================
# 5. COMMAND & MENU HANDLERS
# =============================================================================


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    if message.from_user:
        upsert_user(
            message.from_user.id,
            message.from_user.full_name,
            message.from_user.username,
        )
    if message.from_user:
        user_modes.pop(message.from_user.id, None)
    await message.answer(
        f"Assalomu alaykum! <b>{PRODUCT_NAME}</b> AI botiga xush kelibsiz.\n"
        "Quyidagi menyudan kerakli bo'limni tanlang:",
        reply_markup=MAIN_MENU_KB,
    )


@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "Mavjud bo'limlar:\n"
        "• <b>Mahsulot</b> — tarkibi va asosiy ma'lumot\n"
        "• <b>Dorixona</b> — yaqin atrofdagi dorixonalar\n"
        "• <b>Maslahat</b> — AI mutaxassisdan maslahat\n"
        "• <b>Taqqoslash</b> — mahsulotlarni taqqoslash\n"
        "• <b>Ovozli yordam</b> — ovozli savol yuborish\n"
        "• <b>Yo'riqnoma</b> — qo'llash tartibi\n"
        "• <b>Operator</b> — jonli operator bilan bog'lanish\n"
        "• <b>Kabinet</b> — shaxsiy profilingiz",
        reply_markup=MAIN_MENU_KB,
    )


@dp.message(F.text == "Orqaga")
async def handle_back(message: Message) -> None:
    if message.from_user:
        user_modes.pop(message.from_user.id, None)
    await message.answer("Asosiy menyu:", reply_markup=MAIN_MENU_KB)


@dp.message(F.text == "Mahsulot")
async def handle_mahsulot(message: Message) -> None:
    if message.from_user:
        user_modes.pop(message.from_user.id, None)
    await message.answer(
        f"<b>{PRODUCT_NAME}</b> haqida ma'lumot:\n"
        "Suyak va bo'g'imlar salomatligini qo'llab-quvvatlash uchun"
        " mo'ljallangan mahsulot.\nBatafsil tarkib yoki qo'llash haqida"
        " savolingiz bo'lsa, <b>Maslahat</b> bo'limidan yozing.",
        reply_markup=MAIN_MENU_KB,
    )


@dp.message(F.text == "Dorixona")
async def handle_dorixona(message: Message) -> None:
    if message.from_user:
        user_modes.pop(message.from_user.id, None)
    await message.answer(
        "Sizga eng yaqin dorixonalarni topish uchun joylashuvingizni yuboring"
        " yoki shahar/tuman nomini yozing:",
        reply_markup=LOCATION_KB,
    )


@dp.message(F.location)
async def handle_location(message: Message) -> None:
    loc = message.location
    if not loc:
        return
    cache_key = f"{round(loc.latitude, 2)}:{round(loc.longitude, 2)}"
    cached = get_cached_pharmacies(cache_key)
    if cached:
        await message.answer(cached, reply_markup=MAIN_MENU_KB)
        return

    reply = (
        "Joylashuvingiz qabul qilindi (10 km radius bo'yicha qidiruv).\n"
        f"Koordinatalar: <code>{loc.latitude:.4f}, {loc.longitude:.4f}</code>\n\n"
        "Hozircha bu hudud bo'yicha aniq hamkor dorixonalar ro'yxatini"
        " <b>Operator</b> orqali tekshirishingiz mumkin."
    )
    set_cached_pharmacies(cache_key, reply)
    await message.answer(reply, reply_markup=MAIN_MENU_KB)


@dp.message(F.text == "Maslahat")
async def handle_maslahat(message: Message) -> None:
    if message.from_user:
        user_modes[message.from_user.id] = "maslahat"
    await message.answer(
        "Savolingizni yozib yuboring — AI yordamchi sizga batafsil javob"
        " beradi:",
        reply_markup=MAIN_MENU_KB,
    )


@dp.message(F.text == "Taqqoslash")
async def handle_taqqoslash(message: Message) -> None:
    if message.from_user:
        user_modes[message.from_user.id] = "taqqoslash"
    await message.answer(
        f"Qaysi mahsulotni <b>{PRODUCT_NAME}</b> bilan"
        " taqqoslamoqchisiz? Nomini yozing:",
        reply_markup=MAIN_MENU_KB,
    )


@dp.message(F.text == "Ovozli yordam")
async def handle_ovozli_yordam(message: Message) -> None:
    if message.from_user:
        user_modes[message.from_user.id] = "maslahat"
    await message.answer(
        "Ovozli xabar yuborishingiz mumkin — hozircha matnli savollar"
        " to'liq AI orqali qayta ishlanadi, ovozli xabarlarni esa"
        " operatorimiz ko'rib chiqadi.",
        reply_markup=MAIN_MENU_KB,
    )


@dp.message(F.voice)
async def handle_voice(message: Message) -> None:
    if ADMIN_ID and message.from_user:
        try:
            await message.forward(ADMIN_ID)
        except Exception as exc:
            log.warning(
                "Ovozli xabarni adminga yuborishda xato: %s", exc
            )
    await message.answer(
        "Ovozli xabaringiz qabul qilindi. Tez orada javob beramiz yoki"
        " savolingizni matn shaklida yozib yuborishingiz mumkin.",
        reply_markup=MAIN_MENU_KB,
    )


@dp.message(F.text == "Yo'riqnoma")
async def handle_yoriqnoma(message: Message) -> None:
    if message.from_user:
        user_modes.pop(message.from_user.id, None)
    await message.answer(
        f"<b>{PRODUCT_NAME}</b> qo'llash yo'riqnomasi:\n"
        "1. Qadoqdagi ko'rsatmaga qat'iy amal qiling.\n"
        "2. Dozani shifokor yoki farmatsevt tavsiyasiga ko'ra tanlang.\n"
        "3. Bolalar qo'li yetmaydigan, quruq joyda saqlang.\n\n"
        "Nojo'ya ta'sir sezilsa, foydalanishni to'xtatib shifokorga"
        " murojaat qiling.",
        reply_markup=MAIN_MENU_KB,
    )


@dp.message(F.text == "Operator")
async def handle_operator(message: Message) -> None:
    if message.from_user:
        user_modes.pop(message.from_user.id, None)
    await message.answer(
        "Operator bilan bog'lanish:\n"
        f"Telefon: <b>{OPERATOR_PHONE}</b>",
        reply_markup=MAIN_MENU_KB,
    )


@dp.message(F.text == "Kabinet")
async def handle_kabinet(message: Message) -> None:
    if not message.from_user:
        return
    user_modes.pop(message.from_user.id, None)
    upsert_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    stats = get_user_stats(message.from_user.id)
    await message.answer(
        "<b>Shaxsiy kabinet</b>\n"
        f"Ism: {stats['full_name']}\n"
        f"Username: {stats['username']}\n"
        f"Ro'yxatdan o'tgan sana: {stats['created_at']}\n"
        f"Berilgan maslahat savollari: {stats['consultations']}",
        reply_markup=MAIN_MENU_KB,
    )


@dp.message(F.text)
async def handle_free_text(message: Message) -> None:
    if not message.text or not message.from_user:
        return
    user_id = message.from_user.id
    upsert_user(
        user_id, message.from_user.full_name, message.from_user.username
    )

    mode = user_modes.get(user_id, "maslahat")
    if mode == "taqqoslash":
        prompt = (
            f"{PRODUCT_NAME} va {message.text} mahsulotlarini qisqa va"
            " xolis taqqoslang."
        )
    else:
        prompt = message.text

    wait_msg = await message.answer("Javob tayyorlanmoqda...")
    answer = await ask_gemini(prompt)
    save_consultation(user_id, message.text, answer)
    await wait_msg.edit_text(answer)


# =============================================================================
# 6. STARTUP & POLLING CYCLE
# =============================================================================


async def main() -> None:
    init_db()
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    log.info(
        "Ostoewell AI bot ishga tushmoqda (model=%s)...", GEMINI_MODEL
    )
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(
            bot, allowed_updates=dp.resolve_used_update_types()
        )
    finally:
        await bot.session.close()
        log.info("Bot to'xtatildi.")


if __name__ == "__main__":
    asyncio.run(main())
