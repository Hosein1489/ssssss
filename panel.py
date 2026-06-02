import json
import os
import re
import shutil
import telebot
import telebot.apihelper as apihelper
from telebot import types
import time
import threading
from datetime import datetime
from zoneinfo import ZoneInfo
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from pathlib import Path

import jdatetime

from platforms import (
    send_telegram, send_bale, send_rubika, send_whatsapp, get_bale_file_path, forward_to_all, AUDIO_EXTENSIONS,
    _safe_remove, download_file, edit_messages_in_channels, delete_messages_in_channels,
    _bale_message_id, _rubika_message_id, publish_instagram_story, instagram_is_configured,
    test_instagram_login, clear_instagram_session,
    start_whatsapp_login, whatsapp_is_connected, whatsapp_is_configured, logout_whatsapp,
    get_whatsapp_manager, whatsapp_runs_in_this_process, normalize_wa_phone,
)

BASE_DIR = Path(__file__).resolve().parent
SCHEDULED_MEDIA_DIR = BASE_DIR / "scheduled_media"
STORY_MEDIA_DIR = BASE_DIR / "story_media"
IG_SESSION_FILE = BASE_DIR / "instagram_session.json"
WA_SESSION_DIR = BASE_DIR / "whatsapp_session"
WA_LOGIN_REQUEST_FILE = WA_SESSION_DIR / "login_request.json"
WA_LOGOUT_REQUEST_FILE = WA_SESSION_DIR / "logout_request.json"
_bale_notify_bot = None
_bale_api_url = "https://tapi.bale.ai/bot{0}/{1}"
_bale_file_url = "https://tapi.bale.ai/file/bot{0}/{1}"
POSTS_FILE = BASE_DIR / "posts.json"
_posts_lock = threading.Lock()
IRAN_TZ = ZoneInfo("Asia/Tehran")
SCHEDULE_FORMAT_HINT = "1405/03/12 15:30"
_PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
SCHEDULE_TIME_PROMPT = (
    "⏰ **زمان ارسال پست** (ساعت ایران 🇮🇷)\n\n"
    "تاریخ **شمسی** را به این شکل بفرستید:\n"
    f"`{SCHEDULE_FORMAT_HINT}`\n\n"
    "📌 سال/ماه/روز  ساعت:دقیقه\n"
    "📌 ثانیه لازم نیست\n"
    "📌 مثال: `1405/03/14 18:45`"
)
PANEL_MODE = os.environ.get("ADMIN_BOT_MODE", "telegram")

with open(BASE_DIR / "config.json", "r", encoding="utf-8") as f:
    CONFIG = json.load(f)

if "admin_tags" not in CONFIG:
    CONFIG["admin_tags"] = {}
if "fixed_footer_text" not in CONFIG:
    CONFIG["fixed_footer_text"] = ""
if "channels" not in CONFIG:
    CONFIG["channels"] = []
if "instagram" not in CONFIG:
    CONFIG["instagram"] = {
        "enabled": False,
        "username": "",
        "password": "",
    }
if "whatsapp" not in CONFIG:
    CONFIG["whatsapp"] = {"enabled": False}
CONFIG.pop("whatsapp_token", None)
CONFIG.pop("whatsapp_phone_number_id", None)

CHANNELS = CONFIG["channels"]
TELEGRAM_BOT_TOKEN = CONFIG.get('bot_token', '')
BALE_BOT_TOKEN = CONFIG.get('bale_bot_token', '')

def _normalize_user_id(user_id):
    if user_id is None:
        return None
    try:
        return int(user_id)
    except (TypeError, ValueError):
        return str(user_id)


def _normalize_user_id_list(user_ids):
    return [_normalize_user_id(uid) for uid in (user_ids or [])]


if PANEL_MODE == 'bale':
    apihelper.API_URL = 'https://tapi.bale.ai/bot{0}/{1}'
    apihelper.FILE_URL = 'https://tapi.bale.ai/file/bot{0}/{1}'
    BOT_TOKEN = BALE_BOT_TOKEN
    MAIN_ADMIN_ID = _normalize_user_id(
        CONFIG.get('bale_main_admin_id') or CONFIG.get('main_admin_id')
    )
    OTHER_ADMINS = _normalize_user_id_list(
        CONFIG.get('bale_other_admins', CONFIG.get('other_admins', []))
    )
    PANEL_NAME = 'بله'
else:
    BOT_TOKEN = CONFIG['bot_token']
    MAIN_ADMIN_ID = _normalize_user_id(CONFIG['main_admin_id'])
    OTHER_ADMINS = _normalize_user_id_list(CONFIG['other_admins'])
    PANEL_NAME = 'تلگرام'

bot = telebot.TeleBot(BOT_TOKEN)
bot.temp_data = {}
bot.scheduled_posts = {}
bot.schedule_thread = None

def save_config():
    CONFIG["channels"] = CHANNELS
    with open(BASE_DIR / "config.json", "w", encoding="utf-8") as f:
        json.dump(CONFIG, f, ensure_ascii=False, indent=2)


def _other_admins_key():
    return "bale_other_admins" if PANEL_MODE == "bale" else "other_admins"


def save_other_admins():
    CONFIG[_other_admins_key()] = OTHER_ADMINS
    save_config()


def _escape_markdown(text) -> str:
    if text is None:
        return "—"
    s = str(text)
    for ch in ("\\", "_", "*", "`", "["):
        s = s.replace(ch, "\\" + ch)
    return s


def _md_inline_code(text) -> str:
    return str(text if text is not None else "—").replace("`", "'")


def _admin_info(user) -> dict:
    if not user:
        return {"admin_id": None, "admin_name": "نامشخص", "admin_username": "—"}
    parts = [user.first_name or "", user.last_name or ""]
    name = " ".join(p for p in parts if p).strip() or "بدون نام"
    username = f"@{user.username}" if getattr(user, "username", None) else "—"
    return {"admin_id": user.id, "admin_name": name, "admin_username": username}


def _load_posts_db() -> dict:
    with _posts_lock:
        if not POSTS_FILE.is_file():
            return {}
        with open(POSTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}


def _save_posts_db(posts: dict) -> None:
    with _posts_lock:
        with open(POSTS_FILE, "w", encoding="utf-8") as f:
            json.dump(posts, f, ensure_ascii=False, indent=2)


def _new_post_id() -> str:
    return f"post_{int(time.time())}_{os.urandom(3).hex()}"


def _save_post(record: dict) -> None:
    posts = _load_posts_db()
    posts[record["id"]] = record
    _save_posts_db(posts)
    if record.get("status") == "pending":
        bot.scheduled_posts[record["id"]] = record


def _get_post(post_id: str) -> dict | None:
    return _load_posts_db().get(post_id)


def _update_post(post_id: str, **fields) -> dict | None:
    posts = _load_posts_db()
    if post_id not in posts:
        return None
    posts[post_id].update(fields)
    _save_posts_db(posts)
    status = fields.get("status", posts[post_id].get("status"))
    if status != "pending":
        bot.scheduled_posts.pop(post_id, None)
    elif post_id not in bot.scheduled_posts:
        bot.scheduled_posts[post_id] = posts[post_id]
    return posts[post_id]


def _posts_by_status(status: str) -> dict:
    return {k: v for k, v in _load_posts_db().items() if v.get("status") == status}


def _sync_scheduled_cache() -> None:
    bot.scheduled_posts = _posts_by_status("pending")


def _post_button_label(post: dict) -> str:
    when = post.get("scheduled_time") or post.get("sent_at") or post.get("cancelled_at") or ""
    preview = (post.get("text") or "").replace("\n", " ")[:28]
    return f"{when} | {preview}"


def _format_post_details(post: dict, status: str) -> str:
    text_body = _escape_markdown((post.get("text") or "")[:800])
    lines = [
        f"🆔 `{_md_inline_code(post.get('id', '—'))}`",
        f"📎 نوع: {_escape_markdown(_schedule_media_label(post))}",
        f"📝 **متن:**\n{text_body}",
    ]
    if post.get("button_text"):
        lines.append(
            f"🔘 دکمه: `{_md_inline_code(post['button_text'])}` → "
            f"{_escape_markdown(post.get('button_url', ''))}"
        )

    admin_name = _escape_markdown(post.get("admin_name", "—"))
    admin_id = _md_inline_code(post.get("admin_id", "—"))
    admin_user = _escape_markdown(post.get("admin_username", "—"))
    panel = _escape_markdown(post.get("panel", PANEL_NAME))

    if status == "pending":
        lines.append(f"⏰ **زمان ارسال:** `{_md_inline_code(post.get('scheduled_time', '—'))}` (شمسی/ایران)")
        lines.append(f"👤 **ثبت‌کننده:** {admin_name}")
        lines.append(f"🆔 آیدی: `{admin_id}` | 📛 {admin_user}")
        lines.append(f"📱 پنل: {panel}")
    elif status == "sent":
        lines.append(f"⏰ **ارسال شده:** `{_md_inline_code(post.get('sent_at', '—'))}`")
        lines.append(f"👤 **ادمین:** {admin_name}")
        lines.append(f"🆔 آیدی: `{admin_id}`")
        lines.append(f"📛 یوزرنیم: {admin_user}")
        lines.append(f"📱 پنل: {panel}")
        if post.get("results"):
            results = "\n".join(_escape_markdown(r) for r in post["results"])
            lines.append("📤 **نتیجه:**\n" + results)
        if post.get("edited_at"):
            lines.append(f"✏️ **آخرین ویرایش:** `{_md_inline_code(post.get('edited_at'))}`")
    elif status == "cancelled":
        lines.append(f"⏰ **زمان برنامه‌ریزی:** `{_md_inline_code(post.get('scheduled_time', '—'))}`")
        lines.append(f"❌ **لغو شده:** `{_md_inline_code(post.get('cancelled_at', '—'))}`")
        lines.append(f"👤 **ثبت‌کننده:** {admin_name} (`{admin_id}`)")
        if post.get("cancelled_by_name"):
            cname = _escape_markdown(post["cancelled_by_name"])
            cid = _md_inline_code(post.get("cancelled_by_id"))
            lines.append(f"🚫 **لغو توسط:** {cname} (`{cid}`)")

    return "\n\n".join(lines)


def get_posts_status_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    pending_count = len(_posts_by_status("pending"))
    sent_count = len(_posts_by_status("sent"))
    cancelled_count = len(_posts_by_status("cancelled"))
    keyboard.add(
        types.InlineKeyboardButton(f"✅ پست‌های ارسال‌شده ({sent_count})", callback_data="posts_sent"),
        types.InlineKeyboardButton(f"⏳ پست‌های در حال ارسال ({pending_count})", callback_data="posts_pending"),
        types.InlineKeyboardButton(f"❌ پست‌های لغو‌شده ({cancelled_count})", callback_data="posts_cancelled"),
        types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main"),
    )
    return keyboard


def get_posts_list_keyboard(status: str):
    posts = _posts_by_status(status)
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    sort_key = "scheduled_timestamp" if status == "pending" else "sent_timestamp" if status == "sent" else "cancelled_timestamp"
    sorted_posts = sorted(
        posts.items(),
        key=lambda item: item[1].get(sort_key) or item[1].get("created_timestamp") or 0,
        reverse=True,
    )
    for post_id, post in sorted_posts[:30]:
        keyboard.add(types.InlineKeyboardButton(_post_button_label(post), callback_data=f"pview~{status}~{post_id}"))
    if not sorted_posts:
        keyboard.add(types.InlineKeyboardButton("— خالی —", callback_data="posts_status"))
    keyboard.add(types.InlineKeyboardButton("🔙 بازگشت", callback_data="posts_status"))
    return keyboard


def get_post_detail_keyboard(status: str, post_id: str):
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    if status in ("pending", "sent"):
        keyboard.add(types.InlineKeyboardButton("✏️ ویرایش", callback_data=f"pedit~{status}~{post_id}"))
    if status == "pending":
        keyboard.add(types.InlineKeyboardButton("🚫 لغو ارسال", callback_data=f"pcancel~{post_id}"))
    elif status == "sent":
        keyboard.add(types.InlineKeyboardButton("🗑️ حذف از کانال‌ها", callback_data=f"pdelete~{post_id}"))
    keyboard.add(types.InlineKeyboardButton("🔙 بازگشت به لیست", callback_data=f"posts_{status}"))
    return keyboard


def get_post_edit_keyboard(status: str, post_id: str):
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    keyboard.add(types.InlineKeyboardButton("📝 ویرایش متن", callback_data=f"pedit_text~{status}~{post_id}"))
    if status == "pending":
        keyboard.add(types.InlineKeyboardButton("⏰ ویرایش زمان", callback_data=f"pedit_time~{post_id}"))
    keyboard.add(types.InlineKeyboardButton("🔙 بازگشت", callback_data=f"pview~{status}~{post_id}"))
    return keyboard


def _record_instant_post(user, text: str, results: list, channel_messages: list | None = None, **extra) -> None:
    record = {
        "id": _new_post_id(),
        "status": "sent",
        "send_type": "instant",
        "text": text,
        "body_text": extra.get("body_text") if extra.get("body_text") is not None else extract_post_body_text(text),
        "button_text": extra.get("button_text"),
        "button_url": extra.get("button_url"),
        "media_type": extra.get("media_type"),
        "is_voice": extra.get("is_voice", False),
        "sent_at": format_jalali(now_iran()),
        "sent_timestamp": now_iran().timestamp(),
        "created_timestamp": time.time(),
        "results": results,
        "channel_messages": channel_messages or [],
        "panel": PANEL_NAME,
        **_admin_info(user),
    }
    _save_post(record)


def _channel_message_from_send(platform: str, channel_id: str, ok: bool, info, has_media=False, media_type=None) -> dict | None:
    if not ok or not info:
        return None
    if platform == "bale" and isinstance(info, dict):
        message_id = _bale_message_id(info)
        return {
            "platform": platform,
            "channel_id": channel_id,
            "message_id": message_id,
            "has_media": has_media,
            "media_type": media_type,
        } if message_id is not None else None
    if platform == "rubika" and isinstance(info, dict):
        message_id = _rubika_message_id(info)
        return {
            "platform": platform,
            "channel_id": channel_id,
            "message_id": message_id,
            "has_media": has_media,
            "media_type": media_type,
        } if message_id is not None else None
    if isinstance(info, dict) and info.get("message_id") is not None:
        return {
            "platform": platform,
            "channel_id": channel_id,
            "message_id": info["message_id"],
            "has_media": info.get("has_media", has_media),
            "media_type": info.get("media_type", media_type),
        }
    return None


def edit_pending_post_text(post_id: str, new_body: str) -> tuple[bool, str]:
    post = _get_post(post_id)
    if not post or post.get("status") != "pending":
        return False, "پست در حال ارسال یافت نشد."
    body = new_body.strip()
    final_text = build_final_post_text_for_post(body, post)
    _update_post(post_id, body_text=body, text=final_text)
    return True, "متن پست به‌روز شد. (تگ و متن ثابت خودکار اضافه شدند)"


def edit_pending_post_time(post_id: str, datetime_str: str) -> tuple[bool, str]:
    post = _get_post(post_id)
    if not post or post.get("status") != "pending":
        return False, "پست در حال ارسال یافت نشد."
    try:
        post_time = parse_jalali_schedule(datetime_str)
    except ValueError as exc:
        return False, str(exc)
    if post_time <= now_iran():
        return False, (
            f"زمان باید از الان (ایران) جلوتر باشد!\n"
            f"الان: `{format_jalali(now_iran())}`\n"
            f"وارد شده: `{datetime_str}`"
        )
    _update_post(
        post_id,
        scheduled_time=format_jalali(post_time),
        scheduled_timestamp=post_time.timestamp(),
    )
    return True, f"زمان ارسال به `{format_jalali(post_time)}` تغییر کرد."


def edit_sent_post_text(post_id: str, new_body: str) -> tuple[bool, str]:
    post = _get_post(post_id)
    if not post or post.get("status") != "sent":
        return False, "پست ارسال‌شده یافت نشد."
    channel_messages = post.get("channel_messages") or []
    if not channel_messages:
        return False, "شناسه پیام کانال‌ها ذخیره نشده. پست‌های قدیمی قابل ویرایش در کانال نیستند."
    body = new_body.strip()
    final_text = build_final_post_text_for_post(body, post)
    results = edit_messages_in_channels(CONFIG, channel_messages, final_text)
    _update_post(
        post_id,
        body_text=body,
        text=final_text,
        results=results,
        edited_at=format_jalali(now_iran()),
    )
    return True, "نتیجه ویرایش در کانال‌ها:\n" + "\n".join(results)


def delete_sent_post(post_id: str, user) -> tuple[bool, str]:
    post = _get_post(post_id)
    if not post or post.get("status") != "sent":
        return False, "پست ارسال‌شده یافت نشد."
    channel_messages = post.get("channel_messages") or []
    if not channel_messages:
        return False, "شناسه پیام کانال‌ها ذخیره نشده. پست‌های قدیمی قابل حذف از کانال نیستند."
    results = delete_messages_in_channels(CONFIG, channel_messages)
    admin = _admin_info(user)
    _update_post(
        post_id,
        status="deleted",
        deleted_at=format_jalali(now_iran()),
        deleted_timestamp=now_iran().timestamp(),
        deleted_by_id=admin["admin_id"],
        deleted_by_name=admin["admin_name"],
        delete_results=results,
    )
    return True, "نتیجه حذف از کانال‌ها:\n" + "\n".join(results)


def cancel_pending_post(post_id: str, user) -> tuple[bool, str]:
    post = _get_post(post_id)
    if not post or post.get("status") != "pending":
        return False, "پست در انتظار یافت نشد."
    media_path = post.get("media_path")
    cancel_info = _admin_info(user)
    _update_post(
        post_id,
        status="cancelled",
        sent=False,
        cancelled_at=format_jalali(now_iran()),
        cancelled_timestamp=now_iran().timestamp(),
        cancelled_by_id=cancel_info["admin_id"],
        cancelled_by_name=cancel_info["admin_name"],
        cancelled_by_username=cancel_info["admin_username"],
    )
    bot.scheduled_posts.pop(post_id, None)
    if media_path and str(media_path).startswith(str(SCHEDULED_MEDIA_DIR)):
        _safe_remove(media_path)
    return True, "پست از صف ارسال لغو شد."


def is_admin(user_id):
    uid = _normalize_user_id(user_id)
    return uid == MAIN_ADMIN_ID or uid in OTHER_ADMINS

def get_admin_tag(user_id):
    return CONFIG['admin_tags'].get(str(user_id), None)

def set_admin_tag(user_id, tag):
    CONFIG['admin_tags'][str(user_id)] = tag
    save_config()


def get_fixed_footer() -> str | None:
    text = (CONFIG.get("fixed_footer_text") or "").strip()
    return text or None


def set_fixed_footer(text: str | None) -> None:
    CONFIG["fixed_footer_text"] = (text or "").strip()
    save_config()


def is_main_admin(user_id) -> bool:
    return _normalize_user_id(user_id) == MAIN_ADMIN_ID


def build_final_post_text(post_text: str, user_id) -> str:
    parts = [post_text.strip()]
    admin_tag = get_admin_tag(user_id)
    if admin_tag:
        parts.append(f"🏷️ {admin_tag}")
    footer = get_fixed_footer()
    if footer:
        parts.append(footer)
    return "\n\n".join(parts)


def extract_post_body_text(full_text: str) -> str:
    text = (full_text or "").strip()
    footer = get_fixed_footer()
    if footer:
        suffix = f"\n\n{footer}"
        if text.endswith(suffix):
            text = text[:-len(suffix)].rstrip()
        elif text == footer:
            return ""
    while True:
        parts = text.rsplit("\n\n", 1)
        if len(parts) == 2 and parts[1].startswith("🏷️ "):
            text = parts[0].rstrip()
        elif text.startswith("🏷️ ") and "\n\n" not in text:
            return ""
        else:
            break
    return text


def get_post_body_text(post: dict) -> str:
    body = post.get("body_text")
    if body is not None:
        return str(body)
    return extract_post_body_text(post.get("text", ""))


def build_final_post_text_for_post(body_text: str, post: dict) -> str:
    parts = [body_text.strip()]
    admin_id = post.get("admin_id")
    tag = get_admin_tag(admin_id) if admin_id is not None else None
    if tag:
        parts.append(f"🏷️ {tag}")
    footer = get_fixed_footer()
    if footer:
        parts.append(footer)
    return "\n\n".join(parts)

def send_to_telegram(channel_id, text, photo=None, video=None, audio=None, voice=None, document=None, reply_markup=None):
    if not TELEGRAM_BOT_TOKEN:
        print("⚠️ bot_token تلگرام در config.json تنظیم نشده است!")
        return False, None
    return send_telegram(
        TELEGRAM_BOT_TOKEN, channel_id, text,
        photo=photo, video=video, audio=audio, voice=voice, document=document, reply_markup=reply_markup,
    )


def send_to_rubika(channel_id, text, photo=None, video=None, audio=None, document=None):
    return send_rubika(
        CONFIG.get("rubika_bot_token"), channel_id, text,
        photo=photo, video=video, audio=audio, document=document,
        telegram_token=BOT_TOKEN,
    )


def send_to_bale(channel_id, text, bot_token=None, photo=None, video=None, audio=None, document=None):
    token = bot_token or BALE_BOT_TOKEN
    return send_bale(
        channel_id, text, bot_token=token,
        photo=photo, video=video, audio=audio, document=document,
        telegram_token=BOT_TOKEN,
    )


def send_to_whatsapp(channel_id, text, channel=None, photo=None, video=None, audio=None, voice=None, document=None):
    return send_whatsapp(
        channel_id, text, CONFIG, channel=channel or {},
        photo=photo, video=video, audio=audio, voice=voice, document=document,
        telegram_token=BOT_TOKEN, session_dir=WA_SESSION_DIR,
    )


def forward_to_all_channels(text, photo=None, video=None, audio=None, voice=None, document=None):
    return forward_to_all(
        CHANNELS, CONFIG,
        text=text, photo=photo, video=video, audio=audio, voice=voice, document=document,
        panel_token=BOT_TOKEN, session_dir=WA_SESSION_DIR,
    )
def get_main_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    btn_status = types.InlineKeyboardButton("📊 وضعیت کانال ها", callback_data="status")
    btn_add = types.InlineKeyboardButton("➕ افزودن کانال جدید", callback_data="add_channel")
    btn_manage = types.InlineKeyboardButton("⚙️ مدیریت کانال ها", callback_data="manage_channels")
    btn_admins = types.InlineKeyboardButton("👥 مدیریت ادمین ها", callback_data="manage_admins")
    btn_remove = types.InlineKeyboardButton("❌ حذف کانال", callback_data="remove_channel")
    btn_tag = types.InlineKeyboardButton("🏷️ تنظیم تگ من", callback_data="set_my_tag")
    btn_fixed = types.InlineKeyboardButton("📌 متن ثابت پست", callback_data="fixed_footer")
    btn_post = types.InlineKeyboardButton("📝 ارسال پست جدید", callback_data="create_post")
    btn_posts = types.InlineKeyboardButton("📋 وضعیت پست‌ها", callback_data="posts_status")
    btn_ig_story = types.InlineKeyboardButton("📸 استوری اینستاگرام", callback_data="instagram_story")
    btn_wa = types.InlineKeyboardButton("💬 اتصال واتساپ", callback_data="wa_connect")
    keyboard.add(btn_status, btn_add, btn_manage, btn_admins, btn_remove, btn_tag, btn_fixed, btn_post, btn_posts, btn_ig_story, btn_wa)
    return keyboard


def get_instagram_story_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    if not instagram_is_configured(CONFIG):
        keyboard.add(types.InlineKeyboardButton("🔗 اتصال اکانت اینستاگرام", callback_data="ig_connect"))
    else:
        ig_user = (CONFIG.get("instagram") or {}).get("username", "—")
        keyboard.add(
            types.InlineKeyboardButton("🖼️ استوری عکس", callback_data="ig_story_photo"),
            types.InlineKeyboardButton("🎬 استوری ویدیو", callback_data="ig_story_video"),
            types.InlineKeyboardButton(f"🔄 اتصال مجدد (@{ig_user})", callback_data="ig_connect"),
        )
    keyboard.add(types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main"))
    return keyboard


def get_fixed_footer_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    keyboard.add(types.InlineKeyboardButton("✏️ ویرایش متن ثابت", callback_data="fixed_footer_edit"))
    if get_fixed_footer():
        keyboard.add(types.InlineKeyboardButton("🗑️ حذف متن ثابت", callback_data="fixed_footer_clear"))
    keyboard.add(types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main"))
    return keyboard

def get_platform_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=2)
    btn_telegram = types.InlineKeyboardButton("📱 تلگرام", callback_data="platform_telegram")
    btn_rubika = types.InlineKeyboardButton("🔵 روبیکا", callback_data="platform_rubika")
    btn_bale = types.InlineKeyboardButton("🟢 بله", callback_data="platform_bale")
    btn_whatsapp = types.InlineKeyboardButton("🟩 واتساپ", callback_data="platform_whatsapp")
    btn_cancel = types.InlineKeyboardButton("❌ انصراف", callback_data="cancel_flow")
    btn_back = types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main")
    keyboard.add(btn_telegram, btn_rubika, btn_bale, btn_whatsapp, btn_cancel, btn_back)
    return keyboard

def get_channel_management_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    for i, ch in enumerate(CHANNELS):
        status = "✅" if ch['enabled'] else "❌"
        btn = types.InlineKeyboardButton(
            f"{status} {ch['platform'].upper()}: {ch['channel_id'][:20]}", 
            callback_data=f"toggle_{i}"
        )
        keyboard.add(btn)
    btn_back = types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main")
    keyboard.add(btn_back)
    return keyboard

def get_admin_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    btn_add = types.InlineKeyboardButton("➕ افزودن ادمین جدید", callback_data="add_admin")
    btn_remove = types.InlineKeyboardButton("❌ حذف ادمین", callback_data="remove_admin")
    btn_list = types.InlineKeyboardButton("📋 لیست ادمین‌ها", callback_data="list_admins")
    btn_back = types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main")
    keyboard.add(btn_add, btn_remove, btn_list, btn_back)
    return keyboard

def get_remove_admin_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    for admin_id in OTHER_ADMINS:
        btn = types.InlineKeyboardButton(f"❌ {admin_id}", callback_data=f"remove_admin_{admin_id}")
        keyboard.add(btn)
    btn_cancel = types.InlineKeyboardButton("❌ انصراف", callback_data="cancel_flow")
    btn_back = types.InlineKeyboardButton("🔙 بازگشت", callback_data="manage_admins")
    keyboard.add(btn_cancel, btn_back)
    return keyboard

def get_post_mode_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    btn_instant = types.InlineKeyboardButton("⚡ ارسال پست به صورت لحظه‌ای", callback_data="post_mode_instant")
    btn_scheduled = types.InlineKeyboardButton("⏰ ارسال پست زمان‌بندی شده", callback_data="post_mode_scheduled")
    btn_cancel = types.InlineKeyboardButton("❌ انصراف", callback_data="back_to_main")
    keyboard.add(btn_instant, btn_scheduled, btn_cancel)
    return keyboard

def get_post_type_keyboard():
    keyboard = types.InlineKeyboardMarkup(row_width=2)
    btn_text = types.InlineKeyboardButton("📝 فقط متن", callback_data="post_text")
    btn_photo = types.InlineKeyboardButton("🖼️ متن + عکس", callback_data="post_photo")
    btn_video = types.InlineKeyboardButton("🎬 متن + ویدیو", callback_data="post_video")
    btn_audio = types.InlineKeyboardButton("🎵 متن + موزیک", callback_data="post_audio")
    btn_doc = types.InlineKeyboardButton("📎 متن + فایل", callback_data="post_document")
    btn_button = types.InlineKeyboardButton("🔘 متن + دکمه (فقط تلگرام)", callback_data="post_button")
    btn_back = types.InlineKeyboardButton("🔙 بازگشت", callback_data="create_post")
    btn_cancel = types.InlineKeyboardButton("❌ انصراف", callback_data="back_to_main")
    keyboard.add(btn_text, btn_photo, btn_video, btn_audio, btn_doc, btn_button, btn_back, btn_cancel)
    return keyboard

def get_post_mode(user_id):
    if not hasattr(bot, 'temp_data'):
        bot.temp_data = {}
    return bot.temp_data.get(user_id, {}).get('post_mode', 'instant')


def get_cancel_keyboard():
    keyboard = types.InlineKeyboardMarkup()
    keyboard.add(types.InlineKeyboardButton("❌ انصراف", callback_data="cancel_flow"))
    return keyboard


def clear_user_flow(chat_id, user_id=None):
    if not hasattr(bot, 'temp_data'):
        bot.temp_data = {}
    bot.temp_data.pop(chat_id, None)
    if user_id is not None:
        bot.temp_data.pop(user_id, None)
    try:
        bot.clear_step_handler_by_chat_id(chat_id)
    except Exception:
        pass


def send_step_message(chat_id, text, parse_mode=None):
    kwargs = {'reply_markup': get_cancel_keyboard()}
    if parse_mode:
        kwargs['parse_mode'] = parse_mode
    return bot.send_message(chat_id, text, **kwargs)


def handle_cancel_text(message, chat_id):
    if not message.text:
        return False
    if message.text.strip().lower() in ('/cancel', 'انصراف'):
        clear_user_flow(chat_id, message.from_user.id)
        bot.send_message(chat_id, "❌ عملیات لغو شد.", reply_markup=get_main_keyboard())
        return True
    return False

def receive_post_text_with_button(message, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    user_id = message.from_user.id
    post_text = message.text.strip()
    final_text = build_final_post_text(post_text, user_id)
    
    if not hasattr(bot, 'temp_data'):
        bot.temp_data = {}
    bot.temp_data[chat_id] = {'post_text': final_text, 'body_text': post_text}
    
    bot.send_message(
        chat_id,
        "🔘 **تنظیم دکمه اینلاین**\n\n"
        "متن دکمه را وارد کنید (مثال: `کلیک کنید` یا `مشاهده سایت`):",
        parse_mode='Markdown',
        reply_markup=get_cancel_keyboard()
    )
    bot.register_next_step_handler(message, get_button_text_for_post, chat_id, message_id)

def get_button_text_for_post(message, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    button_text = message.text.strip()
    
    if len(button_text) > 50:
        bot.send_message(chat_id, "❌ متن دکمه نباید بیشتر از 50 کاراکتر باشد!")
        return
    
    bot.temp_data[chat_id]['button_text'] = button_text
    
    send_step_message(
        chat_id,
        f"✅ متن دکمه: `{button_text}`\n\n"
        "حالا **لینک (URL)** دکمه را وارد کنید:\n"
        "مثال: `https://example.com`",
        parse_mode='Markdown'
    )
    bot.register_next_step_handler(message, get_button_url_for_post, chat_id, message_id)

def _prompt_schedule_datetime(message, chat_id, message_id):
    msg = send_step_message(chat_id, SCHEDULE_TIME_PROMPT, parse_mode='Markdown')
    bot.register_next_step_handler(msg, receive_schedule_datetime, chat_id, message_id)


def now_iran() -> datetime:
    return datetime.now(IRAN_TZ)


def format_jalali(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IRAN_TZ)
    else:
        dt = dt.astimezone(IRAN_TZ)
    jdt = jdatetime.datetime.fromgregorian(datetime=dt.replace(tzinfo=None))
    return jdt.strftime("%Y/%m/%d %H:%M")


def parse_jalali_schedule(text: str) -> datetime:
    raw = text.strip().translate(_PERSIAN_DIGITS)
    raw = " ".join(raw.replace("-", "/").replace("\\", "/").split())

    match = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})(?::\d{2})?$", raw)
    if match:
        day, month, year, hour, minute = map(int, match.groups())
        jdt = jdatetime.datetime(year, month, day, hour, minute)
    else:
        parsed = None
        for fmt in ("%Y/%m/%d %H:%M", "%Y/%m/%d %H:%M:%S"):
            try:
                parsed = jdatetime.datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            raise ValueError(f"فرمت نامعتبر. مثال: {SCHEDULE_FORMAT_HINT}")
        jdt = jdatetime.datetime(parsed.year, parsed.month, parsed.day, parsed.hour, parsed.minute, 0)

    gdt = jdt.togregorian()
    return datetime(gdt.year, gdt.month, gdt.day, jdt.hour, jdt.minute, 0, tzinfo=IRAN_TZ)


def _store_schedule_flow(chat_id, **fields):
    if chat_id not in bot.temp_data:
        bot.temp_data[chat_id] = {}
    bot.temp_data[chat_id].update(fields)


def _save_scheduled_media_file(message, media_type):
    """ذخیره مدia روی دیسک تا زمان ارسال (file_id منقضی می‌شود)."""
    SCHEDULED_MEDIA_DIR.mkdir(exist_ok=True)
    is_voice = False
    file_id = None
    suffix = ".bin"

    if media_type == "photo" and message.photo:
        file_id = message.photo[-1].file_id
        suffix = ".jpg"
    elif media_type == "video" and message.video:
        file_id = message.video.file_id
        suffix = ".mp4"
    elif media_type == "audio":
        file_id, send_as, is_voice = _extract_audio_media(message)
        if not file_id:
            return None, False
        if is_voice:
            suffix = ".ogg"
        else:
            suffix = ".mp3"
    elif media_type == "document" and message.document:
        file_id = message.document.file_id
        name = message.document.file_name or "file.bin"
        suffix = os.path.splitext(name)[1] or ".bin"
    else:
        return None, False

    if PANEL_MODE == "bale":
        src = get_bale_file_path(BALE_BOT_TOKEN, file_id)
        owned_src = True
    else:
        src, _, owned_src = download_file(file_id, TELEGRAM_BOT_TOKEN)

    dest = SCHEDULED_MEDIA_DIR / f"{int(time.time())}_{os.urandom(4).hex()}{suffix}"
    shutil.copy2(src, dest)
    if owned_src or PANEL_MODE == "bale":
        _safe_remove(src)
    return str(dest), is_voice


def get_button_url_for_post(message, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    button_url = message.text.strip()

    if not button_url.startswith(('http://', 'https://')):
        button_url = 'https://' + button_url

    button_text = bot.temp_data[chat_id]['button_text']
    post_text = bot.temp_data[chat_id]['post_text']

    if get_post_mode(message.from_user.id) == 'scheduled':
        _store_schedule_flow(
            chat_id,
            schedule_post_text=post_text,
            schedule_body_text=bot.temp_data.get(chat_id, {}).get('body_text') or extract_post_body_text(post_text),
            button_text=button_text,
            button_url=button_url,
        )
        _prompt_schedule_datetime(message, chat_id, message_id)
        return

    status_msg = bot.send_message(chat_id, "⏳ در حال ارسال پست با دکمه...")
    
    keyboard = InlineKeyboardMarkup()
    keyboard.add(InlineKeyboardButton(button_text, url=button_url))
    
    results = []
    channel_messages = []
    
    for channel in CHANNELS:
        if not channel['enabled']:
            continue
            
        platform = channel['platform']
        channel_id = channel['channel_id']
        
        if platform == 'telegram':
            try:
                if not TELEGRAM_BOT_TOKEN:
                    results.append("❌ تلگرام: توکن تنظیم نشده")
                    continue
                ok, info = send_to_telegram(channel_id, post_text, reply_markup=keyboard)
                cm = _channel_message_from_send("telegram", channel_id, ok, info)
                if cm:
                    channel_messages.append(cm)
                results.append(f"{'✅' if ok else '❌'} تلگرام: ارسال شد (با دکمه)" if ok else "❌ تلگرام: خطا")
                if ok:
                    print(f"✅ پست با دکمه به تلگرام فرستاده شد: {channel_id}")
            except Exception as e:
                error_text = str(e)
                results.append(f"❌ تلگرام: خطا - {error_text[:50]}")
                print(f"❌ خطا در تلگرام: {e}")
        
        elif platform == 'rubika':
            try:
                ok, info = send_to_rubika(channel_id, post_text)
                cm = _channel_message_from_send("rubika", channel_id, ok, info)
                if cm:
                    channel_messages.append(cm)
                results.append(f"{'✅' if ok else '❌'} روبیکا: ارسال شد (بدون دکمه)" if ok else "❌ روبیکا: خطا")
            except Exception:
                results.append("❌ روبیکا: خطا")
        
        elif platform == 'bale':
            bot_token = channel.get('bot_token', '') or BALE_BOT_TOKEN
            if bot_token:
                try:
                    ok, info = send_to_bale(channel_id, post_text, bot_token=bot_token)
                    cm = _channel_message_from_send("bale", channel_id, ok, info)
                    if cm:
                        channel_messages.append(cm)
                    results.append(f"{'✅' if ok else '❌'} بله: ارسال شد (بدون دکمه)" if ok else "❌ بله: خطا")
                except Exception:
                    results.append("❌ بله: خطا")
            else:
                results.append("⚠️ بله: توکن ندارد")

        elif platform == 'whatsapp':
            wa_text = f"{post_text}\n\n🔗 {button_url}"
            try:
                ok, info = send_to_whatsapp(channel_id, wa_text, channel=channel)
                cm = _channel_message_from_send("whatsapp", channel_id, ok, info)
                if cm:
                    channel_messages.append(cm)
                results.append(f"{'✅' if ok else '❌'} واتساپ: ارسال شد (لینک در متن)" if ok else "❌ واتساپ: خطا")
            except Exception:
                results.append("❌ واتساپ: خطا")
    
    bot.delete_message(chat_id, status_msg.message_id)
    
    result_text = "📤 **نتیجه ارسال پست با دکمه:**\n\n" + "\n".join(results)
    _record_instant_post(
        message.from_user, post_text, results, channel_messages,
        button_text=button_text, button_url=button_url,
        body_text=bot.temp_data.get(chat_id, {}).get('body_text') or extract_post_body_text(post_text),
    )
    bot.send_message(chat_id, result_text, parse_mode='Markdown', reply_markup=get_main_keyboard())
    
    if chat_id in bot.temp_data:
        del bot.temp_data[chat_id]

WAITING_FOR_TAG = 1
WAITING_FOR_POST_TEXT = 2
WAITING_FOR_POST_MEDIA = 3
WAITING_FOR_CHANNEL_ID = 4
WAITING_FOR_BOT_TOKEN = 5
WAITING_FOR_NEW_ADMIN = 6
WAITING_FOR_BUTTON_TEXT = 7
WAITING_FOR_BUTTON_URL = 8

def receive_schedule_post_text(message, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    user_id = message.from_user.id
    post_text = message.text.strip()
    final_text = build_final_post_text(post_text, user_id)
    
    bot.temp_data[chat_id] = {'schedule_post_text': final_text, 'schedule_body_text': post_text}
    
    keyboard = types.InlineKeyboardMarkup(row_width=2)
    btn_yes = types.InlineKeyboardButton("✅ بله لینک اضافه کن", callback_data="schedule_link_yes")
    btn_no = types.InlineKeyboardButton("❌ نه بدون لینک", callback_data="schedule_link_no")
    btn_cancel = types.InlineKeyboardButton("🚫 انصراف", callback_data="cancel_flow")
    keyboard.add(btn_yes, btn_no)
    keyboard.add(btn_cancel)
    
    bot.send_message(
        chat_id,
        "🔗 آیا میخواهید برای این پست لینک اضافه کنید؟",
        reply_markup=keyboard
    )

def receive_schedule_datetime(message, chat_id, message_id, button_text=None, button_url=None):
    if handle_cancel_text(message, chat_id):
        return
    datetime_str = message.text.strip()
    flow = bot.temp_data.get(chat_id, {})
    post_text = flow.get('schedule_post_text', '')

    if button_text is None:
        button_text = flow.get('button_text')
    if button_url is None:
        button_url = flow.get('button_url')

    post_data = {
        'text': post_text,
        'body_text': flow.get('schedule_body_text') or extract_post_body_text(post_text),
        'button_text': button_text,
        'button_url': button_url,
        'media_type': flow.get('media_type'),
        'media_path': flow.get('media_path'),
        'is_voice': flow.get('is_voice', False),
    }

    success, result = schedule_post(datetime_str, post_data, admin_user=message.from_user)

    if success:
        media_label = _schedule_media_label(post_data)
        bot.send_message(
            chat_id,
            f"✅ {result}\n\n"
            f"📝 متن: {post_text[:80]}{'...' if len(post_text) > 80 else ''}\n"
            f"📎 نوع: {media_label}",
            parse_mode='Markdown',
            reply_markup=get_main_keyboard(),
        )
    else:
        bot.send_message(
            chat_id,
            f"❌ {result}\n\n{SCHEDULE_TIME_PROMPT}",
            parse_mode='Markdown',
        )
        failed_media = flow.get('media_path')
        if failed_media and str(failed_media).startswith(str(SCHEDULED_MEDIA_DIR)):
            _safe_remove(failed_media)
            flow.pop('media_path', None)
        _prompt_schedule_datetime(message, chat_id, message_id)
        return

    bot.temp_data.pop(chat_id, None)


def _schedule_media_label(post_data):
    if post_data.get('button_text'):
        return 'متن + دکمه (تلگرام)'
    media_type = post_data.get('media_type')
    labels = {
        None: 'فقط متن',
        'photo': 'متن + عکس',
        'video': 'متن + ویدیو',
        'audio': 'متن + موزیک',
        'voice': 'متن + ویس',
        'document': 'متن + فایل',
    }
    if post_data.get('is_voice'):
        return labels['voice']
    return labels.get(media_type, 'فقط متن')


def receive_schedule_media(message, final_text, media_type, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return

    media_path, is_voice = _save_scheduled_media_file(message, media_type)
    if not media_path:
        bot.send_message(
            chat_id,
            "❌ فایل ارسالی نامعتبر است. دوباره تلاش کنید.",
            reply_markup=get_main_keyboard(),
        )
        return

    stored_type = 'voice' if is_voice else media_type
    flow = bot.temp_data.get(chat_id, {})
    _store_schedule_flow(
        chat_id,
        schedule_post_text=final_text,
        schedule_body_text=flow.get('schedule_body_text') or extract_post_body_text(final_text),
        media_type=stored_type,
        media_path=media_path,
        is_voice=is_voice,
    )
    _prompt_schedule_datetime(message, chat_id, message_id)

def receive_schedule_button_text(message, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    button_text = message.text.strip()
    
    if len(button_text) > 50:
        bot.send_message(chat_id, "❌ متن دکمه نباید بیشتر از 50 کاراکتر باشد!")
        return
    
    bot.temp_data[chat_id]['schedule_button_text'] = button_text
    
    msg = send_step_message(
        chat_id,
        f"✅ متن دکمه: {button_text}\n\n"
        "حالا **لینک (URL)** دکمه را وارد کنید:"
    )
    bot.register_next_step_handler(msg, receive_schedule_button_url, chat_id, message_id)

def receive_schedule_button_url(message, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    button_url = message.text.strip()

    if not button_url.startswith(('http://', 'https://')):
        button_url = 'https://' + button_url

    button_text = bot.temp_data[chat_id].get('schedule_button_text')
    _store_schedule_flow(chat_id, button_text=button_text, button_url=button_url)
    _prompt_schedule_datetime(message, chat_id, message_id)

@bot.message_handler(commands=['start'])
def start(message):
    user_id = message.from_user.id
    if is_admin(user_id):
        tag = get_admin_tag(user_id)
        tag_text = f"\n🏷️ تگ شما: `{tag}`" if tag else "\n🏷️ تگ شما: تنظیم نشده"
        
        bot.send_message(
            message.chat.id,
            f"🔧 **به پنل مدیریت ربات ({PANEL_NAME}) خوش آمدید**{tag_text}\n\nاز دکمه‌های زیر برای مدیریت استفاده کنید:",
            parse_mode='Markdown',
            reply_markup=get_main_keyboard()
        )
    else:
        bot.send_message(message.chat.id, "⛔ شما دسترسی به این ربات ندارید.")

@bot.callback_query_handler(func=lambda call: True)
def callback_handler(call):
    user_id = call.from_user.id
    if not is_admin(user_id):
        bot.answer_callback_query(call.id, "⛔ شما دسترسی ندارید!")
        return
    
    data = call.data
    
    if data == "set_my_tag":
        msg = bot.send_message(
            call.message.chat.id,
            "🏷️ **تنظیم تگ شخصی**\n\n"
            "لطفا تگ مورد نظر خود را وارد کنید:\n"
            "مثال: `uf1` یا `مدیر` یا `ادمین`\n\n"
            "این تگ زیر پست‌هایی که ارسال می‌کنید نمایش داده می‌شود.",
            parse_mode='Markdown'
        )
        bot.register_next_step_handler(msg, set_user_tag, call.message.chat.id, call.message.message_id)

    elif data == "fixed_footer":
        if not is_main_admin(user_id):
            bot.answer_callback_query(call.id, "فقط ادمین اصلی!", show_alert=True)
            return
        footer = get_fixed_footer()
        preview = _escape_markdown(footer) if footer else "— تنظیم نشده —"
        bot.edit_message_text(
            "📌 **متن ثابت پست**\n\n"
            "این متن در **پایین همه پست‌ها** (حتی پایین‌تر از تگ ادمین) قرار می‌گیرد.\n\n"
            f"**متن فعلی:**\n{preview}",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_fixed_footer_keyboard(),
        )

    elif data == "fixed_footer_edit":
        if not is_main_admin(user_id):
            bot.answer_callback_query(call.id, "فقط ادمین اصلی!", show_alert=True)
            return
        msg = send_step_message(
            call.message.chat.id,
            "✏️ **ویرایش متن ثابت**\n\n"
            "متن جدید را بفرستید (حداکثر ۵۰۰ کاراکتر):\n"
            "برای لغو: `انصراف`",
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(msg, receive_fixed_footer_text, call.message.chat.id, call.message.message_id)

    elif data == "fixed_footer_clear":
        if not is_main_admin(user_id):
            bot.answer_callback_query(call.id, "فقط ادمین اصلی!", show_alert=True)
            return
        set_fixed_footer("")
        bot.answer_callback_query(call.id, "متن ثابت حذف شد.")
        bot.edit_message_text(
            "📌 **متن ثابت پست**\n\n"
            "متن ثابت حذف شد.",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_fixed_footer_keyboard(),
        )
    
    elif data == "wa_connect":
        if not is_main_admin(user_id):
            bot.answer_callback_query(call.id, "فقط ادمین اصلی!", show_alert=True)
            return
        if whatsapp_is_connected(WA_SESSION_DIR):
            bot.answer_callback_query(call.id)
            bot.edit_message_text(
                "💬 **واتساپ**\n\n✅ متصل (WhatsApp Web)\n\n"
                "برای قطع اتصال و حذف سشن از دکمه زیر استفاده کنید.",
                call.message.chat.id,
                call.message.message_id,
                parse_mode='Markdown',
                reply_markup=types.InlineKeyboardMarkup().add(
                    types.InlineKeyboardButton("🔌 قطع اتصال واتساپ", callback_data="wa_disconnect"),
                    types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main"),
                ),
            )
            return
        bot.answer_callback_query(call.id)
        msg = send_step_message(
            call.message.chat.id,
            "📱 **اتصال واتساپ با کد**\n\n"
            "شماره واتساپ خود را **با کد کشور** بفرستید:\n"
            "• مثال: `98912xxxxxxx`\n"
            "• یا: `0912xxxxxxx`",
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(msg, receive_wa_phone, call.message.chat.id)

    elif data == "wa_disconnect":
        if not is_main_admin(user_id):
            bot.answer_callback_query(call.id, "فقط ادمین اصلی!", show_alert=True)
            return
        if whatsapp_runs_in_this_process():
            logout_whatsapp(WA_SESSION_DIR)
        else:
            WA_SESSION_DIR.mkdir(exist_ok=True)
            with open(WA_LOGOUT_REQUEST_FILE, "w", encoding="utf-8") as f:
                json.dump({"at": time.time()}, f)
        CONFIG.setdefault("whatsapp", {})["enabled"] = False
        save_config()
        bot.answer_callback_query(call.id, "واتساپ قطع شد")
        bot.edit_message_text(
            "💬 **واتساپ**\n\nاتصال قطع شد.",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_main_keyboard(),
        )

    elif data == "instagram_story":
        if instagram_is_configured(CONFIG):
            ig_user = (CONFIG.get("instagram") or {}).get("username", "—")
            intro = f"📸 **استوری اینستاگرام**\n\n✅ متصل: `@{ig_user}`\n\nنوع استوری را انتخاب کنید:"
        else:
            intro = (
                "📸 **استوری اینستاگرام**\n\n"
                "ابتدا اکانت اینستاگرام را از دکمه **اتصال** وصل کنید.\n"
                "بات با نام کاربری و رمز وارد می‌شود و استوری می‌گذارد."
            )
        bot.edit_message_text(
            intro,
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_instagram_story_keyboard(),
        )

    elif data == "ig_connect":
        if not is_main_admin(user_id):
            bot.answer_callback_query(call.id, "فقط ادمین اصلی!", show_alert=True)
            return
        msg = send_step_message(
            call.message.chat.id,
            "🔗 **اتصال اینستاگرام**\n\n"
            "نام کاربری (username) اینستاگرام را بفرستید:\n"
            "برای لغو: `انصراف`",
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(msg, receive_ig_username, call.message.chat.id)

    elif data == "ig_story_photo":
        if not instagram_is_configured(CONFIG):
            bot.answer_callback_query(call.id, "ابتدا اکانت را وصل کنید!", show_alert=True)
            return
        msg = send_step_message(
            call.message.chat.id,
            "🖼️ **استوری عکس**\n\n"
            "عکس استوری را ارسال کنید (JPG/PNG).\n"
            "برای لغو: `انصراف`",
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(msg, receive_ig_story_media, "photo", call.message.chat.id)

    elif data == "ig_story_video":
        if not instagram_is_configured(CONFIG):
            bot.answer_callback_query(call.id, "ابتدا اکانت را وصل کنید!", show_alert=True)
            return
        msg = send_step_message(
            call.message.chat.id,
            "🎬 **استوری ویدیو**\n\n"
            "ویدیو استوری را ارسال کنید (MP4، حداکثر ~۶۰ ثانیه).\n"
            "برای لغو: `انصراف`",
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(msg, receive_ig_story_media, "video", call.message.chat.id)

    elif data == "create_post":
        bot.edit_message_text(
            "📝 **ارسال پست جدید**\n\n"
            "نحوه ارسال را انتخاب کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_post_mode_keyboard()
        )

    elif data == "post_mode_instant":
        if not hasattr(bot, 'temp_data'):
            bot.temp_data = {}
        bot.temp_data[user_id] = {'post_mode': 'instant'}
        bot.edit_message_text(
            "⚡ **ارسال پست لحظه‌ای**\n\n"
            "نوع پست را انتخاب کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_post_type_keyboard()
        )

    elif data == "post_mode_scheduled":
        if not hasattr(bot, 'temp_data'):
            bot.temp_data = {}
        bot.temp_data[user_id] = {'post_mode': 'scheduled'}
        bot.edit_message_text(
            "⏰ **ارسال پست زمان‌بندی شده**\n\n"
            "نوع پست را انتخاب کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_post_type_keyboard()
        )
    
    elif data == "post_text":
        if get_post_mode(user_id) == 'scheduled':
            msg = send_step_message(
                call.message.chat.id,
                "⏰ **ارسال پست زمان‌بندی شده**\n\n"
                "ابتدا **متن پست** را وارد کنید:",
                parse_mode='Markdown'
            )
            bot.register_next_step_handler(msg, receive_schedule_post_text, call.message.chat.id, call.message.message_id)
        else:
            msg = send_step_message(call.message.chat.id, "✍️ متن پست را وارد کنید:")
            bot.register_next_step_handler(msg, receive_post_text, None, None, call.message.chat.id, call.message.message_id)
    
    elif data == "post_button":
        if get_post_mode(user_id) == 'scheduled':
            msg = send_step_message(
                call.message.chat.id,
                "⏰ **ارسال پست زمان‌بندی شده با دکمه**\n\n"
                "ابتدا **متن پست** را وارد کنید:",
                parse_mode='Markdown'
            )
            bot.register_next_step_handler(msg, receive_post_text_with_button, call.message.chat.id, call.message.message_id)
        else:
            msg = send_step_message(call.message.chat.id, "✍️ متن پست را وارد کنید:")
            bot.register_next_step_handler(msg, receive_post_text_with_button, call.message.chat.id, call.message.message_id)

    elif data == "schedule_link_yes":
        bot.temp_data[user_id] = {'waiting_for_schedule_button': True}
        msg = send_step_message(call.message.chat.id, "🔘 متن دکمه را وارد کنید:")
        bot.register_next_step_handler(msg, receive_schedule_button_text, call.message.chat.id, call.message.message_id)

    elif data == "schedule_link_no":
        _store_schedule_flow(call.message.chat.id, button_text=None, button_url=None)
        msg = send_step_message(call.message.chat.id, SCHEDULE_TIME_PROMPT, parse_mode='Markdown')
        bot.register_next_step_handler(msg, receive_schedule_datetime, call.message.chat.id, call.message.message_id)

    elif data == "post_photo":
        bot.edit_message_text(
            "🖼️ **ارسال پست با عکس**\n\n"
            "ابتدا متن پست را وارد کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown'
        )
        msg = send_step_message(call.message.chat.id, "✍️ متن پست را وارد کنید:")
        bot.register_next_step_handler(msg, receive_post_text, "photo", None, call.message.chat.id, call.message.message_id)

    elif data == "post_video":
        bot.edit_message_text(
            "🎬 **ارسال پست با ویدیو**\n\n"
            "ابتدا متن پست را وارد کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown'
        )
        msg = send_step_message(call.message.chat.id, "✍️ متن پست را وارد کنید:")
        bot.register_next_step_handler(msg, receive_post_text, "video", None, call.message.chat.id, call.message.message_id)

    elif data == "post_audio":
        title = "🎵 **ارسال پست با موزیک**"
        if get_post_mode(user_id) == 'scheduled':
            title = "⏰ **ارسال پست زمان‌بندی شده با موزیک**"
        bot.edit_message_text(
            f"{title}\n\n"
            "ابتدا متن پست را وارد کنید:\n\n"
            "سپس فایل صوتی را بفرستید (mp3, m4a, wav, flac, ogg, aac, wma و ... یا ویس)",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown'
        )
        msg = send_step_message(call.message.chat.id, "✍️ متن پست را وارد کنید:")
        bot.register_next_step_handler(msg, receive_post_text, "audio", None, call.message.chat.id, call.message.message_id)

    elif data == "post_document":
        bot.edit_message_text(
            "📎 **ارسال پست با فایل**\n\n"
            "ابتدا متن پست را وارد کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown'
        )
        msg = send_step_message(call.message.chat.id, "✍️ متن پست را وارد کنید:")
        bot.register_next_step_handler(msg, receive_post_text, "document", None, call.message.chat.id, call.message.message_id)
    
    elif data == "cancel_flow":
        clear_user_flow(call.message.chat.id, user_id)
        bot.answer_callback_query(call.id, "عملیات لغو شد")
        tag = get_admin_tag(user_id)
        tag_text = f"\n🏷️ تگ شما: `{tag}`" if tag else "\n🏷️ تگ شما: تنظیم نشده"
        bot.send_message(
            call.message.chat.id,
            f"❌ عملیات لغو شد.\n\n🔧 **پنل مدیریت**{tag_text}",
            parse_mode='Markdown',
            reply_markup=get_main_keyboard()
        )

    elif data == "back_to_main":
        clear_user_flow(call.message.chat.id, user_id)
        tag = get_admin_tag(user_id)
        tag_text = f"\n🏷️ تگ شما: `{tag}`" if tag else "\n🏷️ تگ شما: تنظیم نشده"
        bot.edit_message_text(
            f"🔧 **پنل مدیریت**{tag_text}\nلطفا یکی از گزینه ها را انتخاب کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_main_keyboard()
        )
    
    elif data == "posts_status":
        bot.edit_message_text(
            "📋 **وضعیت پست‌ها**\n\nیک دسته را انتخاب کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_posts_status_keyboard(),
        )

    elif data == "posts_pending":
        bot.edit_message_text(
            "⏳ **پست‌های در حال ارسال**\n\nروی هر پست بزنید برای جزئیات، ویرایش یا لغو:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_posts_list_keyboard("pending"),
        )

    elif data == "posts_sent":
        bot.edit_message_text(
            "✅ **پست‌های ارسال‌شده**",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_posts_list_keyboard("sent"),
        )

    elif data == "posts_cancelled":
        bot.edit_message_text(
            "❌ **پست‌های لغو‌شده**",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_posts_list_keyboard("cancelled"),
        )

    elif data.startswith("pview~"):
        parts = data.split("~", 2)
        if len(parts) == 3:
            _, status, post_id = parts
            post = _get_post(post_id)
            if not post or post.get("status") != status:
                bot.answer_callback_query(call.id, "پست یافت نشد!")
                return
            detail_text = _format_post_details(post, status)
            try:
                bot.edit_message_text(
                    detail_text,
                    call.message.chat.id,
                    call.message.message_id,
                    parse_mode='Markdown',
                    reply_markup=get_post_detail_keyboard(status, post_id),
                )
            except telebot.apihelper.ApiTelegramException:
                bot.edit_message_text(
                    detail_text.replace("\\", ""),
                    call.message.chat.id,
                    call.message.message_id,
                    reply_markup=get_post_detail_keyboard(status, post_id),
                )

    elif data.startswith("pcancel~"):
        post_id = data.split("~", 1)[1]
        ok, msg = cancel_pending_post(post_id, call.from_user)
        bot.answer_callback_query(call.id, msg, show_alert=True)
        if ok:
            bot.edit_message_text(
                "⏳ **پست‌های در حال ارسال**",
                call.message.chat.id,
                call.message.message_id,
                parse_mode='Markdown',
                reply_markup=get_posts_list_keyboard("pending"),
            )

    elif data.startswith("pedit~"):
        parts = data.split("~", 2)
        if len(parts) == 3:
            _, status, post_id = parts
            post = _get_post(post_id)
            if not post or post.get("status") != status:
                bot.answer_callback_query(call.id, "پست یافت نشد!")
                return
            title = "⏳ ویرایش پست در حال ارسال" if status == "pending" else "✅ ویرایش پست ارسال‌شده"
            bot.edit_message_text(
                f"✏️ **{title}**\n\nچه چیزی را می‌خواهید تغییر دهید؟",
                call.message.chat.id,
                call.message.message_id,
                parse_mode='Markdown',
                reply_markup=get_post_edit_keyboard(status, post_id),
            )

    elif data.startswith("pedit_text~"):
        parts = data.split("~", 2)
        if len(parts) == 3:
            _, status, post_id = parts
            post = _get_post(post_id)
            if not post or post.get("status") != status:
                bot.answer_callback_query(call.id, "پست یافت نشد!")
                return
            hint = "فقط **متن اصلی** پست را بفرستید.\n🏷️ تگ و 📌 متن ثابت خودکار اضافه می‌شوند."
            if status == "sent" and post.get("media_type"):
                hint = "فقط **متن اصلی (کپشن)** را بفرستید.\n🏷️ تگ و 📌 متن ثابت خودکار اضافه می‌شوند."
            if status == "sent" and not post.get("channel_messages"):
                bot.answer_callback_query(
                    call.id,
                    "این پست قدیمی است و شناسه کانال ذخیره نشده.",
                    show_alert=True,
                )
                return
            body_preview = get_post_body_text(post)
            msg = send_step_message(
                call.message.chat.id,
                f"📝 **ویرایش متن**\n\n{hint}\n\n"
                f"متن فعلی:\n{_escape_markdown(body_preview[:400])}",
                parse_mode='Markdown',
            )
            bot.register_next_step_handler(
                msg, receive_edit_post_text, post_id, status, call.message.chat.id, call.message.message_id,
            )

    elif data.startswith("pedit_time~"):
        post_id = data.split("~", 1)[1]
        post = _get_post(post_id)
        if not post or post.get("status") != "pending":
            bot.answer_callback_query(call.id, "پست یافت نشد!")
            return
        msg = send_step_message(
            call.message.chat.id,
            f"⏰ **ویرایش زمان ارسال**\n\n"
            f"زمان فعلی: `{_md_inline_code(post.get('scheduled_time', '—'))}`\n\n{SCHEDULE_TIME_PROMPT}",
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(
            msg, receive_edit_post_time, post_id, call.message.chat.id, call.message.message_id,
        )

    elif data.startswith("pdelete~"):
        post_id = data.split("~", 1)[1]
        post = _get_post(post_id)
        if not post or post.get("status") != "sent":
            bot.answer_callback_query(call.id, "پست یافت نشد!")
            return
        if not post.get("channel_messages"):
            bot.answer_callback_query(call.id, "شناسه کانال برای این پست ذخیره نشده.", show_alert=True)
            return
        keyboard = types.InlineKeyboardMarkup(row_width=1)
        keyboard.add(types.InlineKeyboardButton("✅ بله، حذف شود", callback_data=f"pdelete_yes~{post_id}"))
        keyboard.add(types.InlineKeyboardButton("🔙 انصراف", callback_data=f"pview~sent~{post_id}"))
        bot.edit_message_text(
            "🗑️ **حذف از کانال‌ها**\n\n"
            "این پست از همه کانال‌های متصل حذف می‌شود. ادامه می‌دهید؟",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard,
        )

    elif data.startswith("pdelete_yes~"):
        post_id = data.split("~", 1)[1]
        ok, msg = delete_sent_post(post_id, call.from_user)
        bot.answer_callback_query(call.id, "انجام شد" if ok else "خطا", show_alert=not ok)
        if ok:
            bot.edit_message_text(
                f"🗑️ **حذف شد**\n\n{msg}",
                call.message.chat.id,
                call.message.message_id,
                reply_markup=get_posts_list_keyboard("sent"),
            )

    elif data == "status":
        status_text = "📊 **وضعیت کانال های متصل:**\n\n"
        for ch in CHANNELS:
            status = "✅ فعال" if ch['enabled'] else "❌ غیرفعال"
            status_text += f"• **{ch['platform'].upper()}** : `{ch['channel_id']}` → {status}\n"
        
        keyboard = types.InlineKeyboardMarkup()
        keyboard.add(types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main"))
        
        bot.edit_message_text(
            status_text,
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard
        )
    
    elif data == "add_channel":
        bot.edit_message_text(
            "➕ **افزودن کانال جدید**\n\nابتدا پلتفرم را انتخاب کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_platform_keyboard()
        )
    
    elif data.startswith("platform_"):
        platform = data.split('_')[1]
        hints = {
            "telegram": "آیدی کانال با @ (مثل `@mychannel`)",
            "bale": "آیدی کانال با @ (مثل `@mychannel`)",
            "rubika": "آیدی کانال روبیکا (بدون @)",
            "whatsapp": "شماره یا JID گروه:\n• شماره: `989121234567`\n• گروه: `120363...@g.us`",
        }
        msg = send_step_message(
            call.message.chat.id,
            f"📍 **{platform.upper()}**\n\n{hints.get(platform, 'آیدی کانال را وارد کنید:')}",
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(msg, get_channel_id, platform, call.message.chat.id, call.message.message_id)
    
    elif data == "manage_channels":
        bot.edit_message_text(
            "⚙️ **مدیریت کانال ها**\nبرای فعال/غیرفعال کردن هر کانال کلیک کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_channel_management_keyboard()
        )
    
    elif data.startswith("toggle_"):
        index = int(data.split('_')[1])
        CHANNELS[index]['enabled'] = not CHANNELS[index]['enabled']
        save_config()
        
        bot.answer_callback_query(call.id, f"✅ وضعیت تغییر کرد")
        bot.edit_message_text(
            "⚙️ **مدیریت کانال ها**\nبرای فعال/غیرفعال کردن هر کانال کلیک کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_channel_management_keyboard()
        )
    
    elif data == "remove_channel":
        if not CHANNELS:
            keyboard = types.InlineKeyboardMarkup()
            keyboard.add(types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main"))
            bot.edit_message_text(
                "هیچ کانالی برای حذف وجود ندارد.",
                call.message.chat.id,
                call.message.message_id,
                reply_markup=keyboard
            )
            return
        
        keyboard = types.InlineKeyboardMarkup(row_width=1)
        for i, ch in enumerate(CHANNELS):
            btn = types.InlineKeyboardButton(
                f"❌ {ch['platform'].upper()}: {ch['channel_id']}", 
                callback_data=f"delete_{i}"
            )
            keyboard.add(btn)
        keyboard.add(types.InlineKeyboardButton("❌ انصراف", callback_data="cancel_flow"))
        keyboard.add(types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main"))
        
        bot.edit_message_text(
            "🗑 **حذف کانال**\nکانال مورد نظر برای حذف را انتخاب کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard
        )
    
    elif data.startswith("delete_"):
        index = int(data.split('_')[1])
        deleted = CHANNELS.pop(index)
        save_config()
        
        bot.answer_callback_query(call.id, f"✅ کانال {deleted['platform']} حذف شد")
        bot.edit_message_text(
            "🗑 کانال با موفقیت حذف شد.",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=types.InlineKeyboardMarkup().add(
                types.InlineKeyboardButton("🔙 بازگشت", callback_data="back_to_main")
            )
        )
    
    elif data == "manage_admins":
        admin_list = "\n".join([f"• `{aid}`" for aid in OTHER_ADMINS]) if OTHER_ADMINS else "• هیچ ادمین دیگری وجود ندارد"
        
        bot.edit_message_text(
            f"👥 **مدیریت ادمین‌ها**\n\n"
            f"**ادمین اصلی:** `{MAIN_ADMIN_ID}`\n\n"
            f"**ادمین‌های دیگر:**\n{admin_list}",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_admin_keyboard()
        )
    
    elif data == "add_admin":
        msg = send_step_message(
            call.message.chat.id,
            "➕ **افزودن ادمین جدید**\n\n"
            "آیدی عددی ادمین جدید را وارد کنید:",
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(msg, add_new_admin, call.message.chat.id, call.message.message_id)
    
    elif data == "remove_admin":
        if not OTHER_ADMINS:
            bot.answer_callback_query(call.id, "هیچ ادمین دیگری برای حذف وجود ندارد!")
            return
        
        bot.edit_message_text(
            "❌ **حذف ادمین**\nادمین مورد نظر را انتخاب کنید:",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_remove_admin_keyboard()
        )
    
    elif data.startswith("remove_admin_"):
        admin_id = int(data.split('_')[2])
        if admin_id in OTHER_ADMINS:
            OTHER_ADMINS.remove(admin_id)
            save_other_admins()
            bot.answer_callback_query(call.id, f"✅ ادمین {admin_id} حذف شد")
        
        admin_list = "\n".join([f"• `{aid}`" for aid in OTHER_ADMINS]) if OTHER_ADMINS else "• هیچ ادمین دیگری وجود ندارد"
        bot.edit_message_text(
            f"👥 **مدیریت ادمین ها**\n\n"
            f"**ادمین اصلی:** `{MAIN_ADMIN_ID}`\n\n"
            f"**ادمین‌های دیگر:**\n{admin_list}",
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_admin_keyboard()
        )
    
    elif data == "list_admins":
        admin_list = f"👥 **لیست ادمین ها**\n\n"
        admin_list += f"**ادمین اصلی:** `{MAIN_ADMIN_ID}`\n"
        if OTHER_ADMINS:
            admin_list += f"\n**ادمین‌های دیگر:**\n" + "\n".join([f"• `{aid}`" for aid in OTHER_ADMINS])
        else:
            admin_list += f"\n**ادمین‌های دیگر:** هیچکدام"
        
        admin_list += f"\n\n🏷️ **تگ ادمین ها:**\n"
        for uid, tag in CONFIG['admin_tags'].items():
            admin_list += f"• ادمین `{uid}` → `{tag}`\n"
        
        keyboard = types.InlineKeyboardMarkup()
        keyboard.add(types.InlineKeyboardButton("🔙 بازگشت", callback_data="manage_admins"))
        
        bot.edit_message_text(
            admin_list,
            call.message.chat.id,
            call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard
        )

def set_user_tag(message, chat_id, message_id):
    user_id = message.from_user.id
    tag = message.text.strip()
    
    if len(tag) > 30:
        bot.send_message(chat_id, "❌ تگ نباید بیشتر از ۳۰ کاراکتر باشد!")
        return
    
    set_admin_tag(user_id, tag)
    
    bot.delete_message(chat_id, message_id)
    bot.send_message(
        chat_id,
        f"✅ تگ شما با موفقیت تنظیم شد: `{tag}`\n\nاین تگ زیر پست هایی که ارسال میکنید نمایش داده می‌شود.",
        parse_mode='Markdown',
        reply_markup=get_main_keyboard()
    )


def receive_fixed_footer_text(message, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    if not is_main_admin(message.from_user.id):
        bot.send_message(chat_id, "⛔ فقط ادمین اصلی می‌تواند متن ثابت را تغییر دهد.", reply_markup=get_main_keyboard())
        return
    text = message.text.strip()
    if len(text) > 500:
        bot.send_message(chat_id, "❌ متن ثابت نباید بیشتر از ۵۰۰ کاراکتر باشد!", reply_markup=get_cancel_keyboard())
        bot.register_next_step_handler(message, receive_fixed_footer_text, chat_id, message_id)
        return
    set_fixed_footer(text)
    try:
        bot.delete_message(chat_id, message_id)
    except Exception:
        pass
    bot.send_message(
        chat_id,
        "✅ متن ثابت پست تنظیم شد.\n\n"
        "این متن پایین‌تر از تگ روی همه پست‌ها نمایش داده می‌شود:\n\n"
        f"{text}",
        reply_markup=get_main_keyboard(),
    )


def _get_bale_notify_bot():
    global _bale_notify_bot
    if _bale_notify_bot is None and BALE_BOT_TOKEN:
        _bale_notify_bot = telebot.TeleBot(BALE_BOT_TOKEN)
    return _bale_notify_bot


def _with_panel_api(panel_mode: str):
    class _ApiSwap:
        def __enter__(self):
            if panel_mode != "bale":
                return
            self._tg_api = apihelper.API_URL
            self._tg_file = apihelper.FILE_URL
            apihelper.API_URL = _bale_api_url
            apihelper.FILE_URL = _bale_file_url

        def __exit__(self, *_args):
            if panel_mode != "bale":
                return
            apihelper.API_URL = self._tg_api
            apihelper.FILE_URL = self._tg_file

    return _ApiSwap()


def _wa_panel_bot(panel_mode: str):
    if panel_mode == "bale":
        return _get_bale_notify_bot() or bot
    return bot


def _wa_send_message(chat_id: int, panel_mode: str, text: str, **kwargs):
    notify = _wa_panel_bot(panel_mode)
    with _with_panel_api(panel_mode):
        notify.send_message(chat_id, text, **kwargs)


def _queue_wa_login_request(chat_id: int, panel_mode: str, phone: str) -> None:
    WA_SESSION_DIR.mkdir(exist_ok=True)
    payload = {"chat_id": chat_id, "panel": panel_mode, "phone": phone, "at": time.time()}
    with open(WA_LOGIN_REQUEST_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def _wa_login_request_watcher() -> None:
    while True:
        try:
            if WA_LOGOUT_REQUEST_FILE.is_file():
                WA_LOGOUT_REQUEST_FILE.unlink(missing_ok=True)
                logout_whatsapp(WA_SESSION_DIR)
            if WA_LOGIN_REQUEST_FILE.is_file():
                with open(WA_LOGIN_REQUEST_FILE, encoding="utf-8") as f:
                    req = json.load(f)
                WA_LOGIN_REQUEST_FILE.unlink(missing_ok=True)
                chat_id = req.get("chat_id")
                panel = req.get("panel", "telegram")
                phone = req.get("phone", "")
                if chat_id is not None and phone:
                    threading.Thread(
                        target=_wa_login_assistant,
                        args=(int(chat_id), panel, str(phone)),
                        daemon=True,
                    ).start()
        except Exception as exc:
            print(f"[whatsapp] service watcher: {exc}")
        time.sleep(1)


def _wa_login_assistant(chat_id: int, panel_mode: str | None = None, phone: str = ""):
    panel_mode = panel_mode or PANEL_MODE
    phone = normalize_wa_phone(phone)
    if len(phone) < 10:
        _wa_send_message(chat_id, panel_mode, "❌ شماره نامعتبر است.", reply_markup=get_main_keyboard())
        return

    manager = get_whatsapp_manager(WA_SESSION_DIR)
    if manager.is_connected():
        _wa_send_message(chat_id, panel_mode, "✅ واتساپ قبلاً متصل است.", reply_markup=get_main_keyboard())
        return

    if not whatsapp_runs_in_this_process():
        _wa_send_message(
            chat_id,
            panel_mode,
            "❌ سرویس واتساپ روی این پروسه فعال نیست.\n"
            "ربات را با `main.py` یا `tbot.py` اجرا کنید.",
            reply_markup=get_main_keyboard(),
        )
        return

    logout_whatsapp(WA_SESSION_DIR)
    manager = get_whatsapp_manager(WA_SESSION_DIR)
    if not start_whatsapp_login(WA_SESSION_DIR, phone=phone):
        _wa_send_message(
            chat_id,
            panel_mode,
            "❌ راه‌اندازی اتصال واتساپ ناموفق بود.",
            reply_markup=get_main_keyboard(),
        )
        return

    _wa_send_message(
        chat_id,
        panel_mode,
        "📱 **اتصال واتساپ با کد**\n\n"
        f"شماره: `{phone}`\n\n"
        "⏳ در حال دریافت **کد ۸ رقمی** از واتساپ...\n\n"
        "بعد از دریافت کد در گوشی:\n"
        "1. واتساپ → **دستگاه‌های متصل**\n"
        "2. **اتصال دستگاه** → **اتصال با شماره تلفن**\n"
        "3. همین شماره را بزنید و **کد** را وارد کنید",
        parse_mode='Markdown',
    )

    last_code_ver = 0
    code_sent = False
    started_at = time.time()
    deadline = time.time() + 240
    while time.time() < deadline:
        if manager.is_connected():
            CONFIG.setdefault("whatsapp", {})["enabled"] = True
            save_config()
            _wa_send_message(
                chat_id,
                panel_mode,
                "✅ واتساپ با موفقیت متصل شد!",
                reply_markup=get_main_keyboard(),
            )
            return

        code = manager.get_pair_code()
        ver = manager.get_pair_code_version()
        if code and ver > last_code_ver:
            last_code_ver = ver
            code_sent = True
            _wa_send_message(
                chat_id,
                panel_mode,
                f"🔢 **کد اتصال واتساپ:** `{code}`\n\n"
                f"شماره: `{phone}`\n\n"
                "این کد را در گوشی (اتصال با شماره تلفن) وارد کنید و منتظر تأیید بمانید.",
                parse_mode='Markdown',
            )

        if manager.last_error and not code_sent and time.time() - started_at > 90:
            _wa_send_message(chat_id, panel_mode, f"❌ {manager.last_error}", reply_markup=get_main_keyboard())
            return

        if manager.is_paired() and not manager.is_connected():
            manager.wait_until_connected(timeout=3)

        time.sleep(1)

    _wa_send_message(
        chat_id,
        panel_mode,
        "⏱️ زمان اتصال تمام شد. دوباره **💬 اتصال واتساپ** را بزنید.",
        parse_mode='Markdown',
        reply_markup=get_main_keyboard(),
    )


def receive_wa_phone(message, chat_id):
    if handle_cancel_text(message, chat_id):
        return
    if not is_main_admin(message.from_user.id):
        bot.send_message(chat_id, "⛔ فقط ادمین اصلی می‌تواند واتساپ را وصل کند.")
        return

    phone = normalize_wa_phone((message.text or "").strip())
    if len(phone) < 10:
        msg = send_step_message(
            chat_id,
            "❌ شماره نامعتبر است.\n\n"
            "دوباره با کد کشور بفرستید:\n"
            "مثال: `98912xxxxxxx` یا `0912xxxxxxx`",
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(msg, receive_wa_phone, chat_id)
        return

    try:
        bot.delete_message(chat_id, message.message_id)
    except Exception:
        pass

    if whatsapp_runs_in_this_process():
        threading.Thread(
            target=_wa_login_assistant,
            args=(chat_id, PANEL_MODE, phone),
            daemon=True,
        ).start()
    else:
        _queue_wa_login_request(chat_id, PANEL_MODE, phone)
        bot.send_message(
            chat_id,
            "⏳ درخواست کد ثبت شد.\n"
            "تا چند ثانیه **کد ۸ رقمی** از طرف سرور ارسال می‌شود.",
            reply_markup=get_main_keyboard(),
        )


def receive_ig_username(message, chat_id):
    if handle_cancel_text(message, chat_id):
        return
    if not is_main_admin(message.from_user.id):
        bot.send_message(chat_id, "⛔ فقط ادمین اصلی می‌تواند اکانت را وصل کند.")
        return
    username = message.text.strip().lstrip("@")
    if chat_id not in bot.temp_data:
        bot.temp_data[chat_id] = {}
    bot.temp_data[chat_id]["ig_username"] = username
    msg = send_step_message(
        chat_id,
        f"✅ نام کاربری: `{username}`\n\n"
        "حالا **رمز عبور** اینستاگرام را بفرستید:",
        parse_mode='Markdown',
    )
    bot.register_next_step_handler(msg, receive_ig_password, chat_id)


def receive_ig_password(message, chat_id, verification_code=None):
    if handle_cancel_text(message, chat_id):
        return
    if not is_main_admin(message.from_user.id):
        return
    password = message.text.strip()
    username = bot.temp_data.get(chat_id, {}).get("ig_username")
    if not username:
        bot.send_message(chat_id, "❌ خطا. دوباره از منو اتصال را بزنید.", reply_markup=get_main_keyboard())
        return

    try:
        bot.delete_message(chat_id, message.message_id)
    except Exception:
        pass

    CONFIG.setdefault("instagram", {})
    CONFIG["instagram"]["username"] = username
    CONFIG["instagram"]["password"] = password
    CONFIG["instagram"]["enabled"] = True
    save_config()
    clear_instagram_session(IG_SESSION_FILE)

    status_msg = bot.send_message(chat_id, "⏳ در حال ورود به اینستاگرام...")
    ok, result = test_instagram_login(CONFIG, IG_SESSION_FILE, verification_code=verification_code)

    if ok:
        bot.temp_data.pop(chat_id, None)
        bot.edit_message_text(f"✅ {result}", chat_id, status_msg.message_id)
        bot.send_message(chat_id, "حالا می‌توانید استوری بگذارید:", reply_markup=get_instagram_story_keyboard())
        return

    if result == "NEED_2FA":
        bot.edit_message_text(
            "🔐 **احراز هویت دو مرحله‌ای**\n\nکد ۶ رقمی Google Authenticator / SMS را بفرستید:",
            chat_id,
            status_msg.message_id,
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(message, receive_ig_2fa, chat_id)
        return

    bot.edit_message_text(f"❌ {result}", chat_id, status_msg.message_id)
    bot.send_message(chat_id, "دوباره تلاش کنید:", reply_markup=get_instagram_story_keyboard())


def receive_ig_2fa(message, chat_id):
    if handle_cancel_text(message, chat_id):
        return
    code = message.text.strip().replace(" ", "")
    try:
        bot.delete_message(chat_id, message.message_id)
    except Exception:
        pass
    status_msg = bot.send_message(chat_id, "⏳ در حال تأیید کد...")
    ok, result = test_instagram_login(CONFIG, IG_SESSION_FILE, verification_code=code)
    if ok:
        bot.temp_data.pop(chat_id, None)
        bot.edit_message_text(f"✅ {result}", chat_id, status_msg.message_id)
        bot.send_message(chat_id, "حالا می‌توانید استوری بگذارید:", reply_markup=get_instagram_story_keyboard())
    else:
        bot.edit_message_text(f"❌ {result}", chat_id, status_msg.message_id)
        bot.send_message(chat_id, "دوباره تلاش کنید:", reply_markup=get_instagram_story_keyboard())


def _save_story_media_file(message, story_type: str) -> str | None:
    file_id = None
    suffix = ".jpg"

    if story_type == "photo" and message.photo:
        file_id = message.photo[-1].file_id
        suffix = ".jpg"
    elif story_type == "video" and message.video:
        file_id = message.video.file_id
        suffix = ".mp4"
    elif story_type == "video" and message.document:
        ext = os.path.splitext(message.document.file_name or "")[1].lower()
        if ext in {".mp4", ".mov", ".m4v", ".mkv"}:
            file_id = message.document.file_id
            suffix = ext or ".mp4"

    if not file_id:
        return None

    STORY_MEDIA_DIR.mkdir(exist_ok=True)
    if PANEL_MODE == "bale":
        src = get_bale_file_path(BALE_BOT_TOKEN, file_id)
        owned = True
    else:
        src, _, owned = download_file(file_id, TELEGRAM_BOT_TOKEN)

    dest = STORY_MEDIA_DIR / f"{int(time.time())}_{os.urandom(4).hex()}{suffix}"
    shutil.copy2(src, dest)
    if owned or PANEL_MODE == "bale":
        _safe_remove(src)
    return str(dest)


def receive_ig_story_media(message, story_type: str, chat_id: int):
    if handle_cancel_text(message, chat_id):
        return
    if not is_admin(message.from_user.id):
        bot.send_message(chat_id, "⛔ شما دسترسی ندارید!")
        return
    if not instagram_is_configured(CONFIG):
        bot.send_message(chat_id, "⚠️ اینستاگرام تنظیم نشده است.", reply_markup=get_main_keyboard())
        return

    media_path = _save_story_media_file(message, story_type)
    if not media_path:
        bot.send_message(
            chat_id,
            "❌ فایل نامعتبر است. "
            + ("عکس ارسال کنید." if story_type == "photo" else "ویدیو (MP4) ارسال کنید."),
            reply_markup=get_cancel_keyboard(),
        )
        bot.register_next_step_handler(message, receive_ig_story_media, story_type, chat_id)
        return

    status_msg = bot.send_message(chat_id, "⏳ در حال ورود و انتشار استوری...")
    try:
        ok, result = publish_instagram_story(media_path, story_type, CONFIG, IG_SESSION_FILE)
        if not ok and result == "NEED_2FA":
            bot.edit_message_text(
                "🔐 کد دو مرحله‌ای را بفرستید:",
                chat_id,
                status_msg.message_id,
            )
            if chat_id not in bot.temp_data:
                bot.temp_data[chat_id] = {}
            bot.temp_data[chat_id]["ig_pending_story"] = {"path": media_path, "type": story_type}
            bot.register_next_step_handler(message, receive_ig_story_2fa, chat_id, status_msg.message_id)
            return
        bot.edit_message_text(f"{'✅' if ok else '❌'} {result}", chat_id, status_msg.message_id)
    except Exception as exc:
        bot.edit_message_text(f"❌ خطا: {exc}", chat_id, status_msg.message_id)
    finally:
        if str(media_path).startswith(str(STORY_MEDIA_DIR)) and not bot.temp_data.get(chat_id, {}).get("ig_pending_story"):
            _safe_remove(media_path)

    bot.send_message(chat_id, "منوی اصلی:", reply_markup=get_main_keyboard())


def receive_ig_story_2fa(message, chat_id, status_msg_id):
    if handle_cancel_text(message, chat_id):
        return
    code = message.text.strip().replace(" ", "")
    pending = bot.temp_data.get(chat_id, {}).pop("ig_pending_story", None)
    if not pending:
        bot.send_message(chat_id, "❌ درخواست منقضی شد.", reply_markup=get_main_keyboard())
        return
    media_path = pending["path"]
    story_type = pending["type"]
    try:
        ok, result = publish_instagram_story(
            media_path, story_type, CONFIG, IG_SESSION_FILE, verification_code=code,
        )
        bot.edit_message_text(f"{'✅' if ok else '❌'} {result}", chat_id, status_msg_id)
    except Exception as exc:
        bot.edit_message_text(f"❌ خطا: {exc}", chat_id, status_msg_id)
    finally:
        if str(media_path).startswith(str(STORY_MEDIA_DIR)):
            _safe_remove(media_path)
    bot.send_message(chat_id, "منوی اصلی:", reply_markup=get_main_keyboard())


def receive_edit_post_text(message, post_id, status, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    new_text = message.text.strip()
    if not new_text:
        bot.send_message(chat_id, "❌ متن نمی‌تواند خالی باشد.", reply_markup=get_main_keyboard())
        return
    if status == "pending":
        ok, msg = edit_pending_post_text(post_id, new_text)
    else:
        ok, msg = edit_sent_post_text(post_id, new_text)
    bot.send_message(chat_id, f"{'✅' if ok else '❌'} {msg}", reply_markup=get_main_keyboard())


def receive_edit_post_time(message, post_id, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    ok, msg = edit_pending_post_time(post_id, message.text.strip())
    bot.send_message(chat_id, f"{'✅' if ok else '❌'} {msg}", reply_markup=get_main_keyboard())


def receive_post_text(message, media_type, waiting_for_media, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    user_id = message.from_user.id
    post_text = message.text.strip()
    final_text = build_final_post_text(post_text, user_id)
    
    if media_type is None:
        bot.send_message(chat_id, "⏳ در حال ارسال پست به همه کانال ها...")
        results, channel_messages = forward_to_all_channels(final_text)

        result_text = "📤 **نتیجه ارسال:**\n" + "\n".join(results)
        _record_instant_post(message.from_user, final_text, results, channel_messages, body_text=post_text)
        bot.send_message(chat_id, result_text, parse_mode='Markdown', reply_markup=get_main_keyboard())

    elif get_post_mode(user_id) == 'scheduled':
        _store_schedule_flow(chat_id, schedule_post_text=final_text, schedule_body_text=post_text)
        hint = f"(mp3, m4a, wav, flac, ogg, aac, wma, ویس و ...)" if media_type == 'audio' else ""
        send_step_message(
            chat_id,
            f"📤 حالا {get_media_name(media_type)} خود را ارسال کنید:\n{hint}".strip(),
        )
        bot.register_next_step_handler(message, receive_schedule_media, final_text, media_type, chat_id, message_id)

    else:
        if chat_id not in bot.temp_data:
            bot.temp_data[chat_id] = {}
        bot.temp_data[chat_id]['body_text'] = post_text
        send_step_message(
            chat_id,
            f"📤 حالا {get_media_name(media_type)} خود را ارسال کنید:\n"
            f"(mp3, m4a, wav, flac, ogg, aac, wma, ویس و ...)"
        )
        bot.register_next_step_handler(message, receive_post_media, final_text, media_type, chat_id, message_id)

def get_media_name(media_type):
    names = {
        'photo': 'عکس',
        'video': 'ویدیو',
        'audio': 'موزیک یا فایل صوتی',
        'document': 'فایل'
    }
    return names.get(media_type, 'فایل')


def _resolve_panel_file_id(file_id):
    if PANEL_MODE == 'bale':
        return get_bale_file_path(BALE_BOT_TOKEN, file_id)
    return file_id


def _extract_audio_media(message):
    if message.audio:
        return message.audio.file_id, 'audio', False
    if message.voice:
        return message.voice.file_id, 'voice', True
    if message.document:
        ext = os.path.splitext(message.document.file_name or '')[1].lower()
        if ext in AUDIO_EXTENSIONS:
            return message.document.file_id, 'audio', False
    return None, None, False


def receive_post_media(message, final_text, media_type, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return

    temp_path = None
    try:
        bot.send_message(chat_id, "⏳ در حال ارسال پست به همه کانال ها...")

        if media_type == 'photo' and message.photo:
            file_id = message.photo[-1].file_id
            if PANEL_MODE == 'bale':
                temp_path = _resolve_panel_file_id(file_id)
                file_id = temp_path
            results, channel_messages = forward_to_all_channels(final_text, photo=file_id)

        elif media_type == 'video' and message.video:
            file_id = message.video.file_id
            if PANEL_MODE == 'bale':
                temp_path = _resolve_panel_file_id(file_id)
                file_id = temp_path
            results, channel_messages = forward_to_all_channels(final_text, video=file_id)

        elif media_type == 'audio':
            file_id, send_as, is_voice = _extract_audio_media(message)
            if not file_id:
                bot.send_message(
                    chat_id,
                    "❌ فایل صوتی نامعتبر!\n"
                    "موزیک، ویس، یا فایل با پسوند mp3/m4a/wav/flac/ogg/aac/wma بفرستید.",
                    reply_markup=get_main_keyboard(),
                )
                return
            if PANEL_MODE == 'bale':
                temp_path = _resolve_panel_file_id(file_id)
                file_id = temp_path
            if is_voice:
                results, channel_messages = forward_to_all_channels(final_text, voice=file_id)
            else:
                results, channel_messages = forward_to_all_channels(final_text, audio=file_id)

        elif media_type == 'document' and message.document:
            file_id = message.document.file_id
            if PANEL_MODE == 'bale':
                temp_path = _resolve_panel_file_id(file_id)
                file_id = temp_path
            results, channel_messages = forward_to_all_channels(final_text, document=file_id)

        else:
            bot.send_message(chat_id, "❌ فرمت فایل ارسالی صحیح نیست!", reply_markup=get_main_keyboard())
            return

        result_text = "📤 **نتیجه ارسال:**\n" + "\n".join(results)
        media_kw = {}
        if media_type == 'photo':
            media_kw = {'media_type': 'photo'}
        elif media_type == 'video':
            media_kw = {'media_type': 'video'}
        elif media_type == 'audio':
            media_kw = {'media_type': 'voice' if is_voice else 'audio', 'is_voice': is_voice}
        elif media_type == 'document':
            media_kw = {'media_type': 'document'}
        body_text = bot.temp_data.get(chat_id, {}).get('body_text') or extract_post_body_text(final_text)
        _record_instant_post(
            message.from_user, final_text, results, channel_messages,
            body_text=body_text, **media_kw,
        )
        bot.send_message(chat_id, result_text, parse_mode='Markdown', reply_markup=get_main_keyboard())

    except Exception as e:
        bot.send_message(chat_id, f"❌ خطا در ارسال: {str(e)}", reply_markup=get_main_keyboard())
    finally:
        _safe_remove(temp_path)

def get_channel_id(message, platform, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    if not message.text:
        bot.send_message(chat_id, "❌ لطفاً آیدی کانال را به صورت متن وارد کنید.", reply_markup=get_main_keyboard())
        return
    channel_id = message.text.strip()
    
    if platform in ['telegram', 'bale'] and not channel_id.startswith('@'):
        bot.send_message(chat_id, "⚠️ آیدی کانال تلگرام/بله باید با @ شروع شود!")
        return

    if platform == 'whatsapp':
        raw = channel_id.strip()
        if "@g.us" not in raw and "@newsletter" not in raw:
            digits = re.sub(r'\D', '', raw)
            if len(digits) < 10:
                bot.send_message(chat_id, "⚠️ شماره یا JID واتساپ نامعتبر است.", reply_markup=get_main_keyboard())
                return
            channel_id = digits
        if not whatsapp_is_configured(CONFIG) and not whatsapp_is_connected(WA_SESSION_DIR):
            bot.send_message(
                chat_id,
                "⚠️ ابتدا از منو **💬 اتصال واتساپ** اکانت را با کد وصل کنید.",
                reply_markup=get_main_keyboard(),
            )
            return
    
    new_channel = {
        "platform": platform,
        "channel_id": channel_id,
        "enabled": True
    }
    
    if platform == 'bale':
        msg = send_step_message(chat_id, "🤖 توکن ربات بله را وارد کنید:")
        bot.register_next_step_handler(msg, add_bale_token, new_channel, chat_id, message_id)
    else:
        CHANNELS.append(new_channel)
        save_config()
        
        bot.delete_message(chat_id, message_id)
        bot.send_message(
            chat_id,
            f"✅ کانال {platform.upper()} با آیدی `{channel_id}` اضافه شد!",
            parse_mode='Markdown',
            reply_markup=get_main_keyboard()
        )

def add_bale_token(message, new_channel, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    if not message.text:
        bot.send_message(chat_id, "❌ توکن نامعتبر است.", reply_markup=get_main_keyboard())
        return
    new_channel['bot_token'] = message.text.strip()
    CHANNELS.append(new_channel)
    save_config()
    
    bot.send_message(
        chat_id,
        f"✅ کانال بله با آیدی `{new_channel['channel_id']}` اضافه شد!",
        parse_mode='Markdown',
        reply_markup=get_main_keyboard()
    )

def add_new_admin(message, chat_id, message_id):
    if handle_cancel_text(message, chat_id):
        return
    try:
        admin_id = int(message.text.strip())
        if admin_id == MAIN_ADMIN_ID:
            bot.send_message(chat_id, "⚠️ این کاربر قبلا ادمین اصلی است!")
            return
        
        if admin_id in OTHER_ADMINS:
            bot.send_message(chat_id, "⚠️ این کاربر قبلا به عنوان ادمین اضافه شده است!")
            return
        
        OTHER_ADMINS.append(admin_id)
        save_other_admins()
        
        bot.send_message(
            chat_id,
            f"✅ ادمین جدید با آیدی `{admin_id}` اضافه شد!",
            parse_mode='Markdown',
            reply_markup=get_main_keyboard()
        )
    except ValueError:
        bot.send_message(chat_id, "❌ آیدی باید عددی باشد!")

def run_schedule():
    while True:
        _sync_scheduled_cache()
        now_ts = now_iran().timestamp()
        for post_id in list(bot.scheduled_posts.keys()):
            post = bot.scheduled_posts.get(post_id)
            if not post or post.get('sent') or post.get('status') != 'pending':
                continue

            scheduled_ts = post.get('scheduled_timestamp')
            if scheduled_ts is None:
                try:
                    scheduled = datetime.strptime(post['scheduled_time'], "%Y-%m-%d %H:%M:%S")
                    scheduled_ts = scheduled.timestamp()
                except ValueError:
                    continue

            if now_ts >= scheduled_ts:
                post['sent'] = True
                send_scheduled_post(post)
        time.sleep(1)

def start_schedule_thread():
    if bot.schedule_thread is None or not bot.schedule_thread.is_alive():
        bot.schedule_thread = threading.Thread(target=run_schedule, daemon=True)
        bot.schedule_thread.start()
        print("✅ ترد زمان بندی راه‌اندازی شد")

def _send_scheduled_with_button(post_data):
    text = post_data['text']
    keyboard = InlineKeyboardMarkup()
    keyboard.add(InlineKeyboardButton(post_data['button_text'], url=post_data['button_url']))
    results = []
    channel_messages = []

    for channel in CHANNELS:
        if not channel.get('enabled', True):
            continue
        platform = channel['platform']
        channel_id = channel['channel_id']

        if platform == 'telegram':
            ok, info = send_to_telegram(channel_id, text, reply_markup=keyboard)
            cm = _channel_message_from_send("telegram", channel_id, ok, info)
            if cm:
                channel_messages.append(cm)
            results.append(f"تلگرام: {'✅ (با دکمه)' if ok else '❌'}")
        elif platform == 'rubika':
            ok, info = send_to_rubika(channel_id, text)
            cm = _channel_message_from_send("rubika", channel_id, ok, info)
            if cm:
                channel_messages.append(cm)
            results.append(f"روبیکا: {'✅' if ok else '❌'}")
        elif platform == 'bale':
            token = channel.get('bot_token') or BALE_BOT_TOKEN
            if token:
                ok, info = send_to_bale(channel_id, text, bot_token=token)
                cm = _channel_message_from_send("bale", channel_id, ok, info)
                if cm:
                    channel_messages.append(cm)
                results.append(f"بله: {'✅' if ok else '❌'}")
            else:
                results.append("بله: ⚠️ توکن ندارد")
        elif platform == 'whatsapp':
            wa_text = f"{text}\n\n🔗 {post_data['button_url']}"
            ok, info = send_to_whatsapp(channel_id, wa_text, channel=channel)
            cm = _channel_message_from_send("whatsapp", channel_id, ok, info)
            if cm:
                channel_messages.append(cm)
            results.append(f"واتساپ: {'✅' if ok else '❌'}")
    return results, channel_messages


def send_scheduled_post(post_data):
    post_id = post_data.get('id')
    media_path = post_data.get('media_path')
    try:
        print(f"⏰ در حال ارسال پست زمان‌بندی شده در {format_jalali(now_iran())} (ایران)")

        text = post_data['text']
        media_type = post_data.get('media_type')
        kwargs = {'text': text}

        if media_path and os.path.isfile(media_path):
            if media_type == 'photo':
                kwargs['photo'] = media_path
            elif media_type == 'video':
                kwargs['video'] = media_path
            elif media_type == 'voice' or post_data.get('is_voice'):
                kwargs['voice'] = media_path
            elif media_type == 'audio':
                kwargs['audio'] = media_path
            elif media_type == 'document':
                kwargs['document'] = media_path

        channel_messages = []
        if post_data.get('button_text') and post_data.get('button_url'):
            results, channel_messages = _send_scheduled_with_button(post_data)
        else:
            results, channel_messages = forward_to_all_channels(**kwargs)

        if post_id:
            _update_post(
                post_id,
                status='sent',
                sent=True,
                sent_at=format_jalali(now_iran()),
                sent_timestamp=now_iran().timestamp(),
                results=results,
                channel_messages=channel_messages,
            )

        print(f"📤 نتیجه ارسال زمان‌بندی شده: {results}")

    except Exception as e:
        print(f"❌ خطا در ارسال پست زمان بندی شده: {e}")
    finally:
        if media_path and str(media_path).startswith(str(SCHEDULED_MEDIA_DIR)):
            _safe_remove(media_path)


def schedule_post(datetime_str, post_data, admin_user=None):
    try:
        post_time = parse_jalali_schedule(datetime_str)
        if post_time <= now_iran():
            return False, (
                f"زمان باید از الان (ایران) جلوتر باشد!\n"
                f"الان: `{format_jalali(now_iran())}`\n"
                f"وارد شده: `{datetime_str}`"
            )

        display_time = format_jalali(post_time)
        post_id = _new_post_id()
        record = {
            'id': post_id,
            'status': 'pending',
            'send_type': 'scheduled',
            'text': post_data.get('text', ''),
            'body_text': post_data.get('body_text') or extract_post_body_text(post_data.get('text', '')),
            'button_text': post_data.get('button_text'),
            'button_url': post_data.get('button_url'),
            'media_type': post_data.get('media_type'),
            'media_path': post_data.get('media_path'),
            'is_voice': post_data.get('is_voice', False),
            'scheduled_time': display_time,
            'scheduled_timestamp': post_time.timestamp(),
            'created_at': format_jalali(now_iran()),
            'created_timestamp': time.time(),
            'sent': False,
            'panel': PANEL_NAME,
            **_admin_info(admin_user),
        }
        _save_post(record)
        return True, f"پست برای `{display_time}` (شمسی، ساعت ایران) زمان‌بندی شد!"

    except ValueError as exc:
        return False, str(exc)

@bot.message_handler(commands=['scheduled'])
def list_scheduled_posts(message):
    user_id = message.from_user.id
    if not is_admin(user_id):
        bot.send_message(message.chat.id, "⛔ شما دسترسی ندارید!")
        return
    
    if not bot.scheduled_posts:
        bot.send_message(message.chat.id, "📭 هیچ پست زمان بندی شده‌ای وجود ندارد.")
        return
    
    text = "📋 **لیست پست های زمان بندی شده:**\n\n"
    for post_id, post in bot.scheduled_posts.items():
        text += f"🆔 {post_id}\n"
        text += f"📝 {post['text'][:50]}...\n"
        text += f"📎 {_schedule_media_label(post)}\n"
        text += f"⏰ {post['scheduled_time']} (شمسی/ایران)\n"
        text += "─" * 20 + "\n"
    
    bot.send_message(message.chat.id, text, parse_mode='Markdown')

def run():
    if not BOT_TOKEN:
        raise SystemExit(f"توکن ربات {PANEL_NAME} در config.json تنظیم نشده است.")

    _sync_scheduled_cache()
    start_schedule_thread()
    if whatsapp_runs_in_this_process():
        if whatsapp_is_configured(CONFIG):
            start_whatsapp_login(WA_SESSION_DIR)
            print("💬 ترد واتساپ راه‌اندازی شد")
        threading.Thread(target=_wa_login_request_watcher, daemon=True).start()
    print(f"bot started ({PANEL_NAME})")
    bot.infinity_polling()


if __name__ == '__main__':
    run()