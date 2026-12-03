# GTS Media Downloader — Setup Guide (বাংলা)

**Creator/Admin ID:** `7926785649`  
**Hosting target:** Render Background Worker  
**Bot display name:** GTS Media Downloader

## কী কী আছে
- `/start` এবং inline main menu
- Configurable channel join gate ও Verify
- Welcome message এবং welcome photo
- Video / MP3 audio / thumbnail retrieval for supported public URLs
- Admin panel: `/admin`
- All Message / Broadcast with custom URL buttons
- User/download statistics
- SQLite storage

## গুরুত্বপূর্ণ সীমাবদ্ধতা
1. Bot কেবল অনুমতিপ্রাপ্ত, পাবলিক এবং extractor-supported কনটেন্টের জন্য তৈরি। Private, login-protected, DRM-protected বা paywalled কনটেন্ট ডাউনলোড করে না।
2. কপিরাইট/প্ল্যাটফর্মের শর্ত মেনে কনটেন্ট ব্যবহার করতে হবে। এই প্রজেক্ট ভিডিও থেকে watermark সরায় না।
3. Telegram Bot API-তে আপলোড সাইজ সীমা আছে। বড় ভিডিও পাঠানো সম্ভব নাও হতে পারে।
4. WhatsApp-এর ব্যক্তিগত/স্ট্যাটাস/লগইন-সুরক্ষিত লিংক সাধারণত সমর্থিত নয়। সব প্ল্যাটফর্মের সব লিংক কাজ করবে—এমন নিশ্চয়তা নেই।
5. Render Persistent Disk সাধারণত paid plan-নির্ভর। Disk ছাড়া SQLite ফাইল deploy/restart-এর পর হারিয়ে যেতে পারে। Production-এ persistent disk বা managed database ব্যবহার করো।

## 1) Telegram Bot তৈরি
1. Telegram-এ `@BotFather` খোলো।
2. `/newbot` পাঠিয়ে নাম ও username সেট করো।
3. BotFather-এর token কপি করো। Token কাউকে দেবে না, GitHub-এ upload করবে না।

## 2) Render-এ deploy
1. ZIP extract করে project GitHub repository-তে upload করো।
2. Render-এ New > Blueprint থেকে repository connect করো, অথবা Background Worker তৈরি করো।
3. Environment Variables-এ `BOT_TOKEN` যোগ করো।
4. `CREATOR_ID` হবে `7926785649`।
5. `render.yaml`-এর persistent disk plan তোমার Render account-এ উপলভ্য কি না দেখে নাও।
6. Deploy করো। Logs-এ `GTS Media Downloader started` দেখলে worker চালু।

## 3) প্রথম Admin ব্যবহার
Bot-এ নিজের account থেকে `/admin` পাঠাও।

### Channel যোগ
`/addchannel @YourChannel https://t.me/YourChannel`

- Bot-কে প্রতিটি চ্যানেলে Admin করতে হবে।
- Membership status দেখার অনুমতি থাকতে হবে।
- Public channel username ব্যবহার করাই সহজ।
- Private channel হলে invite link এবং numeric chat ID-এর জন্য আলাদা configuration দরকার; এই starter version-এ public username flow ব্যবহার করো।

Channel list দেখতে `/channels`; বাদ দিতে `/delchannel @YourChannel`।

### Welcome Message
Admin Panel > Welcome Message। `{name}` দিলে ব্যবহারকারীর first name বসবে।

### Welcome Photo
Admin Panel > Welcome Photo-তে ছবি পাঠাও। Telegram file_id সংরক্ষিত হবে।

### Broadcast / All Message
Admin Panel > All Message / Broadcast:
1. মেসেজ পাঠাও।
2. প্রতি লাইনে `Button name | https://example.com` দিয়ে URL button যোগ করো।
3. বাটন না চাইলে `SKIP` পাঠাও।
4. Preview দেখে `Send to all` চাপো।

শুধু আগে `/start` করা ব্যবহারকারীদের কাছে broadcast যাবে। Block করা বা bot-এ আর মেসেজ পাঠানো যায় না এমন ব্যবহারকারীদের failed হিসেবে চিহ্নিত করা হয়। Telegram rate limit মানতে broadcast ধীরে পাঠানো হয়।

## 4) Local test
Python 3.11+ এবং FFmpeg ইনস্টল করে:
```bash
pip install -r requirements.txt
export BOT_TOKEN="YOUR_BOT_TOKEN"
export CREATOR_ID="7926785649"
python bot.py
```

Windows PowerShell:
```powershell
$env:BOT_TOKEN="YOUR_BOT_TOKEN"
$env:CREATOR_ID="7926785649"
python bot.py
```

## Security
- Bot token গোপন রাখবে।
- GitHub-এ `.env`, database, token বা ব্যক্তিগত তথ্য upload করবে না।
- Admin ID নিজের Telegram numeric ID দিয়ে যাচাই করবে।
- প্রথম deploy-এর পর `/admin`, `/channels`, `/start` পরীক্ষা করবে।
