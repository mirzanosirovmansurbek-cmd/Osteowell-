import os
import re
import csv
import io
import math
import html
import asyncio
import logging
import sqlite3
import unicodedata
from pathlib import Path
from datetime import datetime, timezone

import httpx
from telegram import Update, KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DB_FILE = Path(os.getenv("DB_FILE", "data/pharmacies.db"))
MAX_RESULTS = max(1, min(int(os.getenv("MAX_RESULTS", "10")), 20))
SYNC_HOURS = max(24, int(os.getenv("SYNC_HOURS", "24")))
USER_AGENT = os.getenv("USER_AGENT", "OstoewellAIPharmacyFinder/2.0 (Telegram bot; contact administrator)")
OVERPASS_URLS = [x.strip() for x in os.getenv(
    "OVERPASS_URLS",
    "https://overpass-api.de/api/interpreter,https://overpass.kumi.systems/api/interpreter"
).split(",") if x.strip()]
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ostoewell-ai")

def db_connect():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_FILE, timeout=30)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db_connect() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS pharmacies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL, source_id TEXT,
            name TEXT NOT NULL, address TEXT DEFAULT '',
            region TEXT DEFAULT '', district TEXT DEFAULT '',
            lat REAL, lon REAL, phone TEXT DEFAULT '',
            opening_hours TEXT DEFAULT '', website TEXT DEFAULT '',
            license TEXT DEFAULT '', updated_at TEXT NOT NULL,
            UNIQUE(source, source_id)
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_ph_coords ON pharmacies(lat,lon)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_ph_region ON pharmacies(region)")
        con.execute("""CREATE TABLE IF NOT EXISTS sync_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT,
            count INTEGER, status TEXT, details TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")

def clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()

def norm(value):
    value = unicodedata.normalize("NFKD", clean(value).casefold())
    return "".join(c for c in value if not unicodedata.combining(c))

def normalize_region(value):
    value = norm(value)
    for suffix in (" viloyati", " region", " province", " oblast", " viloyat"):
        value = value.replace(suffix, "")
    return value.strip()

def haversine(lat1, lon1, lat2, lon2):
    radius = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2-lat1), math.radians(lon2-lon1)
    a = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2 * radius * math.asin(math.sqrt(min(1, a)))

def build_address(tags):
    full = clean(tags.get("addr:full"))
    if full:
        return full
    parts = [
        tags.get("addr:street"), tags.get("addr:housenumber"),
        tags.get("addr:place"), tags.get("addr:suburb"),
        tags.get("addr:city") or tags.get("addr:town") or tags.get("addr:village")
    ]
    return ", ".join(clean(x) for x in parts if clean(x))

def upsert_pharmacy(p):
    name = clean(p.get("name")) or "Nomi ko‘rsatilmagan dorixona"
    source = clean(p.get("source")) or "unknown"
    source_id = clean(p.get("source_id")) or None
    lat, lon = p.get("lat"), p.get("lon")
    now = datetime.now(timezone.utc).isoformat()
    fields = (
        name, clean(p.get("address")), clean(p.get("region")),
        clean(p.get("district")), lat, lon, clean(p.get("phone")),
        clean(p.get("opening_hours")), clean(p.get("website")),
        clean(p.get("license")), now
    )
    with db_connect() as con:
        if source_id:
            cur = con.execute("""UPDATE pharmacies SET
                name=?, address=CASE WHEN ?<>'' THEN ? ELSE address END,
                region=CASE WHEN ?<>'' THEN ? ELSE region END,
                district=CASE WHEN ?<>'' THEN ? ELSE district END,
                lat=COALESCE(?,lat), lon=COALESCE(?,lon),
                phone=CASE WHEN ?<>'' THEN ? ELSE phone END,
                opening_hours=CASE WHEN ?<>'' THEN ? ELSE opening_hours END,
                website=CASE WHEN ?<>'' THEN ? ELSE website END,
                license=CASE WHEN ?<>'' THEN ? ELSE license END, updated_at=?
                WHERE source=? AND source_id=?""",
                (name,fields[1],fields[1],fields[2],fields[2],fields[3],fields[3],
                 lat,lon,fields[6],fields[6],fields[7],fields[7],fields[8],fields[8],
                 fields[9],fields[9],now,source,source_id))
            if cur.rowcount:
                return
        # Cross-source merge only when name matches and coordinates are very close.
        if lat is not None and lon is not None:
            nearby = con.execute("""SELECT id,name,lat,lon FROM pharmacies
                WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?""",
                (lat-0.0015,lat+0.0015,lon-0.0015,lon+0.0015)).fetchall()
            for old in nearby:
                if norm(old["name"]) == norm(name) and haversine(lat,lon,old["lat"],old["lon"]) <= 0.15:
                    con.execute("""UPDATE pharmacies SET
                        address=CASE WHEN ?<>'' THEN ? ELSE address END,
                        region=CASE WHEN ?<>'' THEN ? ELSE region END,
                        district=CASE WHEN ?<>'' THEN ? ELSE district END,
                        phone=CASE WHEN ?<>'' THEN ? ELSE phone END,
                        opening_hours=CASE WHEN ?<>'' THEN ? ELSE opening_hours END,
                        website=CASE WHEN ?<>'' THEN ? ELSE website END,
                        license=CASE WHEN ?<>'' THEN ? ELSE license END,
                        updated_at=? WHERE id=?""",
                        (fields[1],fields[1],fields[2],fields[2],fields[3],fields[3],
                         fields[6],fields[6],fields[7],fields[7],fields[8],fields[8],
                         fields[9],fields[9],now,old["id"]))
                    return
        con.execute("""INSERT INTO pharmacies
            (source,source_id,name,address,region,district,lat,lon,phone,
             opening_hours,website,license,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (source,source_id,*fields))

def log_sync(source, count, status, details=""):
    with db_connect() as con:
        con.execute("INSERT INTO sync_log(source,count,status,details) VALUES(?,?,?,?)",
                    (source,count,status,clean(details)[:1500]))

async def sync_overpass():
    # One country-wide query. Public Overpass servers may reject large requests;
    # endpoints are tried sequentially and no endpoint is hammered in parallel.
    query = """[out:json][timeout:240];
    area["ISO3166-1"="UZ"][admin_level=2]->.uz;
    (nwr["amenity"="pharmacy"](area.uz);
     nwr["healthcare"="pharmacy"](area.uz););
    out center tags;"""
    errors = []
    timeout = httpx.Timeout(connect=20, read=260, write=30, pool=20)
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": USER_AGENT}) as client:
        for endpoint in OVERPASS_URLS:
            try:
                response = await client.post(endpoint, data={"data": query})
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
                    name = tags.get("name") or tags.get("name:uz") or tags.get("brand") or tags.get("operator")
                    if not name:
                        name = "Nomi ko‘rsatilmagan dorixona"
                    upsert_pharmacy({
                        "source": "osm", "source_id": f"{el.get('type')}:{el.get('id')}",
                        "name": name, "address": build_address(tags),
                        "region": tags.get("addr:state") or tags.get("addr:province") or tags.get("addr:region") or "",
                        "district": tags.get("addr:district") or tags.get("addr:county") or "",
                        "lat": float(lat), "lon": float(lon),
                        "phone": tags.get("contact:phone") or tags.get("phone") or "",
                        "opening_hours": tags.get("opening_hours") or "",
                        "website": tags.get("contact:website") or tags.get("website") or ""
                    })
                    imported += 1
                log_sync("OpenStreetMap Overpass", imported, "ok", endpoint)
                return imported
            except Exception as exc:
                errors.append(f"{endpoint}: {exc}")
                log.warning("Overpass endpoint failed: %s", exc)
                await asyncio.sleep(2)
    log_sync("OpenStreetMap Overpass", 0, "error", " | ".join(errors))
    raise RuntimeError("OSM bepul qidiruv serverlari hozir javob bermadi. Keyinroq qayta urinib ko‘ring.")

async def reverse_location(lat, lon):
    # Nominatim public service: use sparingly and respect its usage policy.
    try:
        async with httpx.AsyncClient(timeout=20, headers={"User-Agent": USER_AGENT}) as client:
            r = await client.get(NOMINATIM_URL, params={
                "format":"jsonv2", "lat":lat, "lon":lon,
                "zoom":10, "addressdetails":1, "accept-language":"uz,ru,en"
            })
            r.raise_for_status()
            a = r.json().get("address", {})
            region = a.get("state") or a.get("province") or a.get("region") or ""
            district = a.get("county") or a.get("city_district") or a.get("district") or a.get("city") or ""
            return clean(region), clean(district)
    except Exception as exc:
        log.warning("Nominatim reverse lookup failed: %s", exc)
        return "", ""

def get_stats():
    with db_connect() as con:
        total = con.execute("SELECT COUNT(*) FROM pharmacies").fetchone()[0]
        mapped = con.execute("SELECT COUNT(*) FROM pharmacies WHERE lat IS NOT NULL AND lon IS NOT NULL").fetchone()[0]
        osm = con.execute("SELECT COUNT(*) FROM pharmacies WHERE source='osm'").fetchone()[0]
        licensed = con.execute("SELECT COUNT(*) FROM pharmacies WHERE license<>''").fetchone()[0]
        regions = con.execute("SELECT COUNT(DISTINCT region) FROM pharmacies WHERE region<>''").fetchone()[0]
    return total, mapped, osm, licensed, regions

def is_admin(update):
    return bool(ADMIN_ID and update.effective_user and update.effective_user.id == ADMIN_ID)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [[KeyboardButton("📍 Joylashuvimni yuborish", request_location=True)]]
    await update.message.reply_text(
        "Assalomu alaykum! Ostoewell AI dorixona qidiruv botiga xush kelibsiz.\n\n"
        "Yaqin dorixonalarni topish uchun GPS joylashuvingizni o‘zingiz yuboring.\n"
        "Qidiruv tartibi: 10 km → 30 km → GPS aniqlagan viloyat.\n\n"
        "Ma’lumotlar bepul ochiq manbalardan olinadi. Telefon va ish vaqti faqat manbada mavjud bo‘lsa ko‘rsatiladi.",
        reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=True))

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start — dorixona qidirish\n/stats — baza statistikasi\n"
        "/yangilash — bepul OSM bazasini yangilash (admin)\n"
        "Rasmiy reyestr CSV/XLSX faylini admin botga hujjat sifatida yuborishi mumkin.")

async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    total, mapped, osm, licensed, regions = get_stats()
    await update.message.reply_text(
        f"📊 Dorixona bazasi\nJami yozuvlar: {total}\nGPS koordinatali: {mapped}\n"
        f"OpenStreetMap yozuvlari: {osm}\nLitsenziya raqami kiritilgan: {licensed}\n"
        f"Hudud nomi bor: {regions}")

async def admin_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("Bu buyruq faqat administrator uchun.")
        return
    await update.message.reply_text("🔄 Bepul OpenStreetMap bazasi yangilanmoqda. Katta so‘rov bo‘lgani uchun vaqt olishi mumkin...")
    try:
        count = await sync_overpass()
        total, mapped, osm, licensed, regions = get_stats()
        await update.message.reply_text(
            f"✅ Yangilash tugadi.\nManbadan olingan yozuvlar: {count}\n"
            f"Bazadagi jami: {total}\nKoordinatali: {mapped}")
    except Exception as exc:
        await update.message.reply_text(f"⚠️ Yangilash hozir amalga oshmadi.\n{clean(exc)[:500]}")

def parse_csv_bytes(content):
    text = content.decode("utf-8-sig", errors="replace")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    return list(csv.DictReader(io.StringIO(text), dialect=dialect))

def parse_xlsx_bytes(content):
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    ws = wb.active
    iterator = ws.iter_rows(values_only=True)
    headers = next(iterator, None)
    if not headers:
        return []
    keys = [clean(x).casefold() for x in headers]
    return [dict(zip(keys,row)) for row in iterator if row and any(x is not None for x in row)]

async def import_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    doc = update.message.document
    if not doc or not doc.file_name.lower().endswith((".csv",".xlsx")):
        await update.message.reply_text("CSV yoki XLSX fayl yuboring (masalan, rasmiy dorixonalar reyestri).")
        return
    await update.message.reply_text("📥 Fayl qabul qilindi, ma’lumotlar tekshirilmoqda...")
    try:
        tg_file = await doc.get_file()
        raw = bytes(await tg_file.download_as_bytearray())
        rows = parse_csv_bytes(raw) if doc.file_name.lower().endswith(".csv") else parse_xlsx_bytes(raw)
        count = 0
        for row in rows:
            low = {clean(k).casefold(): v for k,v in row.items()}
            def pick(*keys):
                for key in keys:
                    if key in low and clean(low[key]):
                        return low[key]
                return ""
            def number(value):
                try:
                    return float(str(value).strip().replace(",", ".")) if clean(value) else None
                except (TypeError, ValueError):
                    return None
            name = pick("name","nomi","dorixona","pharmacy","наименование","название","tashkilot nomi")
            if not name:
                continue
            license_no = pick("license","litsenziya","лицензия","license_number","litsenziya raqami")
            upsert_pharmacy({
                "source":"official_import" if license_no else "open_data_import",
                "source_id": clean(license_no) or None, "name":name,
                "address":pick("address","manzil","адрес","yuridik manzil"),
                "region":pick("region","viloyat","область","hudud"),
                "district":pick("district","tuman","район"),
                "lat":number(pick("lat","latitude","широта")),
                "lon":number(pick("lon","lng","longitude","долгота")),
                "phone":pick("phone","telefon","телефон"),
                "opening_hours":pick("opening_hours","ish vaqti","режим работы"),
                "website":pick("website","sayt","сайт"),
                "license":license_no
            })
            count += 1
        log_sync("Admin file import", count, "ok", doc.file_name)
        await update.message.reply_text(
            f"✅ Import tugadi.\nKo‘rib chiqilgan fayldagi yozuvlar: {len(rows)}\n"
            f"Qabul qilingan yozuvlar: {count}\n/stats orqali bazani ko‘ring.")
    except Exception as exc:
        log.exception("Import error")
        await update.message.reply_text(f"Faylni o‘qishda xatolik: {clean(exc)[:400]}")

def safe(value):
    return html.escape(clean(value), quote=True)

def format_pharmacy(row, distance=None):
    parts = [f"💊 <b>{safe(row['name'])}</b>"]
    if clean(row["address"]): parts.append(f"📍 {safe(row['address'])}")
    area = ", ".join(x for x in [clean(row["district"]),clean(row["region"])] if x)
    if area: parts.append(f"🗺 {safe(area)}")
    if distance is not None: parts.append(f"📏 {distance:.1f} km")
    if clean(row["phone"]): parts.append(f"☎️ {safe(row['phone'])}")
    if clean(row["opening_hours"]): parts.append(f"🕒 {safe(row['opening_hours'])}")
    if row["lat"] is not None and row["lon"] is not None:
        parts.append(f"🧭 <a href=\"https://www.google.com/maps?q={row['lat']},{row['lon']}\">Xaritada ko‘rish</a>")
    return "\n".join(parts)

async def send_long_results(message, heading, blocks):
    # Telegram message hard limit is 4096 characters; keep a safety margin.
    current = heading
    sent = 0
    for block in blocks:
        addition = "\n\n" + block
        if len(current) + len(addition) > 3800:
            await message.reply_text(current, parse_mode="HTML", disable_web_page_preview=True)
            sent += 1
            current = ""
        current += addition if current else block
    if current:
        await message.reply_text(current, parse_mode="HTML", disable_web_page_preview=True)
        sent += 1
    return sent

async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    loc = update.message.location
    if not loc:
        return
    await update.message.reply_text("📡 GPS joylashuvingiz bo‘yicha qidiryapman...")
    region, district = await reverse_location(loc.latitude, loc.longitude)
    with db_connect() as con:
        rows = con.execute("SELECT * FROM pharmacies WHERE lat IS NOT NULL AND lon IS NOT NULL").fetchall()
        all_rows = con.execute("SELECT * FROM pharmacies").fetchall()
    distances = [(haversine(loc.latitude,loc.longitude,float(r["lat"]),float(r["lon"])),r) for r in rows]
    distances.sort(key=lambda item:item[0])
    within10 = [(d,r) for d,r in distances if d <= 10]
    within30 = [(d,r) for d,r in distances if d <= 30]
    if within10:
        chosen, heading = within10, "📍 10 km ichidagi dorixonalar:"
    elif within30:
        chosen, heading = within30, "🔎 10 km ichida topilmadi. 30 km ichidagi dorixonalar:"
    else:
        gps_region = normalize_region(region)
        regional = []
        if gps_region:
            for r in all_rows:
                db_region = normalize_region(r["region"])
                if db_region and (gps_region in db_region or db_region in gps_region):
                    regional.append(r)
        if not regional:
            await update.message.reply_text(
                "30 km ichida koordinatasi bor dorixona topilmadi. GPS bo‘yicha viloyatni aniqlash yoki "
                "shu viloyat uchun bazada ma’lumot topilmadi. Baza ochiq manbalardagi mavjud yozuvlar bilan cheklangan.",
                reply_markup=ReplyKeyboardRemove())
            return
        regional.sort(key=lambda r:(clean(r["district"]).casefold(),clean(r["name"]).casefold()))
        heading = f"🌐 30 km ichida topilmadi. GPS hududi: {region or 'aniqlanmadi'}.\nViloyat bo‘yicha bazadagi dorixonalar:"
        await send_long_results(update.message, heading, [format_pharmacy(r) for r in regional])
        return
    await send_long_results(update.message, heading, [format_pharmacy(r,d) for d,r in chosen])
    if len(chosen) > MAX_RESULTS:
        await update.message.reply_text(
            f"Yaqinlik bo‘yicha {len(chosen)} ta natija topildi. Hozir eng yaqin {MAX_RESULTS} tasi ko‘rsatildi.")

async def scheduled_sync(context: ContextTypes.DEFAULT_TYPE):
    try:
        count = await sync_overpass()
        log.info("Scheduled OpenStreetMap sync finished: %s", count)
    except Exception as exc:
        log.warning("Scheduled sync failed: %s", exc)

async def post_init(app: Application):
    init_db()
    # Do not immediately launch a huge request on every deploy. First sync is /yangilash.
    app.job_queue.run_repeating(scheduled_sync, interval=SYNC_HOURS*3600, first=SYNC_HOURS*3600)

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Dorixona qidirish uchun /start ni bosing va GPS joylashuvingizni yuboring.")

def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN topilmadi. Railway Variables ichiga BOT_TOKEN kiriting.")
    init_db()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("yangilash", admin_sync))
    app.add_handler(MessageHandler(filters.Document.ALL, import_document))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    log.info("Ostoewell AI bot starting")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
