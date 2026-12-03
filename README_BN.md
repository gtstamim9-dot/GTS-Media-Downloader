# GTS Media Downloader — Free Render Web Service Setup (বাংলা)

**Creator/Admin ID:** `7926785649`  
**Hosting:** Render Free Web Service (Webhook mode)  
**Database:** Supabase Free PostgreSQL  
**Bot display name:** GTS Media Downloader

## এই সংস্করণে কী বদলেছে
- Render Web Service-এর জন্য long-polling বাদ দিয়ে Telegram Webhook।
- `/var/data` এবং SQLite file dependency সম্পূর্ণ বাদ।
- অস্থায়ী download file `./data/downloads`-এ রাখা হয়; পাঠানোর পর ফাইল মুছে যায়।
- স্থায়ী User/Settings/Channel data Supabase PostgreSQL-এ থাকে, কারণ Render Free-এর local filesystem স্থায়ী নয়।
- Supabase PostgreSQL-এ user/settings/channel/download data সংরক্ষণ।
- Render Free Web Service-এর জন্য Dockerfile ও FFmpeg।
- Admin panel, channel verification, welcome message/photo, broadcast buttons, stats আগের মতো রাখা হয়েছে।

## বাস্তব Free-plan সীমাবদ্ধতা
- Render Free Web Service ১৫ মিনিট inbound traffic না পেলে sleep করে; পরের request-এ জাগতে প্রায় ১ মিনিট লাগতে পারে। তাই Bot সবসময় instant response দেবে—এমন নিশ্চয়তা নেই।
- Render Free filesystem ephemeral; database এখানে রাখা যাবে না।
- Supabase Free PostgreSQL-এ 500 MB database পাওয়া যায়; এক সপ্তাহ খুব কম activity হলে project pause হতে পারে। তখন Supabase dashboard থেকে restore করতে হবে।
- Free hosting-এর quota, availability ও provider terms পরিবর্তন হতে পারে। এটি hobby/testing setup, production uptime guarantee নয়।
- বড় ভিডিও, অনেক concurrent download বা দীর্ঘ processing Render-এর 512 MB free memory/সময় সীমা অতিক্রম করতে পারে। 49 MB-এর বেশি ফাইল পাঠানো হবে না।
- শুধুমাত্র নিজের বা ব্যবহারের অনুমতি থাকা পাবলিক কনটেন্ট ডাউনলোড করো। Private/login-protected/DRM-protected কনটেন্ট সমর্থিত নয়; এই সংস্করণ watermark সরায় না।
- সব প্ল্যাটফর্ম/সব লিংক কাজ করবে না। yt-dlp extractor availability ও সোশ্যাল মিডিয়ার পরিবর্তনের ওপর নির্ভর করে।

## Data কোথায় সেভ হয়?
- User, channel, welcome message/photo settings, download counts: Supabase PostgreSQL (`DATABASE_URL`)।
- Download চলাকালীন temporary media: project-এর বর্তমান directory-র `./data/downloads/`। কাজ শেষে ফাইল মুছে যায়।
- `/var/data` path আর ব্যবহার করা হয় না। `./data`-তে স্থায়ী user database রাখা হয়নি, কারণ Render Free redeploy/restart-এ local files মুছে যেতে পারে।

## A) Supabase Free Database তৈরি
1. Supabase-এ account খুলে New Project তৈরি করো।
2. Project name দাও `gts-media-downloader`।
3. Database password তৈরি করে নিরাপদে রাখো।
4. Project তৈরি হলে Settings → Database → Connection string-এ যাও।
5. URI/Connection string কপি করো। Password placeholder থাকলে নিজের database password বসাও।
6. Render-এর `DATABASE_URL` Environment Variable-এ পুরো connection string বসাবে।
7. যদি Supabase direct connection IPv6-এর কারণে Render থেকে না চলে, Supabase-এর Session pooler connection string ব্যবহার করো।

Supabase Free plan-এ database quota 500 MB। দীর্ঘদিন খুব কম activity থাকলে free project pause হতে পারে।

## B) GitHub-এ আপডেট
1. এই ZIP extract করো।
2. আগের GitHub repository-র পুরোনো project files-এর জায়গায় এই ZIP-এর files upload/replace করো।
3. `Dockerfile`, `render.yaml`, `requirements.txt`, `bot.py` root folder-এ আছে কি না দেখো।
4. `.env` বা Bot Token GitHub-এ কখনো upload করবে না।

## C) Render-এ আগের Web Service আপডেট
1. Render Dashboard → আগের `GTS-Media-Downloader` Web Service → Settings।
2. Environment → Environment Variables-এ:
   - `BOT_TOKEN` = BotFather token (আগের Secret value)
   - `CREATOR_ID` = `7926785649`
   - `DATABASE_URL` = Supabase connection string
   - `WEBHOOK_SECRET` = Render-এর Generate Value বা নিজে random 32+ character secret
3. Runtime/Build config Dockerfile ব্যবহার করছে কি না নিশ্চিত করো।
4. Start Command override করা থাকলে মুছে ফেলো, যাতে Dockerfile-এর `CMD ["python", "bot.py"]` চলে।
5. Save Changes → Manual Deploy → Deploy latest commit।

`RENDER_EXTERNAL_URL` এবং `PORT` Render নিজে সরবরাহ করে। এগুলো হাতে সেট করার দরকার নেই।

## D) প্রথমবার পরীক্ষা
1. Deploy logs-এ startup error নেই দেখো।
2. Telegram-এ Bot-এ `/start` পাঠাও।
3. নিজের account Creator ID হলে `/admin` পাঠাও।
4. Channel না দিলে সাধারণ user-দের verification gate থাকবে না।
5. Admin Panel থেকে Welcome Message ও Welcome Photo সেট করো।
6. Broadcast-এ মেসেজ পাঠিয়ে প্রতি লাইনে `Button name | https://example.com` দিয়ে URL button যোগ করো; বাটন না চাইলে `SKIP` পাঠাও।
7. Channel যোগ করতে `/addchannel @YourChannel https://t.me/YourChannel` ব্যবহার করো। Bot-কে ওই channel-এ Admin করতে হবে।

## E) Secret নিরাপত্তা
- Bot token কাউকে দেবে না; screenshot বা chat-এ পাঠাবে না।
- Supabase database password/connection string গোপন রাখবে।
- GitHub-এ `.env`, database URL, token বা secret commit করবে না।
- ভুল করে token প্রকাশ পেলে BotFather থেকে token revoke করে নতুন token সেট করো।

## F) Troubleshooting
- `DATABASE_URL missing`: Render Environment-এ variable যোগ করো।
- `password authentication failed`: Supabase connection string ও password যাচাই করো।
- `connection refused`: Supabase Session pooler connection string চেষ্টা করো।
- Bot start হলেও উত্তর দিতে দেরি: Render Free service sleep থেকে wake হচ্ছে।
- Supabase paused: Supabase Dashboard থেকে project restore করো।
- ভিডিও ডাউনলোড fail: URL public/supported কি না, extractor এবং file size পরীক্ষা করো।
