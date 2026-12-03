import os
import re
import json
import asyncio
import logging
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
)
from telegram.constants import ChatMemberStatus
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters
)

# ---------------- Configuration ----------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CREATOR_ID = int(os.getenv("CREATOR_ID", "7926785649"))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
MAX_UPLOAD_BYTES = 49 * 1024 * 1024  # keep below Telegram Bot API upload limit
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "./data/downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO")
)
log = logging.getLogger("gts-media-downloader")

# Public media platforms supported by yt-dlp. This is a safety allow-list,
# not a guarantee that every post or URL can be downloaded.
ALLOWED_HOSTS = {
    "youtube.com", "www.youtube.com", "youtu.be", "m.youtube.com",
    "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "facebook.com", "www.facebook.com", "m.facebook.com", "fb.watch",
    "instagram.com", "www.instagram.com",
    "twitter.com", "www.twitter.com", "x.com", "www.x.com",
    "reddit.com", "www.reddit.com", "redd.it",
    "pinterest.com", "www.pinterest.com", "pin.it",
    "vimeo.com", "www.vimeo.com", "dailymotion.com", "www.dailymotion.com",
    "twitch.tv", "www.twitch.tv"
}

# ---------------- Persistent PostgreSQL store ----------------
import psycopg2
from psycopg2.extras import RealDictCursor
from contextlib import contextmanager

class DBConnection:
    """Tiny compatibility wrapper so existing query helpers work with Postgres."""
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=()):
        query = query.replace("?", "%s")
        cursor = self.connection.cursor(cursor_factory=RealDictCursor)
        cursor.execute(query, params)
        return cursor

    def commit(self):
        self.connection.commit()

    def close(self):
        self.connection.close()

@contextmanager
def db():
    if not DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL is missing. Create a free PostgreSQL database and add its connection string."
        )
    last_error = None
    raw = None
    for attempt in range(1, 6):
        try:
            raw = psycopg2.connect(
                DATABASE_URL,
                sslmode="require",
                connect_timeout=15,
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=3,
            )
            break
        except psycopg2.Error as exc:
            last_error = exc
            log.warning("PostgreSQL connection attempt %s/5 failed: %s", attempt, exc)
            if attempt < 5:
                import time
                time.sleep(min(attempt * 3, 12))
    if raw is None:
        raise RuntimeError(f"Could not connect to PostgreSQL after 5 attempts: {last_error}")
    con = DBConnection(raw)
    try:
        yield con
        con.commit()
    except Exception:
        raw.rollback()
        raise
    finally:
        con.close()

def init_db():
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id BIGINT PRIMARY KEY, first_name TEXT, username TEXT,
            joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, downloads INTEGER DEFAULT 0,
            blocked INTEGER DEFAULT 0
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS channels (
            chat_id TEXT PRIMARY KEY, title TEXT, join_url TEXT
        )""")

def setting(key, default=""):
    with db() as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

def set_setting(key, value):
    with db() as con:
        con.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value))

def save_user(user):
    if not user:
        return
    with db() as con:
        con.execute("""INSERT INTO users(user_id,first_name,username)
            VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET
            first_name=excluded.first_name, username=excluded.username""",
            (user.id, user.first_name or "", user.username or ""))

def user_ids():
    with db() as con:
        return [r["user_id"] for r in con.execute(
            "SELECT user_id FROM users WHERE blocked=0"
        ).fetchall()]

def stats():
    with db() as con:
        total = con.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        active = con.execute("SELECT COUNT(*) n FROM users WHERE blocked=0").fetchone()["n"]
        downloads = con.execute("SELECT COALESCE(SUM(downloads),0) n FROM users").fetchone()["n"]
        return total, active, downloads

def add_download(user_id):
    with db() as con:
        con.execute("UPDATE users SET downloads=downloads+1 WHERE user_id=?", (user_id,))

def add_channel(chat_id, title, join_url):
    with db() as con:
        con.execute("INSERT OR REPLACE INTO channels(chat_id,title,join_url) VALUES(?,?,?)",
                    (str(chat_id), title, join_url))

def remove_channel(chat_id):
    with db() as con:
        con.execute("DELETE FROM channels WHERE chat_id=?", (str(chat_id),))

def channels():
    with db() as con:
        return con.execute("SELECT * FROM channels ORDER BY title").fetchall()

# ---------------- UI helpers ----------------
def is_admin(user_id):
    return user_id == CREATOR_ID

def main_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎬 Video Download", callback_data="download:video")],
        [InlineKeyboardButton("🎵 Audio MP3", callback_data="download:audio"),
         InlineKeyboardButton("🖼 Thumbnail", callback_data="download:thumb")],
        [InlineKeyboardButton("📊 My Statistics", callback_data="my_stats"),
         InlineKeyboardButton("📞 Support", url=setting("support_url", "https://t.me/"))],
    ])

def admin_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 All Message / Broadcast", callback_data="admin:broadcast")],
        [InlineKeyboardButton("📣 Channel Settings", callback_data="admin:channels")],
        [InlineKeyboardButton("✍️ Welcome Message", callback_data="admin:welcome")],
        [InlineKeyboardButton("🖼 Welcome Photo", callback_data="admin:welphoto")],
        [InlineKeyboardButton("📊 Bot Statistics", callback_data="admin:stats")],
        [InlineKeyboardButton("🔗 Support URL", callback_data="admin:support")],
        [InlineKeyboardButton("⬅️ Main Menu", callback_data="home")],
    ])

async def send_welcome(update, context):
    text = setting("welcome_text", "আসসালামু আলাইকুম {name}!\n\nWelcome to GTS Media Downloader.\nনিচের মেনু থেকে একটি অপশন বেছে নাও।")
    text = text.replace("{name}", update.effective_user.first_name or "বন্ধু")
    photo = setting("welcome_photo", "")
    if photo:
        try:
            await update.effective_message.reply_photo(
                photo=photo, caption=text, reply_markup=main_keyboard()
            )
            return
        except Exception:
            log.exception("Could not send configured welcome photo")
    await update.effective_message.reply_text(text, reply_markup=main_keyboard())

async def check_membership(user_id, context):
    for ch in channels():
        try:
            member = await context.bot.get_chat_member(ch["chat_id"], user_id)
            if member.status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
                return False
        except Exception:
            # Fail closed: admin must add the bot to the channel and grant
            # permission to inspect membership.
            log.exception("Membership check failed for channel %s", ch["chat_id"])
            return False
    return True

async def show_join_gate(update, context):
    rows = []
    for ch in channels():
        rows.append([InlineKeyboardButton("Join " + (ch["title"] or "Channel"),
                                           url=ch["join_url"])])
    rows.append([InlineKeyboardButton("✅ Verify", callback_data="verify")])
    text = "🔒 Bot ব্যবহার করতে আগে নিচের চ্যানেলগুলোতে Join করো, তারপর Verify চাপো।"
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))
    else:
        await update.effective_message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))

async def ensure_access(update, context):
    user = update.effective_user
    save_user(user)
    if is_admin(user.id):
        return True
    if not await check_membership(user.id, context):
        await show_join_gate(update, context)
        return False
    return True

# ---------------- Downloading ----------------
def validate_url(url):
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise ValueError("সঠিক http/https লিংক দাও।")
    host = (urlparse(url).hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError("এই প্ল্যাটফর্মটি এখনো allow-list-এ নেই।")
    return url

def ydl_info(url):
    opts = {
        "quiet": True, "no_warnings": True, "skip_download": True,
        "noplaylist": True, "socket_timeout": 20,
        "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)

def download_media(url, mode):
    outtmpl = str(DOWNLOAD_DIR / "%(id)s.%(ext)s")
    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "outtmpl": outtmpl, "restrictfilenames": True,
        "socket_timeout": 25, "retries": 2, "fragment_retries": 2,
        "max_filesize": MAX_UPLOAD_BYTES,
        "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
    }
    if mode == "audio":
        opts.update({
            "format": "bestaudio/best",
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                "preferredquality": "192"}],
        })
    else:
        opts["format"] = "best[ext=mp4][filesize<49M]/best[filesize<49M]/best"
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = Path(ydl.prepare_filename(info))
        if mode == "audio":
            path = path.with_suffix(".mp3")
        return path, info

async def handle_download(update, context, url, mode):
    msg = await update.effective_message.reply_text("⏳ লিংক পরীক্ষা করা হচ্ছে...")
    path = None
    try:
        url = validate_url(url)
        info = await asyncio.to_thread(ydl_info, url)
        title = (info.get("title") or "Media")[:180]
        if mode == "thumb":
            thumb = info.get("thumbnail")
            if not thumb:
                await msg.edit_text("এই ভিডিওর thumbnail পাওয়া যায়নি।")
                return
            await msg.delete()
            await update.effective_message.reply_photo(thumb, caption=f"🖼 {title}")
            add_download(update.effective_user.id)
            return

        await msg.edit_text("⬇️ ডাউনলোড শুরু হয়েছে। একটু অপেক্ষা করো...")
        path, info = await asyncio.to_thread(download_media, url, mode)
        if not path.exists():
            raise RuntimeError("ডাউনলোড ফাইল পাওয়া যায়নি।")
        if path.stat().st_size > MAX_UPLOAD_BYTES:
            raise RuntimeError("ফাইলটি Telegram-এর আপলোড সীমার চেয়ে বড়।")
        await msg.delete()
        with path.open("rb") as f:
            if mode == "audio":
                await update.effective_message.reply_audio(
                    audio=InputFile(f, filename=f"{title[:60]}.mp3"),
                    title=title[:64]
                )
            else:
                await update.effective_message.reply_video(
                    video=InputFile(f, filename=f"{title[:60]}.mp4"),
                    caption=title[:900],
                    supports_streaming=True
                )
        add_download(update.effective_user.id)
    except Exception as e:
        log.exception("Download failed")
        try:
            await msg.edit_text(
                "❌ ডাউনলোড করা যায়নি। লিংকটি পাবলিক ও সমর্থিত কি না দেখো।\n"
                "প্রাইভেট/লগইন-সুরক্ষিত বা কপিরাইট-সুরক্ষিত কনটেন্ট সমর্থিত নয়।\n\n"
                f"কারণ: {str(e)[:250]}"
            )
        except Exception:
            pass
    finally:
        if path and path.exists():
            try:
                path.unlink()
            except Exception:
                pass

# ---------------- User handlers ----------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    save_user(update.effective_user)
    if not await ensure_access(update, context):
        return
    await send_welcome(update, context)

async def admin_command(update, context):
    if not is_admin(update.effective_user.id):
        return
    await update.effective_message.reply_text(
        "🛠 GTS Master Admin Panel", reply_markup=admin_keyboard()
    )

async def cancel(update, context):
    context.user_data.pop("flow", None)
    context.user_data.pop("broadcast_text", None)
    context.user_data.pop("broadcast_buttons", None)
    await update.effective_message.reply_text("কাজটি বাতিল করা হয়েছে।", reply_markup=admin_keyboard())

async def on_text(update, context):
    user = update.effective_user
    save_user(user)
    flow = context.user_data.get("flow")

    if is_admin(user.id) and flow:
        text = update.effective_message.text or ""
        if flow == "welcome":
            set_setting("welcome_text", text)
            context.user_data.pop("flow", None)
            await update.effective_message.reply_text("✅ Welcome Message সেভ হয়েছে।", reply_markup=admin_keyboard())
            return
        if flow == "channel":
            # Format: @channelusername | https://t.me/channelusername
            parts = [p.strip() for p in text.split("|", 1)]
            if len(parts) != 2:
                await update.effective_message.reply_text("এই ফরম্যাটে পাঠাও:\n@channelusername | https://t.me/channelusername")
                return
            add_channel(parts[0], parts[0], parts[1])
            context.user_data.pop("flow", None)
            await update.effective_message.reply_text("✅ Channel যোগ হয়েছে। Bot-কে ওই চ্যানেলে Admin করে membership check permission দাও।", reply_markup=admin_keyboard())
            return
        if flow == "support":
            if not text.startswith("https://t.me/"):
                await update.effective_message.reply_text("একটি https://t.me/ লিংক পাঠাও।")
                return
            set_setting("support_url", text)
            context.user_data.pop("flow", None)
            await update.effective_message.reply_text("✅ Support URL সেভ হয়েছে।", reply_markup=admin_keyboard())
            return
        if flow == "broadcast_text":
            context.user_data["broadcast_text"] = text
            context.user_data["flow"] = "broadcast_buttons"
            await update.effective_message.reply_text(
                "এখন বাটন পাঠাও। প্রতি লাইনে একটি করে এভাবে:\n"
                "Button name | https://example.com\n\n"
                "কোনো বাটন না চাইলে শুধু SKIP পাঠাও।"
            )
            return
        if flow == "broadcast_buttons":
            buttons = []
            if text.strip().upper() != "SKIP":
                for line in text.splitlines():
                    parts = [p.strip() for p in line.split("|", 1)]
                    if len(parts) == 2 and parts[0] and parts[1].startswith(("https://", "http://")):
                        buttons.append({"text": parts[0][:50], "url": parts[1]})
            context.user_data["broadcast_buttons"] = buttons
            context.user_data["flow"] = "broadcast_confirm"
            keyboard = [[InlineKeyboardButton("✅ Send to all", callback_data="admin:broadcast_send"),
                         InlineKeyboardButton("❌ Cancel", callback_data="admin:broadcast_cancel")]]
            preview = context.user_data["broadcast_text"][:3000]
            await update.effective_message.reply_text(
                "📢 Broadcast Preview:\n\n" + preview + "\n\n"
                f"Buttons: {len(buttons)}\nপ্রস্তুত হলে Send to all চাপো।",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )
            return

    if context.user_data.get("awaiting_url"):
        mode = context.user_data.pop("awaiting_url")
        await handle_download(update, context, text, mode)
        return

    if not await ensure_access(update, context):
        return
    await update.effective_message.reply_text(
        "মেনু থেকে একটি অপশন বেছে নাও অথবা /start লিখো।",
        reply_markup=main_keyboard()
    )

async def on_photo(update, context):
    user = update.effective_user
    if not is_admin(user.id):
        return
    if context.user_data.get("flow") == "welcome_photo":
        photo_id = update.effective_message.photo[-1].file_id
        set_setting("welcome_photo", photo_id)
        context.user_data.pop("flow", None)
        await update.effective_message.reply_text("✅ Welcome Photo সেভ হয়েছে।", reply_markup=admin_keyboard())

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    data = q.data or ""

    if data == "verify":
        if await check_membership(uid, context):
            await q.edit_message_text("✅ Verification successful! এখন /start চাপো।")
        else:
            await q.answer("তুমি এখনো সব চ্যানেলে Join করোনি।", show_alert=True)
        return

    if data.startswith("admin:"):
        if not is_admin(uid):
            await q.answer("এই অপশন শুধু Admin-এর জন্য।", show_alert=True)
            return
        action = data.split(":", 1)[1]
        if action == "broadcast":
            context.user_data["flow"] = "broadcast_text"
            await q.edit_message_text("যে মেসেজটি সবাইকে পাঠাতে চাও সেটি পাঠাও।\n/cancel দিয়ে বাতিল করতে পারবে।")
        elif action == "broadcast_cancel":
            context.user_data.pop("flow", None)
            await q.edit_message_text("Broadcast বাতিল হয়েছে।", reply_markup=admin_keyboard())
        elif action == "broadcast_send":
            body = context.user_data.get("broadcast_text")
            buttons = context.user_data.get("broadcast_buttons", [])
            if not body:
                await q.edit_message_text("Broadcast message পাওয়া যায়নি।", reply_markup=admin_keyboard())
                return
            markup = None
            if buttons:
                markup = InlineKeyboardMarkup([
                    [InlineKeyboardButton(b["text"], url=b["url"])] for b in buttons
                ])
            await q.edit_message_text("📤 Broadcast পাঠানো হচ্ছে...")
            sent = failed = 0
            for target in user_ids():
                try:
                    await context.bot.send_message(chat_id=target, text=body, reply_markup=markup)
                    sent += 1
                    await asyncio.sleep(0.04)
                except Exception:
                    failed += 1
                    with db() as con:
                        con.execute("UPDATE users SET blocked=1 WHERE user_id=?", (target,))
            context.user_data.pop("flow", None)
            context.user_data.pop("broadcast_text", None)
            context.user_data.pop("broadcast_buttons", None)
            await q.edit_message_text(
                f"✅ Broadcast শেষ।\nসফল: {sent}\nব্যর্থ: {failed}",
                reply_markup=admin_keyboard()
            )
        elif action == "channels":
            chs = channels()
            lines = ["📣 Configured Channels:"]
            for ch in chs:
                lines.append(f"• {ch['title']} — {ch['chat_id']}")
            lines.append("\nযোগ: /addchannel")
            lines.append("বাদ: /delchannel @username")
            await q.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ Add Channel", callback_data="admin:addchannel")],
                [InlineKeyboardButton("⬅️ Admin Menu", callback_data="admin:back")]
            ]))
        elif action == "addchannel":
            context.user_data["flow"] = "channel"
            await q.edit_message_text("চ্যানেল পাঠাও এই ফরম্যাটে:\n@channelusername | https://t.me/channelusername")
        elif action == "welcome":
            context.user_data["flow"] = "welcome"
            await q.edit_message_text("নতুন Welcome Message পাঠাও। {name} লিখলে ইউজারের নাম বসবে।")
        elif action == "welphoto":
            context.user_data["flow"] = "welcome_photo"
            await q.edit_message_text("নতুন Welcome Photo পাঠাও।")
        elif action == "stats":
            total, active, downloads = stats()
            await q.edit_message_text(
                f"📊 GTS Bot Statistics\n\n👥 Total users: {total}\n🟢 Active users: {active}\n⬇️ Successful downloads: {downloads}",
                reply_markup=admin_keyboard()
            )
        elif action == "support":
            context.user_data["flow"] = "support"
            await q.edit_message_text("Support Telegram URL পাঠাও।")
        elif action == "back":
            await q.edit_message_text("🛠 GTS Master Admin Panel", reply_markup=admin_keyboard())
        return

    if data == "home":
        if await ensure_access(update, context):
            await q.edit_message_text("GTS Media Downloader\nএকটি অপশন বেছে নাও:", reply_markup=main_keyboard())
        return
    if data == "my_stats":
        with db() as con:
            row = con.execute("SELECT downloads FROM users WHERE user_id=?", (uid,)).fetchone()
        await q.edit_message_text(f"📊 তোমার সফল ডাউনলোড: {row['downloads'] if row else 0}",
                                  reply_markup=main_keyboard())
        return
    if data.startswith("download:"):
        if not await ensure_access(update, context):
            return
        mode = data.split(":", 1)[1]
        context.user_data["awaiting_url"] = mode
        labels = {"video": "ভিডিও", "audio": "অডিও MP3", "thumb": "Thumbnail"}
        await q.edit_message_text(f"{labels.get(mode, 'মিডিয়া')} ডাউনলোড করতে পাবলিক ভিডিও লিংক পাঠাও।\n/cancel দিয়ে বাতিল করতে পারবে।")

# ---------------- Channel admin commands ----------------
async def addchannel_cmd(update, context):
    if not is_admin(update.effective_user.id):
        return
    if len(context.args) < 2:
        await update.effective_message.reply_text(
            "ব্যবহার:\n/addchannel @channelusername https://t.me/channelusername"
        )
        return
    add_channel(context.args[0], context.args[0], context.args[1])
    await update.effective_message.reply_text("✅ Channel added. Bot-কে channel admin করো।")

async def delchannel_cmd(update, context):
    if not is_admin(update.effective_user.id):
        return
    if not context.args:
        await update.effective_message.reply_text("ব্যবহার: /delchannel @channelusername")
        return
    remove_channel(context.args[0])
    await update.effective_message.reply_text("✅ Channel removed.")

async def channels_cmd(update, context):
    if not is_admin(update.effective_user.id):
        return
    chs = channels()
    await update.effective_message.reply_text(
        "Configured channels:\n" + ("\n".join(f"{c['title']} — {c['join_url']}" for c in chs) or "কোনো চ্যানেল সেট করা হয়নি।")
    )

async def post_init(app):
    log.info("GTS Media Downloader started; PostgreSQL connection verified")

def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN environment variable is required.")
    if not DATABASE_URL:
        raise SystemExit(
            "DATABASE_URL is missing. Render > Environment-এ Supabase Session Pooler connection string যোগ করো."
        )
    public_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if not public_url or not webhook_secret:
        raise SystemExit("RENDER_EXTERNAL_URL and WEBHOOK_SECRET are required for Render Web Service webhook mode.")

    init_db()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("addchannel", addchannel_cmd))
    app.add_handler(CommandHandler("delchannel", delchannel_cmd))
    app.add_handler(CommandHandler("channels", channels_cmd))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    # Render terminates TLS and forwards HTTPS requests to this internal port.
    port = int(os.getenv("PORT", "10000"))
    app.run_webhook(
        listen="0.0.0.0",
        port=port,
        url_path=webhook_secret,
        webhook_url=f"{public_url}/{webhook_secret}",
        secret_token=webhook_secret,
        drop_pending_updates=False,
        bootstrap_retries=-1,
    )

if __name__ == "__main__":
    main()
