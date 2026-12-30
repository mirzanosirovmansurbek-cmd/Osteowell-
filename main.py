
import os
import re
import csv
import math
import logging
import asyncio
import unicodedata
import sqlite3
from datetime import datetime, timezone, timedelta
from difflib import SequenceMatcher

import aiohttp
from dotenv import load_dotenv
from google import genai

from telegram import (
    Update,
    KeyboardButton,
    ReplyKeyboardMarkup,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ============================================================
# 1. SOZLAMALAR
# ============================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
DB_PATH = os.getenv("DB_PATH", "ostoewell.db")
STOCK_CSV = os.getenv("STOCK_CSV", "inventory.csv")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN kiritilmagan.")

if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY kiritilmagan.")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

log = logging.getLogger("osteowell_bot")
ai_client = genai.Client(api_key=GEMINI_API_KEY)

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

NOMINATIM_SEARCH = "https://nominatim.openstreetmap.org/search"
NOMINATIM_REVERSE = "https://nominatim.openstreetmap.org/reverse"

USER_AGENT = "OsteowellAI-TelegramBot/1.0"
STOCK_MAX_AGE_HOURS = 12
MAX_RESULTS = 50


# ============================================================
# 2. MAHSULOT NOMLARINI ANIQLASH
# ============================================================

PRODUCT_ALIASES = [
    "osteowell",
    "ostoewell",
    "osteo well",
    "osteo-well",
    "osteowel",
    "osteowelll",
    "osteowil",
    "osteowall",
    "osteovel",
    "остеовел",
    "остеовелл",
    "остеовэл",
    "остеовэлл",
    "остео вел",
    "остео велл",
    "остевел",
    "остевелл",
]

BRAND_ALIASES = [
    "wellnor",
    "well nor",
    "велнор",
    "вел нор",
]

CYRILLIC_TO_LATIN = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g",
    "д": "d", "е": "e", "ё": "yo", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k",
    "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "x", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "",
    "ь": "", "ы": "y", "э": "e", "ю": "yu",
    "я": "ya",
})


def normalize(value):
    value = unicodedata.normalize(
        "NFKC",
        str(value or "")
    ).lower()

    value = value.translate(CYRILLIC_TO_LATIN)

    return re.sub(r"[^a-z0-9]", "", value)


NORMALIZED_ALIASES = [
    normalize(x) for x in PRODUCT_ALIASES
]


def is_product_mentioned(text):
    raw = str(text or "").lower()
    norm = normalize(raw)

    if any(
        alias and alias in norm
        for alias in NORMALIZED_ALIASES
    ):
        return True

    words = re.findall(
        r"[a-zA-Zа-яА-ЯёЁ]+",
        raw
    )

    for size in (1, 2, 3):
        for start in range(
            max(0, len(words) - size + 1)
        ):
            candidate = normalize(
                "".join(words[start:start + size])
            )

            if len(candidate) < 6:
                continue

            for known in NORMALIZED_ALIASES:
                if SequenceMatcher(
                    None,
                    candidate,
                    known
                ).ratio() >= 0.84:
                    return True

    return False


def is_brand_mentioned(text):
    norm = normalize(text)

    return any(
        normalize(x) in norm
        for x in BRAND_ALIASES
    )


# ============================================================
# 3. MAHSULOT MA'LUMOTLARI
# ============================================================

PRODUCT_INFO = """
Mahsulot nomi: WellNor Osteowell.

Osteowell, Ostoewell va Остеовел/Остеовелл
mahsulot nomining turli yozilishlari.

WellNor — brend nomi.

Qadoq: shisha idish.
Qopqoq ostida himoya plombasi mavjud.

Mahsulot tarkibi, dozasi, klinik samarasi,
qarshi ko'rsatmalari, narxi yoki ro'yxatdan
o'tkazilishi haqida hujjatda tekshirilmagan
ma'lumotni o'ylab topmang.

Zarur bo'lsa, rasmiy yo'riqnoma yoki shifokor
bilan tekshirishni tavsiya qiling.
"""

SYSTEM_PROMPT = f"""
Siz WellNor Osteowell AI yordamchisiz.

{PRODUCT_INFO}

QOIDALAR:

- Foydalanuvchi qaysi tilda yozsa, shu tilda javob bering.
- Osteowell nomining lotin va kirill yozilishlarini tushuning.
- Tashxis qo'ymang.
- Davolashni mustaqil belgilamang.
- Tasdiqlanmagan tarkib va dozani aytmang.
- Narxni taxmin qilmang.
- Dorixona mavjudligini taxmin qilmang.
- Foydalanuvchiga tushunarli va aniq javob bering.
"""


# ============================================================
# 4. TILLAR
# ============================================================

TEXT = {
    "uz": {
        "welcome": (
            "Assalomu alaykum!\n\n"
            "Men WellNor Osteowell AI yordamchisiman.\n"
            "Mahsulot haqida savol bering yoki GPS orqali "
            "dorixona qidiring."
        ),
        "location": (
            "Dorixonalarni qidirish uchun GPS "
            "joylashuvingizni yuboring."
        ),
        "searching": (
            "Dorixonalar qidirilmoqda. "
            "Bu biroz vaqt olishi mumkin."
        ),
        "consent": (
            "Suhbat tarixini keyingi suhbatlarda "
            "ishlatish uchun saqlashga rozimisiz?"
        ),
        "yes": "Roziligingiz qabul qilindi.",
        "no": "Suhbat tarixi saqlanmaydi.",
        "deleted": "Suhbat xotirasi o'chirildi.",
        "error": "Xatolik yuz berdi. Keyinroq urinib ko'ring.",
    },
    "ru": {
        "welcome": (
            "Здравствуйте! Я AI-помощник WellNor Osteowell."
        ),
        "location": "Отправьте GPS-геолокацию для поиска аптек.",
        "searching": "Ищу аптеки. Это может занять некоторое время.",
        "consent": "Разрешаете сохранять историю бесед?",
        "yes": "Согласие принято.",
        "no": "История бесед не сохраняется.",
        "deleted": "История бесед удалена.",
        "error": "Произошла ошибка. Попробуйте позже.",
    },
    "en": {
        "welcome": "Hello! I am the WellNor Osteowell AI assistant.",
        "location": "Share your GPS location to search for pharmacies.",
        "searching": "Searching pharmacies. This may take a moment.",
        "consent": "Do you consent to saving conversation history?",
        "yes": "Consent accepted.",
        "no": "Conversation history will not be saved.",
        "deleted": "Conversation memory deleted.",
        "error": "An error occurred. Please try again later.",
    },
}


def language_of(user):
    code = (
        getattr(user, "language_code", None) or "uz"
    ).lower()

    if code.startswith("ru"):
        return "ru"

    if code.startswith("en"):
        return "en"

    return "uz"


# ============================================================
# 5. MA'LUMOTLAR BAZASI
# ============================================================

def db_connect():
    con = sqlite3.connect(
        DB_PATH,
        timeout=30
    )

    con.row_factory = sqlite3.Row

    return con


def init_db():

    with db_connect() as con:

        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                language TEXT NOT NULL DEFAULT 'uz',
                consent INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS pharmacies (
                osm_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                address TEXT NOT NULL DEFAULT '',
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                region TEXT NOT NULL DEFAULT '',
                district TEXT NOT NULL DEFAULT '',
                stock_status TEXT NOT NULL DEFAULT 'unknown',
                verified_at TEXT NOT NULL DEFAULT '',
                stock_source TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_pharmacy_region
            ON pharmacies(region)
        """)


def register_user(user_id, lang):

    with db_connect() as con:

        con.execute("""
            INSERT OR IGNORE INTO users(
                user_id, language, created_at
            )
            VALUES (?, ?, ?)
        """, (
            user_id,
            lang,
            datetime.now(timezone.utc).isoformat()
        ))


def consent_enabled(user_id):

    with db_connect() as con:

        row = con.execute(
            "SELECT consent FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()

    return bool(row and row["consent"])


def set_consent(user_id, enabled):

    with db_connect() as con:

        con.execute(
            "UPDATE users SET consent=? WHERE user_id=?",
            (1 if enabled else 0, user_id)
        )

        if not enabled:
            con.execute(
                "DELETE FROM messages WHERE user_id=?",
                (user_id,)
            )


def save_message(user_id, role, content):

    if not consent_enabled(user_id):
        return

    with db_connect() as con:

        con.execute("""
            INSERT INTO messages(
                user_id, role, content, created_at
            )
            VALUES (?, ?, ?, ?)
        """, (
            user_id,
            role,
            str(content)[:5000],
            datetime.now(timezone.utc).isoformat()
        ))

        con.execute("""
            DELETE FROM messages
            WHERE user_id=?
            AND id NOT IN (
                SELECT id FROM messages
                WHERE user_id=?
                ORDER BY id DESC
                LIMIT 20
            )
        """, (
            user_id,
            user_id
        ))


def get_history(user_id):

    if not consent_enabled(user_id):
        return []

    with db_connect() as con:

        rows = con.execute("""
            SELECT role, content
            FROM messages
            WHERE user_id=?
            ORDER BY id DESC
            LIMIT 12
        """, (user_id,)).fetchall()

    return list(reversed([
        dict(row) for row in rows
    ]))


# ============================================================
# 6. DORIXONA ZAXIRASI CSV
# ============================================================

def import_stock_csv():

    if not os.path.isfile(STOCK_CSV):
        log.info(
            "%s topilmadi. Zaxira aniqlanmagan bo'lib qoladi.",
            STOCK_CSV
        )
        return

    with open(
        STOCK_CSV,
        "r",
        encoding="utf-8-sig",
        newline=""
    ) as file:

        reader = csv.DictReader(file)

        required = {
            "osm_id",
            "stock_status",
            "verified_at"
        }

        if (
            not reader.fieldnames
            or not required.issubset(set(reader.fieldnames))
        ):
            log.error(
                "inventory.csv ustunlari noto'g'ri. "
                "Kerakli ustunlar: %s",
                required
            )
            return

        with db_connect() as con:

            for row in reader:

                osm_key = (
                    row.get("osm_id") or ""
                ).strip()

                status = (
                    row.get("stock_status") or ""
                ).strip().lower()

                verified_at = (
                    row.get("verified_at") or ""
                ).strip()

                source = (
                    row.get("source")
                    or "inventory.csv"
                ).strip()

                if (
                    not osm_key
                    or status not in {"yes", "no"}
                    or not verified_at
                ):
                    continue

                try:
                    stamp = datetime.fromisoformat(
                        verified_at.replace("Z", "+00:00")
                    )

                    if stamp.tzinfo is None:
                        stamp = stamp.replace(
                            tzinfo=timezone.utc
                        )

                except ValueError:
                    log.warning(
                        "Noto'g'ri sana: %s",
                        verified_at
                    )
                    continue

                con.execute("""
                    UPDATE pharmacies
                    SET stock_status=?,
                        verified_at=?,
                        stock_source=?
                    WHERE osm_id=?
                """, (
                    status,
                    stamp.isoformat(),
                    source,
                    osm_key
                ))


# ============================================================
# 7. MASOFA HISOBLASH
# ============================================================

def haversine_km(lat1, lon1, lat2, lon2):

    earth_radius = 6371.0088

    p1 = math.radians(lat1)
    p2 = math.radians(lat2)

    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)

    a = (
        math.sin(dp / 2) ** 2
        + math.cos(p1)
        * math.cos(p2)
        * math.sin(dl / 2) ** 2
    )

    return (
        2
        * earth_radius
        * math.asin(math.sqrt(a))
    )


# ============================================================
# 8. OPENSTREETMAP YORDAMIDA DORIXONA QIDIRISH
# ============================================================

def osm_id(element):

    return (
        str(element.get("type"))
        + "-"
        + str(element.get("id"))
    )


def element_point(element):

    if element.get("type") == "node":

        return (
            element.get("lat"),
            element.get("lon")
        )

    center = element.get("center") or {}

    return (
        center.get("lat"),
        center.get("lon")
    )


def element_tags(element):

    return element.get("tags") or {}


def first_tag(tags, keys):

    for key in keys:

        value = tags.get(key)

        if value:
            return str(value).strip()

    return ""


def element_address(tags):

    parts = []

    street = first_tag(
        tags,
        ["addr:street", "addr:place"]
    )

    number = first_tag(
        tags,
        ["addr:housenumber"]
    )

    locality = first_tag(
        tags,
        [
            "addr:suburb",
            "addr:quarter",
            "addr:city",
            "addr:town",
            "addr:village"
        ]
    )

    if street:

        parts.append(
            street + (
                f", {number}" if number else ""
            )
        )

    elif number:
        parts.append(number)

    if locality and locality not in parts:
        parts.append(locality)

    return ", ".join(parts)


def save_pharmacy(element, region="", district=""):

    tags = element_tags(element)

    lat, lon = element_point(element)

    if lat is None or lon is None:
        return None

    name = first_tag(
        tags,
        ["name", "name:uz", "name:ru", "brand", "operator"]
    ) or "Dorixona"

    address = element_address(tags)

    phone = first_tag(
        tags,
        ["phone", "contact:phone", "mobile"]
    )

    key = osm_id(element)

    with db_connect() as con:

        con.execute("""
            INSERT INTO pharmacies(
                osm_id, name, address, lat, lon,
                phone, region, district, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)

            ON CONFLICT(osm_id) DO UPDATE SET
                name=excluded.name,

                address=CASE
                    WHEN excluded.address<>''
                    THEN excluded.address
                    ELSE pharmacies.address
                END,

                lat=excluded.lat,
                lon=excluded.lon,

                phone=CASE
                    WHEN excluded.phone<>''
                    THEN excluded.phone
                    ELSE pharmacies.phone
                END,

                region=CASE
                    WHEN excluded.region<>''
                    THEN excluded.region
                    ELSE pharmacies.region
                END,

                district=CASE
                    WHEN excluded.district<>''
                    THEN excluded.district
                    ELSE pharmacies.district
                END,

                updated_at=excluded.updated_at
        """, (
            key,
            name,
            address,
            float(lat),
            float(lon),
            phone,
            region,
            district,
            datetime.now(timezone.utc).isoformat()
        ))

    return {
        "osm_id": key,
        "name": name,
        "address": (
            address
            or "Xaritada to'liq manzil ko'rsatilmagan"
        ),
        "lat": float(lat),
        "lon": float(lon),
        "phone": phone,
    }


async def overpass_query(query):

    timeout = aiohttp.ClientTimeout(total=180)

    headers = {
        "User-Agent": USER_AGENT
    }

    async with aiohttp.ClientSession(
        timeout=timeout,
        headers=headers
    ) as session:

        for endpoint in OVERPASS_ENDPOINTS:

            try:

                async with session.post(
                    endpoint,
                    data={"data": query}
                ) as response:

                    if response.status == 200:
                        return await response.json()

                    log.warning(
                        "Overpass status: %s",
                        response.status
                    )

            except (
                aiohttp.ClientError,
                asyncio.TimeoutError
            ) as error:

                log.warning(
                    "Overpass xatosi: %s",
                    error
                )

    return {"elements": []}


def deduplicate(pharmacies):

    unique = {}

    for item in pharmacies:
        unique[item["osm_id"]] = item

    return list(unique.values())


async def search_nearby_osm(lat, lon, radius):

    query = f"""
    [out:json][timeout:150];

    (
      nwr["amenity"="pharmacy"]
      (around:{int(radius)},{lat},{lon});

      nwr["shop"="chemist"]
      (around:{int(radius)},{lat},{lon});
    );

    out center tags;
    """

    data = await overpass_query(query)

    found = []

    for element in data.get("elements", []):

        pharmacy = save_pharmacy(element)

        if not pharmacy:
            continue

        pharmacy["distance"] = haversine_km(
            lat,
            lon,
            pharmacy["lat"],
            pharmacy["lon"]
        )

        found.append(pharmacy)

    return deduplicate(found)


# ============================================================
# 9. GPS ORQALI VILOYATNI ANIQLASH
# ============================================================

async def reverse_geography(lat, lon):

    params = {
        "lat": lat,
        "lon": lon,
        "format": "jsonv2",
        "addressdetails": 1,
        "accept-language": "en",
    }

    headers = {
        "User-Agent": USER_AGENT
    }

    timeout = aiohttp.ClientTimeout(total=30)

    try:

        async with aiohttp.ClientSession(
            timeout=timeout,
            headers=headers
        ) as session:

            async with session.get(
 
