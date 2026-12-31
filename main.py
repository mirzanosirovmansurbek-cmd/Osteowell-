"""Ostoewell AI Telegram bot - independent bot for @Osteowellbot."""
from __future__ import annotations

import os
import re
import math
import json
import asyncio
import logging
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
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "25"))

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

PRODUCT_NAME = "WellNor Premium Quality Bone & Joint Support Formula"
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


async def geocode_reverse(lat: float, lon: float) -> dict[str, Any]:
    url = "https://nominatim.openstreetmap.org/reverse"
    params = {"lat": lat, "lon": lon, "format": "jsonv2", "addressdetails": 1}
    headers = {"User-Agent": "OstoewellAI-TelegramBot/1.0 (contact: operator)"}
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=headers) as client:
        response = await client.get(url, params=params)
        response.raise_for_status()
        return response.json()


async def overpass_query(query: str) -> dict[str, Any]:
    endpoints = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
    ]
    last_error: Exception | None = None
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT + 15) as client:
        for endpoint in endpoints:
            try:
                response = await client.post(endpoint, data={"data": query})
                response.raise_for_status()
                return response.json()
            except Exception as exc:
                last_error = exc
                log.warning("Overpass endpoint failed (%s): %s", endpoint, exc)
    raise RuntimeError(f"OpenStreetMap qidiruvi vaqtincha ishlamadi: {last_error}")


PHARMACY_FILTER = 'nwr["amenity"="pharmacy"]'


def overpass_radius_query(lat: float, lon: float, radius_km: int) -> str:
    radius_m = radius_km * 1000
    return f"""[out:json][timeout:25];
({PHARMACY_FILTER}(around:{radius_m},{lat},{lon}););
out center tags;"""


def overpass_province_query(province: str) -> str:
    safe_name = province.replace('\\', '').replace('"', '')[:100]
    return f"""[out:json][timeout:50];
area["name"="{safe_name}"]["boundary"="administrative"]->.searchArea;
(
  nwr["amenity"="pharmacy"](area.searchArea);
);
out center tags;"""


def parse_pharmacies(data: dict[str, Any], user_lat: float, user_lon: float) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for element in data.get("elements", []):
        tags = element.get("tags") or {}
        if element.get("type") == "node":
            lat, lon = element.get("lat"), element.get("lon")
        else:
            center = element.get("center") or {}
            lat, lon = center.get("lat"), center.get("lon")
        if lat is None or lon is None:
            continue
        lat, lon = float(lat), float(lon)
        name = clean_text(tags.get("name") or tags.get("name:uz") or "Nomi ko'rsatilmagan dorixona", 120)
        address_parts = [
            tags.get("addr:street"), tags.get("addr:housenumber"),
            tags.get("addr:city") or tags.get("addr:suburb") or tags.get("addr:district"),
        ]
        address = clean_text(", ".join(str(x) for x in address_parts if x), 180)
        phone = clean_text(tags.get("contact:phone") or tags.get("phone"), 80)
        results.append({
            "id": f"{element.get('type')}:{element.get('id')}",
            "name": name,
            "address": address or "Manzil xaritada to'liq ko'rsatilmagan",
            "phone": phone,
            "lat": lat,
            "lon": lon,
            "distance": distance_km(user_lat, user_lon, lat, lon),
        })
    return results


def deduplicate_pharmacies(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for item in items:
        key = item.get("id") or (
            clean_text(item.get("name", "")).lower(),
            round(float(item["lat"]), 4), round(float(item["lon"]), 4),
        )
        unique[str(key)] = item
    return sorted(unique.values(), key=lambda x: x.get("distance", 999999))


async def search_pharmacies(lat: float, lon: float) -> tuple[list[dict[str, Any]], str, str]:
    """Search 10 km, then 30 km, then the reverse-geocoded province."""
    for radius in (10, 30):
        data = await overpass_query(overpass_radius_query(lat, lon, radius))
        found = deduplicate_pharmacies(parse_pharmacies(data, lat, lon))
        if found:
            return found, f"{radius} km radius", ""

    reverse = await geocode_reverse(lat, lon)
    address = reverse.get("address") or {}
    province = (
        address.get("state") or address.get("province") or
        address.get("region") or address.get("state_district")
    )
    if not province:
        return [], "Viloyat aniqlanmadi", "GPS bo'yicha viloyat nomini aniqlab bo'lmadi."
    data = await overpass_query(overpass_province_query(str(province)))
    found = deduplicate_pharmacies(parse_pharmacies(data, lat, lon))
    return found, f"{province} viloyati bo'yicha", ""


async def send_pharmacy_results(update: Update, lat: float, lon: float) -> None:
    message = update.effective_message
    if not message:
        return
    await message.reply_text("Joylashuvingiz bo'yicha dorixonalarni qidiryapman. Biroz kuting...")
    try:
        pharmacies, scope, note = await search_pharmacies(lat, lon)
    except Exception as exc:
        log.exception("Pharmacy search failed: %s", exc)
        await message.reply_text(
            "Hozir dorixona xaritasi xizmatiga ulanib bo'lmadi. Keyinroq qayta urinib ko'ring.\n"
            "Bu xato Gemini xizmatidan alohida."
        )
        return
    if not pharmacies:
        await message.reply_text(note or "Ko'rsatilgan hududda xaritadan dorixona topilmadi.")
        return
    lines = [
        f"Dorixonalar topildi: {len(pharmacies)} ta. Qidiruv: {scope}.",
        "\nEslatma: xaritada dorixona borligi Ostoewell mahsuloti zaxirada borligini tasdiqlamaydi.",
    ]
    for index, pharmacy in enumerate(pharmacies[:15], start=1):
        map_url = f"https://www.google.com/maps?q={pharmacy['lat']},{pharmacy['lon']}"
        lines.append(
            f"\n{index}. {pharmacy['name']}\n"
            f"Manzil: {pharmacy['address']}\n"
            f"Masofa: {pharmacy['distance']:.1f} km\n"
            f"Telefon: {pharmacy['phone'] or 'Xaritada ko’rsatilmagan'}\n"
            f"Xarita: {map_url}"
        )
    text = "\n".join(lines)
    # Telegram message size limit is 4096 characters.
    for start in range(0, len(text), 3900):
        await message.reply_text(text[start:start + 3900], disable_web_page_preview=True)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.effective_message:
        return
    await update.effective_message.reply_text(
        f"Assalomu alaykum, {user.first_name or 'hurmatli foydalanuvchi'}!\n\n"
        "Men Ostoewell mahsuloti bo'yicha ma'lumot beruvchi AI yordamchiman.\n"
        "Kerakli bo'limni tanlang:",
        reply_markup=main_keyboard(),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message:
        await update.effective_message.reply_text(
            "Buyruqlar:\n/start — bosh menyu\n/help — yordam\n"
            "/memory_on — suhbat xotirasiga rozilik\n"
            "/memory_off — xotirani o'chirish\n"
            "/forget — saqlangan suhbat kontekstini tozalash\n"
            "/gemini_test — Gemini ulanishini tekshirish\n"
            "/addstock — admin uchun zaxira qaydi",
            reply_markup=main_keyboard(),
        )


async def memory_on(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.effective_message:
        return
    memory_enabled.add(user.id)
    chat_history.setdefault(user.id, [])
    await update.effective_message.reply_text(
        "Suhbat xotirasi yoqildi. Oxirgi suhbat konteksti faqat bot ishlayotgan vaqtida saqlanadi. "
        "Maxfiy yoki tibbiy ma'lumotlarni yubormaslikni tavsiya qilaman."
    )


async def memory_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.effective_message:
        return
    memory_enabled.discard(user.id)
    chat_history.pop(user.id, None)
    await update.effective_message.reply_text("Suhbat xotirasi o'chirildi va joriy kontekst tozalandi.")


async def forget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.effective_message:
        return
    chat_history.pop(user.id, None)
    await update.effective_message.reply_text("Suhbat konteksti tozalandi.")


async def gemini_test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return
    await update.effective_message.reply_text("Gemini ulanishini tekshiryapman...")
    try:
        answer = await gemini_text("Faqat 'Gemini ishlayapti' deb javob ber.")
        await update.effective_message.reply_text(f"Ulanish muvaffaqiyatli.\n{answer}")
    except Exception as exc:
        await update.effective_message.reply_text(
            "Gemini bilan aloqa o'rnatilmadi. Railway logidagi xato tafsiloti:\n"
            f"{str(exc)[:1200]}"
        )


async def request_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return
    awaiting_location.add(user.id)
    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📍 Joylashuvimni yuborish", request_location=True)], ["Bekor qilish"]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await message.reply_text(
        "Dorixonalarni qidirish uchun GPS joylashuvingiz kerak. Joylashuv yuborish ixtiyoriy. "
        "Rozilik bersangiz, pastdagi tugmani bosing.",
        reply_markup=keyboard,
    )


async def location_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not message.location:
        return
    if user.id not in awaiting_location:
        await message.reply_text("Avval Dorixona bo'limini tanlab, joylashuv yuborishga rozilik bering.", reply_markup=main_keyboard())
        return
    awaiting_location.discard(user.id)
    await message.reply_text("Joylashuv qabul qilindi.", reply_markup=ReplyKeyboardRemove())
    await send_pharmacy_results(update, message.location.latitude, message.location.longitude)
    await message.reply_text("Bosh menyu:", reply_markup=main_keyboard())


async def voice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    voice = message.voice or message.audio
    if not voice:
        return
    await message.chat.send_action(ChatAction.TYPING)
    try:
        telegram_file = await context.bot.get_file(voice.file_id)
        audio_bytes = bytes(await telegram_file.download_as_bytearray())
        mime_type = voice.mime_type or ("audio/ogg" if message.voice else "audio/mpeg")
        transcript = await gemini_audio_transcription(audio_bytes, mime_type)
        history = chat_history.get(user.id, []) if user.id in memory_enabled else []
        answer = await gemini_text(transcript, history)
        if user.id in memory_enabled:
            history.extend([
                {"role": "user", "text": transcript},
                {"role": "model", "text": answer},
            ])
            chat_history[user.id] = history[-MAX_HISTORY:]
        await message.reply_text(f"🎙 Tanilgan matn: {transcript}\n\n{answer}", reply_markup=main_keyboard())
    except Exception as exc:
        log.exception("Voice handler failed: %s", exc)
        await message.reply_text(f"Ovozli xabarni qayta ishlashda xato: {str(exc)[:900]}", reply_markup=main_keyboard())


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not message.text or not user:
        return
    text = message.text.strip()

    if text == "Bekor qilish":
        awaiting_location.discard(user.id)
        await message.reply_text("Bekor qilindi.", reply_markup=main_keyboard())
        return
    if user.id in awaiting_location:
        await message.reply_text("Joylashuv yuborish uchun GPS tugmasini bosing yoki 'Bekor qilish'ni tanlang.")
        return

    if text == "Mahsulot":
        await message.reply_text(PRODUCT_INFO, reply_markup=main_keyboard())
        return
    if text == "Dorixona":
        await request_location(update, context)
        return
    if text == "Maslahat":
        await message.reply_text("Savolingizni yozing. Javobni tasdiqlangan mahsulot ma'lumotlari doirasida beraman.", reply_markup=main_keyboard())
        return
    if text == "Taqqoslash":
        await message.reply_text(
            "Qaysi mahsulot yoki tarkib bilan taqqoslamoqchisiz? Nomini yozing. "
            "Men faqat mavjud va tasdiqlangan ma'lumotlarni solishtiraman.",
            reply_markup=main_keyboard(),
        )
        return
    if text == "Ovozli yordam":
        await message.reply_text("Savolingizni Telegram ovozli xabar sifatida yuboring.", reply_markup=main_keyboard())
        return
    if text == "Yo'riqnoma":
        await message.reply_text(
            "Taqdimotdagi yo'riqnoma: 16 yoshdan boshlab kattalar ovqatdan keyin kuniga 1–2 tabletka. "
            "Shaxsiy sog'liq holati, homiladorlik, emizish yoki dori qabul qilishda shifokor/farmatsevt bilan maslahatlashing.",
            reply_markup=main_keyboard(),
        )
        return
    if text == "Operator":
        await message.reply_text(f"Operator bilan bog'lanish: {OPERATOR_PHONE}", reply_markup=main_keyboard())
        return
    if text == "Kabinet":
        enabled = "yoqilgan" if user.id in memory_enabled else "o'chirilgan"
        await message.reply_text(
            f"Kabinet\nSuhbat xotirasi: {enabled}\n"
            "Xotirani yoqish: /memory_on\nO'chirish: /memory_off\nKontekstni tozalash: /forget",
            reply_markup=main_keyboard(),
        )
        return

    await message.chat.send_action(ChatAction.TYPING)
    history = chat_history.get(user.id, []) if user.id in memory_enabled else []
    try:
        answer = await gemini_text(text, history)
        if user.id in memory_enabled:
            history.extend([
                {"role": "user", "text": text},
                {"role": "model", "text": answer},
            ])
            chat_history[user.id] = history[-MAX_HISTORY:]
        await message.reply_text(answer, reply_markup=main_keyboard())
    except Exception as exc:
        log.exception("Text handler Gemini error: %s", exc)
        await message.reply_text(
            "Hozir AI xizmatiga ulanishda muammo yuz berdi. Birozdan keyin qayta urinib ko'ring.\n"
            f"Texnik ma'lumot: {str(exc)[:700]}",
            reply_markup=main_keyboard(),
        )


async def addstock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global USER_STOCK
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    if not ADMIN_ID or user.id != ADMIN_ID:
        await message.reply_text("Bu buyruq faqat admin uchun.")
        return
    if not context.args:
        await message.reply_text("Foydalanish: /addstock soni\nMasalan: /addstock 20")
        return
    try:
        quantity = int(context.args[0])
        if quantity < 0:
            raise ValueError
    except ValueError:
        await message.reply_text("Miqdor 0 yoki undan katta butun son bo'lishi kerak.")
        return
    USER_STOCK = quantity
    await message.reply_text(f"Admin qaydi qabul qilindi: {quantity} dona. Bu faqat bot ichidagi vaqtinchalik qayd.")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Unhandled Telegram application error", exc_info=context.error)


async def post_init(application: Application) -> None:
    try:
        bot_info = await application.bot.get_me()
        log.info("Bot started: @%s", bot_info.username)
        # A quick lightweight API check at startup catches invalid keys early.
        await gemini_client.aio.models.generate_content(
            model=GEMINI_MODEL,
            contents="Javob: OK",
            config=types.GenerateContentConfig(max_output_tokens=10, temperature=0),
        )
        log.info("Gemini startup check succeeded with model %s", GEMINI_MODEL)
    except Exception as exc:
        log.exception("Startup service check failed: %s", exc)


async def post_shutdown(application: Application) -> None:
    try:
        await gemini_client.aio.aclose()
    except Exception:
        log.exception("Gemini client close failed")


def build_application() -> Application:
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("memory_on", memory_on))
    application.add_handler(CommandHandler("memory_off", memory_off))
    application.add_handler(CommandHandler("forget", forget))
    application.add_handler(CommandHandler("gemini_test", gemini_test))
    application.add_handler(CommandHandler("addstock", addstock))
    application.add_handler(MessageHandler(filters.LOCATION, location_handler))
    application.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, voice_handler))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    application.add_error_handler(error_handler)
    return application


def main() -> None:
    log.info("Starting Ostoewell AI bot...")
    application = build_application()
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
