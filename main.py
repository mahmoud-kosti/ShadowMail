import asyncio
import os
import logging
import aiohttp
import random
import string
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# --- الإعدادات الأساسية ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")
CHANNEL_ID = os.getenv("CHANNEL_ID")

# التأكد من عدم وجود شرطة مائلة في نهاية الرابط (مهم جداً)
if RENDER_EXTERNAL_URL and RENDER_EXTERNAL_URL.endswith("/"):
    RENDER_EXTERNAL_URL = RENDER_EXTERNAL_URL[:-1]

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
user_data = {}

# --- دالة التحقق من الاشتراك ---
async def is_subscribed(user_id: int) -> bool:
    if not CHANNEL_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in ["creator", "administrator", "member"]
    except Exception as e:
        logging.error(f"Error checking subscription: {e}")
        return False

# --- رسالة الترحيب (Start) ---
@dp.message(CommandStart())
async def start_command(message: types.Message):
    welcome_text = (
        "🚀 <b>أهلاً بك في بوت Shadow Mail!</b>\n\n"
        "🛡️ <b>لماذا تستخدم هذا البوت؟</b>\n"
        "• حماية خصوصيتك بنسبة 100%.\n"
        "• استقبال رسائل التفعيل والأكواد فوراً.\n"
        "• لا يحتاج إلى تسجيل أو بيانات شخصية.\n\n"
        "⚠️ <b>للاستخدام، يجب عليك الاشتراك في قناتنا أولاً:</b>"
    )
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 انضم إلى القناة", url="https://t.me/ShadowMail_Channel")],
        [InlineKeyboardButton(text="✅ تحقق من الاشتراك", callback_data="check_sub")]
    ])
    await message.answer(welcome_text, reply_markup=keyboard)

# --- زر التحقق من الاشتراك ---
@dp.callback_query(F.data == "check_sub")
async def check_sub_callback(callback: types.CallbackQuery):
    if await is_subscribed(callback.from_user.id):
        main_keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✉️ إنشاء بريد جديد", callback_data="create_email")],
            [InlineKeyboardButton(text="📚 بريداتي المحفوظة", callback_data="saved_emails")]
        ])
        await callback.message.edit_text(
            "✅ <b>تم التحقق بنجاح!</b>\n\nيمكنك الآن إنشاء بريدك المؤقت بضغطة زر.",
            reply_markup=main_keyboard
        )
    else:
        await callback.answer("❌ يجب عليك الاشتراك في القناة أولاً!", show_alert=True)

# --- دالة إنشاء إيميل (Mail.tm API) ---
async def create_temp_email():
    async with aiohttp.ClientSession() as session:
        async with session.get("https://api.mail.tm/domains") as resp:
            domains = await resp.json()
            domain = domains['hydra:member'][0]['domain']

        username = ''.join(random.choices(string.ascii_lowercase + string.digits, k=10))
        email = f"{username}@{domain}"
        password = "ShadowMailPassword123"

        payload = {"address": email, "password": password}
        async with session.post("https://api.mail.tm/accounts", json=payload) as resp:
            if resp.status not in [200, 201]:
                return None, None, None

        async with session.post("https://api.mail.tm/token", json=payload) as resp:
            token_data = await resp.json()
            token = token_data['token']
            
        return email, password, token

# --- إنشاء الإيميل للمستخدم ---
@dp.callback_query(F.data == "create_email")
async def create_email_callback(callback: types.CallbackQuery):
    if not await is_subscribed(callback.from_user.id):
        return await callback.answer("❌ اشترك في القناة أولاً!", show_alert=True)
        
    await callback.message.edit_text("⏳ <i>جاري توليد بريدك المؤقت...</i>")
    
    email, password, token = await create_temp_email()
    
    if not email:
        return await callback.message.edit_text("⚠️ السيرفر مشغول حالياً، جرب تاني بعد قليل.")
        
    user_data[callback.from_user.id] = {'email': email, 'token': token}
    
    email_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📥 فحص صندوق الوارد", callback_data="check_inbox")],
        [InlineKeyboardButton(text="🗑️ حذف وتغيير البريد", callback_data="create_email")]
    ])
    
    text = (
        "✅ <b>تم إنشاء بريدك بنجاح!</b>\n\n"
        f"📧 بريدك هو: <code>{email}</code>\n"
        "<i>(اضغط على البريد لنسخه)</i>\n\n"
        "👇 استخدم الزر بالأسفل لفحص الرسائل."
    )
    await callback.message.edit_text(text, reply_markup=email_keyboard)

# --- فحص صندوق الوارد ---
@dp.callback_query(F.data == "check_inbox")
async def check_inbox_callback(callback: types.CallbackQuery):
    user_info = user_data.get(callback.from_user.id)
    if not user_info:
        return await callback.answer("⚠️ ليس لديك بريد نشط. أنشئ بريداً أولاً.", show_alert=True)
        
    token = user_info['token']
    headers = {"Authorization": f"Bearer {token}"}
    
    async with aiohttp.ClientSession() as session:
        async with session.get("https://api.mail.tm/messages", headers=headers) as resp:
            if resp.status != 200:
                return await callback.answer("⚠️ حدث خطأ، جرب إنشاء بريد جديد.", show_alert=True)
            messages = await resp.json()
            
    if messages['hydra:totalItems'] == 0:
        return await callback.answer("📭 صندوق الوارد فارغ.. انتظر وصول أي رسالة!", show_alert=True)
        
    latest_msg = messages['hydra:member'][0]
    msg_id = latest_msg['id']
    
    async with aiohttp.ClientSession() as session:
        async with session.get(f"https://api.mail.tm/messages/{msg_id}", headers=headers) as resp:
            msg_data = await resp.json()
            
    sender = msg_data['from']['address']
    subject = msg_data['subject']
    body = msg_data['text'] if msg_data['text'] else "لا يوجد نص، قد تكون الرسالة تحتوي على HTML فقط."
    if len(body) > 1000:
        body = body[:1000] + "\n\n...(تم اختصار الرسالة)"
        
    inbox_text = (
        f"📩 <b>وصلتك رسالة جديدة!</b>\n\n"
        f"👤 <b>من:</b> {sender}\n"
        f"📝 <b>الموضوع:</b> {subject}\n\n"
        f"<b>المحتوى:</b>\n<code>{body}</code>"
    )
    
    back_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 تحديث الرسائل", callback_data="check_inbox")],
        [InlineKeyboardButton(text="⬅️ رجوع", callback_data="check_sub")]
    ])
    
    await callback.message.answer(inbox_text, reply_markup=back_keyboard)
    await callback.answer("✅ تم جلب أحدث رسالة!")

# --- سيرفر الويب (لـ Render) ---
async def handle_ping(request):
    return web.Response(text="Shadow Mail Bot is Running!")

async def on_startup(bot: Bot):
    if not RENDER_EXTERNAL_URL:
        logging.error("RENDER_EXTERNAL_URL is missing!")
        return
    webhook_url = f"{RENDER_EXTERNAL_URL}/webhook"
    await bot.set_webhook(url=webhook_url, drop_pending_updates=True)
    logging.info(f"Webhook set to: {webhook_url}")

def main():
    logging.basicConfig(level=logging.INFO)
    app = web.Application()
    
    # مسار لـ UptimeRobot
    app.router.add_get("/", handle_ping)
    
    # تسجيل الـ Webhook عند بدء التشغيل
    dp.startup.register(on_startup)
    
    # إعداد الـ Webhook بشكل صحيح
    webhook_path = "/webhook"
    webhook_requests_handler = SimpleRequestHandler(dispatcher=dp, bot=bot)
    webhook_requests_handler.register(app, path=webhook_path)
    setup_application(app, dp, bot=bot)
    
    port = int(os.getenv("PORT", 8080))
    web.run_app(app, host="0.0.0.0", port=port)

if __name__ == "__main__":
    main()
