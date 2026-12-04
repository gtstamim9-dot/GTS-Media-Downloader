# -*- coding: utf-8 -*-
"""
GTS Media Downloader — Premium Edition
Telegram video / audio / thumbnail downloader bot (Render + Supabase friendly).

Flow for users: paste a link -> preview card -> pick quality / MP3 / thumbnail -> file arrives.
"""
import os
import re
import time
import html
import glob
import base64
import hashlib
import hmac
import asyncio
import logging
import secrets
import signal
import threading
from pathlib import Path
from urllib.parse import urlparse

import httpx
import psycopg2
import yt_dlp
from aiohttp import web
from psycopg2.extras import RealDictCursor
from telegram import (
    LinkPreviewOptions, Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup,
    BotCommand, BotCommandScopeChat, BotCommandScopeDefault,
)
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters,
)

# =====================================================================
# Configuration
# =====================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
RAW_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
PUBLIC_URL = (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.getenv("PORT", "10000"))

# ADMIN_IDS accepts several IDs separated by comma. CREATOR_ID is still supported.
_admin_raw = os.getenv("ADMIN_IDS") or os.getenv("CREATOR_ID") or "7926785649"
ADMIN_IDS = {int(x) for x in re.split(r"[,\s]+", _admin_raw) if x.strip().isdigit()}

MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", "49")) * 1024 * 1024
MAX_DURATION_SEC = int(os.getenv("MAX_DURATION_MIN", "90")) * 60
MAX_CONCURRENT = max(1, int(os.getenv("MAX_CONCURRENT", "2")))
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "0"))          # 0 = unlimited (admin can change in panel)
DEFAULT_LANG = os.getenv("DEFAULT_LANG", "bn") if os.getenv("DEFAULT_LANG", "bn") in ("bn", "en") else "bn"
TZ_NAME = os.getenv("TZ_NAME", "Asia/Dhaka")
KEEP_ALIVE = os.getenv("KEEP_ALIVE", "1") == "1"
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "/tmp/downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO"),
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("gts-media-downloader")

# Optional cookies (helps when YouTube blocks datacenter IPs). Base64 of a Netscape cookies.txt.
COOKIES_FILE = None
if os.getenv("YT_COOKIES_B64", "").strip():
    try:
        COOKIES_FILE = "/tmp/cookies.txt"
        Path(COOKIES_FILE).write_bytes(base64.b64decode(os.getenv("YT_COOKIES_B64")))
        log.info("Cookies file loaded")
    except Exception:
        COOKIES_FILE = None
        log.exception("YT_COOKIES_B64 is invalid and was ignored")

# Safe webhook path / header token derived from WEBHOOK_SECRET.
# (Render's generated secrets can contain characters Telegram does not allow.)
WEBHOOK_PATH_TOKEN = hashlib.sha256(("path:" + RAW_SECRET).encode()).hexdigest()
WEBHOOK_HEADER_TOKEN = hashlib.sha256(("hdr:" + RAW_SECRET).encode()).hexdigest()

ALLOWED_DOMAINS = (
    "youtube.com", "youtu.be", "tiktok.com", "facebook.com", "fb.watch", "fb.com",
    "instagram.com", "twitter.com", "x.com", "reddit.com", "redd.it",
    "pinterest.com", "pin.it", "vimeo.com", "dailymotion.com", "twitch.tv",
    "soundcloud.com", "threads.net", "snapchat.com", "likee.video",
)
PLATFORM_NAMES = {
    "youtube.com": "YouTube", "youtu.be": "YouTube", "tiktok.com": "TikTok",
    "facebook.com": "Facebook", "fb.watch": "Facebook", "fb.com": "Facebook",
    "instagram.com": "Instagram", "twitter.com": "X/Twitter", "x.com": "X/Twitter",
    "reddit.com": "Reddit", "redd.it": "Reddit", "pinterest.com": "Pinterest",
    "pin.it": "Pinterest", "vimeo.com": "Vimeo", "dailymotion.com": "Dailymotion",
    "twitch.tv": "Twitch", "soundcloud.com": "SoundCloud", "threads.net": "Threads",
    "snapchat.com": "Snapchat", "likee.video": "Likee",
}
QUALITY_LADDER = (240, 360, 480, 720, 1080)
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)

esc = html.escape
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

# =====================================================================
# Texts (Bangla + English)
# =====================================================================
S = {
"bn": {
 "welcome": "আসসালামু আলাইকুম, {name}! 👋\n\n🎬 <b>GTS Media Downloader</b>-এ স্বাগতম!\n\nYouTube, TikTok, Facebook, Instagram, X, Reddit ও আরও অনেক সাইট থেকে <b>ভিডিও, MP3 ও থাম্বনেইল</b> ডাউনলোড করো।\n\n✨ <b>ব্যবহার একদম সহজ</b>\n1️⃣ ভিডিওর লিংক কপি করো\n2️⃣ এখানে পেস্ট করে পাঠাও\n3️⃣ কোয়ালিটি / MP3 বেছে নাও\n\n👇 এখনই একটি লিংক পাঠাও!",
 "help": "📖 <b>কীভাবে ব্যবহার করবে</b>\n\n1️⃣ যেকোনো ভিডিও/অডিওর <b>লিংক</b> পাঠাও।\n2️⃣ বট একটি প্রিভিউ কার্ড দেখাবে।\n3️⃣ <b>🎬 ভিডিও (কোয়ালিটি)</b>, <b>🎵 MP3</b> বা <b>🖼 থাম্বনেইল</b> বেছে নাও।\n4️⃣ ফাইল তৈরি হলেই চ্যাটে চলে আসবে।\n\n💡 <b>টিপস</b>\n• লিংকসহ পুরো মেসেজ ফরওয়ার্ড করলেও চলবে।\n• ফাইলের সীমা প্রায় <b>{mb} MB</b> (Telegram বট সীমা)। বড় হলে বট নিজেই কম কোয়ালিটি চেষ্টা করবে।\n• ডাউনলোড চলাকালীন <b>❌ Cancel</b> চাপলে বন্ধ হবে।\n• শুধু পাবলিক কনটেন্ট সমর্থিত।\n\n📌 কমান্ড: /start · /help · /language · /mystats",
 "sites": "🌐 <b>সমর্থিত সাইট</b>\n\n▶️ YouTube\n🎵 TikTok\n📘 Facebook\n📸 Instagram\n🐦 X (Twitter)\n👽 Reddit\n📌 Pinterest\n🎞 Vimeo · Dailymotion · Twitch\n🎧 SoundCloud · Threads · Snapchat · Likee\n\n⚠️ প্রাইভেট, লগইন-সুরক্ষিত বা DRM কনটেন্ট কাজ করবে না। সাইট নিয়ম বদলালে কিছু লিংক ব্যর্থ হতে পারে।",
 "gate": "🔒 <b>বট ব্যবহার করতে আগে নিচের চ্যানেলে Join করো</b>, তারপর <b>✅ Verify</b> চাপো।",
 "verify_ok": "✅ Verification সফল! এখন লিংক পাঠাও।",
 "verify_fail": "তুমি এখনো সব চ্যানেলে Join করোনি।",
 "no_link": "🔗 কোনো লিংক পাইনি। ভিডিওর <b>পুরো লিংক</b> (https://...) পেস্ট করে পাঠাও।",
 "analyzing": "🔎 লিংক পরীক্ষা করা হচ্ছে...",
 "bad_host": "❌ এই সাইটটি এখনো সমর্থিত নয়।\n\n🌐 সমর্থিত সাইটের তালিকা দেখতে /help চাপো।",
 "live": "📡 লাইভ স্ট্রিম ডাউনলোড করা যায় না। লাইভ শেষ হলে আবার চেষ্টা করো।",
 "too_long": "⏱ ভিডিওটি অনেক লম্বা (সর্বোচ্চ {m} মিনিট)। ছোট ভিডিও বা MP3 চেষ্টা করো।",
 "card": "🎬 <b>{title}</b>\n{uploader}⏱ {duration}\n\n👇 কী ডাউনলোড করতে চাও?",
 "hidden_q": "\n\nℹ️ {mb} MB-এর বেশি হবে এমন কোয়ালিটি লুকানো হয়েছে।",
 "btn_best": "🎬 ভিডিও (Best)",
 "btn_mp3": "🎵 MP3 অডিও",
 "btn_thumb": "🖼 থাম্বনেইল",
 "queued": "⏳ লাইনে আছো... আগের ডাউনলোড শেষ হলেই শুরু হবে।",
 "starting": "⬇️ ডাউনলোড শুরু হচ্ছে...",
 "progress": "⬇️ <b>ডাউনলোড হচ্ছে</b>\n{bar} {pct}\n⚡ {speed} · ⏳ {eta}",
 "processing": "⚙️ প্রসেস করা হচ্ছে...",
 "uploading": "📤 Telegram-এ আপলোড হচ্ছে...",
 "cancelled": "❌ বাতিল করা হয়েছে।",
 "retry_lower": "📉 ফাইল বড় হয়েছে, কম কোয়ালিটিতে আবার চেষ্টা চলছে...",
 "busy": "⏳ তোমার একটি ডাউনলোড ইতিমধ্যে চলছে। শেষ হওয়া পর্যন্ত অপেক্ষা করো।",
 "expired": "⌛ এই বাটনের সময় শেষ। লিংকটি আবার পাঠাও।",
 "limit": "🚦 আজকের ডাউনলোড সীমা ({n}টি) শেষ। কাল আবার চেষ্টা করো।",
 "banned": "🚫 তোমার অ্যাকাউন্ট ব্যবহারের অনুমতি নেই।",
 "maint": "🛠 বট এখন রক্ষণাবেক্ষণে আছে। একটু পরে আবার চেষ্টা করো।",
 "too_big": "📦 সবচেয়ে কম কোয়ালিটিতেও ফাইল {mb} MB-এর বেশি। MP3 অথবা ছোট ভিডিও চেষ্টা করো।",
 "thumb_fail": "থাম্বনেইল পাওয়া যায়নি।",
 "err_bot": "🤖 YouTube এই সার্ভারকে ব্লক করেছে (বট-চেক)। কিছুক্ষণ পর চেষ্টা করো বা অন্য সাইটের লিংক দাও। অ্যাডমিনকে জানানো হয়েছে।",
 "err_private": "🔐 কনটেন্টটি প্রাইভেট বা লগইন-সুরক্ষিত। শুধু পাবলিক লিংক সমর্থিত।",
 "err_unsupported": "❓ এই লিংক থেকে ভিডিও পাওয়া যায়নি। সরাসরি ভিডিও/পোস্টের লিংক দাও।",
 "err_unavailable": "🚫 ভিডিওটি পাওয়া যাচ্ছে না (মুছে ফেলা হয়েছে বা বন্ধ)।",
 "err_geo": "🌍 এই কনটেন্ট আমাদের সার্ভারের অঞ্চলে সীমাবদ্ধ।",
 "err_drm": "🔒 DRM-সুরক্ষিত কনটেন্ট ডাউনলোড করা যায় না।",
 "err_network": "📡 নেটওয়ার্ক সমস্যা হয়েছে। একটু পরে আবার চেষ্টা করো।",
 "err_generic": "❌ ডাউনলোড করা যায়নি। লিংকটি পাবলিক ও সমর্থিত কি না দেখে আবার চেষ্টা করো।",
 "mystats": "📊 <b>তোমার পরিসংখ্যান</b>\n\n⬇️ মোট সফল ডাউনলোড: <b>{total}</b>\n📅 আজকের ডাউনলোড: <b>{today}</b>{limit}",
 "mystats_limit": " / {n}",
 "lang_choose": "🌍 ভাষা বেছে নাও / Choose language",
 "lang_set": "✅ ভাষা সেট হয়েছে: বাংলা",
 "idle": "🔗 ভিডিওর লিংক পেস্ট করে পাঠাও, বাকিটা আমি করছি!",
 "home": "🏠 <b>GTS Media Downloader</b>\n\n🔗 একটি ভিডিও লিংক পাঠাও অথবা নিচের মেনু ব্যবহার করো।",
 "cancel_ok": "✅ বাতিল করা হয়েছে।",
 "b_guide": "📖 গাইড", "b_sites": "🌐 সাইট", "b_stats": "📊 আমার স্ট্যাটাস",
 "b_lang": "🌍 Language", "b_support": "📞 সাপোর্ট", "b_home": "🏠 মেনু",
 "b_verify": "✅ Verify", "b_join": "📢 Join", "b_cancel": "❌ Cancel",
 "dur_unknown": "অজানা",
},
"en": {
 "welcome": "Hello, {name}! 👋\n\n🎬 Welcome to <b>GTS Media Downloader</b>!\n\nDownload <b>videos, MP3 audio and thumbnails</b> from YouTube, TikTok, Facebook, Instagram, X, Reddit and more.\n\n✨ <b>Super simple</b>\n1️⃣ Copy a video link\n2️⃣ Paste it here\n3️⃣ Pick a quality / MP3\n\n👇 Send a link now!",
 "help": "📖 <b>How to use</b>\n\n1️⃣ Send any video/audio <b>link</b>.\n2️⃣ The bot shows a preview card.\n3️⃣ Choose <b>🎬 Video (quality)</b>, <b>🎵 MP3</b> or <b>🖼 Thumbnail</b>.\n4️⃣ The file arrives in the chat when ready.\n\n💡 <b>Tips</b>\n• You can forward a whole message containing a link.\n• File limit is about <b>{mb} MB</b> (Telegram bot limit). If too big, the bot tries a lower quality automatically.\n• Tap <b>❌ Cancel</b> while downloading to stop.\n• Public content only.\n\n📌 Commands: /start · /help · /language · /mystats",
 "sites": "🌐 <b>Supported sites</b>\n\n▶️ YouTube\n🎵 TikTok\n📘 Facebook\n📸 Instagram\n🐦 X (Twitter)\n👽 Reddit\n📌 Pinterest\n🎞 Vimeo · Dailymotion · Twitch\n🎧 SoundCloud · Threads · Snapchat · Likee\n\n⚠️ Private, login-protected or DRM content will not work. Some links may fail when platforms change.",
 "gate": "🔒 <b>Please join the channel(s) below</b>, then tap <b>✅ Verify</b>.",
 "verify_ok": "✅ Verified! Now send a link.",
 "verify_fail": "You have not joined all channels yet.",
 "no_link": "🔗 No link found. Paste the <b>full link</b> (https://...) of the video.",
 "analyzing": "🔎 Checking the link...",
 "bad_host": "❌ This site is not supported yet.\n\n🌐 Press /help to see supported sites.",
 "live": "📡 Live streams cannot be downloaded. Try again after the stream ends.",
 "too_long": "⏱ This video is too long (max {m} minutes). Try a shorter video or MP3.",
 "card": "🎬 <b>{title}</b>\n{uploader}⏱ {duration}\n\n👇 What would you like to download?",
 "hidden_q": "\n\nℹ️ Qualities larger than {mb} MB are hidden.",
 "btn_best": "🎬 Video (Best)",
 "btn_mp3": "🎵 MP3 audio",
 "btn_thumb": "🖼 Thumbnail",
 "queued": "⏳ You're in the queue... starting as soon as a slot is free.",
 "starting": "⬇️ Starting download...",
 "progress": "⬇️ <b>Downloading</b>\n{bar} {pct}\n⚡ {speed} · ⏳ {eta}",
 "processing": "⚙️ Processing...",
 "uploading": "📤 Uploading to Telegram...",
 "cancelled": "❌ Cancelled.",
 "retry_lower": "📉 File too large, retrying in lower quality...",
 "busy": "⏳ You already have a download in progress. Please wait for it to finish.",
 "expired": "⌛ This button has expired. Please send the link again.",
 "limit": "🚦 Daily download limit ({n}) reached. Try again tomorrow.",
 "banned": "🚫 You are not allowed to use this bot.",
 "maint": "🛠 The bot is under maintenance. Please try again shortly.",
 "too_big": "📦 Even the lowest quality is over {mb} MB. Try MP3 or a shorter video.",
 "thumb_fail": "No thumbnail found.",
 "err_bot": "🤖 YouTube is blocking this server (bot check). Try again later or use another site. The admin has been notified.",
 "err_private": "🔐 This content is private or login-protected. Only public links are supported.",
 "err_unsupported": "❓ No video found at this link. Send a direct video/post link.",
 "err_unavailable": "🚫 This video is unavailable (removed or disabled).",
 "err_geo": "🌍 This content is region-restricted for our server.",
 "err_drm": "🔒 DRM-protected content cannot be downloaded.",
 "err_network": "📡 Network problem. Please try again shortly.",
 "err_generic": "❌ Download failed. Make sure the link is public and supported, then try again.",
 "mystats": "📊 <b>Your statistics</b>\n\n⬇️ Total downloads: <b>{total}</b>\n📅 Today: <b>{today}</b>{limit}",
 "mystats_limit": " / {n}",
 "lang_choose": "🌍 ভাষা বেছে নাও / Choose language",
 "lang_set": "✅ Language set: English",
 "idle": "🔗 Paste a video link and I'll do the rest!",
 "home": "🏠 <b>GTS Media Downloader</b>\n\n🔗 Send a video link or use the menu below.",
 "cancel_ok": "✅ Cancelled.",
 "b_guide": "📖 Guide", "b_sites": "🌐 Sites", "b_stats": "📊 My stats",
 "b_lang": "🌍 Language", "b_support": "📞 Support", "b_home": "🏠 Menu",
 "b_verify": "✅ Verify", "b_join": "📢 Join", "b_cancel": "❌ Cancel",
 "dur_unknown": "unknown",
},
}


def t(lang, key, **kw):
    text = S.get(lang, S[DEFAULT_LANG]).get(key) or S["en"].get(key, key)
    return text.format(**kw) if kw else text


# =====================================================================
# Small helpers
# =====================================================================
def is_admin(uid):
    return uid in ADMIN_IDS


def human_size(n):
    if not n:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


def human_duration(sec, lang):
    if not sec:
        return t(lang, "dur_unknown")
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def progress_bar(pct, width=10):
    filled = int(round(width * max(0, min(100, pct)) / 100))
    return "▰" * filled + "▱" * (width - filled)


def extract_url(text):
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(".,;:!?)]}»") if m else None


def host_of(url):
    return (urlparse(url).hostname or "").lower()


def host_allowed(host):
    return any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)


def platform_of(url):
    host = host_of(url)
    for d, name in PLATFORM_NAMES.items():
        if host == d or host.endswith("." + d):
            return name
    return "Other"


def safe_filename(title, ext):
    clean = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title or "media").strip()[:70] or "media"
    return f"{clean}.{ext}"


def audio_kbps(duration):
    """Pick the MP3 bitrate so the file stays under the upload limit."""
    if not duration:
        return 128
    max_kbps = int(MAX_UPLOAD_BYTES * 8 / 1000 / duration * 0.95)
    for k in (192, 160, 128, 96, 64, 48):
        if k <= max_kbps:
            return k
    return 48


# =====================================================================
# PostgreSQL (Supabase) — connection pool, retries, in-memory caches
# =====================================================================
POOL_MAX = 5
_pool = None
_pool_lock = threading.Lock()
_pool_sem = threading.BoundedSemaphore(POOL_MAX)


def _connect():
    last = None
    for attempt in range(1, 6):
        try:
            return psycopg2.connect(
                DATABASE_URL, sslmode="require", connect_timeout=15,
                keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
            )
        except psycopg2.Error as exc:
            last = exc
            log.warning("PostgreSQL connect attempt %s/5 failed: %s", attempt, exc)
            time.sleep(min(attempt * 3, 12))
    raise RuntimeError(f"Could not connect to PostgreSQL: {last}")


_idle = []


def _acquire():
    _pool_sem.acquire()
    try:
        with _pool_lock:
            while _idle:
                conn = _idle.pop()
                if not conn.closed:
                    return conn
        return _connect()
    except Exception:
        _pool_sem.release()
        raise


def _release(conn, broken=False):
    try:
        if broken or conn.closed:
            try:
                conn.close()
            except Exception:
                pass
        else:
            with _pool_lock:
                _idle.append(conn)
    finally:
        _pool_sem.release()


def sql(query, params=(), fetch=None):
    """Run one statement. fetch: None | 'one' | 'all'. Retries on stale connections."""
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is missing.")
    last = None
    for attempt in range(3):
        conn = _acquire()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query, params)
                result = cur.fetchone() if fetch == "one" else cur.fetchall() if fetch == "all" else None
            conn.commit()
            _release(conn)
            return result
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
            last = exc
            _release(conn, broken=True)
            log.warning("DB connection lost (attempt %s): %s", attempt + 1, exc)
            time.sleep(1 + attempt)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            _release(conn)
            raise
    raise RuntimeError(f"Database unavailable: {last}")


async def adb(fn, *args):
    """Run a blocking DB helper without freezing the bot."""
    return await asyncio.to_thread(fn, *args)


_SETTINGS = {}
_CHANNELS = []


def init_db():
    sql("""CREATE TABLE IF NOT EXISTS users (
        user_id BIGINT PRIMARY KEY, first_name TEXT, username TEXT,
        joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, downloads INTEGER DEFAULT 0,
        blocked INTEGER DEFAULT 0)""")
    # Safe upgrades for databases created by the old version
    sql("ALTER TABLE users ADD COLUMN IF NOT EXISTS banned INTEGER DEFAULT 0")
    sql("ALTER TABLE users ADD COLUMN IF NOT EXISTS lang TEXT DEFAULT %s", (DEFAULT_LANG,))
    sql("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
    sql("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    sql("CREATE TABLE IF NOT EXISTS channels (chat_id TEXT PRIMARY KEY, title TEXT, join_url TEXT)")
    sql("""CREATE TABLE IF NOT EXISTS downloads (
        id BIGSERIAL PRIMARY KEY, user_id BIGINT, platform TEXT, mode TEXT, status TEXT,
        created_at TIMESTAMPTZ DEFAULT NOW())""")
    sql("CREATE INDEX IF NOT EXISTS idx_downloads_user_time ON downloads(user_id, created_at)")
    load_cache()


def load_cache():
    global _CHANNELS
    _SETTINGS.clear()
    for r in sql("SELECT key, value FROM settings", fetch="all"):
        _SETTINGS[r["key"]] = r["value"]
    _CHANNELS = list(sql("SELECT * FROM channels ORDER BY title", fetch="all"))


def setting(key, default=""):
    return _SETTINGS.get(key, default) or default


def set_setting(key, value):
    sql("INSERT INTO settings(key,value) VALUES(%s,%s) "
        "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value", (key, value))
    _SETTINGS[key] = value


def channels():
    return _CHANNELS


def add_channel(chat_id, title, join_url):
    sql("INSERT INTO channels(chat_id,title,join_url) VALUES(%s,%s,%s) "
        "ON CONFLICT(chat_id) DO UPDATE SET title=EXCLUDED.title, join_url=EXCLUDED.join_url",
        (str(chat_id), title, join_url))
    load_cache()


def remove_channel(chat_id):
    sql("DELETE FROM channels WHERE chat_id=%s", (str(chat_id),))
    load_cache()


def touch_user(user):
    return sql(
        """INSERT INTO users(user_id, first_name, username, lang, last_seen)
           VALUES(%s,%s,%s,%s,NOW())
           ON CONFLICT(user_id) DO UPDATE SET first_name=EXCLUDED.first_name,
             username=EXCLUDED.username, last_seen=NOW(), blocked=0
           RETURNING COALESCE(lang,%s) AS lang, COALESCE(banned,0) AS banned,
                     COALESCE(downloads,0) AS downloads""",
        (user.id, user.first_name or "", user.username or "", DEFAULT_LANG, DEFAULT_LANG), fetch="one")


def set_lang(uid, lang):
    sql("UPDATE users SET lang=%s WHERE user_id=%s", (lang, uid))


def _today_start():
    return "(date_trunc('day', NOW() AT TIME ZONE %s) AT TIME ZONE %s)"


def count_today(uid):
    r = sql(f"SELECT COUNT(*) AS n FROM downloads WHERE user_id=%s AND status='ok' "
            f"AND created_at >= {_today_start()}", (uid, TZ_NAME, TZ_NAME), fetch="one")
    return r["n"]


def log_download(uid, platform, mode, status):
    sql("INSERT INTO downloads(user_id,platform,mode,status) VALUES(%s,%s,%s,%s)",
        (uid, platform, mode, status))
    if status == "ok":
        sql("UPDATE users SET downloads=COALESCE(downloads,0)+1 WHERE user_id=%s", (uid,))


def user_ids():
    return [r["user_id"] for r in sql(
        "SELECT user_id FROM users WHERE COALESCE(blocked,0)=0 AND COALESCE(banned,0)=0", fetch="all")]


def mark_blocked(uid):
    sql("UPDATE users SET blocked=1 WHERE user_id=%s", (uid,))


def set_banned(uid, flag):
    sql("UPDATE users SET banned=%s WHERE user_id=%s", (1 if flag else 0, uid))
    return sql("SELECT user_id FROM users WHERE user_id=%s", (uid,), fetch="one") is not None


def get_user(uid):
    return sql("SELECT * FROM users WHERE user_id=%s", (uid,), fetch="one")


def full_stats():
    total = sql("SELECT COUNT(*) n FROM users", fetch="one")["n"]
    active = sql("SELECT COUNT(*) n FROM users WHERE COALESCE(blocked,0)=0 AND COALESCE(banned,0)=0",
                 fetch="one")["n"]
    banned = sql("SELECT COUNT(*) n FROM users WHERE COALESCE(banned,0)=1", fetch="one")["n"]
    new_today = sql(f"SELECT COUNT(*) n FROM users WHERE joined_at >= {_today_start()} AT TIME ZONE 'UTC'",
                    (TZ_NAME, TZ_NAME), fetch="one")["n"]
    dl_total = sql("SELECT COALESCE(SUM(downloads),0) n FROM users", fetch="one")["n"]
    dl_today = sql(f"SELECT COUNT(*) n FROM downloads WHERE status='ok' AND created_at >= {_today_start()}",
                   (TZ_NAME, TZ_NAME), fetch="one")["n"]
    failed_today = sql(f"SELECT COUNT(*) n FROM downloads WHERE status='fail' AND created_at >= {_today_start()}",
                       (TZ_NAME, TZ_NAME), fetch="one")["n"]
    top = sql("SELECT platform, COUNT(*) c FROM downloads WHERE status='ok' "
              "GROUP BY platform ORDER BY c DESC LIMIT 5", fetch="all")
    return dict(total=total, active=active, banned=banned, new_today=new_today,
                dl_total=dl_total, dl_today=dl_today, failed_today=failed_today, top=top)


# =====================================================================
# Telegram helpers
# =====================================================================
async def send(context, chat_id, text, markup=None, html_mode=True, **kw):
    return await context.bot.send_message(
        chat_id, text, reply_markup=markup,
        parse_mode=ParseMode.HTML if html_mode else None,
        link_preview_options=NO_PREVIEW, **kw)


async def safe_edit(target, text, markup=None, html_mode=True):
    """Edit a message/callback message, ignoring 'not modified' & similar noise."""
    try:
        await target.edit_text(text, reply_markup=markup,
                               parse_mode=ParseMode.HTML if html_mode else None,
                               link_preview_options=NO_PREVIEW)
        return True
    except TelegramError as exc:
        if "not modified" not in str(exc).lower():
            log.debug("edit failed: %s", exc)
        return False


async def safe_answer(q, text=None, alert=False):
    # After Render wakes from sleep, old callback queries expire — never crash on that.
    try:
        await q.answer(text, show_alert=alert)
    except TelegramError:
        pass


def main_keyboard(lang):
    rows = [
        [Btn(t(lang, "b_guide"), callback_data="guide"), Btn(t(lang, "b_sites"), callback_data="sites")],
        [Btn(t(lang, "b_stats"), callback_data="mystats"), Btn(t(lang, "b_lang"), callback_data="lang")],
    ]
    support = setting("support_url")
    if support.startswith(("https://", "http://")):
        rows.append([Btn(t(lang, "b_support"), url=support)])
    return Markup(rows)


def home_button(lang):
    return Markup([[Btn(t(lang, "b_home"), callback_data="home")]])


def admin_keyboard():
    maint = setting("maintenance") == "1"
    return Markup([
        [Btn("📊 Statistics", callback_data="admin:stats"), Btn("📢 Broadcast", callback_data="admin:broadcast")],
        [Btn("📣 Channels", callback_data="admin:channels"), Btn("🚦 Daily Limit", callback_data="admin:limit")],
        [Btn("✍️ Welcome Text", callback_data="admin:welcome"), Btn("🖼 Welcome Photo", callback_data="admin:welphoto")],
        [Btn("🔗 Support URL", callback_data="admin:support"),
         Btn("🛠 Maintenance: ON" if maint else "🛠 Maintenance: OFF", callback_data="admin:maint")],
        [Btn("👥 Recent Users", callback_data="admin:users"), Btn("⬅️ Main Menu", callback_data="home")],
    ])


ADMIN_HELP = (
    "🛠 <b>GTS Admin Panel</b>\n\n"
    "<b>Commands</b>\n"
    "/stats — বট পরিসংখ্যান\n"
    "/broadcast — সবাইকে মেসেজ (ছবি/ভিডিও/বাটনসহ)\n"
    "/addchannel @username — Force-join চ্যানেল যোগ\n"
    "/delchannel @username — চ্যানেল বাদ\n"
    "/channels — চ্যানেল তালিকা\n"
    "/ban ID · /unban ID · /user ID"
)


# ----- membership gate ------------------------------------------------
_MEMBER_OK = {}
_ADMIN_WARNED = {}


async def check_membership(user_id, context, force=False):
    chs = channels()
    if not chs:
        return True
    now = time.time()
    if not force and _MEMBER_OK.get(user_id, 0) > now:
        return True
    for ch in chs:
        try:
            m = await context.bot.get_chat_member(ch["chat_id"], user_id)
            if m.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
                return False
            if m.status == ChatMemberStatus.RESTRICTED and not getattr(m, "is_member", True):
                return False
        except TelegramError as exc:
            log.error("Membership check failed for %s: %s", ch["chat_id"], exc)
            key = ch["chat_id"]
            if now - _ADMIN_WARNED.get(key, 0) > 3600:   # warn admins at most once/hour
                _ADMIN_WARNED[key] = now
                await notify_admins(
                    context,
                    f"⚠️ চ্যানেল <code>{esc(str(key))}</code> চেক করা যাচ্ছে না। "
                    f"বটকে ওই চ্যানেলের Admin বানাও।\n<i>{esc(str(exc))[:150]}</i>")
            return False
    _MEMBER_OK[user_id] = now + 300
    return True


async def show_join_gate(context, chat_id, lang):
    rows = [[Btn(f"{t(lang, 'b_join')} {ch['title'] or 'Channel'}", url=ch["join_url"])] for ch in channels()]
    rows.append([Btn(t(lang, "b_verify"), callback_data="verify")])
    await send(context, chat_id, t(lang, "gate"), Markup(rows))


async def gate(update, context, pending_url=None):
    """Register user + enforce ban / maintenance / channel join. Returns (ok, lang)."""
    user = update.effective_user
    chat_id = update.effective_chat.id
    row = await adb(touch_user, user)
    lang = row["lang"] if row["lang"] in S else DEFAULT_LANG
    if is_admin(user.id):
        return True, lang
    if row["banned"]:
        await send(context, chat_id, t(lang, "banned"))
        return False, lang
    if setting("maintenance") == "1":
        await send(context, chat_id, t(lang, "maint"))
        return False, lang
    if not await check_membership(user.id, context):
        if pending_url:
            context.user_data["pending_url"] = pending_url
        await show_join_gate(context, chat_id, lang)
        return False, lang
    return True, lang


async def send_welcome(context, chat_id, user, lang):
    custom = setting("welcome_text")
    name = user.first_name or ("বন্ধু" if lang == "bn" else "friend")
    if custom:
        text, html_mode = custom.replace("{name}", name), False
    else:
        text, html_mode = t(lang, "welcome", name=esc(name)), True
    photo = setting("welcome_photo")
    if photo:
        try:
            await context.bot.send_photo(
                chat_id, photo, caption=text[:1024], reply_markup=main_keyboard(lang),
                parse_mode=ParseMode.HTML if html_mode else None)
            return
        except TelegramError:
            log.exception("Welcome photo failed")
    await send(context, chat_id, text, main_keyboard(lang), html_mode=html_mode)


# =====================================================================
# yt-dlp layer
# =====================================================================
JOBS = {}                      # job_id -> {"cancel": bool}
ACTIVE_USERS = set()
DL_SEM = asyncio.Semaphore(MAX_CONCURRENT)   # limits parallel downloads (free-tier RAM)


def base_opts():
    o = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "socket_timeout": 25, "retries": 3, "fragment_retries": 3,
        "restrictfilenames": True,
    }
    if COOKIES_FILE:
        o["cookiefile"] = COOKIES_FILE
    return o


def _fmt_size(f, duration, fallback_tbr_key="tbr"):
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get(fallback_tbr_key) and duration:
        size = f[fallback_tbr_key] * 125 * duration
    return size


def summarize(info):
    """Reduce yt-dlp info to what the bot needs: quality buckets with size estimates."""
    duration = info.get("duration") or 0
    fmts = info.get("formats") or []
    has_v = lambda f: f.get("vcodec") not in (None, "none")
    has_a = lambda f: f.get("acodec") not in (None, "none")

    audio_sizes = [_fmt_size(f, duration) for f in fmts if has_a(f) and not has_v(f)]
    best_audio = max([s for s in audio_sizes if s] or [0])

    buckets = {}
    for f in fmts:
        h = f.get("height")
        if not h or not has_v(f):
            continue
        b = next((q for q in QUALITY_LADDER if abs(h - q) / q < 0.12), None)
        if not b:
            continue
        size = _fmt_size(f, duration)
        total = (size + (0 if has_a(f) else best_audio)) if size else None
        if b not in buckets:
            buckets[b] = total
        elif total and (buckets[b] is None or total < buckets[b]):
            buckets[b] = total

    thumb = info.get("thumbnail")
    if not thumb and info.get("thumbnails"):
        jpgs = [x["url"] for x in info["thumbnails"] if x.get("url") and not x["url"].endswith(".webp")]
        thumb = (jpgs or [x.get("url") for x in info["thumbnails"] if x.get("url")] or [None])[-1]

    return {
        "title": (info.get("title") or "Media")[:180],
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": duration,
        "thumbnail": thumb,
        "is_live": bool(info.get("is_live")),
        "buckets": dict(sorted(buckets.items())),
        "width": info.get("width"), "height": info.get("height"),
    }


def ydl_info(url):
    opts = base_opts()
    opts["skip_download"] = True
    with yt_dlp.YoutubeDL(opts) as ydl:
        return summarize(ydl.extract_info(url, download=False))


def _video_format(h):
    if h is None:
        return "b[ext=mp4]/bv*+ba/b"
    return (f"bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/b[height<={h}][ext=mp4]/"
            f"bv*[height<={h}]+ba/b[height<={h}]")


def cleanup_job(job):
    for p in glob.glob(str(DOWNLOAD_DIR / f"{job}.*")) + glob.glob(str(DOWNLOAD_DIR / f"{job}-*")):
        try:
            os.remove(p)
        except OSError:
            pass


def find_output(job, kind):
    exts = (".mp3",) if kind == "audio" else (".mp4", ".mkv", ".webm", ".mov")
    files = [Path(p) for p in glob.glob(str(DOWNLOAD_DIR / f"{job}.*")) if Path(p).suffix.lower() in exts]
    return max(files, key=lambda p: p.stat().st_size) if files else None


class TooBig(Exception):
    pass


def download_media(url, kind, height, job, duration, on_progress, on_retry):
    def hook(d):
        if JOBS.get(job, {}).get("cancel"):
            raise yt_dlp.utils.DownloadCancelled("cancelled by user")
        if d.get("status") == "downloading":
            on_progress(d)

    opts = base_opts()
    opts.update(outtmpl=str(DOWNLOAD_DIR / f"{job}.%(ext)s"), max_filesize=MAX_UPLOAD_BYTES,
                progress_hooks=[hook], merge_output_format="mp4")

    if kind == "audio":
        opts.update(format="bestaudio/best", postprocessors=[
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": str(audio_kbps(duration))},
            {"key": "FFmpegMetadata"},
        ])
        attempts = [None]
    elif height is None:
        attempts = [None]
    else:
        attempts = [height] + [q for q in reversed(QUALITY_LADDER) if q < height]

    for i, h in enumerate(attempts):
        cleanup_job(job)
        if kind != "audio":
            opts["format"] = _video_format(h)
        if i > 0:
            on_retry()
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        path = find_output(job, kind)
        if path and path.stat().st_size <= MAX_UPLOAD_BYTES:
            return path, info
    raise TooBig()


def friendly_error_key(exc):
    m = str(exc).lower()
    if "not a bot" in m or "sign in to confirm" in m:
        return "err_bot"
    if "drm" in m:
        return "err_drm"
    if any(x in m for x in ("private", "login", "sign in", "authentication", "members-only", "cookies")):
        return "err_private"
    if "unsupported url" in m or "no video" in m:
        return "err_unsupported"
    if any(x in m for x in ("unavailable", "removed", "not available", "404", "does not exist")):
        return "err_unavailable"
    if "geo" in m or "country" in m:
        return "err_geo"
    if any(x in m for x in ("timed out", "timeout", "connection", "network", "temporary failure")):
        return "err_network"
    return "err_generic"


class Progress:
    """Throttled progress reporter, called from the yt-dlp worker thread."""
    def __init__(self, loop, msg, lang, job):
        self.loop, self.msg, self.lang, self.job, self.last = loop, msg, lang, job, 0.0
        self.markup = Markup([[Btn(t(lang, "b_cancel"), callback_data=f"cx:{job}")]])

    def __call__(self, d):
        now = time.monotonic()
        if now - self.last < 3.5:
            return
        self.last = now
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        done = d.get("downloaded_bytes") or 0
        pct = (done / total * 100) if total else 0
        speed = d.get("speed")
        eta = d.get("eta")
        text = t(self.lang, "progress", bar=progress_bar(pct), pct=f"{pct:.0f}%" if total else "…",
                 speed=f"{human_size(speed)}/s" if speed else "…",
                 eta=f"{int(eta)}s" if eta is not None else "…")
        asyncio.run_coroutine_threadsafe(safe_edit(self.msg, text, self.markup), self.loop)


# =====================================================================
# Core user flow
# =====================================================================
async def analyze_link(update, context, lang, url):
    chat_id = update.effective_chat.id
    host = host_of(url)
    if not host_allowed(host):
        await send(context, chat_id, t(lang, "bad_host"))
        return
    status = await send(context, chat_id, t(lang, "analyzing"))
    try:
        rec = await asyncio.wait_for(asyncio.to_thread(ydl_info, url), timeout=75)
    except Exception as exc:
        log.warning("Analyze failed for %s: %s", url, exc)
        key = friendly_error_key(exc)
        await safe_edit(status, t(lang, key))
        if key == "err_bot":
            await notify_admins(context, f"⚠️ YouTube bot-check block detected.\n<code>{esc(str(exc))[:300]}</code>\n"
                                         "সমাধান: README-এর YT_COOKIES_B64 অংশ দেখো।")
        return
    if rec["is_live"]:
        await safe_edit(status, t(lang, "live"))
        return
    if rec["duration"] and rec["duration"] > MAX_DURATION_SEC:
        await safe_edit(status, t(lang, "too_long", m=MAX_DURATION_SEC // 60))
        return

    rec["url"] = url
    token = secrets.token_hex(3)
    links = context.user_data.setdefault("links", {})
    links[token] = rec
    while len(links) > 15:
        links.pop(next(iter(links)))

    limit_mb = MAX_UPLOAD_BYTES // (1024 * 1024)
    rows, hidden = [], False
    shown = []
    for h, size in rec["buckets"].items():
        if size and size > MAX_UPLOAD_BYTES:
            hidden = True
            continue
        label = f"🎬 {h}p" + (f" · ~{human_size(size)}" if size else "")
        shown.append(Btn(label, callback_data=f"dl:{token}:v{h}"))
    if not shown:
        shown.append(Btn(t(lang, "btn_best"), callback_data=f"dl:{token}:vbest"))
    for i in range(0, len(shown), 2):
        rows.append(shown[i:i + 2])
    est_audio = (rec["duration"] * audio_kbps(rec["duration"]) * 125) if rec["duration"] else None
    rows.append([Btn(t(lang, "btn_mp3") + (f" · ~{human_size(est_audio)}" if est_audio else ""),
                     callback_data=f"dl:{token}:a")])
    rows.append([Btn(t(lang, "btn_thumb"), callback_data=f"dl:{token}:t")])

    uploader = f"👤 {esc(rec['uploader'])}\n" if rec["uploader"] else ""
    card = t(lang, "card", title=esc(rec["title"][:150]), uploader=uploader,
             duration=human_duration(rec["duration"], lang))
    if hidden:
        card += t(lang, "hidden_q", mb=limit_mb)
    markup = Markup(rows)
    try:
        if rec["thumbnail"]:
            await context.bot.send_photo(chat_id, rec["thumbnail"], caption=card[:1024],
                                         parse_mode=ParseMode.HTML, reply_markup=markup)
            await status.delete()
            return
    except TelegramError as exc:
        log.info("Thumbnail card failed (%s); using text card", exc)
    await safe_edit(status, card, markup)


async def notify_admins(context, text):
    for aid in ADMIN_IDS:
        try:
            await send(context, aid, text)
        except TelegramError:
            pass


async def run_download(update, context, lang, rec, kind, height):
    user = update.effective_user
    chat_id = update.effective_chat.id
    job = secrets.token_hex(4)
    JOBS[job] = {"cancel": False}
    platform = platform_of(rec["url"])
    loop = asyncio.get_running_loop()
    status = await send(context, chat_id, t(lang, "queued" if DL_SEM.locked() else "starting"),
                        Markup([[Btn(t(lang, "b_cancel"), callback_data=f"cx:{job}")]]))
    path = None
    try:
        async with DL_SEM:
            await safe_edit(status, t(lang, "starting"), Progress(loop, status, lang, job).markup)
            progress = Progress(loop, status, lang, job)

            def on_retry():
                asyncio.run_coroutine_threadsafe(safe_edit(status, t(lang, "retry_lower")), loop)

            path, info = await asyncio.to_thread(
                download_media, rec["url"], kind, height, job, rec["duration"], progress, on_retry)

        await safe_edit(status, t(lang, "uploading"))
        me = context.bot.username or ""
        footer = f"\n\n🤖 @{me}" if me else ""
        title = rec["title"]
        size_kw = dict(read_timeout=300, write_timeout=300, connect_timeout=30, pool_timeout=30)
        with path.open("rb") as fh:
            if kind == "audio":
                await context.bot.send_audio(
                    chat_id, fh, filename=safe_filename(title, "mp3"), title=title[:64],
                    performer=(rec["uploader"] or "GTS Media Downloader")[:64],
                    duration=int(rec["duration"] or 0) or None,
                    caption=f"🎵 {title[:200]}{footer}", **size_kw)
            else:
                await context.bot.send_video(
                    chat_id, fh, filename=safe_filename(title, "mp4"),
                    caption=f"🎬 {title[:200]}{footer}", supports_streaming=True,
                    duration=int(rec["duration"] or 0) or None,
                    width=info.get("width"), height=info.get("height"), **size_kw)
        await status.delete()
        await adb(log_download, user.id, platform, kind, "ok")
    except yt_dlp.utils.DownloadCancelled:
        await safe_edit(status, t(lang, "cancelled"))
    except TooBig:
        await safe_edit(status, t(lang, "too_big", mb=MAX_UPLOAD_BYTES // (1024 * 1024)))
        await adb(log_download, user.id, platform, kind, "fail")
    except Exception as exc:
        if JOBS.get(job, {}).get("cancel"):
            await safe_edit(status, t(lang, "cancelled"))
        else:
            log.exception("Download failed")
            key = friendly_error_key(exc)
            await safe_edit(status, t(lang, key))
            try:
                await adb(log_download, user.id, platform, kind, "fail")
            except Exception:
                pass
            if key == "err_bot":
                await notify_admins(context, "⚠️ YouTube bot-check block during download. YT_COOKIES_B64 সেট করো।")
    finally:
        cleanup_job(job)
        JOBS.pop(job, None)
        ACTIVE_USERS.discard(user.id)


async def send_thumbnail(update, context, lang, rec):
    chat_id = update.effective_chat.id
    user = update.effective_user
    thumb = rec.get("thumbnail")
    if not thumb:
        await send(context, chat_id, t(lang, "thumb_fail"))
        return
    try:
        await context.bot.send_photo(chat_id, thumb, caption=f"🖼 {rec['title'][:200]}")
    except TelegramError:
        try:
            await context.bot.send_document(chat_id, thumb, caption=f"🖼 {rec['title'][:200]}")
        except TelegramError:
            await send(context, chat_id, f"🖼 {esc(thumb)}")
    await adb(log_download, user.id, platform_of(rec["url"]), "thumb", "ok")


# =====================================================================
# Handlers — users
# =====================================================================
async def start_cmd(update, context):
    ok, lang = await gate(update, context)
    if ok:
        await send_welcome(context, update.effective_chat.id, update.effective_user, lang)


async def help_cmd(update, context):
    ok, lang = await gate(update, context)
    if ok:
        await send(context, update.effective_chat.id,
                   t(lang, "help", mb=MAX_UPLOAD_BYTES // (1024 * 1024)), home_button(lang))


async def mystats_text(uid, lang):
    row = await adb(get_user, uid)
    today = await adb(count_today, uid)
    limit = int(setting("daily_limit", str(DAILY_LIMIT)) or 0)
    return t(lang, "mystats", total=(row or {}).get("downloads", 0) or 0, today=today,
             limit=t(lang, "mystats_limit", n=limit) if limit else "")


async def mystats_cmd(update, context):
    ok, lang = await gate(update, context)
    if ok:
        await send(context, update.effective_chat.id,
                   await mystats_text(update.effective_user.id, lang), home_button(lang))


async def language_cmd(update, context):
    ok, lang = await gate(update, context)
    if ok:
        await send(context, update.effective_chat.id, t(lang, "lang_choose"), lang_keyboard())


def lang_keyboard():
    return Markup([[Btn("🇧🇩 বাংলা", callback_data="setlang:bn"), Btn("🇬🇧 English", callback_data="setlang:en")]])


async def cancel_cmd(update, context):
    for k in ("flow", "bc_src", "bc_buttons"):
        context.user_data.pop(k, None)
    lang = context.user_data.get("lang", DEFAULT_LANG)
    await send(context, update.effective_chat.id, t(lang, "cancel_ok"),
               admin_keyboard() if is_admin(update.effective_user.id) else home_button(lang))


async def handle_user_link(update, context, text):
    url = extract_url(text)
    ok, lang = await gate(update, context, pending_url=url)
    if not ok:
        return
    context.user_data["lang"] = lang
    if not url:
        await send(context, update.effective_chat.id, t(lang, "no_link"), main_keyboard(lang))
        return
    await analyze_link(update, context, lang, url)


async def on_message(update, context):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    if is_admin(user.id) and context.user_data.get("flow"):
        if await admin_flow(update, context):
            return
    if msg.text:
        await handle_user_link(update, context, msg.text)
    elif not is_admin(user.id):
        ok, lang = await gate(update, context)
        if ok:
            await send(context, update.effective_chat.id, t(lang, "idle"), main_keyboard(lang))


async def on_callback(update, context):
    q = update.callback_query
    data = q.data or ""
    user = q.from_user
    chat_id = update.effective_chat.id if update.effective_chat else user.id
    await safe_answer(q)

    # ---- admin ----
    if data.startswith("admin:"):
        if not is_admin(user.id):
            await safe_answer(q, "Admin only.", True)
            return
        await admin_callback(update, context, data.split(":", 1)[1])
        return
    if data.startswith("bc:"):
        if is_admin(user.id):
            await broadcast_callback(update, context, data.split(":", 1)[1])
        return

    # ---- cancel running download (no gate needed) ----
    if data.startswith("cx:"):
        job = JOBS.get(data[3:])
        if job:
            job["cancel"] = True
        return

    # ---- verify ----
    if data == "verify":
        row = await adb(touch_user, user)
        lang = row["lang"]
        if await check_membership(user.id, context, force=True):
            await safe_edit(q.message, t(lang, "verify_ok"))
            pending = context.user_data.pop("pending_url", None)
            if pending:
                await analyze_link(update, context, lang, pending)
            else:
                await send_welcome(context, chat_id, user, lang)
        else:
            await safe_answer(q, t(lang, "verify_fail"), True)
        return

    ok, lang = await gate(update, context)
    if not ok:
        return
    context.user_data["lang"] = lang

    if data == "home":
        await safe_edit(q.message, t(lang, "home"), main_keyboard(lang))
    elif data == "guide":
        await safe_edit(q.message, t(lang, "help", mb=MAX_UPLOAD_BYTES // (1024 * 1024)), home_button(lang))
    elif data == "sites":
        await safe_edit(q.message, t(lang, "sites"), home_button(lang))
    elif data == "mystats":
        await safe_edit(q.message, await mystats_text(user.id, lang), home_button(lang))
    elif data == "lang":
        await safe_edit(q.message, t(lang, "lang_choose"), lang_keyboard())
    elif data.startswith("setlang:"):
        new = data.split(":", 1)[1]
        if new in S:
            await adb(set_lang, user.id, new)
            context.user_data["lang"] = new
            await safe_edit(q.message, t(new, "lang_set"), main_keyboard(new))
    elif data.startswith("dl:"):
        await download_callback(update, context, lang, data)


async def download_callback(update, context, lang, data):
    q = update.callback_query
    user = q.from_user
    try:
        _, token, opt = data.split(":")
    except ValueError:
        return
    rec = context.user_data.get("links", {}).get(token)
    if not rec:
        await safe_answer(q, t(lang, "expired"), True)
        return

    if opt == "t":
        await send_thumbnail(update, context, lang, rec)
        return

    if user.id in ACTIVE_USERS:
        await safe_answer(q, t(lang, "busy"), True)
        return
    ACTIVE_USERS.add(user.id)          # reserve the slot immediately (prevents double taps)
    limit = int(setting("daily_limit", str(DAILY_LIMIT)) or 0)
    try:
        over = bool(limit) and not is_admin(user.id) and await adb(count_today, user.id) >= limit
    except Exception:
        ACTIVE_USERS.discard(user.id)
        raise
    if over:
        ACTIVE_USERS.discard(user.id)
        await safe_answer(q, t(lang, "limit", n=limit), True)
        return

    # remove the buttons so the same card can't be pressed twice
    try:
        await q.message.edit_reply_markup(None)
    except TelegramError:
        pass

    if opt == "a":
        await run_download(update, context, lang, rec, "audio", None)
    else:
        height = None if opt == "vbest" else int(opt[1:])
        await run_download(update, context, lang, rec, "video", height)


# =====================================================================
# Handlers — admin
# =====================================================================
async def admin_only(update):
    return is_admin(update.effective_user.id)


async def admin_cmd(update, context):
    if await admin_only(update):
        await send(context, update.effective_chat.id, ADMIN_HELP, admin_keyboard())


def stats_text(s):
    top = "\n".join(f"  {i}. {esc(r['platform'] or 'Other')} — {r['c']}" for i, r in enumerate(s["top"], 1)) or "  —"
    return (f"📊 <b>GTS Bot Statistics</b>\n\n"
            f"👥 Total users: <b>{s['total']}</b>\n🟢 Active: <b>{s['active']}</b>\n"
            f"🚫 Banned: <b>{s['banned']}</b>\n🆕 New today: <b>{s['new_today']}</b>\n\n"
            f"⬇️ Total downloads: <b>{s['dl_total']}</b>\n📅 Today: <b>{s['dl_today']}</b> "
            f"(❌ failed: {s['failed_today']})\n\n🌐 Top platforms:\n{top}")


async def stats_cmd(update, context):
    if await admin_only(update):
        await send(context, update.effective_chat.id, stats_text(await adb(full_stats)), admin_keyboard())


async def resolve_channel(context, ref, join_url=None):
    chat = await context.bot.get_chat(ref)
    if not join_url:
        if chat.username:
            join_url = f"https://t.me/{chat.username}"
        else:
            join_url = chat.invite_link or ""
    warn = ""
    try:
        me = await context.bot.get_chat_member(chat.id, context.bot.id)
        if me.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            warn = "\n⚠️ বট এখনো ওই চ্যানেলের Admin নয় — Admin করো, নইলে membership চেক হবে না।"
    except TelegramError:
        warn = "\n⚠️ বট চ্যানেলটি দেখতে পাচ্ছে না — বটকে Admin করো।"
    return chat, join_url, warn


async def addchannel_cmd(update, context):
    if not await admin_only(update):
        return
    chat_id = update.effective_chat.id
    if not context.args:
        await send(context, chat_id, "ব্যবহার:\n<code>/addchannel @channelusername</code>\n"
                   "প্রাইভেট চ্যানেল: <code>/addchannel -100123456789 https://t.me/+invite</code>")
        return
    await do_add_channel(context, chat_id, context.args[0], context.args[1] if len(context.args) > 1 else None)


async def do_add_channel(context, chat_id, ref, join_url=None):
    try:
        chat, join_url, warn = await resolve_channel(context, ref, join_url)
    except TelegramError as exc:
        await send(context, chat_id, f"❌ চ্যানেল পাওয়া যায়নি: <i>{esc(str(exc))[:150]}</i>\n"
                   "বটকে আগে চ্যানেলে Admin করো।")
        return
    if not join_url.startswith("https://"):
        await send(context, chat_id, "❌ Join লিংক পাওয়া যায়নি। প্রাইভেট চ্যানেলে লিংক দাও:\n"
                   "<code>/addchannel -100… https://t.me/+invite</code>")
        return
    await adb(add_channel, chat.id, chat.title or str(ref), join_url)
    await send(context, chat_id, f"✅ চ্যানেল যোগ হয়েছে: <b>{esc(chat.title or str(ref))}</b>{warn}", admin_keyboard())


async def delchannel_cmd(update, context):
    if not await admin_only(update):
        return
    if not context.args:
        await send(context, update.effective_chat.id, "ব্যবহার: <code>/delchannel @channelusername</code>")
        return
    ref = context.args[0]
    target = next((c for c in channels() if ref in (c["chat_id"], c["title"])
                   or ref.lstrip("@").lower() in (c["join_url"] or "").lower()), None)
    if not target:
        try:
            target = {"chat_id": str((await context.bot.get_chat(ref)).id)}
        except TelegramError:
            target = {"chat_id": ref}
    await adb(remove_channel, target["chat_id"])
    _MEMBER_OK.clear()
    await send(context, update.effective_chat.id, "✅ চ্যানেল বাদ দেওয়া হয়েছে।", admin_keyboard())


def channels_text():
    chs = channels()
    if not chs:
        return "📣 কোনো চ্যানেল সেট করা নেই — তাই সবাই সরাসরি বট ব্যবহার করতে পারবে।"
    return "📣 <b>Force-join চ্যানেল</b>\n\n" + "\n".join(
        f"• {esc(c['title'] or '')} — <code>{esc(c['chat_id'])}</code>" for c in chs)


async def channels_cmd(update, context):
    if await admin_only(update):
        await send(context, update.effective_chat.id, channels_text(), admin_keyboard())


async def ban_cmd(update, context, flag=True):
    if not await admin_only(update):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await send(context, update.effective_chat.id, f"ব্যবহার: <code>/{'ban' if flag else 'unban'} USER_ID</code>")
        return
    uid = int(context.args[0])
    if is_admin(uid):
        await send(context, update.effective_chat.id, "Admin-কে ban করা যাবে না।")
        return
    found = await adb(set_banned, uid, flag)
    await send(context, update.effective_chat.id,
               ("🚫 Banned: " if flag else "✅ Unbanned: ") + f"<code>{uid}</code>" + ("" if found else " (ইউজার ডাটাবেসে নেই)"))


async def unban_cmd(update, context):
    await ban_cmd(update, context, False)


async def user_cmd(update, context):
    if not await admin_only(update):
        return
    if not context.args or not context.args[0].isdigit():
        await send(context, update.effective_chat.id, "ব্যবহার: <code>/user USER_ID</code>")
        return
    u = await adb(get_user, int(context.args[0]))
    if not u:
        await send(context, update.effective_chat.id, "ইউজার পাওয়া যায়নি।")
        return
    await send(context, update.effective_chat.id,
               f"👤 <b>{esc(u['first_name'] or '')}</b> @{esc(u['username'] or '-')}\n"
               f"ID: <code>{u['user_id']}</code>\nLang: {u.get('lang')}\n"
               f"Downloads: {u.get('downloads')}\nBanned: {u.get('banned')} · Blocked bot: {u.get('blocked')}\n"
               f"Joined: {u.get('joined_at')}\nLast seen: {u.get('last_seen')}")


async def broadcast_cmd(update, context):
    if await admin_only(update):
        context.user_data["flow"] = "broadcast_msg"
        await send(context, update.effective_chat.id,
                   "📢 যে মেসেজটি সবাইকে পাঠাতে চাও সেটি পাঠাও — টেক্সট, ছবি, ভিডিও বা ফাইল যেকোনোটি।\n"
                   "/cancel দিয়ে বাতিল।")


def parse_buttons(text):
    buttons = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("|", 1)]
        if len(parts) == 2 and parts[0] and parts[1].startswith(("https://", "http://")):
            buttons.append((parts[0][:50], parts[1]))
    return buttons


def buttons_markup(buttons):
    return Markup([[Btn(n, url=u)] for n, u in buttons]) if buttons else None


async def admin_flow(update, context):
    """Handle admin multi-step inputs. Returns True if the message was consumed."""
    msg = update.effective_message
    chat_id = update.effective_chat.id
    flow = context.user_data.get("flow")
    text = msg.text or ""

    if flow == "welcome" and msg.text:
        await adb(set_setting, "welcome_text", text)
        context.user_data.pop("flow")
        await send(context, chat_id, "✅ Welcome Text সেভ হয়েছে।", admin_keyboard())
        return True
    if flow == "welcome_photo" and msg.photo:
        await adb(set_setting, "welcome_photo", msg.photo[-1].file_id)
        context.user_data.pop("flow")
        await send(context, chat_id, "✅ Welcome Photo সেভ হয়েছে।", admin_keyboard())
        return True
    if flow == "support" and msg.text:
        if not text.startswith(("https://t.me/", "http://t.me/")):
            await send(context, chat_id, "একটি <code>https://t.me/...</code> লিংক পাঠাও।")
            return True
        await adb(set_setting, "support_url", text.strip())
        context.user_data.pop("flow")
        await send(context, chat_id, "✅ Support URL সেভ হয়েছে।", admin_keyboard())
        return True
    if flow == "limit" and msg.text:
        if not text.strip().isdigit():
            await send(context, chat_id, "শুধু সংখ্যা পাঠাও (০ = সীমাহীন)।")
            return True
        await adb(set_setting, "daily_limit", text.strip())
        context.user_data.pop("flow")
        await send(context, chat_id, f"✅ ইউজার প্রতি দৈনিক সীমা: <b>{text.strip()}</b>", admin_keyboard())
        return True
    if flow == "channel" and msg.text:
        parts = [p.strip() for p in text.split("|", 1)]
        context.user_data.pop("flow")
        await do_add_channel(context, chat_id, parts[0], parts[1] if len(parts) == 2 else None)
        return True
    if flow == "broadcast_msg":
        context.user_data["bc_src"] = (chat_id, msg.message_id)
        context.user_data["flow"] = "broadcast_buttons"
        await send(context, chat_id,
                   "🔘 এখন বাটন পাঠাও (ঐচ্ছিক)। প্রতি লাইনে একটি:\n<code>Button name | https://example.com</code>\n\n"
                   "বাটন না চাইলে শুধু <code>SKIP</code> পাঠাও।")
        return True
    if flow == "broadcast_buttons" and msg.text:
        buttons = [] if text.strip().upper() == "SKIP" else parse_buttons(text)
        context.user_data["bc_buttons"] = buttons
        context.user_data["flow"] = "broadcast_confirm"
        src_chat, src_id = context.user_data["bc_src"]
        await send(context, chat_id, "👀 <b>Preview</b> (এভাবেই সবাই পাবে):")
        try:
            await context.bot.copy_message(chat_id, src_chat, src_id, reply_markup=buttons_markup(buttons))
        except TelegramError as exc:
            await send(context, chat_id, f"❌ Preview তৈরি হয়নি: {esc(str(exc))[:150]}", admin_keyboard())
            context.user_data.pop("flow", None)
            return True
        total = len(await adb(user_ids))
        await send(context, chat_id, f"👥 প্রাপক: <b>{total}</b> · 🔘 বাটন: <b>{len(buttons)}</b>",
                   Markup([[Btn("✅ Send to all", callback_data="bc:send"), Btn("❌ Cancel", callback_data="bc:cancel")]]))
        return True
    return False


async def admin_callback(update, context, action):
    q = update.callback_query
    chat_id = update.effective_chat.id
    m = q.message
    if action == "stats":
        await safe_edit(m, stats_text(await adb(full_stats)), admin_keyboard())
    elif action == "broadcast":
        context.user_data["flow"] = "broadcast_msg"
        await safe_edit(m, "📢 যে মেসেজটি সবাইকে পাঠাতে চাও সেটি পাঠাও (টেক্সট/ছবি/ভিডিও)।\n/cancel দিয়ে বাতিল।")
    elif action == "channels":
        await safe_edit(m, channels_text() + "\n\nযোগ: <code>/addchannel @username</code>\nবাদ: <code>/delchannel @username</code>",
                        Markup([[Btn("➕ Add Channel", callback_data="admin:addchannel")],
                                [Btn("⬅️ Admin Menu", callback_data="admin:back")]]))
    elif action == "addchannel":
        context.user_data["flow"] = "channel"
        await safe_edit(m, "চ্যানেল পাঠাও:\n<code>@channelusername</code>\n"
                           "প্রাইভেট হলে: <code>-100123456789 | https://t.me/+invite</code>\n\n"
                           "⚠️ আগে বটকে চ্যানেলে Admin করো।")
    elif action == "welcome":
        context.user_data["flow"] = "welcome"
        await safe_edit(m, "নতুন Welcome Text পাঠাও। <code>{name}</code> লিখলে ইউজারের নাম বসবে।\n"
                           "ডিফল্টে ফিরতে <code>/resetwelcome</code>।")
    elif action == "welphoto":
        context.user_data["flow"] = "welcome_photo"
        await safe_edit(m, "নতুন Welcome Photo পাঠাও (ছবি হিসেবে)।")
    elif action == "support":
        context.user_data["flow"] = "support"
        await safe_edit(m, "Support-এর Telegram লিংক পাঠাও (https://t.me/...)।")
    elif action == "limit":
        context.user_data["flow"] = "limit"
        cur = setting("daily_limit", str(DAILY_LIMIT))
        await safe_edit(m, f"বর্তমান দৈনিক সীমা: <b>{cur}</b>\nনতুন সংখ্যা পাঠাও (প্রতি ইউজার/দিন, ০ = সীমাহীন)।")
    elif action == "maint":
        await adb(set_setting, "maintenance", "0" if setting("maintenance") == "1" else "1")
        await safe_edit(m, "🛠 <b>GTS Admin Panel</b>", admin_keyboard())
    elif action == "users":
        rows = await adb(lambda: sql("SELECT user_id, first_name, username FROM users "
                                     "ORDER BY joined_at DESC LIMIT 10", fetch="all"))
        txt = "👥 <b>সর্বশেষ ১০ ইউজার</b>\n\n" + "\n".join(
            f"• {esc(r['first_name'] or '-')} @{esc(r['username'] or '-')} — <code>{r['user_id']}</code>" for r in rows)
        await safe_edit(m, txt, admin_keyboard())
    elif action == "back":
        await safe_edit(m, ADMIN_HELP, admin_keyboard())


BROADCAST_RUNNING = False


async def broadcast_callback(update, context, action):
    global BROADCAST_RUNNING
    q = update.callback_query
    chat_id = update.effective_chat.id
    if action == "cancel":
        for k in ("flow", "bc_src", "bc_buttons"):
            context.user_data.pop(k, None)
        await safe_edit(q.message, "Broadcast বাতিল হয়েছে।", admin_keyboard())
        return
    if action == "send":
        src = context.user_data.get("bc_src")
        if not src:
            await safe_edit(q.message, "Broadcast মেসেজ পাওয়া যায়নি।", admin_keyboard())
            return
        if BROADCAST_RUNNING:
            await safe_answer(q, "আরেকটি broadcast চলছে।", True)
            return
        markup = buttons_markup(context.user_data.get("bc_buttons") or [])
        for k in ("flow", "bc_src", "bc_buttons"):
            context.user_data.pop(k, None)
        await safe_edit(q.message, "📤 Broadcast শুরু হচ্ছে...")
        context.application.create_task(run_broadcast(context, chat_id, q.message, src, markup))


async def run_broadcast(context, admin_chat, status_msg, src, markup):
    global BROADCAST_RUNNING
    BROADCAST_RUNNING = True
    sent = failed = blocked = 0
    try:
        ids = await adb(user_ids)
        total = len(ids)
        for i, uid in enumerate(ids, 1):
            for attempt in range(2):
                try:
                    await context.bot.copy_message(uid, src[0], src[1], reply_markup=markup)
                    sent += 1
                    break
                except RetryAfter as exc:
                    await asyncio.sleep(exc.retry_after + 1)
                except Forbidden:
                    blocked += 1
                    await adb(mark_blocked, uid)
                    break
                except Exception:
                    failed += 1
                    break
            await asyncio.sleep(0.05)
            if i % 40 == 0:
                await safe_edit(status_msg, f"📤 Broadcast চলছে... {i}/{total}")
        await safe_edit(status_msg,
                        f"✅ <b>Broadcast শেষ</b>\n\n📬 সফল: {sent}\n🚫 বট ব্লক করেছে: {blocked}\n⚠️ ব্যর্থ: {failed}",
                        admin_keyboard())
    except Exception:
        log.exception("Broadcast crashed")
        await safe_edit(status_msg, "❌ Broadcast-এ সমস্যা হয়েছে। Logs দেখো।", admin_keyboard())
    finally:
        BROADCAST_RUNNING = False


async def resetwelcome_cmd(update, context):
    if await admin_only(update):
        await adb(set_setting, "welcome_text", "")
        await adb(set_setting, "welcome_photo", "")
        await send(context, update.effective_chat.id, "✅ Welcome Text ও Photo ডিফল্টে ফিরেছে।", admin_keyboard())


async def on_error(update, context):
    log.error("Unhandled error", exc_info=context.error)


# =====================================================================
# App wiring
# =====================================================================
USER_COMMANDS = [
    BotCommand("start", "Start / শুরু করো"),
    BotCommand("help", "How to use / ব্যবহারবিধি"),
    BotCommand("mystats", "My statistics / আমার স্ট্যাটাস"),
    BotCommand("language", "Language / ভাষা"),
    BotCommand("cancel", "Cancel / বাতিল"),
]
ADMIN_COMMANDS = USER_COMMANDS + [
    BotCommand("admin", "Admin panel"), BotCommand("stats", "Bot statistics"),
    BotCommand("broadcast", "Send message to all"), BotCommand("addchannel", "Add force-join channel"),
    BotCommand("delchannel", "Remove channel"), BotCommand("channels", "List channels"),
    BotCommand("ban", "Ban a user"), BotCommand("unban", "Unban a user"), BotCommand("user", "User info"),
]


async def setup_bot(app):
    try:
        await app.bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeDefault())
        for aid in ADMIN_IDS:
            try:
                await app.bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(aid))
            except TelegramError:
                pass
    except TelegramError:
        log.exception("Could not set bot commands")
    me = await app.bot.get_me()
    log.info("Bot ready: @%s | admins=%s | DB channels=%s", me.username, sorted(ADMIN_IDS), len(channels()))


def build_app(use_post_init=False):
    builder = (Application.builder().token(BOT_TOKEN).concurrent_updates(True)
               .connect_timeout(20).read_timeout(30).write_timeout(60).pool_timeout(30))
    if not use_post_init:
        builder = builder.updater(None)       # custom webhook server, no Updater
    else:
        builder = builder.post_init(setup_bot)
    app = builder.build()

    pv = filters.ChatType.PRIVATE
    for name, fn in (("start", start_cmd), ("help", help_cmd), ("mystats", mystats_cmd),
                     ("language", language_cmd), ("cancel", cancel_cmd)):
        app.add_handler(CommandHandler(name, fn, filters=pv))
    for name, fn in (("admin", admin_cmd), ("stats", stats_cmd), ("broadcast", broadcast_cmd),
                     ("addchannel", addchannel_cmd), ("delchannel", delchannel_cmd),
                     ("channels", channels_cmd), ("ban", ban_cmd), ("unban", unban_cmd),
                     ("user", user_cmd), ("resetwelcome", resetwelcome_cmd)):
        app.add_handler(CommandHandler(name, fn, filters=pv))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(pv & ~filters.COMMAND, on_message))
    app.add_error_handler(on_error)
    return app


def cleanup_download_dir():
    for p in DOWNLOAD_DIR.glob("*"):
        try:
            p.unlink()
        except OSError:
            pass


async def keep_alive_loop(url):
    async with httpx.AsyncClient(timeout=20) as client:
        while True:
            await asyncio.sleep(600)
            try:
                await client.get(url + "/healthz")
            except Exception:
                pass


async def serve_webhook():
    app = build_app(use_post_init=False)

    async def health(_):
        return web.Response(text="GTS Media Downloader is running ✅")

    async def telegram_hook(request):
        if not hmac.compare_digest(request.match_info.get("token", ""), WEBHOOK_PATH_TOKEN):
            return web.Response(status=404)
        if not hmac.compare_digest(request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), WEBHOOK_HEADER_TOKEN):
            return web.Response(status=403)
        try:
            update = Update.de_json(await request.json(), app.bot)
        except Exception:
            return web.Response(status=400)
        await app.update_queue.put(update)
        return web.Response(text="ok")

    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/healthz", health)
    web_app.router.add_head("/", health)
    web_app.router.add_post("/tg/{token}", telegram_hook)
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("HTTP server listening on port %s", PORT)

    await app.initialize()
    await setup_bot(app)
    await app.start()

    hook_url = f"{PUBLIC_URL}/tg/{WEBHOOK_PATH_TOKEN}"
    for attempt in range(1, 11):
        try:
            await app.bot.set_webhook(hook_url, secret_token=WEBHOOK_HEADER_TOKEN,
                                      allowed_updates=Update.ALL_TYPES, max_connections=40)
            log.info("Webhook set")
            break
        except Exception:
            log.exception("set_webhook failed (attempt %s/10)", attempt)
            await asyncio.sleep(min(attempt * 3, 30))

    tasks = []
    if KEEP_ALIVE:
        tasks.append(asyncio.create_task(keep_alive_loop(PUBLIC_URL)))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    await stop.wait()

    log.info("Shutting down...")
    for tk in tasks:
        tk.cancel()
    await runner.cleanup()
    await app.stop()
    await app.shutdown()


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN environment variable is required.")
    if not DATABASE_URL:
        raise SystemExit("DATABASE_URL is missing. Add your Supabase (Session pooler) connection string.")
    cleanup_download_dir()
    init_db()

    if PUBLIC_URL and RAW_SECRET:
        asyncio.run(serve_webhook())
    else:
        # Local / VPS mode: no public URL -> long polling
        log.warning("WEBHOOK_URL/RENDER_EXTERNAL_URL + WEBHOOK_SECRET not set — starting in polling mode.")
        build_app(use_post_init=True).run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
