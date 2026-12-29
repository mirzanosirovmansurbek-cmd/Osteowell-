import os
import re
import csv
import io
import json
import math
import html
import asyncio
import logging
import sqlite3
import unicodedata
from pathlib import Path
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
from telegram import (
    Update, KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    ContextTypes, filters
)

# =============== SOZLAMALAR ===============

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DB_FILE = Path(os.getenv("DB_FILE", "data/pharmacies.db"))

MAX_RESULTS = max(1, min(int(os.getenv("MAX_RESULTS", "10")), 20))
SYNC_HOURS = max(24, int(os.getenv("SYNC_HOURS", "24")))

USER_AGENT = os.getenv(
    "USER_AGENT",
    "OstoewellAIPharmacyFinder/3.0"
)

OVERPASS_URLS = [
    x.strip() for x in os.getenv(
        "OVERPASS_URLS",
        "https://overpass-api.de/api/interpreter,"
        "https://overpass.kumi.systems/api/interpreter"
    ).split(",") if x.strip()
]

NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL", "gemini-2.5-flash"
)

TIMEZONE = ZoneInfo("Asia/Tashkent")
MEMORY_TURNS = 12

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("ostoewell-ai")


# =============== MA'LUMOTLAR BAZASI ===============

def db_connect():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_FILE, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db_connect() as con:

        con.execute("""
        CREATE TABLE IF NOT EXISTS pharmacies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            source_id TEXT,
            name TEXT NOT NULL,
            address TEXT DEFAULT '',
            region TEXT DEFAULT '',
            district TEXT DEFAULT '',
            lat REAL,
            lon REAL,
            phone TEXT DEFAULT '',
            opening_hours TEXT DEFAULT '',
            website TEXT DEFAULT '',
            license TEXT DEFAULT '',
            updated_at TEXT NOT NULL,
            UNIQUE(source, source_id)
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            medicine TEXT NOT NULL,
            time_hm TEXT NOT NULL,
            days TEXT DEFAULT '0,1,2,3,4,5,6',
            active INTEGER DEFAULT 1
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS sync_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT,
            count INTEGER,
            status TEXT,
            details TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)

        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_ph_coords "
            "ON pharmacies(lat,lon)"
        )

        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_ph_region "
            "ON pharmacies(region)"
        )

        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory "
            "ON conversations(user_id,id)"
        )


# =============== YORDAMCHI FUNKSIYALAR ===============

def clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def norm(value):
    value = unicodedata.normalize(
        "NFKD", clean(value).casefold()
    )
    return "".join(
        c for c in value
        if not unicodedata.combining(c)
    )


def normalize_region(value):
    value = norm(value)

    for suffix in (
        " viloyati", " region", " province",
        " oblast", " viloyat"
    ):
        value = value.replace(suffix, "")

    return value.strip()


def haversine(lat1, lon1, lat2, lon2):
    radius = 6371.0088

    p1 = math.radians(lat1)
    p2 = math.radians(lat2)

    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)

    a = (
        math.sin(dp / 2) ** 2
        + math.cos(p1) * math.cos(p2)
        * math.sin(dl / 2) ** 2
    )

    return 2 * radius * math.asin(
        math.sqrt(min(1, a))
    )


def build_address(tags):
    full = clean(tags.get("addr:full"))

    if full:
        return full

    parts = [
        tags.get("addr:street"),
        tags.get("addr:housenumber"),
        tags.get("addr:place"),
        tags.get("addr:suburb"),
        tags.get("addr:city")
        or tags.get("addr:town")
        or tags.get("addr:village")
    ]

    return ", ".join(
        clean(x) for x in parts if clean(x)
    )


# =============== DORIXONANI BAZAGA YOZISH ===============

def upsert_pharmacy(p):
    name = clean(p.get("name")) or "Nomi ko‘rsatilmagan dorixona"
    source = clean(p.get("source")) or "unknown"
    source_id = clean(p.get("source_id")) or None

    lat = p.get("lat")
    lon = p.get("lon")

    now = datetime.now(timezone.utc).isoformat()

    fields = (
        name,
        clean(p.get("address")),
        clean(p.get("region")),
        clean(p.get("district")),
        lat,
        lon,
        clean(p.get("phone")),
        clean(p.get("opening_hours")),
        clean(p.get("website")),
        clean(p.get("license")),
        now
    )

    with db_connect() as con:

        if source_id:
            cur = con.execute("""
            UPDATE pharmacies SET
                name=?,
                address=CASE WHEN ?<>'' THEN ? ELSE address END,
                region=CASE WHEN ?<>'' THEN ? ELSE region END,
                district=CASE WHEN ?<>'' THEN ? ELSE district END,
                lat=COALESCE(?,lat),
                lon=COALESCE(?,lon),
                phone=CASE WHEN ?<>'' THEN ? ELSE phone END,
                opening_hours=CASE WHEN ?<>'' THEN ? ELSE opening_hours END,
                website=CASE WHEN ?<>'' THEN ? ELSE website END,
                license=CASE WHEN ?<>'' THEN ? ELSE license END,
                updated_at=?
            WHERE source=? AND source_id=?
            """, (
                name,
                fields[1], fields[1],
                fields[2], fields[2],
                fields[3], fields[3],
                lat, lon,
                fields[6], fields[6],
                fields[7], fields[7],
                fields[8], fields[8],
                fields[9], fields[9],
                now, source, source_id
            ))

            if cur.rowcount:
                return

        con.execute("""
        INSERT INTO pharmacies (
            source, source_id, name, address,
            region, district, lat, lon, phone,
            opening_hours, website, license, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (source, source_id, *fields))


def log_sync(source, count, status, details=""):
    with db_connect() as con:
        con.execute("""
        INSERT INTO sync_log(source,count,status,details)
        VALUES(?,?,?,?)
        """, (
            source,
            count,
            status,
            clean(details)[:1500]
        ))# =============== BEPUL DORIXONA MANBASI ===============

async def sync_overpass():

    query = """[out:json][timeout:240];
    area["ISO3166-1"="UZ"][admin_level=2]->.uz;
    (nwr["amenity"="pharmacy"](area.uz);
     nwr["healthcare"="pharmacy"](area.uz););
    out center tags;"""

    errors = []

    timeout = httpx.Timeout(
        connect=20,
        read=260,
        write=30,
        pool=20
    )

    async with httpx.AsyncClient(
        timeout=timeout,
        headers={"User-Agent": USER_AGENT}
    ) as client:

        for endpoint in OVERPASS_URLS:
            try:
                response = await client.post(
                    endpoint,
                    data={"data": query}
                )

                response.raise_for_status()

                elements = response.json().get("elements", [])
                imported = 0

                for el in elements:
                    tags = el.get("tags") or {}
                    center = el.get("center") or {}

                    lat = el.get("lat", center.get("lat"))
                    lon = el.get("lon", center.get("lon"))

                    if lat is None or lon is None:
                        continue

                    name = (
                        tags.get("name")
                        or tags.get("name:uz")
                        or tags.get("brand")
                        or tags.get("operator")
                    )

                    upsert_pharmacy({
                        "source": "osm",
                        "source_id": f"{el.get('type')}:{el.get('id')}",
                        "name": name or "Nomi ko‘rsatilmagan dorixona",
                        "address": build_address(tags),
                        "region": (
                            tags.get("addr:state")
                            or tags.get("addr:province")
                            or tags.get("addr:region")
                            or ""
                        ),
                        "district": (
                            tags.get("addr:district")
                            or tags.get("addr:county")
                            or ""
                        ),
                        "lat": float(lat),
                        "lon": float(lon),
                        "phone": (
                            tags.get("contact:phone")
                            or tags.get("phone")
                            or ""
                        ),
                        "opening_hours": tags.get("opening_hours") or "",
                        "website": (
                            tags.get("contact:website")
                            or tags.get("website")
                            or ""
                        )
                    })

                    imported += 1

                log_sync(
                    "OpenStreetMap Overpass",
                    imported,
                    "ok",
                    endpoint
                )

                return imported

            except Exception as exc:
                errors.append(f"{endpoint}: {exc}")
                log.warning("Overpass xatosi: %s", exc)
                await asyncio.sleep(3)

    log_sync(
        "OpenStreetMap Overpass",
        0,
        "error",
        " | ".join(errors)
    )

    raise RuntimeError(
        "Bepul OSM serverlari vaqtincha javob bermadi."
    )


# =============== GPS HUDUDINI ANIQLASH ===============

async def reverse_location(lat, lon):

    try:
        async with httpx.AsyncClient(
            timeout=20,
            headers={"User-Agent": USER_AGENT}
        ) as client:

            response = await client.get(
                NOMINATIM_URL,
                params={
                    "format": "jsonv2",
                    "lat": lat,
                    "lon": lon,
                    "zoom": 10,
                    "addressdetails": 1,
                    "accept-language": "uz,ru,en"
                }
            )

            response.raise_for_status()

            address = response.json().get("address", {})

            region = (
                address.get("state")
                or address.get("province")
                or address.get("region")
                or ""
            )

            district = (
                address.get("county")
                or address.get("city_district")
                or address.get("district")
                or address.get("city")
                or ""
            )

            return clean(region), clean(district)

    except Exception as exc:
        log.warning("GPS hududini aniqlash xatosi: %s", exc)
        return "", ""


# =============== STATISTIKA ===============

def get_stats():

    with db_connect() as con:

        total = con.execute(
            "SELECT COUNT(*) FROM pharmacies"
        ).fetchone()[0]

        mapped = con.execute(
            "SELECT COUNT(*) FROM pharmacies "
            "WHERE lat IS NOT NULL AND lon IS NOT NULL"
        ).fetchone()[0]

        osm = con.execute(
            "SELECT COUNT(*) FROM pharmacies WHERE source='osm'"
        ).fetchone()[0]

        licensed = con.execute(
            "SELECT COUNT(*) FROM pharmacies WHERE license<>''"
        ).fetchone()[0]

        regions = con.execute(
            "SELECT COUNT(DISTINCT region) FROM pharmacies "
            "WHERE region<>''"
        ).fetchone()[0]

        users = con.execute(
            "SELECT COUNT(DISTINCT user_id) FROM conversations"
        ).fetchone()[0]

        reminders = con.execute(
            "SELECT COUNT(*) FROM reminders WHERE active=1"
        ).fetchone()[0]

    return (
        total, mapped, osm,
        licensed, regions, users, reminders
    )


def is_admin(update):
    return bool(
        ADMIN_ID
        and update.effective_user
        and update.effective_user.id == ADMIN_ID
    )


# =============== ASOSIY MENYU ===============

def main_keyboard():

    return ReplyKeyboardMarkup(
        [
            ["📍 Yaqin dorixonalar", "💊 Ostoewell haqida"],
            ["⏰ Dori eslatmasi", "🤖 AI yordamchi"],
            ["👨‍⚕️ Mutaxassis bilan aloqa", "ℹ️ Yordam"]
        ],
        resize_keyboard=True
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "Assalomu alaykum! Ostoewell AI botiga xush kelibsiz.\n\n"
        "Men dorixona qidirish, Ostoewell haqida ma’lumot berish, "
        "dori eslatmalarini sozlash va savollaringizga yordam beraman.\n\n"
        "Kerakli bo‘limni menyudan tanlang.",
        reply_markup=main_keyboard()
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "📌 Botdan foydalanish:\n"
        "/start — asosiy menyu\n"
        "/help — yordam\n"
        "/stats — baza statistikasi (admin)\n"
        "/yangilash — dorixonalar bazasini yangilash (admin)\n"
        "/eslatma — dori eslatmasi qo‘shish\n"
        "/eslatmalar — eslatmalaringiz ro‘yxati\n"
        "/xotira — suhbat xotirasi\n\n"
        "Dorixona qidirish uchun GPS joylashuvingizni yuboring."
    )


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not is_admin(update):
        await update.message.reply_text(
            "Bu buyruq faqat administrator uchun."
        )
        return

    total, mapped, osm, licensed, regions, users, reminders = get_stats()

    await update.message.reply_text(
        f"📊 Bot statistikasi\n"
        f"Dorixonalar: {total}\n"
        f"GPS koordinatali: {mapped}\n"
        f"OpenStreetMap: {osm}\n"
        f"Litsenziya raqamli: {licensed}\n"
        f"Hududlari bor: {regions}\n"
        f"Foydalanuvchilar: {users}\n"
        f"Faol eslatmalar: {reminders}"
    )


async def admin_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):

    if not is_admin(update):
        await update.message.reply_text(
            "Bu buyruq faqat administrator uchun."
        )
        return

    await update.message.reply_text(
        "🔄 Bepul OpenStreetMap bazasi yangilanmoqda. "
        "Bu biroz vaqt olishi mumkin."
    )

    try:
        count = await sync_overpass()
        total = get_stats()[0]

        await update.message.reply_text(
            f"✅ Yangilash tugadi.\n"
            f"Manbadan olingan yozuvlar: {count}\n"
            f"Bazadagi jami dorixonalar: {total}"
        )

    except Exception as exc:
        await update.message.reply_text(
            f"⚠️ Yangilash amalga oshmadi: {clean(exc)[:400]}"
        )# =============== DORIXONA QIDIRISH ===============

async def request_location(update, context):

    keyboard = [
        [
            KeyboardButton(
                "📍 Joylashuvimni yuborish",
                request_location=True
            )
        ],
        ["⬅️ Asosiy menyu"]
    ]

    await update.message.reply_text(
        "Yaqin dorixonalarni qidirish uchun GPS joylashuvingizni yuboring.\n"
        "Joylashuv faqat siz yuborganingizdan keyin olinadi.",
        reply_markup=ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True,
            one_time_keyboard=True
        )
    )


def safe(value):
    return html.escape(clean(value), quote=True)


def format_pharmacy(row, distance=None):

    parts = [
        f"💊 <b>{safe(row['name'])}</b>"
    ]

    if clean(row["address"]):
        parts.append(
            f"📍 {safe(row['address'])}"
        )

    area = ", ".join(
        x for x in [
            clean(row["district"]),
            clean(row["region"])
        ] if x
    )

    if area:
        parts.append(f"🗺 {safe(area)}")

    if distance is not None:
        parts.append(f"📏 {distance:.1f} km")

    if clean(row["phone"]):
        parts.append(
            f"☎️ {safe(row['phone'])}"
        )

    if clean(row["opening_hours"]):
        parts.append(
            f"🕒 {safe(row['opening_hours'])}"
        )

    if row["lat"] is not None and row["lon"] is not None:
        parts.append(
            f"🧭 <a href=\"https://www.google.com/maps?q="
            f"{row['lat']},{row['lon']}\">Xaritada ko‘rish</a>"
        )

    return "\n".join(parts)


async def send_long_results(message, heading, blocks):

    current = heading

    for block in blocks:

        addition = "\n\n" + block

        if len(current) + len(addition) > 3800:
            await message.reply_text(
                current,
                parse_mode="HTML",
                disable_web_page_preview=True
            )
            current = ""

        current += addition if current else block

    if current:
        await message.reply_text(
            current,
            parse_mode="HTML",
            disable_web_page_preview=True
        )


async def handle_location(update, context):

    loc = update.message.location

    if not loc:
        return

    await update.message.reply_text(
        "📡 GPS bo‘yicha dorixonalarni qidiryapman..."
    )

    region, district = await reverse_location(
        loc.latitude,
        loc.longitude
    )

    with db_connect() as con:

        rows = con.execute(
            "SELECT * FROM pharmacies "
            "WHERE lat IS NOT NULL AND lon IS NOT NULL"
        ).fetchall()

        all_rows = con.execute(
            "SELECT * FROM pharmacies"
        ).fetchall()

    distances = [
        (
            haversine(
                loc.latitude,
                loc.longitude,
                float(r["lat"]),
                float(r["lon"])
            ),
            r
        )
        for r in rows
    ]

    distances.sort(key=lambda x: x[0])

    within10 = [
        (d, r) for d, r in distances
        if d <= 10
    ]

    within30 = [
        (d, r) for d, r in distances
        if d <= 30
    ]

    if within10:

        chosen = within10[:MAX_RESULTS]

        heading = (
            "📍 10 km ichidagi eng yaqin dorixonalar:"
        )

    elif within30:

        chosen = within30[:MAX_RESULTS]

        heading = (
            "🔎 10 km ichida topilmadi. "
            "30 km ichidagi dorixonalar:"
        )

    else:

        gps_region = normalize_region(region)
        regional = []

        if gps_region:

            for r in all_rows:

                db_region = normalize_region(
                    r["region"]
                )

                if db_region and (
                    gps_region in db_region
                    or db_region in gps_region
                ):
                    regional.append(r)

        if not regional:

            await update.message.reply_text(
                "30 km ichida dorixona topilmadi.\n"
                "GPS hududini aniqlash yoki shu viloyat uchun "
                "bazada ma’lumot topilmadi.\n"
                "Bepul ochiq manbalar barcha dorixonalarni "
                "qamrab olmasligi mumkin.",
                reply_markup=main_keyboard()
            )
            return

        regional.sort(
            key=lambda r: (
                clean(r["district"]).casefold(),
                clean(r["name"]).casefold()
            )
        )

        await send_long_results(
            update.message,
            f"🌐 30 km ichida topilmadi. "
            f"GPS hududi: {safe(region or 'aniqlanmadi')}.\n"
            "Viloyat bo‘yicha bazadagi dorixonalar:",
            [
                format_pharmacy(r)
                for r in regional[:MAX_RESULTS * 5]
            ]
        )

        return

    await send_long_results(
        update.message,
        heading,
        [
            format_pharmacy(r, d)
            for d, r in chosen
        ]
    )


# =============== SUHBAT XOTIRASI ===============

def save_turn(user_id, role, content):

    content = clean(content)[:4000]

    if not content:
        return

    with db_connect() as con:

        con.execute(
            """
            INSERT INTO conversations(user_id,role,content)
            VALUES(?,?,?)
            """,
            (user_id, role, content)
        )

        con.execute(
            """
            DELETE FROM conversations
            WHERE user_id=?
            AND id NOT IN (
                SELECT id FROM conversations
                WHERE user_id=?
                ORDER BY id DESC
                LIMIT ?
            )
            """,
            (
                user_id,
                user_id,
                MEMORY_TURNS * 2
            )
        )


def get_history(user_id):

    with db_connect() as con:

        rows = con.execute(
            """
            SELECT role,content
            FROM conversations
            WHERE user_id=?
            ORDER BY id DESC
            LIMIT ?
            """,
            (
                user_id,
                MEMORY_TURNS * 2
            )
        ).fetchall()

    return list(reversed(rows))


# =============== SUN'IY INTELLEKT ===============

async def ask_gemini(user_id, question):

    if not GEMINI_API_KEY:
        return None

    history = get_history(user_id)

    contents = []

    for row in history:

        role = (
            "model"
            if row["role"] == "assistant"
            else "user"
        )

        contents.append({
            "role": role,
            "parts": [
                {"text": row["content"]}
            ]
        })

    if (
        not contents
        or contents[-1]["parts"][0]["text"] != question
    ):
        contents.append({
            "role": "user",
            "parts": [{"text": question}]
        })

    system = """
    Siz Ostoewell AI yordamchisiz.

    O'zbek tilida sodda, muloyim va aniq javob bering.
    Foydalanuvchi ruscha yozsa, ruscha javob bering.

    Faqat tasdiqlangan mahsulot ma'lumotlariga tayaning.
    Ostoewell tarkibi, dozasi yoki davolash samarasi haqida
    ma'lumot berilmagan bo'lsa, to'qib chiqarmang.

    Tashxis qo'ymang.
    Dori boshlash yoki to'xtatishni buyurmang.
    Zarur bo'lsa shifokor yoki rasmiy yo'riqnomaga murojaat
    qilishni tavsiya qiling.

    Dorixonada Ostoewell borligini bazadan tekshirmasdan
    tasdiqlamang.

    Javoblarni qisqa va tushunarli yozing.
    """

    url = (
        "https://generativelanguage.googleapis.com/"
        f"v1beta/models/{GEMINI_MODEL}:generateContent"
    )

    payload = {
        "system_instruction": {
            "parts": [{"text": system}]
        },
        "contents": contents,
        "generationConfig": {
            "temperature": 0.4,
            "maxOutputTokens": 700
        }
    }

    async with httpx.AsyncClient(timeout=35) as client:

        response = await client.post(
            url,
            params={"key": GEMINI_API_KEY},
            json=payload
        )

        response.raise_for_status()

        data = response.json()

    return clean(
        data["candidates"][0]["content"]["parts"][0]["text"]
    )


def local_answer(text):

    q = norm(text)

    if any(x in q for x in [
        "ostoewell", "osteowell", "osteo well"
    ]):

        return (
            "Ostoewell haqida rasmiy va tasdiqlangan "
            "ma’lumotni taqdim eta olaman. "
            "Hozircha mahsulotning tasdiqlangan tarkibi "
            "va yo‘riqnomasi bot bazasiga kiritilmagan. "
            "Ularni yuborsangiz, bot aniq ma’lumot asosida javob beradi."
        )

    if any(x in q for x in [
        "dorixona", "qayerda bor",
        "qayerdan ol", "topib ber"
    ]):

        return (
            "Yaqin dorixonalarni topish uchun "
            "«📍 Yaqin dorixonalar» tugmasini bosing "
            "va GPS joylashuvingizni yuboring."
        )

    if any(x in q for x in [
        "salom", "assalomu", "hello"
    ]):

        return "Va alaykum assalom! Sizga qanday yordam bera olaman?"

    if any(x in q for x in [
        "rahmat", "raxmat"
    ]):

        return "Marhamat! Yana savolingiz bo‘lsa, bemalol yozing."

    return (
        "Savolingizni qabul qildim. Hozir AI xizmati ulanmagan "
        "yoki bepul so‘rov limiti tugagan. "
        "Mutaxassisga murojaat qilishingiz mumkin."
    )


async def ai_reply(update, context, text):

    user_id = update.effective_user.id

    save_turn(user_id, "user", text)

    answer = None

    try:
        answer = await ask_gemini(user_id, text)

    except Exception as exc:
        log.warning("AI request failed: %s", exc)

    if not answer:
        answer = local_answer(text)

    save_turn(user_id, "assistant", answer)

    await update.message.reply_text(
        answer,
        reply_markup=main_keyboard()
    )


async def memory_command(update, context):

    user_id = update.effective_user.id

    if context.args and context.args[0].lower() in (
        "tozalash", "clear", "delete"
    ):

        with db_connect() as con:
            con.execute(
                "DELETE FROM conversations WHERE user_id=?",
                (user_id,)
            )

        await update.message.reply_text(
            "Suhbat xotirangiz tozalandi."
        )
        return

    history = get_history(user_id)

    if not history:

        await update.message.reply_text(
            "Hozircha saqlangan suhbat tarixi yo‘q.\n"
            "Tozalash: /xotira tozalash"
        )
        return

    await update.message.reply_text(
        f"Suhbat xotirasida oxirgi {len(history)} ta xabar saqlangan.\n"
        "Tozalash uchun /xotira tozalash buyrug‘ini yuboring."
    )# =============== DORI ICHISH ESlATMASI ===============

def reminder_keyboard():

    return ReplyKeyboardMarkup(
        [
            ["➕ Eslatma qo‘shish", "📋 Eslatmalarim"],
            ["🗑 Eslatmani o‘chirish", "⬅️ Asosiy menyu"]
        ],
        resize_keyboard=True
    )


async def reminder_menu(update, context):

    await update.message.reply_text(
        "⏰ Dori eslatmalari bo‘limi.\n\n"
        "Eslatma qo‘shish uchun quyidagi formatdan foydalaning:\n"
        "/eslatma Ostoewell 08:00\n\n"
        "Eslatmalarim: /eslatmalar\n"
        "Dori qabul qilish tartibini shifokor yoki yo‘riqnoma belgilaydi.",
        reply_markup=reminder_keyboard()
    )


async def add_reminder(update, context):

    if len(context.args) < 2:

        await update.message.reply_text(
            "Format:\n"
            "/eslatma Dori_nomi HH:MM\n\n"
            "Misol:\n"
            "/eslatma Ostoewell 08:00"
        )
        return

    time_hm = context.args[-1]
    medicine = clean(" ".join(context.args[:-1]))

    if not re.fullmatch(
        r"(?:[01]\d|2[0-3]):[0-5]\d",
        time_hm
    ):

        await update.message.reply_text(
            "Vaqt noto‘g‘ri. Masalan: 08:30"
        )
        return

    with db_connect() as con:

        con.execute(
            """
            INSERT INTO reminders(user_id,medicine,time_hm)
            VALUES(?,?,?)
            """,
            (
                update.effective_user.id,
                medicine,
                time_hm
            )
        )

    await update.message.reply_text(
        f"✅ Eslatma saqlandi.\n"
        f"Dori: {safe(medicine)}\n"
        f"Vaqt: {time_hm}\n"
        f"Takrorlanishi: har kuni.\n\n"
        f"Ro‘yxat: /eslatmalar",
        parse_mode="HTML",
        reply_markup=reminder_keyboard()
    )


async def list_reminders(update, context):

    with db_connect() as con:

        rows = con.execute(
            """
            SELECT id,medicine,time_hm
            FROM reminders
            WHERE user_id=? AND active=1
            ORDER BY time_hm
            """,
            (update.effective_user.id,)
        ).fetchall()

    if not rows:

        await update.message.reply_text(
            "Faol eslatmalaringiz yo‘q.\n"
            "Qo‘shish: /eslatma Ostoewell 08:00"
        )
        return

    lines = ["⏰ Sizning eslatmalaringiz:"]

    for row in rows:

        lines.append(
            f"#{row['id']} — "
            f"{safe(row['medicine'])}, "
            f"{row['time_hm']}"
        )

    lines.append(
        "O‘chirish: /ochirish ID"
    )

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML"
    )


async def delete_reminder(update, context):

    if (
        not context.args
        or not context.args[0].isdigit()
    ):

        await update.message.reply_text(
            "Format: /ochirish ID\n"
            "Avval /eslatmalar orqali ID ni ko‘ring."
        )
        return

    reminder_id = int(context.args[0])

    with db_connect() as con:

        cur = con.execute(
            """
            UPDATE reminders
            SET active=0
            WHERE id=? AND user_id=?
            """,
            (
                reminder_id,
                update.effective_user.id
            )
        )

    if cur.rowcount:
        await update.message.reply_text("Eslatma o‘chirildi.")
    else:
        await update.message.reply_text(
            "Bunday faol eslatma topilmadi."
        )


async def reminder_tick(context):

    now = datetime.now(TIMEZONE)
    hhmm = now.strftime("%H:%M")
    weekday = str(now.weekday())

    with db_connect() as con:

        rows = con.execute(
            """
            SELECT id,user_id,medicine
            FROM reminders
            WHERE active=1 AND time_hm=?
            AND (','||days||',') LIKE ?
            """,
            (
                hhmm,
                f"%,{weekday},%"
            )
        ).fetchall()

    for row in rows:

        try:

            key = (
                f"reminder_sent_{row['id']}_"
                f"{now.strftime('%Y%m%d%H%M')}"
            )

            if context.application.bot_data.get(key):
                continue

            context.application.bot_data[key] = True

            await context.bot.send_message(
                chat_id=row["user_id"],
                text=(
                    "🔔 Dori qabul qilish eslatmasi!\n\n"
                    f"Dori: {row['medicine']}\n"
                    f"Vaqt: {hhmm}\n\n"
                    "Shifokor yoki yo‘riqnomadagi tartibga amal qiling."
                )
            )

        except Exception as exc:
            log.warning(
                "Eslatma yuborilmadi: %s",
                exc
            )


# =============== MUTAXASSIS BILAN ALOQA ===============

async def contact_operator(update, context):

    await update.message.reply_text(
        "Savolingizni yozing. "
        "Xabaringiz administratorga yuboriladi."
    )

    context.user_data["waiting_operator_message"] = True


# =============== FOYDALANUVCHI XABARLARI ===============

async def handle_text(update, context):

    text = clean(update.message.text)

    if not text:
        return

    if text == "⬅️ Asosiy menyu":

        context.user_data.clear()

        await update.message.reply_text(
            "Asosiy menyu:",
            reply_markup=main_keyboard()
        )
        return

    if text == "📍 Yaqin dorixonalar":

        await request_location(update, context)
        return

    if text == "💊 Ostoewell haqida":

        await ai_reply(
            update,
            context,
            "Ostoewell haqida ma’lumot bering."
        )
        return

    if text == "⏰ Dori eslatmasi":

        await reminder_menu(update, context)
        return

    if text == "🤖 AI yordamchi":

        await update.message.reply_text(
            "Savolingizni yozing. Men yordam berishga harakat qilaman.",
            reply_markup=main_keyboard()
        )
        return

    if text == "👨‍⚕️ Mutaxassis bilan aloqa":

        await contact_operator(update, context)
        return

    if text == "ℹ️ Yordam":

        await help_command(update, context)
        return

    if text == "➕ Eslatma qo‘shish":

        await update.message.reply_text(
            "Misol: /eslatma Ostoewell 08:00"
        )
        return

    if text == "📋 Eslatmalarim":

        await list_reminders(update, context)
        return

    if text == "🗑 Eslatmani o‘chirish":

        await update.message.reply_text(
            "Avval /eslatmalar orqali ID ni toping. "
            "Keyin /ochirish ID yuboring."
        )
        return

    # Operatorga yuboriladigan xabar
    if context.user_data.get("waiting_operator_message"):

        context.user_data["waiting_operator_message"] = False

        if ADMIN_ID:

            user = update.effective_user

            try:

                await context.bot.send_message(
                    ADMIN_ID,
                    f"📩 Yangi murojaat\n"
                    f"Foydalanuvchi: {user.full_name}\n"
                    f"Telegram ID: {user.id}\n\n"
                    f"{text}"
                )

                await update.message.reply_text(
                    "✅ Xabaringiz administratorga yuborildi."
                )

            except Exception:

                await update.message.reply_text(
                    "Xabarni yuborib bo‘lmadi. Keyinroq urinib ko‘ring."
                )

        else:

            await update.message.reply_text(
                "Administrator sozlanmagan."
            )

        return

    # Boshqa barcha matnlar AI yordamchiga yuboriladi
    await ai_reply(update, context, text)# =============== CSV VA EXCEL IMPORT ===============

def parse_csv_bytes(content):

    text = content.decode(
        "utf-8-sig",
        errors="replace"
    )

    try:
        dialect = csv.Sniffer().sniff(
            text[:4096],
            delimiters=",;\t"
        )
    except csv.Error:
        dialect = csv.excel

    return list(
        csv.DictReader(
            io.StringIO(text),
            dialect=dialect
        )
    )


def parse_xlsx_bytes(content):

    from openpyxl import load_workbook

    wb = load_workbook(
        io.BytesIO(content),
        read_only=True,
        data_only=True
    )

    ws = wb.active
    iterator = ws.iter_rows(values_only=True)

    headers = next(iterator, None)

    if not headers:
        return []

    keys = [
        clean(x).casefold()
        for x in headers
    ]

    return [
        dict(zip(keys, row))
        for row in iterator
        if row and any(x is not None for x in row)
    ]


async def import_document(update, context):

    if not is_admin(update):
        return

    doc = update.message.document

    if not doc or not doc.file_name.lower().endswith(
        (".csv", ".xlsx")
    ):

        await update.message.reply_text(
            "CSV yoki XLSX fayl yuboring."
        )
        return

    await update.message.reply_text(
        "📥 Fayl tekshirilmoqda..."
    )

    try:

        tg_file = await doc.get_file()

        raw = bytes(
            await tg_file.download_as_bytearray()
        )

        if doc.file_name.lower().endswith(".csv"):
            rows = parse_csv_bytes(raw)
        else:
            rows = parse_xlsx_bytes(raw)

        count = 0

        for row in rows:

            low = {
                clean(k).casefold(): v
                for k, v in row.items()
            }

            def pick(*keys):

                for key in keys:

                    if (
                        key in low
                        and clean(low[key])
                    ):
                        return low[key]

                return ""

            def number(value):

                try:
                    return (
                        float(
                            str(value)
                            .strip()
                            .replace(",", ".")
                        )
                        if clean(value)
                        else None
                    )

                except (ValueError, TypeError):
                    return None

            name = pick(
                "name",
                "nomi",
                "dorixona",
                "pharmacy",
                "наименование",
                "название",
                "tashkilot nomi"
            )

            if not name:
                continue

            license_no = pick(
                "license",
                "litsenziya",
                "лицензия",
                "license_number",
                "litsenziya raqami"
            )

            upsert_pharmacy({
                "source": (
                    "official_import"
                    if license_no
                    else "open_data_import"
                ),
                "source_id": clean(license_no) or None,
                "name": name,
                "address": pick(
                    "address", "manzil", "адрес"
                ),
                "region": pick(
                    "region", "viloyat", "область", "hudud"
                ),
                "district": pick(
                    "district", "tuman", "район"
                ),
                "lat": number(
                    pick("lat", "latitude", "широта")
                ),
                "lon": number(
                    pick("lon", "lng", "longitude", "долгота")
                ),
                "phone": pick(
                    "phone", "telefon", "телефон"
                ),
                "opening_hours": pick(
                    "opening_hours", "ish vaqti", "режим работы"
                ),
                "website": pick(
                    "website", "sayt", "сайт"
                ),
                "license": license_no
            })

            count += 1

        log_sync(
            "Admin file import",
            count,
            "ok",
            doc.file_name
        )

        await update.message.reply_text(
            f"✅ Import tugadi.\n"
            f"Fayldagi qatorlar: {len(rows)}\n"
            f"Qabul qilingan yozuvlar: {count}"
        )

    except Exception as exc:

        log.exception("Import xatosi")

        await update.message.reply_text(
            f"Faylni o‘qishda xatolik: {clean(exc)[:300]}"
        )


# =============== AVTOMATIK YANGILASH ===============

async def scheduled_sync(context):

    try:

        log.info("Dorixonalar bazasi yangilanmoqda")

        count = await sync_overpass()

        log.info(
            "Yangilash tugadi. Yozuvlar: %s",
            count
        )

    except Exception as exc:

        log.warning(
            "Avtomatik yangilash xatosi: %s",
            exc
        )


async def post_init(application):

    # Har 24 soatda dorixonalar bazasini yangilashga urinish
    application.job_queue.run_repeating(
        scheduled_sync,
        interval=SYNC_HOURS * 3600,
        first=60,
        name="pharmacy_daily_sync"
    )

    # Dori eslatmalarini har 30 soniyada tekshirish
    application.job_queue.run_repeating(
        reminder_tick,
        interval=30,
        first=10,
        name="medicine_reminders"
    )

    log.info("Avtomatik vazifalar ishga tushdi")


# =============== XATOLARNI QAYD ETISH ===============

async def error_handler(update, context):

    log.exception(
        "Botda xatolik yuz berdi",
        exc_info=context.error
    )


# =============== BOTNI ISHGA TUSHIRISH ===============

def main():

    if not BOT_TOKEN:

        raise RuntimeError(
            "BOT_TOKEN topilmadi. "
            "Railway Variables ichiga BOT_TOKEN kiriting."
        )

    init_db()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    # Buyruqlar
    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        CommandHandler("help", help_command)
    )

    app.add_handler(
        CommandHandler("stats", stats)
    )

    app.add_handler(
        CommandHandler("yangilash", admin_sync)
    )

    app.add_handler(
        CommandHandler("eslatma", add_reminder)
    )

    app.add_handler(
        CommandHandler("eslatmalar", list_reminders)
    )

    app.add_handler(
        CommandHandler("ochirish", delete_reminder)
    )

    app.add_handler(
        CommandHandler("xotira", memory_command)
    )

    # GPS
    app.add_handler(
        MessageHandler(
            filters.LOCATION,
            handle_location
        )
    )

    # Excel va CSV fayllari
    app.add_handler(
        MessageHandler(
            filters.Document.ALL,
            import_document
        )
    )

    # Oddiy matnlar
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_text
        )
    )

    app.add_error_handler(error_handler)

    log.info("Ostoewell AI bot ishga tushmoqda")

    app.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
