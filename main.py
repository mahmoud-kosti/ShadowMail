import asyncio
from datetime import datetime, timedelta, timezone
from html import unescape
import io
import json
import logging
import os
import random
import re
import sqlite3
import string
import time

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# --- الإعدادات الأساسية ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")
CHANNEL_ID = os.getenv("CHANNEL_ID")
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/ShadowMail_Channel")
DB_PATH = os.getenv("DB_PATH", "shadow_mail.db")
UPTIMEROBOT_API_KEY = os.getenv("UPTIMEROBOT_API_KEY", "").strip()

try:
    TIMEZONE_OFFSET_HOURS = float(os.getenv("TIMEZONE_OFFSET", "2.0"))
except ValueError:
    TIMEZONE_OFFSET_HOURS = 2.0

# قراءة آيديات الأدمن من متغيرات البيئة في Render فقط
ADMIN_IDS: set[int] = {
    int(part.strip())
    for part in os.getenv("ADMIN_IDS", "").split(",")
    if part.strip().isdigit()
}

EMAIL_DURATION_SECONDS = 3600  # ساعة واحدة كاملة (60 دقيقة)
LOW_TIME_WARNING_SECONDS = 300  # تنبيه عند بقاء 5 دقائق أو أقل
AUTO_EXPIRY_ALERT_SECONDS = 180  # إشعار تلقائي قبل الانتهاء بـ 3 دقائق
MAX_CHANNEL_STRIKES = 2  # عدد المحاولات بدون اشتراك قبل الحظر
MAX_ACTIVE_EMAILS_PER_USER = 3  # حد أقصى للبريدات النشطة لكل مستخدم
AUTO_BACKUP_INTERVAL_SECONDS = 7200  # إرسال نسخة احتياطية للأدمن كل ساعتين

MAX_UNBAN_REQUESTS = 2  # الحد الأقصى لطلبات إلغاء الحظر لكل مستخدم
UNBAN_REQUEST_COOLDOWN_SECONDS = 1800  # عداد زمني 30 دقيقة بين الطلبات أو مدة انتظار الطلب

if RENDER_EXTERNAL_URL and RENDER_EXTERNAL_URL.endswith("/"):
    RENDER_EXTERNAL_URL = RENDER_EXTERNAL_URL[:-1]

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing!")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

channel_strikes: dict[int, int] = {}
live_timer_tasks: dict[tuple[int, int], asyncio.Task] = {}
auto_inbox_tasks: dict[str, asyncio.Task] = {}
notified_message_ids: set[str] = set()
expiry_warned_emails: set[str] = set()
expired_notified_emails: set[str] = set()
periodic_cleanup_task: asyncio.Task | None = None
periodic_backup_task: asyncio.Task | None = None


def clear_email_memory_state(email: str) -> None:
    expiry_warned_emails.discard(email)
    expired_notified_emails.discard(email)
    prefix = f"{email}:"
    stale_keys = [k for k in notified_message_ids if k.startswith(prefix)]
    for k in stale_keys:
        notified_message_ids.discard(k)


async def notify_admins_error(context_title: str, details: str) -> None:
    logging.error(f"{context_title}: {details}")
    if not ADMIN_IDS:
        return
    clean_details = re.sub(r"<[^>]+>", "", str(details))[:500]
    msg = (
        "🚨 <b>تنبيه خطأ إداري — Shadow Mail</b>\n"
        f"• <b>الموضع:</b> <code>{context_title}</code>\n"
        f"• <b>التفاصيل:</b> <code>{clean_details}</code>"
    )
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(chat_id=admin_id, text=msg)
            await asyncio.sleep(0.05)
        except Exception:
            pass


# --- قاعدة البيانات SQLite ---
def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                active_email TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS emails (
                email TEXT PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                password TEXT NOT NULL,
                token TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS banned_users (
                user_id INTEGER PRIMARY KEY
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS unban_requests (
                user_id INTEGER PRIMARY KEY,
                requests_used INTEGER NOT NULL DEFAULT 0,
                last_request_at REAL NOT NULL DEFAULT 0,
                cooldown_until REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'none'
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        cur.execute(
            "INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('bot_open', '1')"
        )
        conn.commit()
    finally:
        conn.close()


def export_backup_payload() -> dict:
    init_db()
    conn = sqlite3.connect(DB_PATH)
    try:
        users = [
            {"user_id": int(r[0]), "active_email": r[1]}
            for r in conn.execute("SELECT user_id, active_email FROM users").fetchall()
        ]
        emails = [
            {
                "email": r[0],
                "owner_id": int(r[1]),
                "password": r[2],
                "token": r[3],
                "created_at": float(r[4]),
                "expires_at": float(r[5]),
            }
            for r in conn.execute(
                "SELECT email, owner_id, password, token, created_at, expires_at FROM emails"
            ).fetchall()
        ]
        banned = [
            int(r[0]) for r in conn.execute("SELECT user_id FROM banned_users").fetchall()
        ]
        unban_reqs = [
            {
                "user_id": int(r[0]),
                "requests_used": int(r[1]),
                "last_request_at": float(r[2]),
                "cooldown_until": float(r[3]),
                "status": str(r[4]),
            }
            for r in conn.execute(
                "SELECT user_id, requests_used, last_request_at, cooldown_until, status FROM unban_requests"
            ).fetchall()
        ]
        settings = {
            str(r[0]): str(r[1])
            for r in conn.execute("SELECT key, value FROM bot_settings").fetchall()
        }
        return {
            "app": "Shadow Mail",
            "version": 2,
            "exported_at": time.time(),
            "users": users,
            "emails": emails,
            "banned_users": banned,
            "unban_requests": unban_reqs,
            "settings": settings,
        }
    finally:
        conn.close()


def import_backup_payload(payload: dict) -> tuple[bool, str]:
    if not isinstance(payload, dict) or payload.get("app") != "Shadow Mail":
        return False, "ملف النسخة الاحتياطية غير مطابق لبوت Shadow Mail."

    users = payload.get("users")
    emails = payload.get("emails")
    banned = payload.get("banned_users")
    unban_reqs = payload.get("unban_requests") or []
    settings = payload.get("settings")

    if not all(isinstance(x, list) for x in (users, emails, banned, unban_reqs)) or not isinstance(settings, dict):
        return False, "بنية البيانات داخل ملف النسخة الاحتياطية غير صالحة."

    for em in list(auto_inbox_tasks.keys()):
        stop_auto_inbox_watcher(em)

    init_db()
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("DELETE FROM users")
        conn.execute("DELETE FROM emails")
        conn.execute("DELETE FROM banned_users")
        conn.execute("DELETE FROM unban_requests")
        conn.execute("DELETE FROM bot_settings")

        for u in users:
            if isinstance(u, dict) and "user_id" in u:
                conn.execute(
                    "INSERT INTO users (user_id, active_email) VALUES (?, ?)",
                    (int(u["user_id"]), u.get("active_email")),
                )

        for em_row in emails:
            if isinstance(em_row, dict) and all(
                k in em_row for k in ("email", "owner_id", "password", "token", "created_at", "expires_at")
            ):
                conn.execute(
                    """
                    INSERT INTO emails (email, owner_id, password, token, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(em_row["email"]),
                        int(em_row["owner_id"]),
                        str(em_row["password"]),
                        str(em_row["token"]),
                        float(em_row["created_at"]),
                        float(em_row["expires_at"]),
                    ),
                )

        for b_uid in banned:
            conn.execute("INSERT INTO banned_users (user_id) VALUES (?)", (int(b_uid),))

        for req_row in unban_reqs:
            if isinstance(req_row, dict) and "user_id" in req_row:
                conn.execute(
                    """
                    INSERT INTO unban_requests (user_id, requests_used, last_request_at, cooldown_until, status)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        int(req_row["user_id"]),
                        int(req_row.get("requests_used", 0)),
                        float(req_row.get("last_request_at", 0.0)),
                        float(req_row.get("cooldown_until", 0.0)),
                        str(req_row.get("status", "none")),
                    ),
                )

        for k, v in settings.items():
            conn.execute(
                "INSERT INTO bot_settings (key, value) VALUES (?, ?)",
                (str(k), str(v)),
            )

        conn.execute("INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('bot_open', '1')")
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"Backup restore error: {e}")
        return False, "حدث خطأ أثناء استعادة البيانات إلى قاعدة SQLite."
    finally:
        conn.close()

    resume_active_watchers_on_startup()
    return (
        True,
        f"تمت الاستعادة بنجاح: <b>{len(users)}</b> مستخدم، <b>{len(emails)}</b> بريد، <b>{len(banned)}</b> محظور.",
    )


def is_bot_open() -> bool:
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT value FROM bot_settings WHERE key IN ('bot_open', 'store_open') ORDER BY CASE key WHEN 'bot_open' THEN 1 ELSE 2 END LIMIT 1"
        ).fetchone()
        if not row:
            return True
        return str(row[0]) == "1"
    finally:
        conn.close()


def set_bot_open(open_state: bool) -> None:
    val = "1" if open_state else "0"
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            """
            INSERT INTO bot_settings (key, value) VALUES ('bot_open', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (val,),
        )
        conn.commit()
    finally:
        conn.close()


def register_known_user(user_id: int) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, active_email) VALUES (?, NULL)",
            (user_id,),
        )
        conn.commit()
    finally:
        conn.close()


def get_known_users() -> list[int]:
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute("SELECT user_id FROM users").fetchall()
        return [int(r[0]) for r in rows]
    finally:
        conn.close()


def is_user_banned(user_id: int) -> bool:
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT 1 FROM banned_users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def ban_user_db(user_id: int) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("INSERT OR IGNORE INTO banned_users (user_id) VALUES (?)", (user_id,))
        conn.commit()
    finally:
        conn.close()


def unban_user_db(user_id: int) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("DELETE FROM banned_users WHERE user_id = ?", (user_id,))
        conn.execute(
            "UPDATE unban_requests SET status = 'approved', cooldown_until = 0 WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
    finally:
        conn.close()


def get_banned_users() -> list[int]:
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute("SELECT user_id FROM banned_users").fetchall()
        return [int(r[0]) for r in rows]
    finally:
        conn.close()


def get_unban_request_state(user_id: int) -> dict:
    init_db()
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT requests_used, last_request_at, cooldown_until, status FROM unban_requests WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return {
                "requests_used": 0,
                "last_request_at": 0.0,
                "cooldown_until": 0.0,
                "status": "none",
            }
        return {
            "requests_used": int(row[0]),
            "last_request_at": float(row[1]),
            "cooldown_until": float(row[2]),
            "status": str(row[3]),
        }
    finally:
        conn.close()


def record_unban_request(user_id: int) -> dict:
    init_db()
    now = time.time()
    current = get_unban_request_state(user_id)
    new_used = current["requests_used"] + 1
    cooldown_until = now + UNBAN_REQUEST_COOLDOWN_SECONDS
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            """
            INSERT INTO unban_requests (user_id, requests_used, last_request_at, cooldown_until, status)
            VALUES (?, ?, ?, ?, 'pending')
            ON CONFLICT(user_id) DO UPDATE SET
                requests_used = excluded.requests_used,
                last_request_at = excluded.last_request_at,
                cooldown_until = excluded.cooldown_until,
                status = 'pending'
            """,
            (user_id, new_used, now, cooldown_until),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "requests_used": new_used,
        "last_request_at": now,
        "cooldown_until": cooldown_until,
        "status": "pending",
    }


def set_unban_request_status(user_id: int, status: str) -> None:
    init_db()
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            """
            INSERT INTO unban_requests (user_id, requests_used, last_request_at, cooldown_until, status)
            VALUES (?, 0, 0, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET status = excluded.status
            """,
            (user_id, status),
        )
        conn.commit()
    finally:
        conn.close()


def cleanup_expired_emails() -> list[tuple[str, int]]:
    now = time.time()
    newly_expired: list[tuple[str, int]] = []
    conn = sqlite3.connect(DB_PATH)
    try:
        expired_rows = conn.execute(
            "SELECT email, owner_id FROM emails WHERE expires_at <= ?", (now,)
        ).fetchall()
        for email, owner_id in expired_rows:
            stop_auto_inbox_watcher(email)
            clear_email_memory_state(email)
            conn.execute("DELETE FROM emails WHERE email = ?", (email,))
            conn.execute(
                "UPDATE users SET active_email = NULL WHERE user_id = ? AND active_email = ?",
                (owner_id, email),
            )
            newly_expired.append((str(email), int(owner_id)))
        conn.commit()
    finally:
        conn.close()
    return newly_expired


async def notify_expired_emails(expired_pairs: list[tuple[str, int]]) -> None:
    for email, owner_id in expired_pairs:
        if email in expired_notified_emails:
            continue
        expired_notified_emails.add(email)
        if is_user_banned(owner_id):
            continue
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✉️ إنشاء بريد جديد", callback_data="create_random_email")],
                [InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main")],
            ]
        )
        try:
            await bot.send_message(
                chat_id=owner_id,
                text=(
                    "⌛ <b>انتهت مدة البريد المؤقت (ساعة كاملة)</b>\n"
                    f"📬 <b>العنوان:</b> <code>{email}</code>\n"
                    "تم تحرير العنوان تلقائياً؛ يمكنك إنشاء بريد جديد في أي وقت."
                ),
                reply_markup=kb,
            )
        except Exception:
            pass


def is_email_active_now(email: str) -> bool:
    cleanup_expired_emails()
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT 1 FROM emails WHERE LOWER(email) = LOWER(?)", (email,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def save_email_record(
    user_id: int, email: str, password: str, token: str, created_at: float, expires_at: float
) -> None:
    clear_email_memory_state(email)
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, active_email) VALUES (?, ?)",
            (user_id, email),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO emails (email, owner_id, password, token, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (email, user_id, password, token, created_at, expires_at),
        )
        conn.execute("UPDATE users SET active_email = ? WHERE user_id = ?", (email, user_id))
        conn.commit()
    finally:
        conn.close()


def update_email_token_db(email: str, new_token: str) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("UPDATE emails SET token = ? WHERE email = ?", (new_token, email))
        conn.commit()
    finally:
        conn.close()


def set_active_email_db(user_id: int, email: str | None) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, active_email) VALUES (?, ?)",
            (user_id, email),
        )
        conn.execute("UPDATE users SET active_email = ? WHERE user_id = ?", (email, user_id))
        conn.commit()
    finally:
        conn.close()


def get_active_email_db(user_id: int) -> str | None:
    cleanup_expired_emails()
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT active_email FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return row[0] if row and row[0] else None
    finally:
        conn.close()


def get_email_entry_db(email: str, owner_id: int | None = None) -> dict | None:
    cleanup_expired_emails()
    conn = sqlite3.connect(DB_PATH)
    try:
        if owner_id is not None:
            row = conn.execute(
                """
                SELECT email, owner_id, password, token, created_at, expires_at
                FROM emails WHERE LOWER(email) = LOWER(?) AND owner_id = ?
                """,
                (email, owner_id),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT email, owner_id, password, token, created_at, expires_at
                FROM emails WHERE LOWER(email) = LOWER(?)
                """,
                (email,),
            ).fetchone()
        if not row:
            return None
        return {
            "email": row[0],
            "owner_id": int(row[1]),
            "password": row[2],
            "token": row[3],
            "created_at": float(row[4]),
            "expires_at": float(row[5]),
        }
    finally:
        conn.close()


def get_user_emails_db(user_id: int) -> list[dict]:
    cleanup_expired_emails()
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            """
            SELECT email, owner_id, password, token, created_at, expires_at
            FROM emails WHERE owner_id = ? ORDER BY created_at DESC
            """,
            (user_id,),
        ).fetchall()
        return [
            {
                "email": r[0],
                "owner_id": int(r[1]),
                "password": r[2],
                "token": r[3],
                "created_at": float(r[4]),
                "expires_at": float(r[5]),
            }
            for r in rows
        ]
    finally:
        conn.close()


def get_all_active_emails_db() -> list[dict]:
    cleanup_expired_emails()
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT email, owner_id, password, token, created_at, expires_at FROM emails"
        ).fetchall()
        return [
            {
                "email": r[0],
                "owner_id": int(r[1]),
                "password": r[2],
                "token": r[3],
                "created_at": float(r[4]),
                "expires_at": float(r[5]),
            }
            for r in rows
        ]
    finally:
        conn.close()


def update_email_expiry_db(email: str, owner_id: int, new_expires_at: float) -> None:
    expiry_warned_emails.discard(email)
    expired_notified_emails.discard(email)
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "UPDATE emails SET expires_at = ? WHERE email = ? AND owner_id = ?",
            (new_expires_at, email, owner_id),
        )
        conn.execute("UPDATE users SET active_email = ? WHERE user_id = ?", (email, owner_id))
        conn.commit()
    finally:
        conn.close()


def delete_email_db(email: str, owner_id: int) -> None:
    stop_auto_inbox_watcher(email)
    clear_email_memory_state(email)
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("DELETE FROM emails WHERE email = ? AND owner_id = ?", (email, owner_id))
        conn.execute(
            "UPDATE users SET active_email = NULL WHERE user_id = ? AND active_email = ?",
            (owner_id, email),
        )
        conn.commit()
    finally:
        conn.close()


def count_active_emails_db() -> int:
    cleanup_expired_emails()
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT COUNT(*) FROM emails").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


# --- حالات FSM ---
class UserStates(StatesGroup):
    waiting_for_custom_username = State()


class AdminStates(StatesGroup):
    waiting_for_channel_post = State()
    waiting_for_channel_button = State()
    waiting_for_broadcast = State()
    waiting_for_dm_target = State()
    waiting_for_dm_text = State()
    waiting_for_unban_id = State()
    waiting_for_restore_file = State()
    waiting_for_lookup_query = State()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def remaining_seconds(expires_at: float) -> int:
    return max(0, int(expires_at - time.time()))


def time_health_badge(expires_at: float) -> str:
    rem = remaining_seconds(expires_at)
    if rem > 1800:
        return "🟢 وقت وافر"
    if rem > 600:
        return "🟡 وقت متوسط"
    return "🔴 وقت قليل"


def format_countdown(expires_at: float) -> str:
    rem = remaining_seconds(expires_at)
    hrs, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"


def format_end_clock(expires_at: float) -> str:
    tz = timezone(timedelta(hours=TIMEZONE_OFFSET_HOURS))
    dt = datetime.fromtimestamp(expires_at, tz=tz)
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


def extract_verification_links(text: str) -> list[str]:
    if not text:
        return []
    urls = re.findall(r"https?://[^\s<>\"']+", text)
    unique_urls: list[str] = []
    for u in urls:
        clean_u = u.rstrip(".,);]")
        if clean_u not in unique_urls:
            unique_urls.append(clean_u)
        if len(unique_urls) >= 3:
            break
    return unique_urls


async def refresh_mailtm_token(email: str, password: str) -> str | None:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            async with session.post(
                "https://api.mail.tm/token",
                json={"address": email, "password": password},
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                new_tok = data.get("token")
                if new_tok:
                    update_email_token_db(email, str(new_tok))
                    return str(new_tok)
                return None
    except Exception:
        return None


async def check_mailtm_health() -> str:
    try:
        start_t = time.perf_counter()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            async with session.get("https://api.mail.tm/domains") as resp:
                elapsed_ms = int((time.perf_counter() - start_t) * 1000)
                if resp.status == 200:
                    return f"🟢 متصل ({elapsed_ms} ms)"
                return f"🟡 استجابة غير معتادة ({resp.status})"
    except Exception:
        return "🔴 غير متاح حالياً"


async def fetch_uptimerobot_details(target_host: str = "shadowmail.onrender.com") -> str:
    if not UPTIMEROBOT_API_KEY:
        return "• مراقب UptimeRobot: ⚪ غير مفعّل (أضف UPTIMEROBOT_API_KEY)"

    payload = {
        "api_key": UPTIMEROBOT_API_KEY,
        "format": "json",
        "response_times": 1,
        "all_time_uptime_ratio": 1,
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.post("https://api.uptimerobot.com/v2/getMonitors", data=payload) as resp:
                if resp.status != 200:
                    return f"• مراقب UptimeRobot: 🟡 تعذر الجلب ({resp.status})"
                data = await resp.json()

        if data.get("stat") != "ok":
            return "• مراقب UptimeRobot: 🔴 مفتاح API غير صالح أو مقيّد"

        monitors = data.get("monitors") or []
        if not monitors:
            return "• مراقب UptimeRobot: ⚪ لا توجد مراقبات مسجلة"

        chosen = next(
            (m for m in monitors if target_host.lower() in str(m.get("url", "")).lower()),
            monitors[0],
        )
        status_code = int(chosen.get("status", -1))
        status_map = {
            0: "⏸️ متوقف مؤقتاً (Paused)",
            1: "⏳ لم يُفحص بعد",
            2: "🟢 Up (متصل)",
            8: "🟠 يبدو متوقفاً (Seems Down)",
            9: "🔴 Down (متوقف)",
        }
        status_label = status_map.get(status_code, f"حالة {status_code}")
        rt_list = chosen.get("response_times") or []
        ms_text = f"{rt_list[0]['value']} ms" if rt_list and "value" in rt_list[0] else "غير متاح"
        ratio_raw = chosen.get("all_time_uptime_ratio")
        ratio_text = f"{float(ratio_raw):.2f}%" if ratio_raw is not None else "غير متاح"
        interval_sec = chosen.get("interval")
        interval_text = f"كل {int(interval_sec) // 60} د" if interval_sec else "افتراضي"

        return (
            "• <b>مراقب UptimeRobot:</b>\n"
            f"   ◦ الحالة: <b>{status_label}</b>\n"
            f"   ◦ الاستجابة: <code>{ms_text}</code> | الجاهزية: <code>{ratio_text}</code>\n"
            f"   ◦ المزايا: فحص دوري ({interval_text})، مراقبة المراقبات (<code>{len(monitors)}</code>)، تتبع الاستجابة والجاهزية"
        )
    except Exception:
        return "• مراقب UptimeRobot: 🔴 تعذر الاتصال بـ UptimeRobot"


# --- قوائم الأزرار ---
def join_channel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 انضم إلى قناة البوت", url=CHANNEL_URL)],
            [InlineKeyboardButton(text="✅ تحقق من الاشتراك", callback_data="verify_join")],
        ]
    )


def banned_user_keyboard(user_id: int) -> InlineKeyboardMarkup:
    req_state = get_unban_request_state(user_id)
    used = req_state["requests_used"]
    rem_cooldown = remaining_seconds(req_state["cooldown_until"])
    if used < MAX_UNBAN_REQUESTS and rem_cooldown <= 0:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📩 طلب إلغاء الحظر", callback_data="request_unban")]
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏱️ تحديث عداد الطلب", callback_data="check_unban_status")]
        ]
    )


def admin_unban_request_keyboard(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ موافقة وفك الحظر", callback_data=f"approve_unban:{user_id}"),
                InlineKeyboardButton(text="❌ رفض الطلب", callback_data=f"reject_unban:{user_id}"),
            ]
        ]
    )


def bot_reopened_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 /start", callback_data="trigger_start")]
        ]
    )


def expiry_alert_keyboard(email: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔁 تجديد ساعة جديدة", callback_data=f"reset_timer:{email}")],
            [InlineKeyboardButton(text="📬 فتح البريد", callback_data=f"open_email:{email}")],
        ]
    )


def main_menu_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="✉️ إنشاء بريد عشوائي", callback_data="create_random_email")],
        [InlineKeyboardButton(text="✍️ إنشاء بريد باسم مخصص", callback_data="create_custom_email")],
        [InlineKeyboardButton(text="📚 بريداتي المحفوظة", callback_data="saved_emails")],
        [InlineKeyboardButton(text="🌟 عن البوت", callback_data="about_bot")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_toggle_keyboard(panel_visible: bool = False) -> ReplyKeyboardMarkup:
    label = "🙈 إخفاء لوحة التحكم" if panel_visible else "🎛️ لوحة تحكم الأدمن"
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label)]],
        resize_keyboard=True,
        is_persistent=True,
    )


def inside_email_keyboard(email: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📥 صندوق الوارد", callback_data=f"open_inbox:{email}")],
            [InlineKeyboardButton(text="🔄 Refresh", callback_data=f"refresh_email:{email}")],
            [InlineKeyboardButton(text="🔁 إعادة ضبط الساعة", callback_data=f"reset_timer:{email}")],
            [InlineKeyboardButton(text="🗑️ حذف البريد", callback_data=f"delete_email:{email}")],
            [
                InlineKeyboardButton(text="⬅️ رجوع", callback_data="saved_emails"),
                InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main"),
            ],
        ]
    )


def inbox_list_keyboard(email: str, messages_meta: list[dict]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="🔄 Refresh", callback_data=f"refresh_inbox:{email}")]
    ]
    if messages_meta:
        rows.append(
            [InlineKeyboardButton(text="🗑️ تفريغ الوارد (حذف الكل)", callback_data=f"clear_inbox:{email}")]
        )
    for idx, item in enumerate(messages_meta[:8]):
        subj = (item.get("subject") or "بدون عنوان").strip()
        if len(subj) > 26:
            subj = subj[:26] + "…"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📨 {idx + 1}. {subj}",
                    callback_data=f"read_msg:{email}:{item['id']}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="⬅️ رجوع", callback_data=f"open_email:{email}"),
            InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def single_message_keyboard(email: str, msg_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🗑️ حذف الرسالة", callback_data=f"del_msg:{email}:{msg_id}")],
            [InlineKeyboardButton(text="📥 قائمة الرسائل", callback_data=f"open_inbox:{email}")],
            [
                InlineKeyboardButton(text="⬅️ رجوع", callback_data=f"open_inbox:{email}"),
                InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main"),
            ],
        ]
    )


def admin_panel_keyboard() -> InlineKeyboardMarkup:
    bot_btn_text = "🔴 إغلاق البوت" if is_bot_open() else "🟢 فتح البوت"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=bot_btn_text, callback_data="admin_toggle_bot")],
            [InlineKeyboardButton(text="📣 إرسال منشور للقناة", callback_data="admin_post_channel")],
            [InlineKeyboardButton(text="📡 إذاعة للجميع", callback_data="admin_broadcast")],
            [InlineKeyboardButton(text="✉️ رسالة لمستخدم (ID)", callback_data="admin_dm_user")],
            [
                InlineKeyboardButton(text="🔍 بحث مستخدم / بريد", callback_data="admin_lookup"),
                InlineKeyboardButton(text="📈 الإحصائيات", callback_data="admin_stats"),
            ],
            [
                InlineKeyboardButton(text="💾 نسخ احتياطي", callback_data="admin_backup"),
                InlineKeyboardButton(text="♻️ استرداد", callback_data="admin_restore"),
            ],
            [InlineKeyboardButton(text="🚫 المحظورون وفك الحظر", callback_data="admin_bans")],
        ]
    )


def back_home_keyboard(back_cb: str = "back_main") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⬅️ رجوع", callback_data=back_cb),
                InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main"),
            ]
        ]
    )


def admin_back_keyboard(back_cb: str = "admin_panel") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ رجوع للوحة الأدمن", callback_data=back_cb)]
        ]
    )


# --- التحقق الحقيقي من الاشتراك والحظر وحالة البوت ---
async def check_real_subscription(user_id: int) -> bool:
    if is_admin(user_id) or not CHANNEL_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in {"creator", "administrator", "member", "restricted"}
    except Exception as e:
        logging.error(f"Subscription check error for {user_id}: {e}")
        return False


def build_maintenance_message() -> str:
    return (
        "🔴 <b>البوت مغلق حالياً</b>\n"
        "────────────────────────\n"
        "🛠️ البوت تحت الصيانة، الرجاء العودة قريباً."
    )


def build_reopened_message() -> str:
    return (
        "🟢 <b>البوت مفتوح ومتاح الآن</b>\n"
        "────────────────────────\n"
        "✨ انتهت الصيانة وعاد البوت للعمل بشكل طبيعي.\n"
        "اضغط على زر <b>🚀 /start</b> لبدء الاستخدام من جديد."
    )


def build_banned_user_message(user_id: int) -> str:
    req_state = get_unban_request_state(user_id)
    used = req_state["requests_used"]
    remaining_reqs = max(0, MAX_UNBAN_REQUESTS - used)
    rem_cooldown = remaining_seconds(req_state["cooldown_until"])
    status = req_state["status"]

    if status == "pending" and rem_cooldown > 0:
        status_line = f"⏳ <b>حالة الطلب:</b> قيد المراجعة — ⏱️ <b>عداد الوقت:</b> <code>{format_countdown(req_state['cooldown_until'])}</code>"
    elif rem_cooldown > 0:
        status_line = f"⏱️ <b>عداد الانتظار للطلب القادم:</b> <code>{format_countdown(req_state['cooldown_until'])}</code>"
    else:
        status_line = "✅ <b>إمكانية التقديم:</b> متاح تقديم طلب الآن"

    return (
        "🚫 <b>تم حظرك من استخدام البوت</b>\n"
        "────────────────────────\n"
        "بسبب مغادرة القناة وتكرار المحاولة بدون اشتراك.\n\n"
        f"📌 <b>الحد الأقصى للطلبات:</b> <b>{used}/{MAX_UNBAN_REQUESTS}</b> (المتبقي: <b>{remaining_reqs}</b>)\n"
        f"{status_line}"
    )


def build_unbanned_user_message() -> str:
    return (
        "✅ <b>تم فك الحظر عن حسابك في بوت Shadow Mail</b>\n"
        "────────────────────────\n"
        "⚠️ <b>تنبيه هام من الإدارة:</b>\n"
        "لقد تم إتاحة استخدام البوت لك مجدداً، ولكن نرجو الالتزام بالبقاء مشتركاً في قناة البوت.\n"
        "في حال مغادرة القناة وتكرار المحاولة مرة أخرى، سيتم <b>حظرك حظراً نهائياً</b> ولن يتم فك الحظر مجدداً.\n\n"
        "اضغط على زر <b>🚀 /start</b> للبدء من جديد."
    )


def build_not_joined_message(user_id: int, is_reentry_after_leave: bool = False) -> str:
    strikes = channel_strikes.get(user_id, 0)
    remaining = max(0, MAX_CHANNEL_STRIKES - strikes)
    title = (
        "💎 <b>عذراً، الرجاء الانضمام إلى القناة أولاً</b>"
        if not is_reentry_after_leave
        else "💎 <b>عذراً، لقد غادرت القناة — الرجاء الانضمام مجدداً</b>"
    )
    return (
        f"{title}\n"
        "────────────────────────\n"
        "✨ اشتراكك في القناة شرط أساسي لتشغيل البوت والضغط على أي زر.\n"
        f"⚠️ <b>تنبيه:</b> في حال مغادرة القناة وتكرار المحاولة ({remaining} محاولة متبقية) سيتم حظرك تلقائياً من البوت.\n\n"
        "1️⃣ اضغط على <b>انضم إلى قناة البوت</b>\n"
        "2️⃣ ثم اضغط على <b>تحقق من الاشتراك</b>"
    )


async def enforce_subscription(event: types.Message | types.CallbackQuery) -> bool:
    user = event.from_user
    if not user:
        return False
    user_id = user.id
    register_known_user(user_id)

    if is_admin(user_id):
        return True

    if is_user_banned(user_id):
        ban_text = build_banned_user_message(user_id)
        ban_kb = banned_user_keyboard(user_id)
        if isinstance(event, types.CallbackQuery):
            await event.answer("🚫 حسابك محظور من البوت.", show_alert=True)
            if event.message:
                stop_live_timer(event.message.chat.id, event.message.message_id)
                await event.message.edit_text(ban_text, reply_markup=ban_kb)
        else:
            await event.answer(ban_text, reply_markup=ban_kb)
        return False

    if not is_bot_open():
        maint_text = build_maintenance_message()
        if isinstance(event, types.CallbackQuery):
            await event.answer("🔴 البوت مغلق — البوت تحت الصيانة.", show_alert=True)
            if event.message:
                stop_live_timer(event.message.chat.id, event.message.message_id)
                await event.message.edit_text(maint_text)
        else:
            await event.answer(maint_text)
        return False

    if await check_real_subscription(user_id):
        channel_strikes.pop(user_id, None)
        return True

    had_history = len(get_user_emails_db(user_id)) > 0 or channel_strikes.get(user_id, 0) > 0
    channel_strikes[user_id] = channel_strikes.get(user_id, 0) + 1

    if channel_strikes[user_id] >= MAX_CHANNEL_STRIKES:
        ban_user_db(user_id)
        final_ban = (
            "🚫 <b>تم حظرك من البوت تلقائياً</b>\n"
            "────────────────────────\n"
            "لأنك غادرت القناة وكررت المحاولة دون اشتراك رغم التنبيه.\n\n"
            f"📌 <b>الحد الأقصى للطلبات:</b> <b>{get_unban_request_state(user_id)['requests_used']}/{MAX_UNBAN_REQUESTS}</b>"
        )
        final_kb = banned_user_keyboard(user_id)
        if isinstance(event, types.CallbackQuery):
            await event.answer("🚫 تم حظرك لعدم الاشتراك في القناة.", show_alert=True)
            if event.message:
                stop_live_timer(event.message.chat.id, event.message.message_id)
                await event.message.edit_text(final_ban, reply_markup=final_kb)
        else:
            await event.answer(final_ban, reply_markup=final_kb)
        return False

    gate_text = build_not_joined_message(user_id, is_reentry_after_leave=had_history)
    if isinstance(event, types.CallbackQuery):
        await event.answer("عذراً، الرجاء الانضمام إلى القناة أولاً.", show_alert=True)
        if event.message:
            stop_live_timer(event.message.chat.id, event.message.message_id)
            await event.message.edit_text(gate_text, reply_markup=join_channel_keyboard())
    else:
        await event.answer(gate_text, reply_markup=join_channel_keyboard())
    return False


# --- معالجة طلب إلغاء الحظر وعداد الوقت والحد الأقصى ---
@dp.callback_query(F.data == "request_unban")
async def cb_request_unban(callback: types.CallbackQuery) -> None:
    if not callback.from_user:
        return
    user = callback.from_user
    uid = user.id

    if not is_user_banned(uid):
        await callback.answer("✅ حسابك غير محظور بالفعل.", show_alert=True)
        return

    state_data = get_unban_request_state(uid)
    used = state_data["requests_used"]
    rem_cooldown = remaining_seconds(state_data["cooldown_until"])

    if used >= MAX_UNBAN_REQUESTS:
        await callback.answer(
            f"⛔ لقد استنفدت الحد الأقصى ({MAX_UNBAN_REQUESTS}/{MAX_UNBAN_REQUESTS}) لطلبات إلغاء الحظر.",
            show_alert=True,
        )
        if callback.message:
            await callback.message.edit_text(
                build_banned_user_message(uid), reply_markup=banned_user_keyboard(uid)
            )
        return

    if rem_cooldown > 0:
        await callback.answer(
            f"⏱️ يرجى الانتظار ({format_countdown(state_data['cooldown_until'])}) قبل إرسال طلب جديد.",
            show_alert=True,
        )
        if callback.message:
            await callback.message.edit_text(
                build_banned_user_message(uid), reply_markup=banned_user_keyboard(uid)
            )
        return

    updated_state = record_unban_request(uid)
    await callback.answer(
        f"✅ تم إرسال طلبك ({updated_state['requests_used']}/{MAX_UNBAN_REQUESTS}) إلى الإدارة.",
        show_alert=True,
    )
    if callback.message:
        await callback.message.edit_text(
            build_banned_user_message(uid), reply_markup=banned_user_keyboard(uid)
        )

    full_name = user.full_name or "مستخدم"
    username_str = f"@{user.username}" if user.username else "لا يوجد"
    admin_msg = (
        "📩 <b>طلب إلغاء حظر جديد — Shadow Mail</b>\n"
        "────────────────────────\n"
        f"• <b>الاسم:</b> {full_name}\n"
        f"• <b>المعرف (ID):</b> <code>{uid}</code>\n"
        f"• <b>اليوزر:</b> {username_str}\n"
        f"• <b>عدد الطلبات المستخدمة:</b> <b>{updated_state['requests_used']}/{MAX_UNBAN_REQUESTS}</b>\n"
        f"• <b>عداد الوقت:</b> <code>{format_countdown(updated_state['cooldown_until'])}</code>"
    )
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=admin_msg,
                reply_markup=admin_unban_request_keyboard(uid),
            )
            await asyncio.sleep(0.05)
        except Exception:
            pass


@dp.callback_query(F.data == "check_unban_status")
async def cb_check_unban_status(callback: types.CallbackQuery) -> None:
    if not callback.from_user:
        return
    uid = callback.from_user.id
    if not is_user_banned(uid):
        await callback.answer("✅ تم فك الحظر عن حسابك! اضغط /start.", show_alert=True)
        return

    state_data = get_unban_request_state(uid)
    rem_cooldown = remaining_seconds(state_data["cooldown_until"])
    if state_data["requests_used"] < MAX_UNBAN_REQUESTS and rem_cooldown <= 0:
        await callback.answer("✅ يمكنك الآن إرسال طلب إلغاء الحظر.", show_alert=False)
    else:
        await callback.answer(
            f"⏱️ العداد: {format_countdown(state_data['cooldown_until'])} | الطلبات: {state_data['requests_used']}/{MAX_UNBAN_REQUESTS}",
            show_alert=False,
        )
    if callback.message:
        try:
            await callback.message.edit_text(
                build_banned_user_message(uid), reply_markup=banned_user_keyboard(uid)
            )
        except Exception:
            pass


@dp.callback_query(F.data.startswith("approve_unban:"))
async def cb_approve_unban(callback: types.CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return
    uid = int(callback.data.split(":", 1)[1])
    unban_user_db(uid)
    channel_strikes.pop(uid, None)

    notified = False
    try:
        await bot.send_message(
            chat_id=uid,
            text=build_unbanned_user_message(),
            reply_markup=bot_reopened_keyboard(),
        )
        notified = True
    except Exception as e:
        logging.warning(f"Approve unban notify failed for {uid}: {e}")

    await callback.answer("✅ تمت الموافقة وفك الحظر.", show_alert=True)
    if callback.message:
        suffix = (
            "\n\n✅ <b>تم فك الحظر وإرسال رسالة التنبيه مع زر <code>/start</code> للمستخدم.</b>"
            if notified
            else "\n\n✅ <b>تم فك الحظر (تعذر إرسال الرسالة الخاصة للمستخدم).</b>"
        )
        await callback.message.edit_text((callback.message.text or "") + suffix)


@dp.callback_query(F.data.startswith("reject_unban:"))
async def cb_reject_unban(callback: types.CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return
    uid = int(callback.data.split(":", 1)[1])
    set_unban_request_status(uid, "rejected")
    try:
        await bot.send_message(
            chat_id=uid,
            text=build_banned_user_message(uid),
            reply_markup=banned_user_keyboard(uid),
        )
    except Exception:
        pass
    await callback.answer("❌ تم رفض طلب إلغاء الحظر.", show_alert=True)
    if callback.message:
        await callback.message.edit_text((callback.message.text or "") + "\n\n❌ <b>تم رفض طلب إلغاء الحظر.</b>")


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
            if is_user_banned(user_id):
                return
            if get_active_email_db(user_id) != email:
                return
            entry = get_email_entry_db(email, owner_id=user_id)
            if not entry or remaining_seconds(entry["expires_at"]) <= 0:
                return
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=build_email_card_text(entry),
                    reply_markup=inside_email_keyboard(email),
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


# --- المراقبة التلقائية للرسائل الواردة وتنبيه قرب الانتهاء ---
def stop_auto_inbox_watcher(email: str) -> None:
    task = auto_inbox_tasks.pop(email, None)
    if task and not task.done():
        task.cancel()


async def _auto_inbox_worker(user_id: int, email: str, token: str) -> None:
    current_token = token
    try:
        for _ in range(18):
            await asyncio.sleep(10)
            if is_user_banned(user_id):
                return
            entry = get_email_entry_db(email, owner_id=user_id)
            if not entry:
                return
            current_token = entry["token"]
            rem_sec = remaining_seconds(entry["expires_at"])
            if rem_sec <= 0:
                return

            if 0 < rem_sec <= AUTO_EXPIRY_ALERT_SECONDS and email not in expiry_warned_emails:
                expiry_warned_emails.add(email)
                try:
                    await bot.send_message(
                        chat_id=user_id,
                        text=(
                            "⏳ <b>تنبيه قرب انتهاء البريد</b>\n"
                            f"📬 <b>البريد:</b> <code>{email}</code>\n"
                            f"⏱️ <b>المتبقي:</b> <code>{format_countdown(entry['expires_at'])}</code>\n"
                            "يمكنك تجديد البريد مباشرة لبدء ساعة جديدة."
                        ),
                        reply_markup=expiry_alert_keyboard(email),
                    )
                except Exception:
                    pass

            listing = await fetch_inbox_messages_list(
                current_token, email=email, password=entry.get("password")
            )
            if not listing.get("ok"):
                continue

            msgs = listing.get("messages") or []
            for m in msgs[:3]:
                msg_id = m["id"]
                unique_key = f"{email}:{msg_id}"
                if unique_key in notified_message_ids:
                    continue
                notified_message_ids.add(unique_key)
                detail = await fetch_single_message_detail(
                    current_token, msg_id, email=email, password=entry.get("password")
                )
                if detail.get("ok"):
                    try:
                        await bot.send_message(
                            chat_id=user_id,
                            text=build_single_message_text(email, detail, auto_arrived=True),
                            reply_markup=single_message_keyboard(email, msg_id),
                        )
                    except Exception:
                        return
    except asyncio.CancelledError:
        return
    finally:
        auto_inbox_tasks.pop(email, None)


def start_auto_inbox_watcher(user_id: int, email: str, token: str) -> None:
    stop_auto_inbox_watcher(email)
    task = asyncio.create_task(_auto_inbox_worker(user_id, email, token))
    auto_inbox_tasks[email] = task


def resume_active_watchers_on_startup() -> None:
    active_entries = get_all_active_emails_db()
    for entry in active_entries:
        if not is_user_banned(entry["owner_id"]):
            start_auto_inbox_watcher(entry["owner_id"], entry["email"], entry["token"])


async def _periodic_cleanup_worker() -> None:
    try:
        while True:
            await asyncio.sleep(120)
            expired_pairs = cleanup_expired_emails()
            if expired_pairs:
                await notify_expired_emails(expired_pairs)
    except asyncio.CancelledError:
        return


async def send_backup_document_to_admins(reason_label: str = "دورية (كل ساعتين)") -> None:
    if not ADMIN_IDS:
        return
    payload = export_backup_payload()
    raw_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    stamp = datetime.now(timezone(timedelta(hours=TIMEZONE_OFFSET_HOURS))).strftime("%Y%m%d_%H%M%S")
    doc = BufferedInputFile(raw_bytes, filename=f"shadow_mail_auto_backup_{stamp}.json")
    caption = (
        f"🕒 <b>نسخة احتياطية {reason_label} — Shadow Mail</b>\n"
        f"• المستخدمون: <b>{len(payload['users'])}</b>\n"
        f"• البريدات: <b>{len(payload['emails'])}</b>\n"
        f"• المحظورون: <b>{len(payload['banned_users'])}</b>"
    )
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_document(chat_id=admin_id, document=doc, caption=caption)
            await asyncio.sleep(0.05)
        except Exception as e:
            logging.error(f"Auto backup send error to admin {admin_id}: {e}")


async def _periodic_backup_worker() -> None:
    try:
        await send_backup_document_to_admins(reason_label="فورية عند التشغيل")
        while True:
            await asyncio.sleep(AUTO_BACKUP_INTERVAL_SECONDS)
            await send_backup_document_to_admins(reason_label="دورية (كل ساعتين)")
    except asyncio.CancelledError:
        return


def build_email_card_text(entry: dict, status_note: str = "🟢 نشط ومحجوز لك") -> str:
    countdown = format_countdown(entry["expires_at"])
    end_clock = format_end_clock(entry["expires_at"])
    badge = time_health_badge(entry["expires_at"])
    rem_sec = remaining_seconds(entry["expires_at"])
    low_warning = (
        "\n⚠️ <b>تنبيه:</b> تبقى أقل من 5 دقائق على انتهاء البريد، اضغط <b>إعادة ضبط الساعة</b> لتجديده."
        if 0 < rem_sec <= LOW_TIME_WARNING_SECONDS
        else ""
    )
    return (
        "💌 <b>بطاقة البريد المؤقت</b>\n"
        f"✨ <i>{status_note}</i>\n\n"
        f"📬 <b>العنوان:</b> <code>{entry['email']}</code>\n"
        "<i>(اضغط على العنوان لنسخه)</i>\n\n"
        f"⏱️ <b>العداد:</b> <code>{countdown}</code> — {badge}\n"
        f"🕰️ <b>ينتهي الساعة:</b> {end_clock}\n"
        "🛡️ <b>الخصوصية:</b> لا يُمنح لغيرك أثناء مدته."
        f"{low_warning}"
    )


def build_welcome_gate_text(first_name: str) -> str:
    return (
        f"👋 <b>مرحباً بك يا {first_name} في بوت Shadow Mail</b>\n\n"
        "🌟 <b>نبذة عن البوت:</b>\n"
        "بوت يمنحك بريد إلكتروني مؤقت بصلاحية <b>ساعة كاملة</b> لحماية خصوصيتك، "
        "مع عداد زمني وإمكانية إعادة ضبط الساعة من البداية، وحفظ بريداتك، واستقبال الرسائل وأكواد التفعيل بسهولة.\n\n"
        "📌 <b>طريقة الاستخدام:</b>\n"
        "1️⃣ انضم إلى قناة البوت أولاً\n"
        "2️⃣ اضغط على زر <b>تحقق من الاشتراك</b>"
    )


async def render_start_screen(
    user: types.User,
    state: FSMContext,
    reply_target: types.Message | types.CallbackQuery,
    edit: bool = False,
) -> None:
    await state.clear()
    register_known_user(user.id)

    if is_admin(user.id):
        bot_status = "🟢 مفتوح" if is_bot_open() else "🔴 مغلق"
        admin_text = (
            "🎛️ <b>مرحباً بك أيها الأدمن</b>\n"
            f"حالة البوت حالياً: <b>{bot_status}</b>\n"
            "اضغط على زر <b>🎛️ لوحة تحكم الأدمن</b> بجانب خانة النص لعرض اللوحة."
        )
        if isinstance(reply_target, types.CallbackQuery) and reply_target.message:
            stop_live_timer(reply_target.message.chat.id, reply_target.message.message_id)
            await reply_target.message.answer(admin_text, reply_markup=admin_toggle_keyboard(panel_visible=False))
        elif isinstance(reply_target, types.Message):
            await reply_target.answer(admin_text, reply_markup=admin_toggle_keyboard(panel_visible=False))
        return

    if is_user_banned(user.id):
        ban_text = build_banned_user_message(user.id)
        ban_kb = banned_user_keyboard(user.id)
        if isinstance(reply_target, types.CallbackQuery) and reply_target.message:
            await reply_target.message.edit_text(ban_text, reply_markup=ban_kb)
        elif isinstance(reply_target, types.Message):
            await reply_target.answer(ban_text, reply_markup=ban_kb)
        return

    if not is_bot_open():
        maint_text = build_maintenance_message()
        if isinstance(reply_target, types.CallbackQuery) and reply_target.message:
            stop_live_timer(reply_target.message.chat.id, reply_target.message.message_id)
            await reply_target.message.edit_text(maint_text)
        elif isinstance(reply_target, types.Message):
            await reply_target.answer(maint_text, reply_markup=ReplyKeyboardRemove())
        return

    first_name = user.first_name or "صديقنا"
    if await check_real_subscription(user.id):
        channel_strikes.pop(user.id, None)
        menu_text = (
            "🌈 <b>القائمة الرئيسية — Shadow Mail</b>\n"
            "💫 <i>اختر الخدمة التي تريدها الآن:</i>\n\n"
            "• <b>إنشاء بريد عشوائي:</b> توليد بريد حصري لمدة ساعة.\n"
            "• <b>إنشاء بريد باسم مخصص:</b> اختر الاسم الذي تريده قبل @.\n"
            "• <b>بريداتي المحفوظة:</b> استعراض بريداتك النشطة وعدادها."
        )
        markup = main_menu_keyboard(user.id)
        if edit and isinstance(reply_target, types.CallbackQuery) and reply_target.message:
            stop_live_timer(reply_target.message.chat.id, reply_target.message.message_id)
            await reply_target.message.edit_text(menu_text, reply_markup=markup)
        elif isinstance(reply_target, types.CallbackQuery) and reply_target.message:
            await reply_target.message.answer(menu_text, reply_markup=markup)
        elif isinstance(reply_target, types.Message):
            await reply_target.answer(menu_text, reply_markup=markup)
    else:
        gate_text = build_welcome_gate_text(first_name)
        if edit and isinstance(reply_target, types.CallbackQuery) and reply_target.message:
            await reply_target.message.edit_text(gate_text, reply_markup=join_channel_keyboard())
        elif isinstance(reply_target, types.CallbackQuery) and reply_target.message:
            await reply_target.message.answer(gate_text, reply_markup=join_channel_keyboard())
        elif isinstance(reply_target, types.Message):
            await reply_target.answer(gate_text, reply_markup=join_channel_keyboard())


async def show_main_menu(target: types.Message | types.CallbackQuery, edit: bool = False) -> None:
    user = target.from_user
    if not user:
        return

    if is_admin(user.id):
        bot_status = "🟢 مفتوح" if is_bot_open() else "🔴 مغلق"
        admin_greet = (
            "🎛️ <b>وضع الأدمن — Shadow Mail</b>\n"
            f"• حالة البوت: <b>{bot_status}</b>\n"
            "• استخدم زر <b>🎛️ لوحة تحكم الأدمن</b> بجانب خانة النص لإظهار أو إخفاء لوحة التحكم."
        )
        if isinstance(target, types.CallbackQuery) and target.message:
            stop_live_timer(target.message.chat.id, target.message.message_id)
            await target.message.answer(admin_greet, reply_markup=admin_toggle_keyboard(panel_visible=False))
        elif isinstance(target, types.Message):
            await target.answer(admin_greet, reply_markup=admin_toggle_keyboard(panel_visible=False))
        return

    text = (
        "🌈 <b>القائمة الرئيسية — Shadow Mail</b>\n"
        "💫 <i>اختر الخدمة التي تريدها الآن:</i>\n\n"
        "• <b>إنشاء بريد عشوائي:</b> توليد بريد حصري لمدة ساعة.\n"
        "• <b>إنشاء بريد باسم مخصص:</b> اختر الاسم الذي تريده قبل @.\n"
        "• <b>بريداتي المحفوظة:</b> استعراض بريداتك النشطة وعدادها."
    )
    markup = main_menu_keyboard(user.id)
    if edit and isinstance(target, types.CallbackQuery) and target.message:
        stop_live_timer(target.message.chat.id, target.message.message_id)
        await target.message.edit_text(text, reply_markup=markup)
    elif isinstance(target, types.CallbackQuery) and target.message:
        await target.message.answer(text, reply_markup=markup)
    elif isinstance(target, types.Message):
        await target.answer(text, reply_markup=markup)


# --- /start والتحقق ---
@dp.message(CommandStart())
@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    await render_start_screen(message.from_user, state, message, edit=False)


@dp.callback_query(F.data == "trigger_start")
async def cb_trigger_start(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user:
        return
    await callback.answer("🚀 بدء جديد")
    await render_start_screen(callback.from_user, state, callback, edit=False)


@dp.callback_query(F.data == "verify_join")
async def cb_verify_join(callback: types.CallbackQuery) -> None:
    if not callback.from_user:
        return
    if is_user_banned(callback.from_user.id):
        await callback.answer("🚫 حسابك محظور من البوت.", show_alert=True)
        return
    if not is_admin(callback.from_user.id) and not is_bot_open():
        await callback.answer("🔴 البوت مغلق — البوت تحت الصيانة.", show_alert=True)
        if callback.message:
            await callback.message.edit_text(build_maintenance_message())
        return

    if await check_real_subscription(callback.from_user.id):
        channel_strikes.pop(callback.from_user.id, None)
        await callback.answer("✅ تم التحقق بنجاح", show_alert=True)
        await show_main_menu(callback, edit=True)
    else:
        await enforce_subscription(callback)


@dp.callback_query(F.data == "back_main")
async def cb_back_main(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not await enforce_subscription(callback):
        return
    await callback.answer("🏠 القائمة الرئيسية")
    if callback.from_user and is_admin(callback.from_user.id) and callback.message:
        await send_admin_dashboard(callback.message, edit=True)
        return
    await show_main_menu(callback, edit=True)


@dp.callback_query(F.data == "about_bot")
async def cb_about_bot(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback):
        return
    await callback.answer("🌟 عن البوت")
    text = (
        "🌟 <b>عن بوت Shadow Mail</b>\n\n"
        "• <b>مدة البريد:</b> ساعة كاملة (60 دقيقة) من لحظة الإنشاء.\n"
        "• <b>إعادة ضبط الساعة:</b> تبدأ ساعة جديدة كاملة من الأول عند الضغط عليها.\n"
        "• <b>عدم التكرار:</b> يظل البريد محجوزاً لك ولا يُعطى لغيرك إلا بعد حذفه أو انتهاء وقته.\n"
        "• <b>المراقبة التلقائية:</b> يراقب البوت رسائلك الجديدة تلقائياً ويرسلها لك فور وصولها."
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=back_home_keyboard("back_main"))


# --- إنشاء بريد عبر Mail.tm مع دعم تعدد النطاقات (عشوائي أو مخصص) ---
async def _try_create_mailtm_address(
    session: aiohttp.ClientSession, user_id: int, addr: str, note: str
) -> dict | None:
    if is_email_active_now(addr):
        return None
    password = "".join(random.choices(string.ascii_letters + string.digits, k=14))
    payload = {"address": addr, "password": password}
    async with session.post("https://api.mail.tm/accounts", json=payload) as acc_resp:
        if acc_resp.status not in (200, 201):
            return None
    async with session.post("https://api.mail.tm/token", json=payload) as tok_resp:
        if tok_resp.status != 200:
            return None
        tok_json = await tok_resp.json()
        token = tok_json.get("token")
        if not token:
            return None
    now = time.time()
    expires_at = now + EMAIL_DURATION_SECONDS
    save_email_record(user_id, addr, password, token, now, expires_at)
    return {
        "ok": True,
        "note": note,
        "entry": {
            "email": addr,
            "owner_id": user_id,
            "password": password,
            "token": token,
            "created_at": now,
            "expires_at": expires_at,
        },
    }


async def provision_mailtm_account(user_id: int, custom_username: str | None = None) -> dict:
    expired_pairs = cleanup_expired_emails()
    if expired_pairs:
        await notify_expired_emails(expired_pairs)

    if len(get_user_emails_db(user_id)) >= MAX_ACTIVE_EMAILS_PER_USER:
        return {
            "ok": False,
            "error": f"لديك حالياً الحد الأقصى ({MAX_ACTIVE_EMAILS_PER_USER}) من البريدات النشطة. احذف بريداً أو انتظر انتهاء مدته أولاً.",
        }

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get("https://api.mail.tm/domains") as resp:
                if resp.status != 200:
                    await notify_admins_error("provision_mailtm_account:domains", f"HTTP {resp.status}")
                    return {"ok": False, "error": "تعذر الوصول إلى مزود البريد المؤقت حالياً."}
                data = await resp.json()
                domains_raw = data.get("hydra:member") or []
                domains = [str(d.get("domain")).strip() for d in domains_raw if d.get("domain")]
                if not domains:
                    await notify_admins_error("provision_mailtm_account:domains", "Empty domains list")
                    return {"ok": False, "error": "لا توجد نطاقات بريد متاحة الآن."}

            if custom_username:
                clean_user = custom_username.lower()
                primary_domain = domains[0]
                candidate_email = f"{clean_user}@{primary_domain}"
                if is_email_active_now(candidate_email):
                    return {
                        "ok": False,
                        "active_conflict": True,
                        "error": "هذا الاسم نشط ومحجوز حالياً لمستخدم آخر. أرسل اسماً آخر الآن ليتم إنشاؤه فوراً.",
                    }

                for dom in domains:
                    direct_addr = f"{clean_user}@{dom}"
                    created = await _try_create_mailtm_address(
                        session,
                        user_id,
                        direct_addr,
                        "🟢 تم حجز اسمك — مراقبة تلقائية مفعّلة",
                    )
                    if created:
                        return created

                for dom in domains:
                    for _ in range(3):
                        alt_addr = f"{clean_user}{random.randint(10, 9999)}@{dom}"
                        created = await _try_create_mailtm_address(
                            session,
                            user_id,
                            alt_addr,
                            f"🟢 تم تجهيز عنوان قريب لاسمك ({alt_addr}) — مراقبة تلقائية مفعّلة",
                        )
                        if created:
                            return created

                return {
                    "ok": False,
                    "active_conflict": False,
                    "error": "تعذر إنشاء البريد بهذا الاسم حالياً. أرسل اسماً آخر الآن ليتم إنشاؤه فوراً.",
                }

            for _ in range(12):
                chosen_domain = random.choice(domains)
                username = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
                email = f"{username}@{chosen_domain}"
                created = await _try_create_mailtm_address(
                    session,
                    user_id,
                    email,
                    "🟢 بدأ العداد الآن — مراقبة تلقائية مفعّلة",
                )
                if created:
                    return created
    except Exception as e:
        await notify_admins_error("provision_mailtm_account", str(e))
        return {"ok": False, "error": "حدث خطأ مؤقت أثناء التواصل مع مزود البريد."}

    return {"ok": False, "error": "تعذر توليد بريد فريد حالياً، أعد المحاولة."}


@dp.callback_query(F.data == "create_random_email")
async def cb_create_random_email(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user or not callback.message:
        return

    await callback.answer("⚡ جاري توليد بريدك...")
    await callback.message.edit_text("✨ <i>جاري تجهيز بريد مؤقت جديد وحصري لك...</i>")

    res = await provision_mailtm_account(callback.from_user.id, custom_username=None)
    if not res.get("ok"):
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔄 إعادة المحاولة", callback_data="create_random_email")],
                [
                    InlineKeyboardButton(text="⬅️ رجوع", callback_data="back_main"),
                    InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main"),
                ],
            ]
        )
        await callback.message.edit_text(
            f"😅 <b>تعذر إنشاء البريد حالياً</b>\n{res.get('error', '')}",
            reply_markup=kb,
        )
        return

    entry = res["entry"]
    email = entry["email"]
    await callback.message.edit_text(
        build_email_card_text(entry, status_note=res.get("note", "🟢 بدأ العداد الآن — مراقبة تلقائية مفعّلة")),
        reply_markup=inside_email_keyboard(email),
    )
    start_live_timer(callback.from_user.id, email, callback.message.chat.id, callback.message.message_id)
    start_auto_inbox_watcher(callback.from_user.id, email, entry["token"])


@dp.callback_query(F.data == "create_custom_email")
async def cb_create_custom_email(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not await enforce_subscription(callback) or not callback.from_user or not callback.message:
        return

    await state.set_state(UserStates.waiting_for_custom_username)
    await callback.answer("✍️ اكتب الاسم المطلوب")
    await callback.message.edit_text(
        "✍️ <b>إنشاء بريد باسم مخصص</b>\n\n"
        "أرسل الآن الاسم الذي تريده قبل علامة <code>@</code> (أحرف إنجليزية صغيرة وأرقام وشرطة/نقطة، من 3 إلى 20 حرفاً):\n"
        "مثال: <code>shadow.pro26</code>",
        reply_markup=back_home_keyboard("back_main"),
    )


@dp.message(UserStates.waiting_for_custom_username)
async def handle_custom_username(message: types.Message, state: FSMContext) -> None:
    if not await enforce_subscription(message) or not message.from_user:
        return

    raw_name = (message.text or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{3,20}", raw_name):
        await message.answer(
            "⚠️ <b>صيغة الاسم غير صحيحة</b>\n"
            "أرسل الآن اسماً صحيحاً (أحرف إنجليزية صغيرة وأرقام و <code>.</code> أو <code>_</code> أو <code>-</code> من 3 إلى 20 حرفاً):",
            reply_markup=back_home_keyboard("back_main"),
        )
        return

    wait_msg = await message.answer("✨ <i>جاري حجز وتجهيز بريدك المخصص...</i>")
    res = await provision_mailtm_account(message.from_user.id, custom_username=raw_name)

    if not res.get("ok"):
        await wait_msg.edit_text(
            f"⚠️ <b>{res.get('error', 'أرسل اسماً آخر الآن')}</b>\n"
            "✍️ أرسل الاسم الجديد الآن بدون ضغط أي زر:",
            reply_markup=back_home_keyboard("back_main"),
        )
        return

    await state.clear()
    entry = res["entry"]
    email = entry["email"]
    sent_card = await wait_msg.edit_text(
        build_email_card_text(entry, status_note=res.get("note", "🟢 تم حجز اسمك — مراقبة تلقائية مفعّلة")),
        reply_markup=inside_email_keyboard(email),
    )
    start_live_timer(message.from_user.id, email, sent_card.chat.id, sent_card.message_id)
    start_auto_inbox_watcher(message.from_user.id, email, entry["token"])


# --- فتح بريد محفوظ ---
@dp.callback_query(F.data.startswith("open_email:"))
async def cb_open_email(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user:
        return

    email = callback.data.split(":", 1)[1]
    entry = get_email_entry_db(email, owner_id=callback.from_user.id)
    if not entry:
        await callback.answer("⚠️ هذا البريد منتهٍ أو محذوف.", show_alert=True)
        await cb_saved_emails(callback)
        return

    set_active_email_db(callback.from_user.id, email)
    await callback.answer("📬 تم فتح البريد")
    if callback.message:
        await callback.message.edit_text(
            build_email_card_text(entry),
            reply_markup=inside_email_keyboard(email),
        )
        start_live_timer(callback.from_user.id, email, callback.message.chat.id, callback.message.message_id)
        start_auto_inbox_watcher(callback.from_user.id, email, entry["token"])


# --- إعادة ضبط الساعة (ساعة جديدة من الأول) ---
@dp.callback_query(F.data.startswith("reset_timer:"))
async def cb_reset_timer(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user:
        return

    email = callback.data.split(":", 1)[1]
    entry = get_email_entry_db(email, owner_id=callback.from_user.id)
    if not entry:
        await callback.answer("⚠️ البريد غير موجود أو انتهت صلاحيته.", show_alert=True)
        return

    new_expires_at = time.time() + EMAIL_DURATION_SECONDS
    update_email_expiry_db(email, callback.from_user.id, new_expires_at)
    entry["expires_at"] = new_expires_at

    await callback.answer("🔁 تم بدء ساعة جديدة من الأول!", show_alert=False)
    if callback.message:
        await callback.message.edit_text(
            build_email_card_text(entry, status_note="🔁 تم بدء ساعة جديدة كاملة من الأول"),
            reply_markup=inside_email_keyboard(email),
        )
        start_live_timer(callback.from_user.id, email, callback.message.chat.id, callback.message.message_id)


# --- حذف البريد وإطلاقه ---
@dp.callback_query(F.data.startswith("delete_email:"))
async def cb_delete_email(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user:
        return

    email = callback.data.split(":", 1)[1]
    delete_email_db(email, callback.from_user.id)
    await callback.answer("🗑️ تم حذف البريد وتحريره.")
    await show_main_menu(callback, edit=True)


# --- بريداتي المحفوظة ---
@dp.callback_query(F.data == "saved_emails")
async def cb_saved_emails(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user or not callback.message:
        return

    entries = get_user_emails_db(callback.from_user.id)
    if not entries:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✉️ إنشاء بريد عشوائي", callback_data="create_random_email")],
                [
                    InlineKeyboardButton(text="⬅️ رجوع", callback_data="back_main"),
                    InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main"),
                ],
            ]
        )
        await callback.message.edit_text(
            "📭 <b>لا توجد بريدات نشطة محفوظة حالياً</b>\n"
            "أنشئ بريداً جديداً ليظهر هنا مع عداده.",
            reply_markup=kb,
        )
        return

    lines = [
        f"📚 <b>بريداتك النشطة المحفوظة ({len(entries)}/{MAX_ACTIVE_EMAILS_PER_USER}):</b>\n"
    ]
    buttons: list[list[InlineKeyboardButton]] = []
    for entry in entries:
        em = entry["email"]
        cd = format_countdown(entry["expires_at"])
        badge = time_health_badge(entry["expires_at"])
        lines.append(f"• <code>{em}</code> — ⏱️ <code>{cd}</code> ({badge})")
        buttons.append([InlineKeyboardButton(text=f"📬 {em}", callback_data=f"open_email:{em}")])

    buttons.append(
        [
            InlineKeyboardButton(text="⬅️ رجوع", callback_data="back_main"),
            InlineKeyboardButton(text="🏠 القائمة الرئيسية", callback_data="back_main"),
        ]
    )
    await callback.message.edit_text(
        "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


# --- جلب قائمة الرسائل ومحتوى وحذف وتفريغ الرسائل مع تجديد تلقائي للتوكن ---
async def _authed_mailtm_request(
    method: str,
    url: str,
    token: str,
    email: str | None = None,
    password: str | None = None,
) -> tuple[int, dict | None, str]:
    active_token = token
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        headers = {"Authorization": f"Bearer {active_token}"}
        async with session.request(method, url, headers=headers) as resp:
            if resp.status == 401 and email and password:
                refreshed = await refresh_mailtm_token(email, password)
                if refreshed:
                    active_token = refreshed
                    headers = {"Authorization": f"Bearer {active_token}"}
                    async with session.request(method, url, headers=headers) as retry_resp:
                        data = None
                        if retry_resp.content_type == "application/json" or retry_resp.status == 200:
                            try:
                                data = await retry_resp.json()
                            except Exception:
                                data = None
                        return retry_resp.status, data, active_token
            data = None
            if resp.content_type == "application/json" or resp.status == 200:
                try:
                    data = await resp.json()
                except Exception:
                    data = None
            return resp.status, data, active_token


async def fetch_inbox_messages_list(
    token: str, email: str | None = None, password: str | None = None
) -> dict:
    status, data, _ = await _authed_mailtm_request(
        "GET", "https://api.mail.tm/messages", token, email=email, password=password
    )
    if status != 200 or not isinstance(data, dict):
        return {"ok": False, "error": "تعذر الوصول لصندوق الوارد حالياً."}

    members = data.get("hydra:member")
    if members is None:
        members = data.get("member") or []

    parsed_list: list[dict] = []
    for m in members:
        msg_id = m.get("id")
        if not msg_id:
            continue
        sender = ((m.get("from") or {}).get("address")) or "غير معروف"
        subject = m.get("subject") or "(بدون عنوان)"
        parsed_list.append({"id": str(msg_id), "sender": sender, "subject": subject})

    return {"ok": True, "messages": parsed_list}


async def fetch_single_message_detail(
    token: str, msg_id: str, email: str | None = None, password: str | None = None
) -> dict:
    status, msg_data, _ = await _authed_mailtm_request(
        "GET", f"https://api.mail.tm/messages/{msg_id}", token, email=email, password=password
    )
    if status != 200 or not isinstance(msg_data, dict):
        return {"ok": False, "error": "تعذر قراءة تفاصيل الرسالة."}

    sender = ((msg_data.get("from") or {}).get("address")) or "غير معروف"
    subject = msg_data.get("subject") or "(بدون عنوان)"
    raw_text = msg_data.get("text")
    raw_html = msg_data.get("html")
    if isinstance(raw_html, list):
        raw_html = "\n".join(str(x) for x in raw_html)

    raw_combined_for_links = f"{raw_text or ''}\n{raw_html or ''}"
    links = extract_verification_links(raw_combined_for_links)

    if raw_text and str(raw_text).strip():
        body = str(raw_text).strip()
    elif raw_html and str(raw_html).strip():
        body = html_to_readable_text(str(raw_html)) or "الرسالة تحتوي على محتوى HTML فقط."
    else:
        body = "لا يوجد نص ظاهر في هذه الرسالة."

    otp = extract_otp(subject, body)
    return {
        "ok": True,
        "sender": sender,
        "subject": subject,
        "body": body,
        "otp": otp,
        "links": links,
    }


async def delete_mailtm_message(
    token: str, msg_id: str, email: str | None = None, password: str | None = None
) -> bool:
    status, _, _ = await _authed_mailtm_request(
        "DELETE", f"https://api.mail.tm/messages/{msg_id}", token, email=email, password=password
    )
    return status in (200, 204)


def build_inbox_menu_text(email: str, messages_meta: list[dict]) -> str:
    lines = [
        "📥 <b>صندوق الوارد</b>",
        f"📬 <b>البريد:</b> <code>{email}</code>",
        f"📊 <b>عدد الرسائل:</b> <b>{len(messages_meta)}</b>\n",
        "👇 <b>اختر رسالة لقراءتها كاملة:</b>",
    ]
    for idx, item in enumerate(messages_meta[:8]):
        lines.append(f"{idx + 1}. <b>{item['subject']}</b> — <i>{item['sender']}</i>")
    return "\n".join(lines)


def build_single_message_text(email: str, detail: dict, auto_arrived: bool = False) -> str:
    body = detail["body"]
    if len(body) > 900:
        body = body[:900] + "\n\n...(تم اختصار باقي الرسالة)"
    otp_block = ""
    if detail.get("otp"):
        otp_block = (
            "════════════════════\n"
            f"🔑 <b>كود التفعيل (OTP):</b> <code>{detail['otp']}</code>\n"
            "════════════════════\n"
        )
    links = detail.get("links") or []
    links_part = ""
    if links:
        formatted_links = "\n".join(f"🔗 <code>{u}</code>" for u in links)
        links_part = f"\n🌐 <b>روابط التفعيل المستخرجة:</b>\n{formatted_links}\n"

    header = "⚡ <b>وصول رسالة جديدة تلقائياً!</b>" if auto_arrived else "📩 <b>تفاصيل الرسالة</b>"
    return (
        f"{header}\n"
        f"📬 <b>البريد:</b> <code>{email}</code>\n"
        f"👤 <b>المرسل:</b> {detail['sender']}\n"
        f"📝 <b>الموضوع:</b> {detail['subject']}\n"
        f"{otp_block}"
        f"{links_part}\n"
        f"<b>المحتوى:</b>\n<code>{body}</code>"
    )


@dp.callback_query(F.data.startswith("open_inbox:"))
async def cb_open_inbox(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user:
        return

    email = callback.data.split(":", 1)[1]
    entry = get_email_entry_db(email, owner_id=callback.from_user.id)
    if not entry:
        await callback.answer("⚠️ هذا البريد غير نشط.", show_alert=True)
        return

    set_active_email_db(callback.from_user.id, email)
    res = await fetch_inbox_messages_list(
        entry["token"], email=email, password=entry.get("password")
    )
    if not res.get("ok"):
        await callback.answer(f"⚠️ {res.get('error', 'حدث خطأ')}", show_alert=True)
        return

    msgs = res.get("messages") or []
    if not msgs:
        await callback.answer("📭 صندوق الوارد فارغ حالياً.", show_alert=True)
        return

    await callback.answer(f"📥 تم جلب {len(msgs)} رسالة")
    if callback.message:
        stop_live_timer(callback.message.chat.id, callback.message.message_id)
        await callback.message.edit_text(
            build_inbox_menu_text(email, msgs),
            reply_markup=inbox_list_keyboard(email, msgs),
        )


@dp.callback_query(F.data.startswith("refresh_inbox:"))
async def cb_refresh_inbox(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user:
        return

    email = callback.data.split(":", 1)[1]
    entry = get_email_entry_db(email, owner_id=callback.from_user.id)
    if not entry:
        await callback.answer("⚠️ هذا البريد غير نشط.", show_alert=True)
        return

    res = await fetch_inbox_messages_list(
        entry["token"], email=email, password=entry.get("password")
    )
    if not res.get("ok"):
        await callback.answer(f"⚠️ {res.get('error', 'حدث خطأ')}", show_alert=True)
        return

    msgs = res.get("messages") or []
    if not msgs:
        await callback.answer("📭 لا توجد رسائل جديدة حتى الآن.", show_alert=True)
        return

    await callback.answer("🔄 تم تحديث قائمة الرسائل")
    if callback.message:
        await callback.message.edit_text(
            build_inbox_menu_text(email, msgs),
            reply_markup=inbox_list_keyboard(email, msgs),
        )


@dp.callback_query(F.data.startswith("clear_inbox:"))
async def cb_clear_inbox(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user:
        return

    email = callback.data.split(":", 1)[1]
    entry = get_email_entry_db(email, owner_id=callback.from_user.id)
    if not entry:
        await callback.answer("⚠️ هذا البريد غير نشط.", show_alert=True)
        return

    listing = await fetch_inbox_messages_list(
        entry["token"], email=email, password=entry.get("password")
    )
    if not listing.get("ok"):
        await callback.answer("⚠️ تعذر الوصول للرسائل الآن.", show_alert=True)
        return

    msgs = listing.get("messages") or []
    if not msgs:
        await callback.answer("📭 الوارد فارغ أصلاً.", show_alert=True)
        return

    deleted_count = 0
    for m in msgs:
        msg_id = m["id"]
        if await delete_mailtm_message(
            entry["token"], msg_id, email=email, password=entry.get("password")
        ):
            deleted_count += 1
            notified_message_ids.discard(f"{email}:{msg_id}")

    await callback.answer(f"🗑️ تم حذف {deleted_count} رسالة من الوارد.")
    if callback.message:
        await callback.message.edit_text(
            build_email_card_text(entry, status_note=f"🗑️ تم تفريغ الوارد ({deleted_count} رسالة محذوفة)"),
            reply_markup=inside_email_keyboard(email),
        )
        start_live_timer(callback.from_user.id, email, callback.message.chat.id, callback.message.message_id)


@dp.callback_query(F.data.startswith("read_msg:"))
async def cb_read_msg(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user:
        return

    parts = callback.data.split(":", 2)
    if len(parts) != 3:
        return
    email, msg_id = parts[1], parts[2]
    entry = get_email_entry_db(email, owner_id=callback.from_user.id)
    if not entry:
        await callback.answer("⚠️ هذا البريد غير نشط.", show_alert=True)
        return

    detail = await fetch_single_message_detail(
        entry["token"], msg_id, email=email, password=entry.get("password")
    )
    if not detail.get("ok"):
        await callback.answer(f"⚠️ {detail.get('error', 'تعذر فتح الرسالة')}", show_alert=True)
        return

    notified_message_ids.add(f"{email}:{msg_id}")
    await callback.answer("📩 تم فتح الرسالة")
    if callback.message:
        await callback.message.edit_text(
            build_single_message_text(email, detail, auto_arrived=False),
            reply_markup=single_message_keyboard(email, msg_id),
        )


@dp.callback_query(F.data.startswith("del_msg:"))
async def cb_delete_single_message(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user:
        return

    parts = callback.data.split(":", 2)
    if len(parts) != 3:
        return
    email, msg_id = parts[1], parts[2]
    entry = get_email_entry_db(email, owner_id=callback.from_user.id)
    if not entry:
        await callback.answer("⚠️ هذا البريد غير نشط.", show_alert=True)
        return

    deleted = await delete_mailtm_message(
        entry["token"], msg_id, email=email, password=entry.get("password")
    )
    if not deleted:
        await callback.answer("⚠️ تعذر حذف الرسالة الآن.", show_alert=True)
        return

    notified_message_ids.discard(f"{email}:{msg_id}")
    await callback.answer("🗑️ تم حذف الرسالة بنجاح.")
    listing = await fetch_inbox_messages_list(
        entry["token"], email=email, password=entry.get("password")
    )
    msgs = listing.get("messages") or [] if listing.get("ok") else []
    if callback.message:
        if msgs:
            await callback.message.edit_text(
                build_inbox_menu_text(email, msgs),
                reply_markup=inbox_list_keyboard(email, msgs),
            )
        else:
            await callback.message.edit_text(
                build_email_card_text(entry, status_note="🗑️ تم حذف الرسالة والوارد فارغ الآن"),
                reply_markup=inside_email_keyboard(email),
            )


# --- زر Refresh داخل بطاقة البريد (يحدّث العداد وينبّه عند اقتراب الانتهاء) ---
@dp.callback_query(F.data.startswith("refresh_email:"))
async def cb_refresh_email(callback: types.CallbackQuery) -> None:
    if not await enforce_subscription(callback) or not callback.from_user:
        return

    email = callback.data.split(":", 1)[1]
    entry = get_email_entry_db(email, owner_id=callback.from_user.id)
    if not entry:
        await callback.answer("⚠️ هذا البريد غير نشط.", show_alert=True)
        return

    set_active_email_db(callback.from_user.id, email)
    cd = format_countdown(entry["expires_at"])
    rem_sec = remaining_seconds(entry["expires_at"])
    alert_msg = (
        f"⚠️ تبقى {cd} فقط! اضغط إعادة ضبط الساعة لتجديد البريد."
        if 0 < rem_sec <= LOW_TIME_WARNING_SECONDS
        else f"🔄 تم تحديث العداد ({cd})"
    )
    await callback.answer(alert_msg, show_alert=0 < rem_sec <= LOW_TIME_WARNING_SECONDS)
    if callback.message:
        await callback.message.edit_text(
            build_email_card_text(entry, status_note="🔄 تم تحديث العداد الآن"),
            reply_markup=inside_email_keyboard(email),
        )
        start_live_timer(callback.from_user.id, email, callback.message.chat.id, callback.message.message_id)


# --- لوحة تحكم الأدمن عبر زر الكيبورد السفلي فقط ---
def build_admin_dashboard_text() -> str:
    bot_badge = "🟢 البوت مفتوح" if is_bot_open() else "🔴 البوت مغلق"
    return (
        "🎛️ <b>لوحة تحكم الأدمن — Shadow Mail</b>\n"
        f"حالة البوت: <b>{bot_badge}</b>\n\n"
        "اختر الإجراء المطلوب:"
    )


async def send_admin_dashboard(message: types.Message, edit: bool = False) -> None:
    text = build_admin_dashboard_text()
    markup = admin_panel_keyboard()
    if edit:
        try:
            await message.edit_text(text, reply_markup=markup)
            return
        except Exception:
            pass
    await message.answer(text, reply_markup=markup)


@dp.message(F.text.in_({"🎛️ لوحة تحكم الأدمن", "🙈 إخفاء لوحة التحكم"}))
async def handle_admin_keyboard_toggle(message: types.Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await enforce_subscription(message)
        return

    await state.clear()
    txt = (message.text or "").strip()
    if txt == "🙈 إخفاء لوحة التحكم":
        await message.answer(
            "🙈 <b>تم إخفاء لوحة تحكم الأدمن</b>\nاضغط زر <b>🎛️ لوحة تحكم الأدمن</b> بجانب خانة النص لإظهارها مجدداً.",
            reply_markup=admin_toggle_keyboard(panel_visible=False),
        )
    else:
        await message.answer(
            "🎛️ <b>تم إظهار لوحة تحكم الأدمن</b>",
            reply_markup=admin_toggle_keyboard(panel_visible=True),
        )
        await send_admin_dashboard(message, edit=False)


@dp.callback_query(F.data == "admin_toggle_bot")
async def cb_admin_toggle_bot(callback: types.CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return

    currently_open = is_bot_open()
    new_open_state = not currently_open
    set_bot_open(new_open_state)

    recipients = [uid for uid in get_known_users() if not is_admin(uid) and not is_user_banned(uid)]
    if not new_open_state:
        await callback.answer("🔴 تم إغلاق البوت وإرسال إشعار الصيانة للمستخدمين.", show_alert=True)
        for uid in recipients:
            try:
                await bot.send_message(
                    chat_id=uid,
                    text=build_maintenance_message(),
                    reply_markup=ReplyKeyboardRemove(),
                )
                await asyncio.sleep(0.05)
            except Exception:
                pass
    else:
        await callback.answer("🟢 تم فتح البوت وإرسال إشعار التشغيل للمستخدمين.", show_alert=True)
        for uid in recipients:
            try:
                await bot.send_message(
                    chat_id=uid,
                    text=build_reopened_message(),
                    reply_markup=bot_reopened_keyboard(),
                )
                await asyncio.sleep(0.05)
            except Exception:
                pass

    if callback.message:
        await send_admin_dashboard(callback.message, edit=True)


@dp.callback_query(F.data == "admin_lookup")
async def cb_admin_lookup(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_for_lookup_query)
    await callback.answer("🔍 أرسل User ID أو بريد")
    if callback.message:
        await callback.message.edit_text(
            "🔍 <b>بحث سريع عن مستخدم أو بريد</b>\n\n"
            "أرسل الآن رقم <code>User ID</code> أو عنوان <code>البريد المؤقت</code> لفحص حالته:",
            reply_markup=admin_back_keyboard("admin_panel"),
        )


@dp.message(AdminStates.waiting_for_lookup_query)
async def handle_admin_lookup_query(message: types.Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await state.clear()
        return
    query = (message.text or "").strip()
    await state.clear()

    if query.isdigit():
        uid = int(query)
        banned = is_user_banned(uid)
        subbed = await check_real_subscription(uid)
        user_emails = get_user_emails_db(uid)
        active_em = get_active_email_db(uid)
        if user_emails:
            em_lines = "\n".join(
                f"   ◦ <code>{e['email']}</code> — ⏱️ <code>{format_countdown(e['expires_at'])}</code>"
                for e in user_emails
            )
        else:
            em_lines = "   ◦ لا توجد بريدات نشطة حالياً"
        report = (
            "🔍 <b>نتيجة البحث عن مستخدم</b>\n\n"
            f"• المعرف: <code>{uid}</code>\n"
            f"• الحالة: <b>{'🚫 محظور' if banned else '✅ غير محظور'}</b>\n"
            f"• اشتراك القناة: <b>{'✅ مشترك' if subbed else '❌ غير مشترك'}</b>\n"
            f"• البريد النشط الحالي: <code>{active_em or 'لا يوجد'}</code>\n"
            f"• البريدات ({len(user_emails)}/{MAX_ACTIVE_EMAILS_PER_USER}):\n{em_lines}"
        )
        await message.answer(report, reply_markup=admin_panel_keyboard())
        return

    entry = get_email_entry_db(query)
    if entry:
        report = (
            "🔍 <b>نتيجة البحث عن بريد</b>\n\n"
            f"• البريد: <code>{entry['email']}</code>\n"
            f"• المالك (ID): <code>{entry['owner_id']}</code>\n"
            f"• المتبقي: <code>{format_countdown(entry['expires_at'])}</code> ({time_health_badge(entry['expires_at'])})\n"
            f"• ينتهي الساعة: <b>{format_end_clock(entry['expires_at'])}</b>"
        )
    else:
        report = f"🔍 لم يتم العثور على بريد نشط مطابق لـ <code>{query}</code>."
    await message.answer(report, reply_markup=admin_panel_keyboard())


@dp.callback_query(F.data == "admin_backup")
async def cb_admin_backup(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return

    await callback.answer("💾 جاري تجهيز ملف النسخة الاحتياطية...")
    payload = export_backup_payload()
    raw_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    stamp = datetime.now(timezone(timedelta(hours=TIMEZONE_OFFSET_HOURS))).strftime("%Y%m%d_%H%M%S")
    doc = BufferedInputFile(raw_bytes, filename=f"shadow_mail_backup_{stamp}.json")

    if callback.message:
        await callback.message.answer_document(
            document=doc,
            caption=(
                "💾 <b>نسخة احتياطية كاملة — Shadow Mail</b>\n"
                f"• المستخدمون: <b>{len(payload['users'])}</b>\n"
                f"• البريدات: <b>{len(payload['emails'])}</b>\n"
                f"• المحظورون: <b>{len(payload['banned_users'])}</b>"
            ),
            reply_markup=admin_panel_keyboard(),
        )


@dp.callback_query(F.data == "admin_restore")
async def cb_admin_restore(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_restore_file)
    await callback.answer("♻️ أرسل ملف النسخة الاحتياطية")
    if callback.message:
        await callback.message.edit_text(
            "♻️ <b>استرداد النسخة الاحتياطية</b>\n\n"
            "أرسل الآن <b>ملف النسخة الاحتياطية (JSON)</b> الذي تم تصديره مسبقاً لاستعادة جميع البيانات القديمة:",
            reply_markup=admin_back_keyboard("admin_panel"),
        )


@dp.message(AdminStates.waiting_for_restore_file)
async def handle_admin_restore_file(message: types.Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await state.clear()
        return

    doc = message.document
    if not doc:
        await message.answer(
            "⚠️ أرسل <b>ملفاً مرفقاً</b> (Document) بصيغة JSON، أو اضغط رجوع للوحة الأدمن.",
            reply_markup=admin_back_keyboard("admin_panel"),
        )
        return

    if doc.file_size and doc.file_size > 5 * 1024 * 1024:
        await message.answer("⚠️ حجم الملف كبير جداً؛ أرسل ملف نسخة احتياطية صالح.")
        return

    buf = io.BytesIO()
    await bot.download(doc, destination=buf)
    buf.seek(0)

    try:
        parsed = json.loads(buf.read().decode("utf-8"))
    except Exception:
        await message.answer(
            "⚠️ تعذر قراءة ملف JSON؛ تأكد من إرسال ملف النسخة الاحتياطية الأصلي دون تعديل.",
            reply_markup=admin_back_keyboard("admin_panel"),
        )
        return

    ok, info_msg = import_backup_payload(parsed)
    await state.clear()

    if not ok:
        await message.answer(f"❌ <b>فشلت الاستعادة:</b> {info_msg}", reply_markup=admin_panel_keyboard())
        return

    await message.answer(
        f"✅ <b>تم استرداد النسخة الاحتياطية بنجاح</b>\n{info_msg}",
        reply_markup=admin_panel_keyboard(),
    )


@dp.callback_query(F.data == "admin_panel")
async def cb_admin_panel(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ هذا القسم خاص بالأدمن فقط.", show_alert=True)
        return
    await callback.answer("🎛️ لوحة تحكم الأدمن")
    if callback.message:
        stop_live_timer(callback.message.chat.id, callback.message.message_id)
        await send_admin_dashboard(callback.message, edit=True)


@dp.callback_query(F.data == "admin_stats")
async def cb_admin_stats(callback: types.CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return
    await callback.answer("📈 جاري فحص الإحصائيات...")
    mailtm_status = await check_mailtm_health()
    robot_block = await fetch_uptimerobot_details("shadowmail.onrender.com")
    bot_status = "🟢 مفتوح" if is_bot_open() else "🔴 مغلق"
    text = (
        "📈 <b>إحصائيات Shadow Mail</b>\n\n"
        f"• حالة البوت: <b>{bot_status}</b>\n"
        f"{robot_block}\n"
        f"• المستخدمون المسجلون: <b>{len(get_known_users())}</b>\n"
        f"• البريدات النشطة حالياً: <b>{count_active_emails_db()}</b>\n"
        f"• المحظورون: <b>{len(get_banned_users())}</b>\n"
        f"• مزود Mail.tm: <b>{mailtm_status}</b>\n"
        f"• القناة: <code>{CHANNEL_ID or 'غير محدد'}</code>\n"
        f"• فرق التوقيت: <code>{TIMEZONE_OFFSET_HOURS:+.1f}h</code>"
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=admin_back_keyboard("admin_panel"))


@dp.callback_query(F.data == "admin_post_channel")
async def cb_admin_post_channel(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return
    if not CHANNEL_ID:
        await callback.answer("⚠️ تأكد من ضبط CHANNEL_ID في Render.", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_channel_post)
    await callback.answer("📣 أرسل النص أو الصورة للقناة")
    if callback.message:
        await callback.message.edit_text(
            "📣 <b>إرسال منشور إلى القناة</b>\n\n"
            "أرسل الآن <b>نص المنشور</b> أو <b>صورة مع تعليق</b> ليتم تجهيزها للنشر في القناة:",
            reply_markup=admin_back_keyboard("admin_panel"),
        )


@dp.message(AdminStates.waiting_for_channel_post)
async def handle_admin_channel_content(message: types.Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await state.clear()
        return

    photo_file_id = message.photo[-1].file_id if message.photo else None
    raw_caption = (message.caption if photo_file_id else message.text) or ""
    if not photo_file_id and not raw_caption.strip():
        await message.answer("⚠️ أرسل نصاً أو صورة مع نص لنشره في القناة.")
        return

    formatted_body = (
        "✨ <b>رسالة جديدة من Shadow Mail</b> ✨\n"
        "────────────────────\n"
        f"{raw_caption.strip()}\n"
        "────────────────────\n"
        "💌 <i>بريدك المؤقت السريع والآمن</i>"
    )
    await state.update_data(
        channel_photo_id=photo_file_id,
        channel_formatted_text=formatted_body,
    )
    await state.set_state(AdminStates.waiting_for_channel_button)
    await message.answer(
        "🔗 <b>إضافة زر رابط أسفل المنشور (اختياري)</b>\n\n"
        "أرسل الزر بالصيغة التالية: <code>نص الزر | https://example.com</code>\n"
        "أو أرسل كلمة <code>تخطي</code> للنشر بدون زر إضافي.",
        reply_markup=admin_back_keyboard("admin_panel"),
    )


@dp.message(AdminStates.waiting_for_channel_button)
async def handle_admin_channel_button_and_publish(message: types.Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await state.clear()
        return

    data = await state.get_data()
    photo_file_id = data.get("channel_photo_id")
    formatted_text = data.get("channel_formatted_text") or ""
    raw_input = (message.text or "").strip()

    reply_markup = None
    if raw_input.lower() not in {"تخطي", "skip", "-"}:
        if "|" not in raw_input:
            await message.answer(
                "⚠️ استخدم الصيغة: <code>نص الزر | https://example.com</code> أو أرسل <code>تخطي</code>."
            )
            return
        btn_text, btn_url = [x.strip() for x in raw_input.split("|", 1)]
        if not btn_text or not re.fullmatch(r"https?://\S+", btn_url):
            await message.answer("⚠️ تأكد من كتابة نص الزر ورابط صحيح يبدأ بـ http:// أو https://")
            return
        reply_markup = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=btn_text, url=btn_url)]]
        )

    try:
        if photo_file_id:
            await bot.send_photo(
                chat_id=CHANNEL_ID,
                photo=photo_file_id,
                caption=formatted_text,
                reply_markup=reply_markup,
            )
        else:
            await bot.send_message(
                chat_id=CHANNEL_ID,
                text=formatted_text,
                reply_markup=reply_markup,
            )
        await state.clear()
        await message.answer(
            "🎉 <b>تم نشر المنشور في القناة بنجاح.</b>",
            reply_markup=admin_panel_keyboard(),
        )
    except Exception as e:
        await notify_admins_error("admin_post_channel", str(e))
        await state.clear()
        await message.answer(
            "😅 <b>تعذر النشر في القناة</b>\n"
            "تأكد من أن البوت مشرف (Admin) في القناة وله صلاحية النشر، وأن <code>CHANNEL_ID</code> صحيح.",
            reply_markup=admin_panel_keyboard(),
        )


@dp.callback_query(F.data == "admin_broadcast")
async def cb_admin_broadcast(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_for_broadcast)
    await callback.answer("📡 اكتب رسالة الإذاعة")
    if callback.message:
        await callback.message.edit_text(
            "📡 <b>إذاعة لجميع المستخدمين</b>\n\n"
            "أرسل الآن نص الرسالة التي تريد بثها لجميع المستخدمين المسجلين:",
            reply_markup=admin_back_keyboard("admin_panel"),
        )


@dp.message(AdminStates.waiting_for_broadcast)
async def handle_admin_broadcast(message: types.Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await state.clear()
        return
    if not message.text:
        await message.answer("⚠️ أرسل نصاً واضحاً للإذاعة.")
        return

    recipients = get_known_users()
    sent_count = 0
    failed_count = 0
    broadcast_text = (
        "📡 <b>تنبيه من إدارة Shadow Mail</b>\n"
        "────────────────────\n"
        f"{message.text}"
    )
    for uid in recipients:
        try:
            await bot.send_message(chat_id=uid, text=broadcast_text)
            sent_count += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed_count += 1

    await state.clear()
    await message.answer(
        f"✅ <b>اكتملت الإذاعة</b>\n• وصلت إلى: <b>{sent_count}</b>\n• تعذر وصولها: <b>{failed_count}</b>",
        reply_markup=admin_panel_keyboard(),
    )


@dp.callback_query(F.data == "admin_dm_user")
async def cb_admin_dm_user(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_for_dm_target)
    await callback.answer("✉️ أدخل User ID")
    if callback.message:
        await callback.message.edit_text(
            "✉️ <b>إرسال رسالة مباشرة لمستخدم</b>\n\n"
            "أرسل الآن رقم <code>User ID</code> الخاص بالمستخدم المستهدف:",
            reply_markup=admin_back_keyboard("admin_panel"),
        )


@dp.message(AdminStates.waiting_for_dm_target)
async def handle_admin_dm_target(message: types.Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await state.clear()
        return
    raw_id = (message.text or "").strip()
    if not raw_id.isdigit():
        await message.answer("⚠️ أرسل رقماً صحيحاً لـ User ID.")
        return
    await state.update_data(dm_target_id=int(raw_id))
    await state.set_state(AdminStates.waiting_for_dm_text)
    await message.answer(
        f"✍️ اكتب الآن الرسالة التي تريد إرسالها إلى المستخدم <code>{raw_id}</code>:",
        reply_markup=admin_back_keyboard("admin_panel"),
    )


@dp.message(AdminStates.waiting_for_dm_text)
async def handle_admin_dm_text(message: types.Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await state.clear()
        return
    if not message.text:
        await message.answer("⚠️ أرسل نص الرسالة.")
        return
    data = await state.get_data()
    target_id = data.get("dm_target_id")
    await state.clear()
    if not target_id:
        await message.answer("⚠️ تعذر تحديد المستخدم.", reply_markup=admin_panel_keyboard())
        return
    try:
        await bot.send_message(
            chat_id=int(target_id),
            text=f"💌 <b>رسالة مباشرة من الإدارة</b>\n────────────────────\n{message.text}",
        )
        await message.answer(
            f"✅ تم إرسال الرسالة إلى <code>{target_id}</code> بنجاح.",
            reply_markup=admin_panel_keyboard(),
        )
    except Exception as e:
        logging.error(f"DM error to {target_id}: {e}")
        await message.answer(
            f"❌ تعذر إرسال الرسالة إلى <code>{target_id}</code>.",
            reply_markup=admin_panel_keyboard(),
        )


@dp.callback_query(F.data == "admin_bans")
async def cb_admin_bans(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("⛔ خاص بالأدمن فقط.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_for_unban_id)
    banned = get_banned_users()
    banned_str = "، ".join(f"<code>{u}</code>" for u in banned[:20]) if banned else "لا يوجد محظورون حالياً"
    await callback.answer("🚫 إدارة المحظورين")
    if callback.message:
        await callback.message.edit_text(
            "🚫 <b>إدارة المحظورين وفك الحظر</b>\n\n"
            f"• عدد المحظورين: <b>{len(banned)}</b>\n"
            f"• القائمة: {banned_str}\n\n"
            "أرسل رقم <code>User ID</code> لفك الحظر عنه فوراً:",
            reply_markup=admin_back_keyboard("admin_panel"),
        )


@dp.message(AdminStates.waiting_for_unban_id)
async def handle_admin_unban_id(message: types.Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await state.clear()
        return
    raw_id = (message.text or "").strip()
    if not raw_id.isdigit():
        await message.answer("⚠️ أرسل رقماً صحيحاً لـ User ID لفك الحظر.")
        return
    uid = int(raw_id)
    unban_user_db(uid)
    channel_strikes.pop(uid, None)
    await state.clear()

    notified_user = False
    try:
        await bot.send_message(
            chat_id=uid,
            text=build_unbanned_user_message(),
            reply_markup=bot_reopened_keyboard(),
        )
        notified_user = True
    except Exception as e:
        logging.warning(f"Could not notify unbanned user {uid}: {e}")

    notify_status = (
        "تم إرسال إشعار فك الحظر والتحذير مع زر <code>/start</code> إلى المستخدم."
        if notified_user
        else "تم فك الحظر في قاعدة البيانات، لكن تعذر إرسال الرسالة الخاصة للمستخدم (ربما حظر البوت)."
    )
    await message.answer(
        f"✅ <b>تم فك الحظر عن المستخدم <code>{uid}</code> بنجاح.</b>\n• {notify_status}",
        reply_markup=admin_panel_keyboard(),
    )


# --- حماية أي ضغطة زر أو رسالة أخرى بالتحقق الإجباري من القناة ---
@dp.callback_query()
async def guard_any_callback(callback: types.CallbackQuery) -> None:
    await enforce_subscription(callback)


@dp.message()
async def guard_any_message(message: types.Message) -> None:
    if message.from_user and is_admin(message.from_user.id):
        await message.answer(
            "🎛️ استخدم زر <b>🎛️ لوحة تحكم الأدمن</b> بجانب خانة النص لإدارة البوت.",
            reply_markup=admin_toggle_keyboard(panel_visible=False),
        )
        return
    await enforce_subscription(message)


# --- سيرفر الويب والـ Webhook ---
async def handle_ping(request: web.Request) -> web.Response:
    return web.Response(text="Shadow Mail Bot is Running!")


async def on_startup(bot: Bot) -> None:
    global periodic_cleanup_task, periodic_backup_task
    init_db()
    resume_active_watchers_on_startup()
    if periodic_cleanup_task is None or periodic_cleanup_task.done():
        periodic_cleanup_task = asyncio.create_task(_periodic_cleanup_worker())
    if periodic_backup_task is None or periodic_backup_task.done():
        periodic_backup_task = asyncio.create_task(_periodic_backup_worker())
    if not RENDER_EXTERNAL_URL:
        await notify_admins_error("on_startup", "RENDER_EXTERNAL_URL is missing!")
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
