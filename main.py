import os
import re
import time
import random
import string
import logging
from datetime import datetime, timezone, timedelta
from aiohttp import web
import aiohttp
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# --- الإعدادات الأساسية ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")
CHANNEL_ID = os.getenv("CHANNEL_ID")
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/ShadowMail_Channel")

# آيدي الأدمن المحدد من الصورة
ADMIN_IDS = {2127744940}
env_admins = os.getenv("ADMIN_IDS", "")
if env_admins.strip():
    for part in env_admins.split(","):
        part = part.strip()
        if part.isdigit():
            ADMIN_IDS.add(int(part))

EMAIL_TTL_SECONDS = 3600  # مدة البريد العشوائي: ساعة واحدة (3600 ثانية)

if RENDER_EXTERNAL_URL and RENDER_EXTERNAL_URL.endswith("/"):
    RENDER_EXTERNAL_URL = RENDER_EXTERNAL_URL[:-1]

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

# --- الهياكل التخزينية في الذاكرة ---
# users_store[user_id] = {"active": email, "emails": {email: {"password": ..., "token": ..., "expires_at": float, "created_at": float}}}
users_store = {}
# active_emails_registry[email] = {"owner_id": int, "expires_at": float}
active_emails_registry = {}
known_users = set()


class AdminStates(StatesGroup):
    waiting_for_channel_post = State()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def cleanup_expired_emails():
    """تنظيف البريدات المنتهية وإتاحتها من جديد"""
    now = time.time()
    expired_list = [
        email for email, info in active_emails_registry.items()
        if info["expires_at"] <= now
    ]
    for email in expired_list:
        info = active_emails_registry.pop(email, None)
        if info:
            owner_id = info.get("owner_id")
            user_rec = users_store.get(owner_id)
            if user_rec:
                user_rec["emails"].pop(email, None)
                if user_rec.get("active") == email:
                    user_rec["active"] = None


def format_remaining_time(expires_at: float) -> str:
    remaining = int(expires_at - time.time())
    if remaining <= 0:
        return "منتهي"
    mins, secs = divmod(remaining, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours} ساعة و {mins} دقيقة"
    return f"{mins} دقيقة و {secs} ثانية"


def format_expiry_clock(expires_at: float) -> str:
    dt = datetime.fromtimestamp(expires_at, tz=timezone(timedelta(hours=2)))
    return dt.strftime("%I:%M %p")


def extract_otp_code(subject: str, body: str) -> str | None:
    """استخراج رمز تحقق محتمل (4 إلى 8 أرقام) مع تجنب السنوات الشائعة"""
    combined = f"{subject or ''}\n{body or ''}"
    matches = re.findall(r"(?<!\d)(\d{4,8})(?!\d)", combined)
    for code in matches:
        if code not in {"2024", "2025", "2026", "2027"}:
            return code
    return matches[0] if matches else None


def get_user_record(user_id: int) -> dict:
    cleanup_expired_emails()
    if user_id not in users_store:
        users_store[user_id] = {"active": None, "emails": {}}
    return users_store[user_id]


# --- قوائم الأزرار ---
def main_menu_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="✉️ إنشاء بريد مؤقت (ساعة)", callback_data="create_email")],
        [
            InlineKeyboardButton(text="📥 صندوق الوارد", callback_data="check_inbox"),
            InlineKeyboardButton(text="📚 بريداتي المحفوظة", callback_data="saved_emails"),
        ],
        [
            InlineKeyboardButton(text="ℹ️ التعليمات", callback_data="help_info"),
            InlineKeyboardButton(text="📢 القناة", url=CHANNEL_URL),
        ],
    ]
    if is_admin(user_id):
        rows.append([InlineKeyboardButton(text="🛠️ لوحة تحكم الأدمن", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def active_email_keyboard(email: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📥 فحص صندوق الوارد", callback_data="check_inbox")],
            [
                InlineKeyboardButton(text="⏳ تجديد ساعة", callback_data=f"renew_email:{email}"),
                InlineKeyboardButton(text="🗑️ حذف وإطلاق البريد", callback_data=f"delete_email:{email}"),
            ],
            [
                InlineKeyboardButton(text="✨ بريد عشوائي جديد", callback_data="create_email"),
                InlineKeyboardButton(text="🏠 الرئيسية", callback_data="back_main"),
            ],
        ]
    )


def error_keyboard(retry_callback: str = "create_email") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 إعادة المحاولة", callback_data=retry_callback)],
            [InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main")],
        ]
    )


def admin_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📣 إرسال رسالة للقناة", callback_data="admin_send_channel")],
            [InlineKeyboardButton(text="📊 إحصائيات البوت", callback_data="admin_stats")],
            [InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main")],
        ]
    )


# --- التحقق من الاشتراك ---
async def is_subscribed(user_id: int) -> bool:
    if is_admin(user_id) or not CHANNEL_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in {"creator", "administrator", "member"}
    except Exception as e:
        logging.error(f"Subscription check error: {e}")
        return False


def subscription_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 انضم إلى القناة", url=CHANNEL_URL)],
            [InlineKeyboardButton(text="✅ تحقق من الاشتراك", callback_data="check_sub")],
        ]
    )


async def render_main_menu(target: types.Message | types.CallbackQuery, edit: bool = False):
    user = target.from_user
    known_users.add(user.id)
    text = (
        "🚀 <b>أهلاً بك في بوت Shadow Mail</b>\n\n"
        "🛡️ <b>المزايا المتاحة:</b>\n"
        "• بريد مؤقت فوري صالح لمدة <b>ساعة كاملة</b> مع عداد وتجديد.\n"
        "• حصرية البريد: لا يُمنح لغيرك أثناء تفعيله أو حجزه.\n"
        "• استخراج تلقائي لأكواد التفعيل (OTP) وحفظ بريداتك.\n\n"
        "👇 <b>اختر من القائمة أدناه للبدء:</b>"
    )
    markup = main_menu_keyboard(user.id)
    if edit and isinstance(target, types.CallbackQuery) and target.message:
        await target.message.edit_text(text, reply_markup=markup)
    elif isinstance(target, types.CallbackQuery) and target.message:
        await target.message.answer(text, reply_markup=markup)
    elif isinstance(target, types.Message):
        await target.answer(text, reply_markup=markup)


# --- أوامر البداية ---
@dp.message(CommandStart())
async def start_command(message: types.Message, state: FSMContext):
    await state.clear()
    known_users.add(message.from_user.id)
    if not await is_subscribed(message.from_user.id):
        welcome_text = (
            "🚀 <b>أهلاً بك في بوت Shadow Mail</b>\n\n"
            "🛡️ احمِ بريدك الأساسي واستقبل رسائل التفعيل بسرعة وخصوصية.\n"
            "⚠️ <b>للاستخدام، يرجى الاشتراك في القناة أولاً ثم الضغط على تحقق:</b>"
        )
        await message.answer(welcome_text, reply_markup=subscription_keyboard())
        return
    await render_main_menu(message, edit=False)


@dp.callback_query(F.data == "check_sub")
async def check_sub_callback(callback: types.CallbackQuery):
    if await is_subscribed(callback.from_user.id):
        await callback.answer("✅ تم التحقق من اشتراكك بنجاح")
        await render_main_menu(callback, edit=True)
    else:
        await callback.answer("❌ لم يتم رصد اشتراكك بعد. اشترك في القناة ثم أعد التحقق.", show_alert=True)


@dp.callback_query(F.data == "back_main")
async def back_main_callback(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not await is_subscribed(callback.from_user.id):
        await callback.message.edit_text(
            "⚠️ <b>يجب الاشتراك في القناة أولاً لاستخدام البوت:</b>",
            reply_markup=subscription_keyboard(),
        )
        return
    await render_main_menu(callback, edit=True)


@dp.callback_query(F.data == "help_info")
async def help_info_callback(callback: types.CallbackQuery):
    text = (
        "ℹ️ <b>تعليمات استخدام Shadow Mail</b>\n\n"
        "1️⃣ اضغط <b>إنشاء بريد مؤقت</b> لتوليد عنوان فريد صالح لمدة <b>60 دقيقة</b>.\n"
        "2️⃣ كل بريد يبقى محجوزاً لك وحدك؛ ولا يُمنح لشخص آخر إلا بعد حذفه أو انتهاء وقته.\n"
        "3️⃣ استخدم <b>تجديد ساعة</b> لتمديد صلاحية البريد ساعة إضافية قبل انتهائه.\n"
        "4️⃣ اضغط <b>فحص صندوق الوارد</b> لاستقبال الرسائل واستخراج كود التحقق تلقائياً."
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🏠 العودة للقائمة", callback_data="back_main")]]
    )
    await callback.message.edit_text(text, reply_markup=kb)


# --- إنشاء بريد غير مكرر عبر Mail.tm ---
async def generate_unique_mailtm_account(user_id: int) -> dict | None:
    cleanup_expired_emails()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.get("https://api.mail.tm/domains") as resp:
            if resp.status != 200:
                return None
            domains = await resp.json()
            members = domains.get("hydra:member") or []
            if not members:
                return None
            domain = members[0]["domain"]

        for _ in range(10):
            username = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
            email = f"{username}@{domain}"

            # ضمان عدم استخدام العنوان من قبل شخص آخر حالياً
            if email in active_emails_registry:
                continue

            password = "".join(random.choices(string.ascii_letters + string.digits, k=14))
            payload = {"address": email, "password": password}

            async with session.post("https://api.mail.tm/accounts", json=payload) as acc_resp:
                if acc_resp.status not in (200, 201):
                    continue

            async with session.post("https://api.mail.tm/token", json=payload) as tok_resp:
                if tok_resp.status != 200:
                    continue
                tok_data = await tok_resp.json()
                token = tok_data.get("token")
                if not token:
                    continue

            now = time.time()
            expires_at = now + EMAIL_TTL_SECONDS
            entry = {
                "email": email,
                "password": password,
                "token": token,
                "created_at": now,
                "expires_at": expires_at,
            }
            active_emails_registry[email] = {"owner_id": user_id, "expires_at": expires_at}
            return entry

    return None


def format_email_card(entry: dict) -> str:
    remaining_str = format_remaining_time(entry["expires_at"])
    expiry_clock = format_expiry_clock(entry["expires_at"])
    return (
        "✅ <b>البريد المؤقت جاهز ونشط</b>\n\n"
        f"📧 <b>العنوان:</b> <code>{entry['email']}</code>\n"
        "<i>(اضغط على العنوان لنسخه)</i>\n\n"
        f"⏳ <b>المدة المتبقية:</b> {remaining_str}\n"
        f"🕒 <b>ينتهي الساعة:</b> {expiry_clock}\n"
        "🔒 <b>الحالة:</b> محجوز لك فقط ولا يُمنح لغيرك أثناء صلاحيته."
    )


@dp.callback_query(F.data == "create_email")
async def create_email_callback(callback: types.CallbackQuery):
    if not await is_subscribed(callback.from_user.id):
        await callback.answer("❌ اشترك في القناة أولاً!", show_alert=True)
        return

    await callback.message.edit_text("⏳ <i>جاري توليد بريد مؤقت حصري لك...</i>")

    entry = await generate_unique_mailtm_account(callback.from_user.id)
    if not entry:
        err_text = (
            "⚠️ <b>تعذر إنشاء البريد حالياً</b>\n"
            "السبب المحتمل: ضغط مؤقت على مزود البريد الخارجي.\n"
            "الحل: أعد المحاولة بعد قليل."
        )
        await callback.message.edit_text(err_text, reply_markup=error_keyboard("create_email"))
        return

    rec = get_user_record(callback.from_user.id)
    email = entry["email"]
    rec["emails"][email] = entry
    rec["active"] = email

    await callback.message.edit_text(
        format_email_card(entry),
        reply_markup=active_email_keyboard(email),
    )


# --- تجديد وقت البريد (ساعة إضافية) ---
@dp.callback_query(F.data.startswith("renew_email:"))
async def renew_email_callback(callback: types.CallbackQuery):
    email = callback.data.split(":", 1)[1]
    rec = get_user_record(callback.from_user.id)
    entry = rec["emails"].get(email)

    if not entry:
        await callback.answer("⚠️ هذا البريد منتهٍ أو غير موجود.", show_alert=True)
        return

    new_expiry = time.time() + EMAIL_TTL_SECONDS
    entry["expires_at"] = new_expiry
    active_emails_registry[email] = {
        "owner_id": callback.from_user.id,
        "expires_at": new_expiry,
    }
    rec["active"] = email

    await callback.answer("⏳ تم تجديد صلاحية البريد لمدة ساعة إضافية!")
    await callback.message.edit_text(
        format_email_card(entry),
        reply_markup=active_email_keyboard(email),
    )


# --- حذف البريد وإطلاقه لإمكانية استخدامه لاحقاً ---
@dp.callback_query(F.data.startswith("delete_email:"))
async def delete_email_callback(callback: types.CallbackQuery):
    email = callback.data.split(":", 1)[1]
    rec = get_user_record(callback.from_user.id)

    rec["emails"].pop(email, None)
    if rec.get("active") == email:
        rec["active"] = None

    reg = active_emails_registry.get(email)
    if reg and reg.get("owner_id") == callback.from_user.id:
        active_emails_registry.pop(email, None)

    await callback.answer("🗑️ تم حذف البريد وتحريره.")
    await render_main_menu(callback, edit=True)


# --- بريداتي المحفوظة ---
@dp.callback_query(F.data == "saved_emails")
async def saved_emails_callback(callback: types.CallbackQuery):
    if not await is_subscribed(callback.from_user.id):
        await callback.answer("❌ اشترك في القناة أولاً!", show_alert=True)
        return

    rec = get_user_record(callback.from_user.id)
    emails_map = rec["emails"]

    if not emails_map:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✉️ إنشاء بريد جديد", callback_data="create_email")],
                [InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main")],
            ]
        )
        await callback.message.edit_text(
            "📭 <b>لا توجد بريدات نشطة محفوظة حالياً</b>\n"
            "أنشئ بريداً جديداً لتظهر هنا مع عداد الوقت المتبقي.",
            reply_markup=kb,
        )
        return

    lines = ["📚 <b>بريداتك المحفوظة النشطة:</b>\n"]
    buttons = []
    for email, entry in emails_map.items():
        rem = format_remaining_time(entry["expires_at"])
        lines.append(f"• <code>{email}</code> — ⏳ {rem}")
        buttons.append(
            [InlineKeyboardButton(text=f"فتح: {email}", callback_data=f"select_email:{email}")]
        )

    buttons.append([InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main")])
    await callback.message.edit_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("select_email:"))
async def select_email_callback(callback: types.CallbackQuery):
    email = callback.data.split(":", 1)[1]
    rec = get_user_record(callback.from_user.id)
    entry = rec["emails"].get(email)

    if not entry:
        await callback.answer("⚠️ انتهت صلاحية هذا البريد أو تم حذفه.", show_alert=True)
        await saved_emails_callback(callback)
        return

    rec["active"] = email
    await callback.message.edit_text(
        format_email_card(entry),
        reply_markup=active_email_keyboard(email),
    )


# --- فحص صندوق الوارد ---
@dp.callback_query(F.data == "check_inbox")
async def check_inbox_callback(callback: types.CallbackQuery):
    if not await is_subscribed(callback.from_user.id):
        await callback.answer("❌ اشترك في القناة أولاً!", show_alert=True)
        return

    rec = get_user_record(callback.from_user.id)
    active_email = rec.get("active")
    entry = rec["emails"].get(active_email) if active_email else None

    if not entry:
        await callback.answer("⚠️ لا يوجد بريد نشط حالياً. أنشئ بريداً أولاً.", show_alert=True)
        return

    headers = {"Authorization": f"Bearer {entry['token']}"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get("https://api.mail.tm/messages", headers=headers) as resp:
                if resp.status != 200:
                    await callback.answer("⚠️ تعذر الوصول لصندوق الوارد. جدد البريد أو أنشئ جديداً.", show_alert=True)
                    return
                messages_data = await resp.json()

            total = messages_data.get("hydra:totalItems", 0)
            if total == 0:
                rem = format_remaining_time(entry["expires_at"])
                await callback.answer(f"📭 الوارد فارغ حالياً (المتبقي: {rem})", show_alert=True)
                return

            latest_msg = messages_data["hydra:member"][0]
            msg_id = latest_msg["id"]
            async with session.get(f"https://api.mail.tm/messages/{msg_id}", headers=headers) as m_resp:
                if m_resp.status != 200:
                    await callback.answer("⚠️ تعذر قراءة نص الرسالة، حاول مجدداً.", show_alert=True)
                    return
                msg_data = await m_resp.json()
    except Exception as e:
        logging.error(f"Inbox fetch error: {e}")
        await callback.answer("⚠️ خطأ شبكة أثناء جلب الرسائل، حاول بعد قليل.", show_alert=True)
        return

    sender = (msg_data.get("from") or {}).get("address", "غير معروف")
    subject = msg_data.get("subject") or "(بدون عنوان)"
    body = msg_data.get("text") or "لا يوجد محتوى نصي صريح في هذه الرسالة."
    otp_code = extract_otp_code(subject, body)

    if len(body) > 950:
        body = body[:950] + "\n\n...(تم اختصار باقي النص)"

    otp_line = f"🔑 <b>كود التفعيل المكتشف:</b> <code>{otp_code}</code>\n\n" if otp_code else ""
    inbox_text = (
        "📩 <b>رسالة جديدة في صندوق الوارد</b>\n"
        f"📧 <b>البريد:</b> <code>{entry['email']}</code>\n"
        f"👤 <b>المرسل:</b> {sender}\n"
        f"📝 <b>الموضوع:</b> {subject}\n\n"
        f"{otp_line}"
        f"<b>المحتوى:</b>\n<code>{body}</code>"
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 تحديث الرسائل", callback_data="check_inbox")],
            [
                InlineKeyboardButton(text="⏳ تجديد ساعة", callback_data=f"renew_email:{entry['email']}"),
                InlineKeyboardButton(text="🏠 الرئيسية", callback_data="back_main"),
            ],
        ]
    )

    await callback.message.answer(inbox_text, reply_markup=kb)
    await callback.answer("✅ تم جلب أحدث رسالة")


# --- لوحة تحكم الأدمن (إرسال رسائل للقناة + إحصائيات) ---
@dp.callback_query(F.data == "admin_panel")
async def admin_panel_callback(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ هذا القسم مخصص للأدمن فقط.", show_alert=True)
        return

    await callback.message.edit_text(
        "🛠️ <b>لوحة تحكم الأدمن — Shadow Mail</b>\n\n"
        "اختر الإجراء المطلوب من الأزرار أدناه:",
        reply_markup=admin_panel_keyboard(),
    )


@dp.callback_query(F.data == "admin_stats")
async def admin_stats_callback(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ هذا القسم مخصص للأدمن فقط.", show_alert=True)
        return

    cleanup_expired_emails()
    stats_text = (
        "📊 <b>إحصائيات البوت الحالية</b>\n\n"
        f"• المستخدمون المسجلون في الجلسة: <b>{len(known_users)}</b>\n"
        f"• البريدات النشطة المحجوزة الآن: <b>{len(active_emails_registry)}</b>\n"
        f"• القناة المضبوطة: <code>{CHANNEL_ID or 'غير محدد'}</code>"
    )
    await callback.message.edit_text(stats_text, reply_markup=admin_panel_keyboard())


@dp.callback_query(F.data == "admin_send_channel")
async def admin_send_channel_start(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ هذا القسم مخصص للأدمن فقط.", show_alert=True)
        return

    if not CHANNEL_ID:
        await callback.answer("⚠️ متغير CHANNEL_ID غير مضبوط في إعدادات السيرفر.", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_channel_post)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ إلغاء", callback_data="admin_panel")]]
    )
    await callback.message.edit_text(
        "📣 <b>إرسال رسالة إلى القناة</b>\n\n"
        "أرسل الآن نص الرسالة التي تريد نشرها في القناة عبر البوت (يدعم تنسيق HTML):",
        reply_markup=kb,
    )


@dp.message(AdminStates.waiting_for_channel_post)
async def admin_publish_to_channel(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return

    if not message.text:
        await message.answer("⚠️ يرجى إرسال نص واضح لنشره في القناة.")
        return

    try:
        await bot.send_message(chat_id=CHANNEL_ID, text=message.text)
        await state.clear()
        await message.answer(
            "✅ <b>تم نشر الرسالة في القناة بنجاح.</b>",
            reply_markup=admin_panel_keyboard(),
        )
    except Exception as e:
        logging.error(f"Channel post error: {e}")
        await message.answer(
            "❌ <b>فشل إرسال الرسالة إلى القناة</b>\n"
            "تأكد من أن البوت مشرف في القناة وله صلاحية إرسال الرسائل، وأن CHANNEL_ID صحيح.",
            reply_markup=admin_panel_keyboard(),
        )


# --- سيرفر الويب والـ Webhook ---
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
    app.router.add_get("/", handle_ping)

    dp.startup.register(on_startup)

    webhook_path = "/webhook"
    webhook_requests_handler = SimpleRequestHandler(dispatcher=dp, bot=bot)
    webhook_requests_handler.register(app, path=webhook_path)
    setup_application(app, dp, bot=bot)

    port = int(os.getenv("PORT", 8080))
    web.run_app(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
