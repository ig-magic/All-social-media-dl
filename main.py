"""
4-in-1 Social HD Downloader Telegram Bot (Instagram + Snapchat + Telegram + YouTube)
==========================================================================
100% Inline-Button-Driven UI with Dedicated Per-App Menus, Universal Back &
Main Menu Navigation, Bulletproof Error Handling, and a Zero-DB Temp-File
Admin Panel with Real-Time User Search Notifications!
"""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timezone
import functools
import html
import io
import json
import logging
import os
import re
import signal
import sys
import time
from typing import Any, Callable, Coroutine, Deque, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Conflict, Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from admin_store import AdminTempStore
from instagram_service import (
    HighlightSummary,
    InstagramFetchError,
    InstagramLoginError,
    InstagramService,
    InvalidUsernameError,
    MediaItem,
    PostDownloadResult,
    ProfileNotFoundError,
    ProfilePicResult,
    TwoFactorRequiredError,
    classify_instagram_input,
)
from snapchat_service import (
    SnapchatError,
    SnapchatService,
    SnapProfileResult,
    parse_snapchat_input,
)
from youtube_service import (
    ChannelInfo,
    DownloadResult,
    PlaylistInfo,
    PlaylistSummary,
    VideoInfo as YouTubeVideoInfo,
    VideoSummary,
    VideoTooLargeError,
    VideoBlockedError,
    YouTubeError,
    YouTubeService,
    parse_youtube_input,
)
from telegram_service import (
    TelegramFetchError,
    TelegramMediaService,
    classify_telegram_input,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("insta_dp_bot")

insta_service = InstagramService()
snap_service = SnapchatService()
tg_service = TelegramMediaService()
yt_service = YouTubeService()
admin_store = AdminTempStore()

# Live runtime state for the HTTP Status / Keep-Alive Monitor (port 8000)
BOT_STATE: Dict[str, Any] = {
    "started_at": time.time(),
    "bot_username": "",
    "bot_id": None,
    "messages_handled": 0,
    "pics_sent": 0,
    "stories_sent": 0,
    "posts_sent": 0,
    "videos_sent": 0,
}
ACTIVITY_LOG: Deque[Dict[str, str]] = deque(maxlen=40)


# ===========================================================================
# Safe Utilities, Universal Navigation Helpers & Global Error Guard
# ===========================================================================

def log_activity(user: str, action: str, status: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    ACTIVITY_LOG.appendleft({"time": ts, "user": user, "action": action, "status": status})
    logger.info("[%s] %s -> %s", user, action, status)


def _sender_label(update: Update) -> str:
    u = update.effective_user
    if not u:
        return "unknown"
    return f"@{u.username}" if u.username else (u.first_name or str(u.id))


def _fmt_num(n: Optional[int]) -> str:
    if n is None:
        return "—"
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B ({n:,})"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M ({n:,})"
    if n >= 10_000:
        return f"{n / 1_000:.1f}K ({n:,})"
    return f"{n:,}"


def _fmt_short(n: Optional[int]) -> str:
    if n is None:
        return "—"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _img_ext(data: bytes) -> str:
    return "png" if data[:8].startswith(b"\x89PNG") else "jpg"


def nav_row(back_cb: str = "nav:home") -> List[InlineKeyboardButton]:
    """Every inline keyboard includes a working Back button + Main Menu button."""
    return [
        InlineKeyboardButton("⬅️ Back", callback_data=back_cb),
        InlineKeyboardButton("🏠 Main Menu", callback_data="nav:home"),
    ]


def with_nav(
    rows: Optional[List[List[InlineKeyboardButton]]] = None,
    back_cb: str = "nav:home",
) -> InlineKeyboardMarkup:
    """Build an InlineKeyboardMarkup guaranteed to end with [⬅️ Back] [🏠 Main Menu]."""
    final_rows: List[List[InlineKeyboardButton]] = list(rows) if rows else []
    final_rows.append(nav_row(back_cb))
    return InlineKeyboardMarkup(final_rows)


def _back_cb_for_app(app_code: Optional[str]) -> str:
    if app_code in ("ig", "snap", "tg"):
        return f"nav:app:{app_code}"
    return "nav:home"


def _clear_auth_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.user_data is not None:
        for k in (
            "auth_step",
            "pending_ig_user",
            "tg_auth_step",
            "tg_api_id",
            "tg_api_hash",
        ):
            context.user_data.pop(k, None)


async def _safe_answer(query: Optional[CallbackQuery], text: str = "", alert: bool = False) -> None:
    if not query:
        return
    try:
        await query.answer(text=text[:190] if text else None, show_alert=alert)
    except Exception:
        pass


async def _safe_delete(msg: Optional[Message]) -> None:
    if not msg:
        return
    try:
        await msg.delete()
    except Exception:
        pass


async def _safe_send_or_edit(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    prefer_edit: bool = True,
) -> Optional[Message]:
    """
    Bulletproof screen renderer:
    - If triggered from a text message callback and `prefer_edit=True`, edits smoothly in-place.
    - If triggered from a Photo/Video/Document card (where `edit_text` would fail!) or command,
      sends a fresh clean message while keeping the user's downloaded media intact!
    """
    query = update.callback_query
    chat = update.effective_chat
    chat_id = query.message.chat_id if (query and query.message) else (chat.id if chat else None)
    if chat_id is None:
        return None

    if prefer_edit and query and query.message and query.message.text:
        try:
            return await query.message.edit_text(
                text=text[:4050],
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return query.message
        except Exception:
            pass

    try:
        return await context.bot.send_message(
            chat_id=chat_id,
            text=text[:4050],
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except Exception:
        # Plain-text emergency fallback if HTML entities ever fail
        return await context.bot.send_message(
            chat_id=chat_id,
            text=text[:4050],
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )


def safe_handler(
    func: Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]]
) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]]:
    """Decorator ensuring NO handler can ever crash; always shows friendly error + Back/Menu."""

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            if update.effective_user:
                admin_store.touch_user(update.effective_user)
            await func(update, context)
        except Exception as exc:
            admin_store.bump_metric("errors_caught", 1)
            logger.exception("Caught error in %s: %s", func.__name__, exc)
            if update.callback_query:
                await _safe_answer(update.callback_query, "⚠️ Kuch technical dikkat aayi.")
            chat = update.effective_chat
            if chat:
                active_app = (context.user_data or {}).get("active_app")
                back_cb = _back_cb_for_app(active_app)
                try:
                    await context.bot.send_message(
                        chat_id=chat.id,
                        text=(
                            "⚠️ <b>Oops! Request process karte waqt chhoti si dikkat aayi:</b>\n"
                            f"<code>{html.escape(str(exc)[:220])}</code>\n\n"
                            "👇 Niche <b>⬅️ Back</b> ya <b>🏠 Main Menu</b> dabayein aur dobara try karein:"
                        ),
                        parse_mode=ParseMode.HTML,
                        reply_markup=with_nav([], back_cb=back_cb),
                    )
                except Exception:
                    pass

    return wrapper


# ===========================================================================
# Real-Time Admin Search Logger & Instant Notification Sender
# ===========================================================================

async def _record_and_notify_admin(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    app_code: str,
    action_label: str,
    query_text: str,
    status_text: str,
) -> None:
    """
    1. Saves the user's search into the `/tmp` temp file (zero DB!).
    2. Forwards a real-time notification of EVERY search straight to the Admin!
    """
    user = update.effective_user
    if not user:
        return

    entry = admin_store.record_search(
        tg_user=user,
        app_code=app_code,
        action_label=action_label,
        query_text=query_text,
        result_status=status_text,
    )

    if not admin_store.live_alerts_enabled:
        return

    uname_disp = f"<code>@{html.escape(entry['username'])}</code>" if entry["username"] else "<i>No username</i>"
    alert_html = (
        "🔔 <b>Live User Search Alert!</b>\n\n"
        f"👤 <b>User:</b> <a href='tg://user?id={entry['user_id']}'>{html.escape(entry['full_name'])}</a> ({uname_disp})\n"
        f"🆔 <b>User ID:</b> <code>{entry['user_id']}</code>\n"
        f"📱 <b>Platform:</b> {entry['app']} — <b>{html.escape(entry['action'])}</b>\n"
        f"🔍 <b>Searched:</b> <code>{html.escape(entry['query'][:180])}</code>\n"
        f"📊 <b>Status:</b> {html.escape(entry['status'])}\n"
        f"🕒 <b>Time (IST):</b> {html.escape(entry['time'])}\n"
        f"🔢 <b>User Total Searches:</b> {entry['user_total_searches']}"
    )
    alert_kb = with_nav(
        [
            [
                InlineKeyboardButton("📜 User Search History", callback_data=f"adm:u:{entry['user_id']}:0"),
                InlineKeyboardButton("👑 Admin Panel", callback_data="adm:home"),
            ]
        ],
        back_cb="adm:home",
    )

    for admin_id in list(admin_store.admin_ids):
        if int(user.id) == int(admin_id) and not admin_store.self_alerts_enabled:
            continue
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=alert_html,
                parse_mode=ParseMode.HTML,
                reply_markup=alert_kb,
                disable_web_page_preview=True,
            )
        except (Forbidden, BadRequest):
            pass
        except Exception as exc:
            logger.debug("Could not send live admin alert to %s: %s", admin_id, exc)


# ===========================================================================
# Inline-Button Menu Builders (Main Menu + Dedicated App Menus)
# ===========================================================================

APP_META: Dict[str, Dict[str, Any]] = {
    "ig": {
        "title": "📸 Instagram Downloader",
        "actions": {
            "dp": ("👤 Profile Info + HD DP", "Instagram <b>username</b> ya profile link bhejein:\n<i>Example:</i> <code>virat.kohli</code>"),
            "story": ("⭕ Active Stories (24h)", "Instagram <b>username</b> ya Story link bhejein:\n<i>Example:</i> <code>instagram</code>"),
            "hl": ("✨ Story Highlights", "Instagram <b>username</b> bhejein jiske Highlights chahiye:\n<i>Example:</i> <code>virat.kohli</code>"),
            "post": ("📸 Post / Carousel Album", "Instagram <b>Post link</b> (<code>/p/...</code>) ya <b>username</b> bhejein:"),
            "reel": ("🎬 HD Reel Video", "Instagram <b>Reel link</b> (<code>/reel/...</code>) ya <b>username</b> bhejein:"),
        },
    },
    "snap": {
        "title": "👻 Snapchat Downloader (Zero-Login)",
        "actions": {
            "dp": ("👤 Front + Background HD DP", "Snapchat <b>username</b> ya profile link bhejein (dono Front + Background HD pics aayengi!):\n<i>Example:</i> <code>khloekardashian</code> ya <code>charlidamelio</code>"),
            "story": ("⭕ Active Snap Stories", "Snapchat <b>username</b> bhejein:\n<i>Example:</i> <code>khloekardashian</code>"),
            "hl": ("✨ Snap Highlights", "Snapchat <b>username</b> bhejein jiske Highlights chahiye:\n<i>Example:</i> <code>khloekardashian</code>"),
            "spot": ("🔥 Spotlight Video", "Snapchat <b>Spotlight link</b> ya <b>username</b> bhejein:\n<i>Example:</i> <code>mrbeast</code>"),
            "qr": ("🟨 HD Snapcode QR", "Snapchat <b>username</b> bhejein (1000×1000 PNG Snapcode ke liye):"),
        },
    },
    "yt": {
        "title": "🎬 YouTube Downloader (Zero-Login)",
        "actions": {
            "vid": ("🎬 Video / Shorts MP4", "YouTube <b>video link</b> ya <b>video id</b> bhejein:\n<i>Example:</i> <code>https://youtu.be/dQw4w9WgXcQ</code>"),
            "ch": ("📺 Channel Info + HD DP", "YouTube <b>@handle</b> ya channel URL bhejein:\n<i>Example:</i> <code>@MrBeast</code>"),
            "vids": ("🗂 Latest Videos", "Channel ka <b>@handle</b> bhejein (latest videos list aayegi):\n<i>Example:</i> <code>@MrBeast</code>"),
            "shorts": ("🔹 Latest Shorts", "Channel ka <b>@handle</b> bhejein (latest shorts list aayegi):\n<i>Example:</i> <code>@MrBeast</code>"),
            "pls": ("📂 Channel Playlists", "Channel ka <b>@handle</b> bhejein (saari playlists + har playlist me kitne videos):\n<i>Example:</i> <code>@NASA</code>"),
        },
    },
    "tg": {
        "title": "✈️ Telegram Downloader",
        "actions": {
            "dp": ("👤 User / Channel HD DP + Info", "Telegram <b>username</b> ya <code>t.me/...</code> link bhejein:\n<i>Example:</i> <code>durov</code> ya <code>telegram</code>"),
            "post": ("📢 Channel Post Media", "Public Telegram <b>Post link</b> ya <b>Channel username</b> bhejein:\n<i>Example:</i> <code>https://t.me/telegram/459</code> ya <code>telegram</code>"),
            "story": ("⭕ Active TG Stories", "Telegram <b>username</b> ya Story link (<code>t.me/user/s/1</code>) bhejein:\n<i>Example:</i> <code>durov</code>"),
            "hl": ("📌 Pinned Highlights", "Telegram <b>username</b> bhejein jiske Pinned Highlights chahiye:\n<i>Example:</i> <code>durov</code>"),
            "stats": ("📊 Channel Stats + Info", "Public <b>channel username</b> bhejein (subscribers, photos, videos, files, links):\n<i>Example:</i> <code>telegram</code>"),
            "search": ("🔎 Channel Post Search", "<b>channel</b> aur <b>keyword</b> dono bhejein (space se alag):\n<i>Example:</i> <code>telegram stickers</code>"),
            "bulk": ("📥 Bulk Media (last posts)", "<b>channel</b> bhejein (last 5 posts ka saara photo/video ek saath):\n<i>Example:</i> <code>telegram</code> ya <code>telegram 8</code>"),
        },
    },
}


def build_main_menu(user_id: Optional[int]) -> Tuple[str, InlineKeyboardMarkup]:
    text = (
        "🚀 <b>4-in-1 Social HD Downloader</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Koi command yaad rakhne ki zaroorat nahi! 👇\n"
        "Bas niche <b>apna App button chunein</b> aur seedha username ya link bhejein:\n\n"
        "📸 <b>Instagram</b> — HD DP, Private/0-Post Info, Stories, Highlights, Posts &amp; Reels\n"
        "👻 <b>Snapchat</b> — Front + Background HD DP, Stories, Highlights &amp; Spotlights\n"
        "✈️ <b>Telegram</b> — User/Channel HD DP, Channel Posts, Stories &amp; Highlights\n"
        "🎬 <b>YouTube</b> — Video/Shorts MP4 (360p–1080p/MP3), Channel HD DP + Info, Latest Videos &amp; Shorts"
    )
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("📸 Instagram", callback_data="nav:app:ig"),
            InlineKeyboardButton("👻 Snapchat", callback_data="nav:app:snap"),
        ],
        [
            InlineKeyboardButton("✈️ Telegram", callback_data="nav:app:tg"),
            InlineKeyboardButton("🎬 YouTube", callback_data="nav:app:yt"),
        ],
        [InlineKeyboardButton("ℹ️ How to Use", callback_data="nav:help")],
    ]
    if admin_store.is_admin(user_id):
        rows.append([InlineKeyboardButton("👑 Admin Panel (Users & Live History)", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(rows)


def build_app_submenu(app_code: str) -> Tuple[str, InlineKeyboardMarkup]:
    if app_code == "ig":
        ig_stat = (
            f"🟢 Logged in (@{html.escape(insta_service.logged_in_user or 'Active')})"
            if insta_service.session_id
            else "🟢 Zero-Login Ready (Private DP Supported!)"
        )
        text = (
            "📸 <b>Instagram Menu</b>\n"
            f"Status: {ig_stat}\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Niche se choose karein aapko Instagram se kya download karna hai:"
        )
        rows = [
            [InlineKeyboardButton("👤 Profile Info + Full HD DP", callback_data="nav:act:ig:dp")],
            [
                InlineKeyboardButton("⭕ Active Stories", callback_data="nav:act:ig:story"),
                InlineKeyboardButton("✨ Highlights", callback_data="nav:act:ig:hl"),
            ],
            [
                InlineKeyboardButton("📸 Post / Carousel", callback_data="nav:act:ig:post"),
                InlineKeyboardButton("🎬 HD Reel", callback_data="nav:act:ig:reel"),
            ],
            [InlineKeyboardButton("🔐 Instagram Login / Session", callback_data="nav:ig_session")],
        ]
        return text, with_nav(rows, back_cb="nav:home")

    if app_code == "snap":
        text = (
            "👻 <b>Snapchat Menu (100% Zero-Login!)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Niche se choose karein aapko Snapchat se kya download karna hai\n"
            "<i>(Profile DP mein Front + Background dono HD pics aayengi!)</i>:"
        )
        rows = [
            [InlineKeyboardButton("👤 Front + Background HD Profile Pics", callback_data="nav:act:snap:dp")],
            [
                InlineKeyboardButton("⭕ Snap Stories (24h)", callback_data="nav:act:snap:story"),
                InlineKeyboardButton("✨ Snap Highlights", callback_data="nav:act:snap:hl"),
            ],
            [
                InlineKeyboardButton("🔥 Spotlight Video", callback_data="nav:act:snap:spot"),
                InlineKeyboardButton("🟨 Snapcode QR", callback_data="nav:act:snap:qr"),
            ],
        ]
        return text, with_nav(rows, back_cb="nav:home")

    if app_code == "yt":
        yt_stat = "🟢 yt-dlp Ready (HD up to 4K)" if yt_service.ffmpeg_path or True else ""
        text = (
            "🎬 <b>YouTube Menu (100% Zero-Login!)</b>\n"
            f"Engine: {yt_stat}\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Niche se choose karein aapko YouTube se kya download karna hai:"
        )
        rows = [
            [InlineKeyboardButton("🎬 Video / Shorts MP4", callback_data="nav:act:yt:vid")],
            [InlineKeyboardButton("📺 Channel Info + HD DP", callback_data="nav:act:yt:ch")],
            [
                InlineKeyboardButton("🗂 Latest Videos", callback_data="nav:act:yt:vids"),
                InlineKeyboardButton("🔹 Latest Shorts", callback_data="nav:act:yt:shorts"),
            ],
            [InlineKeyboardButton("📂 Channel Playlists (+ video count)", callback_data="nav:act:yt:pls")],
        ]
        return text, with_nav(rows, back_cb="nav:home")

    # Telegram
    tg_stat = (
        f"🟢 Stories Unlocked ({html.escape(tg_service.logged_in_label or 'MTProto')})"
        if tg_service.has_story_mtproto
        else "⚪ Public DP &amp; Channel Ready (Stories ke liye Unlock dabayein)"
    )
    text = (
        "✈️ <b>Telegram Menu</b>\n"
        f"Status: {tg_stat}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Niche se choose karein aapko Telegram se kya download karna hai:"
    )
    rows = [
        [InlineKeyboardButton("👤 User / Channel HD DP + Info", callback_data="nav:act:tg:dp")],
        [InlineKeyboardButton("📢 Public Channel Post Media", callback_data="nav:act:tg:post")],
        [
            InlineKeyboardButton("⭕ Active TG Stories", callback_data="nav:act:tg:story"),
            InlineKeyboardButton("📌 Pinned Highlights", callback_data="nav:act:tg:hl"),
        ],
        [
            InlineKeyboardButton("📊 Channel Stats", callback_data="nav:act:tg:stats"),
            InlineKeyboardButton("🔎 Post Search", callback_data="nav:act:tg:search"),
        ],
        [InlineKeyboardButton("📥 Bulk Media (last 5 posts)", callback_data="nav:act:tg:bulk")],
        [InlineKeyboardButton("🔑 Unlock TG Stories & Highlights", callback_data="tg_setup")],
    ]
    return text, with_nav(rows, back_cb="nav:home")


def build_action_prompt(app_code: str, act_code: str) -> Tuple[str, InlineKeyboardMarkup]:
    meta = APP_META.get(app_code, APP_META["ig"])
    act_label, prompt_hint = meta["actions"].get(act_code, ("Download", "Username ya link bhejein:"))
    text = (
        f"{meta['title']}\n"
        f"🎯 Selected: <b>{act_label}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✍️ {prompt_hint}\n\n"
        "<i>(Koi command likhne ki zaroorat nahi — seedha naam ya link type karke bhej dein!)</i>"
    )
    return text, with_nav([], back_cb=f"nav:app:{app_code}")


# ===========================================================================
# Navigation & Menu Handlers (/start, /menu, /help, Back & Main Menu)
# ===========================================================================

@safe_handler
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _clear_auth_flow(context)
    if context.user_data is not None:
        context.user_data.pop("active_app", None)
        context.user_data.pop("active_action", None)
    BOT_STATE["messages_handled"] += 1
    uid = update.effective_user.id if update.effective_user else None
    text, kb = build_main_menu(uid)
    await _safe_send_or_edit(update, context, text, kb, prefer_edit=False)
    log_activity(_sender_label(update), "/start", "🏠 Opened Main Menu")


@safe_handler
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _clear_auth_flow(context)
    BOT_STATE["messages_handled"] += 1
    text = (
        "ℹ️ <b>How to Use — Super Easy Button Mode!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "1️⃣ <b>🏠 Main Menu</b> se apna App chunein:\n"
        "   • <b>📸 Instagram</b>\n"
        "   • <b>👻 Snapchat</b>\n"
        "   • <b>✈️ Telegram</b>\n"
        "   • <b>🎬 YouTube</b>\n\n"
        "2️⃣ Us App ke andar jo chahiye uska button dabayein (jaise <b>Profile DP</b>, <b>Stories</b>, <b>Highlights</b>, <b>Reel/Spotlight</b>).\n\n"
        "3️⃣ Ab bina kisi command ke seedha <b>username</b> ya <b>link</b> bhejein — har App alag-alag mode mein chalta hai isliye kabhi mix-up nahi hoga!\n\n"
        "4️⃣ Kisi bhi jagah se piche jaane ke liye <b>⬅️ Back</b> ya <b>🏠 Main Menu</b> button dabayein."
    )
    await _safe_send_or_edit(update, context, text, with_nav([], back_cb="nav:home"), prefer_edit=False)


@safe_handler
async def navigation_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    data = query.data
    uid = update.effective_user.id if update.effective_user else None

    if data == "nav:home":
        _clear_auth_flow(context)
        if context.user_data is not None:
            context.user_data.pop("active_app", None)
            context.user_data.pop("active_action", None)
        await _safe_answer(query, "🏠 Main Menu")
        text, kb = build_main_menu(uid)
        await _safe_send_or_edit(update, context, text, kb, prefer_edit=True)
        return

    if data == "nav:help":
        await _safe_answer(query, "ℹ️ Guide")
        text = (
            "ℹ️ <b>How to Use — Button Mode Guide</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "• <b>📸 Instagram:</b> Profile HD DP (Private + Public), Stories, Highlights, Posts, Carousels &amp; HD Reels.\n"
            "• <b>👻 Snapchat:</b> <b>Front + Background</b> dono HD Profile Pics, 24h Stories, Highlights, Spotlights &amp; Snapcode QR.\n"
            "• <b>✈️ Telegram:</b> User/Channel HD DP + Bio + Subscribers, Channel <b>Stats</b> (photos/videos/files/links), Public Posts, <b>Post Search</b> (keyword), <b>Bulk Media</b> (last 5 posts), aur MTProto Stories &amp; Highlights.\n"
            "• <b>🎬 YouTube:</b> Video/Shorts MP4 (360p–1080p ya MP3 audio), Channel HD Avatar + Full Info (subs/videos/joined), Latest Videos &amp; Shorts list.\n\n"
            "💡 Har screen par <b>⬅️ Back</b> aur <b>🏠 Main Menu</b> buttons hamesha kaam karenge!"
        )
        await _safe_send_or_edit(
            update,
            context,
            text,
            with_nav(
                [
                    [
                        InlineKeyboardButton("📸 Instagram", callback_data="nav:app:ig"),
                        InlineKeyboardButton("👻 Snapchat", callback_data="nav:app:snap"),
                    ],
                    [
                        InlineKeyboardButton("✈️ Telegram", callback_data="nav:app:tg"),
                        InlineKeyboardButton("🎬 YouTube", callback_data="nav:app:yt"),
                    ]
                ],
                back_cb="nav:home",
            ),
            prefer_edit=True,
        )
        return

    if data.startswith("nav:app:"):
        app_code = data.split(":", 2)[2]
        _clear_auth_flow(context)
        if context.user_data is not None:
            context.user_data["active_app"] = app_code
            context.user_data["active_action"] = "dp"
        await _safe_answer(query, f"Opened {app_code.upper()} Menu")
        text, kb = build_app_submenu(app_code)
        await _safe_send_or_edit(update, context, text, kb, prefer_edit=True)
        return

    if data == "nav:ig_session":
        _clear_auth_flow(context)
        await _safe_answer(query, "🔐 Instagram Session Manager")
        text, kb = _build_session_panel()
        await _safe_send_or_edit(update, context, text, kb, prefer_edit=True)
        return

    if data.startswith("nav:act:"):
        _, _, app_code, act_code = data.split(":", 3)
        _clear_auth_flow(context)
        if context.user_data is not None:
            context.user_data["active_app"] = app_code
            context.user_data["active_action"] = act_code
        await _safe_answer(query, "✅ Mode selected! Ab username/link bhejein")
        text, kb = build_action_prompt(app_code, act_code)
        await _safe_send_or_edit(update, context, text, kb, prefer_edit=True)
        return

    if data.startswith("nav:route:"):
        # User typed a plain query before picking an app and tapped one of the 3 app chooser buttons!
        _, _, app_code = data.split(":", 2)
        pending_q = (context.user_data or {}).get("pending_plain_query", "")
        if not pending_q:
            await _safe_answer(query, "⚠️ Dobara username bhejein")
            text, kb = build_app_submenu(app_code)
            await _safe_send_or_edit(update, context, text, kb, prefer_edit=True)
            return
        route_act = "vid" if app_code == "yt" else "dp"
        if context.user_data is not None:
            context.user_data["active_app"] = app_code
            context.user_data["active_action"] = route_act
            context.user_data.pop("pending_plain_query", None)
        await _safe_answer(query, f"Searching on {app_code.upper()}...")
        chat_id = query.message.chat_id if query.message else update.effective_chat.id
        await _safe_delete(query.message)
        await _execute_app_action(chat_id, update, context, app_code, route_act, pending_q)
        return


# ===========================================================================
# Admin Panel (Temp-File Backed — Zero Database!)
# ===========================================================================

def _build_admin_home_screen() -> Tuple[str, InlineKeyboardMarkup]:
    m = admin_store.metrics
    ig_auth = f"🟢 @{html.escape(insta_service.logged_in_user or 'Active')}" if insta_service.session_id else "⚪ Public Zero-Login"
    tg_auth = f"🟢 {html.escape(tg_service.logged_in_label or 'Active')}" if tg_service.has_story_mtproto else "⚪ Public Mode"
    live_lbl = "🟢 ON" if admin_store.live_alerts_enabled else "🔴 OFF"
    self_lbl = "🟢 ON" if admin_store.self_alerts_enabled else "🔴 OFF"

    text = (
        "👑 <b>Admin Control Panel (Temp-File Mode — No DB)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🤖 <b>Bot Handle:</b> @{html.escape(BOT_STATE.get('bot_username') or 'Instprodl_bot')}\n"
        f"⏱️ <b>Live Uptime:</b> {admin_store.uptime_human()} (Since {html.escape(admin_store.started_ist)})\n"
        f"📸 <b>IG Session:</b> {ig_auth}\n"
        f"✈️ <b>TG Story Engine:</b> {tg_auth}\n"
        f"🗂️ <b>Temp File:</b> <code>{html.escape(admin_store.tmp_path)}</code> ({admin_store.tmp_file_size_kb()} KB)\n\n"
        "📊 <b>Bot &amp; User Analytics:</b>\n"
        f"• 👥 <b>Total Unique Users:</b> {len(admin_store.users)}\n"
        f"• 🔍 <b>Total Searches:</b> {m['total_searches']}\n"
        f"   ├ 📸 Instagram: <b>{m['ig_searches']}</b>\n"
        f"   ├ 👻 Snapchat: <b>{m['snap_searches']}</b>\n"
        f"   ├ ✈️ Telegram: <b>{m['tg_searches']}</b>\n"
        f"   └ 🎬 YouTube: <b>{m.get('yt_searches', 0)}</b>\n"
        f"• 🖼️ <b>HD DPs Sent:</b> {m['pics_sent']}  •  ⭕ <b>Stories/HL:</b> {m['stories_sent']}  •  🎬 <b>Posts/Reels:</b> {m['posts_sent']}  •  📹 <b>Videos:</b> {m.get('videos_sent', 0)}\n"
        f"• 🛡️ <b>Errors Caught Safely:</b> {m['errors_caught']}\n\n"
        f"🔔 <b>Live Search Alerts to Admin:</b> {live_lbl}  |  <b>Self Alerts:</b> {self_lbl}"
    )

    rows = [
        [
            InlineKeyboardButton(f"👥 Users & Histories ({len(admin_store.users)})", callback_data="adm:users:0"),
            InlineKeyboardButton("📜 Recent Searches", callback_data="adm:recent:0"),
        ],
        [
            InlineKeyboardButton("📄 Download Temp File (.txt)", callback_data="adm:export"),
            InlineKeyboardButton("🔄 Refresh Panel", callback_data="adm:home"),
        ],
        [
            InlineKeyboardButton(f"🔔 Live Alerts: {live_lbl}", callback_data="adm:tog_all"),
            InlineKeyboardButton(f"👤 Self Alerts: {self_lbl}", callback_data="adm:tog_self"),
        ],
        [InlineKeyboardButton("🗑️ Clear Temp History File", callback_data="adm:clear_ask")],
    ]
    return text, with_nav(rows, back_cb="nav:home")


@safe_handler
async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id if update.effective_user else None
    if not admin_store.is_admin(uid):
        await _safe_send_or_edit(
            update,
            context,
            "⛔ <b>Access Denied:</b> Ye panel sirf Bot Admin ke liye hai.",
            with_nav([], back_cb="nav:home"),
            prefer_edit=False,
        )
        return
    text, kb = _build_admin_home_screen()
    await _safe_send_or_edit(update, context, text, kb, prefer_edit=False)


@safe_handler
async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    uid = update.effective_user.id if update.effective_user else None
    if not admin_store.is_admin(uid):
        await _safe_answer(query, "⛔ Admin access only!", alert=True)
        return

    data = query.data
    chat_id = query.message.chat_id if query.message else update.effective_chat.id

    if data == "adm:home":
        await _safe_answer(query, "👑 Admin Panel Refreshed")
        text, kb = _build_admin_home_screen()
        await _safe_send_or_edit(update, context, text, kb, prefer_edit=True)
        return

    if data == "adm:tog_all":
        state = admin_store.toggle_live_alerts()
        await _safe_answer(query, f"🔔 Live Search Alerts: {'ON' if state else 'OFF'}")
        text, kb = _build_admin_home_screen()
        await _safe_send_or_edit(update, context, text, kb, prefer_edit=True)
        return

    if data == "adm:tog_self":
        state = admin_store.toggle_self_alerts()
        await _safe_answer(query, f"👤 Self Search Alerts: {'ON' if state else 'OFF'}")
        text, kb = _build_admin_home_screen()
        await _safe_send_or_edit(update, context, text, kb, prefer_edit=True)
        return

    if data.startswith("adm:users:"):
        page = int(data.split(":")[2]) if data.split(":")[2].isdigit() else 0
        await _safe_answer(query, "👥 Loading Users...")
        users = admin_store.get_sorted_users()
        per_page = 8
        start = page * per_page
        chunk = users[start : start + per_page]

        lines = [
            f"👥 <b>All Bot Users ({len(users)})</b> — Page {page + 1}",
            "━━━━━━━━━━━━━━━━━━━━━━",
            "Kisi bhi user par tap karke uski <b>full profile details + poori search history</b> dekhein:\n",
        ]
        rows: List[List[InlineKeyboardButton]] = []
        if not chunk:
            lines.append("<i>Abhi tak koi user search record nahi hui hai.</i>")
        for idx, u in enumerate(chunk, start + 1):
            un = f"@{u['username']}" if u.get("username") else f"ID:{u['user_id']}"
            lines.append(
                f"{idx}. <b>{html.escape(u['full_name'])}</b> (<code>{html.escape(un)}</code>) — "
                f"<b>{u.get('total_searches', 0)}</b> searches"
            )
            btn_txt = f"👤 {u['full_name'][:18]} ({un[:14]}) • {u.get('total_searches', 0)} 🔍"
            rows.append([InlineKeyboardButton(btn_txt, callback_data=f"adm:u:{u['user_id']}:0")])

        pag_row: List[InlineKeyboardButton] = []
        if page > 0:
            pag_row.append(InlineKeyboardButton("⬅️ Prev Page", callback_data=f"adm:users:{page - 1}"))
        if start + per_page < len(users):
            pag_row.append(InlineKeyboardButton("Next Page ➡️", callback_data=f"adm:users:{page + 1}"))
        if pag_row:
            rows.append(pag_row)

        await _safe_send_or_edit(update, context, "\n".join(lines), with_nav(rows, back_cb="adm:home"), prefer_edit=True)
        return

    if data.startswith("adm:u:"):
        parts = data.split(":")
        target_uid = parts[2]
        page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        await _safe_answer(query, "📜 User Details & History")
        u = admin_store.get_user(target_uid)
        if not u:
            await _safe_send_or_edit(
                update,
                context,
                "⚠️ Ye user temp history mein nahi mila.",
                with_nav([], back_cb="adm:users:0"),
                prefer_edit=True,
            )
            return

        searches = u.get("searches") or []
        per_page = 10
        start = page * per_page
        chunk = searches[start : start + per_page]
        uname_str = f"@{html.escape(u['username'])}" if u.get("username") else "None"

        lines = [
            "👤 <b>User Details &amp; Search History</b>",
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"• <b>Name:</b> <a href='tg://user?id={u['user_id']}'>{html.escape(u['full_name'])}</a>",
            f"• <b>Username:</b> <code>{uname_str}</code>",
            f"• <b>User ID:</b> <code>{u['user_id']}</code>  •  <b>Lang:</b> {html.escape(u.get('language_code') or 'N/A')}",
            f"• <b>First Seen:</b> {html.escape(str(u.get('first_seen')))}",
            f"• <b>Last Active:</b> {html.escape(str(u.get('last_seen')))}",
            f"• <b>Total Searches:</b> <b>{u.get('total_searches', 0)}</b> "
            f"(📸 IG: {u.get('ig_count', 0)} | 👻 Snap: {u.get('snap_count', 0)} | ✈️ TG: {u.get('tg_count', 0)})",
            "",
            f"📜 <b>Search History ({len(searches)} items — Page {page + 1}):</b>",
        ]
        if not chunk:
            lines.append("<i>No searches yet.</i>")
        for idx, s in enumerate(chunk, start + 1):
            lines.append(
                f"{idx}. <code>{html.escape(s['time'])}</code>\n"
                f"   {s['app']} ({html.escape(s['action'])}) ➜ <code>{html.escape(s['query'][:70])}</code>\n"
                f"   <i>{html.escape(s['status'][:70])}</i>"
            )

        rows: List[List[InlineKeyboardButton]] = []
        pag_row = []
        if page > 0:
            pag_row.append(InlineKeyboardButton("⬅️ Newer", callback_data=f"adm:u:{target_uid}:{page - 1}"))
        if start + per_page < len(searches):
            pag_row.append(InlineKeyboardButton("Older ➡️", callback_data=f"adm:u:{target_uid}:{page + 1}"))
        if pag_row:
            rows.append(pag_row)
        rows.append(
            [
                InlineKeyboardButton("📄 Export User Temp File (.txt)", callback_data=f"adm:uexp:{target_uid}"),
                InlineKeyboardButton("🔄 Refresh", callback_data=f"adm:u:{target_uid}:{page}"),
            ]
        )
        await _safe_send_or_edit(update, context, "\n".join(lines), with_nav(rows, back_cb="adm:users:0"), prefer_edit=True)
        return

    if data.startswith("adm:recent:"):
        page = int(data.split(":")[2]) if data.split(":")[2].isdigit() else 0
        await _safe_answer(query, "📜 Recent Global Searches")
        all_s = admin_store.get_recent_searches(limit=100)
        per_page = 10
        start = page * per_page
        chunk = all_s[start : start + per_page]

        lines = [
            f"📜 <b>Recent Searches Feed ({len(all_s)})</b> — Page {page + 1}",
            "━━━━━━━━━━━━━━━━━━━━━━",
        ]
        if not chunk:
            lines.append("<i>Abhi tak koi search record nahi hui hai.</i>")
        for idx, s in enumerate(chunk, start + 1):
            un = f"@{s['username']}" if s.get("username") else str(s.get("user_id"))
            lines.append(
                f"{idx}. <b>{html.escape(s['full_name'])}</b> (<code>{html.escape(un)}</code>)\n"
                f"   {s['app']} • {html.escape(s['action'])} ➜ <code>{html.escape(s['query'][:60])}</code>\n"
                f"   🕒 {html.escape(s['time'])} | {html.escape(s['status'][:50])}"
            )
        rows = []
        pag = []
        if page > 0:
            pag.append(InlineKeyboardButton("⬅️ Newer", callback_data=f"adm:recent:{page - 1}"))
        if start + per_page < len(all_s):
            pag.append(InlineKeyboardButton("Older ➡️", callback_data=f"adm:recent:{page + 1}"))
        if pag:
            rows.append(pag)
        rows.append([InlineKeyboardButton("🔄 Refresh Feed", callback_data=f"adm:recent:{page}")])
        await _safe_send_or_edit(update, context, "\n".join(lines), with_nav(rows, back_cb="adm:home"), prefer_edit=True)
        return

    if data == "adm:export" or data.startswith("adm:uexp:"):
        target_uid = data.split(":", 2)[2] if data.startswith("adm:uexp:") else None
        await _safe_answer(query, "📄 Temp report file ban rahi hai...")
        tmp_txt_path = await asyncio.to_thread(admin_store.create_export_temp_txt, target_uid)
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
            with open(tmp_txt_path, "rb") as f:
                fname = f"user_{target_uid}_history.tmp.txt" if target_uid else "bot_admin_full_report.tmp.txt"
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=f,
                    filename=fname,
                    caption=(
                        "📄 <b>Admin Temp History Report</b>\n"
                        "<i>(Generated in /tmp without any database!)</i>"
                    ),
                    parse_mode=ParseMode.HTML,
                    reply_markup=with_nav([], back_cb=f"adm:u:{target_uid}:0" if target_uid else "adm:home"),
                )
        finally:
            try:
                os.remove(tmp_txt_path)
            except Exception:
                pass
        return

    if data == "adm:clear_ask":
        await _safe_answer(query)
        await _safe_send_or_edit(
            update,
            context,
            "🗑️ <b>Confirm Clear Temp History?</b>\n\n"
            "Kya aap `/tmp` wali user search history aur counters reset karna chahte hain?",
            with_nav(
                [[InlineKeyboardButton("✅ Yes, Clear Temp History", callback_data="adm:clear_yes")]],
                back_cb="adm:home",
            ),
            prefer_edit=True,
        )
        return

    if data == "adm:clear_yes":
        admin_store.clear_history()
        await _safe_answer(query, "🗑️ Temp History Cleared!")
        text, kb = _build_admin_home_screen()
        await _safe_send_or_edit(update, context, text, kb, prefer_edit=True)
        return


# ===========================================================================
# Media Sending Engine (Always Attaches Working Back + Main Menu Buttons!)
# ===========================================================================

async def _send_media_items(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    items: List[MediaItem],
    caption_html: str,
    reply_markup: InlineKeyboardMarkup,
    file_prefix: str = "media",
    back_cb: str = "nav:home",
) -> int:
    """Download and send 1..N MediaItems with full error safety + Back/Menu navigation."""
    if not items:
        return 0

    if len(items) == 1:
        it = items[0]
        await context.bot.send_chat_action(
            chat_id=chat_id,
            action=ChatAction.UPLOAD_VIDEO if it.is_video else ChatAction.UPLOAD_PHOTO,
        )
        raw_bytes = await asyncio.to_thread(insta_service.download_media_bytes, it.media_url)
        if raw_bytes is None:
            dl_kb = with_nav(
                [[InlineKeyboardButton("📥 Download Full HD Media", url=it.media_url)]],
                back_cb=back_cb,
            )
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"{caption_html}\n\n⚡ <i>Video size 50MB se badi hai — niche button se direct HD download karein:</i>",
                parse_mode=ParseMode.HTML,
                reply_markup=dl_kb,
            )
            return 1

        buf = io.BytesIO(raw_bytes)
        if it.is_video:
            buf.name = f"{file_prefix}.mp4"
            await context.bot.send_video(
                chat_id=chat_id,
                video=buf,
                caption=caption_html[:1020],
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
                reply_markup=reply_markup,
            )
        else:
            buf.name = f"{file_prefix}.{_img_ext(raw_bytes)}"
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=buf,
                caption=caption_html[:1020],
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        return 1

    # Multi-item Album (2..N items)
    sent_count = 0
    for batch_start in range(0, len(items), 10):
        batch = items[batch_start : batch_start + 10]
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
        downloaded = await asyncio.gather(
            *[asyncio.to_thread(insta_service.download_media_bytes, m.media_url) for m in batch],
            return_exceptions=True,
        )
        media_group = []
        oversize_links: List[str] = []
        for idx, (m, bdata) in enumerate(zip(batch, downloaded)):
            if isinstance(bdata, Exception) or not bdata:
                oversize_links.append(m.media_url)
                continue
            stream = io.BytesIO(bdata)
            cap = caption_html[:1020] if (batch_start == 0 and len(media_group) == 0) else None
            pmode = ParseMode.HTML if cap else None
            if m.is_video:
                stream.name = f"{file_prefix}_{batch_start + idx + 1}.mp4"
                media_group.append(
                    InputMediaVideo(media=stream, caption=cap, parse_mode=pmode, supports_streaming=True)
                )
            else:
                stream.name = f"{file_prefix}_{batch_start + idx + 1}.{_img_ext(bdata)}"
                media_group.append(
                    InputMediaPhoto(media=stream, caption=cap, parse_mode=pmode)
                )

        if len(media_group) == 1:
            single = media_group[0]
            if isinstance(single, InputMediaVideo):
                await context.bot.send_video(
                    chat_id=chat_id,
                    video=single.media,
                    caption=caption_html[:1020] if batch_start == 0 else None,
                    parse_mode=ParseMode.HTML,
                    supports_streaming=True,
                )
            else:
                await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=single.media,
                    caption=caption_html[:1020] if batch_start == 0 else None,
                    parse_mode=ParseMode.HTML,
                )
            sent_count += 1
        elif len(media_group) > 1:
            await context.bot.send_media_group(chat_id=chat_id, media=media_group)
            sent_count += len(media_group)

        for ov_url in oversize_links:
            await context.bot.send_message(
                chat_id=chat_id,
                text="📥 <b>Large HD Video Slide:</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([[InlineKeyboardButton("📥 Download HD Video", url=ov_url)]], back_cb=back_cb),
            )
            sent_count += 1

    if sent_count > 0:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"✅ Total <b>{sent_count}</b> HD items bheje gaye! Niche se aage chunein:",
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    return sent_count


# ===========================================================================
# 1. INSTAGRAM HANDLERS (Profile + HD DP, Stories, Highlights, Posts, Reels)
# ===========================================================================

def build_profile_caption(result: ProfilePicResult) -> str:
    safe_user = html.escape(result.username)
    badges: List[str] = []
    if result.is_verified:
        badges.append("☑️ Verified")
    badges.append("🔒 Private" if result.is_private else "🌐 Public")
    if result.category:
        badges.append(f"🏷️ {html.escape(result.category)}")

    header = f"👤 <b>{html.escape(result.full_name)}</b> " if result.full_name else "👤 "
    header += f"(<code>@{safe_user}</code>)"
    lines = [
        header,
        " • ".join(badges),
        "",
        f"📸 <b>Posts:</b> {_fmt_num(result.posts_count)}",
        f"👥 <b>Followers:</b> {_fmt_num(result.followers_count)}",
        f"👣 <b>Following:</b> {_fmt_num(result.following_count)}",
    ]
    if result.has_public_story:
        lines.append("⭕ <b>Story:</b> 🟢 Active Story Available!")
    if result.biography:
        bio_clean = html.escape(result.biography[:300])
        if len(result.biography) > 300:
            bio_clean += "…"
        lines.append(f"\n📝 <b>Bio:</b>\n{bio_clean}")
    if result.external_url:
        lines.append(f"\n🔗 <b>Link:</b> {html.escape(result.external_url)}")
    if result.user_id:
        lines.append(f"\n🆔 <b>ID:</b> <code>{html.escape(result.user_id)}</code>")
    return "\n".join(lines)[:1020]


def build_ig_profile_keyboard(username: str) -> InlineKeyboardMarkup:
    u = username[:30]
    return with_nav(
        [
            [
                InlineKeyboardButton("⭕ Stories", callback_data=f"stories:{u}"),
                InlineKeyboardButton("✨ Highlights", callback_data=f"highlights:{u}"),
            ],
            [
                InlineKeyboardButton("📸 Latest Posts", callback_data=f"posts:{u}"),
                InlineKeyboardButton("🎬 Latest Reels", callback_data=f"reels:{u}"),
            ],
            [
                InlineKeyboardButton("📥 Original HD DP", callback_data=f"hd_doc:{u}"),
                InlineKeyboardButton("🔗 Open IG", url=f"https://www.instagram.com/{username}/"),
            ],
        ],
        back_cb="nav:app:ig",
    )


async def _handle_ig_profile(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_query: str
) -> None:
    BOT_STATE["messages_handled"] += 1
    sender = _sender_label(update)
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="📸 <b>Instagram Profile &amp; Full HD DP fetch ho rahi hai...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        _, clean_u, _ = classify_instagram_input(raw_query)
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
        result: ProfilePicResult = await asyncio.to_thread(insta_service.get_profile_pic, clean_u)

        photo_stream = io.BytesIO(result.image_bytes)
        photo_stream.name = f"{result.username}_dp_hd.jpg"
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=photo_stream,
            caption=build_profile_caption(result),
            parse_mode=ParseMode.HTML,
            reply_markup=build_ig_profile_keyboard(result.username),
        )
        await _safe_delete(status_msg)
        BOT_STATE["pics_sent"] += 1
        admin_store.bump_metric("pics_sent", 1)
        log_activity(sender, f"IG @{result.username}", "✅ Sent IG Profile + HD DP")
        await _record_and_notify_admin(
            update, context, "ig", "Profile + HD DP", f"@{result.username}", "✅ Sent HD DP"
        )
    except ProfileNotFoundError as exc:
        err_text = f"❌ {html.escape(str(exc))}"
        rows: List[List[InlineKeyboardButton]] = []
        if exc.suggestions:
            err_text += "\n\n🔍 <b>Milte-julte Instagram accounts:</b>"
            for s in exc.suggestions[:6]:
                rows.append([InlineKeyboardButton(f"📸 @{s}", callback_data=f"pick:{s[:30]}")])
        await status_msg.edit_text(
            err_text, parse_mode=ParseMode.HTML, reply_markup=with_nav(rows, back_cb="nav:app:ig")
        )
        await _record_and_notify_admin(update, context, "ig", "Profile + HD DP", raw_query, "❌ Not Found")
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Instagram Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:ig"),
        )
        await _record_and_notify_admin(update, context, "ig", "Profile + HD DP", raw_query, f"⚠️ {exc}")


async def _handle_ig_story(
    chat_id: int,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    username: str,
    story_id: Optional[str] = None,
) -> None:
    clean_user = username.strip().lstrip("@").lower()
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"⏳ <b>@{html.escape(clean_user)}</b> ki Instagram Stories check ho rahi hain...",
        parse_mode=ParseMode.HTML,
    )
    try:
        stories = await asyncio.to_thread(insta_service.get_user_stories, clean_user, story_id)
        if not stories:
            hint = (
                "\n<i>(Private followed account ke liye IG Menu ➜ 🔐 Login karein.)</i>"
                if not insta_service.session_id
                else ""
            )
            await status_msg.edit_text(
                f"ℹ️ <b>@{html.escape(clean_user)}</b> ki abhi koi active Story nahi hai (last 24h).{hint}",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav(
                    [
                        [
                            InlineKeyboardButton("✨ Check Highlights", callback_data=f"highlights:{clean_user[:30]}"),
                            InlineKeyboardButton("📸 Latest Posts", callback_data=f"posts:{clean_user[:30]}"),
                        ]
                    ],
                    back_cb="nav:app:ig",
                ),
            )
            await _record_and_notify_admin(update, context, "ig", "Stories", f"@{clean_user}", "ℹ️ No active story")
            return

        kb = with_nav(
            [
                [
                    InlineKeyboardButton(f"👤 @{clean_user[:18]} DP", callback_data=f"pick:{clean_user[:30]}"),
                    InlineKeyboardButton("✨ Highlights", callback_data=f"highlights:{clean_user[:30]}"),
                ]
            ],
            back_cb="nav:app:ig",
        )
        sent = await _send_media_items(
            chat_id=chat_id,
            context=context,
            items=stories[:10],
            caption_html=f"⭕ <b>@{html.escape(clean_user)}</b> — Instagram Story ({len(stories)} items)",
            reply_markup=kb,
            file_prefix=f"{clean_user}_story",
            back_cb="nav:app:ig",
        )
        await _safe_delete(status_msg)
        BOT_STATE["stories_sent"] += max(1, sent)
        admin_store.bump_metric("stories_sent", max(1, sent))
        await _record_and_notify_admin(
            update, context, "ig", "Stories", f"@{clean_user}", f"✅ Sent {sent} stories"
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Instagram Story Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:ig"),
        )
        await _record_and_notify_admin(update, context, "ig", "Stories", f"@{clean_user}", f"⚠️ {exc}")


async def _handle_ig_post_download(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, shortcode_or_url: str
) -> None:
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="⏳ <b>Instagram Post / Reel HD mein download ho rahi hai...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        post: PostDownloadResult = await asyncio.to_thread(
            insta_service.download_post_or_reel, shortcode_or_url
        )
        kind_label = (
            f"📚 Carousel ({len(post.items)} Slides)"
            if len(post.items) > 1
            else ("🎬 HD Reel / Video" if post.items and post.items[0].is_video else "📸 HD Photo Post")
        )
        cap_lines = [kind_label]
        if post.owner_username:
            owner_txt = f"👤 <b>@{html.escape(post.owner_username)}</b>"
            if post.owner_full_name:
                owner_txt += f" ({html.escape(post.owner_full_name)})"
            cap_lines.append(owner_txt)

        stats_bits = []
        if post.like_count is not None:
            stats_bits.append(f"❤️ {_fmt_short(post.like_count)}")
        if post.comment_count is not None:
            stats_bits.append(f"💬 {_fmt_short(post.comment_count)}")
        if post.view_count is not None:
            stats_bits.append(f"▶️ {_fmt_short(post.view_count)} views")
        if stats_bits:
            cap_lines.append("  •  ".join(stats_bits))
        if post.caption:
            clean_cap = html.escape(post.caption[:420]) + ("…" if len(post.caption) > 420 else "")
            cap_lines.append(f"\n📝 {clean_cap}")

        rows: List[List[InlineKeyboardButton]] = []
        if post.owner_username:
            u = post.owner_username[:30]
            rows.append(
                [
                    InlineKeyboardButton(f"👤 @{u[:16]} DP", callback_data=f"pick:{u}"),
                    InlineKeyboardButton("⭕ Stories", callback_data=f"stories:{u}"),
                ]
            )
        rows.append([InlineKeyboardButton("🔗 View on Instagram", url=f"https://www.instagram.com/p/{post.shortcode}/")])

        sent = await _send_media_items(
            chat_id=chat_id,
            context=context,
            items=post.items,
            caption_html="\n".join(cap_lines),
            reply_markup=with_nav(rows, back_cb="nav:app:ig"),
            file_prefix=f"{post.owner_username or 'ig'}_{post.shortcode}",
            back_cb="nav:app:ig",
        )
        await _safe_delete(status_msg)
        BOT_STATE["posts_sent"] += max(1, sent)
        admin_store.bump_metric("posts_sent", max(1, sent))
        await _record_and_notify_admin(
            update, context, "ig", "Post / Reel", shortcode_or_url, f"✅ Sent {sent} item(s)"
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Post/Reel Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:ig"),
        )
        await _record_and_notify_admin(update, context, "ig", "Post / Reel", shortcode_or_url, f"⚠️ {exc}")


async def _show_ig_posts_or_reels_picker(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, username: str, reels_only: bool = False
) -> None:
    clean_user = username.strip().lstrip("@").lower()
    label = "Reels" if reels_only else "Posts"
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"⏳ <b>@{html.escape(clean_user)}</b> ki latest Instagram {label} load ho rahi hain...",
        parse_mode=ParseMode.HTML,
    )
    try:
        items = await asyncio.to_thread(
            insta_service.get_recent_reels if reels_only else insta_service.get_recent_posts,
            clean_user,
            8,
        )
        if not items:
            await status_msg.edit_text(
                f"ℹ️ <b>@{html.escape(clean_user)}</b> ki koi public {label} nahi mili.",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav(
                    [[InlineKeyboardButton(f"👤 @{clean_user[:20]} Profile DP", callback_data=f"pick:{clean_user[:30]}")]],
                    back_cb="nav:app:ig",
                ),
            )
            await _record_and_notify_admin(update, context, "ig", f"List {label}", f"@{clean_user}", f"ℹ️ 0 {label}")
            return

        lines = [f"{'🎬' if reels_only else '📸'} <b>@{html.escape(clean_user)} — Latest {len(items)} {label}</b>\nTap karke HD mein download karein:\n"]
        rows: List[List[InlineKeyboardButton]] = []
        for i, p in enumerate(items, 1):
            icon = "🎬" if (reels_only or p.is_video) else ("📚" if p.is_carousel else "🖼")
            snip = p.caption.replace("\n", " ").strip()[:36]
            stat = f"▶️ {_fmt_short(p.view_count)}" if p.view_count else (f"❤️ {_fmt_short(p.like_count)}" if p.like_count else p.shortcode[:6])
            lines.append(f"{i}. {icon} {html.escape(snip or label)} ({stat})")
            rows.append([InlineKeyboardButton(f"{i}. {icon} Download ({stat})", callback_data=f"dlpost:{p.shortcode}")])

        await status_msg.edit_text(
            "\n".join(lines)[:4000],
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(rows, back_cb="nav:app:ig"),
        )
        await _record_and_notify_admin(
            update, context, "ig", f"Browse {label}", f"@{clean_user}", f"✅ Listed {len(items)} {label}"
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:ig"),
        )


async def _show_ig_highlights_picker(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, username: str
) -> None:
    clean_user = username.strip().lstrip("@").lower()
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"⏳ <b>@{html.escape(clean_user)}</b> ke Instagram Highlights load ho rahe hain...",
        parse_mode=ParseMode.HTML,
    )
    try:
        highlights: List[HighlightSummary] = await asyncio.to_thread(
            insta_service.get_user_highlights, clean_user
        )
        if not highlights:
            await status_msg.edit_text(
                f"ℹ️ <b>@{html.escape(clean_user)}</b> ke profile par koi Public Highlights nahi hain.",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:ig"),
            )
            await _record_and_notify_admin(update, context, "ig", "Highlights", f"@{clean_user}", "ℹ️ 0 Highlights")
            return

        rows: List[List[InlineKeyboardButton]] = []
        pair: List[InlineKeyboardButton] = []
        for hl in highlights[:12]:
            cb = f"hl:{clean_user[:24]}:{hl.highlight_id}"
            if len(cb.encode("utf-8")) > 64:
                continue
            pair.append(InlineKeyboardButton(f"✨ {hl.title[:20]}", callback_data=cb))
            if len(pair) == 2:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)

        await status_msg.edit_text(
            f"✨ <b>@{html.escape(clean_user)} — Instagram Highlights ({len(highlights)})</b>\n"
            "Kisi bhi Highlight button par tap karke slides download karein:",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(rows, back_cb="nav:app:ig"),
        )
        await _record_and_notify_admin(
            update, context, "ig", "Highlights", f"@{clean_user}", f"✅ Listed {len(highlights)} Highlights"
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Highlights Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:ig"),
        )


@safe_handler
async def hd_document_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    username = query.data.split(":", 1)[1].strip().lower()
    await _safe_answer(query, "📥 Original HD DP file bhej rahe hain...")
    await context.bot.send_chat_action(chat_id=query.message.chat_id, action=ChatAction.UPLOAD_DOCUMENT)

    cached = insta_service.get_cached_by_username(username)
    if cached is None:
        cached = await asyncio.to_thread(insta_service.get_profile_pic, username)

    doc_stream = io.BytesIO(cached.image_bytes)
    doc_stream.name = f"{cached.username}_hd_profile_pic.jpg"
    await query.message.reply_document(
        document=doc_stream,
        filename=doc_stream.name,
        caption=f"📂 <b>@{html.escape(cached.username)}</b> — Original Uncompressed HD DP",
        parse_mode=ParseMode.HTML,
        reply_markup=with_nav([], back_cb="nav:app:ig"),
    )
    BOT_STATE["pics_sent"] += 1
    admin_store.bump_metric("pics_sent", 1)
    await _record_and_notify_admin(update, context, "ig", "Original HD DP File", f"@{cached.username}", "✅ Sent HD File")


@safe_handler
async def pick_user_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    username = query.data.split(":", 1)[1].strip()
    await _safe_answer(query, f"⏳ @{username} load ho raha hai...")
    await _handle_ig_profile(query.message.chat_id, update, context, username)


@safe_handler
async def media_action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    chat_id = query.message.chat_id
    data = query.data

    if data.startswith("stories:"):
        username = data.split(":", 1)[1]
        await _safe_answer(query, f"⭕ @{username} Stories...")
        await _handle_ig_story(chat_id, update, context, username)
        return

    if data.startswith("posts:"):
        username = data.split(":", 1)[1]
        await _safe_answer(query, f"📸 @{username} Posts...")
        await _show_ig_posts_or_reels_picker(chat_id, update, context, username, reels_only=False)
        return

    if data.startswith("reels:"):
        username = data.split(":", 1)[1]
        await _safe_answer(query, f"🎬 @{username} Reels...")
        await _show_ig_posts_or_reels_picker(chat_id, update, context, username, reels_only=True)
        return

    if data.startswith("highlights:"):
        username = data.split(":", 1)[1]
        await _safe_answer(query, f"✨ @{username} Highlights...")
        await _show_ig_highlights_picker(chat_id, update, context, username)
        return

    if data.startswith("dlpost:"):
        shortcode = data.split(":", 1)[1]
        await _safe_answer(query, "⏳ Downloading HD Post/Reel...")
        await _handle_ig_post_download(chat_id, update, context, shortcode)
        return

    if data.startswith("hl:") or data.startswith("hlm:"):
        parts = data.split(":")
        username = parts[1]
        hid = parts[2]
        offset = int(parts[3]) if (data.startswith("hlm:") and len(parts) >= 4 and parts[3].isdigit()) else 0
        await _safe_answer(query, "✨ Highlight download shuru...")
        status_msg = await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏳ <b>@{html.escape(username)}</b> Highlight slides download ho rahi hain...",
            parse_mode=ParseMode.HTML,
        )
        try:
            items = await asyncio.to_thread(insta_service.get_highlight_items, username, hid)
            if not items or offset >= len(items):
                await status_msg.edit_text(
                    "ℹ️ Is Highlight mein koi media nahi mili.",
                    reply_markup=with_nav([], back_cb=f"highlights:{username[:30]}"),
                )
                return
            chunk = items[offset : offset + 10]
            next_offset = offset + 10
            rows: List[List[InlineKeyboardButton]] = []
            if next_offset < len(items):
                cb_more = f"hlm:{username}:{hid}:{next_offset}"
                if len(cb_more.encode("utf-8")) <= 64:
                    rows.append([InlineKeyboardButton(f"⬇️ Next Slides ({next_offset + 1}–{min(next_offset + 10, len(items))})", callback_data=cb_more)])
            sent = await _send_media_items(
                chat_id=chat_id,
                context=context,
                items=chunk,
                caption_html=f"✨ <b>@{html.escape(username)}</b> — Highlight ({offset + 1}–{offset + len(chunk)} of {len(items)})",
                reply_markup=with_nav(rows, back_cb=f"highlights:{username[:30]}"),
                file_prefix=f"{username}_hl_{hid}",
                back_cb=f"highlights:{username[:30]}",
            )
            await _safe_delete(status_msg)
            BOT_STATE["stories_sent"] += max(1, sent)
            admin_store.bump_metric("stories_sent", max(1, sent))
            await _record_and_notify_admin(
                update, context, "ig", "Highlight Download", f"@{username} ({hid})", f"✅ Sent {len(chunk)} slides"
            )
        except Exception as exc:
            admin_store.bump_metric("errors_caught", 1)
            await status_msg.edit_text(
                f"⚠️ <b>Highlight Error:</b> {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:ig"),
            )


# ===========================================================================
# 2. SNAPCHAT HANDLERS (Dual Front + BG HD DP, Stories, Highlights, Spotlight)
# ===========================================================================

def _build_snap_caption(prof: SnapProfileResult, pic_tag: str = "") -> str:
    badge = " ⭐ Verified" if prof.is_verified else ""
    acct_label = (
        "🟡 <b>Snapchat Public Profile</b>"
        if prof.is_public_creator
        else ("🟡 <b>Snapchat 3D Bitmoji Profile</b>" if prof.has_bitmoji_3d else "🟡 <b>Snapchat Account (Snapcode)</b>")
    )
    if pic_tag:
        acct_label += f"  •  <i>{pic_tag}</i>"
    lines = [
        f"👻 <b>{html.escape(prof.display_name)}</b> (<code>@{html.escape(prof.username)}</code>){badge}",
        acct_label,
        "",
    ]
    if prof.subscribers is not None:
        lines.append(f"👥 <b>Subscribers:</b> {_fmt_num(prof.subscribers)}")
    lines.append(f"⭕ <b>Active Stories:</b> {len(prof.stories)}  •  ✨ <b>Highlights:</b> {len(prof.highlights)}")
    if prof.spotlights:
        lines.append(f"🔥 <b>Spotlights:</b> {len(prof.spotlights)}")
    if prof.address:
        lines.append(f"📍 {html.escape(prof.address)}")
    if prof.bio:
        lines.append(f"\n📝 <b>Bio:</b>\n{html.escape(prof.bio[:260])}")
    if prof.website_url:
        lines.append(f"\n🔗 {html.escape(prof.website_url)}")
    return "\n".join(lines)[:1020]


def _build_snap_keyboard(prof: SnapProfileResult) -> InlineKeyboardMarkup:
    u = prof.username[:28]
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(f"👻 Stories ({len(prof.stories)})", callback_data=f"sc_st:{u}:0"),
            InlineKeyboardButton(f"✨ Highlights ({len(prof.highlights)})", callback_data=f"sc_hl:{u}"),
        ]
    ]
    row2: List[InlineKeyboardButton] = []
    if prof.spotlights:
        row2.append(InlineKeyboardButton(f"🔥 Spotlights ({len(prof.spotlights)})", callback_data=f"sc_sp:{u}:0"))
    row2.append(InlineKeyboardButton("📥 Original HD Pics", callback_data=f"sc_hd:{u}"))
    rows.append(row2)
    rows.append(
        [
            InlineKeyboardButton("🟨 Snapcode QR", callback_data=f"sc_qr:{u}"),
            InlineKeyboardButton("🔗 Snapchat", url=f"https://www.snapchat.com/@{prof.username}"),
        ]
    )
    return with_nav(rows, back_cb="nav:app:snap")


async def _handle_snap_profile(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str
) -> None:
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="👻 <b>Snapchat Profile (Front + Background HD DP) fetch ho raha hai...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        kind, val = parse_snapchat_input(raw_input)
        if kind == "spotlight_url":
            await _safe_delete(status_msg)
            await _handle_snap_spotlight(chat_id, update, context, raw_input)
            return

        prof: SnapProfileResult = await asyncio.to_thread(snap_service.get_profile, val)
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)

        if prof.background_bytes:
            # 1) Front Profile Pic (HD)
            f_buf = io.BytesIO(prof.avatar_bytes)
            f_buf.name = f"{prof.username}_snap_front_dp.{_img_ext(prof.avatar_bytes)}"
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=f_buf,
                caption=(
                    f"👤 <b>@{html.escape(prof.username)}</b> — <b>Front Profile Pic (1/2)</b>\n"
                    f"<i>({html.escape(prof.display_name)})</i>"
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:snap"),
            )

            # 2) Background / Cover Pic (HD) + Full Info + Action Menu + Back/Menu
            b_buf = io.BytesIO(prof.background_bytes)
            b_buf.name = f"{prof.username}_snap_background_dp.{_img_ext(prof.background_bytes)}"
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=b_buf,
                caption=_build_snap_caption(prof, pic_tag="🏞️ Background Pic (2/2)"),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_snap_keyboard(prof),
            )
            BOT_STATE["pics_sent"] += 2
            admin_store.bump_metric("pics_sent", 2)
            status_str = "✅ Sent Front + Background HD DP"
        else:
            buf = io.BytesIO(prof.avatar_bytes)
            buf.name = f"{prof.username}_snap_hd.{_img_ext(prof.avatar_bytes)}"
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=buf,
                caption=_build_snap_caption(prof),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_snap_keyboard(prof),
            )
            BOT_STATE["pics_sent"] += 1
            admin_store.bump_metric("pics_sent", 1)
            status_str = "✅ Sent Snapchat HD DP"

        await _safe_delete(status_msg)
        await _record_and_notify_admin(update, context, "snap", "Profile + HD DP", f"@{prof.username}", status_str)
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Snapchat Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:snap"),
        )
        await _record_and_notify_admin(update, context, "snap", "Profile + HD DP", raw_input, f"⚠️ {exc}")


async def _handle_snap_stories(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str, offset: int = 0
) -> None:
    BOT_STATE["messages_handled"] += 1
    wait_m = await context.bot.send_message(
        chat_id=chat_id,
        text="👻 <b>Snapchat Stories download ho rahi hain...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        kind, val = parse_snapchat_input(raw_input)
        if kind == "spotlight_url":
            await _safe_delete(wait_m)
            await _handle_snap_spotlight(chat_id, update, context, raw_input)
            return

        prof = await asyncio.to_thread(snap_service.get_profile, val)
        uname = prof.username
        if not prof.stories:
            rows = [[InlineKeyboardButton(f"✨ Highlights ({len(prof.highlights)})", callback_data=f"sc_hl:{uname[:28]}")]] if prof.highlights else []
            await wait_m.edit_text(
                f"ℹ️ <b>@{html.escape(uname)}</b> ki abhi koi Public Snapchat Story active nahi hai (last 24h).",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav(rows, back_cb="nav:app:snap"),
            )
            await _record_and_notify_admin(update, context, "snap", "Snap Stories", f"@{uname}", "ℹ️ No active story")
            return

        chunk = prof.stories[offset : offset + 10]
        next_off = offset + 10
        rows = []
        if next_off < len(prof.stories):
            rows.append([InlineKeyboardButton(f"⬇️ Next Snaps ({next_off + 1}–{min(next_off + 10, len(prof.stories))} of {len(prof.stories)})", callback_data=f"sc_st:{uname[:28]}:{next_off}")])
        rows.append([InlineKeyboardButton(f"✨ @{uname[:18]} Highlights", callback_data=f"sc_hl:{uname[:28]}")])

        sent = await _send_media_items(
            chat_id=chat_id,
            context=context,
            items=chunk,
            caption_html=f"👻 <b>@{html.escape(uname)}</b> — Snapchat Story ({offset + 1}–{offset + len(chunk)} of {len(prof.stories)})",
            reply_markup=with_nav(rows, back_cb="nav:app:snap"),
            file_prefix=f"snap_{uname}_story",
            back_cb="nav:app:snap",
        )
        await _safe_delete(wait_m)
        BOT_STATE["stories_sent"] += max(1, sent)
        admin_store.bump_metric("stories_sent", max(1, sent))
        await _record_and_notify_admin(update, context, "snap", "Snap Stories", f"@{uname}", f"✅ Sent {len(chunk)} snaps")
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await wait_m.edit_text(
            f"⚠️ <b>Snapchat Story Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:snap"),
        )
        await _record_and_notify_admin(update, context, "snap", "Snap Stories", raw_input, f"⚠️ {exc}")


async def _handle_snap_highlights(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str
) -> None:
    BOT_STATE["messages_handled"] += 1
    wait_m = await context.bot.send_message(
        chat_id=chat_id,
        text="✨ <b>Snapchat Highlights load ho rahe hain...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        _, val = parse_snapchat_input(raw_input)
        prof = await asyncio.to_thread(snap_service.get_profile, val)
        uname = prof.username
        if not prof.highlights:
            await wait_m.edit_text(
                f"ℹ️ <b>@{html.escape(uname)}</b> ke Snapchat profile par koi Public Highlights nahi hain.",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:snap"),
            )
            await _record_and_notify_admin(update, context, "snap", "Snap Highlights", f"@{uname}", "ℹ️ 0 Highlights")
            return

        rows: List[List[InlineKeyboardButton]] = []
        for hl in prof.highlights[:15]:
            cb = f"sc_hli:{uname[:26]}:{hl.index}:0"
            if len(cb.encode("utf-8")) <= 64:
                rows.append([InlineKeyboardButton(f"✨ {hl.title[:26]} ({len(hl.snaps)} snaps)", callback_data=cb)])
        # 📥 Send All — saari highlights ek saath
        total_snaps = sum(len(h.snaps) for h in prof.highlights)
        cb_all = f"sc_hlall:{uname[:26]}"
        if len(cb_all.encode("utf-8")) <= 64:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"📥 Send All Highlights ({len(prof.highlights)} • {total_snaps} snaps)",
                        callback_data=cb_all,
                    )
                ]
            )
        await wait_m.edit_text(
            f"✨ <b>@{html.escape(uname)} — Snapchat Highlights ({len(prof.highlights)})</b>\n"
            "Tap karke ek Highlight download karein, ya <b>📥 Send All</b> se saari highlights ek saath lein:",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(rows, back_cb="nav:app:snap"),
        )
        await _record_and_notify_admin(update, context, "snap", "Snap Highlights", f"@{uname}", f"✅ Listed {len(prof.highlights)} Highlights")
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await wait_m.edit_text(
            f"⚠️ <b>Snapchat Highlights Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:snap"),
        )
        await _record_and_notify_admin(update, context, "snap", "Snap Highlights", raw_input, f"⚠️ {exc}")


async def _handle_snap_spotlight(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str, offset: int = 0
) -> None:
    BOT_STATE["messages_handled"] += 1
    wait_m = await context.bot.send_message(
        chat_id=chat_id,
        text="🔥 <b>Snapchat Spotlight HD video download ho rahi hai...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        kind, val = parse_snapchat_input(raw_input)
        if kind == "spotlight_url":
            title, items = await asyncio.to_thread(snap_service.download_share_or_spotlight_url, val)
            sent = await _send_media_items(
                chat_id=chat_id,
                context=context,
                items=items[:10],
                caption_html=f"🔥 <b>{html.escape(title)}</b>",
                reply_markup=with_nav([], back_cb="nav:app:snap"),
                file_prefix="snap_spotlight",
                back_cb="nav:app:snap",
            )
            await _safe_delete(wait_m)
            BOT_STATE["posts_sent"] += max(1, sent)
            admin_store.bump_metric("posts_sent", max(1, sent))
            await _record_and_notify_admin(update, context, "snap", "Spotlight Link", val, f"✅ Sent {sent} video")
            return

        prof = await asyncio.to_thread(snap_service.get_profile, val)
        if not prof.spotlights:
            await wait_m.edit_text(
                f"ℹ️ <b>@{html.escape(prof.username)}</b> ke profile par koi Spotlight video nahi mili.",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:snap"),
            )
            await _record_and_notify_admin(update, context, "snap", "Spotlights", f"@{prof.username}", "ℹ️ 0 Spotlights")
            return

        chunk = prof.spotlights[offset : offset + 10]
        next_off = offset + 10
        rows = []
        if next_off < len(prof.spotlights):
            rows.append([InlineKeyboardButton("⬇️ More Spotlights", callback_data=f"sc_sp:{prof.username[:28]}:{next_off}")])
        sent = await _send_media_items(
            chat_id=chat_id,
            context=context,
            items=chunk,
            caption_html=f"🔥 <b>@{html.escape(prof.username)}</b> — Snapchat Spotlights",
            reply_markup=with_nav(rows, back_cb="nav:app:snap"),
            file_prefix=f"snap_{prof.username}_spotlight",
            back_cb="nav:app:snap",
        )
        await _safe_delete(wait_m)
        BOT_STATE["posts_sent"] += max(1, sent)
        admin_store.bump_metric("posts_sent", max(1, sent))
        await _record_and_notify_admin(update, context, "snap", "Spotlights", f"@{prof.username}", f"✅ Sent {sent} videos")
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await wait_m.edit_text(
            f"⚠️ <b>Spotlight Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:snap"),
        )
        await _record_and_notify_admin(update, context, "snap", "Spotlight", raw_input, f"⚠️ {exc}")


async def _handle_snap_qr(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str
) -> None:
    _, uname = parse_snapchat_input(raw_input)
    qr_bytes = await asyncio.to_thread(snap_service.download_snapcode_bytes, uname)
    qr_buf = io.BytesIO(qr_bytes)
    qr_buf.name = f"{uname}_snapcode_1000px.png"
    await context.bot.send_photo(
        chat_id=chat_id,
        photo=qr_buf,
        caption=f"🟨 <b>@{html.escape(uname)}</b> — HD Snapchat Snapcode (1000×1000)",
        parse_mode=ParseMode.HTML,
        reply_markup=with_nav([], back_cb="nav:app:snap"),
    )
    BOT_STATE["pics_sent"] += 1
    admin_store.bump_metric("pics_sent", 1)
    await _record_and_notify_admin(update, context, "snap", "Snapcode QR", f"@{uname}", "✅ Sent Snapcode")


async def _handle_snap_highlights_all(
    chat_id: int,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_input: str,
    max_snaps: int = 60,
) -> None:
    """📥 Send All — user ki saari Highlights ke snaps ek saath (per-highlight caption ke saath)."""
    BOT_STATE["messages_handled"] += 1
    wait_m = await context.bot.send_message(
        chat_id=chat_id,
        text="📥 <b>Saari Highlights download ho rahi hain...</b>\n<i>(Thoda time lag sakta hai)</i>",
        parse_mode=ParseMode.HTML,
    )
    try:
        _, val = parse_snapchat_input(raw_input)
        prof = await asyncio.to_thread(snap_service.get_profile, val)
        uname = prof.username
        if not prof.highlights:
            await wait_m.edit_text(
                f"ℹ️ <b>@{html.escape(uname)}</b> ke profile par koi Public Highlight nahi hai.",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:snap"),
            )
            return

        total = 0
        hl_count = 0
        for hl_idx, hl in enumerate(prof.highlights):
            if total >= max_snaps:
                break
            remaining = max_snaps - total
            snaps = hl.snaps[:remaining]
            if not snaps:
                continue
            hl_count += 1
            try:
                await wait_m.edit_text(
                    f"📥 <b>@{html.escape(uname)}</b> — Highlight {hl_count}/{len(prof.highlights)}\n"
                    f"<i>{html.escape(hl.title)} ({len(snaps)} snaps)</i>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
            sent = await _send_media_items(
                chat_id=chat_id,
                context=context,
                items=snaps,
                caption_html=(
                    f"✨ <b>@{html.escape(uname)}</b> — {html.escape(hl.title)} "
                    f"({hl_count}/{len(prof.highlights)})"
                ),
                reply_markup=with_nav(
                    [[InlineKeyboardButton("✨ All Highlights", callback_data=f"sc_hl:{uname[:28]}")]],
                    back_cb="nav:app:snap",
                ),
                file_prefix=f"snap_{uname}_all{hl_idx}",
                back_cb="nav:app:snap",
            )
            total += max(1, sent)
            BOT_STATE["stories_sent"] += max(1, sent)
            admin_store.bump_metric("stories_sent", max(1, sent))

        await _safe_delete(wait_m)
        note = (
            f"📥 <b>All Highlights sent!</b>\n"
            f"✨ Highlights: <b>{hl_count}</b>  •  🖼 Snaps: <b>{total}</b>"
        )
        if total >= max_snaps:
            note += f"\n<i>(Limit: {max_snaps} snaps per request — baaki ke liye alag se tap karein)</i>"
        await context.bot.send_message(
            chat_id=chat_id,
            text=note,
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(
                [[InlineKeyboardButton("✨ Highlights List", callback_data=f"sc_hl:{uname[:28]}")]],
                back_cb="nav:app:snap",
            ),
        )
        await _record_and_notify_admin(
            update, context, "snap", "All Highlights", f"@{uname}", f"✅ {hl_count} HL / {total} snaps"
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        try:
            await wait_m.edit_text(
                f"⚠️ <b>Snapchat Highlights Error:</b> {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:snap"),
            )
        except Exception:
            pass
        await _record_and_notify_admin(update, context, "snap", "All Highlights", raw_input, f"⚠️ {exc}")


@safe_handler
async def snapchat_action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    chat_id = query.message.chat_id
    data = query.data

    if data.startswith("sc_hd:"):
        uname = data.split(":", 1)[1]
        await _safe_answer(query, "📥 Original HD Pics bhej rahe hain...")
        prof = await asyncio.to_thread(snap_service.get_profile, uname)
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
        f_buf = io.BytesIO(prof.avatar_bytes)
        f_buf.name = f"{prof.username}_snap_front_hd.{_img_ext(prof.avatar_bytes)}"
        await context.bot.send_document(
            chat_id=chat_id,
            document=f_buf,
            filename=f_buf.name,
            caption=f"📂 <b>@{html.escape(prof.username)}</b> — Original HD Front Profile Pic",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:snap") if not prof.background_bytes else None,
        )
        if prof.background_bytes:
            b_buf = io.BytesIO(prof.background_bytes)
            b_buf.name = f"{prof.username}_snap_background_hd.{_img_ext(prof.background_bytes)}"
            await context.bot.send_document(
                chat_id=chat_id,
                document=b_buf,
                filename=b_buf.name,
                caption=f"📂 <b>@{html.escape(prof.username)}</b> — Original HD Background Cover Pic",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:snap"),
            )
        await _record_and_notify_admin(update, context, "snap", "Original HD Files", f"@{prof.username}", "✅ Sent HD Files")
        return

    if data.startswith("sc_qr:"):
        uname = data.split(":", 1)[1]
        await _safe_answer(query, "🟨 Snapcode QR...")
        await _handle_snap_qr(chat_id, update, context, uname)
        return

    if data.startswith("sc_st:"):
        parts = data.split(":")
        uname = parts[1]
        offset = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        await _safe_answer(query, f"👻 @{uname} Stories...")
        await _handle_snap_stories(chat_id, update, context, uname, offset=offset)
        return

    if data.startswith("sc_hl:"):
        uname = data.split(":", 1)[1]
        await _safe_answer(query, f"✨ @{uname} Highlights...")
        await _handle_snap_highlights(chat_id, update, context, uname)
        return

    if data.startswith("sc_hli:"):
        parts = data.split(":")
        uname = parts[1]
        hl_idx = int(parts[2])
        offset = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        await _safe_answer(query, "✨ Downloading Highlight...")
        prof = await asyncio.to_thread(snap_service.get_profile, uname)
        if hl_idx >= len(prof.highlights):
            return
        hl = prof.highlights[hl_idx]
        chunk = hl.snaps[offset : offset + 10]
        next_off = offset + 10
        rows = []
        if next_off < len(hl.snaps):
            cb_more = f"sc_hli:{uname[:26]}:{hl_idx}:{next_off}"
            if len(cb_more.encode("utf-8")) <= 64:
                rows.append([InlineKeyboardButton(f"⬇️ Next Snaps ({next_off + 1}–{min(next_off + 10, len(hl.snaps))})", callback_data=cb_more)])
        wait_m = await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏳ Highlight <b>{html.escape(hl.title)}</b> download ho rahi hai...",
            parse_mode=ParseMode.HTML,
        )
        sent = await _send_media_items(
            chat_id=chat_id,
            context=context,
            items=chunk,
            caption_html=f"✨ <b>@{html.escape(uname)}</b> — {html.escape(hl.title)} ({offset + 1}–{offset + len(chunk)} of {len(hl.snaps)})",
            reply_markup=with_nav(rows, back_cb=f"sc_hl:{uname[:28]}"),
            file_prefix=f"snap_{uname}_hl{hl_idx}",
            back_cb=f"sc_hl:{uname[:28]}",
        )
        await _safe_delete(wait_m)
        BOT_STATE["stories_sent"] += max(1, sent)
        admin_store.bump_metric("stories_sent", max(1, sent))
        await _record_and_notify_admin(update, context, "snap", f"Highlight ({hl.title})", f"@{uname}", f"✅ Sent {len(chunk)} snaps")
        return

    if data.startswith("sc_hlall:"):
        uname = data.split(":", 1)[1]
        await _safe_answer(query, "📥 Saari Highlights download ho rahi hain...")
        await _handle_snap_highlights_all(chat_id, update, context, uname)
        return

    if data.startswith("sc_sp:"):
        parts = data.split(":")
        uname = parts[1]
        offset = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        await _safe_answer(query, f"🔥 @{uname} Spotlights...")
        await _handle_snap_spotlight(chat_id, update, context, uname, offset=offset)
        return


# ===========================================================================
# 3. TELEGRAM HANDLERS (Profile/Channel HD DP, Channel Posts, Stories & HL)
# ===========================================================================

async def _send_tg_downloaded_stories(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    username: str,
    stories_list: list,
    label: str,
) -> int:
    kb = with_nav([], back_cb="nav:app:tg")
    if len(stories_list) == 1:
        st = stories_list[0]
        buf = io.BytesIO(st.data)
        cap = f"✈️ <b>@{html.escape(username)}</b> — {label}"
        if st.caption:
            cap += f"\n\n📝 {html.escape(st.caption[:500])}"
        if st.is_video:
            buf.name = f"tg_{username}_story.mp4"
            await context.bot.send_video(
                chat_id=chat_id, video=buf, caption=cap[:1020], parse_mode=ParseMode.HTML, supports_streaming=True, reply_markup=kb
            )
        else:
            buf.name = f"tg_{username}_story.jpg"
            await context.bot.send_photo(
                chat_id=chat_id, photo=buf, caption=cap[:1020], parse_mode=ParseMode.HTML, reply_markup=kb
            )
        return 1

    group = []
    for idx, st in enumerate(stories_list[:10]):
        buf = io.BytesIO(st.data)
        cap = f"✈️ <b>@{html.escape(username)}</b> — {label} ({len(stories_list)} items)" if idx == 0 else None
        pmode = ParseMode.HTML if cap else None
        if st.is_video:
            buf.name = f"tg_{username}_{idx + 1}.mp4"
            group.append(InputMediaVideo(media=buf, caption=cap, parse_mode=pmode, supports_streaming=True))
        else:
            buf.name = f"tg_{username}_{idx + 1}.jpg"
            group.append(InputMediaPhoto(media=buf, caption=cap, parse_mode=pmode))
    if group:
        await context.bot.send_media_group(chat_id=chat_id, media=group)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"✅ <b>{len(group)}</b> Telegram {label} bheje gaye!",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
    return len(group)


async def _handle_tg_profile(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str
) -> None:
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="✈️ <b>Telegram Profile / Channel data fetch ho raha hai...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        kind, val1, val2 = classify_telegram_input(raw_input)
        if kind == "tg_post":
            await _safe_delete(status_msg)
            await _handle_tg_post(chat_id, update, context, f"https://t.me/{val1}/{val2}")
            return
        if kind == "tg_story":
            await _safe_delete(status_msg)
            await _handle_tg_stories(chat_id, update, context, raw_input, is_pinned=False)
            return

        prof = await asyncio.to_thread(tg_service.get_public_profile, val1)
        badge = " ☑️ Verified" if prof.is_verified else ""
        lines = [f"✈️ <b>{html.escape(prof.title)}</b> (<code>@{html.escape(prof.username)}</code>){badge}"]
        if prof.extra_stats:
            lines.append(f"👥 {html.escape(prof.extra_stats)}")
        if prof.bio:
            lines.append(f"\n📝 <b>Bio:</b>\n{html.escape(prof.bio[:380])}")

        u = prof.username[:28]
        rows: List[List[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton("⭕ Active Stories", callback_data=f"tg_st:{u}"),
                InlineKeyboardButton("📌 Pinned Highlights", callback_data=f"tg_pin:{u}"),
            ]
        ]
        if prof.is_channel_or_group:
            rows.append(
                [
                    InlineKeyboardButton("📢 Latest Posts", callback_data=f"tg_posts:{u}"),
                    InlineKeyboardButton("📊 Channel Stats", callback_data=f"tg_stats:{u}"),
                ]
            )
            rows.append(
                [
                    InlineKeyboardButton("📥 Bulk Media", callback_data=f"tg_bulk:{u}:5"),
                    InlineKeyboardButton("🔎 Search Posts", callback_data=f"tg_sea:{u}"),
                ]
            )
        rows.append([InlineKeyboardButton("🔗 Open in Telegram", url=f"https://t.me/{prof.username}")])
        kb = with_nav(rows, back_cb="nav:app:tg")

        if prof.avatar_bytes:
            buf = io.BytesIO(prof.avatar_bytes)
            buf.name = f"{prof.username}_tg_dp.jpg"
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=buf,
                caption="\n".join(lines)[:1020],
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            BOT_STATE["pics_sent"] += 1
            admin_store.bump_metric("pics_sent", 1)
        else:
            lines.append("\n<i>(No public profile photo set)</i>")
            await context.bot.send_message(
                chat_id=chat_id, text="\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=kb
            )
        await _safe_delete(status_msg)
        await _record_and_notify_admin(update, context, "tg", "Profile + HD DP", f"@{prof.username}", "✅ Sent TG Profile")
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Telegram Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        await _record_and_notify_admin(update, context, "tg", "Profile + HD DP", raw_input, f"⚠️ {exc}")


async def _handle_tg_post(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str
) -> None:
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="📢 <b>Telegram Channel media load ho rahi hai...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        kind, val1, val2 = classify_telegram_input(raw_input)
        if kind != "tg_post":
            # User sent a channel username instead of a specific post link -> show recent posts picker!
            posts = await asyncio.to_thread(tg_service.get_recent_channel_posts, val1, 8)
            if not posts:
                await status_msg.edit_text(
                    f"ℹ️ <b>@{html.escape(val1)}</b> par koi recent public photo/video post nahi mili.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=with_nav([], back_cb="nav:app:tg"),
                )
                await _record_and_notify_admin(update, context, "tg", "Channel Posts", f"@{val1}", "ℹ️ 0 media posts")
                return
            rows = [
                [InlineKeyboardButton(f"{p['icon']} #{p['post_id']} — {p['snippet'][:28]}", callback_data=f"tg_dl:{val1[:24]}:{p['post_id']}")]
                for p in posts
                if len(f"tg_dl:{val1[:24]}:{p['post_id']}".encode("utf-8")) <= 64
            ]
            await status_msg.edit_text(
                f"📢 <b>@{html.escape(val1)} — Recent Media Posts</b>\nTap karke HD Photo/Video download karein:",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav(rows, back_cb="nav:app:tg"),
            )
            await _record_and_notify_admin(update, context, "tg", "Channel Posts List", f"@{val1}", f"✅ Listed {len(posts)} posts")
            return

        post = await asyncio.to_thread(tg_service.download_channel_post, val1, val2)
        cap = f"✈️ <b>@{html.escape(post.channel)}</b> — Post #{html.escape(post.post_id)}"
        if post.views:
            cap += f"  •  👁 {html.escape(post.views)}"
        if post.caption:
            cap += f"\n\n📝 {html.escape(post.caption[:500])}"
        sent = await _send_media_items(
            chat_id=chat_id,
            context=context,
            items=post.items[:10],
            caption_html=cap,
            reply_markup=with_nav(
                [[InlineKeyboardButton(f"📢 More from @{post.channel[:20]}", callback_data=f"tg_posts:{post.channel[:28]}")]],
                back_cb="nav:app:tg",
            ),
            file_prefix=f"tg_{post.channel}_{post.post_id}",
            back_cb="nav:app:tg",
        )
        await _safe_delete(status_msg)
        BOT_STATE["posts_sent"] += max(1, sent)
        admin_store.bump_metric("posts_sent", max(1, sent))
        await _record_and_notify_admin(update, context, "tg", "Channel Post", f"{val1}/{val2}", f"✅ Sent {sent} item(s)")
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Telegram Post Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        await _record_and_notify_admin(update, context, "tg", "Channel Post", raw_input, f"⚠️ {exc}")


async def _handle_tg_stories(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str, is_pinned: bool = False
) -> None:
    BOT_STATE["messages_handled"] += 1
    try:
        kind, val1, val2 = classify_telegram_input(raw_input)
    except Exception as exc:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        return

    uname = val1
    specific_sid = int(val2) if (kind == "tg_story" and str(val2).isdigit()) else None
    action_lbl = "Pinned Highlights" if is_pinned else "Active Stories"

    if not tg_service.has_story_mtproto:
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"ℹ️ <b>@{html.escape(uname)} — Telegram {action_lbl}</b>\n\n"
                "Telegram Bot API bots ko Stories dekhne ki permission nahi deta — "
                "niche button dabakar 1 minute mein <b>MTProto Story Engine</b> connect karein, phir sabhi Telegram Stories &amp; Highlights 1-tap mein download hongi!"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(
                [[InlineKeyboardButton("🔑 Unlock Telegram Stories", callback_data="tg_setup")]],
                back_cb="nav:app:tg",
            ),
        )
        await _record_and_notify_admin(update, context, "tg", action_lbl, f"@{uname}", "ℹ️ Needs MTProto Unlock")
        return

    wait_m = await context.bot.send_message(
        chat_id=chat_id,
        text=f"⏳ <b>@{html.escape(uname)}</b> ki Telegram {action_lbl} download ho rahi hain...",
        parse_mode=ParseMode.HTML,
    )
    try:
        st_list = await tg_service.fetch_stories_mtproto(uname, story_id=specific_sid, pinned=is_pinned, limit=10)
        if not st_list:
            await wait_m.edit_text(
                f"ℹ️ <b>@{html.escape(uname)}</b> par abhi koi {action_lbl} nahi mili.",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:tg"),
            )
            await _record_and_notify_admin(update, context, "tg", action_lbl, f"@{uname}", f"ℹ️ 0 {action_lbl}")
            return
        sent = await _send_tg_downloaded_stories(chat_id, context, uname, st_list, action_lbl)
        await _safe_delete(wait_m)
        BOT_STATE["stories_sent"] += max(1, sent)
        admin_store.bump_metric("stories_sent", max(1, sent))
        await _record_and_notify_admin(update, context, "tg", action_lbl, f"@{uname}", f"✅ Sent {sent} stories")
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await wait_m.edit_text(
            f"⚠️ <b>Telegram Story Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        await _record_and_notify_admin(update, context, "tg", action_lbl, f"@{uname}", f"⚠️ {exc}")


def _split_tg_channel_query(raw_text: str) -> Tuple[str, str]:
    """`@telegram stickers` -> ('telegram', 'stickers') ; `telegram` -> ('telegram', '')."""
    text = (raw_text or "").strip()
    if text.startswith("/"):
        parts = text.split(maxsplit=1)
        text = parts[1].strip() if len(parts) > 1 else ""
    tokens = text.split()
    if not tokens:
        raise TelegramFetchError("Channel username ya post link bhejein!")
    first = tokens[0]
    # link ho to usme se username nikaal lo
    if "t.me/" in first or "telegram.me/" in first:
        kind, val, _ = classify_telegram_input(first)
        first = val
    rest = " ".join(tokens[1:]).strip()
    return first.lstrip("@").lower(), rest


async def _handle_tg_channel_info(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str
) -> None:
    """📊 Public channel ke saare stats: subscribers, photos, videos, files, links + bio + HD DP."""
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="📊 <b>Channel stats fetch ho rahe hain...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        channel, _ = _split_tg_channel_query(raw_input)
        info = await asyncio.to_thread(tg_service.get_channel_info, channel)
        lines = [
            f"📊 <b>{html.escape(info.title)}</b> (<code>@{html.escape(info.username)}</code>)"
            + (" ☑️ Verified" if info.is_verified else ""),
        ]
        if info.subscriber_text:
            lines.append(f"👥 <b>{html.escape(info.subscriber_text)}</b>")
        labels = {
            "subscribers": "👥 Subscribers",
            "members": "👥 Members",
            "online": "🟢 Online",
            "photos": "🖼 Photos",
            "videos": "🎬 Videos",
            "files": "📄 Files",
            "links": "🔗 Links",
        }
        stats = [
            f"{labels.get(k, k.title())}: <b>{html.escape(v)}</b>"
            for k, v in info.counts.items()
            if not (k in ("subscribers", "members") and info.subscriber_text)
        ]
        if stats:
            lines.append("  •  ".join(stats))
        if info.description:
            lines.append(f"\n📝 {html.escape(info.description[:400])}")
        if info.preview_text:
            lines.append(f"\n<i>{html.escape(info.preview_text[:120])}</i>")

        u = info.username[:26]
        rows = [
            [
                InlineKeyboardButton("📢 Recent Posts", callback_data=f"tg_posts:{u}"),
                InlineKeyboardButton("📥 Bulk Media", callback_data=f"tg_bulk:{u}:5"),
            ],
            [InlineKeyboardButton("🔎 Search Posts (keyword bhejein)", callback_data=f"tg_sea:{u}")],
            [InlineKeyboardButton("🔗 Open Channel", url=info.url)],
        ]
        kb = with_nav(rows, back_cb="nav:app:tg")
        if info.avatar_bytes:
            buf = io.BytesIO(info.avatar_bytes)
            buf.name = f"{info.username}_tg_channel.jpg"
            await context.bot.send_photo(
                chat_id=chat_id, photo=buf, caption="\n".join(lines)[:1020],
                parse_mode=ParseMode.HTML, reply_markup=kb,
            )
            BOT_STATE["pics_sent"] += 1
            admin_store.bump_metric("pics_sent", 1)
            await _safe_delete(status_msg)
        else:
            await status_msg.edit_text(
                "\n".join(lines)[:3500], parse_mode=ParseMode.HTML, reply_markup=kb
            )
        await _record_and_notify_admin(
            update, context, "tg", "Channel Stats", f"@{channel}", "✅ Sent stats"
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Telegram Channel Stats Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        await _record_and_notify_admin(update, context, "tg", "Channel Stats", raw_input, f"⚠️ {exc}")


async def _handle_tg_search(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str
) -> None:
    """🔎 Public channel ke andar keyword se post search (`t.me/s/<ch>?q=`)."""
    BOT_STATE["messages_handled"] += 1
    try:
        channel, query = _split_tg_channel_query(raw_input)
    except Exception as exc:
        await context.bot.send_message(
            chat_id=chat_id, text=f"⚠️ {html.escape(str(exc))}", parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        return

    if not query:
        # sirf channel diya -> uske recent posts dikha do (search ke liye hint ke saath)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"🔎 <b>@{html.escape(channel)}</b> ke andar search karne ke liye "
                "<b>keyword</b> bhi bhejein.\n"
                f"<i>Example:</i> <code>{html.escape(channel)} stickers</code>\n\n"
                "Tab tak ye rahe recent posts:"
            ),
            parse_mode=ParseMode.HTML,
        )
        await _handle_tg_post(chat_id, update, context, channel)
        return

    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"🔎 <b>@{html.escape(channel)}</b> me <b>{html.escape(query)}</b> search ho raha hai...",
        parse_mode=ParseMode.HTML,
    )
    try:
        title, posts = await asyncio.to_thread(
            tg_service.search_channel_posts, channel, query, 10
        )
        rows: List[List[InlineKeyboardButton]] = []
        lines = [
            f"🔎 <b>{html.escape(title)}</b> me <b>{html.escape(query)}</b> — {len(posts)} results",
            "",
        ]
        for idx, p in enumerate(posts, start=1):
            meta = " • ".join(x for x in (p.date_text, f"👁 {p.views}" if p.views else "") if x)
            lines.append(
                f"{idx}. {p.icon} <b>{html.escape(p.snippet[:70])}</b>"
                + (f"\n     <i>{html.escape(meta)}</i>" if meta else "")
            )
            cb = f"tg_dl:{channel[:24]}:{p.post_id}"
            if len(cb.encode("utf-8")) <= 64:
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"{p.icon} #{p.post_id} — {p.snippet[:30]}", callback_data=cb
                        )
                    ]
                )
        await status_msg.edit_text(
            "\n".join(lines)[:3500],
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(rows, back_cb="nav:app:tg"),
            disable_web_page_preview=True,
        )
        await _record_and_notify_admin(
            update, context, "tg", "Post Search", f"@{channel} · {query}", f"✅ {len(posts)} results"
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Telegram Search Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        await _record_and_notify_admin(update, context, "tg", "Post Search", raw_input, f"⚠️ {exc}")


async def _handle_tg_bulk(
    chat_id: int,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_input: str,
    default_limit: int = 5,
) -> None:
    """📥 Bulk: channel ke last N media posts ka saara photo/video ek saath."""
    BOT_STATE["messages_handled"] += 1
    try:
        channel, rest = _split_tg_channel_query(raw_input)
    except Exception as exc:
        await context.bot.send_message(
            chat_id=chat_id, text=f"⚠️ {html.escape(str(exc))}", parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        return

    limit = default_limit
    num_m = re.search(r"\b(\d{1,2})\b", rest or "")
    if num_m:
        limit = max(1, min(int(num_m.group(1)), 10))

    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"📥 <b>@{html.escape(channel)}</b> ke last <b>{limit}</b> posts ka media aa raha hai...",
        parse_mode=ParseMode.HTML,
    )
    try:
        bulk = await asyncio.to_thread(tg_service.download_channel_posts, channel, limit, )
        items = bulk.items[:20]
        sent = await _send_media_items(
            chat_id=chat_id,
            context=context,
            items=items,
            caption_html=(
                f"📥 <b>@{html.escape(channel)}</b> — Bulk Media\n"
                f"📢 Posts: <b>{bulk.posts_with_media}/{bulk.posts_checked}</b>  •  "
                f"🖼 Media: <b>{len(bulk.items)}</b>"
                + ("\n<i>(first 20 media bheje gaye)</i>" if len(bulk.items) > 20 else "")
            ),
            reply_markup=with_nav(
                [[InlineKeyboardButton("📊 Channel Stats", callback_data=f"tg_stats:{channel[:24]}")]],
                back_cb="nav:app:tg",
            ),
            file_prefix=f"tg_bulk_{channel}",
            back_cb="nav:app:tg",
        )
        await _safe_delete(status_msg)
        BOT_STATE["posts_sent"] += max(1, sent)
        admin_store.bump_metric("posts_sent", max(1, sent))
        await _record_and_notify_admin(
            update, context, "tg", "Bulk Download", f"@{channel}",
            f"✅ {sent} media / {bulk.posts_with_media} posts",
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>Telegram Bulk Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        await _record_and_notify_admin(update, context, "tg", "Bulk Download", raw_input, f"⚠️ {exc}")


@safe_handler
async def telegram_action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    chat_id = query.message.chat_id
    data = query.data

    if data == "tg_setup":
        await _safe_answer(query, "🔑 Telegram Story Unlock Setup")
        await _start_tg_mtproto_wizard(chat_id, context)
        return

    if data.startswith("tg_posts:"):
        ch = data.split(":", 1)[1]
        await _safe_answer(query, f"📢 @{ch} Posts...")
        await _handle_tg_post(chat_id, update, context, ch)
        return

    if data.startswith("tg_stats:"):
        ch = data.split(":", 1)[1]
        await _safe_answer(query, f"📊 @{ch} Stats...")
        await _handle_tg_channel_info(chat_id, update, context, ch)
        return

    if data.startswith("tg_bulk:"):
        parts = data.split(":")
        ch = parts[1]
        limit = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 5
        await _safe_answer(query, "📥 Bulk media download...")
        await _handle_tg_bulk(chat_id, update, context, f"{ch} {limit}", default_limit=limit)
        return

    if data.startswith("tg_sea:"):
        ch = data.split(":", 1)[1]
        await _safe_answer(query, "🔎 Keyword bhejein...")
        if context.user_data is not None:
            context.user_data["active_app"] = "tg"
            context.user_data["active_action"] = "search"
            context.user_data["pending_plain_query"] = None
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"🔎 <b>@{html.escape(ch)}</b> me search karne ke liye <b>keyword</b> bhejein:\n"
                f"<i>Example:</i> <code>{html.escape(ch)} stickers</code>"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(
                [[InlineKeyboardButton("📊 Channel Stats", callback_data=f"tg_stats:{ch[:24]}")]],
                back_cb="nav:app:tg",
            ),
        )
        return

    if data == "tg_logout":
        await _safe_answer(query, "🚪 MTProto logout...")
        removed = await tg_service.logout_mtproto()
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "🚪 <b>Tg MTProto logout ho gaya.</b>\n"
                + ("Session files delete: ✅" if removed else "Session files delete: —")
                + "\n<i>Zero-login features (DP, posts, search, bulk) waise hi chalte rahenge.</i>"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        return

    if data.startswith("tg_dl:"):
        _, ch, pid = data.split(":", 2)
        await _safe_answer(query, "⏳ Downloading Post...")
        await _handle_tg_post(chat_id, update, context, f"https://t.me/{ch}/{pid}")
        return

    if data.startswith("tg_st:") or data.startswith("tg_pin:"):
        uname = data.split(":", 1)[1]
        is_pin = data.startswith("tg_pin:")
        await _safe_answer(query, "✈️ Checking Telegram Stories...")
        await _handle_tg_stories(chat_id, update, context, uname, is_pinned=is_pin)
        return


# ===========================================================================
# 4. YOUTUBE HANDLERS (Video/Shorts MP4, Channel HD DP + Info, Latest Videos)
# ===========================================================================

def _build_yt_video_caption(info: YouTubeVideoInfo) -> str:
    badge = "🔴 <b>LIVE</b>" if info.is_live else ("🔹 <b>Shorts</b>" if info.is_shorts else "🎬 <b>Video</b>")
    parts = [f"⏱ <b>{info.duration_text or '—'}</b>", f"👁 <b>{_fmt_num(info.view_count)}</b>"]
    if info.like_count:
        parts.append(f"❤️ <b>{_fmt_num(info.like_count)}</b>")
    lines = [
        f"{badge}  •  " + "  •  ".join(parts),
        f"<b>{html.escape(info.title[:140])}</b>",
        "",
        f"📺 <b>{html.escape(info.author or '—')}</b>"
        + (f"  (<code>{html.escape(info.channel_handle)}</code>)" if info.channel_handle else ""),
    ]
    if info.upload_date:
        lines.append(f"📅 {html.escape(info.upload_date)}")
    if info.description:
        lines.append(f"\n📝 {html.escape(info.description[:220])}")
    return "\n".join(lines)[:1020]


def _build_yt_video_keyboard(info: YouTubeVideoInfo) -> InlineKeyboardMarkup:
    available = [q.rstrip("p") for q in info.quality_labels if q.endswith("p")]
    qualities = [q for q in ("360", "720", "1080") if q in available]
    if not qualities:
        # Chhoti quality wali videos -> jo really available hai wahi dikhao
        real = [q for q in available if q.rstrip("p").isdigit()]
        real.sort(key=lambda q: int(q.rstrip("p")), reverse=True)
        qualities = [q.rstrip("p") for q in real[:3]] or ["360", "720", "1080"]
    rows: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton(f"⬇️ {q}p", callback_data=f"yt_dl:{info.video_id}:{q}") for q in qualities],
        [
            InlineKeyboardButton("⭐ Best Quality", callback_data=f"yt_dl:{info.video_id}:best"),
            InlineKeyboardButton("🎵 MP3 Audio", callback_data=f"yt_dl:{info.video_id}:audio"),
        ],
        [
            InlineKeyboardButton("🖼️ HD Thumbnail", callback_data=f"yt_thumb:{info.video_id}"),
            InlineKeyboardButton("🔗 Open in YouTube", url=info.url),
        ],
    ]
    return with_nav(rows, back_cb="nav:app:yt")


def _build_yt_channel_caption(ch: ChannelInfo) -> str:
    badge = " ⭐ Verified" if ch.is_verified else ""
    lines = [
        f"📺 <b>{html.escape(ch.title)}</b>"
        + (f" (<code>{html.escape(ch.handle)}</code>)" if ch.handle else "") + badge,
        "",
        f"👥 <b>Subscribers:</b> {html.escape(ch.subscriber_text or '—')}",
    ]
    stats = []
    if ch.video_count:
        stats.append(f"🎬 <b>Videos:</b> {_fmt_num(ch.video_count)}")
    if ch.view_count:
        stats.append(f"👁 <b>Views:</b> {_fmt_num(ch.view_count)}")
    if stats:
        lines.append("  •  ".join(stats))
    if ch.country:
        lines.append(f"📍 {html.escape(ch.country)}")
    if ch.joined_date:
        lines.append(f"🗓 {html.escape(ch.joined_date)}")
    if ch.playlists:
        top = ", ".join(f"{p.title[:22]} ({p.count_text})" for p in ch.playlists[:3])
        lines.append(f"📂 <b>Playlists:</b> {len(ch.playlists)}  <i>({html.escape(top)})</i>")
    if ch.description:
        lines.append(f"\n📝 {html.escape(ch.description[:240])}")
    return "\n".join(lines)[:1020]


def _build_yt_channel_keyboard(ch: ChannelInfo) -> InlineKeyboardMarkup:
    slug = (ch.handle or ch.channel_id)[:30]
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("🗂 Latest Videos", callback_data=f"yt_list:{slug}:videos"),
            InlineKeyboardButton("🔹 Shorts", callback_data=f"yt_list:{slug}:shorts"),
        ],
        [
            InlineKeyboardButton(
                f"📂 Playlists ({ch.playlist_count or len(ch.playlists) or 0})",
                callback_data=f"yt_pls:{slug}",
            ),
            InlineKeyboardButton("📂 HD Avatar", callback_data=f"yt_av:{slug}"),
        ],
        [InlineKeyboardButton("🔗 Open Channel", url=ch.url)],
    ]
    return with_nav(rows, back_cb="nav:app:yt")


async def _handle_yt_video(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str
) -> None:
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="🎬 <b>YouTube video ki details fetch ho rahi hain...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        kind, val = parse_youtube_input(raw_input)
        if kind == "channel":
            await _safe_delete(status_msg)
            await _handle_yt_channel(chat_id, update, context, raw_input)
            return
        if kind == "playlist":
            await _safe_delete(status_msg)
            await _handle_yt_list(chat_id, update, context, raw_input, "playlist")
            return

        info: YouTubeVideoInfo = await asyncio.to_thread(yt_service.get_video, val)
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
        caption = _build_yt_video_caption(info)
        keyboard = _build_yt_video_keyboard(info)

        if info.thumbnail_bytes:
            thumb = io.BytesIO(info.thumbnail_bytes)
            thumb.name = f"{info.video_id}_yt_thumb.jpg"
            await context.bot.send_photo(
                chat_id=chat_id, photo=thumb, caption=caption,
                parse_mode=ParseMode.HTML, reply_markup=keyboard,
            )
            BOT_STATE["pics_sent"] += 1
            admin_store.bump_metric("pics_sent", 1)
            await _safe_delete(status_msg)
        else:
            await status_msg.edit_text(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        await _record_and_notify_admin(update, context, "yt", "Video Info", info.video_id, "✅ Sent video card")
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>YouTube Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:yt"),
        )
        await _record_and_notify_admin(update, context, "yt", "Video Info", raw_input, f"⚠️ {exc}")


async def _handle_yt_channel(
    chat_id: int, update: Update, context: ContextTypes.DEFAULT_TYPE, raw_input: str
) -> None:
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="📺 <b>YouTube channel ki info + HD avatar fetch ho rahi hai...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        _, val = parse_youtube_input(raw_input)
        ch: ChannelInfo = await asyncio.to_thread(yt_service.get_channel, val)
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
        caption = _build_yt_channel_caption(ch)
        keyboard = _build_yt_channel_keyboard(ch)

        if ch.avatar_bytes:
            buf = io.BytesIO(ch.avatar_bytes)
            buf.name = f"{ch.channel_id or 'yt_channel'}_avatar.{_img_ext(ch.avatar_bytes)}"
            await context.bot.send_photo(
                chat_id=chat_id, photo=buf, caption=caption,
                parse_mode=ParseMode.HTML, reply_markup=keyboard,
            )
            BOT_STATE["pics_sent"] += 1
            admin_store.bump_metric("pics_sent", 1)
            await _safe_delete(status_msg)
        else:
            await status_msg.edit_text(caption, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        await _record_and_notify_admin(
            update, context, "yt", "Channel + HD DP", ch.handle or ch.channel_id, "✅ Sent channel card"
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>YouTube Channel Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:yt"),
        )
        await _record_and_notify_admin(update, context, "yt", "Channel + HD DP", raw_input, f"⚠️ {exc}")


async def _handle_yt_playlists(
    chat_id: int,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_input: str,
    limit: int = 12,
) -> None:
    """Channel ki saari playlists — naam + kitne videos hain."""
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="📂 <b>Playlists fetch ho rahi hain...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        _, val = parse_youtube_input(raw_input)
        playlists: List[PlaylistSummary] = await asyncio.to_thread(
            yt_service.get_channel_playlists, val, limit
        )
        lines = [f"📂 <b>{html.escape(val)}</b> — {len(playlists)} playlists", ""]
        rows: List[List[InlineKeyboardButton]] = []
        for idx, pl in enumerate(playlists, start=1):
            lines.append(
                f"{idx}. <b>{html.escape(pl.title[:60])}</b>\n     📦 {html.escape(pl.count_text)}"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{'🎙' if pl.is_podcast else '📂'} {idx}. {pl.title[:30]} ({pl.count_text})",
                        callback_data=f"yt_pl:{pl.playlist_id}",
                    )
                ]
            )
        rows.append(
            [InlineKeyboardButton("🗂 Latest Videos", callback_data=f"yt_list:{val[:30]}:videos")]
        )
        await status_msg.edit_text(
            "\n".join(lines)[:3500],
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(rows, back_cb=f"yt_list:{val[:30]}:videos"),
            disable_web_page_preview=True,
        )
        await _record_and_notify_admin(
            update, context, "yt", "Channel Playlists", raw_input, f"✅ {len(playlists)} playlists"
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>YouTube Playlists Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:yt"),
        )
        await _record_and_notify_admin(update, context, "yt", "Channel Playlists", raw_input, f"⚠️ {exc}")


async def _handle_yt_playlist(
    chat_id: int,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    playlist_id: str,
    limit: int = 10,
) -> None:
    """Ek playlist ka card: title, author, poora video count + videos ki list."""
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="📃 <b>Playlist load ho rahi hai...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        playlist_url = f"https://www.youtube.com/playlist?list={playlist_id}"
        pl: PlaylistInfo = await asyncio.to_thread(yt_service.get_playlist, playlist_url, limit)
        head = [f"📃 <b>{html.escape(pl.title or 'Playlist')}</b>"]
        meta = " • ".join(
            p for p in (
                (f"by {pl.author}" if pl.author else ""),
                (f"📦 {pl.video_count} videos" if pl.video_count else ""),
            ) if p
        )
        if meta:
            head.append(f"<i>{html.escape(meta)}</i>")
        head.append("")
        rows: List[List[InlineKeyboardButton]] = []
        for idx, item in enumerate(pl.videos, start=1):
            head.append(
                f"{idx}. <b>{html.escape(item.title[:70])}</b>"
                + (f"\n     <i>{html.escape(item.duration_text)}</i>" if item.duration_text else "")
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        f"▶️ {idx}. {item.title[:38]}",
                        callback_data=f"yt_v:{item.video_id}",
                    )
                ]
            )
        rows.append([InlineKeyboardButton("🔗 Open Playlist", url=playlist_url)])
        await status_msg.edit_text(
            "\n".join(head)[:3500],
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(rows, back_cb="nav:app:yt"),
            disable_web_page_preview=True,
        )
        await _record_and_notify_admin(
            update, context, "yt", "Playlist", playlist_id,
            f"✅ {len(pl.videos)}/{pl.video_count or len(pl.videos)} videos",
        )
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>YouTube Playlist Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:yt"),
        )
        await _record_and_notify_admin(update, context, "yt", "Playlist", playlist_id, f"⚠️ {exc}")


async def _handle_yt_list(
    chat_id: int,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_input: str,
    tab: str = "videos",
    limit: int = 10,
) -> None:
    """Channel ke latest videos/shorts ya playlist ki tappable list."""
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="🗂 <b>YouTube list fetch ho rahi hai...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        kind, val = parse_youtube_input(raw_input)
        if kind == "playlist":
            pl = await asyncio.to_thread(yt_service.get_playlist, val, limit)
            items: List[VideoSummary] = pl.videos
            meta_line = " • ".join(
                p for p in (
                    (f"by {pl.author}" if pl.author else ""),
                    (f"📦 {pl.video_count} videos" if pl.video_count else ""),
                ) if p
            )
            title = f"📃 <b>{html.escape(pl.title or 'Playlist')}</b>"
            if meta_line:
                title += f"\n<i>{html.escape(meta_line)}</i>"
        else:
            items = await asyncio.to_thread(yt_service.get_channel_videos, val, limit, tab)
            title = f"{'🔹 Shorts' if tab == 'shorts' else '🗂 Latest Videos'} — <code>{html.escape(val)}</code>"

        if not items:
            await status_msg.edit_text(
                f"ℹ️ Koi {'short' if tab == 'shorts' else 'video'} nahi mila.",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:yt"),
            )
            return

        rows: List[List[InlineKeyboardButton]] = []
        lines = [title, ""]
        for idx, item in enumerate(items, start=1):
            meta = " • ".join(p for p in (item.duration_text, item.view_text, item.published_text) if p)
            lines.append(
                f"{idx}. <b>{html.escape(item.title[:70])}</b>"
                + (f"\n     <i>{html.escape(meta)}</i>" if meta else "")
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{'🔹' if item.is_short else '▶️'} {idx}. {item.title[:38]}",
                        callback_data=f"yt_v:{item.video_id}",
                    )
                ]
            )
        if kind != "playlist":
            rows.append(
                [
                    InlineKeyboardButton(
                        "🔹 Shorts" if tab != "shorts" else "🗂 Videos",
                        callback_data=f"yt_list:{val[:30]}:{'shorts' if tab != 'shorts' else 'videos'}",
                    )
                ]
            )
        await status_msg.edit_text(
            "\n".join(lines)[:3500],
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(rows, back_cb="nav:app:yt"),
            disable_web_page_preview=True,
        )
        await _record_and_notify_admin(update, context, "yt", f"List ({tab})", raw_input, f"✅ {len(items)} items")
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>YouTube List Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:yt"),
        )


async def _handle_yt_download(
    chat_id: int,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    video_id: str,
    quality: str = "720",
) -> None:
    """Video/audio download -> Telegram send (48MB limit ke saath smart fallback)."""
    BOT_STATE["messages_handled"] += 1
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"⬇️ <b>YouTube {quality.upper()} download ho raha hai...</b>\n"
        "<i>(Badi files me thoda time lag sakta hai)</i>",
        parse_mode=ParseMode.HTML,
    )
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
        result: DownloadResult = await asyncio.to_thread(
            yt_service.download_video_bytes, video_id, quality, 48 * 1024 * 1024
        )
        buf = io.BytesIO(result.data)
        buf.name = result.filename
        if result.is_audio:
            await context.bot.send_audio(
                chat_id=chat_id,
                audio=buf,
                filename=result.filename,
                title=result.title[:64],
                caption=f"🎵 <b>{html.escape(result.title[:120])}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:yt"),
            )
        else:
            await context.bot.send_video(
                chat_id=chat_id,
                video=buf,
                filename=result.filename,
                caption=(
                    f"🎬 <b>{html.escape(result.title[:120])}</b>\n"
                    f"📦 {result.size // 1024} KB • {html.escape(str(result.quality_label))}"
                ),
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
                reply_markup=with_nav([], back_cb="nav:app:yt"),
            )
        await _safe_delete(status_msg)
        BOT_STATE["videos_sent"] += 1
        admin_store.bump_metric("videos_sent", 1)
        await _record_and_notify_admin(update, context, "yt", "Video Download", video_id, f"✅ Sent {quality}")
    except VideoTooLargeError as exc:
        url = exc.direct_url or f"https://youtu.be/{video_id}"
        await status_msg.edit_text(
            "⚡ <b>Ye video 48MB se badi hai</b> (Telegram bot upload limit).\n"
            "Niche button se direct HD download karein:",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(
                [[InlineKeyboardButton("📥 Download Full HD", url=url)]], back_cb="nav:app:yt"
            ),
        )
        await _record_and_notify_admin(update, context, "yt", "Video Download", video_id, "⚠️ Oversize (>48MB)")
    except VideoBlockedError as exc:
        await status_msg.edit_text(
            f"🛑 <b>YouTube ne download block kiya (bot-check)</b>\n<i>{html.escape(str(exc)[:400])}</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav(
                [[InlineKeyboardButton("🔗 Open in YouTube", url=f"https://youtu.be/{video_id}")]],
                back_cb="nav:app:yt",
            ),
        )
        await _record_and_notify_admin(update, context, "yt", "Video Download", video_id, "🛑 Bot-check")
    except Exception as exc:
        admin_store.bump_metric("errors_caught", 1)
        await status_msg.edit_text(
            f"⚠️ <b>YouTube Download Error:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:yt"),
        )
        await _record_and_notify_admin(update, context, "yt", "Video Download", video_id, f"⚠️ {exc}")


async def yt_action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    chat_id = query.message.chat_id
    data = query.data

    if data.startswith("yt_dl:"):
        parts = data.split(":", 2)
        video_id = parts[1]
        quality = parts[2] if len(parts) > 2 else "720"
        await _safe_answer(query, f"⬇️ {quality.upper()} download...")
        await _handle_yt_download(chat_id, update, context, video_id, quality)
        return

    if data.startswith("yt_thumb:"):
        video_id = data.split(":", 1)[1]
        await _safe_answer(query, "🖼️ HD Thumbnail...")
        try:
            raw = await asyncio.to_thread(yt_service.get_thumbnail_bytes, video_id)
            buf = io.BytesIO(raw)
            buf.name = f"{video_id}_thumb.{_img_ext(raw)}"
            await context.bot.send_document(
                chat_id=chat_id,
                document=buf,
                filename=buf.name,
                caption=f"🖼️ <b>HD Thumbnail</b> — <code>{html.escape(video_id)}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:yt"),
            )
        except Exception as exc:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:yt"),
            )
        return

    if data.startswith("yt_v:"):
        video_id = data.split(":", 1)[1]
        await _safe_answer(query, "🎬 Video details...")
        await _handle_yt_video(chat_id, update, context, video_id)
        return

    if data.startswith("yt_pls:"):
        slug = data.split(":", 1)[1]
        await _safe_answer(query, "📂 Playlists...")
        await _handle_yt_playlists(chat_id, update, context, slug)
        return

    if data.startswith("yt_pl:"):
        playlist_id = data.split(":", 1)[1]
        await _safe_answer(query, "📃 Playlist...")
        await _handle_yt_playlist(chat_id, update, context, playlist_id)
        return

    if data.startswith("yt_list:"):
        parts = data.split(":", 2)
        slug = parts[1]
        tab = parts[2] if len(parts) > 2 else "videos"
        await _safe_answer(query, f"🗂 {tab.title()}...")
        await _handle_yt_list(chat_id, update, context, slug, tab)
        return

    if data.startswith("yt_av:"):
        slug = data.split(":", 1)[1]
        await _safe_answer(query, "📂 HD Avatar...")
        try:
            ch: ChannelInfo = await asyncio.to_thread(yt_service.get_channel, slug)
            if not ch.avatar_bytes:
                raise YouTubeError("Avatar download nahi ho paya.")
            buf = io.BytesIO(ch.avatar_bytes)
            buf.name = f"{ch.channel_id or 'yt'}_avatar.{_img_ext(ch.avatar_bytes)}"
            await context.bot.send_document(
                chat_id=chat_id,
                document=buf,
                filename=buf.name,
                caption=f"📂 <b>{html.escape(ch.title)}</b> — Original HD Avatar",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:yt"),
            )
        except Exception as exc:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:yt"),
            )
        return


# ===========================================================================
# Authentication Wizards (Instagram Login + Telegram MTProto Story Unlock)
# ===========================================================================

def _update_env_sessionid(raw_cookie: str) -> None:
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    lines = []
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.readlines() if not ln.startswith("IG_SESSIONID=")]
    lines.append(f"IG_SESSIONID={raw_cookie}\n")
    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def _build_session_panel() -> Tuple[str, InlineKeyboardMarkup]:
    has_sess = bool(insta_service.session_id)
    logged_user = insta_service.logged_in_user
    status_line = (
        f"🟢 <b>Connected as @{html.escape(logged_user)}</b>"
        if (has_sess and logged_user)
        else ("🟢 <b>Connected (Session Active)</b>" if has_sess else "⚪ <b>Public Zero-Login Mode</b>")
    )
    text = (
        "🔐 <b>Instagram Login &amp; Session Manager</b>\n"
        f"Status: {status_line}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Public aur Private accounts ki HD DP bina login ke bhi nikalti hai!\n"
        "Agar aapko Private followed accounts ki <b>Stories/Posts</b> bhi download karni hon, "
        "toh niche button se ID &amp; Password connect karein (password message turant auto-delete ho jata hai!):"
    )
    rows = [
        [
            InlineKeyboardButton(
                "🔑 Login with ID & Password" if not has_sess else "🔄 Switch Account",
                callback_data="auth:login",
            )
        ]
    ]
    if has_sess:
        rows.append([InlineKeyboardButton("🚪 Logout Session", callback_data="auth:logout")])
    return text, with_nav(rows, back_cb="nav:app:ig")


async def _start_interactive_login(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.user_data is not None:
        context.user_data["auth_step"] = "awaiting_username"
        context.user_data.pop("pending_ig_user", None)
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "🔐 <b>Instagram Login — Step 1/2</b>\n\n"
            "Apna Instagram <b>Username (ID)</b> bhejein:\n"
            "<i>(Cancel karke wapas jaane ke liye niche Back ya Main Menu dabayein)</i>"
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=with_nav([], back_cb="nav:ig_session"),
    )


async def _perform_password_login(
    update: Update, context: ContextTypes.DEFAULT_TYPE, ig_user: str, ig_pass: str
) -> None:
    chat = update.effective_chat
    if not chat:
        return
    status_msg = await context.bot.send_message(
        chat_id=chat.id,
        text=f"⏳ <code>@{html.escape(ig_user)}</code> se Instagram login ho raha hai...",
        parse_mode=ParseMode.HTML,
    )
    try:
        logged_user = await asyncio.to_thread(insta_service.login_with_password, ig_user, ig_pass)
        _clear_auth_flow(context)
        if insta_service.session_id:
            _update_env_sessionid(insta_service.session_id)
        await status_msg.edit_text(
            f"✅ <b>Instagram Login Successful!</b> 🎉\nConnected: <code>@{html.escape(logged_user)}</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:ig"),
        )
    except TwoFactorRequiredError as exc:
        if context.user_data is not None:
            context.user_data["auth_step"] = "awaiting_2fa"
        await status_msg.edit_text(
            f"📲 <b>2-Factor Authentication</b>\n\n{html.escape(str(exc))}\n\nApna <b>6-digit OTP</b> yahan bhejein:",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:ig_session"),
        )
    except Exception as exc:
        _clear_auth_flow(context)
        await status_msg.edit_text(
            f"❌ <b>Login Failed:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([[InlineKeyboardButton("🔄 Try Again", callback_data="auth:login")]], back_cb="nav:app:ig"),
        )


async def _perform_2fa_verify(update: Update, context: ContextTypes.DEFAULT_TYPE, otp_code: str) -> None:
    chat = update.effective_chat
    if not chat:
        return
    status_msg = await context.bot.send_message(chat_id=chat.id, text="⏳ 2FA OTP verify ho raha hai...")
    try:
        logged_user = await asyncio.to_thread(insta_service.complete_2fa_login, otp_code)
        _clear_auth_flow(context)
        if insta_service.session_id:
            _update_env_sessionid(insta_service.session_id)
        await status_msg.edit_text(
            f"✅ <b>2FA Verified!</b> Connected as <code>@{html.escape(logged_user)}</code> 🎉",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:ig"),
        )
    except Exception as exc:
        await status_msg.edit_text(
            f"❌ <b>2FA Error:</b> {html.escape(str(exc))}\nDobara OTP bhejein ya Back dabayein:",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:ig_session"),
        )


@safe_handler
async def auth_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    action = query.data.split(":", 1)[1]
    chat_id = query.message.chat_id if query.message else update.effective_chat.id
    if action == "login":
        await _safe_answer(query, "🔑 Instagram Login")
        await _start_interactive_login(chat_id, context)
    elif action == "logout":
        _clear_auth_flow(context)
        insta_service.logout()
        _update_env_sessionid("")
        await _safe_answer(query, "🚪 Logged out!")
        text, kb = _build_session_panel()
        await _safe_send_or_edit(update, context, text, kb, prefer_edit=True)


async def _start_tg_mtproto_wizard(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.user_data is not None:
        context.user_data["tg_auth_step"] = "awaiting_api_id"
    status_line = (
        f"🟢 Connected ({html.escape(tg_service.logged_in_label or 'MTProto')})"
        if tg_service.has_story_mtproto
        else "⚪ Not Connected"
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            f"✈️ <b>Telegram Story &amp; Highlight Unlock Setup</b>\n"
            f"Status: {status_line}\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ <a href='https://my.telegram.org'>my.telegram.org</a> kholkar phone se login karein\n"
            "2️⃣ <b>API development tools</b> mein numeric <b>App api_id</b> copy karke abhi yahan bhejein:\n"
            "<i>(Cancel karne ke liye niche Back ya Main Menu dabayein)</i>"
        ),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=with_nav([], back_cb="nav:app:tg"),
    )


# ===========================================================================
# Unified App Action Executor & Smart Text Router (Zero App Mix-up!)
# ===========================================================================

async def _execute_app_action(
    chat_id: int,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    app_code: str,
    act_code: str,
    raw_text: str,
) -> None:
    """Execute the exact action inside the user's chosen App (never mixes apps!)."""
    if app_code == "ig":
        # Even inside IG mode, if user pasted a direct Reel/Post/Story URL, honor its exact link type!
        kind, val1, val2 = classify_instagram_input(raw_text)
        if kind == "post":
            await _handle_ig_post_download(chat_id, update, context, val1)
        elif kind == "story" or act_code == "story":
            await _handle_ig_story(chat_id, update, context, val1, story_id=val2 or None)
        elif act_code == "hl":
            await _show_ig_highlights_picker(chat_id, update, context, val1)
        elif act_code == "post":
            await _show_ig_posts_or_reels_picker(chat_id, update, context, val1, reels_only=False)
        elif act_code == "reel":
            await _show_ig_posts_or_reels_picker(chat_id, update, context, val1, reels_only=True)
        else:
            await _handle_ig_profile(chat_id, update, context, val1)
        return

    if app_code == "snap":
        if act_code == "story":
            await _handle_snap_stories(chat_id, update, context, raw_text)
        elif act_code == "hl":
            await _handle_snap_highlights(chat_id, update, context, raw_text)
        elif act_code == "spot":
            await _handle_snap_spotlight(chat_id, update, context, raw_text)
        elif act_code == "qr":
            await _handle_snap_qr(chat_id, update, context, raw_text)
        else:
            await _handle_snap_profile(chat_id, update, context, raw_text)
        return

    if app_code == "yt":
        if act_code == "ch":
            await _handle_yt_channel(chat_id, update, context, raw_text)
        elif act_code == "vids":
            await _handle_yt_list(chat_id, update, context, raw_text, "videos")
        elif act_code == "shorts":
            await _handle_yt_list(chat_id, update, context, raw_text, "shorts")
        elif act_code == "pls":
            await _handle_yt_playlists(chat_id, update, context, raw_text)
        else:
            await _handle_yt_video(chat_id, update, context, raw_text)
        return

    if app_code == "tg":
        if act_code == "post":
            await _handle_tg_post(chat_id, update, context, raw_text)
        elif act_code == "story":
            await _handle_tg_stories(chat_id, update, context, raw_text, is_pinned=False)
        elif act_code == "hl":
            await _handle_tg_stories(chat_id, update, context, raw_text, is_pinned=True)
        elif act_code == "stats":
            await _handle_tg_channel_info(chat_id, update, context, raw_text)
        elif act_code == "search":
            await _handle_tg_search(chat_id, update, context, raw_text)
        elif act_code == "bulk":
            await _handle_tg_bulk(chat_id, update, context, raw_text)
        else:
            await _handle_tg_profile(chat_id, update, context, raw_text)
        return


@safe_handler
async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    chat_id = update.message.chat_id
    is_private = update.message.chat.type == "private"
    raw_text = update.message.text.strip()
    low = raw_text.lower()

    # Group chat auto-link support
    if not is_private:
        if any(d in low for d in ("youtube.com/", "youtu.be/", "youtube.com/shorts/")):
            await _handle_yt_video(chat_id, update, context, raw_text)
        elif any(d in low for d in ("snapchat.com/", "t.snapchat.com/")):
            await _handle_snap_profile(chat_id, update, context, raw_text)
        elif "instagram.com/" in low:
            kind, val1, val2 = classify_instagram_input(raw_text)
            if kind == "post":
                await _handle_ig_post_download(chat_id, update, context, val1)
            elif kind == "story":
                await _handle_ig_story(chat_id, update, context, val1, story_id=val2 or None)
        return

    # 1. Check active Telegram MTProto wizard steps
    tg_step = (context.user_data or {}).get("tg_auth_step")
    if tg_step == "awaiting_api_id":
        if not raw_text.isdigit():
            await update.message.reply_text(
                "⚠️ Sirf numeric <b>api_id</b> bhejein (jaise <code>12345678</code>):",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:tg"),
            )
            return
        context.user_data["tg_api_id"] = int(raw_text)
        context.user_data["tg_auth_step"] = "awaiting_api_hash"
        await update.message.reply_text(
            "✅ <b>Step 2/4:</b> Ab 32-character <b>App api_hash</b> bhejein:",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        return

    if tg_step == "awaiting_api_hash":
        if len(raw_text) < 20 or " " in raw_text:
            await update.message.reply_text(
                "⚠️ Valid <b>api_hash</b> bhejein:",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:tg"),
            )
            return
        await _safe_delete(update.message)
        context.user_data["tg_api_hash"] = raw_text
        context.user_data["tg_auth_step"] = "awaiting_tg_phone"
        await context.bot.send_message(
            chat_id=chat_id,
            text="📱 <b>Step 3/4:</b> Country code ke saath Telegram <b>Phone Number</b> bhejein (e.g. <code>+919876543210</code>):",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        return

    if tg_step == "awaiting_tg_phone":
        phone = raw_text.replace(" ", "")
        await _safe_delete(update.message)
        wait_m = await context.bot.send_message(chat_id=chat_id, text="⏳ Telegram OTP bheja ja raha hai...")
        try:
            await tg_service.start_mtproto_login(
                int(context.user_data["tg_api_id"]),
                str(context.user_data["tg_api_hash"]),
                phone,
            )
            context.user_data["tg_auth_step"] = "awaiting_tg_otp"
            await wait_m.edit_text(
                "📲 <b>Step 4/4 — OTP Space Dekar Bhejein!</b>\n\n"
                "Code har digit ke beech <b>SPACE</b> dekar bhejein (e.g. <code>1 2 3 4 5</code>):",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:tg"),
            )
        except Exception as exc:
            _clear_auth_flow(context)
            await wait_m.edit_text(
                f"❌ Telegram OTP Error: {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:tg"),
            )
        return

    if tg_step == "awaiting_tg_otp":
        await _safe_delete(update.message)
        status_res, label = await tg_service.verify_mtproto_otp(raw_text)
        if status_res == "need_2fa":
            context.user_data["tg_auth_step"] = "awaiting_tg_2fa"
            await context.bot.send_message(
                chat_id=chat_id,
                text="🔐 Apna Telegram <b>Two-Step Verification Password</b> bhejein (auto-delete ho jayega):",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:app:tg"),
            )
            return
        _clear_auth_flow(context)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"✅ <b>Telegram Story Engine Connected ({html.escape(label)})!</b> 🎉",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        return

    if tg_step == "awaiting_tg_2fa":
        await _safe_delete(update.message)
        label = await tg_service.verify_mtproto_2fa(raw_text)
        _clear_auth_flow(context)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"✅ <b>Telegram Story Engine Connected ({html.escape(label)})!</b> 🎉",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:app:tg"),
        )
        return

    # 2. Check active Instagram Login wizard steps
    auth_step = (context.user_data or {}).get("auth_step")
    if auth_step == "awaiting_username":
        ig_user = raw_text.lstrip("@").strip()
        if not ig_user or " " in ig_user or "/" in ig_user:
            await update.message.reply_text(
                "⚠️ Sirf valid Instagram <b>Username</b> bhejein:",
                parse_mode=ParseMode.HTML,
                reply_markup=with_nav([], back_cb="nav:ig_session"),
            )
            return
        context.user_data["pending_ig_user"] = ig_user
        context.user_data["auth_step"] = "awaiting_password"
        await update.message.reply_text(
            f"🔑 <b>Step 2/2:</b> Account <code>@{html.escape(ig_user)}</code> ka <b>Password</b> bhejein (auto-delete ho jayega!):",
            parse_mode=ParseMode.HTML,
            reply_markup=with_nav([], back_cb="nav:ig_session"),
        )
        return

    if auth_step == "awaiting_password":
        ig_user = (context.user_data or {}).get("pending_ig_user", "")
        await _safe_delete(update.message)
        await _perform_password_login(update, context, ig_user, raw_text)
        return

    if auth_step == "awaiting_2fa":
        await _perform_2fa_verify(update, context, raw_text.replace(" ", ""))
        return

    # 3. Check explicit domain URLs first (prevents wrong-app URL errors!)
    detected_url_app: Optional[str] = None
    if any(d in low for d in ("youtube.com/", "youtu.be/", "youtube.com/shorts/")):
        detected_url_app = "yt"
    elif any(d in low for d in ("snapchat.com/", "t.snapchat.com/")):
        detected_url_app = "snap"
    elif any(d in low for d in ("t.me/", "telegram.me/")):
        detected_url_app = "tg"
    elif "instagram.com/" in low:
        detected_url_app = "ig"

    active_app: Optional[str] = (context.user_data or {}).get("active_app")
    active_action: str = (context.user_data or {}).get("active_action") or "dp"

    if detected_url_app:
        # Auto-switch cleanly to the URL's exact app so links always work with 0 friction!
        if context.user_data is not None:
            context.user_data["active_app"] = detected_url_app
        act_for_url = active_action if active_app == detected_url_app else "dp"
        await _execute_app_action(chat_id, update, context, detected_url_app, act_for_url, raw_text)
        return

    # 4. Plain username! If user already chose an App button, execute strictly in THAT app!
    if active_app in ("ig", "snap", "tg", "yt"):
        await _execute_app_action(chat_id, update, context, active_app, active_action, raw_text)
        return

    # 5. User hasn't selected an App button yet -> show 1-tap App Chooser (ZERO Mix-up!)
    if context.user_data is not None:
        context.user_data["pending_plain_query"] = raw_text
    await update.message.reply_text(
        f"🔍 Username: <code>{html.escape(raw_text[:60])}</code>\n\n"
        "👇 <b>Kis App par search karna hai?</b> Niche button chunein (taaki koi mix-up na ho!):",
        parse_mode=ParseMode.HTML,
        reply_markup=with_nav(
            [
                [
                    InlineKeyboardButton("📸 Instagram", callback_data="nav:route:ig"),
                    InlineKeyboardButton("👻 Snapchat", callback_data="nav:route:snap"),
                ],
                [
                    InlineKeyboardButton("✈️ Telegram", callback_data="nav:route:tg"),
                    InlineKeyboardButton("🎬 YouTube", callback_data="nav:route:yt"),
                ],
            ],
            back_cb="nav:home",
        ),
    )


# ===========================================================================
# Optional Direct Shortcut Commands (Still supported alongside Button Mode!)
# ===========================================================================

async def _shortcut_cmd(
    update: Update, context: ContextTypes.DEFAULT_TYPE, app_code: str, act_code: str
) -> None:
    if not update.message:
        return
    _clear_auth_flow(context)
    if context.user_data is not None:
        context.user_data["active_app"] = app_code
        context.user_data["active_action"] = act_code
    if not context.args:
        text, kb = build_action_prompt(app_code, act_code)
        await _safe_send_or_edit(update, context, text, kb, prefer_edit=False)
        return
    raw = " ".join(context.args).strip()
    await _execute_app_action(update.message.chat_id, update, context, app_code, act_code, raw)


@safe_handler
async def dp_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "ig", "dp")


@safe_handler
async def story_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "ig", "story")


@safe_handler
async def highlights_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "ig", "hl")


@safe_handler
async def post_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "ig", "post")


@safe_handler
async def reel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "ig", "reel")


@safe_handler
async def snap_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "snap", "dp")


@safe_handler
async def snapstory_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "snap", "story")


@safe_handler
async def snaphighlights_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "snap", "hl")


@safe_handler
async def spotlight_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "snap", "spot")


@safe_handler
async def yt_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "yt", "vid")


@safe_handler
async def ytchannel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "yt", "ch")


@safe_handler
async def ytstatus_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: cookies / ffmpeg / yt-dlp ka live status (bot-check debug ke liye)."""
    uid = update.effective_user.id if update.effective_user else None
    if not admin_store.is_admin(uid):
        await _safe_send_or_edit(
            update, context,
            "⛔ <b>Access Denied:</b> Ye command sirf Bot Admin ke liye hai.",
            with_nav([], back_cb="nav:home"),
            prefer_edit=False,
        )
        return

    ck = yt_service.refresh_cookies()
    try:
        import yt_dlp as _ytdlp

        ytdlp_ver = _ytdlp.version.__version__
    except Exception:
        ytdlp_ver = "❌ missing (pip install -U yt-dlp)"
    lines = [
        "🎬 <b>YouTube Engine Status</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"🍪 <b>Cookies:</b> {'✅ usable' if ck['usable'] else '❌ nahi'}",
        f"   └ {html.escape(str(ck['source']))}",
        f"   └ youtube cookies: {ck['youtube']} (expired: {ck['expired']})",
    ]
    if ck.get("note"):
        lines.append(f"   └ ⚠️ {html.escape(str(ck['note']))}")
    lines += [
        f"🎞 <b>ffmpeg:</b> {('✅ ' + html.escape(yt_service.ffmpeg_path)) if yt_service.ffmpeg_path else '❌ missing (HD/MP3 nahi banega)'}",
        f"⚙️ <b>yt-dlp:</b> {html.escape(str(ytdlp_ver))}",
        f"🌐 <b>Proxy:</b> {html.escape(yt_service.proxy) if yt_service.proxy else '—'}",
        "",
        "Cookies lagane ke 3 tareeke (koi ek):",
        "1️⃣ <code>YT_COOKIES_FILE=/path/cookies.txt</code>",
        "2️⃣ <code>YT_COOKIES_FROM_BROWSER=chrome</code> (browser wale server par)",
        "3️⃣ <code>YT_COOKIES_B64=...</code> (cookies.txt ka base64, env me paste)",
        "",
        "cookies.txt browser extension se export karein (Netscape format) — jo browser "
        "YouTube me login hai uska. Phir bot restart karein.",
    ]
    await _safe_send_or_edit(
        update, context, "\n".join(lines), with_nav([], back_cb="nav:home"), prefer_edit=False
    )


@safe_handler
async def tg_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "tg", "dp")


@safe_handler
async def tgstory_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "tg", "story")


@safe_handler
async def tghighlights_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "tg", "hl")


@safe_handler
async def tgstats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "tg", "stats")


@safe_handler
async def tgsearch_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "tg", "search")


@safe_handler
async def tgbulk_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _shortcut_cmd(update, context, "tg", "bulk")


@safe_handler
async def tglogout_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """MTProto session logout (stories/highlights band, zero-login features chalte rahenge)."""
    st = tg_service.mtproto_status()
    if not st["has_session"] and not st["config_file"]:
        await _safe_send_or_edit(
            update, context,
            "ℹ️ Koi active TG MTProto session nahi hai — logout karne ki zarurat nahi.",
            with_nav([], back_cb="nav:app:tg"),
            prefer_edit=False,
        )
        return
    removed = await tg_service.logout_mtproto()
    await _safe_send_or_edit(
        update, context,
        "🚪 <b>Telegram MTProto logout ho gaya.</b>\n"
        + ("Session + config files delete: ✅\n" if removed else "Session files delete: —\n")
        + "<i>Zero-login features (DP, posts, stats, search, bulk) waise hi chalte rahenge.</i>",
        with_nav([], back_cb="nav:app:tg"),
        prefer_edit=False,
    )


@safe_handler
async def tglogin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat:
        await _start_tg_mtproto_wizard(update.effective_chat.id, context)


@safe_handler
async def session_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = _build_session_panel()
    await _safe_send_or_edit(update, context, text, kb, prefer_edit=False)


@safe_handler
async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _clear_auth_flow(context)
    uid = update.effective_user.id if update.effective_user else None
    text, kb = build_main_menu(uid)
    await _safe_send_or_edit(update, context, text, kb, prefer_edit=False)


# ===========================================================================
# Lightweight Keep-Alive & Live Activity Monitor Server (0.0.0.0:8000)
# ===========================================================================

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>4-in-1 Social Bot Live Monitor</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0b0f19; color: #e5e7eb; padding: 24px; }
  .wrap { max-width: 780px; margin: 0 auto; }
  .card { background: #131a2a; border: 1px solid #243049; border-radius: 16px; padding: 22px; margin-bottom: 18px; box-shadow: 0 10px 30px rgba(0,0,0,0.3); }
  .top { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }
  .badge { display: inline-flex; align-items: center; gap: 8px; background: rgba(16, 185, 129, 0.15); color: #34d399; border: 1px solid rgba(52, 211, 153, 0.35); padding: 6px 14px; border-radius: 999px; font-weight: 600; font-size: 14px; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: #10b981; box-shadow: 0 0 10px #10b981; }
  h1 { font-size: 20px; font-weight: 700; color: #f9fafb; }
  .sub { color: #9ca3af; font-size: 14px; margin-top: 6px; }
  .stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-top: 18px; }
  .stat { background: #0f1523; border: 1px solid #1f2a40; border-radius: 12px; padding: 14px; text-align: center; }
  .stat .num { font-size: 24px; font-weight: 700; color: #60a5fa; }
  .stat .lbl { font-size: 12px; color: #9ca3af; margin-top: 4px; }
  .btn { display: inline-block; margin-top: 16px; background: linear-gradient(135deg, #2563eb, #ec4899); color: #fff; text-decoration: none; padding: 10px 18px; border-radius: 10px; font-weight: 600; font-size: 14px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="top">
      <div>
        <h1>🚀 4-in-1 Social HD Downloader Bot</h1>
        <div class="sub">100% Button-Based UI • Instagram 📸 • Snapchat 👻 • Telegram ✈️ • YouTube 🎬 • Admin Panel 👑</div>
      </div>
      <div class="badge"><span class="dot"></span> <span id="botHandle">LIVE</span></div>
    </div>
    <div class="stats">
      <div class="stat"><div class="num" id="userCount">0</div><div class="lbl">Unique Users</div></div>
      <div class="stat"><div class="num" id="searchCount">0</div><div class="lbl">Total Searches</div></div>
      <div class="stat"><div class="num" id="picCount">0</div><div class="lbl">HD Media Sent</div></div>
      <div class="stat"><div class="num" id="uptime">0s</div><div class="lbl">Uptime</div></div>
    </div>
    <a class="btn" id="tgLink" href="https://t.me/Instprodl_bot" target="_blank" rel="noopener">🚀 Open @Instprodl_bot in Telegram</a>
  </div>
</div>
<script>
async function refresh() {
  try {
    const r = await fetch('api/status?t=' + Date.now());
    const d = await r.json();
    if (d.bot_username) {
      document.getElementById('botHandle').textContent = 'LIVE @' + d.bot_username;
      document.getElementById('tgLink').href = 'https://t.me/' + d.bot_username;
    }
    document.getElementById('userCount').textContent = d.unique_users || 0;
    document.getElementById('searchCount').textContent = d.total_searches || 0;
    document.getElementById('picCount').textContent = (d.pics_sent || 0) + (d.stories_sent || 0) + (d.posts_sent || 0);
    document.getElementById('uptime').textContent = d.uptime_human || '0s';
  } catch (e) {}
}
refresh();
setInterval(refresh, 4000);
</script>
</body>
</html>
"""


async def _handle_http_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        request_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
        if not request_line:
            writer.close()
            return
        parts = request_line.decode("utf-8", errors="ignore").split()
        path = parts[1].split("?", 1)[0] if len(parts) >= 2 else "/"
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not line or line in (b"\r\n", b"\n"):
                break

        if path.endswith("/api/status"):
            m = admin_store.metrics
            payload = json.dumps(
                {
                    "ok": True,
                    "bot_username": BOT_STATE["bot_username"],
                    "unique_users": len(admin_store.users),
                    "total_searches": m["total_searches"],
                    "pics_sent": m["pics_sent"],
                    "stories_sent": m["stories_sent"],
                    "posts_sent": m["posts_sent"],
                    "errors_caught": m["errors_caught"],
                    "uptime_human": admin_store.uptime_human(),
                    "logs": list(ACTIVITY_LOG),
                }
            ).encode("utf-8")
            headers = (
                "HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\n"
                f"Cache-Control: no-store\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
            ).encode("utf-8")
            writer.write(headers + payload)
        else:
            body = DASHBOARD_HTML.encode("utf-8")
            headers = (
                "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                f"Cache-Control: no-store\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode("utf-8")
            writer.write(headers + body)
        await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


# ===========================================================================
# Application Bootstrap & Polling Loop
# ===========================================================================

async def run_bot_and_monitor(bot_token: str) -> None:
    app = (
        Application.builder()
        .token(bot_token)
        .get_updates_connect_timeout(8.0)
        .get_updates_read_timeout(12.0)
        .get_updates_pool_timeout(8.0)
        .connect_timeout(12.0)
        .read_timeout(35.0)
        .write_timeout(60.0)
        # ⚡ parallel processing: pehle updates ek-ek karke chalte the (PTB default),
        # isliye ek search ke baad doosri search wait karti thi. Ab 32 updates
        # ek saath parallel chalenge (different users + same user ke multi-taps).
        .concurrent_updates(32)
        .build()
    )

    async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        if isinstance(context.error, Conflict):
            logger.warning(
                "⚠️ Telegram getUpdates Conflict: Another bot instance is polling with the same token."
            )
            return
        admin_store.bump_metric("errors_caught", 1)
        logger.error("Global error handler caught: %s", context.error)

    async def _unknown_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.callback_query:
            await _safe_answer(update.callback_query, "🏠 Opening Main Menu...")
            uid = update.effective_user.id if update.effective_user else None
            text, kb = build_main_menu(uid)
            await _safe_send_or_edit(update, context, text, kb, prefer_edit=False)

    app.add_error_handler(_error_handler)

    # Core Menu & Admin Commands
    app.add_handler(CommandHandler(["start", "menu"], start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("cancel", cancel_command))

    # Optional Shortcut Commands
    app.add_handler(CommandHandler("dp", dp_command))
    app.add_handler(CommandHandler(["story", "stories"], story_command))
    app.add_handler(CommandHandler("highlights", highlights_command))
    app.add_handler(CommandHandler("post", post_command))
    app.add_handler(CommandHandler(["reel", "reels"], reel_command))
    app.add_handler(CommandHandler(["snap", "snapchat"], snap_command))
    app.add_handler(CommandHandler(["snapstory", "sstory", "scstory"], snapstory_command))
    app.add_handler(CommandHandler(["snaphighlights", "snaphigh", "shigh", "schigh"], snaphighlights_command))
    app.add_handler(CommandHandler("spotlight", spotlight_command))
    app.add_handler(CommandHandler(["yt", "youtube"], yt_command))
    app.add_handler(CommandHandler(["ytchannel", "ytch"], ytchannel_command))
    app.add_handler(CommandHandler(["ytstatus", "ytengine"], ytstatus_command))
    app.add_handler(CommandHandler(["tg", "telegram"], tg_command))
    app.add_handler(CommandHandler(["tgstory", "tstory"], tgstory_command))
    app.add_handler(CommandHandler(["tghighlights", "tghigh", "thigh"], tghighlights_command))
    app.add_handler(CommandHandler(["tgstats", "tgstat"], tgstats_command))
    app.add_handler(CommandHandler(["tgsearch", "tgfind"], tgsearch_command))
    app.add_handler(CommandHandler(["tgbulk", "tgall"], tgbulk_command))
    app.add_handler(CommandHandler(["tglogout"], tglogout_command))
    app.add_handler(CommandHandler("tglogin", tglogin_command))
    app.add_handler(CommandHandler(["session", "login"], session_command))

    # Inline Button Callback Routers
    app.add_handler(CallbackQueryHandler(navigation_callback, pattern=r"^nav:"))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^adm:"))
    app.add_handler(CallbackQueryHandler(hd_document_callback, pattern=r"^hd_doc:"))
    app.add_handler(CallbackQueryHandler(pick_user_callback, pattern=r"^pick:"))
    app.add_handler(CallbackQueryHandler(auth_callback, pattern=r"^auth:"))
    app.add_handler(
        CallbackQueryHandler(
            media_action_callback,
            pattern=r"^(stories:|posts:|reels:|highlights:|dlpost:|hl:|hlm:)",
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            snapchat_action_callback,
            pattern=r"^(sc_st:|sc_hl:|sc_hli:|sc_hlall:|sc_sp:|sc_hd:|sc_qr:)",
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            telegram_action_callback,
            pattern=r"^(tg_st:|tg_pin:|tg_posts:|tg_dl:|tg_stats:|tg_bulk:|tg_sea:|tg_logout$|tg_setup$)",
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            yt_action_callback,
            pattern=r"^(yt_dl:|yt_thumb:|yt_v:|yt_list:|yt_av:|yt_pls:|yt_pl:)",
        )
    )
    app.add_handler(CallbackQueryHandler(_unknown_callback))

    # Plain Text Message Router
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))

    port = int(os.getenv("PORT", "8000"))
    http_server = await asyncio.start_server(_handle_http_client, "0.0.0.0", port, reuse_address=True)
    logger.info("🌐 Status Monitor listening on http://0.0.0.0:%d", port)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    async with app:
        await app.bot.delete_webhook(drop_pending_updates=False)
        me = await app.bot.get_me()
        BOT_STATE["bot_username"] = me.username or ""
        BOT_STATE["bot_id"] = me.id
        await app.bot.set_my_commands(
            [
                BotCommand("start", "🏠 Open Main Menu (Buttons UI)"),
                BotCommand("menu", "🏠 Open App Selector Menu"),
                BotCommand("admin", "👑 Admin Panel (Admin Only)"),
                BotCommand("help", "ℹ️ How to Use Guide"),
            ]
        )
        logger.info(
            "🤖 Live as @%s (id=%s) — 100%% Inline Button UI + Temp-File Admin Panel Ready!",
            me.username,
            me.id,
        )

        await app.start()
        assert app.updater is not None
        await app.updater.start_polling(
            poll_interval=0.5,
            timeout=8,
            bootstrap_retries=-1,
            drop_pending_updates=False,
            allowed_updates=Update.ALL_TYPES,
        )

        try:
            await stop_event.wait()
        finally:
            await app.updater.stop()
            await app.stop()
            http_server.close()
            await http_server.wait_closed()


def main() -> None:
    bot_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not bot_token or bot_token == "your_telegram_bot_token_here":
        print("\n❌ TELEGRAM_BOT_TOKEN set nahi hai! .env file check karein.\n")
        sys.exit(1)
    asyncio.run(run_bot_and_monitor(bot_token))


if __name__ == "__main__":
    main()
