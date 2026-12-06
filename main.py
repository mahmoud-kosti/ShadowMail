import asyncio
from datetime import datetime, timedelta, timezone
from html import unescape
import logging
import os
import random
import re
import string
import time

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# --- الإعدادات الأساسية ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")
CHANNEL_ID = os.getenv("CHANNEL_ID")
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/ShadowMail_Channel")

# قراءة آيديات الأدمن من متغيرات البيئة في Render فقط
ADMIN_IDS: set[int] = {
    int(part.strip())
    for part in os.getenv("ADMIN_IDS", "").split(",")
    if part.strip().isdigit()
}

EMAIL_DURATION_SECONDS = 3600  # ساعة واحدة كاملة (60 دقيقة)
MAX_CHANNEL_STRIKES = 2  # عدد المحاولات قبل الحظر التلقائي

if RENDER_EXTERNAL_URL and RENDER_EXTERNAL_URL.endswith("/"):
    RENDER_EXTERNAL_URL = RENDER_EXTERNAL_URL[:-1]

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing!")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

# --- التخزين في الذاكرة ---
users_store: dict[int, dict] = {}
active_emails_registry: dict[str, dict] = {}
known_users: set[int] = set()
banned_users: set[int] = set()
channel_strikes: dict[int, int] = {}
live_timer_tasks: dict[tuple[int, int], asyncio.Task] = {}


class AdminStates(StatesGroup):
    waiting_for_channel_post = State()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def cleanup_expired_emails() -> None:
    now = time.time()
    expired = [e for e, info in active_emails_registry.items() if info["expires_at"] <= now]
    for email in expired:
        info = active_emails_registry.pop(email, None)
        if info:
            owner_id = info.get("owner_id")
            rec = users_store.get(owner_id) if owner_id is not None else None
            if rec:
                rec["emails"].pop(email, None)
                if rec.get("active") == email:
                    rec["active"] = None


def format_countdown(expires_at: float) -> str:
    rem = max(0, int(expires_at - time.time()))
    hrs, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"


def format_end_clock(expires_at: float) -> str:
    dt = datetime.fromtimestamp(expires_at, tz=timezone(timedelta(hours=2)))
    return dt.strftime("%I:%M:%S %p")


def html_to_readable_text(html_content: str) -> str:
    if not html_content:
        return ""
    cleaned = re.sub(r"<(style|script)[^>]*>.*?</\1>", "", html_content, flags=re.S | re.I)
    cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"</(p|div|tr|li|h[1-6])>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = unescape(cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def extract_otp(subject: str, body: str) -> str | None:
    text = f"{subject or ''}\n{body or ''}"
    matches = re.findall(r"(?<!\d)(\d{4,8})(?!\d)", text)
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
def join_channel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✨ انضم إلى القناة الآن", url=CHANNEL_URL)],
            [InlineKeyboardButton(text="💫 تحقق من اشتراكي", callback_data="verify_join")],
        ]
    )


def main_menu_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="✉️ إنشاء بريد جديد (ساعة)", callback_data="create_email")],
        [
            InlineKeyboardButton(text="🔄 Refresh الوارد والوقت", callback_data="refresh_all"),
            InlineKeyboardButton(text="📚 بريداتي", callback_data="saved_emails"),
        ],
        [
            InlineKeyboardButton(text="🌟 عن البوت", callback_data="about_bot"),
            InlineKeyboardButton(text="📢 قناتنا", url=CHANNEL_URL),
        ],
    ]
    if is_admin(user_id):
        rows.append([InlineKeyboardButton(text="🎛️ لوحة الأدمن", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def email_card_keyboard(email: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔄 Refresh (فحص الرسائل + تحديث العداد)",
                    callback_data=f"refresh_email:{email}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔁 إعادة ضبط الساعة (ساعة جديدة)",
                    callback_data=f"reset_timer:{email}",
                ),
                InlineKeyboardButton(text="🗑️ حذف البريد", callback_data=f"delete_email:{email}"),
            ],
            [
                InlineKeyboardButton(text="🎲 بريد عشوائي آخر", callback_data="create_email"),
                InlineKeyboardButton(text="🏠 القائمة", callback_data="back_main"),
            ],
        ]
    )


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📣 إرسال رسالة للقناة", callback_data="admin_post_channel")],
            [InlineKeyboardButton(text="📈 إحصائيات البوت", callback_data="admin_stats")],
            [InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main")],
        ]
    )


# --- التحقق الحقيقي من الاشتراك والحظر ---
async def check_real_subscription(user_id: int) -> bool:
    if is_admin(user_id) or not CHANNEL_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in {"creator", "administrator", "member", "restricted"}
    except Exception as e:
        logging.error(f"Subscription check error for {user_id}: {e}")
        return False


async def enforce_access(event: types.Message | types.CallbackQuery) -> bool:
    user = event.from_user
    if not user:
        return False
    user_id = user.id
    known_users.add(user_id)

    if is_admin(user_id):
        return True

    if user_id in banned_users:
        msg = "🚫 <b>تم حظرك من استخدام البوت</b> بسبب مغادرة القناة وتكرار المحاولة بدون اشتراك."
        if isinstance(event, types.CallbackQuery):
            await event.answer("🚫 أنت محظور من البوت.", show_alert=True)
        else:
            await event.answer(msg)
        return False

    joined = await check_real_subscription(user_id)
    if joined:
        channel_strikes.pop(user_id, None)
        return True

    strikes = channel_strikes.get(user_id, 0) + 1
    channel_strikes[user_id] = strikes

    if strikes >= MAX_CHANNEL_STRIKES:
        banned_users.add(user_id)
        warn_text = (
            "🚫 <b>تم حظرك من البوت تلقائياً!</b>\n\n"
            "لأنك غادرت القناة وحاولت استخدام البوت أكثر من مرة رغم التنبيه."
        )
        if isinstance(event, types.CallbackQuery):
            await event.answer("🚫 تم حظرك لعدم الاشتراك في القناة.", show_alert=True)
            if event.message:
                await event.message.edit_text(warn_text)
        else:
            await event.answer(warn_text)
        return False

    remaining_chances = MAX_CHANNEL_STRIKES - strikes
    gate_text = (
        "🚨 <b>لحظة! اشتراكك في القناة غير مكتمل أو غادرتها مؤخراً</b>\n\n"
        "✨ لازم تكون مشترك في القناة عشان تقدر تستخدم البوت وتضغط على أي زر.\n"
        f"⚠️ <b>تنبيه:</b> لو كررت المحاولة من غير اشتراك ({remaining_chances} محاولة متبقية) سيتم حظرك من البوت!"
    )
    if isinstance(event, types.CallbackQuery):
        await event.answer("⚠️ اشترك في القناة أولاً قبل الضغط على الأزرار!", show_alert=True)
        if event.message:
            await event.message.edit_text(gate_text, reply_markup=join_channel_keyboard())
    else:
        await event.answer(gate_text, reply_markup=join_channel_keyboard())
    return False


# --- التحديث الحي للعداد ---
def stop_live_timer(chat_id: int, message_id: int) -> None:
    key = (chat_id, message_id)
    task = live_timer_tasks.pop(key, None)
    if task and not task.done():
        task.cancel()


async def _live_countdown_worker(user_id: int, email: str, chat_id: int, message_id: int) -> None:
    try:
        for _ in range(15):
            await asyncio.sleep(12)
            if user_id in banned_users:
                return
            rec = users_store.get(user_id)
            if not rec or rec.get("active") != email:
                return
            entry = rec["emails"].get(email)
            if not entry or entry["expires_at"] <= time.time():
                return
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=build_email_card_text(entry),
                    reply_markup=email_card_keyboard(email),
                )
            except Exception:
                return
    except asyncio.CancelledError:
        return
    finally:
        live_timer_tasks.pop((chat_id, message_id), None)


def start_live_timer(user_id: int, email: str, chat_id: int, message_id: int) -> None:
    stop_live_timer(chat_id, message_id)
    task = asyncio.create_task(_live_countdown_worker(user_id, email, chat_id, message_id))
    live_timer_tasks[(chat_id, message_id)] = task


def build_email_card_text(entry: dict, status_note: str = "🟢 نشط ومحمّي لك") -> str:
    countdown = format_countdown(entry["expires_at"])
    end_clock = format_end_clock(entry["expires_at"])
    return (
        "💌 <b>بريدك المؤقت جاهز ومتألق</b>\n"
        f"✨ <i>{status_note}</i>\n\n"
        f"📬 <b>الإيميل:</b> <code>{entry['email']}</code>\n"
        "<i>(اضغط على الإيميل لنسخه فوراً)</i>\n\n"
        f"⏱️ <b>العداد التنازلي:</b> <code>{countdown}</code>\n"
        f"🕰️ <b>ينتهي الساعة:</b> {end_clock}\n"
        "🛡️ <b>الخصوصية:</b> محجوز لك وحدك ولن يُمنح لغيرك أثناء مدته."
    )


async def show_main_menu(target: types.Message | types.CallbackQuery, edit: bool = False) -> None:
    user = target.from_user
    if not user:
        return
    text = (
        "🌈 <b>أهلاً بك في Shadow Mail</b>\n"
        "💫 <i>مساحتك السريعة والآمنة للبريد المؤقت</i>\n\n"
        "• إيميل فوري بصلاحية <b>ساعة كاملة</b> مع عداد وتجديد من البداية.\n"
        "• حصرية تامة: لا يُعطى لغيرك إلا بعد حذفه أو انتهاء وقته.\n"
        "• التقاط ذكي للرسائل وأكواد التفعيل (OTP) بلمسة واحدة.\n\n"
        "👇 <b>اختار اللي تحبه من القائمة:</b>"
    )
    markup = main_menu_keyboard(user.id)
    if edit and isinstance(target, types.CallbackQuery) and target.message:
        stop_live_timer(target.message.chat.id, target.message.message_id)
        await target.message.edit_text(text, reply_markup=markup)
    elif isinstance(target, types.CallbackQuery) and target.message:
        await target.message.answer(text, reply_markup=markup)
    elif isinstance(target, types.Message):
        await target.answer(text, reply_markup=markup)


# --- Start والتحقق ---
@dp.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext) -> None:
    await state.clear()
    user = message.from_user
    if not user:
        return
    known_users.add(user.id)

    if user.id in banned_users:
        await message.answer(
            "🚫 <b>عذراً، حسابك محظور من استخدام البوت بسبب مغادرة القناة وتكرار المحاولة.</b>"
        )
        return

    intro_text = (
        f"👋 <b>هلا بيك يا {user.first_name or 'صديقنا'} في Shadow Mail!</b>\n\n"
        "🌟 <b>نبذة عن البوت:</b>\n"
        "بوت ذكي وسريع يمنحك عناوين بريد مؤقتة لمدة <b>ساعة كاملة</b> لحماية بريدك الأساسي، "
        "مع عداد زمني، إمكانية إعادة تشغيل الساعة من جديد، وحفظ بريداتك، واستقبال الرسائل وأكواد التفعيل بسهولة.\n\n"
        "🚀 <b>الخطوة الأولى:</b> انضم لقناتنا الرسمية ثم اضغط على <b>تحقق من اشتراكي</b> عشان نفتح ليك البوت:"
    )

    if await check_real_subscription(user.id):
        channel_strikes.pop(user.id, None)
        await message.answer(intro_text)
        await show_main_menu(message, edit=False)
    else:
        await message.answer(intro_text, reply_markup=join_channel_keyboard())


@dp.callback_query(F.data == "verify_join")
async def cb_verify_join(callback: types.CallbackQuery) -> None:
    if not callback.from_user:
        return
    if callback.from_user.id in banned_users:
        await callback.answer("🚫 حسابك محظور من البوت.", show_alert=True)
        return

    await callback.answer("🔎 جاري التحقق من اشتراكك في القناة...", show_alert=False)
    if await check_real_subscription(callback.from_user.id):
        channel_strikes.pop(callback.from_user.id, None)
        await callback.answer("🎉 أهلاً بك! تم تأكيد اشتراكك بنجاح.", show_alert=False)
        await show_main_menu(callback, edit=True)
    else:
        await enforce_access(callback)


@dp.callback_query(F.data == "back_main")
async def cb_back_main(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not await enforce_access(callback):
        return
    await callback.answer("🏠 رجعنا للقائمة الرئيسية")
    await show_main_menu(callback, edit=True)


@dp.callback_query(F.data == "about_bot")
async def cb_about_bot(callback: types.CallbackQuery) -> None:
    if not await enforce_access(callback):
        return
    await callback.answer("✨ نبذة سريعة عن البوت")
    text = (
        "🌟 <b>عن بوت Shadow Mail</b>\n\n"
        "• <b>مدة البريد:</b> ساعة واحدة (60 دقيقة) تبدأ فوراً عند الإنشاء.\n"
        "• <b>إعادة ضبط الوقت:</b> زر التجديد يبدأ ليك ساعة جديدة كاملة من الأول.\n"
        "• <b>عدم التكرار:</b> البريد محجوز ليك وما بيتكرر لغيرك طول ما هو نشط.\n"
        "• <b>الرسائل:</b> بتقدر تعمل <b>Refresh</b> في أي وقت تشوف بيهو الوقت والرسائل الجديدة."
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🏠 رجوع للقائمة", callback_data="back_main")]]
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)


# --- إنشاء بريد فريد عبر Mail.tm ---
async def create_unique_email(user_id: int) -> dict | None:
    cleanup_expired_emails()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.get("https://api.mail.tm/domains") as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            domains = data.get("hydra:member") or []
            if not domains:
                return None
            domain = domains[0]["domain"]

        for _ in range(12):
            username = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
            email = f"{username}@{domain}"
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
                tok_json = await tok_resp.json()
                token = tok_json.get("token")
                if not token:
                    continue

            now = time.time()
            expires_at = now + EMAIL_DURATION_SECONDS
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


@dp.callback_query(F.data == "create_email")
async def cb_create_email(callback: types.CallbackQuery) -> None:
    if not await enforce_access(callback) or not callback.from_user or not callback.message:
        return

    await callback.answer("⚡ جاري تجهيز بريدك الجديد...")
    await callback.message.edit_text("✨ <i>جاري توليد بريد مؤقت جديد وحصري ليك...</i>")

    entry = await create_unique_email(callback.from_user.id)
    if not entry:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔄 جرب مرة تانية", callback_data="create_email")],
                [InlineKeyboardButton(text="🏠 القائمة", callback_data="back_main")],
            ]
        )
        await callback.message.edit_text(
            "😅 <b>معلش، السيرفر الخارجي مشغول شوية الآن</b>\n"
            "جرب تضغط على إعادة المحاولة بعد ثوانٍ.",
            reply_markup=kb,
        )
        return

    rec = get_user_record(callback.from_user.id)
    email = entry["email"]
    rec["emails"][email] = entry
    rec["active"] = email

    await callback.message.edit_text(
        build_email_card_text(entry, status_note="🟢 بدأ العداد الآن — ساعة كاملة"),
        reply_markup=email_card_keyboard(email),
    )
    start_live_timer(callback.from_user.id, email, callback.message.chat.id, callback.message.message_id)


# --- تجديد الوقت: يبدأ ساعة جديدة من الأول ---
@dp.callback_query(F.data.startswith("reset_timer:"))
async def cb_reset_timer(callback: types.CallbackQuery) -> None:
    if not await enforce_access(callback) or not callback.from_user:
        return

    email = callback.data.split(":", 1)[1]
    rec = get_user_record(callback.from_user.id)
    entry = rec["emails"].get(email)

    if not entry:
        await callback.answer("⚠️ البريد ده انتهى أو اتحذف. أنشئ بريد جديد.", show_alert=True)
        return

    new_expires_at = time.time() + EMAIL_DURATION_SECONDS
    entry["expires_at"] = new_expires_at
    active_emails_registry[email] = {"owner_id": callback.from_user.id, "expires_at": new_expires_at}
    rec["active"] = email

    await callback.answer("🔁 تم بدء ساعة جديدة كاملة من الأول!", show_alert=False)
    if callback.message:
        await callback.message.edit_text(
            build_email_card_text(entry, status_note="🔁 تم تجديد العداد — ساعة جديدة من الأول"),
            reply_markup=email_card_keyboard(email),
        )
        start_live_timer(callback.from_user.id, email, callback.message.chat.id, callback.message.message_id)


# --- حذف البريد وإطلاقه ---
@dp.callback_query(F.data.startswith("delete_email:"))
async def cb_delete_email(callback: types.CallbackQuery) -> None:
    if not await enforce_access(callback) or not callback.from_user:
        return

    email = callback.data.split(":", 1)[1]
    rec = get_user_record(callback.from_user.id)
    rec["emails"].pop(email, None)
    if rec.get("active") == email:
        rec["active"] = None

    reg = active_emails_registry.get(email)
    if reg and reg.get("owner_id") == callback.from_user.id:
        active_emails_registry.pop(email, None)

    await callback.answer("🗑️ تم حذف البريد بنجاح.")
    await show_main_menu(callback, edit=True)


# --- بريداتي المحفوظة ---
@dp.callback_query(F.data == "saved_emails")
async def cb_saved_emails(callback: types.CallbackQuery) -> None:
    if not await enforce_access(callback) or not callback.from_user or not callback.message:
        return

    rec = get_user_record(callback.from_user.id)
    emails_map = rec["emails"]

    if not emails_map:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✉️ إنشاء بريد جديد", callback_data="create_email")],
                [InlineKeyboardButton(text="🏠 القائمة", callback_data="back_main")],
            ]
        )
        await callback.message.edit_text(
            "📭 <b>ما عندك بريدات نشطة محفوظة حالياً</b>\n"
            "أنشئ بريداً جديداً وهيظهر هنا مع عداده.",
            reply_markup=kb,
        )
        return

    lines = ["📚 <b>بريداتك النشطة المحفوظة:</b>\n"]
    buttons = []
    for email, entry in emails_map.items():
        cd = format_countdown(entry["expires_at"])
        lines.append(f"• <code>{email}</code> — ⏱️ <code>{cd}</code>")
        buttons.append(
            [InlineKeyboardButton(text=f"📬 فتح {email}", callback_data=f"open_email:{email}")]
        )

    buttons.append([InlineKeyboardButton(text="🏠 القائمة", callback_data="back_main")])
    await callback.message.edit_text(
        "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@dp.callback_query(F.data.startswith("open_email:"))
async def cb_open_email(callback: types.CallbackQuery) -> None:
    if not await enforce_access(callback) or not callback.from_user:
        return

    email = callback.data.split(":", 1)[1]
    rec = get_user_record(callback.from_user.id)
    entry = rec["emails"].get(email)

    if not entry:
        await callback.answer("⚠️ هذا البريد انتهى أو تم حذفه.", show_alert=True)
        await cb_saved_emails(callback)
        return

    rec["active"] = email
    await callback.answer("📬 تم فتح البريد")
    if callback.message:
        await callback.message.edit_text(
            build_email_card_text(entry),
            reply_markup=email_card_keyboard(email),
        )
        start_live_timer(callback.from_user.id, email, callback.message.chat.id, callback.message.message_id)


# --- فحص الرسائل الواردة من Mail.tm ---
async def fetch_latest_mailtm_message(token: str) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.get("https://api.mail.tm/messages", headers=headers) as resp:
            if resp.status != 200:
                return {"ok": False, "error": "تعذر الوصول لصندوق الوارد حالياً."}
            data = await resp.json()

        members = data.get("hydra:member")
        if members is None:
            members = data.get("member") or []
        total = data.get("hydra:totalItems", len(members))

        if total == 0 or not members:
            return {"ok": True, "empty": True}

        latest = members[0]
        msg_id = latest.get("id")
        if not msg_id:
            return {"ok": False, "error": "لم يتم العثور على معرّف الرسالة."}

        async with session.get(f"https://api.mail.tm/messages/{msg_id}", headers=headers) as m_resp:
            if m_resp.status != 200:
                return {"ok": False, "error": "تعذر قراءة محتوى الرسالة."}
            msg_data = await m_resp.json()

    sender = (msg_data.get("from") or {}).get("address") or latest.get("from", {}).get("address") or "غير معروف"
    subject = msg_data.get("subject") or latest.get("subject") or "(بدون عنوان)"

    raw_text = msg_data.get("text")
    raw_html = msg_data.get("html")
    if isinstance(raw_html, list):
        raw_html = "\n".join(str(x) for x in raw_html)

    if raw_text and str(raw_text).strip():
        body = str(raw_text).strip()
    elif raw_html and str(raw_html).strip():
        body = html_to_readable_text(str(raw_html)) or "الرسالة تحتوي على محتوى HTML فقط."
    else:
        body = "لا يوجد نص ظاهر في هذه الرسالة."

    otp = extract_otp(subject, body)
    return {
        "ok": True,
        "empty": False,
        "sender": sender,
        "subject": subject,
        "body": body,
        "otp": otp,
    }


async def perform_refresh_and_check(callback: types.CallbackQuery, target_email: str | None = None) -> None:
    if not await enforce_access(callback) or not callback.from_user:
        return

    rec = get_user_record(callback.from_user.id)
    email = target_email or rec.get("active")
    entry = rec["emails"].get(email) if email else None

    if not entry:
        await callback.answer("⚠️ ما عندك بريد نشط الآن. أنشئ بريداً أولاً.", show_alert=True)
        return

    rec["active"] = entry["email"]
    cd_now = format_countdown(entry["expires_at"])

    if callback.message:
        try:
            await callback.message.edit_text(
                build_email_card_text(entry, status_note="🔄 تم تحديث العداد وفحص الوارد"),
                reply_markup=email_card_keyboard(entry["email"]),
            )
            start_live_timer(
                callback.from_user.id, entry["email"], callback.message.chat.id, callback.message.message_id
            )
        except Exception:
            pass

    res = await fetch_latest_mailtm_message(entry["token"])
    if not res.get("ok"):
        await callback.answer(f"⚠️ {res.get('error', 'حدث خطأ')}", show_alert=True)
        return

    if res.get("empty"):
        await callback.answer(
            f"🔄 تم التحديث ({cd_now}) — الوارد فاضي حالياً، استنى وصول الرسالة.", show_alert=True
        )
        return

    body = res["body"]
    if len(body) > 950:
        body = body[:950] + "\n\n...(تم اختصار باقي الرسالة)"

    otp_block = f"🔑 <b>كود التفعيل:</b> <code>{res['otp']}</code>\n\n" if res.get("otp") else ""
    msg_text = (
        "📩 <b>وصلتك رسالة جديدة!</b>\n"
        f"📬 <b>البريد:</b> <code>{entry['email']}</code>\n"
        f"👤 <b>من:</b> {res['sender']}\n"
        f"📝 <b>الموضوع:</b> {res['subject']}\n\n"
        f"{otp_block}"
        f"<b>الرسالة:</b>\n<code>{body}</code>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Refresh الرسائل", callback_data=f"refresh_email:{entry['email']}")],
            [
                InlineKeyboardButton(text="🔁 ساعة جديدة", callback_data=f"reset_timer:{entry['email']}"),
                InlineKeyboardButton(text="🏠 القائمة", callback_data="back_main"),
            ],
        ]
    )
    if callback.message:
        await callback.message.answer(msg_text, reply_markup=kb)
    await callback.answer("✨ تم جلب أحدث رسالة!")


@dp.callback_query(F.data == "refresh_all")
async def cb_refresh_all(callback: types.CallbackQuery) -> None:
    await perform_refresh_and_check(callback, target_email=None)


@dp.callback_query(F.data.startswith("refresh_email:"))
async def cb_refresh_email(callback: types.CallbackQuery) -> None:
    email = callback.data.split(":", 1)[1]
    await perform_refresh_and_check(callback, target_email=email)


# --- لوحة الأدمن ---
@dp.callback_query(F.data == "admin_panel")
async def cb_admin_panel(callback: types.CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ هذا القسم خاص بالأدمن فقط.", show_alert=True)
        return
    await callback.answer("🎛️ مرحباً بك في لوحة الأدمن")
    if callback.message:
        await callback.message.edit_text(
            "🎛️ <b>لوحة تحكم الأدمن — Shadow Mail</b>\n\n"
            "✨ اختر ما تريد تنفيذه الآن:",
            reply_markup=admin_keyboard(),
        )


@dp.callback_query(F.data == "admin_stats")
async def cb_admin_stats(callback: types.CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return
    cleanup_expired_emails()
    await callback.answer("📊 تم تحديث الإحصائيات")
    text = (
        "📈 <b>إحصائيات Shadow Mail</b>\n\n"
        f"• المستخدمون المسجلون: <b>{len(known_users)}</b>\n"
        f"• البريدات النشطة حالياً: <b>{len(active_emails_registry)}</b>\n"
        f"• المحظورون بسبب القناة: <b>{len(banned_users)}</b>\n"
        f"• القناة المضبوطة: <code>{CHANNEL_ID or 'غير محدد'}</code>"
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=admin_keyboard())


@dp.callback_query(F.data == "admin_post_channel")
async def cb_admin_post_channel(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return
    if not CHANNEL_ID:
        await callback.answer("⚠️ تأكد من ضبط CHANNEL_ID في Render.", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_channel_post)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ إلغاء", callback_data="admin_panel")]]
    )
    await callback.answer("📣 اكتب رسالتك الآن")
    if callback.message:
        await callback.message.edit_text(
            "📣 <b>إرسال رسالة للقناة</b>\n\n"
            "اكتب الرسالة التي تحب تنشرها في القناة الآن، وهيرسلها البوت فوراً بلمسة جميلة:",
            reply_markup=kb,
        )


@dp.message(AdminStates.waiting_for_channel_post)
async def handle_admin_channel_message(message: types.Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await state.clear()
        return
    if not message.text:
        await message.answer("⚠️ أرسل نص الرسالة التي تريد نشرها في القناة.")
        return

    formatted_post = (
        "✨ <b>رسالة جديدة من Shadow Mail</b> ✨\n"
        "────────────────────\n"
        f"{message.text}\n"
        "────────────────────\n"
        "💌 <i>بريدك المؤقت السريع والآمن</i>"
    )
    try:
        await bot.send_message(chat_id=CHANNEL_ID, text=formatted_post)
        await state.clear()
        await message.answer(
            "🎉 <b>تم إرسال رسالتك إلى القناة بنجاح!</b>",
            reply_markup=admin_keyboard(),
        )
    except Exception as e:
        logging.error(f"Failed to send channel post: {e}")
        await message.answer(
            "😅 <b>ما قدر يرسل للقناة الآن</b>\n"
            "تأكد أن البوت مشرف (Admin) في القناة وله صلاحية النشر، وأن <code>CHANNEL_ID</code> صحيح.",
            reply_markup=admin_keyboard(),
        )


# --- حماية أي زر أو رسالة أخرى بالتحقق من القناة ---
@dp.callback_query()
async def guard_any_callback(callback: types.CallbackQuery) -> None:
    await enforce_access(callback)


@dp.message()
async def guard_any_message(message: types.Message) -> None:
    await enforce_access(message)


# --- سيرفر الويب والـ Webhook ---
async def handle_ping(request: web.Request) -> web.Response:
    return web.Response(text="Shadow Mail Bot is Running!")


async def on_startup(bot: Bot) -> None:
    if not RENDER_EXTERNAL_URL:
        logging.error("RENDER_EXTERNAL_URL is missing!")
        return
    webhook_url = f"{RENDER_EXTERNAL_URL}/webhook"
    await bot.set_webhook(url=webhook_url, drop_pending_updates=True)
    logging.info(f"Webhook set to: {webhook_url}")


def main() -> None:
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
