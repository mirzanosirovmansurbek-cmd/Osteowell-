import os
import asyncio
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from google.generativeai import GenerativeModel

# Bot tokenini kiriting
BOT_TOKEN = "TOKENINGIZNI_SHU_YERGA_YAZING"

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Rasmiy ma'lumotlar matni
BOT_INFO = (
    "Osteowell - bo'g'imlar va suyaklar salomatligi uchun innovatsion yechim.\n\n"
    "Ushbu bot bo'g'imlar og'riqlari, suyak to'qimalarini tiklash va profilaktika qoidalari bo'yicha aniq ma'lumotlar va Gemini API asosida maslahatlar beradi."
)

@dp.message(Command("start"))
async def start_handler(message: types.Message):
    await message.answer(BOT_INFO)

async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == '__main__':
    asyncio.run(main())
