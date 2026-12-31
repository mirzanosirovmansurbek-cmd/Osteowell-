"""Ostoewell AI Telegram bot - independent bot for @Osteowellbot."""
from __future__ import annotations

import os
import re
import math
import json
import asyncio
import time
import logging
import sqlite3
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import httpx
from telegram import (
    Update,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from google import genai
from google.genai import types

# ----------------------------- Configuration -----------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
OPERATOR_PHONE = os.getenv("OPERATOR_PHONE", "+998 93 471 57 57").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "35"))
DATABASE_PATH = os.getenv("DATABASE_PATH", "ostoewell_data.sqlite3")
PHARMACY_CACHE_TTL_HOURS = int(os.getenv("PHARMACY_CACHE_TTL_HOURS", "12"))
# Public Overpass endpoints: use one primary endpoint; fail over only if it errors.
OVERPASS_PRIMARY = os.getenv("OVERPASS_URL", "https://overpass.private.coffee/api/interpreter").strip()
OVERPASS_FALLBACK = "https://overpass-api.de/api/interpreter"
PHARMACY_NAMES: dict[str, str] = {}
_NOMINATIM_LOCK = asyncio.Lock()
_NOMINATIM_LAST_REQUEST = 0.0

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN sozlanmagan. Railway Variables bo'limiga kiriting.")
if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY sozlanmagan. Railway Variables bo'limiga kiriting.")
try:
    ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW else 0
except ValueError:
    raise RuntimeError("ADMIN_ID faqat raqamli Telegram user ID bo'lishi kerak.")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("ostoewell_ai")

# Gemini client is created once. All model calls use the async SDK interface.
gemini_client = genai.Client(api_key=GEMINI_API_KEY)

PRODUCT_NAME = "WellNor Premium Quality Bone & Joint Support Formula / Ostoewell"
PRODUCT_ALIASES = [
    "ostoewell", "osteowell", "oste owell", "osteo well",
    "остеовел", "остеовелл", "остеовелл", "осте оvel",
    "wellnor", "well nor", "wellnor premium",
]

CYRILLIC_TO_LATIN = str.maketrans({
    "а":"a", "б":"b", "в":"v", "г":"g", "д":"d", "е":"e", "ё":"yo",
    "ж":"j", "з":"z", "и":"i", "й":"y", "к":"k", "л":"l", "м":"m",
    "н":"n", "о":"o", "п":"p", "р":"r", "с":"s", "т":"t", "у":"u",
    "ф":"f", "х":"x", "ц":"ts", "ч":"ch", "ш":"sh", "щ":"shch",
    "ъ":"", "ы":"i", "ь":"", "э":"e", "ю":"yu", "я":"ya",
})

def normalize_product_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").lower().translate(CYRILLIC_TO_LATIN)
    return re.sub(r"[^a-z0-9]", "", value)

NORMALIZED_ALIASES = {normalize_product_text(x) for x in PRODUCT_ALIASES}

def contains_product_alias(value: str) -> bool:
    normalized = normalize_product_text(value)
    if not normalized:
        return False
    if any(alias and alias in normalized for alias in NORMALIZED_ALIASES):
        return True
    # Typo tolerance for longer spellings; avoids matching very short fragments.
    words = re.findall(r"[a-z0-9]+", value.lower().translate(CYRILLIC_TO_LATIN))
    for word in words:
        if len(word) >= 6 and any(SequenceMatcher(None, word, alias).ratio() >= 0.84 for alias in NORMALIZED_ALIASES):
            return True
    return False
PRODUCT_INFO = """
Mahsulot nomi: WellNor Premium Quality Bone & Joint Support Formula.
Qadoq: 60 tabletka. Idish: shisha idish; qopqoq ostida plomba mavjud.
Bir tabletkadagi tarkibi:
- Calcium citrate — 500 mg
- Zinc citrate — 15 mg
- Vitamin D3 — 600 IU (15 mcg)
- Vitamin K2 MK-7 — 45 mcg
Taqdimotdagi qo'llash tartibi: 16 yoshdan boshlab kattalar ovqatdan keyin
kuniga 1–2 tabletka qabul qiladi.
Ehtiyot choralari: tarkibiy qismlarga allergiya, giperkalsemiya, buyrak
yetishmovchiligi va D vitaminini ortiqcha qabul qilish holatlarida ehtiyot
bo'lish kerak. Vitamin K2 warfarin bilan o'zaro ta'sirlashishi mumkin.
Nojo'ya ta'sirlarning to'liq ro'yxati mavjud emas; taxminiy ro'yxat tuzma.
Mahsulotni dori, tashxis yoki kasallikni davolash kafolati sifatida ko'rsatma.
Homiladorlik, emizish, surunkali kasallik yoki dori qabul qilishda shifokor
/farmatsevt bilan maslahat tavsiya qil.
""".strip()

SYSTEM_PROMPT = f"""
Sen Ostoewell mahsuloti bo'yicha o'zbek tilida yordam beradigan AI yordamchisan.
Ostoewell, Osteowell, Oste owell, остеовел, остеовелл va WellNor yozilishlari
ushbu loyiha doirasida bir mahsulot bilan bog'liq nom variantlari bo'lishi mumkin.
Muloyim, aniq va sodda javob ber. Faqat quyidagi tasdiqlangan mahsulot
ma'lumotlariga tayan. Tarkib, miqdor yoki qo'llash tartibini o'zgartirma.
Tibbiy tashxis qo'yma, kasallikni davolash yoki natijani kafolatlama.
Nojo'ya ta'sirlar ro'yxati to'liq berilmagan bo'lsa, ularni to'qib chiqma.
Dori bilan o'zaro ta'sir, homiladorlik, emizish, surunkali kasallik yoki
shaxsiy davolanish savolida shifokor/farmatsevtga yo'naltir.
Dorixona qidiruvi xaritada dorixona borligini bildiradi, Ostoewell zaxirasi
borligini bildirmaydi. Zaxira alohida tasdiqlanmagan bo'lsa, bor deb aytma.

TASDIQLANGAN MAHSULOT MA'LUMOTI:
{PRODUCT_INFO}
""".strip()

# In-memory session data. It is intentionally not persisted to disk.
chat_history: dict[int, list[dict[str, str]]] = {}
memory_enabled: set[int] = set()
awaiting_location: set[int] = set()

MAIN_MENU = [
    ["Mahsulot", "Dorixona"],
    ["Maslahat", "Taqqoslash"],
    ["Ovozli yordam", "Yo'riqnoma"],
    ["Operator", "Kabinet"],
]


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(MAIN_MENU, resize_keyboard=True)


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in kilometres."""
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def clean_text(value: Any, limit: int = 350) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()[:limit]


async def gemini_text(prompt: str, history: list[dict[str, str]] | None = None) -> str:
    """Generate a text answer with Gemini; return clear errors to caller."""
    contents: list[types.Content] = []
    if history:
        for item in history[-10:]:
            role = "model" if item.get("role") == "model" else "user"
            text = item.get("text", "")
            if text:
                contents.append(types.Content(role=role, parts=[types.Part(text=text)]))
    contents.append(types.Content(role="user", parts=[types.Part(text=prompt)]))
    try:
        response = await gemini_client.aio.models.generate_content(
            model=GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.35,
                max_output_tokens=900,
            ),
        )
        answer = (response.text or "").strip()
        if not answer:
            raise RuntimeError("Gemini bo'sh javob qaytardi.")
        return answer
    except Exception as exc:
        log.exception("Gemini text request failed: %s", exc)
        raise RuntimeError(f"Gemini API xatosi: {type(exc).__name__}: {exc}") from exc


async def gemini_audio_transcription(audio_bytes: bytes, mime_type: str) -> str:
    """Transcribe Telegram voice/audio using Gemini inline audio input."""
    try:
        response = await gemini_client.aio.models.generate_content(
            model=GEMINI_MODEL,
            contents=[
                types.Content(
                    role="user",
                    parts=[
                        types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                        types.Part(text="Ushbu audio xabarni matnga aynan ko'chir. Faqat transkripsiyani qaytar."),
                    ],
                )
            ],
            config=types.GenerateContentConfig(temperature=0.1, max_output_tokens=1200),
        )
        transcript = (response.text or "").strip()
        if not transcript:
            raise RuntimeError("Audio transkripsiyasi bo'sh qaytdi.")
        return transcript
    except Exception as exc:
        log.exception("Gemini audio request failed: %s", exc)
        raise RuntimeError(f"Ovozli xabarni Gemini qayta ishlay olmadi: {type(exc).__name__}: {exc}") from exc


def db_connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH)
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


def init_database() -> None:
    db_parent = Path(DATABASE_PATH).parent
    if str(db_parent) not in {"", "."}:
        db_parent.mkdir(parents=True, exist_ok=True)
    with db_connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS pharmacy_stock (
                pharmacy_id TEXT PRIMARY KEY,
                pharmacy_name TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('bor','yoq','unknown')),
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by INTEGER
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS pharmacy_cache (
                cache_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                fetched_at REAL NOT NULL,
                province TEXT NOT NULL DEFAULT ''
            )
        """)


def get_stock_status(pharmacy_id: str) -> str:
    with db_connect() as db:
        row = db.execute(
            "SELECT status FROM pharmacy_stock WHERE pharmacy_id=?", (pharmacy_id,)
        ).fetchone()
    return row[0] if row else "unknown"


def set_stock_status(pharmacy_id: str, name: str, status: str, admin_id: int) -> None:
    with db_connect() as db:
        db.execute("""
            INSERT INTO pharmacy_stock(pharmacy_id, pharmacy_name, status, updated_at, updated_by)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(pharmacy_id) DO UPDATE SET
                pharmacy_name=excluded.pharmacy_name,
                status=excluded.status,
                updated_at=CURRENT_TIMESTAMP,
                updated_by=excluded.updated_by
        """, (pharmacy_id, name, status, admin_id))


async def geocode_reverse(lat: float, lon: float) -> dict[str, Any]:
    """Reverse-geocode a user-consented GPS point, respecting public Nominatim limits."""
    global _NOMINATIM_LAST_REQUEST
    url = "https://nominatim.openstreetmap.org/reverse"
    params = {"lat": lat, "lon": lon, "format": "jsonv2", "addressdetails": 1, "zoom": 10}
    headers = {"User-Agent": "OstoewellAI-TelegramBot/3.1 (Telegram pharmacy finder)"}
    async with _NOMINATIM_LOCK:
        wait = 1.05 - (time.monotonic() - _NOMINATIM_LAST_REQUEST)
        if wait > 0:
            await asyncio.sleep(wait)
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=headers) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            result = response.json()
        _NOMINATIM_LAST_REQUEST = time.monotonic()
        return result


async def overpass_query(query: str) -> dict[str, Any]:
    'Query one public Overpass server, using one fallback only after failure.'
    headers = {
        "User-Agent": "OstoewellAI-TelegramBot/3.0 (Ostoewell pharmacy locator)",
        "Accept": "application/json",
    }
    endpoints = [OVERPASS_PRIMARY]
    if OVERPASS_FALLBACK and OVERPASS_FALLBACK != OVERPASS_PRIMARY:
        endpoints.append(OVERPASS_FALLBACK)
    last_error: Exception | None = None
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT + 75, headers=headers) as client:
        for index, endpoint in enumerate(endpoints):
            try:
                response = await client.post(endpoint, data={"data": query})
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("elements"), list):
                    raise ValueError("Overpass javobi noto'g'ri formatda")
                return payload
            except Exception as exc:
                last_error = exc
                log.warning("Overpass endpoint %s failed: %s", endpoint, exc)
                # Fallback is used only after the primary endpoint failed, never in parallel.
                if index == 0 and len(endpoints) > 1:
                    await asyncio.sleep(2)
    raise RuntimeError(f"OpenStreetMap Overpass vaqtincha ishlamadi: {last_error}")


def overpass_radius_query(lat: float, lon: float, radius_km: int = 30) -> str:
    radius_m = radius_km * 1000
    return f'''[out:json][timeout:90];
(
 nwr["amenity"="pharmacy"](around:{radius_m},{lat},{lon});
 nwr["healthcare"="pharmacy"](around:{radius_m},{lat},{lon});
 nwr["shop"="chemist"](around:{radius_m},{lat},{lon});
);
out center tags;'''


def overpass_province_query(province: str) -> str:
    # Keep the input safe for an Overpass regular-expression string.
    safe_name = province.replace('"', '').replace("\\", "").strip()
    safe_name = re.escape(safe_name)
    if not safe_name:
        raise ValueError("Viloyat nomi bo'sh")
    return f'''[out:json][timeout:180];
area["boundary"="administrative"]["admin_level"="4"]["name"~"{safe_name}",i]->.region;
(
 nwr["amenity"="pharmacy"](area.region);
 nwr["healthcare"="pharmacy"](area.region);
 nwr["shop"="chemist"](area.region);
);
out center tags;'''


def parse_pharmacies(data: dict[str, Any], user_lat: float, user_lon: float) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for element in data.get("elements", []):
        tags = element.get("tags") or {}
        if element.get("type") == "node":
            lat, lon = element.get("lat"), element.get("lon")
        else:
            center = element.get("center") or {}
            lat, lon = center.get("lat"), center.get("lon")
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            continue
        pharmacy_id = f"osm:{element.get('type')}:{element.get('id')}"
        name_candidates = [tags.get(k) for k in (
            "name", "name:uz", "name:ru", "name:en", "official_name", "alt_name", "brand", "operator"
        ) if tags.get(k)]
        name = clean_text(name_candidates[0] if name_candidates else "Nomi xaritada ko'rsatilmagan dorixona", 140)
        address_parts = [
            tags.get("addr:street"), tags.get("addr:housenumber"),
            tags.get("addr:suburb") or tags.get("addr:district"),
            tags.get("addr:city") or tags.get("addr:province") or tags.get("addr:state"),
        ]
        address = clean_text(", ".join(str(x) for x in address_parts if x), 220)
        phone = clean_text(tags.get("contact:phone") or tags.get("phone") or tags.get("contact:mobile"), 100)
        results.append({
            "id": pharmacy_id,
            "name": name,
            "address": address or "Manzil xarita bazasida ko'rsatilmagan",
            "phone": phone,
            "lat": lat,
            "lon": lon,
            "distance": distance_km(user_lat, user_lon, lat, lon),
            "website": clean_text(tags.get("contact:website") or tags.get("website"), 180),
            "opening_hours": clean_text(tags.get("opening_hours"), 120),
            "source": "OpenStreetMap",
        })
    return results


def deduplicate_pharmacies(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    'Deduplicate by OSM identity, then by close coordinates and similar names.'
    unique: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in sorted(items, key=lambda x: x.get("distance", 999999)):
        item_id = str(item.get("id", ""))
        if item_id and item_id in seen_ids:
            continue
        norm_name = normalize_product_text(item.get("name", ""))
        duplicate_index = None
        for i, old in enumerate(unique):
            gap = distance_km(item["lat"], item["lon"], old["lat"], old["lon"])
            old_name = normalize_product_text(old.get("name", ""))
            same_name = bool(norm_name and old_name and SequenceMatcher(None, norm_name, old_name).ratio() >= 0.78)
            if gap <= 0.06 or (gap <= 0.20 and same_name):
                duplicate_index = i
                break
        if duplicate_index is None:
            unique.append(item)
        else:
            old = unique[duplicate_index]
            completeness = lambda x: sum(bool(x.get(k)) for k in ("phone", "website", "opening_hours")) + len(x.get("address", "")) / 100
            if completeness(item) > completeness(old):
                item["distance"] = min(item["distance"], old["distance"])
                unique[duplicate_index] = item
        if item_id:
            seen_ids.add(item_id)
    return sorted(unique, key=lambda x: x.get("distance", 999999))


def pharmacy_cache_key(lat: float, lon: float) -> str:
    # Approx. 1.1 km grid; distance is recalculated from the current GPS on read.
    return f"{round(lat, 2):.2f}:{round(lon, 2):.2f}"


def read_pharmacy_cache(lat: float, lon: float, allow_stale: bool = False) -> tuple[list[dict[str, Any]], str, str] | None:
    key = pharmacy_cache_key(lat, lon)
    with db_connect() as db:
        row = db.execute("SELECT payload, fetched_at, province FROM pharmacy_cache WHERE cache_key=?", (key,)).fetchone()
    if not row:
        return None
    payload, fetched_at, province = row
    age = max(0, time.time() - float(fetched_at))
    is_stale = age > PHARMACY_CACHE_TTL_HOURS * 3600
    if is_stale and not allow_stale:
        return None
    try:
        items = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return None
    for item in items:
        item["distance"] = distance_km(lat, lon, float(item["lat"]), float(item["lon"]))
    freshness = "eskirgan zaxira-kesh" if is_stale else "keshlangan ma'lumot"
    return items, f"OpenStreetMap {freshness} ({province or 'viloyat aniqlanmagan'}); yoshi: {int(age // 3600)} soat", ""


def write_pharmacy_cache(lat: float, lon: float, items: list[dict[str, Any]], province: str) -> None:
    key = pharmacy_cache_key(lat, lon)
    # Persist provider data only; distance is recalculated for every new GPS point.
    serializable = []
    for item in items:
        copy_item = dict(item)
        copy_item.pop("distance", None)
        serializable.append(copy_item)
    with db_connect() as db:
        db.execute(
            "INSERT INTO pharmacy_cache(cache_key,payload,fetched_at,province) VALUES(?,?,?,?) "
            "ON CONFLICT(cache_key) DO UPDATE SET payload=excluded.payload,fetched_at=excluded.fetched_at,province=excluded.province",
            (key, json.dumps(serializable, ensure_ascii=False), time.time(), province),
        )


async def search_pharmacies(lat: float, lon: float) -> tuple[list[dict[str, Any]], str, str]:
    """Automatically refresh open map data; no admin action is needed.
    OSM is community-maintained, not a guaranteed national registry.
    Search 30-km radius and the GPS-detected province."""
    cached = read_pharmacy_cache(lat, lon)
    if cached:
        return cached
    stale_cache = read_pharmacy_cache(lat, lon, allow_stale=True)

    errors: list[str] = []
    all_items: list[dict[str, Any]] = []
    province = ""

    # Reverse geocoding is performed once per cache refresh, not
