import asyncio
import logging
import os
from typing import Optional

import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from google import genai

# ---------------------------------------------------------------------------
# Sozlamalar
# ---------------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://user:password@localhost:5432/pharmacy_db")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "YOUR_GEMINI_API_KEY")

SEARCH_RADIUS_KM = 10
SEARCH_RADIUS_METERS = SEARCH_RADIUS_KM * 1000  # 10 000 metr
SUPPORT_NAME = "Osteowell (O'ztaver)"
SUPPORT_PHONE = "+998 93 471 57 57"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Gemini AI klienti
gemini_client = genai.Client(api_key=GEMINI_API_KEY)

# ---------------------------------------------------------------------------
# FSM holatlari
# ---------------------------------------------------------------------------
class SearchState(StatesGroup):
    waiting_for_location = State()
    waiting_for_medicine = State()

# ---------------------------------------------------------------------------
# Klaviatura
# ---------------------------------------------------------------------------
def main_menu() -&gt; ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📍 Joylashuvni yuborish", request_location=True)],
            [KeyboardButton(text="💊 Dori qidirish"), KeyboardButton(text="🏥 Yaqin dorixonalar")],
            [KeyboardButton(text="📞 Aloqa")],
        ],
        resize_keyboard=True,
    )

# ---------------------------------------------------------------------------
# Ma'lumotlar bazasi (PostGIS)
# ---------------------------------------------------------------------------
db_pool: Optional[asyncpg.Pool] = None

INIT_SQL = """
CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS pharmacies (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    address TEXT NOT NULL,
    phone VARCHAR(64),
    location GEOGRAPHY(Point, 4326) NOT NULL
);

CREATE TABLE IF NOT EXISTS medicines (
    id SERIAL PRIMARY KEY,
    pharmacy_id INTEGER REFERENCES pharmacies(id) ON DELETE CASCADE,
    name VARCHAR(255) NOT NULL,
    price NUMERIC(12, 2),
    in_stock BOOLEAN DEFAULT TRUE
);

CREATE INDEX IF NOT EXISTS idx_pharmacies_location
    ON pharmacies USING GIST (location);
"""

async def find_nearby_pharmacies(lat: float, lon: float, radius_m: int = SEARCH_RADIUS_METERS):
    query = """
        SELECT
            id,
            name,
            address,
            phone,
            ST_Distance(
                location,
                ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography
            ) AS distance_m
        FROM pharmacies
        WHERE ST_DWithin(
            location,
            ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography,
            $3
        )
        ORDER BY distance_m ASC
        LIMIT 10;
    """
    async with db_pool.acquire() as conn:
        return await conn.fetch(query, lon, lat, radius_m)

async def search_medicine_nearby(
    medicine_name: str,
    lat: float,
    lon: float,
    radius_m: int = SEARCH_RADIUS_METERS,
):
    query = """
        SELECT
            p.name AS pharmacy_name,
            p.address,
            p.phone,
            m.name AS medicine_name,
            m.price,
            ST_Distance(
                p.location,
                ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography
            ) AS distance_m
        FROM medicines m
        JOIN pharmacies p ON p.id = m.pharmacy_id
        WHERE m.in_stock = TRUE
          AND m.name ILIKE $3
          AND ST_DWithin(
              p.location,
              ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography,
              $4
          )
        ORDER BY distance_m ASC, m.price ASC
        LIMIT 10;
    """
    async with db_pool.acquire() as conn:
        return await conn.fetch(query, lon, lat, f"%{medicine_name}%", radius_m)

# ---------------------------------------------------------------------------
# Gemini AI yordamchisi
# ---------------------------------------------------------------------------
async def ask_gemini(prompt: str) -&gt; str:
    try:
        response = gemini_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=(
                "Siz o'zbek tilida javob beradigan dorixona yordamchisiz. "
                "Qisqa, aniq va foydali maslahat bering. "
                "Jiddiy holatlarda shifokorga murojaat qilishni eslating.

"
                f"Foydalanuvchi savoli: {prompt}"
            ),
        )
        return response.text or "Kechirasiz, javob olib bo'lmadi."
    except Exception as exc:
        logger.error("Gemini API xatoligi: %s", exc)
        return "AI yordamchisi hozircha band. Keyinroq urinib ko'ring."

# ---------------------------------------------------------------------------
# Router va handlerlar
# ---------------------------------------------------------------------------
router = Router()

@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        f"Assalomu alaykum! {SUPPORT_NAME} dorixona va dori qidirish botiga xush kelibsiz.
"
        f"Qidiruv radiusi: {SEARCH_RADIUS_KM} km.
"
        f"Aloqa raqami: {SUPPORT_PHONE}

"
        "Boshlash uchun joylashuvingizni yuboring yoki dori nomini yozing.",
        reply_markup=main_menu(),
    )

@router.message(Command("contact"))
@router.message(F.text == "📞 Aloqa")
async def cmd_contact(message: Message):
    await message.answer(
        f"📞 Aloqa ma'lumotlari:
"
        f"Nomi: {SUPPORT_NAME}
"
        f"Telefon: {SUPPORT_PHONE}"
    )

@router.message(F.location)
async def handle_location(message: Message, state: FSMContext):
    lat = message.location.latitude
    lon = message.location.longitude
    await state.update_data(lat=lat, lon=lon)
    await message.answer(
        f"Joylashuv saqlandi! Endi {SEARCH_RADIUS_KM} km radiusda dori yoki dorixona qidirishingiz mumkin.",
        reply_markup=main_menu(),
    )

@router.message(F.text == "🏥 Yaqin dorixonalar")
async def handle_nearby_pharmacies(message: Message, state: FSMContext):
    data = await state.get_data()
    lat, lon = data.get("lat"), data.get("lon")
    if lat is None or lon is None:
        await message.answer("Avval '📍 Joylashuvni yuborish' tugmasini bosing.")
        return

    rows = await find_nearby_pharmacies(lat, lon, SEARCH_RADIUS_METERS)
    if not rows:
        await message.answer(
            f"{SEARCH_RADIUS_KM} km radiusda dorixonalar topilmadi.
"
            f"Qo'shimcha ma'lumot: {SUPPORT_PHONE}"
        )
        return

    lines = [f"🏥 {SEARCH_RADIUS_KM} km radiusdagi yaqin dorixonalar:
"]
    for i, r in enumerate(rows, 1):
        dist_km = r["distance_m"] / 1000
        lines.append(
            f"{i}. {r['name']}
"
            f"   Manzil: {r['address']}
"
            f"   Masofa: {dist_km:.2f} km
"
            f"   Tel: {r['phone'] or SUPPORT_PHONE}"
        )
    await message.answer("
".join(lines))

@router.message(F.text == "💊 Dori qidirish")
async def ask_medicine_name(message: Message, state: FSMContext):
    await state.set_state(SearchState.waiting_for_medicine)
    await message.answer("Qidirmoqchi bo'lgan dori nomini yozing:")

@router.message(SearchState.waiting_for_medicine)
async def handle_medicine_search(message: Message, state: FSMContext):
    medicine_name = (message.text or "").strip()
    data = await state.get_data()
    lat, lon = data.get("lat"), data.get("lon")

    if not medicine_name:
        await message.answer("Iltimos, dori nomini matn shaklida yuboring.")
        return

    if lat is None or lon is None:
        ai_answer = await ask_gemini(medicine_name)
        await message.answer(
            f"Joylashuv yuborilmagani uchun AI ma'lumoti:

{ai_answer}

"
            f"Dorixonalardan topish uchun joylashuvingizni yuboring.
Aloqa: {SUPPORT_PHONE}"
        )
        await state.set_state(None)
        return

    rows = await search_medicine_nearby(medicine_name, lat, lon, SEARCH_RADIUS_METERS)
    await state.set_state(None)

    if not rows:
        ai_answer = await ask_gemini(f"{medicine_name} haqida qisqa ma'lumot")
        await message.answer(
            f"{SEARCH_RADIUS_KM} km radiusda '{medicine_name}' topilmadi.

"
            f"🤖 AI ma'lumoti:
{ai_answer}

"
            f"📞 Aloqa: {SUPPORT_PHONE}"
        )
        return

    lines = [f"💊 '{medicine_name}' ({SEARCH_RADIUS_KM} km radius):
"]
    for i, r in enumerate(rows, 1):
        dist_km = r["distance_m"] / 1000
        price = f"{r['price']:,.0f} so'm" if r["price"] is not None else "Narx ko'rsatilmagan"
        lines.append(
            f"{i}. {r['medicine_name']} — {price}
"
            f"   Dorixona: {r['pharmacy_name']} ({dist_km:.2f} km)
"
            f"   Manzil: {r['address']}
"
            f"   Tel: {r['phone'] or SUPPORT_PHONE}"
        )
    await message.answer("
".join(lines))

@router.message(F.text)
async def handle_free_text(message: Message):
    answer = await ask_gemini(message.text)
    await message.answer(f"{answer}

📞 Aloqa: {SUPPORT_PHONE}")

# ---------------------------------------------------------------------------
# Ishga tushirish
# ---------------------------------------------------------------------------
async def main():
    global db_pool
    db_pool = await asyncpg.create_pool(DATABASE_URL)
    async with db_pool.acquire() as conn:
        await conn.execute(INIT_SQL)

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    logger.info("Bot ishga tushmoqda... Radius: %s km", SEARCH_RADIUS_KM)
    try:
        await dp.start_polling(bot)
    finally:
        await db_pool.close()

if __name__ == "__main__":
    asyncio.run(main())
