
import os
import csv
import math
import sqlite3
import logging
import asyncio

from pathlib import Path
from datetime import datetime, timezone, timedelta

import aiohttp
from dotenv import load_dotenv
from google import genai

from telegram import (
    Update,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    InlineKeyboardButton,
    InlineKeyboardMarkup
)

from telegram.constants import ChatAction

from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters
)


# =====================================
# 1. SOZLAMALAR
# =====================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL",
    "gemini-2.5-flash"
)

DB_PATH = os.getenv(
    "DB_PATH",
    "ostoewell.db"
)

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN topilmadi")

if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY topilmadi")


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

log = logging.getLogger("OsteowellAI")

client = genai.Client(
    api_key=GEMINI_API_KEY
)


# =====================================
# 2. OSTEOWELL BILIMLAR BAZASI
# =====================================

PRODUCT_KNOWLEDGE = """
MAHSULOT NOMI:
WellNor Osteowell.

MAHSULOT TURI:
Suyak va bo'g'imlar salomatligini
qo'llab-quvvatlash uchun kompleks formula.

QADOQ:
60 tabletka.

YOSH:
16 yoshdan kattalar uchun.

TARKIBI (1 TABLETKADA):

1. Kalsiy sitrat — 500 mg.
2. Vitamin D3 — 600 IU (15 mkg).
3. Vitamin K2 MK-7 — 45 mkg.
4. Rux sitrat — 15 mg.

TAQDIMOTDA KELTIRILGAN XUSUSIYATLAR:

- Suyak zichligini saqlashga yordam beradi.
- Suyak salomatligini qo'llab-quvvatlaydi.
- Osteoporoz xavfini kamaytirishga yordam berishi mumkin.
- Suyak bitishi jarayonini qo'llab-quvvatlaydi.
- Bo'g'im harakatchanligini qo'llab-quvvatlaydi.
- Mushak-skelet tizimi salomatligini qo'llab-quvvatlaydi.

TAQDIMOTDA KO'RSATILGAN GURUHLAR:

- Osteopeniya va osteoporoz profilaktikasi.
- Menopauza davridagi ayollar.
- Katta yoshdagilar.
- Siniqdan keyingi reabilitatsiya.
- Bo'g'im muammolari bo'lgan shaxslar.
- Uzoq immobilizatsiya davridagilar.

QABUL QILISH TARTIBI:

Taqdimotda kattalar uchun:
1 tabletkadan kuniga 1–2 marta,
ovqatdan keyin ko'rsatilgan.

60 tabletka 1–2 oylik miqdorga to'g'ri keladi.

QARSHI KO'RSATMALAR:

- Tarkibiy qismlarga allergiya.
- Giperkalsemiya.
- Buyrak yetishmovchiligi.
- D vitamini gipervitaminozi.

EHTIYOT CHORALARI:

- Varfarin qabul qiluvchilar K2 sababli
  shifokor bilan maslahatlashishi kerak.
- Buyrak toshi tarixi bo'lganlar
  shifokor bilan maslahatlashishi kerak.

MUHIM:

Bu ma'lumotlar mahsulot taqdimotiga asoslangan.
Individual davolash yoki tashxis o'rnini bosmaydi.
Homiladorlik, emizish va boshqa kasalliklarda
shifokor bilan maslahatlashish kerak.
"""


SYSTEM_PROMPT = f"""
Siz WellNor Osteowell AI yordamchisisiz.

Sizning vazifangiz:
Osteowell mahsuloti haqida to'g'ri,
tushunarli va foydali ma'lumot berish.

MAHSULOT MA'LUMOTLARI:

{PRODUCT_KNOWLEDGE}

QOIDALAR:

1. O'zbek, rus va ingliz tillarida javob bering.
2. Foydalanuvchi qaysi tilda yozsa, shu tilda javob bering.
3. Savolga aniq va tushunarli javob bering.
4. Mahsulot tarkibini tushuntiring.
5. Har bir komponent vazifasini tushuntiring.
6. Taqdimotda bo'lmagan ma'lumotlarni fakt deb aytmang.
7. Soxta klinik tadqiqotlar yoki statistikalarni yaratmang.
8. Tashxis qo'ymang.
9. Shifokor o'rnini egallamang.
10. Dorixonada mahsulot borligini tasdiqlangan
    ma'lumot bo'lmasa aytmang.
11. Foydalanuvchining sog'lig'i haqida
    xavfli taxminlar qilmang.
12. Savol Osteowell haqida bo'lmasa ham,
    imkon qadar foydali javob bering.
13. Shaxsiy ma'lumotlarni so'ramang.
14. Foydalanuvchiga hurmat bilan murojaat qiling.
"""


# =====================================
# 3. TILLAR
# =====================================

TEXTS = {
    "uz": {
        "welcome": (
            "Assalomu alaykum!\n\n"
            "Men Osteowell AI yordamchisiman.\n"
            "Osteowell mahsuloti va uning tarkibi "
            "haqida savollaringizga javob beraman."
        ),
        "consent": (
            "Oldingi suhbatlarimizni eslab qolishimga "
            "rozimisiz?\n\n"
            "Rozilik bermasangiz ham botdan foydalanishingiz mumkin."
        ),
        "yes": "Roziligingiz qabul qilindi.",
        "no": "Rozilik berilmadi. Suhbatlar saqlanmaydi.",
        "deleted": "Suhbat xotirasi o'chirildi.",
        "location": "Yaqin dorixonalarni qidirish uchun GPS joylashuvingizni yuboring.",
        "none": (
            "Sizning hududingizda Osteowell mavjudligi "
            "ishonchli tasdiqlangan dorixona topilmadi."
        ),
        "searching": "Joylashuvingiz qabul qilindi. Dorixonalarni qidiryapman...",
        "error": "Hozircha xatolik yuz berdi. Keyinroq urinib ko'ring."
    },

    "ru": {
        "welcome": (
            "Здравствуйте!\n\n"
            "Я AI-помощник Osteowell. "
            "Задавайте вопросы о продукте."
        ),
        "consent": "Разрешаете сохранять контекст наших бесед?",
        "yes": "Согласие принято.",
        "no": "Согласие не предоставлено.",
        "deleted": "История бесед удалена.",
        "location": "Отправьте GPS для поиска ближайших аптек.",
        "none": "Аптеки с подтвержденным наличием Osteowell не найдены.",
        "searching": "Местоположение получено. Ищу аптеки...",
        "error": "Произошла ошибка. Попробуйте позже."
    },

    "en": {
        "welcome": (
            "Hello!\n\n"
            "I am the Osteowell AI assistant. "
            "Ask me about the product."
        ),
        "consent": "Do you consent to saving conversation context?",
        "yes": "Consent accepted.",
        "no": "Consent not provided.",
        "deleted": "Conversation memory deleted.",
        "location": "Share your GPS location to find nearby pharmacies.",
        "none": "No pharmacies with confirmed Osteowell availability were found.",
        "searching": "Location received. Searching pharmacies...",
        "error": "An error occurred. Please try again later."
    }
}


def get_language(user):
    code = (user.language_code or "uz").lower()

    if code.startswith("ru"):
        return "ru"

    if code.startswith("en"):
        return "en"

    return "uz"


# =====================================
# 4. MA'LUMOTLAR BAZASI
# =====================================

def connect_db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():

    with connect_db() as con:

        con.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            language TEXT DEFAULT 'uz',
            memory_consent INTEGER DEFAULT 0,
            created_at TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            role TEXT,
            content TEXT,
            created_at TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS pharmacies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            address TEXT NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            region TEXT DEFAULT '',
            phone TEXT DEFAULT '',
            availability_confirmed INTEGER DEFAULT 0,
            verified_at TEXT DEFAULT '',
            source TEXT DEFAULT ''
        )
        """)


def get_user(user_id, lang="uz"):

    with connect_db() as con:

        row = con.execute(
            "SELECT * FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()

        if not row:

            con.execute("""
            INSERT INTO users(user_id,language,created_at)
            VALUES(?,?,?)
            """, (
                user_id,
                lang,
                datetime.now(timezone.utc).isoformat()
            ))

            row = con.execute(
                "SELECT * FROM users WHERE user_id=?",
                (user_id,)
            ).fetchone()

        return dict(row)


def save_consent(user_id, enabled):

    with connect_db() as con:

        con.execute(
            "UPDATE users SET memory_consent=? WHERE user_id=?",
            (int(enabled), user_id)
        )

        if not enabled:

            con.execute(
                "DELETE FROM messages WHERE user_id=?",
                (user_id,)
            )


def save_message(user_id, role, content):

    with connect_db() as con:

        con.execute("""
        INSERT INTO messages(user_id,role,content,created_at)
        VALUES(?,?,?,?)
        """, (
            user_id,
            role,
            content[:6000],
            datetime.now(timezone.utc).isoformat()
        ))

        con.execute("""
        DELETE FROM messages
        WHERE user_id=?
        AND id NOT IN (
            SELECT id FROM messages
            WHERE user_id=?
            ORDER BY id DESC LIMIT 20
        )
        """, (user_id, user_id))


def get_history(user_id):

    with connect_db() as con:

        rows = con.execute("""
        SELECT role,content
        FROM messages
        WHERE user_id=?
        ORDER BY id DESC LIMIT 12
        """, (user_id,)).fetchall()

    return list(reversed([dict(row) for row in rows]))


# =====================================
# 5. DORIXONA CSV BAZASINI YUKLASH
# =====================================

def import_pharmacies():

    path = Path("pharmacies.csv")

    if not path.exists():
        log.warning("pharmacies.csv topilmadi")
        return

    with path.open(
        "r",
        encoding="utf-8-sig",
        newline=""
    ) as file:

        reader = csv.DictReader(file)

        with connect_db() as con:

            for row in reader:

                try:

                    name = row["name"].strip()
                    address = row["address"].strip()

                    lat = float(row["lat"])
                    lon = float(row["lon"])

                    confirmed = int(
                        row.get("availability_confirmed", "0")
                    )

                    verified = row.get(
                        "verified_at", ""
                    ).strip()

                    if not confirmed or not verified:
                        continue

                    old = con.execute("""
                    SELECT id FROM pharmacies
                    WHERE name=? AND address=?
                    """, (name, address)).fetchone()

                    values = (
                        name,
                        address,
                        lat,
                        lon,
                        row.get("region", ""),
                        row.get("phone", ""),
                        1,
                        verified,
                        row.get("source", "CSV")
                    )

                    if old:

                        con.execute("""
                        UPDATE pharmacies SET
                        lat=?,lon=?,region=?,phone=?,
                        availability_confirmed=?,
                        verified_at=?,source=?
                        WHERE id=?
                        """, (
                            lat,
                            lon,
                            row.get("region", ""),
                            row.get("phone", ""),
                            1,
                            verified,
                            row.get("source", "CSV"),
                            old["id"]
                        ))

                    else:

                        con.execute("""
                        INSERT INTO pharmacies(
                            name,address,lat,lon,region,phone,
                            availability_confirmed,verified_at,source
                        )
                        VALUES(?,?,?,?,?,?,?,?,?)
                        """, values)

                except Exception as error:

                    log.warning(
                        "Dorixona qatori o'tkazib yuborildi: %s",
                        error
                    )


# =====================================
# 6. MASOFANI HISOBLASH
# =====================================

def calculate_distance(lat1, lon1, lat2, lon2):

    radius = 6371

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

    return 2 * radius * math.asin(math.sqrt(a))


# =====================================
# 7. GPS ORQALI VILOYATNI ANIQLASH
# =====================================

async def get_region(lat, lon):

    url = "https://nominatim.openstreetmap.org/reverse"

    params = {
        "lat": lat,
        "lon": lon,
        "format": "jsonv2",
        "accept-language": "uz"
    }

    headers = {
        "User-Agent": "OsteowellAI-TelegramBot/1.0"
    }

    timeout = aiohttp.ClientTimeout(total=20)

    async with aiohttp.ClientSession(
        timeout=timeout,
        headers=headers
    ) as session:

        async with session.get(
            url,
            params=params
        ) as response:

            if response.status != 200:
                return ""

            data = await response.json()

    address = data.get("address", {})

    return (
        address.get("state")
        or address.get("region")
        or ""
    )


# =====================================
# 8. TASDIQLANGAN DORIXONALARNI QIDIRISH
# =====================================

def search_pharmacies(lat, lon, radius=None, region=""):

    with connect_db() as con:

        rows = con.execute("""
        SELECT * FROM pharmacies
        WHERE availability_confirmed=1
        """).fetchall()

    results = []

    now = datetime.now(timezone.utc)

    for row in rows:

        pharmacy = dict(row)

        try:

            verified = datetime.fromisoformat(
                pharmacy["verified_at"].replace(
                    "Z", "+00:00"
                )
            )

            if verified.tzinfo is None:

                verified = verified.replace(
                    tzinfo=timezone.utc
                )

            # 12 soatdan eski tasdiqni ko'rsatmaymiz.

            if now - verified > timedelta(hours=12):
                continue

        except Exception:
            continue

        distance = calculate_distance(
            lat,
            lon,
            pharmacy["lat"],
            pharmacy["lon"]
        )

        if radius is not None:

            if distance > radius:
                continue

        else:

            if region and region.casefold() not in (
                pharmacy["region"] or ""
            ).casefold():
                continue

        pharmacy["distance"] = distance

        results.append(pharmacy)

    return sorted(
        results,
        key=lambda item: item["distance"]
    )


# =====================================
# 9. START
# =====================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    user = update.effective_user

    lang = get_language(user)

    data = get_user(user.id, lang)

    keyboard = [
        [
            KeyboardButton("📦 Osteowell haqida"),
            KeyboardButton("📍 Dorixona qidirish")
        ],
        [
            KeyboardButton("ℹ️ Yordam")
        ]
    ]

    await update.message.reply_text(
        TEXTS[lang]["welcome"],
        reply_markup=ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True
        )
    )

    if not data["memory_consent"]:

        buttons = [[
            InlineKeyboardButton(
                "Roziman / Да / Yes",
                callback_data="consent_yes"
            ),
            InlineKeyboardButton(
                "Yo'q / Нет / No",
                callback_data="consent_no"
            )
        ]]

        await update.message.reply_text(
            TEXTS[lang]["consent"],
            reply_markup=InlineKeyboardMarkup(buttons)
        )


# =====================================
# 10. YORDAM
# =====================================

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    lang = get_language(update.effective_user)

    message = """
/start — Botni boshlash
/mahsulot — Osteowell haqida
/dorixona — Dorixona qidirish
/rozilik — Xotiraga rozilik
/xotirani_ochirish — Saqlangan suhbatlarni o'chirish
"""

    await update.message.reply_text(message)


# =====================================
# 11. ROZILIK
# =====================================

async def consent_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    lang = get_language(update.effective_user)

    buttons = [[
        InlineKeyboardButton(
            "Roziman / Да / Yes",
            callback_data="consent_yes"
        ),
        InlineKeyboardButton(
            "Yo'q / Нет / No",
            callback_data="consent_no"
        )
    ]]

    await update.message.reply_text(
        TEXTS[lang]["consent"],
        reply_markup=InlineKeyboardMarkup(buttons)
    )


async def consent_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):

    query = update.callback_query

    await query.answer()

    enabled = query.data == "consent_yes"

    save_consent(
        query.from_user.id,
        enabled
    )

    lang = get_language(query.from_user)

    key = "yes" if enabled else "no"

    await query.edit_message_text(
        TEXTS[lang][key]
    )


async def forget_memory(update: Update, context: ContextTypes.DEFAULT_TYPE):

    user_id = update.effective_user.id

    save_consent(user_id, False)

    lang = get_language(update.effective_user)

    await update.message.reply_text(
        TEXTS[lang]["deleted"]
    )


# =====================================
# 12. OSTEOWELL MA'LUMOTI
# =====================================

async def product_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    lang = get_language(update.effective_user)

    if lang == "ru":

        message = """
WellNor Osteowell

Комплекс для поддержки здоровья костей и суставов.

В упаковке: 60 таблеток.

Состав одной таблетки:
• Цитрат кальция — 500 мг
• Витамин D3 — 600 IU
• Витамин K2 MK-7 — 45 мкг
• Цитрат цинка — 15 мг

Информация о применении и противопоказаниях
может быть предоставлена по запросу.
"""

    elif lang == "en":

        message = """
WellNor Osteowell

A complex formula for bone and joint support.

Package: 60 tablets.

Composition per tablet:
• Calcium citrate — 500 mg
• Vitamin D3 — 600 IU
• Vitamin K2 MK-7 — 45 mcg
• Zinc citrate — 15 mg

Ask me about usage and precautions.
"""

    else:

        message = """
WellNor OSTEOWELL

Suyak va bo'g'imlar salomatligini
qo'llab-quvvatlash uchun kompleks.

Qadoqda: 60 ta tabletka.

1 tabletkadagi tarkibi:

• Kalsiy sitrat — 500 mg
• Vitamin D3 — 600 IU (15 mkg)
• Vitamin K2 MK-7 — 45 mkg
• Rux sitrat — 15 mg

Qabul qilish tartibi, tarkibi va
ehtiyot choralari haqida savol berishingiz mumkin.
"""

    await update.message.reply_text(message)


# =====================================
# 13. DORIXONA QIDIRISH
# =====================================

async def pharmacy_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    lang = get_language(update.effective_user)

    keyboard = [[
        KeyboardButton(
            "📍 Joylashuvni yuborish",
            request_location=True
        )
    ]]

    await update.message.reply_text(
        TEXTS[lang]["location"],
        reply_markup=ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True,
            one_time_keyboard=True
        )
    )


async def location_handler(update: Update, context: ContextT
