# 🤖 4-in-1 Social Media Downloader Bot

Ek hi Telegram bot — **Instagram + Snapchat + Telegram + YouTube** sab kuch download karta hai.
100% **inline button UI** (koi `/command` yaad rakhne ki zarurat nahi), **zero-login** by default,
aur **temp-file admin panel** (no database, no setup).

```
┌──────────────────────────────────────────────────────────────┐
│  📸 Instagram   👻 Snapchat   ✈️ Telegram   🎬 YouTube        │
│  DP · Stories   DP · Stories  DP · Posts   Video · Shorts    │
│  Highlights     Highlights    Stats·Search  Channel · Playlist│
│  Posts · Reels  Spotlight     Bulk · Stories MP3 · HD Thumb   │
└──────────────────────────────────────────────────────────────┘
```

| | |
|---|---|
| **Language** | Python 3.10+ |
| **Bot framework** | `python-telegram-bot` v21 (async, parallel updates) |
| **Storage** | JSON temp-file (`/tmp/admin_history.json`) — koi DB nahi |
| **Login needed** | ❌ kuch nahi (sab public). Optional: IG session + TG MTProto stories |
| **Lines of code** | ~11,400 (6 modules) |
| **UI language** | Hinglish 🇮🇳 |

---

## 📑 Table of Contents

1. [Features](#-features)
2. [Project Structure](#-project-structure)
3. [Quick Start](#-quick-start-5-minute-setup)
4. [Environment Variables](#-environment-variables)
5. [Commands Reference](#-commands-reference)
6. [Optional Logins](#-optional-logins)
7. [Admin Panel](#-admin-panel)
8. [HTTP Status Monitor](#-http-status-monitor)
9. [Deploy (systemd / pm2 / Docker)](#-deploy)
10. [Service API (developers)](#-service-api-developers)
11. [CLI Self-Tests](#-cli-self-tests)
12. [Troubleshooting](#-troubleshooting)
13. [Changelog](#-changelog)

---

## ✨ Features

### 📸 Instagram (`instagram_service.py`)
| Feature | Detail |
|---|---|
| 👤 **Profile Info + HD DP** | Public **aur Private** account ki full-resolution DP — **bina login** |
| ⭕ **Active Stories (24h)** | Saare current stories, album me |
| ✨ **Story Highlights** | Highlight picker → 10-10 snaps ke albums, "Next" pagination |
| 📸 **Post / Carousel** | Single photo, carousel album, video post |
| 🎬 **HD Reel** | Original quality reel video |
| 🔐 **Login (optional)** | ID+password ya session-id — private followed accounts ke stories/posts ke liye |

### 👻 Snapchat (`snapchat_service.py`) — 100% Zero-Login
| Feature | Detail |
|---|---|
| 👤 **Front + Background HD DP** | Dono profile pic (original quality) + **📂 HD Files** document ke roop me |
| ⭕ **Active Snap Stories** | Saare public snaps (photo + video) |
| ✨ **Snap Highlights** | Highlight list → snaps download + **📥 Send All Highlights** (saari highlights ek saath, 60 snaps tak) |
| 🔥 **Spotlight Video** | Snapchat Spotlight / shared link se video |
| 🟨 **HD Snapcode QR** | Vector-quality snapcode PNG/SVG |
| 🛡️ **Anti-403** | `curl_cffi` Chrome TLS impersonation (plain `requests` Snapchat par 403 deta hai) |

### ✈️ Telegram (`telegram_service.py`)
| Feature | Detail |
|---|---|
| 👤 **User / Channel / Group / Bot HD DP + Info** | Naam, bio, links, subscribers/members/online, verified badge, original `telesco.pe` photo |
| 📊 **Channel Stats** | Subscribers · Photos · Videos · Files · Links + description |
| 📢 **Public Channel Post Media** | Photo, video, **voice/audio**, round-video, document — ek post ke saare items |
| 🔎 **Channel Post Search** | Channel ke andar keyword se search (`t.me/s/<ch>?q=...`) → tappable results |
| 📥 **Bulk Media** | Channel ke last N posts ka saara media ek command me |
| ⭕ **Stories / 📌 Pinned Highlights** | MTProto (Telethon) ke through — 1-tap download, paginated |
| 🚪 **`/tglogout`** | MTProto session purge (privacy) |
| ⚡ **Zero-login fallback** | Login na ho to bhi DP/posts/stats/search/bulk sab chalta hai |

### 🎬 YouTube (`youtube_service.py`)
| Feature | Detail |
|---|---|
| 🎬 **Video / Shorts / Live MP4** | `yt-dlp` engine + `ffmpeg` merge → 360p / 720p / 1080p / ⭐ Best / **🎵 MP3** |
| 📺 **Channel Info + HD Avatar** | Subs, videos, views, country, joined date, verified, 900px avatar |
| 📂 **Channel Playlists** | Saari playlists + **har playlist me kitne videos** → playlist ke videos tappable |
| 🗂 **Latest Videos / 🔹 Shorts** | 10-item list: duration • views • age |
| 🖼 **HD Thumbnail** | `maxresdefault` (fallback `hqdefault`) document ke roop me |
| ⚡ **48MB smart fallback** | File badi ho to **"📥 Download Full HD"** direct-link button (Telegram limit bypass) |
| 🍪 **Cookies engine** | `YT_COOKIES_FILE` / `YT_COOKIES_B64` / `YT_COOKIES_FROM_BROWSER` + auto-detect, 4 jagah apply |
| 🔁 **Bot-check auto-retry** | 3 alternate player-client combos sirf bot-check par |

### 🛠 Common (bot-wide)
- **Inline button UI** — har screen par `⬅️ Back` + `🏠 Main Menu` hamesha kaam karte hain
- **Plain-text router** — link/username seedha bhejo, bot khud detect karta hai (app + action)
- **Group auto-detect** — group me Instagram/Snapchat/Telegram/YouTube link bhejo → auto reply
- **⚡ Parallel processing** — `concurrent_updates(32)` (ek search doosri ko block nahi karti)
- **`safe_handler` decorator** — koi bhi error bot ko crash nahi karta, user ko saaf message
- **Admin analytics** — per-user + global counters, live alerts, temp-file export
- **Keep-alive web monitor** — `0.0.0.0:PORT` par dashboard + `/api/status` JSON

---

## 🗂 Project Structure

```
.
├── main.py                  # 4169 lines — bot core: menus, handlers, router, admin UI, HTTP monitor
├── instagram_service.py     # 2096 lines — Instagram fetcher (blocking) + optional login
│                            #   (service me `search_similar_usernames()` bhi hai — service-level helper)
├── snapchat_service.py      # 1317 lines — Snapchat zero-login fetcher (curl_cffi)
├── telegram_service.py      # 1150 lines — Telegram fetcher + optional Telethon MTProto
├── youtube_service.py       # 2293 lines — YouTube fetcher + yt-dlp download engine
├── admin_store.py           #  389 lines — temp-file analytics store (no DB)
├── requirements.txt
├── start.sh                 # legacy launcher (path check karein)
│
├── README.md                     # 👈 ye file
├── NEW_FEATURES.md               # round-3: TG features, Snap Send All, parallel search
├── COOKIES_AND_PLAYLISTS.md      # YouTube cookies fix + playlists feature
└── YOUTUBE_INTEGRATION.md        # YouTube wiring reference (already applied)
```

**Design pattern (har service same):**
blocking service methods → bot unhe `asyncio.to_thread()` me chalata hai → `MediaItem`/dataclass
return → handlers `_send_media_items()` / `_safe_*` helpers se Telegram par bhejte hain.
Errors har jagah `*FetchError` (base = `InstagramFetchError`) hote hain, Hinglish message ke saath.

---

## 🚀 Quick Start (5-minute setup)

### 1. Requirements
```bash
# Python 3.10+ aur ffmpeg (YouTube HD/MP3 ke liye zaroori)
sudo apt update && sudo apt install -y python3 python3-pip python3-venv ffmpeg
```

### 2. Code lo
```bash
git clone <this-repo> social-bot
cd social-bot
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Bot token lo
Telegram me [@BotFather](https://t.me/BotFather) → `/newbot` → token copy karo.

### 4. `.env` banao
```env
TELEGRAM_BOT_TOKEN=123456789:AAExxxxxxxxxxxxxxxxxxxxxxxxxxx
ADMIN_IDS=7707859083                 # aapka Telegram user id (comma se multiple)
PORT=8000                            # status monitor (optional)
```

### 5. Chalao
```bash
python3 main.py
```

Console me ye dikhna chahiye:
```
🤖 Live as @your_bot (id=123456789) — 100% Inline Button UI + Temp-File Admin Panel Ready!
🌐 Status Monitor listening on http://0.0.0.0:8000
```

Telegram me bot ko `/start` bhejo — 4 buttons wala main menu aa jayega. Bas! 🎉

---

## 🔧 Environment Variables

| Variable | Required | Default | Kya karta hai |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | ✅ **haan** | — | BotFather ka token. Iske bina bot start nahi hoga |
| `ADMIN_IDS` | ➖ | `7707859083` | `/admin` panel ke allowed user ids (comma/semicolon separated) |
| `PORT` | ➖ | `8000` | Keep-alive HTTP monitor ka port |

### Instagram
| Variable | Kya karta hai |
|---|---|
| `IG_SESSIONID` | Instagram `sessionid` cookie (optional — private stories/posts ke liye). UI se bhi `/session` se set kar sakte hain |

### Snapchat
| Variable | Kya karta hai |
|---|---|
| `SNAP_PROXY` / `SNAPCHAT_PROXY` / `HTTPS_PROXY` | Snapchat requests ke liye proxy |
| `SNAP_DEBUG=1` | Verbose logs |

### Telegram
| Variable | Kya karta hai |
|---|---|
| `TG_API_ID` / `TG_API_HASH` | MTProto (Stories/Highlights) ke liye — [my.telegram.org](https://my.telegram.org) se. UI se `/tglogin` bhi kar sakte hain |
| `TG_PROXY` | Telethon + web requests ke liye proxy |
| `TG_DEBUG=1` | Verbose logs |

### YouTube
| Variable | Kya karta hai |
|---|---|
| `YT_COOKIES_FILE=/path/cookies.txt` | **Sabse important** — bot-check fix (Netscape format) |
| `YT_COOKIES_B64=<base64>` | cookies.txt ka base64 (jahan file upload nahi kar sakte) |
| `YT_COOKIES_FROM_BROWSER=chrome[:Profile]` | Browser profile se seedha cookies |
| `YT_PROXY` / `YOUTUBE_PROXY` | Residential proxy (IP flagged ho to) |
| `YT_PO_TOKEN="web+XXXX"` | po_token (advanced IP block bypass) |
| `YT_PLAYER_CLIENTS=default,tv_simply,...` | yt-dlp player clients tweak |
| `YT_VISITOR_DATA` | Fixed visitorData |
| `YT_DEBUG=1` | Verbose yt-dlp logs |

> **Note:** cookies auto-detect bhi hota hai — `cookies.txt`, `youtube_cookies.txt`,
> `cookies/youtube.txt` etc. bot ke folder ya cwd me rakho, env var ki zarurat nahi.
> Verify karne ke liye: `python3 youtube_service.py --cookies-check` ya bot me `/ytstatus`.

---

## 💬 Commands Reference

Sab kuch buttons se chalta hai, par power-users ke liye shortcut commands bhi hain:

### Core
| Command | Kaam |
|---|---|
| `/start` · `/menu` | Main menu (4-app selector) |
| `/help` | Poora usage guide |
| `/admin` | 👑 Admin panel (admin only) |
| `/cancel` | Chal raha wizard/auth flow band karo |

### Instagram
| Command | Kaam |
|---|---|
| `/dp <username>` | Profile info + HD DP |
| `/story <username>` · `/stories` | Active stories |
| `/highlights <username>` | Story highlights |
| `/post <link>` | Post / carousel |
| `/reel <link>` | HD reel |
| `/session` · `/login` | IG login / session manager |

### Snapchat
| Command | Kaam |
|---|---|
| `/snap <username>` · `/snapchat` | Front + background HD DP |
| `/snapstory <username>` | Active snaps |
| `/snaphighlights <username>` | Highlights (+ 📥 Send All) |
| `/spotlight <link>` | Spotlight video |

### Telegram
| Command | Kaam |
|---|---|
| `/tg <username>` · `/telegram` | User/channel HD DP + info |
| `/tgstory <username>` | Active stories (MTProto) |
| `/tghighlights <username>` | Pinned highlights (MTProto) |
| `/tgstats <channel>` | Channel stats (subs/photos/videos/files/links) |
| `/tgsearch <channel> <keyword>` | Channel ke andar post search |
| `/tgbulk <channel> [N]` | Last N posts ka bulk media (default 5, max 10) |
| `/tglogin` | MTProto story engine connect wizard |
| `/tglogout` | MTProto session delete |

### YouTube
| Command | Kaam |
|---|---|
| `/yt <link\|id>` · `/youtube` | Video / Shorts card (download buttons) |
| `/ytchannel <@handle>` · `/ytch` | Channel info + HD avatar + playlists |
| `/ytstatus` · `/ytengine` | 🍪 cookies / 🎞 ffmpeg / ⚙️ yt-dlp ka live status (**admin only**) |

---

## 🔐 Optional Logins

Bot **bina kisi login** ke chalta hai. Ye do optional upgrades hain:

### 1. Instagram session (`/session`)
- **Kyun:** private (followed) accounts ki **stories/posts** ke liye
- **Kaise:** `/session` → "🔑 Login with ID & Password" → username → password (password message **turant auto-delete** hota hai) → 2FA ho to code
- **Safe:** credentials sirf memory/session file me, DB me nahi. `/session` → 🚪 Logout se hataya ja sakta hai

### 2. Telegram MTProto (`/tglogin`)
- **Kyun:** Telegram **Stories** aur **Pinned Highlights** (Bot API se allowed nahi)
- **Kaise:** `/tglogin` → `api_id` → `api_hash` → phone (+91...) → OTP → (2FA ho to password)
- **Files:** `tg_mtproto.json` (chmod 600) + `tg_mtproto.session`
- **Band karna:** `/tglogout` (session + config delete)

---

## 👑 Admin Panel

`/admin` (sirf `ADMIN_IDS` wale users) — **no database, temp-file based**:

```
👑 Admin Control Panel (Temp-File Mode — No DB)
──────────────────────────
🤖 Bot Handle: @your_bot
⏱️ Live Uptime: 3h 12m (Since 01 Jan 2027 09:14 IST)
📸 IG Session: 🟢 @user | ⚪ Public Zero-Login
✈️ TG Story Engine: 🟢 @user | ⚪ Public Mode
🗂️ Temp File: /tmp/admin_history.json (42 KB)

📊 Bot & User Analytics
• 👥 Total Unique Users: 128
• 🔍 Total Searches: 941
   ├ 📸 Instagram: 512
   ├ 👻 Snapchat: 143
   ├ ✈️ Telegram: 168
   └ 🎬 YouTube: 118
• 🖼️ HD DPs Sent: 302 • ⭕ Stories/HL: 511 • 🎬 Posts/Reels: 87 • 📹 Videos: 41
• 🛡️ Errors Caught Safely: 12

🔔 Live Search Alerts to Admin: 🟢 ON | Self Alerts: 🟢 ON
```

| Button | Kaam |
|---|---|
| 👥 **Users & Histories** | Per-user list (paginated) → user card → uski poori search history |
| 📜 **Recent Searches** | Global feed (newest first) + Older/Newer pagination |
| 📄 **Download Temp File (.txt)** | Poora JSON → formatted `.txt` report (all-users ya per-user) |
| 🔄 **Refresh Panel** | Live counters reload |
| 🔔 **Live Alerts / 👤 Self Alerts** | Naya search aane par admin ko instant notification ON/OFF |
| 🗑️ **Clear Temp History** | Confirm ke baad history file reset |

Metrics keys: `total_searches`, `ig_searches`, `snap_searches`, `tg_searches`, `yt_searches`,
`pics_sent`, `stories_sent`, `posts_sent`, `videos_sent`, `errors_caught`.

---

## 🌐 HTTP Status Monitor

Bot ke saath ek chhota HTTP server chalta hai (Render/Railway/Koyeb ke **keep-alive** ke liye bhi kaam aata hai):

| Route | Response |
|---|---|
| `GET /` | Dark-theme **live dashboard** (auto-refresh, uptime, counters, activity log) |
| `GET /api/status` | JSON: `bot_username`, `unique_users`, `total_searches`, `pics_sent`, `stories_sent`, `posts_sent`, `errors_caught`, `uptime_human`, `logs[]` |

```bash
curl http://localhost:8000/api/status
```

---

## 🚢 Deploy

### A) systemd (VPS — recommended)
`/etc/systemd/system/social-bot.service`:
```ini
[Unit]
Description=4-in-1 Social Media Downloader Bot
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/root/social-bot
EnvironmentFile=/root/social-bot/.env
Environment=YT_COOKIES_FILE=/root/social-bot/cookies.txt
ExecStart=/root/social-bot/.venv/bin/python3 -u main.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now social-bot
sudo journalctl -u social-bot -f
```

### B) pm2
```bash
pm2 start main.py --name social-bot --interpreter python3 --update-env
pm2 logs social-bot
pm2 save && pm2 startup
```

### C) Docker
```dockerfile
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PORT=8000
CMD ["python3", "-u", "main.py"]
```
```bash
docker build -t social-bot .
docker run -d --name social-bot --env-file .env -p 8000:8000 social-bot
```

> ⚠️ **Ek token = ek process.** Same token se do jagah polling karoge to
> `getUpdates Conflict` error aayega (bot crash nahi karega, sirf warn karega).
> Pehle purana instance band karo.

---

## 🧩 Service API (developers)

Sab services **blocking** hain (bot `asyncio.to_thread()` me chalata hai), sirf MTProto methods `async`:

```python
from instagram_service import InstagramService
from snapchat_service import SnapchatService
from telegram_service import TelegramMediaService
from youtube_service import YouTubeService

insta = InstagramService(session_id=None, cache_ttl=300)
snap  = SnapchatService(cache_ttl=300, expand_highlights=True, max_highlights=12)
tg    = TelegramMediaService(cache_ttl=120)
yt    = YouTubeService(cache_ttl=300)
```

| Service | Key methods |
|---|---|
| **Instagram** | `get_profile_pic`, `get_user_stories`, `get_user_highlights`, `get_highlight_items`, `download_post_or_reel`, `get_recent_posts`, `get_recent_reels`, `search_similar_usernames`, `download_media_bytes`, `login_with_password`, `complete_2fa_login`, `set_session_id`, `logout` |
| **Snapchat** | `get_profile`, `get_highlight`, `download_snapcode_bytes`, `download_share_or_spotlight_url` |
| **Telegram** | `get_public_profile`, `get_channel_info`, `get_channel_posts`, `search_channel_posts`, `download_channel_post`, `download_channel_posts`, `fetch_stories_mtproto`, `fetch_all_highlights`, `story_counts`, `mtproto_status`, `logout_mtproto` |
| **YouTube** | `get_video`, `get_channel`, `get_channel_videos`, `get_channel_shorts`, `get_channel_playlists`, `get_playlist`, `get_stream_url`, `download_video_bytes`, `get_thumbnail_bytes`, `download_image_bytes`, `cookies_status`, `refresh_cookies` |

**Errors:** `InstagramFetchError` (base) → `TelegramFetchError`, `SnapchatError`, `YouTubeError`
→ `InvalidYouTubeInputError`, `VideoNotFoundError`, `VideoBlockedError`, `VideoTooLargeError` (`.direct_url`, `.size`), `ChannelNotFoundError`.

```python
info = yt.get_video("https://youtu.be/aqz-KE-bpKQ")
print(info.title, info.duration_text, info.quality_labels)   # ['2160p','1440p','1080p',...]

ch = tg.get_channel_info("@telegram")
print(ch.counts)     # {'subscribers': '8.86M', 'videos': '228', 'links': '378'}

title, posts = tg.search_channel_posts("telegram", "stickers", limit=5)
```

---

## 🧪 CLI Self-Tests

Deploy se pehle ya debugging ke liye — bina bot chalaye:

```bash
# YouTube
python3 youtube_service.py --cookies-check                     # 🍪 cookies + ffmpeg + yt-dlp status
python3 youtube_service.py "https://youtu.be/aqz-KE-bpKQ"
python3 youtube_service.py @NASA --playlists 12 --videos 5
python3 youtube_service.py "https://youtu.be/xxx" --download 720 --out out.mp4

# Telegram
python3 telegram_service.py --status                           # MTProto session status
python3 telegram_service.py durov --stats
python3 telegram_service.py telegram --posts 5 --search update --bulk 3
python3 telegram_service.py https://t.me/telegram/459
```

---

## 🩺 Troubleshooting

| Problem | Wajah | Fix |
|---|---|---|
| `TELEGRAM_BOT_TOKEN set nahi hai!` | `.env` missing/galat | `.env` banao, token daalo, bot restart |
| `getUpdates Conflict` | Same token par 2 instances | Purana process band karo (`pkill -f main.py`) |
| 🛑 **YouTube bot-check** | VPS IP flagged | `YT_COOKIES_FILE` set karo → `/ytstatus` se verify. Na ho to `YT_PROXY` |
| YouTube par sirf **360p** milta hai | `ffmpeg` missing | `sudo apt install -y ffmpeg`, phir restart |
| YouTube download slow/atak raha | VPS bandwidth / IP | Cookies + proxy, ya server change |
| Video 48MB se badi | Telegram Bot API limit | Bot khud **"📥 Download Full HD"** direct button deta hai |
| Snapchat `403 Forbidden` | TLS fingerprint | `curl_cffi` installed hai? `pip install -U curl_cffi` |
| TG Stories "Unlock" maang raha | Bot API stories support nahi karta | `/tglogin` (MTProto) ek baar karo |
| `t.me/+...` invite link error | Private invite | Public username ya public post link bhejo |
| Instagram private stories khaali | Login nahi hai | `/session` se login karo |
| Admin panel khulta nahi | Aapka id `ADMIN_IDS` me nahi | `.env` me apna user id daalo (`@userinfobot` se le lo) |
| Bot mute hai / kuch reply nahi | Polling nahi chal rahi | Logs dekho: `journalctl -u social-bot -f` |

**Logs badalna:** `logging.basicConfig(level=logging.INFO)` `main.py` me hai.
Service-level debug ke liye `YT_DEBUG=1`, `TG_DEBUG=1`, `SNAP_DEBUG=1`.

---

## 🆕 Changelog

| Round | Kya add hua |
|---|---|
| **R1** | Snapchat service fix (drop-in, `curl_cffi` TLS), repo analysis |
| **R2** | 🎬 **YouTube app poora** — `youtube_service.py` + `main.py` menus/handlers + admin counters (4-in-1 bot) |
| **R2.1** | quality labels height-based, mp4-preferred selector, ⭐ Best button, mime fixes, `ffmpeg` warning |
| **R2.2** | 🍪 cookies 4 jagah apply + `YT_COOKIES_B64` / browser mode / auto-detect + `/ytstatus` + `--cookies-check`; 📂 **Channel Playlists** (naam + video count + videos) |
| **R3** | ⚡ **Parallel search ON** (`concurrent_updates(32)`), 👻 Snapchat **📥 Send All Highlights**, ✈️ **Telegram max features** (Stats · Search · Bulk · `/tglogout` · voice/audio · `fetch_all_highlights`) |

Detailed notes: [`NEW_FEATURES.md`](NEW_FEATURES.md) · [`COOKIES_AND_PLAYLISTS.md`](COOKIES_AND_PLAYLISTS.md) · [`YOUTUBE_INTEGRATION.md`](YOUTUBE_INTEGRATION.md)

---

## ⚖️ Disclaimer

Ye project **sirf personal, educational aur research** use ke liye hai.

- Sirf **public** content download karo, ya apna khud ka content.
- Platform ke **Terms of Service** aur copyright law ka palan karo — downloaded content par
  uska original creator ka copyright hota hai.
- Doosron ki private cheezein download/redistribute karna **illegal** ho sakta hai.
- Author(s) kisi bhi misuse ke liye zimmedar nahi hain. Apne risk par use karein.

---

<p align="center">
  <b>4-in-1 Social Media Downloader Bot</b> · 11,400+ lines · 4 platforms · 25 commands (45 aliases) · 0 databases<br/>
  Made with ☕ + 🐍 — Hinglish me, Hindustan ke liye 🇮🇳
</p>
