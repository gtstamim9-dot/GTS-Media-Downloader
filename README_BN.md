# 🎬 GTS Media Downloader — Premium Edition

Telegram ভিডিও / MP3 / থাম্বনেইল ডাউনলোডার বট। **Render (Free) + Supabase (Free)** এ চলে।

## ✨ ইউজার কীভাবে ব্যবহার করবে (৩ ধাপ)
1. ভিডিওর লিংক কপি করে বটে পেস্ট করো
2. প্রিভিউ কার্ড আসবে → **🎬 কোয়ালিটি / 🎵 MP3 / 🖼 থাম্বনেইল** বেছে নাও
3. প্রোগ্রেস বার দেখো → ফাইল চ্যাটে চলে আসবে

## 🆕 এই ভার্সনে কী কী ঠিক ও নতুন হয়েছে

### 🐞 বাগ ফিক্স
| সমস্যা | ফিক্স |
|---|---|
| `INSERT OR REPLACE` (SQLite কোড) Postgres-এ **Channel যোগ করলে ক্র্যাশ** করত | সঠিক PostgreSQL `ON CONFLICT` |
| Render-এর generated `WEBHOOK_SECRET`-এ `/ + =` থাকলে Telegram webhook ব্যর্থ হতে পারত | secret থেকে নিরাপদ hash token তৈরি |
| একজনের ডাউনলোড চললে **বাকি সবার বট আটকে যেত** | concurrent updates + download queue |
| ডাটাবেস কল বটকে ব্লক করত, প্রতি মেসেজে নতুন SSL কানেকশন | Connection pool + memory cache + auto-retry |
| Channel Join না করেও ডাউনলোড মোডে লিংক দিলে gate বাইপাস হতো | সব পথে gate চেক |
| Support URL ফাঁকা থাকলে `https://t.me/` বাটনে মেনু ক্র্যাশ করতে পারত | সেট না থাকলে বাটন লুকানো |
| `/cancel` সাধারণ ইউজারকেও Admin মেনু দেখাত | ইউজার/অ্যাডমিন আলাদা |
| বড় ফাইলে `best` ফরম্যাটে ফেল, ভুল ফাইল এক্সটেনশন | কোয়ালিটি ladder + auto-fallback, `mp4` merge |
| পুরোনো YouTube `android` client সেটিং | yt-dlp-র নিজস্ব ডিফল্ট + Deno runtime |
| Render sleep থেকে উঠলে পুরোনো বাটন ক্লিকে error | সব callback নিরাপদ |
| Exact-host allow-list (`music.youtube.com`, `web.facebook.com` বাদ পড়ত) | সাবডোমেইনসহ সাপোর্ট |

### 💎 প্রিমিয়াম ফিচার
- 🔗 **লিংক-ফার্স্ট**: শুধু লিংক পাঠাও (লিংকসহ ফরওয়ার্ড করা মেসেজেও চলে)
- 🖼 **প্রিভিউ কার্ড**: থাম্বনেইল, টাইটেল, চ্যানেল, সময়কাল
- 🎞 **কোয়ালিটি বাটন** (240p–1080p) ফাইল-সাইজ আনুমানিক দেখায়; ৫০ MB-এর বেশি হলে লুকানো
- 📉 ফাইল বড় হলে বট **নিজে কম কোয়ালিটিতে আবার চেষ্টা** করে
- 🎵 MP3 — ব্যাটারি/সাইজ অনুযায়ী বিটরেট অটো (192→48 kbps), টাইটেল ও আর্টিস্ট ট্যাগসহ
- 📊 **লাইভ প্রোগ্রেস বার** + **❌ Cancel** বাটন
- 🌍 **বাংলা / English** (`/language`)
- 📖 গাইড, সমর্থিত সাইট, আমার স্ট্যাটাস, বটের কমান্ড মেনু (/ চাপলে দেখা যায়)
- 🧹 বন্ধ হওয়া/ফেল ডাউনলোডের ফাইল অটো মুছে যায়
- ✅ Verify সফল হলে আগের পাঠানো লিংক অটো প্রসেস হয়
- 🚦 ইউজারপ্রতি দৈনিক লিমিট, একসাথে একটি ডাউনলোড, ভিডিও সর্বোচ্চ দৈর্ঘ্য

### 🛠 Admin Panel (`/admin`)
- 📊 বিস্তারিত স্ট্যাটাস: মোট/অ্যাক্টিভ/আজকের নতুন ইউজার, আজকের ডাউনলোড/ব্যর্থ, **টপ প্ল্যাটফর্ম**
- 📢 **Broadcast**: টেক্সট, **ছবি, ভিডিও, ফাইল** যেকোনো কিছু + URL বাটন + Preview + অগ্রগতি রিপোর্ট
- 📣 Channel: শুধু `/addchannel @username` — বট নিজে টাইটেল/লিংক নেয় ও Admin কি না চেক করে
- 🚫 `/ban ID` · `/unban ID` · `/user ID`
- 🚦 দৈনিক লিমিট সেট, 🛠 Maintenance মোড ON/OFF, 👥 সর্বশেষ ইউজার
- একাধিক Admin: `ADMIN_IDS=111,222`
- চ্যানেল চেক ব্যর্থ বা YouTube block হলে Admin-কে অটো নোটিফিকেশন

---

## 🚀 সেটআপ

### A) Supabase ডাটাবেস
1. supabase.com → New Project (`gts-media-downloader`), Database password সেভ রাখো
2. **Connect → Session pooler** connection string কপি করো (Render IPv4 ব্যবহার করে, তাই Direct নয়, **Session pooler** নাও)
3. `[YOUR-PASSWORD]` জায়গায় নিজের পাসওয়ার্ড বসাও

> আগের ডাটাবেস থাকলে ডেটা হারাবে না — নতুন কলাম/টেবিল বট নিজেই যোগ করে নেয়।

### B) GitHub
এই ZIP-এর সব ফাইল রিপোজিটরির রুটে replace করো (`bot.py`, `Dockerfile`, `requirements.txt`, `render.yaml`)। `.env` বা টোকেন কখনো আপলোড করবে না।

### C) Render
**Environment Variables:**

| Key | Value |
|---|---|
| `BOT_TOKEN` | BotFather টোকেন |
| `DATABASE_URL` | Supabase Session pooler string |
| `WEBHOOK_SECRET` | Generate Value অথবা যেকোনো লম্বা random লেখা |
| `ADMIN_IDS` | `7926785649` (আগের `CREATOR_ID` ও কাজ করবে) |

Start Command ফাঁকা রাখো (Dockerfile চলবে) → **Manual Deploy → Clear build cache & deploy**।

### D) প্রথম টেস্ট
1. Logs-এ `Bot ready: @...` ও `Webhook set` দেখো
2. `/start` → একটি YouTube/TikTok লিংক পাঠাও
3. `/admin` খুলে Welcome Text/Photo, Support URL সেট করো
4. Force-join চাইলে বটকে চ্যানেলে **Admin** বানিয়ে `/addchannel @YourChannel`

## ⚙️ ঐচ্ছিক সেটিং
`DAILY_LIMIT`, `MAX_CONCURRENT` (Free-এ ১–২), `MAX_DURATION_MIN`, `DEFAULT_LANG`, `KEEP_ALIVE`, `TZ_NAME` — বিস্তারিত `.env.example`-এ।

## ⚠️ সৎ সীমাবদ্ধতা (জেনে রাখো)
- **YouTube + Render Free:** YouTube ডাটাসেন্টার IP প্রায়ই "Sign in to confirm you're not a bot" বলে ব্লক করে। এটা কোডের দোষ নয়। সমাধান: (১) TikTok/Facebook/Instagram/X স্বাভাবিক চলবে, (২) `cookies.txt` এক্সপোর্ট করে base64 করে `YT_COOKIES_B64`-এ দাও — **আলাদা একটি YouTube অ্যাকাউন্ট ব্যবহার করো**, কারণ অ্যাকাউন্ট ব্যান হতে পারে, (৩) নির্ভরযোগ্য চাইলে সাধারণ VPS-এ চালাও (`RENDER_EXTERNAL_URL` ছাড়া বট polling মোডে চলে)।
- **৫০ MB সীমা:** Telegram Bot API-র সীমা। এর বেশি চাইলে নিজস্ব Local Bot API Server লাগবে (Free hosting-এ সম্ভব নয়)।
- **Render Free sleep:** ১৫ মিনিট ট্রাফিক না পেলে ঘুমায়; বট নিজে ১০ মিনিটে পিং করে (`KEEP_ALIVE=1`), তবু নিশ্চয়তা নেই। বাড়তি নিরাপত্তায় UptimeRobot-এ `https://YOUR-APP.onrender.com/healthz` ৫ মিনিট পরপর মনিটর করো।
- Render Free-এর 512 MB RAM: তাই একসাথে সর্বোচ্চ `MAX_CONCURRENT` টি ডাউনলোড চলে, বাকিরা লাইনে থাকে।
- Supabase Free প্রজেক্ট ১ সপ্তাহ নিষ্ক্রিয় থাকলে pause হয় → Dashboard থেকে Restore করো।
- yt-dlp নিয়মিত আপডেট দরকার: মাসে একবার "Clear build cache & deploy" করলে সর্বশেষ ভার্সন আসবে।
- শুধু নিজের বা অনুমতিপ্রাপ্ত পাবলিক কনটেন্ট ডাউনলোড করো। প্রাইভেট/DRM সমর্থিত নয়, watermark সরানো হয় না।

## 🔐 নিরাপত্তা
টোকেন/ডাটাবেস লিংক/cookies কাউকে দেবে না, GitHub-এ তুলবে না। ফাঁস হলে BotFather থেকে token revoke করো ও Supabase পাসওয়ার্ড বদলাও।

## 🧯 Troubleshooting
| লক্ষণ | সমাধান |
|---|---|
| `DATABASE_URL is missing` | Render Environment-এ যোগ করো |
| `password authentication failed` | Supabase পাসওয়ার্ড/স্ট্রিং মেলাও |
| `connection refused` / IPv6 error | **Session pooler** string ব্যবহার করো |
| বট দেরিতে উত্তর দেয় | Render sleep থেকে উঠছে (~১ মিনিট) |
| YouTube "বট-চেক" মেসেজ | উপরের YouTube অংশ দেখো |
| চ্যানেল Verify হয় না | বট চ্যানেলের Admin কি না দেখো; `/channels` |
| Webhook ত্রুটি | Logs-এ `set_webhook failed` দেখো; `BOT_TOKEN` যাচাই করো |
