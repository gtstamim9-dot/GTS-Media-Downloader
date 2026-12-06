# -*- coding: utf-8 -*-
"""
GTS Media Downloader — Premium Edition v3
Telegram video / audio / thumbnail downloader bot (Render + Supabase friendly).

User flow : paste a link -> preview card -> 🖼 Thumbnail / 🎵 Audio / 🎬 Video (240p..4K)
            -> after every download the remaining options appear again (same link, no re-paste).
Admin flow: /admin -> clean button-driven panel (hidden from normal users).
"""
import os
import re
import sys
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
import subprocess
import threading
import socket
import ipaddress
import json
import shutil
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlparse, quote


def _pip_update_ytdlp(timeout=150):
    """Sites change every week; an old yt-dlp is the #1 cause of fake 'video unavailable' / block errors.
    Nightly builds get YouTube fixes first, so they are the default (YTDLP_NIGHTLY=0 to use stable)."""
    cmd = [sys.executable, "-m", "pip", "install", "-U", "--no-cache-dir", "-q"]
    if os.getenv("YTDLP_NIGHTLY", "1") == "1":
        cmd.append("--pre")
    cmd.append("yt-dlp[default]")
    try:
        subprocess.run(cmd, timeout=timeout, check=False, capture_output=True)
    except Exception:
        pass


if os.getenv("AUTO_UPDATE_YTDLP", "1") == "1":
    _pip_update_ytdlp(120)


import httpx
import psycopg2
import yt_dlp
from aiohttp import web
from psycopg2.extras import RealDictCursor
from telegram import (
    LinkPreviewOptions, Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup,
    BotCommand, BotCommandScopeChat, BotCommandScopeDefault, MessageOriginChannel,
)
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler, ChatMemberHandler,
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

# Optional self-hosted Telegram Bot API server -> upload limit becomes 2 GB (needed for 1440p / 4K files).
LOCAL_API_URL = os.getenv("LOCAL_API_URL", "").strip().rstrip("/")
_default_mb = "1990" if LOCAL_API_URL else "49"
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", _default_mb)) * 1024 * 1024
MAX_DURATION_SEC = int(os.getenv("MAX_DURATION_MIN", "360")) * 60          # 0 = no limit
MAX_CONCURRENT = max(1, int(os.getenv("MAX_CONCURRENT", "2")))
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "0"))          # 0 = unlimited (admin can change in panel)
DEFAULT_LANG = os.getenv("DEFAULT_LANG", "bn") if os.getenv("DEFAULT_LANG", "bn") in ("bn", "en") else "bn"
TZ_NAME = os.getenv("TZ_NAME", "Asia/Dhaka")
KEEP_ALIVE = os.getenv("KEEP_ALIVE", "1") == "1"
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "/tmp/downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
SERVED_DIR = DOWNLOAD_DIR / "served"                       # big files that are handed out as a download link
SERVED_DIR.mkdir(parents=True, exist_ok=True)

# ---- v4 options -------------------------------------------------------
MAX_FILE_BYTES = int(os.getenv("MAX_FILE_MB", "1500")) * 1024 * 1024    # hard cap for one downloaded file
FILE_LINK_TTL = int(os.getenv("FILE_LINK_TTL_MIN", "120")) * 60         # how long a big-file link stays alive
SERVED_BUDGET = int(os.getenv("SERVED_BUDGET_MB", "3000")) * 1024 * 1024  # max disk used by waiting big files
RESTRICT_DOMAINS = os.getenv("RESTRICT_DOMAINS", "0") == "1"            # 1 = old behaviour (whitelist only)
PROXIES = [p.strip() for p in re.split(r"[,\s]+", os.getenv("PROXY_URL", "")) if p.strip()]
POT_SERVER = os.getenv("POT_SERVER", "1") == "1"            # YouTube PO-token helper (see Dockerfile)
POT_URL = os.getenv("POT_URL", "http://127.0.0.1:4416").rstrip("/")
AUTO_RESTART = os.getenv("AUTO_RESTART", "1") == "1"        # restart after a yt-dlp update (Render restarts it)
AUDIO_PREFIX = os.getenv("AUDIO_PREFIX", "—͟͞͞𝑮𝑻𝑺→ ")        # audio name = prefix + short title
AUDIO_NAME_MODE = os.getenv("AUDIO_NAME_MODE", "title")      # "title" -> prefix + short title | "bot" -> prefix + bot name

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO"),
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("gts-media-downloader")
log.info("yt-dlp version: %s", getattr(yt_dlp.version, "__version__", "?"))

# Optional cookies (helps when YouTube blocks datacenter IPs). Base64 of a Netscape cookies.txt.
COOKIES_PATH = "/tmp/cookies.txt"
COOKIES_FILE = None


def install_cookies(raw_b64):
    """Write Netscape cookies.txt (given as base64) to disk and switch cookie use on/off. Returns True if active."""
    global COOKIES_FILE
    raw_b64 = (raw_b64 or "").strip()
    if not raw_b64:
        COOKIES_FILE = None
        return False
    try:
        data = base64.b64decode(raw_b64)
        if b"\t" not in data:
            raise ValueError("not a Netscape cookies.txt")
        Path(COOKIES_PATH).write_bytes(data)
        COOKIES_FILE = COOKIES_PATH
        return True
    except Exception:
        COOKIES_FILE = None
        log.exception("Cookies data is invalid and was ignored")
        return False


if install_cookies(os.getenv("YT_COOKIES_B64") or os.getenv("COOKIES_B64")):
    log.info("Cookies file loaded from environment")

# Safe webhook path / header token derived from WEBHOOK_SECRET.
WEBHOOK_PATH_TOKEN = hashlib.sha256(("path:" + RAW_SECRET).encode()).hexdigest()
WEBHOOK_HEADER_TOKEN = hashlib.sha256(("hdr:" + RAW_SECRET).encode()).hexdigest()

ALLOWED_DOMAINS = (
    "youtube.com", "youtu.be", "tiktok.com", "facebook.com", "fb.watch", "fb.com", "fb.me",
    "instagram.com", "twitter.com", "x.com", "reddit.com", "redd.it",
    "pinterest.com", "pin.it", "vimeo.com", "dailymotion.com", "twitch.tv",
    "soundcloud.com", "threads.net", "snapchat.com", "likee.video",
    "bsky.app", "rumble.com", "streamable.com", "bilibili.com", "b23.tv", "ok.ru", "tumblr.com",
)
PLATFORM_NAMES = {
    "youtube.com": "YouTube", "youtu.be": "YouTube", "tiktok.com": "TikTok",
    "facebook.com": "Facebook", "fb.watch": "Facebook", "fb.com": "Facebook", "fb.me": "Facebook",
    "instagram.com": "Instagram", "twitter.com": "X/Twitter", "x.com": "X/Twitter",
    "reddit.com": "Reddit", "redd.it": "Reddit", "pinterest.com": "Pinterest",
    "pin.it": "Pinterest", "vimeo.com": "Vimeo", "dailymotion.com": "Dailymotion",
    "twitch.tv": "Twitch", "soundcloud.com": "SoundCloud", "threads.net": "Threads",
    "snapchat.com": "Snapchat", "likee.video": "Likee", "bsky.app": "Bluesky", "rumble.com": "Rumble",
    "streamable.com": "Streamable", "bilibili.com": "Bilibili", "b23.tv": "Bilibili",
    "ok.ru": "OK.ru", "tumblr.com": "Tumblr",
}
YOUTUBE_DOMAINS = ("youtube.com", "youtu.be")
QUALITY_LADDER = (240, 360, 480, 720, 1080, 1440, 2160)      # up to 4K
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)

esc = html.escape
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

# =====================================================================
# Texts (Bangla + English)
# =====================================================================
S = {
"bn": {
 "welcome": "আসসালামু আলাইকুম, {name}! 👋\n\n🎬 <b>GTS Media Downloader</b>-এ স্বাগতম!\n\nযেকোনো সাইটের লিংক (YouTube, TikTok, Facebook, Instagram, X, Reddit ও আরও শত শত সাইট) থেকে <b>ভিডিও (4K পর্যন্ত) ও অডিও</b> ডাউনলোড করো।\n\n✨ <b>ব্যবহার একদম সহজ</b>\n1️⃣ ভিডিওর লিংক কপি করো\n2️⃣ এখানে পেস্ট করে পাঠাও\n3️⃣ 📉 Low / 🎞 Original / 🖥 2K / 💎 4K / 🎵 অডিও — যেটা চাও চাপো\n\n👇 এখনই একটি লিংক পাঠাও!",
 "help": (
  "📖 <b>GTS Media Downloader — সম্পূর্ণ গাইড</b>\n\n"
  "<b>🚀 ব্যবহার (৩ ধাপ)</b>\n"
  "1️⃣ যেকোনো ভিডিওর <b>পুরো লিংক</b> (https://...) কপি করে এখানে পেস্ট করো\n"
  "2️⃣ বট ভিডিওর <b>আসল থাম্বনেইল, টাইটেল ও সময়</b> দেখিয়ে কোয়ালিটির বাটন দেবে\n"
  "3️⃣ যেটা চাপবে সেটা কয়েক সেকেন্ডে চ্যাটে চলে আসবে\n\n"
  "<b>🎬 ভিডিও কোয়ালিটি</b>\n"
  "📉 <b>Low</b> — কম সাইজ, দ্রুত (≈360p)\n"
  "🎞 <b>Original</b> — HD, সবচেয়ে ভালো প্লে-যোগ্য (≈1080p পর্যন্ত)\n"
  "🖥 <b>2K</b> (1440p) · 💎 <b>4K</b> (2160p)\n"
  "• ভিডিওতে যে কোয়ালিটি আছে বট সেটাই দেয় — না থাকলে সবচেয়ে কাছের সেরা কোয়ালিটি দেয়।\n"
  "• প্রতিটি বাটনে আনুমানিক ফাইল সাইজ লেখা থাকে।\n"
  "• ফাইল {mb} MB-এর বেশি হলে Telegram-এ সরাসরি যায় না — তখন বট <b>ডাউনলোড লিংক</b> দেয় (বা পার্ট করে পাঠানোর অপশন দেয়)।\n\n"
  "<b>🎵 অডিও</b>\nভিডিও থেকে শুধু সাউন্ড MP3 হিসেবে পাবে (কভার ছবিসহ)।\n\n"
  "<b>🔁 একই লিংক থেকে একাধিক জিনিস</b>\nএকটা ডাউনলোড শেষ হলেই বট আবার বাকি অপশন দেখায় (✅ = নেওয়া হয়ে গেছে)। লিংক আবার পাঠাতে হবে না।\n\n"
  "<b>⏹ বাতিল করা</b>\nডাউনলোড চলাকালীন <b>❌ Cancel</b> চাপলেই বন্ধ হবে।\n\n"
  "<b>⚠️ জেনে রাখো</b>\n"
  "• শুধু পাবলিক ভিডিও (প্রাইভেট/DRM/লাইভ নয়)\n"
  "• একসাথে একটি ডাউনলোড চলে\n"
  "• লিংকসহ পুরো মেসেজ ফরওয়ার্ড করলেও চলবে\n\n"
  "<b>📌 কমান্ড</b>\n/start — শুরু · /help — এই গাইড\n/mystats — আমার ডাউনলোড · /language — ভাষা\n/cancel — চলমান কাজ বাতিল\n\n"
  "<b>🆘 সমস্যা হলে</b>\nলিংক পুরো আছে কি না দেখো, কিছুক্ষণ পর আবার চেষ্টা করো, নয়তো মেনুর 📞 সাপোর্ট বাটন চাপো."),
 "sites": "🌐 <b>সমর্থিত সাইট</b>\n\nবট এখন <b>প্রায় সব সাইটের</b> লিংক নেয় (১০০০+ সাইট):\n\n▶️ YouTube · 🎵 TikTok · 📘 Facebook · 📸 Instagram · 🐦 X (Twitter)\n👽 Reddit · 📌 Pinterest · 🎞 Vimeo · Dailymotion · Twitch\n🎧 SoundCloud · Threads · Snapchat · Likee · 🦋 Bluesky\n📺 Rumble · Streamable · Bilibili · Tumblr · OK.ru ... এবং আরও অনেক\n\n⚠️ প্রাইভেট, লগইন-সুরক্ষিত বা DRM কনটেন্ট কাজ করবে না।",
 "gate": "🔒 <b>বট ব্যবহার করতে আগে নিচের চ্যানেলে Join করো</b>, তারপর <b>✅ Verify</b> চাপো।",
 "verify_ok": "✅ Verification সফল! এখন লিংক পাঠাও।",
 "verify_fail": "তুমি এখনো সব চ্যানেলে Join করোনি।",
 "no_link": "🔗 কোনো লিংক পাইনি। ভিডিওর <b>পুরো লিংক</b> (https://...) পেস্ট করে পাঠাও।",
 "analyzing": "🔎 লিংক পরীক্ষা করা হচ্ছে...",
 "bad_host": "❌ এটা সঠিক পাবলিক লিংক নয়। ভিডিওর পুরো লিংক (https://...) পাঠাও।",
 "live": "📡 লাইভ স্ট্রিম ডাউনলোড করা যায় না। লাইভ শেষ হলে আবার চেষ্টা করো।",
 "too_long": "⏱ ভিডিওটি অনেক লম্বা (সর্বোচ্চ {m} মিনিট)। অডিও বা ছোট ভিডিও চেষ্টা করো।",
 "card": "🎬 <b>{title}</b>\n{uploader}⏱ {duration} · 🌐 {platform}\n\n👇 কোয়ালিটি বেছে নাও",
 "quality_title": "🎬 <b>কোয়ালিটি বেছে নাও</b>\n{title}\n\n🔒 = ফাইল {mb} MB-এর বেশি (পাঠানো যাবে না)",
 "more": "✅ <b>{title}</b>\n\nএই লিংক থেকে আরও কিছু নিতে চাও?\n<i>(✅ = নেওয়া হয়ে গেছে)</i>",
 "all_done": "🎉 <b>{title}</b>\n\nসব কোয়ালিটি ও অডিও নেওয়া হয়েছে!\nনতুন কিছু চাইলে আরেকটা লিংক পাঠাও।",
 "btn_video": "🎬 ভিডিও", "btn_audio": "🎵 অডিও (MP3)", "btn_thumb": "🖼 থাম্বনেইল",
 "btn_auto": "⭐ Auto (সেরা সম্ভব)", "btn_back": "⬅️ ফিরে যাও",
 "queued": "⏳ লাইনে আছো... আগের ডাউনলোড শেষ হলেই শুরু হবে।",
 "starting": "⬇️ ডাউনলোড শুরু হচ্ছে...",
 "progress": "⬇️ <b>ডাউনলোড হচ্ছে</b>\n{bar} {pct}\n⚡ {speed} · ⏳ {eta}",
 "uploading": "📤 Telegram-এ আপলোড হচ্ছে...",
 "cancelled": "❌ বাতিল করা হয়েছে।",
 "retry_lower": "🔄 অন্য পদ্ধতিতে আবার চেষ্টা চলছে ({n})...",
 "busy": "⏳ তোমার একটি ডাউনলোড চলছে। শেষ হওয়া পর্যন্ত অপেক্ষা করো।",
 "expired": "⌛ এই বাটনের সময় শেষ। লিংকটি আবার পাঠাও।",
 "limit": "🚦 আজকের ডাউনলোড সীমা ({n}টি) শেষ। কাল আবার চেষ্টা করো।",
 "banned": "🚫 তোমার অ্যাকাউন্ট ব্যবহারের অনুমতি নেই।",
 "maint": "🛠 বট এখন রক্ষণাবেক্ষণে আছে। একটু পরে আবার চেষ্টা করো।",
 "too_big": "📦 ফাইলটি খুব বড় (সর্বোচ্চ {mb} MB পর্যন্ত নেওয়া যায়)। কম কোয়ালিটি বা অডিও চেষ্টা করো।",
 "big_alert": "🔒 এই কোয়ালিটির ফাইল প্রায় {size} — Telegram বট সর্বোচ্চ {mb} MB পাঠাতে পারে। কম কোয়ালিটি বেছে নাও।",
 "thumb_fail": "থাম্বনেইল পাওয়া যায়নি।",
 "err_bot": "🤖 সাইট সাময়িকভাবে সার্ভারকে আটকেছে। বট নিজে অন্য পদ্ধতিতেও চেষ্টা করেছে। অ্যাডমিনকে জানানো হয়েছে — একটু পরে আবার চেষ্টা করো।",
 "err_private": "🔐 কনটেন্টটি প্রাইভেট বা লগইন-সুরক্ষিত। শুধু পাবলিক লিংক সমর্থিত।",
 "err_age": "🔞 এই ভিডিওটি বয়স-সীমাবদ্ধ (লগইন লাগে), তাই ডাউনলোড করা যাচ্ছে না।",
 "err_unsupported": "❓ এই লিংক থেকে ভিডিও পাওয়া যায়নি। সরাসরি ভিডিও/পোস্টের লিংক দাও।",
 "err_unavailable": "🚫 ১০+ পদ্ধতিতে চেষ্টা করেও ভিডিওটি পাওয়া গেল না। ভিডিওটি সত্যিই মুছে গেছে/প্রাইভেট হতে পারে। লিংকটি ব্রাউজারে খুলে দেখো, তারপর আবার চেষ্টা করো।",
 "err_format": "🎞 এই কোয়ালিটি এখন পাওয়া যাচ্ছে না। অন্য কোয়ালিটি বা ⭐ Auto বেছে নাও।",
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
 "b_lang": "🌍 Language", "b_support": "📞 সাপোর্ট", "b_home": "🏠 মেনু", "b_admin": "🛠 Admin Panel",
 "b_verify": "✅ Verify", "b_join": "📢 Join", "b_cancel": "❌ Cancel",
 "dur_unknown": "অজানা",
 "err_login": "🔐 এই সাইট ভিডিওটির জন্য লগইন চাইছে। অ্যাডমিনকে জানানো হয়েছে — কিছুক্ষণ পর আবার চেষ্টা করো।",
 "tier_low": "📉 Low", "tier_orig": "🎞 Original", "tier_2k": "🖥 2K", "tier_4k": "💎 4K",
 "src_note": "📺 সোর্সে সর্বোচ্চ {h}p আছে — সেটাই দেওয়া হলো",
 "link_big": "📦 <b>{title}</b>\n\nফাইলটি <b>{size}</b> — Telegram বট এত বড় ফাইল সরাসরি পাঠাতে পারে না।\n\n⬇️ নিচের বাটনে চেপে সরাসরি ডাউনলোড করো (লিংক {mins} মিনিট সচল)।",
 "btn_dl_link": "⬇️ ডাউনলোড করো ({size})", "btn_split": "✂️ Telegram-এ পার্ট করে পাঠাও",
 "splitting": "✂️ ফাইল {n} ভাগে ভাগ করা হচ্ছে...",
 "split_done": "✅ {n}টি পার্ট পাঠানো হয়েছে। সব পার্ট নামিয়ে পরপর চালালেই হবে।",
 "split_fail": "❌ পার্ট করা যায়নি। ডাউনলোড লিংক ব্যবহার করো।",
 "file_gone": "⌛ ফাইলটির সময় শেষ হয়ে গেছে। আবার ডাউনলোড করো।",
 "cached": "⚡ আগে নেওয়া ফাইল — সঙ্গে সঙ্গে পাঠানো হচ্ছে...",
},
"en": {
 "welcome": "Hello, {name}! 👋\n\n🎬 Welcome to <b>GTS Media Downloader</b>!\n\nDownload <b>videos (up to 4K) and audio</b> from any site link — YouTube, TikTok, Facebook, Instagram, X, Reddit and hundreds more.\n\n✨ <b>Super simple</b>\n1️⃣ Copy a video link\n2️⃣ Paste it here\n3️⃣ Tap 📉 Low / 🎞 Original / 🖥 2K / 💎 4K / 🎵 Audio\n\n👇 Send a link now!",
 "help": (
  "📖 <b>GTS Media Downloader — Full Guide</b>\n\n"
  "<b>🚀 How to use (3 steps)</b>\n"
  "1️⃣ Copy the <b>full link</b> (https://...) of any video and paste it here\n"
  "2️⃣ The bot shows the video's <b>original thumbnail, title and length</b> with quality buttons\n"
  "3️⃣ Tap one — the file arrives in the chat\n\n"
  "<b>🎬 Video quality</b>\n"
  "📉 <b>Low</b> — small & fast (≈360p)\n"
  "🎞 <b>Original</b> — HD, best playable (up to ≈1080p)\n"
  "🖥 <b>2K</b> (1440p) · 💎 <b>4K</b> (2160p)\n"
  "• You always get the best quality the video really has — if it has no 2K/4K you get the closest best.\n"
  "• Each button shows an approximate file size.\n"
  "• Files over {mb} MB cannot go through Telegram directly — the bot gives you a <b>download link</b> (or sends it in parts).\n\n"
  "<b>🎵 Audio</b>\nOnly the sound as MP3 (with cover art).\n\n"
  "<b>🔁 Several things from one link</b>\nAfter each download the remaining options appear again (✅ = done). No need to paste the link again.\n\n"
  "<b>⏹ Cancel</b>\nTap <b>❌ Cancel</b> while a download is running.\n\n"
  "<b>⚠️ Good to know</b>\n"
  "• Public videos only (no private / DRM / live)\n"
  "• One download at a time\n"
  "• You can forward a whole message that contains a link\n\n"
  "<b>📌 Commands</b>\n/start — start · /help — this guide\n/mystats — my downloads · /language — language\n/cancel — cancel current action\n\n"
  "<b>🆘 Problems?</b>\nCheck the link is complete, try again in a minute, or tap 📞 Support in the menu."),
 "sites": "🌐 <b>Supported sites</b>\n\nThe bot now accepts links from <b>almost any site</b> (1000+):\n\n▶️ YouTube · 🎵 TikTok · 📘 Facebook · 📸 Instagram · 🐦 X (Twitter)\n👽 Reddit · 📌 Pinterest · 🎞 Vimeo · Dailymotion · Twitch\n🎧 SoundCloud · Threads · Snapchat · Likee · 🦋 Bluesky\n📺 Rumble · Streamable · Bilibili · Tumblr · OK.ru ... and many more\n\n⚠️ Private, login-protected or DRM content will not work.",
 "gate": "🔒 <b>Please join the channel(s) below</b>, then tap <b>✅ Verify</b>.",
 "verify_ok": "✅ Verified! Now send a link.",
 "verify_fail": "You have not joined all channels yet.",
 "no_link": "🔗 No link found. Paste the <b>full link</b> (https://...) of the video.",
 "analyzing": "🔎 Checking the link...",
 "bad_host": "❌ That is not a valid public link. Send the full video link (https://...).",
 "live": "📡 Live streams cannot be downloaded. Try again after the stream ends.",
 "too_long": "⏱ This video is too long (max {m} minutes). Try audio or a shorter video.",
 "card": "🎬 <b>{title}</b>\n{uploader}⏱ {duration} · 🌐 {platform}\n\n👇 Choose quality",
 "quality_title": "🎬 <b>Choose quality</b>\n{title}\n\n🔒 = file over {mb} MB (cannot be sent)",
 "more": "✅ <b>{title}</b>\n\nWant anything else from this link?\n<i>(✅ = already done)</i>",
 "all_done": "🎉 <b>{title}</b>\n\nAll qualities and audio are done!\nSend another link for something new.",
 "btn_video": "🎬 Video", "btn_audio": "🎵 Audio (MP3)", "btn_thumb": "🖼 Thumbnail",
 "btn_auto": "⭐ Auto (best that fits)", "btn_back": "⬅️ Back",
 "queued": "⏳ You're in the queue... starting as soon as a slot is free.",
 "starting": "⬇️ Starting download...",
 "progress": "⬇️ <b>Downloading</b>\n{bar} {pct}\n⚡ {speed} · ⏳ {eta}",
 "uploading": "📤 Uploading to Telegram...",
 "cancelled": "❌ Cancelled.",
 "retry_lower": "🔄 Retrying with another method ({n})...",
 "busy": "⏳ You already have a download in progress. Please wait for it to finish.",
 "expired": "⌛ This button has expired. Please send the link again.",
 "limit": "🚦 Daily download limit ({n}) reached. Try again tomorrow.",
 "banned": "🚫 You are not allowed to use this bot.",
 "maint": "🛠 The bot is under maintenance. Please try again shortly.",
 "too_big": "📦 This file is too large (max {mb} MB can be fetched). Try a lower quality or audio.",
 "big_alert": "🔒 This quality is about {size} — Telegram bots can send up to {mb} MB. Choose a lower quality.",
 "thumb_fail": "No thumbnail found.",
 "err_bot": "🤖 The site is temporarily blocking this server. The bot already tried other methods. The admin has been notified — try again shortly.",
 "err_private": "🔐 This content is private or login-protected. Only public links are supported.",
 "err_age": "🔞 This video is age-restricted (login required) and cannot be downloaded.",
 "err_unsupported": "❓ No video found at this link. Send a direct video/post link.",
 "err_unavailable": "🚫 Could not get this video even after 10+ methods. It may really be deleted/private. Open the link in a browser to check, then try again.",
 "err_format": "🎞 This quality is not available right now. Pick another quality or ⭐ Auto.",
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
 "b_lang": "🌍 Language", "b_support": "📞 Support", "b_home": "🏠 Menu", "b_admin": "🛠 Admin Panel",
 "b_verify": "✅ Verify", "b_join": "📢 Join", "b_cancel": "❌ Cancel",
 "dur_unknown": "unknown",
 "err_login": "🔐 This site asks for a login for this video. The admin has been notified — try again later.",
 "tier_low": "📉 Low", "tier_orig": "🎞 Original", "tier_2k": "🖥 2K", "tier_4k": "💎 4K",
 "src_note": "📺 The source has {h}p at most — that is what you got",
 "link_big": "📦 <b>{title}</b>\n\nThis file is <b>{size}</b> — Telegram bots cannot send files this large directly.\n\n⬇️ Tap the button below to download it directly (link valid for {mins} min).",
 "btn_dl_link": "⬇️ Download ({size})", "btn_split": "✂️ Send in parts via Telegram",
 "splitting": "✂️ Splitting the file into {n} parts...",
 "split_done": "✅ {n} parts sent. Download all parts and play them one after another.",
 "split_fail": "❌ Could not split the file. Please use the download link.",
 "file_gone": "⌛ This file has expired. Please download it again.",
 "cached": "⚡ Already downloaded before — sending instantly...",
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
    """v4: every public site is accepted (yt-dlp knows 1000+). RESTRICT_DOMAINS=1 brings back the old whitelist."""
    if not host:
        return False
    if not RESTRICT_DOMAINS:
        return True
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
    """Best MP3 bitrate that still fits Telegram's upload limit (longer audio -> 128k + download link)."""
    if not duration:
        return 128
    for k in (192, 160, 128, 96):
        if duration * k * 1000 / 8 * 1.03 <= MAX_UPLOAD_BYTES:
            return k
    return 128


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
    # v4: Telegram file_id cache -> the same video + quality is re-sent instantly without touching YouTube again
    sql("""CREATE TABLE IF NOT EXISTS file_cache (
        key TEXT PRIMARY KEY, file_id TEXT NOT NULL, send_type TEXT NOT NULL, height INTEGER DEFAULT 0,
        created_at TIMESTAMPTZ DEFAULT NOW())""")
    sql("DELETE FROM file_cache WHERE created_at < NOW() - INTERVAL '90 days'")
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


def cache_get(key):
    return sql("SELECT file_id, send_type, height FROM file_cache WHERE key=%s", (key,), fetch="one")


def cache_put(key, file_id, send_type, height):
    sql("INSERT INTO file_cache(key,file_id,send_type,height) VALUES(%s,%s,%s,%s) "
        "ON CONFLICT(key) DO UPDATE SET file_id=EXCLUDED.file_id, send_type=EXCLUDED.send_type, "
        "height=EXCLUDED.height, created_at=NOW()", (key, file_id, send_type, int(height or 0)))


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
# Extra DB helpers (admin)
# =====================================================================
def recent_users(limit=10):
    return sql("SELECT user_id, first_name, username FROM users ORDER BY joined_at DESC LIMIT %s",
               (limit,), fetch="all")


def banned_users(limit=30):
    return sql("SELECT user_id, first_name, username FROM users WHERE COALESCE(banned,0)=1 "
               "ORDER BY last_seen DESC LIMIT %s", (limit,), fetch="all")


def find_user(q):
    q = (q or "").strip().lstrip("@")
    if q.isdigit():
        return sql("SELECT * FROM users WHERE user_id=%s", (int(q),), fetch="one")
    return sql("SELECT * FROM users WHERE LOWER(username)=LOWER(%s) LIMIT 1", (q,), fetch="one")


# =====================================================================
# Telegram helpers
# =====================================================================
async def send(context, chat_id, text, markup=None, html_mode=True, **kw):
    return await context.bot.send_message(
        chat_id, text, reply_markup=markup,
        parse_mode=ParseMode.HTML if html_mode else None,
        link_preview_options=NO_PREVIEW, **kw)


async def safe_edit(target, text, markup=None, html_mode=True):
    """Edit a TEXT message, ignoring 'not modified' & similar noise."""
    try:
        await target.edit_text(text, reply_markup=markup,
                               parse_mode=ParseMode.HTML if html_mode else None,
                               link_preview_options=NO_PREVIEW)
        return True
    except TelegramError as exc:
        if "not modified" not in str(exc).lower():
            log.debug("edit failed: %s", exc)
        return False


async def smart_edit(context, message, text, markup=None):
    """Works for BOTH text messages and photo/video messages (the old code silently failed on photos)."""
    if message is None:
        return False
    if message.text is not None:
        return await safe_edit(message, text, markup)
    if len(text) <= 1000:
        try:
            await message.edit_caption(caption=text, reply_markup=markup, parse_mode=ParseMode.HTML)
            return True
        except TelegramError as exc:
            if "not modified" in str(exc).lower():
                return False
    try:
        await message.delete()
    except TelegramError:
        pass
    await send(context, message.chat_id, text, markup)
    return True


async def safe_answer(q, text=None, alert=False):
    # After Render wakes from sleep, old callback queries expire — never crash on that.
    try:
        await q.answer(text, show_alert=alert)
    except TelegramError:
        pass


class CB:
    """A callback query can be answered only ONCE. The old code answered first and then tried to show
    alerts ('busy', 'limit', 'expired'...) — Telegram dropped those, so users saw nothing."""
    def __init__(self, q):
        self.q, self.done = q, False

    async def answer(self, text=None, alert=False):
        if self.done:
            return
        self.done = True
        await safe_answer(self.q, text, alert)


def main_keyboard(lang, admin=False):
    rows = [
        [Btn(t(lang, "b_guide"), callback_data="guide"), Btn(t(lang, "b_sites"), callback_data="sites")],
        [Btn(t(lang, "b_stats"), callback_data="mystats"), Btn(t(lang, "b_lang"), callback_data="lang")],
    ]
    support = setting("support_url")
    if support.startswith(("https://", "http://")):
        rows.append([Btn(t(lang, "b_support"), url=support)])
    if admin:                                   # only admins ever see this button
        rows.append([Btn(t(lang, "b_admin"), callback_data="admin:home")])
    return Markup(rows)


def home_button(lang):
    return Markup([[Btn(t(lang, "b_home"), callback_data="home")]])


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
            # Misconfigured channel (bot not admin / removed). Do NOT lock every user out because of it:
            # let the user through and tell the admin once per hour.
            log.error("Membership check failed for %s: %s", ch["chat_id"], exc)
            key = ch["chat_id"]
            if now - _ADMIN_WARNED.get(key, 0) > 3600:
                _ADMIN_WARNED[key] = now
                await notify_admins(
                    context,
                    f"⚠️ চ্যানেল <b>{esc(ch['title'] or '')}</b> (<code>{esc(str(key))}</code>) চেক করা যাচ্ছে না, "
                    f"তাই এই চ্যানেলের Join-চেক সাময়িক বন্ধ।\nবটকে ওই চ্যানেলের <b>Admin</b> বানাও।\n"
                    f"<i>{esc(str(exc))[:150]}</i>")
            continue
    _MEMBER_OK[user_id] = now + 300
    return True


def join_gate_markup(lang):
    rows = []
    for ch in channels():
        url = ch["join_url"] or ""
        if url.startswith(("https://", "http://")):
            rows.append([Btn(f"{t(lang, 'b_join')} {ch['title'] or 'Channel'}", url=url)])
    rows.append([Btn(t(lang, "b_verify"), callback_data="verify")])
    return Markup(rows)


async def show_join_gate(context, chat_id, lang):
    await send(context, chat_id, t(lang, "gate"), join_gate_markup(lang))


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


async def send_welcome(context, chat_id, user, lang, as_user=False):
    custom = setting("welcome_text")
    name = user.first_name or ("বন্ধু" if lang == "bn" else "friend")
    text = custom.replace("{name}", esc(name)) if custom else t(lang, "welcome", name=esc(name))
    photo = setting("welcome_photo")
    kb = main_keyboard(lang, admin=is_admin(user.id) and not as_user)
    if photo:
        try:
            if len(text) <= 1000:
                await context.bot.send_photo(chat_id, photo, caption=text, reply_markup=kb,
                                             parse_mode=ParseMode.HTML)
                return
            await context.bot.send_photo(chat_id, photo)
        except TelegramError:
            log.exception("Welcome photo failed")
    await send(context, chat_id, text, kb)


# =====================================================================
# yt-dlp layer (v4)  —  strategy based extraction, never gives up after one failure
# =====================================================================
JOBS = {}                      # job_id -> {"cancel": bool}
ACTIVE_USERS = set()
DL_SEM = asyncio.Semaphore(MAX_CONCURRENT)   # limits parallel downloads (free-tier RAM)

# Link cache (global, survives between buttons, 6 hours)
LINKS = OrderedDict()
LINK_TTL = 6 * 3600
LINK_MAX = 150

# Big files that cannot go through Telegram are handed out as a temporary download link
FILES = {}                     # token -> {"path": Path, "name": str, "size": int, "ts": float}

# Video quality choices. "orig" = best HD that plays inline in Telegram; 2k / 4k always offered.
TIERS = {"low": 360, "orig": 1080, "2k": 1440, "4k": 2160}
TIER_ORDER = ("low", "orig", "2k", "4k")
TIER_ICON = {"low": "📉", "orig": "🎞", "2k": "🖥", "4k": "💎"}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
POT_PROC = None
POT_READY = False


def put_link(rec):
    now = time.time()
    for k in [k for k, v in LINKS.items() if now - v["ts"] > LINK_TTL]:
        LINKS.pop(k, None)
    token = secrets.token_hex(4)
    rec["ts"], rec["done"] = now, set()
    LINKS[token] = rec
    while len(LINKS) > LINK_MAX:
        LINKS.popitem(last=False)
    return token


def get_link(token):
    return LINKS.get(token)


def is_youtube(url):
    h = host_of(url)
    return any(h == d or h.endswith("." + d) for d in YOUTUBE_DOMAINS)


def is_public_url(url):
    """SSRF guard: only http(s) links that point to the public internet."""
    try:
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        for _fam, _t, _p, _c, sa in socket.getaddrinfo(u.hostname, None):
            ip = ipaddress.ip_address(sa[0].split("%")[0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                    or ip.is_multicast or ip.is_unspecified):
                return False
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- strategies
def strategies(url):
    """Ordered list of ways to talk to the site. The bot walks down the list until one works.
    (client / cookies / proxy). YouTube blocks datacenter IPs, so every combination is tried before giving up."""
    yt = is_youtube(url)
    ck = bool(COOKIES_FILE)
    if yt:
        combos = []
        if ck:
            combos += [(None, True), (("tv",), True), (("web_safari",), True), (("mweb",), True)]
        combos += [(None, False), (("android_vr",), False), (("tv",), False), (("web_safari",), False),
                   (("mweb",), False), (("ios",), False), (("web_embedded",), False)]
    else:
        combos = [(None, True), (None, False)] if ck else [(None, False)]
    if PROXIES:
        proxy_order = (PROXIES + [None]) if yt else ([None] + PROXIES)
    else:
        proxy_order = [None]
    out = []
    for p in proxy_order:
        for client, use_ck in (combos[:7] if len(proxy_order) > 1 else combos):
            st = {"client": list(client) if client else None, "cookies": use_ck, "proxy": p}
            if st not in out:
                out.append(st)
    return out[:14]


def strategy_name(st):
    parts = [("yt:" + ",".join(st["client"])) if st.get("client") else "default"]
    if st.get("cookies"):
        parts.append("cookies")
    if st.get("proxy"):
        parts.append("proxy")
    return "+".join(parts)


def base_opts(st=None):
    st = st or {}
    o = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "socket_timeout": 25, "retries": 5, "fragment_retries": 8, "extractor_retries": 2,
        "file_access_retries": 3, "restrictfilenames": True, "concurrent_fragment_downloads": 4,
        "http_chunk_size": 10 * 1024 * 1024,      # chunked requests avoid YouTube throttling
        "geo_bypass": True,
        "source_address": "0.0.0.0",              # force IPv4 (IPv6 datacenter ranges are blocked more often)
    }
    ex = {}
    if st.get("client"):
        ex["youtube"] = {"player_client": list(st["client"])}
    if POT_READY:
        ex["youtubepot-bgutilhttp"] = {"base_url": [POT_URL]}
    if ex:
        o["extractor_args"] = ex
    if st.get("proxy"):
        o["proxy"] = st["proxy"]
        o.pop("source_address", None)
    if st.get("cookies") and COOKIES_FILE:
        o["cookiefile"] = COOKIES_FILE
    return o


# ---------------------------------------------------------------- analysis
def _fmt_size(f, duration):
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:
        size = f["tbr"] * 125 * duration
    return size


def thumb_candidates(info):
    """The uploader's OWN thumbnail first (YouTube maxres = the thumbnail the creator set), then the rest."""
    c = []
    if str(info.get("extractor_key") or "").lower().startswith("youtube") and info.get("id"):
        vid = info["id"]
        c += [f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg",
              f"https://i.ytimg.com/vi/{vid}/sddefault.jpg",
              f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"]
    ths = [x for x in (info.get("thumbnails") or []) if x.get("url")]
    ths.sort(key=lambda x: ((x.get("preference") or 0), (x.get("width") or 0) * (x.get("height") or 0)), reverse=True)
    is_webp = lambda u: u.lower().split("?")[0].endswith(".webp")
    c += [x["url"] for x in ths if not is_webp(x["url"])]
    if info.get("thumbnail"):
        c.append(info["thumbnail"])
    c += [x["url"] for x in ths]
    seen, out = set(), []
    for u in c:
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def summarize(info):
    """Reduce yt-dlp info to what the bot needs: quality buckets (best format + size), thumbnail candidates."""
    if info.get("_type") == "playlist" and info.get("entries"):
        first = next((e for e in info["entries"] if e), None)
        if first:
            info = first
    duration = info.get("duration") or 0
    fmts = info.get("formats") or []
    has_v = lambda f: f.get("vcodec") not in (None, "none")
    has_a = lambda f: f.get("acodec") not in (None, "none")

    audio_sizes = [_fmt_size(f, duration) for f in fmts if has_a(f) and not has_v(f)]
    best_audio = max([s for s in audio_sizes if s] or [0])

    buckets, scores = {}, {}
    vertical = None
    for f in fmts:
        if not has_v(f) or f.get("format_note") == "storyboard" or f.get("ext") == "mhtml":
            continue
        w, h = f.get("width"), f.get("height")
        if not h:
            continue
        if vertical is None and w:
            vertical = h > w
        short = min(w, h) if w else h               # vertical videos (1080x1920) count as 1080p
        b = next((q for q in QUALITY_LADDER if abs(short - q) / q < 0.12), None)
        if not b:
            continue
        size = _fmt_size(f, duration)
        total = (size + (0 if has_a(f) else best_audio)) if size else None
        avc = str(f.get("vcodec") or "").startswith("avc1")
        score = ((1 if (avc and b <= 1080) else 0), f.get("tbr") or 0)
        if b not in buckets or score > scores[b]:
            scores[b] = score
            buckets[b] = {"size": total}
    if vertical is None and info.get("width") and info.get("height"):
        vertical = info["height"] > info["width"]

    return {
        "title": (info.get("title") or "Media")[:180],
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": duration,
        "thumb_urls": thumb_candidates(info),
        "is_live": bool(info.get("is_live")),
        "buckets": dict(sorted(buckets.items())),
        "vertical": bool(vertical),
        "ckey": (f"{info.get('extractor_key')}:{info.get('id')}" if info.get("id") and info.get("extractor_key") else None),
    }


NO_RETRY_KEYS = ("err_private", "err_drm", "err_unsupported", "err_geo")


def ydl_info(url):
    """Analyse a link. Walks through every strategy (clients / cookies / proxy) before giving up."""
    last = None
    for st in strategies(url):
        opts = base_opts(st)
        opts["skip_download"] = True
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                rec = summarize(ydl.extract_info(url, download=False))
            rec["strategy"] = st
            log.info("Analyze OK via %s", strategy_name(st))
            return rec
        except Exception as exc:
            last = exc
            log.info("Analyze failed via %s: %s", strategy_name(st), str(exc)[:200])
            if friendly_error_key(exc) in NO_RETRY_KEYS:
                break
    raise last


def tier_pick(rec, tier):
    """(height, size) that this tier will really deliver for this video (best available up to the tier's cap)."""
    bk = rec["buckets"]
    if not bk:
        return None, None
    cap = TIERS[tier]
    ok = [h for h in bk if h <= cap]
    h = max(ok) if ok else min(bk)
    return h, bk[h].get("size")


def format_selector(tier, vertical):
    """yt-dlp format string with many fallbacks, so 'Requested format is not available' can't happen."""
    cap = TIERS[tier]
    h = int(cap * 16 / 9) if vertical else cap
    lim = f"[filesize<?{MAX_FILE_BYTES // 1048576}M][filesize_approx<?{MAX_FILE_BYTES // 1048576}M]"
    pref = f"bv*[height<={h}][vcodec^=avc1]{lim}+ba[ext=m4a]/" if cap <= 1080 else ""
    tail = "wv*+wa/w/" if tier == "low" else ""
    return (f"{pref}bv*[height<={h}]{lim}+ba/b[height<={h}]{lim}/"
            f"bv*[height<={h}]+ba/b[height<={h}]/{tail}bv*+ba/b/best")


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


def download_media(url, kind, tier, rec, job, on_progress, on_retry):
    """Download with automatic fallbacks: other strategy (client/cookies/proxy), then a lower resolution if the
    file is too big. Raises the LAST real error only when everything failed."""
    def hook(d):
        if JOBS.get(job, {}).get("cancel"):
            raise yt_dlp.utils.DownloadCancelled("cancelled by user")
        if d.get("status") == "downloading":
            on_progress(d)

    first = rec.get("strategy")
    sts = ([first] if first else []) + [s for s in strategies(url) if s != first]
    sts = sts[:10]
    last, too_big = None, False

    for si, st in enumerate(sts):
        if si > 0:
            on_retry(si + 1)
        opts = base_opts(st)
        opts.update(outtmpl=str(DOWNLOAD_DIR / f"{job}.%(ext)s"), max_filesize=MAX_FILE_BYTES,
                    progress_hooks=[hook], merge_output_format="mp4/mkv")
        tiers_to_try = [tier] if kind != "audio" else [None]
        while tiers_to_try:
            tr = tiers_to_try.pop(0)
            cleanup_job(job)
            if kind == "audio":
                opts.update(format="bestaudio/best/ba/b", postprocessors=[
                    {"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                     "preferredquality": str(audio_kbps(rec["duration"]))},
                    {"key": "FFmpegMetadata"},
                ])
            else:
                opts["format"] = format_selector(tr, rec.get("vertical"))
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
            except yt_dlp.utils.DownloadCancelled:
                raise
            except Exception as exc:
                last = exc
                m = str(exc).lower()
                log.info("Download failed via %s: %s", strategy_name(st), str(exc)[:200])
                if "max-filesize" in m or "larger than" in m:
                    too_big = True
                    lower = [k for k in reversed(TIER_ORDER) if TIERS[k] < TIERS.get(tr, 0)]
                    if lower and kind != "audio":
                        tiers_to_try.insert(0, lower[0])
                        continue
                    raise TooBig()
                if friendly_error_key(exc) in NO_RETRY_KEYS:
                    raise
                break                                     # try the next strategy
            if isinstance(info, dict) and info.get("_type") == "playlist" and info.get("entries"):
                info = next((e for e in info["entries"] if e), info)
            path = find_output(job, kind)
            if path:
                log.info("Download OK via %s (%s)", strategy_name(st), human_size(path.stat().st_size))
                return path, info
            # yt-dlp skipped the file silently (bigger than max_filesize) -> go one tier down
            too_big = True
            lower = [k for k in reversed(TIER_ORDER) if TIERS[k] < TIERS.get(tr, 0)]
            if lower and kind != "audio":
                tiers_to_try.insert(0, lower[0])
                continue
            raise TooBig()
    if last:
        raise last
    raise TooBig() if too_big else RuntimeError("download failed")


def friendly_error_key(exc):
    m = str(exc).lower()
    if "confirm your age" in m or "age-restricted" in m or "age restricted" in m or "inappropriate for some users" in m:
        return "err_age"
    if any(x in m for x in ("not a bot", "rate-limited by youtube", "http error 429", "too many requests",
                            "po token", "http error 403", "sabr")):
        return "err_bot"
    if "drm" in m:
        return "err_drm"
    if "requested format is not available" in m or "format is not available" in m:
        return "err_format"
    if any(x in m for x in ("private video", "this video is private", "members-only", "members only",
                            "join this channel", "available to this channel's members")):
        return "err_private"
    if any(x in m for x in ("login required", "log in", "sign in", "requires authentication", "cookies",
                            "rate-limit reached", "empty media response", "use --cookies")):
        return "err_login"
    if "unsupported url" in m or "no video formats" in m or "no video could be found" in m \
            or "there is no video" in m:
        return "err_unsupported"
    if any(x in m for x in ("not available in your country", "geo restrict", "geo-restrict", "your country")):
        return "err_geo"
    if any(x in m for x in ("video unavailable", "this video is not available", "has been removed",
                            "has been deleted", "account has been terminated", "no longer available",
                            "does not exist", "http error 404", "content isn't available",
                            "this content is not available", "is unavailable")):
        return "err_unavailable"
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


# ---------------------------------------------------------------- images (thumbnails)
def _ffmpeg_image(data, vf=None, q=2):
    cmd = ["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-frames:v", "1"]
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-q:v", str(q), "-f", "mjpeg", "pipe:1"]
    try:
        r = subprocess.run(cmd, input=data, capture_output=True, timeout=30)
        return r.stdout if r.returncode == 0 and r.stdout else None
    except Exception:
        return None


def make_thumb320(data):
    """Telegram thumbnail for audio/video: JPEG, max 320px, under 200 KB."""
    for q in (4, 8, 14):
        out = _ffmpeg_image(data, "scale='min(320,iw)':-2", q)
        if out and len(out) <= 200 * 1024:
            return out
    return None


async def fetch_thumbnail(cands):
    """Download the first working candidate (original thumbnail first). Returns JPEG/PNG bytes or None."""
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as client:
        for u in cands[:8]:
            try:
                r = await client.get(u)
            except Exception:
                continue
            ct = r.headers.get("content-type", "")
            if r.status_code != 200 or not ct.startswith("image/") or len(r.content) < 1500:
                continue
            data = r.content
            if "webp" in ct or data[:4] == b"RIFF" or len(data) > 9 * 1024 * 1024:
                data = await asyncio.to_thread(_ffmpeg_image, data) or data
            return data
    return None


# ---------------------------------------------------------------- audio names
def short_title(title, n=42):
    t_ = re.sub(r"#\S+", "", title or "")
    t_ = re.sub(r"\s+", " ", t_).strip(" -–—|:·•")
    if not t_:
        return "Audio"
    if len(t_) <= n:
        return t_
    cut = t_[:n]
    if " " in cut and not t_[n].isspace():
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" -–—|:·•,.") + "…"


def audio_display_name(title, bot_name=""):
    """—͟͞͞𝑮𝑻𝑺→ <short title>   (or the bot name when AUDIO_NAME_MODE=bot)."""
    base = f"@{bot_name}" if (AUDIO_NAME_MODE == "bot" and bot_name) else short_title(title)
    return (AUDIO_PREFIX + base).strip()


def audio_filename(name):
    return re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name).strip()[:100] + ".mp3"


# ---------------------------------------------------------------- big files: link / split
def served_total():
    return sum(v["size"] for v in FILES.values())


def purge_served(force_free=0):
    """Delete expired big files; if force_free > 0 also drop the oldest until that much space is available."""
    now = time.time()
    for tok in [k for k, v in FILES.items() if now - v["ts"] > FILE_LINK_TTL or not v["path"].exists()]:
        v = FILES.pop(tok)
        try:
            v["path"].unlink()
        except OSError:
            pass
    while force_free and FILES and served_total() + force_free > SERVED_BUDGET:
        tok = min(FILES, key=lambda k: FILES[k]["ts"])
        v = FILES.pop(tok)
        try:
            v["path"].unlink()
        except OSError:
            pass


def register_file(path, name):
    size = path.stat().st_size
    purge_served(force_free=size)
    tok = secrets.token_urlsafe(18)
    dest = SERVED_DIR / f"{tok}{path.suffix.lower()}"
    shutil.move(str(path), str(dest))
    FILES[tok] = {"path": dest, "name": name, "size": size, "ts": time.time()}
    return tok


def probe_duration(path):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                           capture_output=True, text=True, timeout=60)
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def split_file(path, limit, workdir):
    """Cut a media file into parts that each fit under `limit` bytes (stream copy: no quality loss, fast)."""
    size = path.stat().st_size
    dur = probe_duration(path)
    if not dur:
        return []
    n = max(2, int(size / (limit * 0.9)) + 1)
    workdir.mkdir(parents=True, exist_ok=True)
    stem, suffix = path.stem, path.suffix
    for _ in range(4):
        for old in workdir.glob(f"{stem}.part*{suffix}"):
            old.unlink(missing_ok=True)
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(path), "-map", "0:v?", "-map", "0:a?",
               "-c", "copy", "-f", "segment", "-segment_time", f"{dur / n:.2f}", "-reset_timestamps", "1",
               str(workdir / f"{stem}.part%03d{suffix}")]
        try:
            subprocess.run(cmd, capture_output=True, timeout=1800, check=True)
        except Exception:
            return []
        parts = sorted(workdir.glob(f"{stem}.part*{suffix}"))
        if parts and all(p.stat().st_size <= limit for p in parts):
            return parts
        n = int(n * 1.4) + 1
    return []


# ---------------------------------------------------------------- yt-dlp helper processes
def start_pot_server():
    """Optional YouTube PO-token helper (installed by the Dockerfile). It makes the 'web' clients work from datacenters."""
    global POT_PROC, POT_READY
    if not POT_SERVER:
        return
    main_js = Path(os.getenv("POT_DIR", "/opt/pot")) / "build" / "main.js"
    node = shutil.which("node")
    if not (node and main_js.exists()):
        log.info("PO-token server not installed (optional).")
        return
    try:
        POT_PROC = subprocess.Popen([node, str(main_js), "--port", POT_URL.rsplit(":", 1)[-1]],
                                    cwd=str(main_js.parent.parent),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(20):
            time.sleep(0.5)
            try:
                r = httpx.get(POT_URL + "/ping", timeout=2)
                if r.status_code == 200:
                    POT_READY = True
                    break
            except Exception:
                pass
        log.info("PO-token server %s", "READY" if POT_READY else "started but not answering")
    except Exception:
        log.exception("Could not start PO-token server")


def ytdlp_version():
    return getattr(yt_dlp.version, "__version__", "?")


def update_ytdlp_blocking():
    """pip-update yt-dlp. Returns (old, new)."""
    from importlib import metadata
    try:
        old = metadata.version("yt-dlp")
    except Exception:
        old = ytdlp_version()
    _pip_update_ytdlp(240)
    try:
        metadata.distribution("yt-dlp")          # refresh
        new = metadata.version("yt-dlp")
    except Exception:
        new = old
    return old, new


# =====================================================================
# Core user flow:  link -> card (original thumbnail + title) -> quality / audio -> options again
# =====================================================================
def tier_label(lang, rec, tier):
    h, size = tier_pick(rec, tier)
    cap = TIERS[tier]
    s = t(lang, f"tier_{tier}")
    if h and (tier in ("low", "orig") or h < cap * 0.88):
        s += f" → {h}p" if tier in ("2k", "4k") else f" · {h}p"
    if size:
        s += f" · ~{human_size(size)}"
    return s


def options_markup(lang, token, rec):
    d = rec["done"]
    mk = lambda k, txt: ("✅ " if k in d else "") + txt
    rows = [
        [Btn(mk("low", tier_label(lang, rec, "low")), callback_data=f"dl:{token}:low"),
         Btn(mk("orig", tier_label(lang, rec, "orig")), callback_data=f"dl:{token}:orig")],
        [Btn(mk("2k", tier_label(lang, rec, "2k")), callback_data=f"dl:{token}:2k"),
         Btn(mk("4k", tier_label(lang, rec, "4k")), callback_data=f"dl:{token}:4k")],
        [Btn(mk("a", t(lang, "btn_audio")), callback_data=f"dl:{token}:a")],
    ]
    return Markup(rows)


def card_text(lang, rec):
    uploader = f"👤 {esc(rec['uploader'])}\n" if rec["uploader"] else ""
    return t(lang, "card", title=esc(rec["title"][:150]), uploader=uploader,
             duration=human_duration(rec["duration"], lang), platform=esc(rec["platform"]))


async def send_options(context, chat_id, lang, token, rec):
    """After any finished action: show what else can be taken from the same link."""
    done_all = {"a", *TIER_ORDER} <= rec["done"]
    key = "all_done" if done_all else "more"
    await send(context, chat_id, t(lang, key, title=esc(rec["title"][:120])), options_markup(lang, token, rec))


async def analyze_link(update, context, lang, url):
    chat_id = update.effective_chat.id
    host = host_of(url)
    if not host_allowed(host) or not await asyncio.to_thread(is_public_url, url):
        await send(context, chat_id, t(lang, "bad_host"))
        return
    status = await send(context, chat_id, t(lang, "analyzing"))
    try:
        rec = await asyncio.wait_for(asyncio.to_thread(ydl_info, url), timeout=300)
    except Exception as exc:
        log.warning("Analyze failed for %s: %s", url, exc)
        key = friendly_error_key(exc)
        await safe_edit(status, t(lang, key))
        await alert_admin_for(context, key, url, exc)
        return
    if rec["is_live"]:
        await safe_edit(status, t(lang, "live"))
        return
    if MAX_DURATION_SEC and rec["duration"] and rec["duration"] > MAX_DURATION_SEC:
        await safe_edit(status, t(lang, "too_long", m=MAX_DURATION_SEC // 60))
        return

    rec["url"] = url
    rec["platform"] = platform_of(url)
    if rec["platform"] == "Other":
        rec["platform"] = host
    rec["thumb"] = await fetch_thumbnail(rec.pop("thumb_urls", []))      # the video's own thumbnail
    token = put_link(rec)
    card = card_text(lang, rec)
    markup = options_markup(lang, token, rec)
    try:
        if rec["thumb"]:
            await context.bot.send_photo(chat_id, rec["thumb"], caption=card[:1024],
                                         parse_mode=ParseMode.HTML, reply_markup=markup)
            await status.delete()
            return
    except TelegramError as exc:
        log.info("Thumbnail card failed (%s); using text card", exc)
    await safe_edit(status, card, markup)


_ALERTED = {}


async def alert_admin_for(context, key, url, exc):
    """Tell the admin (at most once an hour per problem) what to do."""
    if key not in ("err_bot", "err_login", "err_unavailable"):
        return
    if key == "err_unavailable" and not is_youtube(url):
        return
    now = time.time()
    tag = (key, host_of(url))
    if now - _ALERTED.get(tag, 0) < 3600:
        return
    _ALERTED[tag] = now
    tips = {
        "err_bot": "সাইট (সম্ভবত YouTube) এই সার্ভারের IP আটকাচ্ছে। সমাধান (সবচেয়ে কার্যকর আগে):\n"
                   "1️⃣ /cookies দিয়ে cookies.txt দাও (আলাদা একটি YouTube অ্যাকাউন্টের)\n"
                   "2️⃣ PROXY_URL (residential proxy) সেট করো\n3️⃣ /test দিয়ে কোন পদ্ধতি কাজ করছে দেখো",
        "err_login": "সাইটটি লগইন চাইছে। /cookies দিয়ে ওই সাইটে লগইন করা অ্যাকাউন্টের cookies.txt দাও।",
        "err_unavailable": "YouTube বারবার 'unavailable' বলছে — সম্ভবত ফেক ব্লক। /test চালাও, তারপর /cookies দাও।",
    }
    await notify_admins(context, f"⚠️ <b>{esc(host_of(url))}</b>\n<code>{esc(str(exc))[:250]}</code>\n\n{tips[key]}")


async def notify_admins(context, text, markup=None):
    for aid in ADMIN_IDS:
        try:
            await send(context, aid, text, markup)
        except TelegramError:
            pass


# ---------------------------------------------------------------- sending files
def caption_for(rec, kind, height, footer, lang, tier=None):
    title = rec["title"]
    if kind == "audio":
        return f"🎵 {title[:200]}{footer}"
    cap = f"🎬 {title[:180]}" + (f" · {height}p" if height else "")
    if tier in ("2k", "4k") and height and height < TIERS[tier] * 0.88:
        cap += "\n" + t(lang, "src_note", h=height)
    return cap + footer


async def send_cached(context, chat_id, hit, rec, kind, lang, tier, footer):
    cap = caption_for(rec, kind, hit.get("height"), footer, lang, tier)
    if hit["send_type"] == "audio":
        return await context.bot.send_audio(chat_id, hit["file_id"], caption=cap)
    if hit["send_type"] == "video":
        return await context.bot.send_video(chat_id, hit["file_id"], caption=cap, supports_streaming=True)
    return await context.bot.send_document(chat_id, hit["file_id"], caption=cap)


async def send_media_file(context, chat_id, lang, rec, kind, tier, path, info, footer):
    """Upload one file (<= upload limit). Returns (message, send_type, height)."""
    title = rec["title"]
    size_kw = dict(read_timeout=900, write_timeout=900, connect_timeout=30, pool_timeout=60)
    height = int(info.get("height") or 0)
    thumb = None
    if rec.get("thumb"):
        if "thumb320" not in rec:
            rec["thumb320"] = await asyncio.to_thread(make_thumb320, rec["thumb"])
        thumb = rec["thumb320"]
    with path.open("rb") as fh:
        if kind == "audio":
            name = audio_display_name(title, context.bot.username or "")
            msg = await context.bot.send_audio(
                chat_id, fh, filename=audio_filename(name), title=name[:64],
                performer=(rec["uploader"] or "GTS Media Downloader")[:64],
                duration=int(rec["duration"] or 0) or None, thumbnail=thumb,
                caption=caption_for(rec, kind, None, footer, lang), **size_kw)
            return msg, "audio", 0
        vc = str(info.get("vcodec") or "").lower()
        inline_ok = path.suffix.lower() == ".mp4" and height <= 1080 and (not vc or vc.startswith(("avc1", "h264")))
        cap = caption_for(rec, kind, height, footer, lang, tier)
        if inline_ok:
            msg = await context.bot.send_video(
                chat_id, fh, filename=safe_filename(title, "mp4"), caption=cap, supports_streaming=True,
                duration=int(rec["duration"] or 0) or None, width=info.get("width"), height=info.get("height"),
                thumbnail=thumb, **size_kw)
            return msg, "video", height
        # 2K/4K is usually VP9/AV1 -> Telegram can't preview it inline, so send as a file (no quality loss)
        msg = await context.bot.send_document(
            chat_id, fh, filename=safe_filename(title, path.suffix.lstrip(".") or "mp4"), caption=cap,
            thumbnail=thumb, **size_kw)
        return msg, "document", height


async def send_big_file(context, chat_id, lang, rec, kind, path):
    """File is over Telegram's bot limit: give a temporary download link (and a 'send in parts' button)."""
    ext = path.suffix.lower().lstrip(".") or ("mp3" if kind == "audio" else "mp4")
    if kind == "audio":
        name = audio_filename(audio_display_name(rec["title"], context.bot.username or ""))
    else:
        name = safe_filename(rec["title"], ext)
    size = path.stat().st_size
    if size > SERVED_BUDGET:
        raise TooBig()
    tok = register_file(path, name)
    if PUBLIC_URL:
        url = f"{PUBLIC_URL}/f/{tok}/{quote(name)}"
        rows = [[Btn(t(lang, "btn_dl_link", size=human_size(size)), url=url)],
                [Btn(t(lang, "btn_split"), callback_data=f"sp:{tok}")]]
        await send(context, chat_id, t(lang, "link_big", title=esc(rec["title"][:120]), size=human_size(size),
                                       mins=FILE_LINK_TTL // 60), Markup(rows))
    else:
        await send_parts(context, chat_id, lang, tok)


async def send_parts(context, chat_id, lang, tok):
    f = FILES.get(tok)
    if not f or not f["path"].exists():
        await send(context, chat_id, t(lang, "file_gone"))
        return False
    workdir = SERVED_DIR / f"parts-{tok}"
    note = await send(context, chat_id, t(lang, "splitting", n="…"))
    parts = await asyncio.to_thread(split_file, f["path"], MAX_UPLOAD_BYTES, workdir)
    if not parts:
        await safe_edit(note, t(lang, "split_fail"))
        shutil.rmtree(workdir, ignore_errors=True)
        return False
    await safe_edit(note, t(lang, "splitting", n=len(parts)))
    try:
        base = Path(f["name"]).stem
        for i, p in enumerate(parts, 1):
            with p.open("rb") as fh:
                await context.bot.send_document(
                    chat_id, fh, filename=f"{base}.part{i:02d}{p.suffix}", caption=f"✂️ {i}/{len(parts)} · {base[:150]}",
                    read_timeout=900, write_timeout=900, connect_timeout=30, pool_timeout=60)
        await safe_edit(note, t(lang, "split_done", n=len(parts)))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return True


async def run_download(context, user, chat_id, lang, token, rec, kind, opt):
    try:
        await _run_download(context, user, chat_id, lang, token, rec, kind, opt)
    finally:
        ACTIVE_USERS.discard(user.id)        # never leave a user stuck on "download in progress"


async def _run_download(context, user, chat_id, lang, token, rec, kind, opt):
    job = secrets.token_hex(4)
    JOBS[job] = {"cancel": False}
    platform = rec["platform"]
    tier = None if kind == "audio" else opt
    loop = asyncio.get_running_loop()
    status = await send(context, chat_id, t(lang, "queued" if DL_SEM.locked() else "starting"),
                        Markup([[Btn(t(lang, "b_cancel"), callback_data=f"cx:{job}")]]))
    show_more = True
    me = context.bot.username or ""
    footer = f"\n\n🤖 @{me}" if me else ""
    ckey = f"{rec['ckey']}|{opt}" if rec.get("ckey") else None
    try:
        # 1) same video + same quality was sent before -> resend instantly by Telegram file_id (no download at all)
        hit = None
        if ckey:
            try:
                hit = await adb(cache_get, ckey)
            except Exception:
                hit = None
        if hit:
            try:
                await safe_edit(status, t(lang, "cached"))
                await send_cached(context, chat_id, hit, rec, kind, lang, tier, footer)
                await status.delete()
                rec["done"].add(opt)
                await adb(log_download, user.id, platform, kind, "ok")
            except TelegramError:
                hit = None                                   # stale file_id -> fall through to a normal download
        if not hit:
            async with DL_SEM:
                progress = Progress(loop, status, lang, job)
                await safe_edit(status, t(lang, "starting"), progress.markup)

                def on_retry(n):
                    asyncio.run_coroutine_threadsafe(
                        safe_edit(status, t(lang, "retry_lower", n=n), progress.markup), loop)

                path, info = await asyncio.to_thread(
                    download_media, rec["url"], kind, tier, rec, job, progress, on_retry)

            await safe_edit(status, t(lang, "uploading"))
            if path.stat().st_size <= MAX_UPLOAD_BYTES:
                msg, stype, height = await send_media_file(context, chat_id, lang, rec, kind, tier, path, info, footer)
                if ckey:
                    fobj = msg.audio or msg.video or msg.document
                    if fobj:
                        try:
                            await adb(cache_put, ckey, fobj.file_id, stype, height)
                        except Exception:
                            log.warning("cache_put failed", exc_info=True)
            else:
                await send_big_file(context, chat_id, lang, rec, kind, path)
            await status.delete()
            rec["done"].add(opt)
            await adb(log_download, user.id, platform, kind, "ok")
    except yt_dlp.utils.DownloadCancelled:
        await safe_edit(status, t(lang, "cancelled"))
    except TooBig:
        await safe_edit(status, t(lang, "too_big", mb=MAX_FILE_BYTES // (1024 * 1024)))
        await adb(log_download, user.id, platform, kind, "fail")
    except Exception as exc:
        if JOBS.get(job, {}).get("cancel"):
            await safe_edit(status, t(lang, "cancelled"))
        else:
            log.exception("Download failed")
            key = friendly_error_key(exc)
            await safe_edit(status, t(lang, key))
            show_more = key in ("err_format", "err_network", "err_generic", "err_unavailable", "err_bot")
            try:
                await adb(log_download, user.id, platform, kind, "fail")
            except Exception:
                pass
            await alert_admin_for(context, key, rec["url"], exc)
    finally:
        cleanup_job(job)
        JOBS.pop(job, None)
        ACTIVE_USERS.discard(user.id)
    if show_more:
        try:
            await send_options(context, chat_id, lang, token, rec)
        except TelegramError:
            pass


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
                   t(lang, "help", mb=MAX_UPLOAD_BYTES // (1024 * 1024), m=MAX_DURATION_SEC // 60),
                   home_button(lang))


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


def lang_keyboard():
    return Markup([[Btn("🇧🇩 বাংলা", callback_data="setlang:bn"), Btn("🇬🇧 English", callback_data="setlang:en")]])


async def language_cmd(update, context):
    ok, lang = await gate(update, context)
    if ok:
        await send(context, update.effective_chat.id, t(lang, "lang_choose"), lang_keyboard())


async def cancel_cmd(update, context):
    for k in ("flow", "bc_src", "bc_buttons", "pending_ch"):
        context.user_data.pop(k, None)
    lang = context.user_data.get("lang", DEFAULT_LANG)
    uid = update.effective_user.id
    if is_admin(uid):
        text, kb = scr_home()
        await send(context, update.effective_chat.id, t(lang, "cancel_ok") + "\n\n" + text, kb)
    else:
        await send(context, update.effective_chat.id, t(lang, "cancel_ok"), home_button(lang))


async def handle_user_link(update, context, text):
    url = extract_url(text)
    ok, lang = await gate(update, context, pending_url=url)
    if not ok:
        return
    context.user_data["lang"] = lang
    if not url:
        await send(context, update.effective_chat.id, t(lang, "no_link"),
                   main_keyboard(lang, admin=is_admin(update.effective_user.id)))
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
    text = msg.text or msg.caption
    if text:
        await handle_user_link(update, context, text)
    elif not is_admin(user.id):
        ok, lang = await gate(update, context)
        if ok:
            await send(context, update.effective_chat.id, t(lang, "idle"), main_keyboard(lang))


async def on_callback(update, context):
    q = update.callback_query
    cb = CB(q)
    try:
        await dispatch_callback(update, context, q, cb, q.data or "", q.from_user)
    except Exception:
        log.exception("Callback crashed")
    finally:
        await cb.answer()          # always answer once, so the button never keeps spinning


async def dispatch_callback(update, context, q, cb, data, user):
    chat_id = q.message.chat_id if q.message else user.id

    # ---- admin ----
    if data.startswith("admin:"):
        if not is_admin(user.id):
            await cb.answer("Admin only.", True)
            return
        await admin_callback(update, context, data.split(":", 1)[1], cb)
        return
    if data.startswith("bc:"):
        if is_admin(user.id):
            await broadcast_callback(update, context, data.split(":", 1)[1], cb)
        return

    # ---- cancel running download (no gate needed) ----
    if data.startswith("cx:"):
        job = JOBS.get(data[3:])
        if job:
            job["cancel"] = True
        await cb.answer("❌")
        return

    # ---- verify ----
    if data == "verify":
        row = await adb(touch_user, user)
        lang = row["lang"] if row["lang"] in S else DEFAULT_LANG
        if await check_membership(user.id, context, force=True):
            await cb.answer()
            await smart_edit(context, q.message, t(lang, "verify_ok"))
            pending = context.user_data.pop("pending_url", None)
            if pending:
                await analyze_link(update, context, lang, pending)
            else:
                await send_welcome(context, chat_id, user, lang)
        else:
            await cb.answer(t(lang, "verify_fail"), True)
        return

    ok, lang = await gate(update, context)
    if not ok:
        return
    context.user_data["lang"] = lang
    adm = is_admin(user.id)
    mb = MAX_UPLOAD_BYTES // (1024 * 1024)

    if data == "home":
        await smart_edit(context, q.message, t(lang, "home"), main_keyboard(lang, admin=adm))
    elif data == "guide":
        await smart_edit(context, q.message, t(lang, "help", mb=mb, m=MAX_DURATION_SEC // 60), home_button(lang))
    elif data == "sites":
        await smart_edit(context, q.message, t(lang, "sites"), home_button(lang))
    elif data == "mystats":
        await smart_edit(context, q.message, await mystats_text(user.id, lang), home_button(lang))
    elif data == "lang":
        await smart_edit(context, q.message, t(lang, "lang_choose"), lang_keyboard())
    elif data.startswith("setlang:"):
        new = data.split(":", 1)[1]
        if new in S:
            await adb(set_lang, user.id, new)
            context.user_data["lang"] = new
            await smart_edit(context, q.message, t(new, "lang_set"), main_keyboard(new, admin=adm))
    elif data.split(":", 1)[0] in ("dl", "sp"):
        await download_callback(update, context, lang, data, cb)


async def strip_buttons(message):
    try:
        await message.edit_reply_markup(None)
    except TelegramError:
        pass


async def download_callback(update, context, lang, data, cb):
    q = update.callback_query
    user = q.from_user
    chat_id = q.message.chat_id

    if data.startswith("sp:"):                          # "send big file in parts"
        tok = data[3:]
        if tok not in FILES:
            await cb.answer(t(lang, "file_gone"), True)
            return
        if user.id in ACTIVE_USERS:
            await cb.answer(t(lang, "busy"), True)
            return
        ACTIVE_USERS.add(user.id)
        await cb.answer()
        await strip_buttons(q.message)
        try:
            await send_parts(context, chat_id, lang, tok)
        finally:
            ACTIVE_USERS.discard(user.id)
        return

    try:
        _prefix, token, opt = data.split(":")
    except ValueError:
        return
    if opt != "a" and opt not in TIERS:
        return
    rec = get_link(token)
    if not rec:
        await cb.answer(t(lang, "expired"), True)
        return

    if user.id in ACTIVE_USERS:
        await cb.answer(t(lang, "busy"), True)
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
        await cb.answer(t(lang, "limit", n=limit), True)
        return

    await cb.answer()
    await strip_buttons(q.message)      # so the same card can't be pressed twice
    kind = "audio" if opt == "a" else "video"
    await run_download(context, user, chat_id, lang, token, rec, kind, opt)


# =====================================================================
# Admin panel — every screen shows only ONE thing at a time
# =====================================================================
ADMIN_GUIDE = (
    "📘 <b>Admin Guide</b>\n\n"
    "<b>/admin</b> — প্যানেল খোলে (শুধু তুমি দেখতে পাও, সাধারণ ইউজার পায় না)\n\n"
    "📊 <b>Statistics</b> — মোট/আজকের ইউজার ও ডাউনলোড, টপ প্ল্যাটফর্ম\n\n"
    "📢 <b>Broadcast</b> — সবাইকে মেসেজ: যেকোনো টেক্সট/ছবি/ভিডিও পাঠাও → (ইচ্ছা হলে বাটন) → Preview দেখো → Send\n\n"
    "⚙️ <b>Settings</b>\n"
    "• ✍️ Welcome Message — টেক্সট ও ছবি বদলানো/মোছা/Preview\n"
    "• 🔗 Support URL — মেনুতে 📞 বাটন\n"
    "• 🚦 Daily Limit — ইউজার প্রতি দৈনিক ডাউনলোড (0 = সীমাহীন)\n"
    "• 🛠 Maintenance — চালু করলে শুধু তুমি বট ব্যবহার করতে পারবে\n\n"
    "📣 <b>Channels</b> (Force-join)\n"
    "১) বটকে চ্যানেলে <b>Admin</b> বানাও — বট নিজেই তোমাকে মেসেজ দিয়ে \"যোগ করো\" বাটন দেখাবে\n"
    "২) অথবা ➕ Add চেপে চ্যানেলের একটি পোস্ট <b>Forward</b> করো (সবচেয়ে নিশ্চিত)\n"
    "৩) অথবা @username / t.me লিংক পাঠাও\n"
    "🔍 Check চাপলে প্রতিটি চ্যানেলে বট Admin কি না দেখায়\n\n"
    "👥 <b>Users</b> — সর্বশেষ ইউজার, ID/@username দিয়ে খোঁজা, Ban/Unban\n\n"
    "🩺 <b>Health</b> (/status) — yt-dlp ভার্সন, cookies/proxy/PO-token অবস্থা\n"
    "🍪 <b>Cookies</b> (/cookies) — cookies.txt আপলোড (YouTube ব্লক/লগইন সমস্যার সবচেয়ে কার্যকর সমাধান)\n"
    "🧪 <b>/test [লিংক]</b> — প্রতিটি পদ্ধতি (client/cookies/proxy) আলাদা করে পরীক্ষা করে রিপোর্ট দেয়\n"
    "🔄 <b>/update</b> — yt-dlp নতুন ভার্সনে আপডেট করে বট রিস্টার্ট করে\n\n"
    "🧪 <b>User View</b> — সাধারণ ইউজার যা দেখে (Welcome ও Join gate) সেটা দেখো। "
    "<i>মনে রেখো: Admin হিসেবে তোমার জন্য Join gate বন্ধ থাকে।</i>"
)


def back_row(target="admin:home", text="⬅️ Back"):
    return [Btn(text, callback_data=target)]


def scr_home():
    return ("🛠 <b>GTS Admin Panel</b>\n\nকী করতে চাও? 👇",
            Markup([
                [Btn("📊 Statistics", callback_data="admin:stats"), Btn("📢 Broadcast", callback_data="admin:bc")],
                [Btn("⚙️ Settings", callback_data="admin:set"), Btn("📣 Channels", callback_data="admin:channels")],
                [Btn("👥 Users", callback_data="admin:users"), Btn("🧪 User View", callback_data="admin:userview")],
                [Btn("🩺 Health", callback_data="admin:health"), Btn("🍪 Cookies", callback_data="admin:cookies")],
                [Btn("📘 Admin Guide", callback_data="admin:guide"), Btn("🏠 Main Menu", callback_data="home")],
            ]))


def health_text():
    from importlib import metadata
    try:
        ver = metadata.version("yt-dlp")
    except Exception:
        ver = ytdlp_version()
    ck = "✅ আছে" if COOKIES_FILE else "❌ নেই (প্রয়োজনে /cookies)"
    return (
        "🩺 <b>Health</b>\n\n"
        f"🎞 yt-dlp: <code>{esc(ver)}</code>\n"
        f"🍪 Cookies: {ck}\n"
        f"🌐 Proxy: {len(PROXIES)}টি\n"
        f"🔑 PO-token server: {'✅ চালু' if POT_READY else '❌ বন্ধ/নেই'}\n"
        f"🔗 Public URL (বড় ফাইলের লিংক): {'✅' if PUBLIC_URL else '❌ (polling mode)'}\n"
        f"📤 Telegram আপলোড সীমা: <b>{MAX_UPLOAD_BYTES // 1048576} MB</b> · সর্বোচ্চ ফাইল: <b>{MAX_FILE_BYTES // 1048576} MB</b>\n"
        f"⬇️ চলমান ডাউনলোড: {len(JOBS)} · অপেক্ষমাণ বড় ফাইল: {len(FILES)} ({human_size(served_total())})\n"
        f"🧠 লিংক-ক্যাশ: {len(LINKS)}\n\n"
        "<i>/test — কোন পদ্ধতি কাজ করছে পরীক্ষা · /update — yt-dlp আপডেট</i>")


def scr_cookies():
    return (
        "🍪 <b>Cookies</b>\n\n"
        f"অবস্থা: {'✅ চালু' if COOKIES_FILE else '❌ নেই'}\n\n"
        "YouTube/Instagram/Facebook ব্লক করলে বা লগইন চাইলে cookies.txt দিলে বেশিরভাগ সমস্যা মিটে যায়।\n\n"
        "<b>কীভাবে:</b>\n1. Chrome/Firefox-এ <b>আলাদা একটি</b> YouTube অ্যাকাউন্টে লগইন করো (নিজের মূল অ্যাকাউন্ট নয়)\n"
        "2. 'Get cookies.txt LOCALLY' এক্সটেনশন দিয়ে <b>Netscape cookies.txt</b> এক্সপোর্ট করো\n"
        "3. নিচে <b>📤 আপলোড</b> চেপে ফাইলটি এখানে পাঠাও (ফাইল বা টেক্সট পেস্ট — দুটোই চলে)",
        Markup([[Btn("📤 cookies.txt আপলোড", callback_data="admin:cookiesup"),
                 Btn("🗑 মুছো", callback_data="admin:cookiesdel")],
                back_row()]))


def scr_settings():
    maint = setting("maintenance") == "1"
    limit = setting("daily_limit", str(DAILY_LIMIT))
    sup = setting("support_url") or "—"
    text = (f"⚙️ <b>Settings</b>\n\n🚦 Daily limit: <b>{esc(str(limit))}</b> (0 = সীমাহীন)\n"
            f"🔗 Support: {esc(sup)}\n🛠 Maintenance: <b>{'ON 🔴' if maint else 'OFF 🟢'}</b>")
    return text, Markup([
        [Btn("✍️ Welcome Message", callback_data="admin:welcome")],
        [Btn("🔗 Support URL", callback_data="admin:support"), Btn("🚦 Daily Limit", callback_data="admin:limit")],
        [Btn("🛠 Maintenance: ON → বন্ধ করো" if maint else "🛠 Maintenance: চালু করো", callback_data="admin:maint")],
        back_row(),
    ])


def scr_welcome():
    txt = setting("welcome_text")
    photo = setting("welcome_photo")
    shown = esc(txt[:350]) + ("…" if len(txt) > 350 else "") if txt else "<i>ডিফল্ট টেক্সট</i>"
    text = (f"✍️ <b>Welcome Message</b>\n\n📝 <b>টেক্সট:</b>\n{shown}\n\n"
            f"🖼 <b>ছবি:</b> {'আছে ✅' if photo else 'নেই'}")
    return text, Markup([
        [Btn("✏️ টেক্সট বদলাও", callback_data="admin:wtext"), Btn("🖼 ছবি সেট/বদলাও", callback_data="admin:wphoto")],
        [Btn("🗑 ছবি মুছো", callback_data="admin:wphotodel"), Btn("♻️ ডিফল্টে ফেরাও", callback_data="admin:wreset")],
        [Btn("👁 Preview", callback_data="admin:wprev")],
        back_row("admin:set"),
    ])


def scr_channels():
    chs = channels()
    if not chs:
        text = ("📣 <b>Force-join চ্যানেল</b>\n\nএখন কোনো চ্যানেল নেই — তাই সবাই সরাসরি বট ব্যবহার করতে পারবে।\n\n"
                "➕ Add চাপো, অথবা বটকে চ্যানেলে Admin বানাও।")
    else:
        text = "📣 <b>Force-join চ্যানেল</b>\n\n" + "\n".join(
            f"{i}. {esc(c['title'] or '')} — <code>{esc(c['chat_id'])}</code>" for i, c in enumerate(chs, 1))
        text += "\n\n🗑 বাদ দিতে নিচের নামে চাপো।"
    rows = [[Btn(f"🗑 {(c['title'] or c['chat_id'])[:30]}", callback_data=f"admin:chdel:{c['chat_id']}")] for c in chs]
    rows.append([Btn("➕ Add", callback_data="admin:chadd")] + ([Btn("🔍 Check", callback_data="admin:chcheck")] if chs else []))
    rows.append(back_row())
    return text, Markup(rows)


def scr_users():
    return ("👥 <b>Users</b>", Markup([
        [Btn("🕒 সর্বশেষ ইউজার", callback_data="admin:urecent"), Btn("🔎 ইউজার খোঁজো", callback_data="admin:ufind")],
        [Btn("🚫 Banned তালিকা", callback_data="admin:ubanned")],
        back_row(),
    ]))


def prompt(context, flow, text, back):
    context.user_data["flow"] = flow
    return text, Markup([[Btn("❌ Cancel", callback_data=back)]])


def stats_text(s):
    top = "\n".join(f"  {i}. {esc(r['platform'] or 'Other')} — {r['c']}" for i, r in enumerate(s["top"], 1)) or "  —"
    return (f"📊 <b>GTS Bot Statistics</b>\n\n"
            f"👥 Total users: <b>{s['total']}</b>\n🟢 Active: <b>{s['active']}</b>\n"
            f"🚫 Banned: <b>{s['banned']}</b>\n🆕 New today: <b>{s['new_today']}</b>\n\n"
            f"⬇️ Total downloads: <b>{s['dl_total']}</b>\n📅 Today: <b>{s['dl_today']}</b> "
            f"(❌ failed: {s['failed_today']})\n\n🌐 Top platforms:\n{top}")


def user_card(u):
    banned = bool(u.get("banned"))
    text = (f"👤 <b>{esc(u['first_name'] or '')}</b> @{esc(u['username'] or '-')}\n"
            f"ID: <code>{u['user_id']}</code>\nLang: {u.get('lang')}\n"
            f"Downloads: {u.get('downloads')}\nBanned: {'হ্যাঁ 🚫' if banned else 'না'} · "
            f"Blocked bot: {u.get('blocked')}\nJoined: {u.get('joined_at')}\nLast seen: {u.get('last_seen')}")
    kb = Markup([[Btn("✅ Unban" if banned else "🚫 Ban",
                      callback_data=f"admin:{'uunban' if banned else 'uban'}:{u['user_id']}")],
                 back_row("admin:users")])
    return text, kb


# ----- channel helpers ---------------------------------------------------
def parse_channel_text(text):
    ref = join = None
    for tk in [x for x in re.split(r"[\s|]+", (text or "").strip()) if x]:
        if tk.startswith("-") and tk.lstrip("-").isdigit():
            ref = int(tk)
        elif tk.startswith("@"):
            ref = tk
        elif "t.me/" in tk:
            path = tk.split("t.me/", 1)[1].split("?")[0].strip("/")
            if path.startswith(("+", "joinchat")):
                join = tk if tk.startswith("http") else "https://" + tk
            elif path.startswith("c/") and path.split("/")[1].isdigit():
                ref = int("-100" + path.split("/")[1])
            elif path:
                ref = "@" + path.split("/")[0]
        elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,}", tk):
            ref = "@" + tk
    return ref, join


async def make_join_url(context, chat):
    if chat.username:
        return f"https://t.me/{chat.username}"
    if chat.invite_link:
        return chat.invite_link
    try:
        return await context.bot.export_chat_invite_link(chat.id)
    except TelegramError:
        return ""


async def add_channel_flow(context, chat_id, ref, join_url=None):
    """Resolve + save a force-join channel. Always replies with clear next steps."""
    try:
        chat = await context.bot.get_chat(ref)
    except TelegramError as exc:
        text, kb = prompt(
            context, "channel",
            "❌ <b>চ্যানেল পাওয়া যায়নি।</b>\n\nঠিক করার উপায়:\n"
            "1️⃣ বটকে চ্যানেলে <b>Admin</b> বানাও\n"
            "2️⃣ চ্যানেলের যেকোনো একটি <b>পোস্ট এখানে Forward</b> করো ← সবচেয়ে সহজ ও নিশ্চিত\n"
            "3️⃣ অথবা পাবলিক চ্যানেলের সঠিক <code>@username</code> পাঠাও\n\n"
            f"<i>Telegram: {esc(str(exc))[:120]}</i>", "admin:channels")
        await send(context, chat_id, text, kb)
        return
    if chat.type not in ("channel", "supergroup", "group"):
        await send(context, chat_id, "❌ এটি চ্যানেল/গ্রুপ নয়। চ্যানেলের পোস্ট Forward করো।")
        return
    warn = ""
    try:
        me = await context.bot.get_chat_member(chat.id, context.bot.id)
        if me.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            warn = "\n\n⚠️ বট এখনো ওই চ্যানেলের <b>Admin নয়</b> — Admin না করলে Join-চেক কাজ করবে না।"
    except TelegramError:
        warn = "\n\n⚠️ বট চ্যানেলটি দেখতে পাচ্ছে না — বটকে <b>Admin</b> বানাও।"
    join = join_url or await make_join_url(context, chat)
    if not join.startswith("http"):
        context.user_data["pending_ch"] = (str(chat.id), chat.title or str(ref))
        text, kb = prompt(context, "channel_link",
                          f"🔗 <b>{esc(chat.title or '')}</b> প্রাইভেট চ্যানেল। ইউজাররা যে <b>Invite লিংক</b> দিয়ে "
                          "Join করবে (https://t.me/+...) সেটি পাঠাও।", "admin:channels")
        await send(context, chat_id, text, kb)
        return
    await adb(add_channel, chat.id, chat.title or str(ref), join)
    _MEMBER_OK.clear()
    text, kb = scr_channels()
    await send(context, chat_id, f"✅ চ্যানেল যোগ হয়েছে: <b>{esc(chat.title or str(ref))}</b>{warn}\n\n" + text, kb)


async def channel_status_text(context):
    lines = []
    for c in channels():
        try:
            me = await context.bot.get_chat_member(c["chat_id"], context.bot.id)
            is_adm = me.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
            try:
                n = await context.bot.get_chat_member_count(c["chat_id"])
            except TelegramError:
                n = "?"
            lines.append(f"{'✅' if is_adm else '⚠️'} {esc(c['title'] or '')} — "
                         f"{'Bot Admin ✓' if is_adm else 'Bot Admin নয়!'} · 👥 {n}")
        except TelegramError as exc:
            lines.append(f"❌ {esc(c['title'] or '')} — বট চ্যানেল দেখতে পাচ্ছে না ({esc(str(exc))[:60]})")
    return "🔍 <b>চ্যানেল স্ট্যাটাস</b>\n\n" + ("\n".join(lines) or "কোনো চ্যানেল নেই।")


async def on_my_chat_member(update, context):
    """Bot was added/removed in a channel: tell the admin and offer a one-tap 'add to force-join'."""
    cm = update.my_chat_member
    if not cm or cm.chat.type not in ("channel", "supergroup", "group"):
        return
    if cm.from_user.id not in ADMIN_IDS:          # strangers adding the bot must not spam admins
        return
    chat, new = cm.chat, cm.new_chat_member.status
    exists = any(str(c["chat_id"]) == str(chat.id) for c in channels())
    if new == ChatMemberStatus.ADMINISTRATOR and not exists:
        await notify_admins(
            context, f"✅ বট <b>{esc(chat.title or '')}</b>-এর Admin হয়েছে।\nএটাকে Force-join চ্যানেল হিসেবে যোগ করবে?",
            Markup([[Btn("➕ হ্যাঁ, যোগ করো", callback_data=f"admin:autoadd:{chat.id}")]]))
    elif exists and new in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED, ChatMemberStatus.MEMBER):
        await notify_admins(context, f"⚠️ বট <b>{esc(chat.title or '')}</b>-এ আর Admin নেই। "
                                     "Join-চেক কাজ করবে না — আবার Admin বানাও।")


# ----- admin callbacks ------------------------------------------------------
async def admin_callback(update, context, action, cb):
    q = update.callback_query
    m = q.message
    chat_id = m.chat_id
    parts = action.split(":")
    a = parts[0]
    context.user_data.pop("flow", None)             # opening any screen cancels a half-finished input

    async def show(text, markup=None):
        await smart_edit(context, m, text, markup)

    if a == "home":
        await show(*scr_home())
    elif a == "stats":
        await show(stats_text(await adb(full_stats)), Markup([back_row()]))
    elif a == "guide":
        await show(ADMIN_GUIDE, Markup([back_row()]))
    elif a == "health":
        await show(health_text(), Markup([[Btn("🔄 Refresh", callback_data="admin:health")], back_row()]))
    elif a == "cookies":
        await show(*scr_cookies())
    elif a == "cookiesup":
        await show(*prompt(context, "cookies", "🍪 <b>cookies.txt</b> ফাইলটি এখন পাঠাও (Netscape ফরম্যাট)।", "admin:cookies"))
    elif a == "cookiesdel":
        await adb(set_setting, "cookies_b64", "")
        install_cookies("")
        await show(*scr_cookies())
    elif a == "bc":
        await show(*prompt(context, "broadcast_msg",
                           "📢 <b>Broadcast</b>\n\nযা সবাইকে পাঠাতে চাও সেটি পাঠাও — টেক্সট, ছবি, ভিডিও বা ফাইল।",
                           "admin:home"))
    # ---- settings ----
    elif a == "set":
        await show(*scr_settings())
    elif a == "maint":
        await adb(set_setting, "maintenance", "0" if setting("maintenance") == "1" else "1")
        await show(*scr_settings())
    elif a == "support":
        await show(*prompt(context, "support",
                           "🔗 Support-এর লিংক পাঠাও (<code>https://t.me/...</code>)।\nমুছতে শুধু <code>-</code> পাঠাও।",
                           "admin:set"))
    elif a == "limit":
        await show(*prompt(context, "limit",
                           f"🚦 বর্তমান সীমা: <b>{esc(setting('daily_limit', str(DAILY_LIMIT)))}</b>\n"
                           "নতুন সংখ্যা পাঠাও (প্রতি ইউজার/দিন, <code>0</code> = সীমাহীন)।", "admin:set"))
    # ---- welcome ----
    elif a == "welcome":
        await show(*scr_welcome())
    elif a == "wtext":
        await show(*prompt(context, "welcome_text",
                           "✏️ নতুন Welcome টেক্সট পাঠাও।\n\n• <code>{name}</code> লিখলে ইউজারের নাম বসবে\n"
                           "• Bold/Italic দিলে সেটাও থাকবে\n• ছবির ক্যাপশনে লিখে ছবিসহ পাঠালে <b>টেক্সট+ছবি</b> দুটোই সেট হবে",
                           "admin:welcome"))
    elif a == "wphoto":
        await show(*prompt(context, "welcome_photo", "🖼 Welcome-এর ছবি পাঠাও (ছবি হিসেবে, ফাইল নয়)।", "admin:welcome"))
    elif a == "wphotodel":
        await adb(set_setting, "welcome_photo", "")
        await show(*scr_welcome())
    elif a == "wreset":
        await adb(set_setting, "welcome_text", "")
        await adb(set_setting, "welcome_photo", "")
        await show(*scr_welcome())
    elif a == "wprev":
        await send_welcome(context, chat_id, q.from_user, context.user_data.get("lang", DEFAULT_LANG), as_user=True)
    # ---- channels ----
    elif a == "channels":
        await show(*scr_channels())
    elif a == "chadd":
        await show(*prompt(context, "channel",
                           "➕ <b>চ্যানেল যোগ</b>\n\nআগে বটকে চ্যানেলে <b>Admin</b> বানাও, তারপর যেকোনো একটি:\n"
                           "1️⃣ চ্যানেলের একটি <b>পোস্ট এখানে Forward</b> করো ← সবচেয়ে সহজ\n"
                           "2️⃣ <code>@username</code> বা t.me লিংক পাঠাও\n"
                           "3️⃣ প্রাইভেট হলে: <code>-100123456789 | https://t.me/+invite</code>", "admin:channels"))
    elif a == "chdel":
        await adb(remove_channel, ":".join(parts[1:]))
        _MEMBER_OK.clear()
        await show(*scr_channels())
    elif a == "chcheck":
        await show(await channel_status_text(context), Markup([back_row("admin:channels")]))
    elif a == "autoadd":
        await cb.answer()
        await add_channel_flow(context, chat_id, int(parts[1]))
    # ---- users ----
    elif a == "users":
        await show(*scr_users())
    elif a == "urecent":
        rows = await adb(recent_users, 10)
        txt = "🕒 <b>সর্বশেষ ১০ ইউজার</b>\n\n" + "\n".join(
            f"• {esc(r['first_name'] or '-')} @{esc(r['username'] or '-')} — <code>{r['user_id']}</code>" for r in rows)
        await show(txt, Markup([back_row("admin:users")]))
    elif a == "ubanned":
        rows = await adb(banned_users, 30)
        txt = "🚫 <b>Banned ইউজার</b>\n\n" + ("\n".join(
            f"• {esc(r['first_name'] or '-')} @{esc(r['username'] or '-')} — <code>{r['user_id']}</code>"
            for r in rows) or "কেউ নেই।")
        await show(txt, Markup([back_row("admin:users")]))
    elif a == "ufind":
        await show(*prompt(context, "finduser", "🔎 ইউজারের <b>ID</b> অথবা <b>@username</b> পাঠাও।", "admin:users"))
    elif a in ("uban", "uunban"):
        uid = int(parts[1])
        if is_admin(uid):
            await cb.answer("Admin-কে ban করা যাবে না।", True)
            return
        await adb(set_banned, uid, a == "uban")
        u = await adb(get_user, uid)
        if u:
            await show(*user_card(u))
    # ---- what a normal user sees ----
    elif a == "userview":
        lang = context.user_data.get("lang", DEFAULT_LANG)
        await send(context, chat_id, "🧪 <b>সাধারণ ইউজার যা দেখে (নিচে)</b> 👇")
        await send_welcome(context, chat_id, q.from_user, lang, as_user=True)
        if channels():
            await show_join_gate(context, chat_id, lang)
        text, kb = scr_home()
        await send(context, chat_id, text, kb)
    elif a == "x":
        pass


async def admin_flow(update, context):
    """Handle admin multi-step inputs. Returns True if the message was consumed."""
    msg = update.effective_message
    chat_id = update.effective_chat.id
    flow = context.user_data.get("flow")
    text = (msg.text or "").strip()

    if flow == "welcome_text" and (msg.text or (msg.photo and msg.caption)):
        body = msg.text_html if msg.text else msg.caption_html
        await adb(set_setting, "welcome_text", body)
        if msg.photo:
            await adb(set_setting, "welcome_photo", msg.photo[-1].file_id)
        context.user_data.pop("flow")
        t_, kb = scr_welcome()
        await send(context, chat_id, "✅ Welcome সেভ হয়েছে।\n\n" + t_, kb)
        return True
    if flow == "welcome_photo" and msg.photo:
        await adb(set_setting, "welcome_photo", msg.photo[-1].file_id)
        if msg.caption:
            await adb(set_setting, "welcome_text", msg.caption_html)
        context.user_data.pop("flow")
        t_, kb = scr_welcome()
        await send(context, chat_id, "✅ Welcome ছবি সেভ হয়েছে।\n\n" + t_, kb)
        return True
    if flow == "support" and msg.text:
        if text != "-" and not text.startswith(("https://", "http://")):
            await send(context, chat_id, "একটি <code>https://t.me/...</code> লিংক পাঠাও (মুছতে <code>-</code>)।")
            return True
        await adb(set_setting, "support_url", "" if text == "-" else text)
        context.user_data.pop("flow")
        t_, kb = scr_settings()
        await send(context, chat_id, "✅ Support URL সেভ হয়েছে।\n\n" + t_, kb)
        return True
    if flow == "limit" and msg.text:
        if not text.isdigit():
            await send(context, chat_id, "শুধু সংখ্যা পাঠাও (<code>0</code> = সীমাহীন)।")
            return True
        await adb(set_setting, "daily_limit", text)
        context.user_data.pop("flow")
        t_, kb = scr_settings()
        await send(context, chat_id, "✅ দৈনিক সীমা সেভ হয়েছে।\n\n" + t_, kb)
        return True
    if flow == "channel":
        origin = getattr(msg, "forward_origin", None)
        if isinstance(origin, MessageOriginChannel):
            context.user_data.pop("flow")
            await add_channel_flow(context, chat_id, origin.chat.id)
            return True
        if msg.text:
            ref, join = parse_channel_text(text)
            if ref is None:
                await send(context, chat_id, "❌ বুঝতে পারিনি। চ্যানেলের একটি পোস্ট <b>Forward</b> করো, "
                                             "অথবা <code>@username</code> পাঠাও।")
                return True
            context.user_data.pop("flow")
            await add_channel_flow(context, chat_id, ref, join)
            return True
        return False
    if flow == "channel_link" and msg.text:
        if not text.startswith(("https://", "http://")):
            await send(context, chat_id, "একটি <code>https://t.me/+...</code> লিংক পাঠাও।")
            return True
        cid, title = context.user_data.pop("pending_ch", (None, None))
        context.user_data.pop("flow")
        if cid:
            await adb(add_channel, cid, title, text)
            _MEMBER_OK.clear()
            t_, kb = scr_channels()
            await send(context, chat_id, f"✅ চ্যানেল যোগ হয়েছে: <b>{esc(title or '')}</b>\n\n" + t_, kb)
        return True
    if flow == "finduser" and msg.text:
        u = await adb(find_user, text)
        context.user_data.pop("flow")
        if not u:
            await send(context, chat_id, "ইউজার পাওয়া যায়নি।", scr_users()[1])
        else:
            await send(context, chat_id, *user_card(u))
        return True
    if flow == "cookies" and (msg.document or msg.text):
        try:
            if msg.document:
                raw = bytes(await (await msg.document.get_file()).download_as_bytearray())
            else:
                raw = (msg.text or "").encode()
            b64 = base64.b64encode(raw).decode()
            ok = install_cookies(b64)
        except Exception as exc:
            ok = False
            log.warning("cookies upload failed: %s", exc)
        context.user_data.pop("flow", None)
        if ok:
            await adb(set_setting, "cookies_b64", b64)
            n = sum(1 for ln in raw.decode("utf-8", "ignore").splitlines() if ln.strip() and not ln.startswith("#"))
            await send(context, chat_id, f"✅ Cookies সেভ হয়েছে ({n}টি এন্ট্রি)। এখন থেকে প্রতিটি পদ্ধতিতে cookies ব্যবহার হবে।\n"
                                         "<i>এটা ডাটাবেসে থাকে — রিস্টার্টেও হারাবে না।</i>", scr_home()[1])
        else:
            await send(context, chat_id, "❌ ফাইলটি সঠিক Netscape cookies.txt মনে হচ্ছে না। আবার চেষ্টা করো।", scr_home()[1])
        try:
            await msg.delete()                      # don't leave the cookies lying in the chat
        except TelegramError:
            pass
        return True
    if flow == "broadcast_msg":
        context.user_data["bc_src"] = (chat_id, msg.message_id)
        context.user_data["flow"] = "broadcast_buttons"
        await send(context, chat_id,
                   "🔘 এখন বাটন পাঠাও (ঐচ্ছিক)। প্রতি লাইনে একটি:\n<code>Button name | https://example.com</code>\n\n"
                   "বাটন না চাইলে শুধু <code>SKIP</code> পাঠাও।",
                   Markup([[Btn("❌ Cancel", callback_data="bc:cancel")]]))
        return True
    if flow == "broadcast_buttons" and msg.text:
        buttons = [] if text.upper() == "SKIP" else parse_buttons(text)
        context.user_data["bc_buttons"] = buttons
        context.user_data["flow"] = "broadcast_confirm"
        src_chat, src_id = context.user_data["bc_src"]
        await send(context, chat_id, "👀 <b>Preview</b> (এভাবেই সবাই পাবে):")
        try:
            await context.bot.copy_message(chat_id, src_chat, src_id, reply_markup=buttons_markup(buttons))
        except TelegramError as exc:
            await send(context, chat_id, f"❌ Preview তৈরি হয়নি: {esc(str(exc))[:150]}", scr_home()[1])
            context.user_data.pop("flow", None)
            return True
        total = len(await adb(user_ids))
        await send(context, chat_id, f"👥 প্রাপক: <b>{total}</b> · 🔘 বাটন: <b>{len(buttons)}</b>",
                   Markup([[Btn("✅ Send to all", callback_data="bc:send"), Btn("❌ Cancel", callback_data="bc:cancel")]]))
        return True
    return False


def parse_buttons(text):
    buttons = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("|", 1)]
        if len(parts) == 2 and parts[0] and parts[1].startswith(("https://", "http://")):
            buttons.append((parts[0][:50], parts[1]))
    return buttons


def buttons_markup(buttons):
    return Markup([[Btn(n, url=u)] for n, u in buttons]) if buttons else None


BROADCAST_RUNNING = False


async def broadcast_callback(update, context, action, cb):
    global BROADCAST_RUNNING
    q = update.callback_query
    chat_id = q.message.chat_id
    if action == "cancel":
        for k in ("flow", "bc_src", "bc_buttons"):
            context.user_data.pop(k, None)
        await smart_edit(context, q.message, "Broadcast বাতিল হয়েছে।\n\n" + scr_home()[0], scr_home()[1])
        return
    if action == "send":
        src = context.user_data.get("bc_src")
        if not src:
            await smart_edit(context, q.message, "Broadcast মেসেজ পাওয়া যায়নি।", scr_home()[1])
            return
        if BROADCAST_RUNNING:
            await cb.answer("আরেকটি broadcast চলছে।", True)
            return
        markup = buttons_markup(context.user_data.get("bc_buttons") or [])
        for k in ("flow", "bc_src", "bc_buttons"):
            context.user_data.pop(k, None)
        await smart_edit(context, q.message, "📤 Broadcast শুরু হচ্ছে...")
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
                        scr_home()[1])
    except Exception:
        log.exception("Broadcast crashed")
        await safe_edit(status_msg, "❌ Broadcast-এ সমস্যা হয়েছে। Logs দেখো।", scr_home()[1])
    finally:
        BROADCAST_RUNNING = False


# ----- admin commands (kept as shortcuts, but hidden from the "/" menu) --------
async def admin_cmd(update, context):
    if is_admin(update.effective_user.id):
        context.user_data.pop("flow", None)
        await send(context, update.effective_chat.id, *scr_home())


async def status_cmd(update, context):
    if is_admin(update.effective_user.id):
        await send(context, update.effective_chat.id, health_text())


async def cookies_cmd(update, context):
    if is_admin(update.effective_user.id):
        await send(context, update.effective_chat.id, *scr_cookies())


async def test_cmd(update, context):
    """Try every extraction strategy on a link and report which ones work (shows exactly how YouTube treats us)."""
    if not is_admin(update.effective_user.id):
        return
    url = (context.args[0] if context.args else "https://www.youtube.com/watch?v=jNQXAC9IVRw")
    chat_id = update.effective_chat.id
    sts = strategies(url)
    msg = await send(context, chat_id, f"🧪 <code>{esc(url)}</code>\n{len(sts)}টি পদ্ধতি পরীক্ষা হচ্ছে...")
    lines = []
    for st in sts:
        def run(st=st):
            o = base_opts(st)
            o["skip_download"] = True
            with yt_dlp.YoutubeDL(o) as y:
                return summarize(y.extract_info(url, download=False))
        try:
            rec = await asyncio.wait_for(asyncio.to_thread(run), timeout=90)
            top = max(rec["buckets"]) if rec["buckets"] else "?"
            lines.append(f"✅ {esc(strategy_name(st))} — {top}p")
        except Exception as exc:
            lines.append(f"❌ {esc(strategy_name(st))} — {esc(friendly_error_key(exc))}: {esc(str(exc)[:70])}")
        await safe_edit(msg, f"🧪 <code>{esc(url)}</code>\n\n" + "\n".join(lines))
    good = sum(1 for x in lines if x.startswith("✅"))
    lines.append(f"\n<b>{good}/{len(sts)}</b> পদ্ধতি কাজ করছে। " + ("" if good else "কোনোটিই না → /cookies বা PROXY_URL দরকার।"))
    await safe_edit(msg, f"🧪 <code>{esc(url)}</code>\n\n" + "\n".join(lines))


async def update_cmd(update, context):
    if not is_admin(update.effective_user.id):
        return
    msg = await send(context, update.effective_chat.id, "🔄 yt-dlp আপডেট হচ্ছে...")
    old, new = await asyncio.to_thread(update_ytdlp_blocking)
    if old != new:
        await safe_edit(msg, f"✅ <code>{esc(old)}</code> → <code>{esc(new)}</code>\nবট রিস্টার্ট হচ্ছে (১০-৩০ সেকেন্ড)...")
        await asyncio.sleep(1)
        os.kill(os.getpid(), signal.SIGTERM)
    else:
        await safe_edit(msg, f"✅ আগেই সর্বশেষ ভার্সন: <code>{esc(new)}</code>")


async def adminhelp_cmd(update, context):
    if is_admin(update.effective_user.id):
        await send(context, update.effective_chat.id, ADMIN_GUIDE, Markup([back_row()]))


async def ban_cmd(update, context, flag=True):
    if not is_admin(update.effective_user.id):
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


async def on_error(update, context):
    log.error("Unhandled error", exc_info=context.error)


# =====================================================================
# App wiring
# =====================================================================
USER_COMMANDS = [
    BotCommand("start", "Start / শুরু করো"),
    BotCommand("help", "Full guide / সম্পূর্ণ গাইড"),
    BotCommand("mystats", "My statistics / আমার স্ট্যাটাস"),
    BotCommand("language", "Language / ভাষা"),
    BotCommand("cancel", "Cancel / বাতিল"),
]
ADMIN_COMMANDS = USER_COMMANDS + [
    BotCommand("admin", "🛠 Admin panel"), BotCommand("status", "🩺 Health"), BotCommand("cookies", "🍪 Cookies"),
    BotCommand("test", "🧪 Test methods"), BotCommand("update", "🔄 Update yt-dlp"),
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
    if app.updater is not None:                         # polling mode (webhook mode starts its own loop)
        asyncio.get_running_loop().create_task(maintenance_loop())
    me = await app.bot.get_me()
    log.info("Bot ready: @%s | admins=%s | channels=%s | upload limit=%s MB",
             me.username, sorted(ADMIN_IDS), len(channels()), MAX_UPLOAD_BYTES // (1024 * 1024))


def build_app(use_post_init=False):
    builder = (Application.builder().token(BOT_TOKEN).concurrent_updates(True)
               .connect_timeout(20).read_timeout(30).write_timeout(60).pool_timeout(30))
    if LOCAL_API_URL:                                   # self-hosted Bot API -> files up to 2 GB
        builder = (builder.base_url(f"{LOCAL_API_URL}/bot").base_file_url(f"{LOCAL_API_URL}/file/bot")
                   .local_mode(True))
    if not use_post_init:
        builder = builder.updater(None)       # custom webhook server, no Updater
    else:
        builder = builder.post_init(setup_bot)
    app = builder.build()

    pv = filters.ChatType.PRIVATE
    for name, fn in (("start", start_cmd), ("help", help_cmd), ("mystats", mystats_cmd),
                     ("language", language_cmd), ("cancel", cancel_cmd),
                     ("admin", admin_cmd), ("adminhelp", adminhelp_cmd), ("status", status_cmd),
                     ("cookies", cookies_cmd), ("test", test_cmd), ("update", update_cmd),
                     ("ban", ban_cmd), ("unban", unban_cmd)):
        app.add_handler(CommandHandler(name, fn, filters=pv))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(pv & ~filters.COMMAND, on_message))
    app.add_error_handler(on_error)
    return app


def cleanup_download_dir():
    for p in DOWNLOAD_DIR.glob("*"):
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
        except OSError:
            pass
    SERVED_DIR.mkdir(parents=True, exist_ok=True)


async def maintenance_loop():
    """Every 5 min: delete expired big files. Every 12 h: update yt-dlp (YouTube changes constantly)
    and restart when a newer version was installed (Render restarts the service automatically)."""
    last_update = time.time()
    while True:
        await asyncio.sleep(300)
        try:
            purge_served()
            if time.time() - last_update > 12 * 3600 and not ACTIVE_USERS and not JOBS:
                last_update = time.time()
                if os.getenv("AUTO_UPDATE_YTDLP", "1") == "1":
                    old, new = await asyncio.to_thread(update_ytdlp_blocking)
                    log.info("yt-dlp auto-update check: %s -> %s", old, new)
                    if old != new and AUTO_RESTART and PUBLIC_URL:
                        log.info("Restarting to load the new yt-dlp...")
                        os.kill(os.getpid(), signal.SIGTERM)
        except Exception:
            log.exception("maintenance loop error")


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

    async def serve_big_file(request):
        f = FILES.get(request.match_info.get("token", ""))
        if not f or not f["path"].exists() or time.time() - f["ts"] > FILE_LINK_TTL:
            return web.Response(status=404, text="Link expired / লিংকের সময় শেষ।")
        return web.FileResponse(f["path"], headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(f["name"]),
            "Cache-Control": "no-store"})

    web_app = web.Application()
    web_app.router.add_get("/f/{token}/{name:.*}", serve_big_file)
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

    tasks = [asyncio.create_task(maintenance_loop())]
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


def check_runtime():
    """Fail early with clear messages for the most common setup mistakes."""
    global DATABASE_URL
    DATABASE_URL = DATABASE_URL.strip().strip('"').strip("'")
    host = (urlparse(DATABASE_URL).hostname or "")
    if host.startswith("db.") and host.endswith(".supabase.co"):
        raise SystemExit(
            "DATABASE_URL uses Supabase DIRECT connection (IPv6 only) — this does not work on Render.\n"
            "Use the SESSION POOLER string: Supabase > Connect > Session pooler "
            "(host aws-0-<region>.pooler.supabase.com, user postgres.<project-ref>, port 5432).")
    if "[YOUR-PASSWORD]" in DATABASE_URL:
        raise SystemExit("DATABASE_URL still contains [YOUR-PASSWORD]. Replace it with your real DB password "
                         "(URL-encode special characters like @ # / : ).")
    import shutil
    if not shutil.which("ffmpeg"):
        log.warning("ffmpeg NOT found — this service is not running from the Dockerfile. "
                    "MP3 and HD merge will fail. Create the Render service with Runtime = Docker.")


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN environment variable is required.")
    if not DATABASE_URL:
        raise SystemExit("DATABASE_URL is missing. Add your Supabase (Session pooler) connection string.")
    check_runtime()
    cleanup_download_dir()
    start_pot_server()
    try:
        init_db()
        if setting("cookies_b64"):                      # cookies uploaded through /cookies win over env
            install_cookies(setting("cookies_b64"))
    except RuntimeError as exc:
        hint = ""
        if "could not translate host name" in str(exc) or "Network is unreachable" in str(exc):
            hint = ("\n\n>>> সমাধান: তুমি Supabase-এর 'Direct connection' (db.xxxx.supabase.co) দিয়েছ। "
                    "Render IPv6 সাপোর্ট করে না। Supabase > Connect > 'Session pooler' string দাও "
                    "(host: aws-0-REGION.pooler.supabase.com, user: postgres.PROJECTREF)।")
        raise SystemExit(f"Database connection failed: {exc}{hint}")

    if PUBLIC_URL and RAW_SECRET:
        asyncio.run(serve_webhook())
    else:
        # Local / VPS mode: no public URL -> long polling
        log.warning("WEBHOOK_URL/RENDER_EXTERNAL_URL + WEBHOOK_SECRET not set — starting in polling mode.")
        build_app(use_post_init=True).run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
