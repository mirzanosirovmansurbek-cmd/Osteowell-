import asyncio
import html
import logging
import os
import re
from typing import Optional
import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup
from dotenv import load_dotenv
from google import genai

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("osteowell_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")

CONTACT_PHONE = "+998 93 471 57 57"
SEARCH_RADIUS_10KM = 10_000
SEARCH_RADIUS_30KM = 30_000
MAX_MESSAGE_LENGTH = 4096

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN muhit o'zgaruvchisi topilmadi.")
if not DATABASE_URL:
    raise ValueError("DATABASE_URL muhit o'zgaruvchisi topilmadi.")

gemini_client = (
    genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
)
db_pool: Optional[asyncpg.Pool] = None
router = Router()

CYRILLIC_TO_LATIN = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "yo",
    "ж": "j",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "x",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "sh",
    "ъ": "",
    "ы": "i",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
    "ў": "o",
    "қ": "q",
    "ғ": "g",
    "ҳ": "h",
}


def normalize_text(text: str) -> str:
    if not text:
        return ""
    lowered = text.lower()
    transliterated = "".join(CYRILLIC_TO_LATIN.get(ch, ch) for ch in lowered)
    normalized = transliterated.replace("w", "v")
    normalized = re.sub(r"[^a-z0-9]+", "", normalized)
    return normalized


async def send_long_message(
    message: Message, text: str, parse_mode: Optional[str] = None
):
    for i in range(0, len(text), MAX_MESSAGE_LENGTH):
        chunk = text[i : i + MAX_MESSAGE_LENGTH]
        await message.answer(chunk, parse_mode=parse_mode)


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text="📍 Joylashuvni yuborish", request_location=True
                )
            ],
            [KeyboardButton(text="📞 Aloqa")],
        ],
        resize_keyboard=True,
    )


async def init_db() -> asyncpg.Pool:
    pool = await asyncpg.create_pool(
        dsn=DATABASE_URL, min_size=1, max_size=10
    )
    async with pool.acquire() as conn:
        await conn.execute("CREATE EXTENSION IF NOT EXISTS postgis;")
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pharmacies (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                normalized_name TEXT NOT NULL,
                address TEXT,
                region TEXT,
                phone TEXT,
                location GEOGRAPHY(POINT, 4326) NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
            ALTER TABLE pharmacies ADD COLUMN IF NOT EXISTS region TEXT;
            CREATE INDEX IF NOT EXISTS idx_pharmacies_location ON pharmacies USING GIST (location);
            CREATE INDEX IF NOT EXISTS idx_pharmacies_normalized_name ON pharmacies (normalized_name);
            CREATE INDEX IF NOT EXISTS idx_pharmacies_region ON pharmacies (region);
            """
        )
    logger.info("PostGIS ma'lumotlar bazasi tayyorlandi.")
    return pool


async def find_nearby_pharmacies(
    lat: float, lon: float, radius_m: int, limit: int = 10
):
    assert db_pool is not None
    query = """
        SELECT id, name, address, region, phone,
               ST_Distance(location, ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography) AS distance_m
        FROM pharmacies
        WHERE ST_DWithin(location, ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography, $3)
        ORDER BY location <-> ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography ASC
        LIMIT $4;
    """
    async with db_pool.acquire() as conn:
        return await conn.fetch(query, lon, lat, radius_m, limit)


async def find_pharmacies_in_region(lat: float, lon: float, limit: int = 10):
    assert db_pool is not None
    async with db_pool.acquire() as conn:
        nearest = await conn.fetchrow(
            """
            SELECT region FROM pharmacies
            WHERE region IS NOT NULL AND region <> ''
            ORDER BY location <-> ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography ASC
            LIMIT 1;
            """,
            lon,
            lat,
        )
        if nearest and nearest["region"]:
            region_name = nearest["region"]
            rows = await conn.fetch(
                """
                SELECT id, name, address, region, phone,
                       ST_Distance(location, ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography) AS distance_m
                FROM pharmacies
                WHERE region = $3
                ORDER BY location <-> ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography ASC
                LIMIT $4;
                """,
                lon,
                lat,
                region_name,
                limit,
            )
            return rows, f"Butun viloyat ({region_name})"

        rows = await conn.fetch(
            """
            SELECT id, name, address, region, phone,
                   ST_Distance(location, ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography) AS distance_m
            FROM pharmacies
            ORDER BY location <-> ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography ASC
            LIMIT $3;
            """,
            lon,
            lat,
            limit,
        )
        return rows, "Butun viloyat (hudud ko'rsatilmagan)"


async def search_pharmacies_cascade(lat: float, lon: float, limit: int = 10):
    rows_10km = await find_nearby_pharmacies(
        lat, lon, SEARCH_RADIUS_10KM, limit
    )
    if rows_10km:
        return rows_10km, "10 km radiusda"

    rows_30km = await find_nearby_pharmacies(
        lat, lon, SEARCH_RADIUS_30KM, limit
    )
    if rows_30km:
        return rows_30km, "30 km radiusda (10 km ichida topilmadi)"

    rows_region, scope_label = await find_pharmacies_in_region(lat, lon, limit)
    if rows_region:
        return rows_region, f"{scope_label} (30 km ichida topilmadi)"

    return [], "topilmadi"


async def search_pharmacies_by_name(raw_query: str):
    assert db_pool is not None
    norm_q = normalize_text(raw_query)
    if len(norm_q) < 3:
        return []
    query = """
        SELECT id, name, address, region, phone
        FROM pharmacies
        WHERE normalized_name LIKE '%' || $1 || '%'
        ORDER BY name ASC
        LIMIT 5;
    """
    async with db_pool.acquire() as conn:
        return await conn.fetch(query, norm_q)


async def ask_gemini(user_text: str) -> str:
    if not gemini_client:
        return (
            "Hozircha AI xizmati sozlanmagan. "
            f"Qo'shimcha ma'lumot uchun qo'ng'iroq qiling: {CONTACT_PHONE}"
        )
    prompt = (
        "Siz Osteowell Telegram botining yordamchisisiz. "
        "Foydalanuvchining savoliga o'zbek tilida, qisqa va aniq javob bering. "
        f"Agar aloqa ma'lumoti kerak bo'lsa: {CONTACT_PHONE}.\n\n"
        f"Foydalanuvchi savoli: {user_text}"
    )
    try:
        response = await asyncio.to_thread(
            gemini_client.models.generate_content,
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return response.text or "Kechirasiz, javob shakllantirib bo'lmadi."
    except Exception as exc:
        logger.exception("Gemini API xatosi: %s", exc)
        return (
            "AI bilan bog'lanishda xatolik yuz berdi. "
            f"Iltimos, keyinroq urinib ko'ring yoki bog'laning: {CONTACT_PHONE}"
        )


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    safe_contact = html.escape(CONTACT_PHONE)
    await message.answer(
        f"Assalomu alaykum! <b>Osteowell</b> botiga xush kelibsiz.\n\n"
        "• Yaqin atrofdagi dorixonalarni topish uchun joylashuvingizni yuboring "
        "(avval 10 km, topilmasa 30 km, u ham bo'lmasa butun viloyat bo'yicha qidiriladi).\n"
        "• Dorixona nomi yoki savolingizni matn ko'rinishida yozishingiz mumkin.\n"
        f"• Aloqa: <b>{safe_contact}</b>",
        reply_markup=main_keyboard(),
    )


@router.message(F.text == "📞 Aloqa")
async def handle_contact(message: Message) -> None:
    safe_contact = html.escape(CONTACT_PHONE)
    await message.answer(
        f"Osteowell aloqa raqami: <b>{safe_contact}</b>",
        reply_markup=main_keyboard(),
    )


@router.message(F.location)
async def handle_location(message: Message) -> None:
    lat = message.location.latitude
    lon = message.location.longitude
    try:
        rows, scope_label = await search_pharmacies_cascade(lat, lon)
    except Exception as exc:
        logger.exception("PostGIS qidiruv xatosi: %s", exc)
        await message.answer(
            "Ma'lumotlar bazasidan qidirishda xatolik yuz berdi."
        )
        return

    if not rows:
        safe_contact = html.escape(CONTACT_PHONE)
        await message.answer(
            "Hozircha bazada dorixona topilmadi.\n"
            f"Yordam uchun: <b>{safe_contact}</b>"
        )
        return

    lines = [f"📍 <b>Topilgan dorixonalar — {html.escape(scope_label)}:</b>\n"]
    for idx, row in enumerate(rows, start=1):
        dist_km = row["distance_m"] / 1000.0
        addr = (
            html.escape(row["address"])
            if row["address"]
            else "Manzil ko'rsatilmagan"
        )
        phone = (
            html.escape(row["phone"]) if row["phone"] else CONTACT_PHONE
        )
        name = html.escape(row["name"])
        lines.append(
            f"{idx}. <b>{name}</b> — {dist_km:.2f} km\n"
            f"  📫 {addr}\n"
            f" 📞 {phone}"
        )

    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


@router.message(F.text)
async def handle_text(message: Message) -> None:
    text = (message.text or "").strip()
    if not text:
        return

    try:
        matches = await search_pharmacies_by_name(text)
    except Exception as exc:
        logger.exception("Nom bo'yicha qidiruv xatosi: %s", exc)
        matches = []

    if matches:
        lines = ["🔎 <b>Topilgan dorixonalar:</b>\n"]
        for idx, row in enumerate(matches, start=1):
            addr = (
                html.escape(row["address"])
                if row["address"]
                else "Manzil ko'rsatilmagan"
            )
            phone = (
                html.escape(row["phone"])
                if row["phone"]
                else CONTACT_PHONE
            )
            name = html.escape(row["name"])
            lines.append(
                f"{idx}. <b>{name}</b>\n" f" 📫 {addr}\n" f" 📞 {phone}"
            )
        await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)
        return

    reply_text = await ask_gemini(text)
    await send_long_message(message, reply_text, parse_mode=None)


async def main() -> None:
    global db_pool
    db_pool = await init_db()
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)
    try:
        logger.info("Osteowell bot ishga tushdi...")
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        if db_pool is not None:
            await db_pool.close()
        logger.info("Ma'lumotlar bazasi ulanishi yopildi.")


if __name__ == "__main__":
    asyncio.run(main())
