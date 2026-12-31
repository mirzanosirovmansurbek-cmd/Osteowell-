"""Ostoewell AI Telegram bot. Separate from the existing Ostoewell Savdo bot."""
from __future__ import annotations

import asyncio
import csv
import html
import json
import logging
import math
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from google import genai
from google.genai import types
from telegram import KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("ostoewell_ai")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
OPERATOR_PHONE = os.getenv("OPERATOR_PHONE", "+998 93 471 57 57")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
UZMAPS_API_KEY = os.getenv("UZMAPS_API_KEY", "").strip()
DATABASE_PATH = os.getenv("DATABASE_PATH", "ostoewell_ai.sqlite3")
PHARMACY_CSV = os.getenv("PHARMACY_CSV", "pharmacies.csv")

OVERPASS_URLS = [
    x.strip()
    for x in os.getenv(
        "OVERPASS_URLS",
        "https://overpass-api.de/api/interpreter,"
        "https://overpass.kumi.systems/api/interpreter",
    ).split(",")
    if x.strip()
]

NOMINATIM_URL = "https://nominatim.openstreetmap.org"
UZMAPS_URL = "https://uzmaps.uz"
HTTP_TIMEOUT = 18.0
MAX_HISTORY = 12

MENU = ReplyKeyboardMarkup(
    [
        ["💊 Mahsulot", "🔎 Dorixona"],
        ["🤖 Maslahat", "⚖️ Taqqoslash"],
        ["🎙 Ovozli yordam", "📘 Yo‘riqnoma"],
        ["👤 Kabinet", "☎️ Operator"],
    ],
    resize_keyboard=True,
)

PRODUCT_FACTS = """
Mahsulot: WellNor Premium Quality Bone & Joint Support Formula
(Ostoewell taqdimotida shunday nomlangan).

Qadoq: 60 tabletka.
Mahsulot shisha idishda; qopqoq ostida plomba mavjud.

Bir tabletkadagi tarkib:
- Calcium citrate 500 mg
- Zinc citrate 15 mg
- Vitamin D3 600 IU (15 mcg)
- Vitamin K2 MK-7 45 mcg

Taqdimotdan tiklangan qo‘llash ko‘rsatmasi:
16 yoshdan boshlab kattalar ovqatdan keyin kuniga 1–2 tabletka.

Taqdimotda qayd etilgan ehtiyot choralari:
tarkibiy qismlarga allergiya, giperkalsemiya, buyrak yetishmovchiligi
va D vitaminini ortiqcha qabul qilish holatlarida ehtiyot bo‘lish/qo‘llamaslik.
Vitamin K2 warfarin bilan o‘zaro ta’sirlashishi mumkin.

Nojo‘ya ta’sirlarning to‘liq ro‘yxati hozirgi ma’lumotlarda mavjud emas.
Uni taxmin qilib yozma.

Mahsulotni dori sifatida tashxis yoki davolash kafolati bilan taqdim etma.
Tibbiy holat, homiladorlik/emizish, surunkali kasallik yoki dori qabul
qilish bo‘lsa shifokor/farmatsevt bilan maslahatni tavsiya qil.

Hech qachon “7 ta himoya plombasi” demagin.
To‘g‘ri ifoda: “qopqoq ostida plomba mavjud”.
Plastik idish bilan taqqoslab, asossiz sifat da’vosi qilma.
""".strip()

SYSTEM_PROMPT = f"""
Sen Ostoewell mahsuloti bo‘yicha o‘zbek tilida yordam beruvchi
axborot botisan.

Faqat quyidagi tasdiqlangan mahsulot faktlariga tayan:
{PRODUCT_FACTS}

Tibbiy tashxis qo‘yma, kasallikni davolaydi deb va’da berma,
doza yoki tarkibni o‘zgartirma.

Savol faktlardan tashqarida bo‘lsa, ma’lumot yetarli emasligini ayt.
Shoshilinch alomatlarda tez yordam/shifokorga murojaat qilishni ayt.

Javoblar sodda, aniq va ixcham bo‘lsin.
Mahsulot borligini dorixona qidiruvi tasdiqlamaguncha va’da qilma.
"""


# ============================================================
# MA'LUMOTLAR BAZASI
# ============================================================

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                consent INTEGER DEFAULT 0,
                created REAL,
                province TEXT DEFAULT ''
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                role TEXT,
                content TEXT,
                created REAL
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS confirmed_stock (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pharmacy_name TEXT,
                address TEXT,
                phone TEXT,
                lat REAL,
                lon REAL,
                product TEXT DEFAULT 'Ostoewell',
                status TEXT DEFAULT 'confirmed',
                checked_at TEXT,
                source TEXT
            )
        """)

        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_history_user
            ON history(user_id, id)
        """)

    load_confirmed_csv()


def load_confirmed_csv() -> None:
    path = Path(PHARMACY_CSV)

    if not path.exists():
        return

    try:
        with db() as c, path.open(
            "r", encoding="utf-8-sig", newline=""
        ) as f:
            reader = csv.DictReader(f)

            for r in reader:
                if (
                    not r.get("pharmacy_name")
                    or not r.get("lat")
                    or not r.get("lon")
                ):
                    continue

                c.execute(
                    """
                    INSERT INTO confirmed_stock(
                        pharmacy_name, address, phone, lat, lon,
                        product, status, checked_at, source
                    )
                    SELECT ?,?,?,?,?,?,?,?,?
                    WHERE NOT EXISTS (
                        SELECT 1 FROM confirmed_stock
                        WHERE pharmacy_name=? AND address=?
                    )
                    """,
                    (
                        r.get("pharmacy_name"),
                        r.get("address", ""),
                        r.get("phone", ""),
                        float(r["lat"]),
                        float(r["lon"]),
                        r.get("product", "Ostoewell"),
                        r.get("status", "confirmed"),
                        r.get("checked_at", ""),
                        r.get("source", "CSV"),
                        r.get("pharmacy_name"),
                        r.get("address", ""),
                    ),
                )

    except Exception:
        log.exception("pharmacies.csv faylini o‘qishda xato")


def user_consent(user_id: int) -> bool:
    with db() as c:
        row = c.execute(
            "SELECT consent FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()

        return bool(row and row["consent"])


def set_consent(user_id: int, value: bool) -> None:
    with db() as c:
        c.execute(
            """
            INSERT INTO users(user_id, consent, created)
            VALUES(?,?,?)
            ON CONFLICT(user_id)
            DO UPDATE SET consent=excluded.consent
            """,
            (user_id, int(value), time.time()),
        )

        if not value:
            c.execute(
                "DELETE FROM history WHERE user_id=?",
                (user_id,),
            )


def history_get(user_id: int) -> list[dict[str, str]]:
    if not user_consent(user_id):
        return []

    with db() as c:
        rows = c.execute(
            """
            SELECT role, content
            FROM history
            WHERE user_id=?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, MAX_HISTORY),
        ).fetchall()

    return [
        {"role": r["role"], "content": r["content"]}
        for r in reversed(rows)
    ]


def history_add(user_id: int, role: str, content: str) -> None:
    if not user_consent(user_id):
        return

    with db() as c:
        c.execute(
            """
            INSERT INTO history(user_id, role, content, created)
            VALUES(?,?,?,?)
            """,
            (user_id, role, content[:6000], time.time()),
        )


# ============================================================
# DORIXONA QIDIRUV MODULI
# ============================================================

def haversine_km(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
) -> float:
    r = 6371.0088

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

    return 2 * r * math.asin(math.sqrt(a))


async def http_get_json(
    url: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> dict:
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
    ) as client:
        response = await client.get(
            url,
            params=params,
            headers=headers,
        )
        response.raise_for_status()
        return response.json()


def looks_like_pharmacy(item: dict) -> bool:
    categories = item.get("categories", []) or []

    if isinstance(categories, list):
        category_text = " ".join(map(str, categories))
    else:
        category_text = str(categories)

    fields = [
        item.get("name", ""),
        item.get("name_alt", ""),
        category_text,
        item.get("map_category", ""),
    ]

    s = " ".join(map(str, fields)).lower()

    keys = (
        "pharmacy",
        "apteka",
        "аптек",
        "dorix",
        "dorih",
        "drugstore",
    )

    return any(k in s for k in keys)


def normalize_pharmacy(
    item: dict,
    distance: float,
    source: str,
) -> dict:
    phones = item.get("phones") or []

    if isinstance(phones, str):
        phone = phones
    elif phones:
        phone = str(phones[0])
    else:
        phone = ""

    return {
        "name": (
            item.get("name")
            or item.get("name_alt")
            or "Dorixona"
        ),
        "address": (
            item.get("address")
            or item.get("label")
            or "Manzil xaritada ko‘rsatilgan"
        ),
        "phone": phone,
        "lat": float(item["lat"]),
        "lon": float(item["lon"]),
        "distance": distance,
        "source": source,
    }


def dedupe(items: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()

    for x in sorted(
        items,
        key=lambda z: z.get("distance", 99999),
    ):
        key = (
            re.sub(
                r"[^a-zа-я0-9]",
                "",
                x["name"].lower(),
            )
            + f"_{round(x['lat'], 3)}_{round(x['lon'], 3)}"
        )

        if key not in seen:
            seen.add(key)
            out.append(x)

    return out


async def uzmaps_pharmacies(
    lat: float,
    lon: float,
    radius_km: float,
) -> list[dict]:
    """UzMaps v2 qidiruvi; natijalar radius bo‘yicha qayta tekshiriladi."""

    if not UZMAPS_API_KEY:
        return []

    headers = {
        "X-API-Key": UZMAPS_API_KEY,
    }

    queries = [
        "dorixona",
        "аптека",
        "pharmacy",
        "dorihona",
        "fgntrf",
    ]

    found: list[dict] = []

    for q in queries:
        try:
            data = await http_get_json(
                f"{UZMAPS_URL}/api/v2/search/businesses",
                {
                    "q": q,
                    "lat": lat,
                    "lon": lon,
                    "lang": "uz",
                    "limit": 50,
                },
                headers,
            )

            for item in data.get("results", []):
                ilat = item.get("lat")
                ilon = item.get("lon")

                if ilat is None or ilon is None:
                    continue

                dist = haversine_km(
                    lat,
                    lon,
                    float(ilat),
                    float(ilon),
                )

                if (
                    dist <= radius_km
                    and looks_like_pharmacy(item)
                ):
                    found.append(
                        normalize_pharmacy(
                            item,
                            dist,
                            "UzMaps",
                        )
                    )

        except Exception as e:
            log.warning("UzMaps q=%s: %s", q, e)

    return dedupe(found)


async def overpass_pharmacies(
    lat: float,
    lon: float,
    radius_km: float,
) -> list[dict]:
    radius_m = int(radius_km * 1000)

    query = f"""
    [out:json][timeout:25];
    (
      node(around:{radius_m},{lat},{lon})[amenity=pharmacy];
      way(around:{radius_m},{lat},{lon})[amenity=pharmacy];
      relation(around:{radius_m},{lat},{lon})[amenity=pharmacy];
      node(around:{radius_m},{lat},{lon})[healthcare=pharmacy];
      way(around:{radius_m},{lat},{lon})[healthcare=pharmacy];
    );
    out center tags;
    """

    for endpoint in OVERPASS_URLS:
        try:
            async with httpx.AsyncClient(timeout=35) as client:
                resp = await client.post(
                    endpoint,
                    data={"data": query},
                    headers={
                        "User-Agent": "OstoewellAI/1.0",
                    },
                )

                resp.raise_for_status()
                data = resp.json()

            results = []

            for el in data.get("elements", []):
                tags = el.get("tags", {})
                coords = el.get("center") or el

                if (
                    coords.get("lat") is None
                    or coords.get("lon") is None
                ):
                    continue

                d = haversine_km(
                    lat,
                    lon,
                    float(coords["lat"]),
                    float(coords["lon"]),
                )

                if d > radius_km:
                    continue

                results.append(
                    {
                        "name": (
                            tags.get("name")
                            or tags.get("name:ru")
                            or "Nomsiz dorixona"
                        ),
                        "address": ", ".join(
                            x
                            for x in [
                                tags.get("addr:street"),
                                tags.get("addr:housenumber"),
                                tags.get("addr:city"),
                            ]
                            if x
                        ) or "Manzil to‘liq kiritilmagan",
                        "phone": (
                            tags.get("phone")
                            or tags.get("contact:phone")
                            or ""
                        ),
                        "lat": float(coords["lat"]),
                        "lon": float(coords["lon"]),
                        "distance": d,
                        "source": "OpenStreetMap",
                    }
                )

            return dedupe(results)

        except Exception as e:
            log.warning(
                "Overpass endpoint failed %s: %s",
                endpoint,
                e,
            )

    return []


async def detect_province(
    lat: float,
    lon: float,
) -> tuple[str, str]:
    """Viloyat nomi va OSM area ID ni aniqlash."""

    try:
        data = await http_get_json(
            f"{NOMINATIM_URL}/reverse",
            {
                "lat": lat,
                "lon": lon,
                "format": "jsonv2",
                "zoom": 5,
                "addressdetails": 1,
            },
            {
                "User-Agent": "OstoewellAI/1.0 (pharmacy locator)",
            },
        )

        addr = data.get("address", {})

        province = (
            addr.get("state")
            or addr.get("province")
            or addr.get("region")
            or ""
        )

        if province:
            search = await http_get_json(
                f"{NOMINATIM_URL}/search",
                {
                    "q": f"{province}, Uzbekistan",
                    "format": "jsonv2",
                    "limit": 5,
                    "addressdetails": 1,
                },
                {
                    "User-Agent": "OstoewellAI/1.0 (pharmacy locator)",
                },
            )

            for item in search:
                if (
                    item.get("osm_type") == "relation"
                    and item.get("osm_id")
                ):
                    area_id = 3600000000 + int(item["osm_id"])
                    return province, str(area_id)

        return province or "Aniqlanmadi", ""

    except Exception as e:
        log.warning(
            "Viloyatni aniqlash xatosi: %s",
            e,
        )
        return "Aniqlanmadi", ""


async def overpass_province(
    lat: float,
    lon: float,
) -> tuple[list[dict], str]:
    province, area_id = await detect_province(lat, lon)

    if not area_id:
        return [], province

    query = f"""
    [out:json][timeout:60];
    area({area_id})->.searchArea;
    (
      node(area.searchArea)[amenity=pharmacy];
      way(area.searchArea)[amenity=pharmacy];
      relation(area.searchArea)[amenity=pharmacy];
      node(area.searchArea)[healthcare=pharmacy];
      way(area.searchArea)[healthcare=pharmacy];
    );
    out center tags;
    """

    for endpoint in OVERPASS_URLS:
        try:
            async with httpx.AsyncClient(timeout=70) as client:
                resp = await client.post(
                    endpoint,
                    data={"data": query},
                    headers={
                        "User-Agent": "OstoewellAI/1.0",
                    },
                )

                resp.raise_for_status()
                data = resp.json()

            results = []

            for el in data.get("elements", []):
                tags = el.get("tags", {})
                p = el.get("center") or el

                if (
                    p.get("lat") is None
                    or p.get("lon") is None
                ):
                    continue

                d = haversine_km(
                    lat,
                    lon,
                    float(p["lat"]),
                    float(p["lon"]),
                )

                results.append(
                    {
                        "name": (
                            tags.get("name")
                            or tags.get("name:ru")
                            or "Nomsiz dorixona"
                        ),
                        "address": ", ".join(
                            x
                            for x in [
                                tags.get("addr:street"),
                                tags.get("addr:housenumber"),
                                tags.get("addr:city"),
                            ]
                            if x
                        ) or province,
                        "phone": (
                            tags.get("phone")
                            or tags.get("contact:phone")
                            or ""
                        ),
                        "lat": float(p["lat"]),
                        "lon": float(p["lon"]),
                        "distance": d,
                        "source": "OpenStreetMap",
                    }
                )

            return dedupe(results), province

        except Exception as e:
            log.warning(
                "Viloyat Overpass xatosi: %s",
                e,
            )

    return [], province


async def search_pharmacies(    lat: float,
    lon: float,
) -> tuple[list[dict], str]:
    """
    10 km -> 30 km -> viloyat bo‘yicha qidiruv.
    UzMaps va OpenStreetMap manbalaridan foydalanadi.
    """
    for radius in (10, 30):
        a, b = await asyncio.gather(
            uzmaps_pharmacies(lat, lon, radius),
            overpass_pharmacies(lat, lon, radius),
        )

        combined = dedupe(a + b)

        if combined:
            return (
                sorted(combined, key=lambda x: x["distance"]),
                f"{radius} km radius",
            )

    local, province = await overpass_province(lat, lon)

    return (
        sorted(local, key=lambda x: x["distance"]),
        f"{province} viloyati bo‘yicha" if local else province,
    )


async def send_pharmacy_results(
    update: Update,
    lat: float,
    lon: float,
) -> None:
    msg = update.effective_message

    await msg.reply_text(
        "🔎 Dorixonalarni qidiryapman. Biroz kuting..."
    )

    places, scope = await search_pharmacies(lat, lon)
    confirmed = confirmed_stock_near(lat, lon)

    if not places:
        await msg.reply_text(
            "Hozircha xarita manbalaridan dorixona topilmadi. "
            "Keyinroq qayta urinib ko‘ring yoki operatorga murojaat qiling: "
            + OPERATOR_PHONE
        )
        return

    lines = [
        f"📍 Qidiruv: {scope}",
        f"Topilgan dorixonalar: {len(places)} ta",
        "",
    ]

    for i, p in enumerate(places[:15], 1):
        lines.append(f"{i}. <b>{html.escape(p['name'])}</b>")
        lines.append(
            f"📏 {p['distance']:.1f} km | "
            f"{html.escape(p['address'])}"
        )

        if p.get("phone"):
            lines.append(f"☎️ {html.escape(p['phone'])}")

        lines.append(
            f"<a href=\"{maps_link(p['lat'], p['lon'])}\">"
            "Xaritada ochish</a>"
        )
        lines.append(
            f"<i>Manba: {html.escape(p['source'])}. "
            "Ostoewell mavjudligi tasdiqlanmagan.</i>"
        )
        lines.append("")

    confirmed_near = [
        x for x in confirmed if x["distance"] <= 30
    ]

    lines.append(
        "💊 <b>Ostoewell mavjudligi tasdiqlangan dorixonalar:</b>"
    )

    if confirmed_near:
        for p in confirmed_near[:10]:
            lines.append(
                f"• {html.escape(p['name'])} — "
                f"{p['distance']:.1f} km"
            )
            lines.append(html.escape(p["address"] or ""))

            if p.get("phone"):
                lines.append(f"☎️ {html.escape(p['phone'])}")

            if p.get("checked_at"):
                lines.append(
                    f"Tekshirilgan sana: {html.escape(p['checked_at'])}"
                )
    else:
        lines.append(
            "Hozircha yaqin atrofda mahsulot borligi tasdiqlangan "
            "dorixona topilmadi."
        )

    await msg.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


# ============================================================
# GEMINI AI
# ============================================================

async def gemini_text(user_id: int, prompt: str) -> str:
    if not GEMINI_API_KEY:
        return "Gemini API kaliti sozlanmagan."

    client = genai.Client(api_key=GEMINI_API_KEY)
    contents = []

    for item in history_get(user_id):
        contents.append(
            types.Content(
                role="user" if item["role"] == "user" else "model",
                parts=[types.Part.from_text(text=item["content"])],
            )
        )

    contents.append(
        types.Content(
            role="user",
            parts=[types.Part.from_text(text=prompt)],
        )
    )

    try:
        response = await asyncio.to_thread(
            client.models.generate_content,
            model=GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.35,
                max_output_tokens=900,
            ),
        )

        answer = (response.text or "Javob tayyorlab bo‘lmadi.").strip()

        history_add(user_id, "user", prompt)
        history_add(user_id, "model", answer)

        return answer

    except Exception:
        log.exception("Gemini API xatosi")
        return "AI xizmatida xatolik yuz berdi. Keyinroq urinib ko‘ring."


# ============================================================
# TELEGRAM BUYRUQLARI
# ============================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "Assalomu alaykum! Ostoewell AI yordamchisiga xush kelibsiz.\n\n"
        "Mahsulot haqida ma’lumot olish, savol berish va "
        "yaqin dorixonalarni qidirish mumkin.\n"
        "GPS faqat sizning roziligingiz bilan olinadi.",
        reply_markup=MENU,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "Menyudan kerakli bo‘limni tanlang.\n"
        "/memory_on — suhbat xotirasini yoqish\n"
        "/memory_off — xotirani o‘chirish\n"
        "/forget — suhbat tarixini tozalash\n"
        "/location_help — dorixona qidiruvi\n"
        f"Operator: {OPERATOR_PHONE}",
        reply_markup=MENU,
    )


async def memory_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    set_consent(update.effective_user.id, True)
    await update.effective_message.reply_text(
        "Suhbat xotirasi yoqildi. /memory_off bilan o‘chirishingiz mumkin."
    )


async def memory_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    set_consent(update.effective_user.id, False)
    await update.effective_message.reply_text(
        "Suhbat xotirasi o‘chirildi va saqlangan tarix tozalandi."
    )


async def forget(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with db() as c:
        c.execute(
            "DELETE FROM history WHERE user_id=?",
            (update.effective_user.id,),
        )
    await update.effective_message.reply_text(
        "Suhbat tarixingiz tozalandi."
    )


async def location_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = ReplyKeyboardMarkup(
        [
            [
                KeyboardButton(
                    "📍 Joylashuvimni yuborish",
                    request_location=True,
                )
            ],
            ["Bekor qilish"],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )

    await update.effective_message.reply_text(
        "Dorixona qidirish uchun joylashuvingizni yuboring. "
        "Bu faqat tugmani bosganingizda amalga oshadi.",
        reply_markup=keyboard,
    )


async def product_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(PRODUCT_FACTS, reply_markup=MENU)


async def operator(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        f"☎️ Operator: {OPERATOR_PHONE}",
        reply_markup=MENU,
    )


async def cabinet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    enabled = user_consent(update.effective_user.id)
    status = "yoqilgan" if enabled else "o‘chirilgan"

    await update.effective_message.reply_text(
        f"👤 Kabinet\nSuhbat xotirasi: {status}\n"
        "/memory_on yoki /memory_off",
        reply_markup=MENU,
    )


async def instructions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "📘 Taqdimotdagi ko‘rsatma: 16 yoshdan boshlab "
        "ovqatdan keyin kuniga 1–2 tabletka. "
        "Bu shaxsiy tibbiy tavsiya emas. "
        "Warfarin qabul qilayotganlar K2 sababli shifokor bilan "
        "maslahatlashishi kerak.",
        reply_markup=MENU,
    )


# ============================================================
# XABARLARNI QAYTA ISHLASH
# ============================================================

async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    loc = update.effective_message.location

    if not loc:
        return

    await send_pharmacy_results(
        update,
        loc.latitude,
        loc.longitude,
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.effective_message.text or "").strip()

    if text == "Bekor qilish":
        await update.effective_message.reply_text(
            "Bekor qilindi.",
            reply_markup=MENU,
        )
    elif text == "🔎 Dorixona":
        await location_help(update, context)
    elif text == "💊 Mahsulot":
        await product_info(update, context)
    elif text == "☎️ Operator":
        await operator(update, context)
    elif text == "👤 Kabinet":
        await cabinet(update, context)
    elif text == "📘 Yo‘riqnoma":
        await instructions(update, context)
    elif text == "🎙 Ovozli yordam":
        await update.effective_message.reply_text(
            "Ovozli xabar yuboring."
        )
    elif text in ("🤖 Maslahat", "⚖️ Taqqoslash"):
        await update.effective_message.reply_text(
            "Savolingizni yozing."
        )
    else:
        await update.effective_chat.send_action(ChatAction.TYPING)
        answer = await gemini_text(update.effective_user.id, text)
        await update.effective_message.reply_text(answer, reply_markup=MENU)


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not GEMINI_API_KEY:
        await update.effective_message.reply_text(
            "Ovozli AI xizmati sozlanmagan."
        )
        return

    try:
        voice = update.effective_message.voice
        tg_file = await context.bot.get_file(voice.file_id)
        audio = await tg_file.download_as_bytearray()

        client = genai.Client(api_key=GEMINI_API_KEY)

        result = await asyncio.to_thread(
            client.models.generate_content,
            model=GEMINI_MODEL,
            contents=[
                types.Content(
                    role="user",
                    parts=[
                        types.Part.from_text(
                            text="Audio xabarni matnga ko‘chir."
                        ),
                        types.Part.from_bytes(
                            data=bytes(audio),
                            mime_type="audio/ogg",
                        ),
                    ],
                )
            ],
        )

        transcript = (result.text or "").strip()

        if not transcript:
            await update.effective_message.reply_text(
                "Ovozdan matn ajratilmadi."
            )
            return

        await update.effective_message.reply_text(
            "📝 " + transcript
        )

        answer = await gemini_text(
            update.effective_user.id,
            transcript,
        )

        await update.effective_message.reply_text(answer)

    except Exception:
        log.exception("Ovozli xabar xatosi")
        await update.effective_message.reply_text(
            "Ovozli xabarni qayta ishlashda xatolik yuz berdi."
        )


# ============================================================
# ADMIN BUYRUG‘I
# ============================================================

async def admin_add_stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_ID or update.effective_user.id != ADMIN_ID:
        await update.effective_message.reply_text(
            "Bu buyruq faqat administrator uchun."
        )
        return

    raw = " ".join(context.args)
    parts = [x.strip() for x in raw.split("|")]

    if len(parts) < 5:
        await update.effective_message.reply_text(
            "/addstock nom|manzil|telefon|latitude|longitude|sana|manba"
        )
        return

    try:
        with db() as c:
            c.execute(
                """
                INSERT INTO confirmed_stock(
                    pharmacy_name, address, phone, lat, lon,
                    status, checked_at, source
                )
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    parts[0],
                    parts[1],
                    parts[2],
                    float(parts[3]),
                    float(parts[4]),
                    "confirmed",
                    parts[5] if len(parts) > 5 else time.strftime("%Y-%m-%d"),
                    parts[6] if len(parts) > 6 else "Admin tasdig‘i",
                ),
            )

        await update.effective_message.reply_text(
            "Tasdiqlangan dorixona qo‘shildi."
        )

    except Exception as e:
        await update.effective_message.reply_text(
            "Xato: " + str(e)
        )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Telegram handler xatosi", exc_info=context.error)


# ============================================================
# ISHGA TUSHIRISH
# ============================================================

def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN kiritilmagan.")

    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("memory_on", memory_on))
    app.add_handler(CommandHandler("memory_off", memory_off))
    app.add_handler(CommandHandler("forget", forget))
    app.add_handler(CommandHandler("location_help", location_help))
    app.add_handler(CommandHandler("addstock", admin_add_stock))

    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    app.add_error_handler(error_handler)

    log.info("Ostoewell AI bot ishga tushmoqda.")

    app.run_polling(
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
