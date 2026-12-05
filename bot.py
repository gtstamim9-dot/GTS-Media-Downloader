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
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlparse


def _auto_update_ytdlp():
    """Sites change every week; an old yt-dlp is the #1 cause of fake 'video unavailable' errors."""
    if os.getenv("AUTO_UPDATE_YTDLP", "1") != "1":
        return
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "-U", "--no-cache-dir", "-q", "yt-dlp[default]"],
                       timeout=150, check=False, capture_output=True)
    except Exception:
        pass


_auto_update_ytdlp()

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
log.info("yt-dlp version: %s", getattr(yt_dlp.version, "__version__", "?"))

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
 "welcome": "আসসালামু আলাইকুম, {name}! 👋\n\n🎬 <b>GTS Media Downloader</b>-এ স্বাগতম!\n\nYouTube, TikTok, Facebook, Instagram, X, Reddit ও আরও অনেক সাইট থেকে <b>ভিডিও (4K পর্যন্ত), অডিও ও থাম্বনেইল</b> ডাউনলোড করো।\n\n✨ <b>ব্যবহার একদম সহজ</b>\n1️⃣ ভিডিওর লিংক কপি করো\n2️⃣ এখানে পেস্ট করে পাঠাও\n3️⃣ 🖼 থাম্বনেইল / 🎵 অডিও / 🎬 ভিডিও বেছে নাও\n\n👇 এখনই একটি লিংক পাঠাও!",
 "help": (
  "📖 <b>GTS Media Downloader — সম্পূর্ণ গাইড</b>\n\n"
  "<b>🚀 ব্যবহার (৩ ধাপ)</b>\n"
  "1️⃣ যেকোনো ভিডিওর <b>পুরো লিংক</b> (https://...) কপি করে এখানে পেস্ট করো\n"
  "2️⃣ বট ভিডিওর ছবি, নাম ও সময় দেখিয়ে ৩টি অপশন দেবে:\n"
  "   🖼 <b>থাম্বনেইল</b> · 🎵 <b>অডিও</b> · 🎬 <b>ভিডিও</b>\n"
  "3️⃣ যেটা চাপবে সেটা কয়েক সেকেন্ডে চ্যাটে চলে আসবে\n\n"
  "<b>🎬 ভিডিও ডাউনলোড</b>\n"
  "• 🎬 চাপলে কোয়ালিটির তালিকা আসবে — 240p থেকে 2K ও <b>4K</b> পর্যন্ত (ভিডিওতে যে কোয়ালিটি আছে শুধু সেগুলোই দেখাবে)।\n"
  "• প্রতিটি বাটনে আনুমানিক ফাইল সাইজ লেখা থাকে।\n"
  "• ⭐ <b>Auto</b> চাপলে বট নিজেই সবচেয়ে ভালো কোয়ালিটি বেছে নেবে।\n"
  "• 🔒 চিহ্নিত কোয়ালিটি Telegram-এর <b>{mb} MB</b> সীমার চেয়ে বড় — সেটা পাঠানো যাবে না, কম কোয়ালিটি বেছে নাও।\n\n"
  "<b>🎵 অডিও ডাউনলোড</b>\nভিডিও থেকে শুধু গান/সাউন্ড MP3 ফাইল হিসেবে পাবে (নাম ও আর্টিস্টসহ)।\n\n"
  "<b>🖼 থাম্বনেইল ডাউনলোড</b>\nভিডিওর কভার ছবি পাবে।\n\n"
  "<b>🔁 একই লিংক থেকে একাধিক জিনিস</b>\nএকটা ডাউনলোড শেষ হলেই বট আবার বাকি অপশনগুলো দেখাবে (✅ = আগেই নেওয়া হয়েছে)। তাই থাম্বনেইল → অডিও → ভিডিও — সব একই লিংক থেকে পরপর নেওয়া যাবে, লিংক আবার পাঠাতে হবে না।\n\n"
  "<b>⏹ বাতিল করা</b>\nডাউনলোড চলাকালীন <b>❌ Cancel</b> বাটন চাপলেই বন্ধ হবে।\n\n"
  "<b>⚠️ জেনে রাখো</b>\n"
  "• শুধু পাবলিক ভিডিও ডাউনলোড হয় (প্রাইভেট/DRM/লাইভ নয়)\n"
  "• একসাথে একটি ডাউনলোড চলে, সর্বোচ্চ {m} মিনিটের ভিডিও\n"
  "• লিংকসহ পুরো মেসেজ ফরওয়ার্ড করলেও চলবে\n\n"
  "<b>📌 কমান্ড</b>\n/start — শুরু · /help — এই গাইড\n/mystats — আমার ডাউনলোড · /language — ভাষা\n/cancel — চলমান কাজ বাতিল\n\n"
  "<b>🆘 সমস্যা হলে</b>\nলিংক পুরো আছে কি না দেখো, কিছুক্ষণ পর আবার চেষ্টা করো, নয়তো মেনুর 📞 সাপোর্ট বাটন চাপো।"),
 "sites": "🌐 <b>সমর্থিত সাইট</b>\n\n▶️ YouTube\n🎵 TikTok\n📘 Facebook\n📸 Instagram\n🐦 X (Twitter)\n👽 Reddit\n📌 Pinterest\n🎞 Vimeo · Dailymotion · Twitch\n🎧 SoundCloud · Threads · Snapchat · Likee\n🦋 Bluesky · Rumble · Streamable · Bilibili · Tumblr\n\n⚠️ প্রাইভেট, লগইন-সুরক্ষিত বা DRM কনটেন্ট কাজ করবে না।",
 "gate": "🔒 <b>বট ব্যবহার করতে আগে নিচের চ্যানেলে Join করো</b>, তারপর <b>✅ Verify</b> চাপো।",
 "verify_ok": "✅ Verification সফল! এখন লিংক পাঠাও।",
 "verify_fail": "তুমি এখনো সব চ্যানেলে Join করোনি।",
 "no_link": "🔗 কোনো লিংক পাইনি। ভিডিওর <b>পুরো লিংক</b> (https://...) পেস্ট করে পাঠাও।",
 "analyzing": "🔎 লিংক পরীক্ষা করা হচ্ছে...",
 "bad_host": "❌ এই সাইটটি এখনো সমর্থিত নয়।\n\n🌐 সমর্থিত সাইট দেখতে /help চাপো।",
 "live": "📡 লাইভ স্ট্রিম ডাউনলোড করা যায় না। লাইভ শেষ হলে আবার চেষ্টা করো।",
 "too_long": "⏱ ভিডিওটি অনেক লম্বা (সর্বোচ্চ {m} মিনিট)। অডিও বা ছোট ভিডিও চেষ্টা করো।",
 "card": "🎬 <b>{title}</b>\n{uploader}⏱ {duration} · 🌐 {platform}\n\n👇 কী নিতে চাও?",
 "quality_title": "🎬 <b>কোয়ালিটি বেছে নাও</b>\n{title}\n\n🔒 = ফাইল {mb} MB-এর বেশি (পাঠানো যাবে না)",
 "more": "✅ <b>{title}</b>\n\nএই লিংক থেকে আরও কিছু নিতে চাও?\n<i>(✅ = নেওয়া হয়ে গেছে)</i>",
 "all_done": "🎉 <b>{title}</b>\n\nথাম্বনেইল, অডিও ও ভিডিও — সবই নেওয়া হয়েছে!\nনতুন কিছু চাইলে আরেকটা লিংক পাঠাও।",
 "btn_video": "🎬 ভিডিও", "btn_audio": "🎵 অডিও (MP3)", "btn_thumb": "🖼 থাম্বনেইল",
 "btn_auto": "⭐ Auto (সেরা সম্ভব)", "btn_back": "⬅️ ফিরে যাও",
 "queued": "⏳ লাইনে আছো... আগের ডাউনলোড শেষ হলেই শুরু হবে।",
 "starting": "⬇️ ডাউনলোড শুরু হচ্ছে...",
 "progress": "⬇️ <b>ডাউনলোড হচ্ছে</b>\n{bar} {pct}\n⚡ {speed} · ⏳ {eta}",
 "uploading": "📤 Telegram-এ আপলোড হচ্ছে...",
 "cancelled": "❌ বাতিল করা হয়েছে।",
 "retry_lower": "🔄 অন্য ফরম্যাট/কম কোয়ালিটিতে আবার চেষ্টা চলছে...",
 "busy": "⏳ তোমার একটি ডাউনলোড চলছে। শেষ হওয়া পর্যন্ত অপেক্ষা করো।",
 "expired": "⌛ এই বাটনের সময় শেষ। লিংকটি আবার পাঠাও।",
 "limit": "🚦 আজকের ডাউনলোড সীমা ({n}টি) শেষ। কাল আবার চেষ্টা করো।",
 "banned": "🚫 তোমার অ্যাকাউন্ট ব্যবহারের অনুমতি নেই।",
 "maint": "🛠 বট এখন রক্ষণাবেক্ষণে আছে। একটু পরে আবার চেষ্টা করো।",
 "too_big": "📦 এই কোয়ালিটির ফাইল {mb} MB-এর বেশি, Telegram বট পাঠাতে পারে না। কম কোয়ালিটি বা অডিও চেষ্টা করো।",
 "big_alert": "🔒 এই কোয়ালিটির ফাইল প্রায় {size} — Telegram বট সর্বোচ্চ {mb} MB পাঠাতে পারে। কম কোয়ালিটি বেছে নাও।",
 "thumb_fail": "থাম্বনেইল পাওয়া যায়নি।",
 "err_bot": "🤖 YouTube এই সার্ভারকে সাময়িক ব্লক করেছে। কিছুক্ষণ পর আবার চেষ্টা করো বা অন্য সাইটের লিংক দাও। অ্যাডমিনকে জানানো হয়েছে।",
 "err_private": "🔐 কনটেন্টটি প্রাইভেট বা লগইন-সুরক্ষিত। শুধু পাবলিক লিংক সমর্থিত।",
 "err_age": "🔞 এই ভিডিওটি বয়স-সীমাবদ্ধ (লগইন লাগে), তাই ডাউনলোড করা যাচ্ছে না।",
 "err_unsupported": "❓ এই লিংক থেকে ভিডিও পাওয়া যায়নি। সরাসরি ভিডিও/পোস্টের লিংক দাও।",
 "err_unavailable": "🚫 সব পদ্ধতিতে চেষ্টা করেও ভিডিওটি পাওয়া গেল না। ভিডিওটি সত্যিই মুছে গেছে/প্রাইভেট হতে পারে, অথবা সাইট সাময়িক ব্লক করেছে। কিছুক্ষণ পর আবার চেষ্টা করো।",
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
},
"en": {
 "welcome": "Hello, {name}! 👋\n\n🎬 Welcome to <b>GTS Media Downloader</b>!\n\nDownload <b>videos (up to 4K), audio and thumbnails</b> from YouTube, TikTok, Facebook, Instagram, X, Reddit and more.\n\n✨ <b>Super simple</b>\n1️⃣ Copy a video link\n2️⃣ Paste it here\n3️⃣ Pick 🖼 Thumbnail / 🎵 Audio / 🎬 Video\n\n👇 Send a link now!",
 "help": (
  "📖 <b>GTS Media Downloader — Full Guide</b>\n\n"
  "<b>🚀 How to use (3 steps)</b>\n"
  "1️⃣ Copy the <b>full link</b> (https://...) of any video and paste it here\n"
  "2️⃣ The bot shows the picture, title and length with 3 options:\n"
  "   🖼 <b>Thumbnail</b> · 🎵 <b>Audio</b> · 🎬 <b>Video</b>\n"
  "3️⃣ Tap one — the file arrives in the chat\n\n"
  "<b>🎬 Video download</b>\n"
  "• Tap 🎬 to see the quality list — from 240p up to 2K and <b>4K</b> (only qualities that exist for that video).\n"
  "• Each button shows the approximate file size.\n"
  "• ⭐ <b>Auto</b> lets the bot pick the best quality that fits.\n"
  "• 🔒 means the file is bigger than Telegram's <b>{mb} MB</b> bot limit — choose a lower quality.\n\n"
  "<b>🎵 Audio download</b>\nGet only the sound as an MP3 file (with title and artist).\n\n"
  "<b>🖼 Thumbnail download</b>\nGet the video's cover picture.\n\n"
  "<b>🔁 Several things from one link</b>\nAfter each download the bot shows the remaining options again (✅ = already done). So Thumbnail → Audio → Video all work from the same link without pasting it again.\n\n"
  "<b>⏹ Cancel</b>\nTap <b>❌ Cancel</b> while a download is running.\n\n"
  "<b>⚠️ Good to know</b>\n"
  "• Public videos only (no private / DRM / live)\n"
  "• One download at a time, videos up to {m} minutes\n"
  "• You can forward a whole message that contains a link\n\n"
  "<b>📌 Commands</b>\n/start — start · /help — this guide\n/mystats — my downloads · /language — language\n/cancel — cancel current action\n\n"
  "<b>🆘 Problems?</b>\nCheck the link is complete, try again in a minute, or tap 📞 Support in the menu."),
 "sites": "🌐 <b>Supported sites</b>\n\n▶️ YouTube\n🎵 TikTok\n📘 Facebook\n📸 Instagram\n🐦 X (Twitter)\n👽 Reddit\n📌 Pinterest\n🎞 Vimeo · Dailymotion · Twitch\n🎧 SoundCloud · Threads · Snapchat · Likee\n🦋 Bluesky · Rumble · Streamable · Bilibili · Tumblr\n\n⚠️ Private, login-protected or DRM content will not work.",
 "gate": "🔒 <b>Please join the channel(s) below</b>, then tap <b>✅ Verify</b>.",
 "verify_ok": "✅ Verified! Now send a link.",
 "verify_fail": "You have not joined all channels yet.",
 "no_link": "🔗 No link found. Paste the <b>full link</b> (https://...) of the video.",
 "analyzing": "🔎 Checking the link...",
 "bad_host": "❌ This site is not supported yet.\n\n🌐 Press /help to see supported sites.",
 "live": "📡 Live streams cannot be downloaded. Try again after the stream ends.",
 "too_long": "⏱ This video is too long (max {m} minutes). Try audio or a shorter video.",
 "card": "🎬 <b>{title}</b>\n{uploader}⏱ {duration} · 🌐 {platform}\n\n👇 What would you like?",
 "quality_title": "🎬 <b>Choose quality</b>\n{title}\n\n🔒 = file over {mb} MB (cannot be sent)",
 "more": "✅ <b>{title}</b>\n\nWant anything else from this link?\n<i>(✅ = already done)</i>",
 "all_done": "🎉 <b>{title}</b>\n\nThumbnail, audio and video — all done!\nSend another link for something new.",
 "btn_video": "🎬 Video", "btn_audio": "🎵 Audio (MP3)", "btn_thumb": "🖼 Thumbnail",
 "btn_auto": "⭐ Auto (best that fits)", "btn_back": "⬅️ Back",
 "queued": "⏳ You're in the queue... starting as soon as a slot is free.",
 "starting": "⬇️ Starting download...",
 "progress": "⬇️ <b>Downloading</b>\n{bar} {pct}\n⚡ {speed} · ⏳ {eta}",
 "uploading": "📤 Uploading to Telegram...",
 "cancelled": "❌ Cancelled.",
 "retry_lower": "🔄 Retrying with another format / lower quality...",
 "busy": "⏳ You already have a download in progress. Please wait for it to finish.",
 "expired": "⌛ This button has expired. Please send the link again.",
 "limit": "🚦 Daily download limit ({n}) reached. Try again tomorrow.",
 "banned": "🚫 You are not allowed to use this bot.",
 "maint": "🛠 The bot is under maintenance. Please try again shortly.",
 "too_big": "📦 This quality is over {mb} MB and Telegram bots cannot send it. Try a lower quality or audio.",
 "big_alert": "🔒 This quality is about {size} — Telegram bots can send up to {mb} MB. Choose a lower quality.",
 "thumb_fail": "No thumbnail found.",
 "err_bot": "🤖 YouTube is temporarily blocking this server. Try again later or use another site. The admin has been notified.",
 "err_private": "🔐 This content is private or login-protected. Only public links are supported.",
 "err_age": "🔞 This video is age-restricted (login required) and cannot be downloaded.",
 "err_unsupported": "❓ No video found at this link. Send a direct video/post link.",
 "err_unavailable": "🚫 Could not get this video even after trying every method. It may really be deleted/private, or the site is temporarily blocking us. Try again in a while.",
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
# yt-dlp layer
# =====================================================================
JOBS = {}                      # job_id -> {"cancel": bool}
ACTIVE_USERS = set()
DL_SEM = asyncio.Semaphore(MAX_CONCURRENT)   # limits parallel downloads (free-tier RAM)

# Link cache (global, survives between buttons, 6 hours)
LINKS = OrderedDict()
LINK_TTL = 6 * 3600


def put_link(rec):
    now = time.time()
    for k in [k for k, v in LINKS.items() if now - v["ts"] > LINK_TTL]:
        LINKS.pop(k, None)
    token = secrets.token_hex(4)
    rec["ts"], rec["done"] = now, set()
    LINKS[token] = rec
    while len(LINKS) > 400:
        LINKS.popitem(last=False)
    return token


def get_link(token):
    return LINKS.get(token)


def is_youtube(url):
    h = host_of(url)
    return any(h == d or h.endswith("." + d) for d in YOUTUBE_DOMAINS)


def client_attempts(url):
    """YouTube sometimes answers 'unavailable' to one client but works with another."""
    if is_youtube(url):
        return [None, ["mweb"], ["android_vr"], ["web_safari"], ["tv"]]
    return [None]


def base_opts(client=None):
    o = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "socket_timeout": 25, "retries": 3, "fragment_retries": 3, "extractor_retries": 2,
        "restrictfilenames": True, "concurrent_fragment_downloads": 3,
    }
    if client:
        o["extractor_args"] = {"youtube": {"player_client": client}}
    if COOKIES_FILE:
        o["cookiefile"] = COOKIES_FILE
    return o


def _fmt_size(f, duration):
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:
        size = f["tbr"] * 125 * duration
    return size


def summarize(info):
    """Reduce yt-dlp info to what the bot needs: quality buckets (with the best format id + size)."""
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
    for f in fmts:
        if not has_v(f) or f.get("format_note") == "storyboard" or f.get("ext") == "mhtml":
            continue
        w, h = f.get("width"), f.get("height")
        if not h:
            continue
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
            buckets[b] = {"size": total, "fid": f.get("format_id"), "va": has_a(f)}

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
    }


NO_RETRY_KEYS = ("err_private", "err_drm", "err_age", "err_unsupported", "err_geo")


def ydl_info(url):
    """Analyse a link. Tries several YouTube clients before giving up (fixes fake 'video deleted')."""
    last = None
    for client in client_attempts(url):
        opts = base_opts(client)
        opts["skip_download"] = True
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                rec = summarize(ydl.extract_info(url, download=False))
            rec["client"] = client
            return rec
        except Exception as exc:
            last = exc
            log.info("Analyze attempt failed (client=%s): %s", client, str(exc)[:200])
            if friendly_error_key(exc) in NO_RETRY_KEYS:
                break
    raise last


def _video_format(h, fid, has_audio):
    if not fid:
        return "bv*[height<=720]+ba/b[height<=720]/b"
    core = f"{fid}" if has_audio else f"{fid}+ba[ext=m4a]/{fid}+ba/{fid}"
    return f"{core}/bv*[height<={h}]+ba/b[height<={h}]"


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


def build_attempts(rec, opt):
    """List of (height, format_id, has_audio) to try, best first, each next one is a fallback."""
    bk = rec["buckets"]
    if not bk:
        return [(None, None, False)]
    hs = sorted(bk, reverse=True)
    if opt == "vbest":
        hs = [x for x in hs if not (bk[x].get("size") and bk[x]["size"] > MAX_UPLOAD_BYTES)]
    else:
        top = int(opt[1:])
        hs = [x for x in hs if x <= top]
    out = [(x, bk[x].get("fid"), bk[x].get("va", False)) for x in hs]
    return (out or []) + [(None, None, False)]


def download_media(url, kind, attempts, client, job, duration, on_progress, on_retry):
    def hook(d):
        if JOBS.get(job, {}).get("cancel"):
            raise yt_dlp.utils.DownloadCancelled("cancelled by user")
        if d.get("status") == "downloading":
            on_progress(d)

    opts = base_opts(client)
    opts.update(outtmpl=str(DOWNLOAD_DIR / f"{job}.%(ext)s"), max_filesize=MAX_UPLOAD_BYTES,
                progress_hooks=[hook], merge_output_format="mp4")

    if kind == "audio":
        opts.update(format="bestaudio/best", postprocessors=[
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": str(audio_kbps(duration))},
            {"key": "FFmpegMetadata"},
        ])
        attempts = [(None, None, False)]

    last, too_big = None, False
    for i, (h, fid, va) in enumerate(attempts):
        cleanup_job(job)
        if kind != "audio":
            opts["format"] = _video_format(h, fid, va)
        if i > 0:
            on_retry()
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except yt_dlp.utils.DownloadCancelled:
            raise
        except Exception as exc:
            last = exc
            m = str(exc).lower()
            if "max-filesize" in m or "larger than" in m:
                too_big = True
            if kind == "audio":
                if too_big:
                    raise TooBig()
                raise
            log.info("Download attempt %s failed: %s", i + 1, str(exc)[:200])
            continue
        if isinstance(info, dict) and info.get("_type") == "playlist" and info.get("entries"):
            info = next((e for e in info["entries"] if e), info)
        path = find_output(job, kind)
        if path and path.stat().st_size <= MAX_UPLOAD_BYTES:
            return path, info
        too_big = True
    if too_big:
        raise TooBig()
    if last:
        raise last
    raise TooBig()


def friendly_error_key(exc):
    m = str(exc).lower()
    if "confirm your age" in m or "age-restricted" in m or "age restricted" in m:
        return "err_age"
    if "not a bot" in m or "sign in to confirm" in m:
        return "err_bot"
    if "drm" in m:
        return "err_drm"
    if "requested format is not available" in m or "format is not available" in m:
        return "err_format"
    if any(x in m for x in ("private video", "this video is private", "login required", "log in", "sign in",
                            "members-only", "members only", "join this channel", "requires authentication",
                            "cookies", "rate-limit reached")):
        return "err_private"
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


# =====================================================================
# Core user flow:  link -> card -> (thumb | audio | video->quality) -> options again
# =====================================================================
def quality_label(h):
    return {2160: "4K · 2160p", 1440: "2K · 1440p"}.get(h, f"{h}p")


def options_markup(lang, token, rec):
    d = rec["done"]
    mk = lambda k, txt: ("✅ " if k in d else "") + txt
    return Markup([
        [Btn(mk("t", t(lang, "btn_thumb")), callback_data=f"dl:{token}:t"),
         Btn(mk("a", t(lang, "btn_audio")), callback_data=f"dl:{token}:a")],
        [Btn(mk("v", t(lang, "btn_video")), callback_data=f"m:{token}:v")],
    ])


def quality_markup(lang, token, rec):
    rows = []
    if rec["buckets"]:
        rows.append([Btn(t(lang, "btn_auto"), callback_data=f"dl:{token}:vbest")])
    btns = []
    for h, b in sorted(rec["buckets"].items()):
        size = b.get("size")
        big = bool(size and size > MAX_UPLOAD_BYTES)
        label = ("🔒 " if big else "🎬 ") + quality_label(h) + (f" · ~{human_size(size)}" if size else "")
        btns.append(Btn(label, callback_data=f"{'big' if big else 'dl'}:{token}:v{h}"))
    if not btns:
        btns.append(Btn(t(lang, "btn_video") + " (Best)", callback_data=f"dl:{token}:vbest"))
    for i in range(0, len(btns), 2):
        rows.append(btns[i:i + 2])
    rows.append([Btn(t(lang, "btn_back"), callback_data=f"m:{token}:main")])
    return Markup(rows)


def card_text(lang, rec):
    uploader = f"👤 {esc(rec['uploader'])}\n" if rec["uploader"] else ""
    return t(lang, "card", title=esc(rec["title"][:150]), uploader=uploader,
             duration=human_duration(rec["duration"], lang), platform=esc(rec["platform"]))


async def send_options(context, chat_id, lang, token, rec):
    """After any finished action: show what else can be taken from the same link."""
    done_all = {"t", "a", "v"} <= rec["done"]
    key = "all_done" if done_all else "more"
    await send(context, chat_id, t(lang, key, title=esc(rec["title"][:120])), options_markup(lang, token, rec))


async def analyze_link(update, context, lang, url):
    chat_id = update.effective_chat.id
    host = host_of(url)
    if not host_allowed(host):
        await send(context, chat_id, t(lang, "bad_host"))
        return
    status = await send(context, chat_id, t(lang, "analyzing"))
    try:
        rec = await asyncio.wait_for(asyncio.to_thread(ydl_info, url), timeout=150)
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
    rec["platform"] = platform_of(url)
    if rec["platform"] == "Other":
        rec["platform"] = host
    token = put_link(rec)
    card = card_text(lang, rec)
    markup = options_markup(lang, token, rec)
    try:
        if rec["thumbnail"]:
            await context.bot.send_photo(chat_id, rec["thumbnail"], caption=card[:1024],
                                         parse_mode=ParseMode.HTML, reply_markup=markup)
            await status.delete()
            return
    except TelegramError as exc:
        log.info("Thumbnail card failed (%s); using text card", exc)
    await safe_edit(status, card, markup)


async def notify_admins(context, text, markup=None):
    for aid in ADMIN_IDS:
        try:
            await send(context, aid, text, markup)
        except TelegramError:
            pass


async def run_download(context, user, chat_id, lang, token, rec, kind, opt):
    try:
        await _run_download(context, user, chat_id, lang, token, rec, kind, opt)
    finally:
        ACTIVE_USERS.discard(user.id)        # never leave a user stuck on "download in progress"


async def _run_download(context, user, chat_id, lang, token, rec, kind, opt):
    job = secrets.token_hex(4)
    JOBS[job] = {"cancel": False}
    platform = rec["platform"]
    loop = asyncio.get_running_loop()
    status = await send(context, chat_id, t(lang, "queued" if DL_SEM.locked() else "starting"),
                        Markup([[Btn(t(lang, "b_cancel"), callback_data=f"cx:{job}")]]))
    path, show_more = None, True
    try:
        async with DL_SEM:
            progress = Progress(loop, status, lang, job)
            await safe_edit(status, t(lang, "starting"), progress.markup)

            def on_retry():
                asyncio.run_coroutine_threadsafe(safe_edit(status, t(lang, "retry_lower"), progress.markup), loop)

            attempts = [(None, None, False)] if kind == "audio" else build_attempts(rec, opt)
            path, info = await asyncio.to_thread(
                download_media, rec["url"], kind, attempts, rec.get("client"), job, rec["duration"],
                progress, on_retry)

        await safe_edit(status, t(lang, "uploading"))
        me = context.bot.username or ""
        footer = f"\n\n🤖 @{me}" if me else ""
        title = rec["title"]
        size_kw = dict(read_timeout=600, write_timeout=600, connect_timeout=30, pool_timeout=60)
        height = info.get("height") or 0
        with path.open("rb") as fh:
            if kind == "audio":
                await context.bot.send_audio(
                    chat_id, fh, filename=safe_filename(title, "mp3"), title=title[:64],
                    performer=(rec["uploader"] or "GTS Media Downloader")[:64],
                    duration=int(rec["duration"] or 0) or None,
                    caption=f"🎵 {title[:200]}{footer}", **size_kw)
            elif height > 1080 or path.suffix.lower() != ".mp4":
                # 2K/4K is usually VP9/AV1 -> Telegram can't preview it inline, so send as a file (no quality loss)
                await context.bot.send_document(
                    chat_id, fh, filename=safe_filename(title, path.suffix.lstrip(".") or "mp4"),
                    caption=f"🎬 {title[:180]} · {height}p{footer}", **size_kw)
            else:
                await context.bot.send_video(
                    chat_id, fh, filename=safe_filename(title, "mp4"),
                    caption=f"🎬 {title[:200]}{footer}", supports_streaming=True,
                    duration=int(rec["duration"] or 0) or None,
                    width=info.get("width"), height=info.get("height"), **size_kw)
        await status.delete()
        rec["done"].add("a" if kind == "audio" else "v")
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
            show_more = key in ("err_format", "err_network", "err_generic", "err_unavailable")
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
    if show_more:
        try:
            await send_options(context, chat_id, lang, token, rec)
        except TelegramError:
            pass


async def send_thumbnail(context, user, chat_id, lang, rec):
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
    rec["done"].add("t")
    await adb(log_download, user.id, rec["platform"], "thumb", "ok")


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
    elif data.split(":", 1)[0] in ("dl", "m", "big"):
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
    mb = MAX_UPLOAD_BYTES // (1024 * 1024)
    try:
        prefix, token, opt = data.split(":")
    except ValueError:
        return
    rec = get_link(token)
    if not rec:
        await cb.answer(t(lang, "expired"), True)
        return

    if prefix == "big":
        size = rec["buckets"].get(int(opt[1:]), {}).get("size")
        await cb.answer(t(lang, "big_alert", size=human_size(size), mb=mb), True)
        return

    if prefix == "m":                                   # menu navigation
        await cb.answer()
        if opt == "v":
            await smart_edit(context, q.message,
                             t(lang, "quality_title", title=esc(rec["title"][:100]), mb=mb),
                             quality_markup(lang, token, rec))
        else:
            await smart_edit(context, q.message, card_text(lang, rec), options_markup(lang, token, rec))
        return

    if opt == "t":                                      # thumbnail
        await cb.answer()
        await strip_buttons(q.message)
        await send_thumbnail(context, user, chat_id, lang, rec)
        await send_options(context, chat_id, lang, token, rec)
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
                [Btn("📘 Admin Guide", callback_data="admin:guide"), Btn("🏠 Main Menu", callback_data="home")],
            ]))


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
ADMIN_COMMANDS = USER_COMMANDS + [BotCommand("admin", "🛠 Admin panel")]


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
                     ("admin", admin_cmd), ("adminhelp", adminhelp_cmd),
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
    try:
        init_db()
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
