import asyncio
import logging
import os
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_CONTACT = os.getenv("ADMIN_CONTACT", "@wellnor_admin")

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN topilmadi! Environment Variables bo'limiga BOT_TOKEN qo'shing.")

logging.basicConfig(level=logging.INFO)
dp = Dispatcher()

def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Osteowell haqida"), KeyboardButton(text="Qo'llanilishi")],
            [KeyboardButton(text="Buyurtma berish"), KeyboardButton(text="Aloqa")],
        ],
        resize_keyboard=True,
    )

@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Assalomu alaykum! WellNor Osteowell rasmiy botiga xush kelibsiz.\n\n"
        "Kerakli bo'limni tanlang:",
        reply_markup=main_menu(),
    )

@dp.message(F.text == "Osteowell haqida")
async def about_product(message: Message) -> None:
    await message.answer(
        "WellNor Osteowell — bo'g'im va suyak salomatligini qo'llab-quvvatlash uchun mo'ljallangan mahsulot.\n\n"
        "Bu matnni o'zingizning rasmiy mahsulot tavsifingiz bilan almashtirishingiz mumkin."
    )

@dp.message(F.text == "Qo'llanilishi")
async def usage_info(message: Message) -> None:
    await message.answer(
        "Qo'llash tartibi va tarkibi bo'yicha ma'lumotni shu yerga kiriting.\n"
        "Muhim: ishlatishdan oldin mutaxassis bilan maslahatlashing."
    )

@dp.message(F.text == "Buyurtma berish")
async def order_info(message: Message) -> None:
    await message.answer(
        "Buyurtma berish uchun ism-familiyangiz va telefon raqamingizni yozib yuboring "
        f"yoki operator bilan bog'laning: {ADMIN_CONTACT}"
    )

@dp.message(F.text == "Aloqa")
async def contact_info(message: Message) -> None:
    await message.answer(f"Operator bilan bog'lanish: {ADMIN_CONTACT}")

@dp.message()
async def fallback_handler(message: Message) -> None:
    await message.answer(
        "Rahmat! Xabaringiz qabul qilindi. Tez orada mutaxassisimiz javob beradi.\n"
        "Menyuga qaytish uchun tugmalardan foydalaning.",
        reply_markup=main_menu(),
    )

async def main() -> None:
    bot = Bot(token=BOT_TOKEN)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
