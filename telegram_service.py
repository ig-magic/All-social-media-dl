"""
Telegram Profile, Channel Media, Post Search, Story & Pinned-Highlights Service
==============================================================================
Repo ke baaki services (`instagram_service`, `snapchat_service`, `youtube_service`)
ke same contract par bana hua hai:

    from telegram_service import TelegramFetchError, TelegramMediaService, classify_telegram_input
    tg = TelegramMediaService()
    prof = tg.get_public_profile("durov")

1. Zero-Login Mode (turant chalta hai, koi API key nahi):
   - Public User / Channel / Group / Bot ka HD DP (telesco.pe original), naam, bio, links,
     subscribers / members / online count, verified status — `https://t.me/<username>` se.
   - Channel ke saare stats (subscribers, photos, videos, files, links) — `https://t.me/s/<ch>`.
   - Channel posts ka media (photo / video / voice / audio / document) — `?embed=1&mode=tme`.
   - Recent posts ki list + **keyword se post search** (`https://t.me/s/<ch>?q=...`).
   - Bulk download: channel ke last N posts ka saara media ek saath.
2. Optional Telethon MTProto Mode (`/tglogin`):
   - Active Stories (`GetPeerStoriesRequest`), Pinned Highlights (`GetPinnedStoriesRequest`,
     pagination ke saath "sabhi highlights"), aur exact story links (`t.me/<user>/s/<id>`).

Error style: Hinglish, `TelegramFetchError` (base = `InstagramFetchError`) — repo pattern.
Sab methods **blocking** hain (bot inhe `asyncio.to_thread` me chalata hai), sivaay MTProto
wale methods ke (wo `async` hain kyunki Telethon async hai).
"""

from __future__ import annotations

import asyncio
import html as htmllib
import io
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import requests

from instagram_service import InstagramFetchError, MediaItem

logger = logging.getLogger(__name__)

TG_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
TG_USER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
TG_POST_ID_RE = re.compile(r"^\d{1,12}$")

# t.me page ke andar se nikalne wale patterns (ek jagah rakhe hain, testable)
_RE_TITLE = re.compile(r'class="tgme_page_title"[^>]*>\s*<span[^>]*>(.*?)</span>', re.S)
_RE_EXTRA = re.compile(r'class="tgme_page_extra"[^>]*>(.*?)</div>', re.S)
_RE_DESC = re.compile(r'class="tgme_page_description[^"]*"[^>]*>(.*?)</div>', re.S)
_RE_OG_IMAGE = re.compile(r'property="og:image"\s+content="([^"]+)"')
_RE_ACTION = re.compile(r'class="tgme_action_button_label"[^>]*>(.*?)</span>', re.S)
_RE_CONTEXT = re.compile(r'class="tgme_page_context_link"[^>]*>(.*?)</a>', re.S)
_RE_COUNTER = re.compile(
    r'class="tgme_channel_info_counter"[^>]*>\s*<span class="counter_value">([^<]+)</span>\s*'
    r'<span class="counter_type">([^<]+)</span>',
    re.S,
)
_RE_POST_TEXT = re.compile(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)
_RE_POST_DATE = re.compile(r'class="tgme_widget_message_date"[^>]*>.*?datetime="([^"]+)"', re.S)
_RE_POST_VIEWS = re.compile(r'class="tgme_widget_message_views"[^>]*>([^<]+)<')
_RE_POST_AUTHOR = re.compile(r'class="tgme_widget_message_author_name"[^>]*>(.*?)</a>', re.S)
_RE_POST_FORWARDS = re.compile(r'class="tgme_widget_message_forwarded_from_name"[^>]*>(.*?)</a>', re.S)
_RE_REACTION = re.compile(r'class="tgme_reaction"[^>]*>(.*?)</span>', re.S)
_RE_VIDEO_SRC = re.compile(r'<video[^>]+src="([^"]+)"')
_RE_PHOTO_WRAP = re.compile(r"tgme_widget_message_photo_wrap[^>]+background-image:url\('([^']+)'\)")
_RE_AUDIO = re.compile(r'<audio[^>]+src="([^"]+)"')
_RE_ROUND_VIDEO = re.compile(r'tgme_widget_message_roundvideo[^>]+src="([^"]+)"')


class TelegramFetchError(InstagramFetchError):
    """User-friendly Telegram fetch error."""


# --------------------------------------------------------------------------- #
# Dataclasses
# --------------------------------------------------------------------------- #
@dataclass
class TgProfileResult:
    """Public user / channel / group / bot ka profile card data."""
    username: str
    title: str
    bio: str
    extra_stats: str  # e.g. "10 096 152 subscribers" or "4,500 members, 312 online"
    is_verified: bool
    is_channel_or_group: bool
    avatar_bytes: Optional[bytes] = None
    avatar_url: str = ""
    # ---- naye fields (purane callers ke liye safe defaults) ----
    kind: str = "user"              # user | channel | group | bot
    user_id: str = ""
    subscriber_text: str = ""
    online_text: str = ""
    context_text: str = ""          # "Preview channel", "View in Telegram" etc.
    links: List[str] = field(default_factory=list)
    description_html: str = ""

    @property
    def url(self) -> str:
        return f"https://t.me/{self.username}"

    @property
    def kind_icon(self) -> str:
        return {
            "channel": "📢", "group": "👥", "bot": "🤖", "user": "👤",
        }.get(self.kind, "✈️")


@dataclass
class TgChannelInfo:
    """`t.me/s/<channel>` se milne wala channel ka detailed info + counters."""
    username: str
    title: str = ""
    description: str = ""
    is_verified: bool = False
    counts: Dict[str, str] = field(default_factory=dict)  # {"subscribers": "8 864 521", "photos": "1 234"}
    avatar_url: str = ""
    avatar_bytes: Optional[bytes] = None
    preview_text: str = ""

    @property
    def url(self) -> str:
        return f"https://t.me/{self.username}"

    @property
    def subscriber_text(self) -> str:
        subs = self.counts.get("subscribers") or self.counts.get("members") or ""
        return f"{subs} {('subscribers' if 'subscribers' in self.counts else 'members')}".strip() if subs else ""


@dataclass
class TgPostMedia:
    """Ek channel post ke saare downloadable media + metadata."""
    channel: str
    post_id: str
    caption: str
    views: str
    items: List[MediaItem] = field(default_factory=list)
    # ---- naye ----
    date_text: str = ""
    author_sign: str = ""
    forwarded_from: str = ""
    reactions: str = ""
    has_video: bool = False
    has_photo: bool = False
    audios: List[str] = field(default_factory=list)
    round_videos: List[str] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"https://t.me/{self.channel}/{self.post_id}"

    @property
    def media_kind(self) -> str:
        if self.has_video:
            return "🎬 Video"
        if self.has_photo:
            return "🖼 Photo"
        if self.audios:
            return "🎵 Audio"
        return "📄 Media"


@dataclass
class TgPostSummary:
    """List / search me dikhne wala chhota post card."""
    channel: str
    post_id: str
    snippet: str = ""
    date_text: str = ""
    views: str = ""
    has_video: bool = False
    has_photo: bool = False
    reactions: str = ""

    @property
    def icon(self) -> str:
        if self.has_video:
            return "🎬"
        if self.has_photo:
            return "🖼"
        return "📝"

    @property
    def url(self) -> str:
        return f"https://t.me/{self.channel}/{self.post_id}"


@dataclass
class TgBulkResult:
    """Bulk (last N posts) download ka combined result."""
    channel: str
    items: List[MediaItem] = field(default_factory=list)
    posts_checked: int = 0
    posts_with_media: int = 0
    skipped: List[str] = field(default_factory=list)


@dataclass
class TgDownloadedStory:
    is_video: bool
    data: bytes
    caption: str = ""
    story_id: int = 0


# --------------------------------------------------------------------------- #
# Input helpers
# --------------------------------------------------------------------------- #
def classify_telegram_input(raw_text: str) -> Tuple[str, str, str]:
    """
    Telegram input classify karta hai:
      - ('tg_story', username, story_id) -> t.me/<user>/s/<id>
      - ('tg_post', channel, post_id)    -> t.me/<channel>/<post_id>
      - ('tg_profile', username, '')     -> @user, user, t.me/<user>, t.me/s/<user>
    """
    text = (raw_text or "").strip()
    if text.startswith("/"):
        parts = text.split(maxsplit=1)
        text = parts[1].strip() if len(parts) > 1 else ""
    if not text:
        raise TelegramFetchError("Kripya Telegram username ya `t.me/...` link bhejein!")

    m_url = re.search(
        r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/([^\s?#]+)",
        text,
        re.I,
    )
    if m_url:
        segs = [s for s in m_url.group(1).strip("/").split("/") if s]
        if not segs:
            raise TelegramFetchError("Invalid Telegram link!")

        # t.me/s/<channel>[/<post_id>]
        if segs[0].lower() == "s" and len(segs) >= 2:
            ch = segs[1].lstrip("@")
            if len(segs) >= 3 and segs[2].isdigit():
                return ("tg_post", ch.lower(), segs[2])
            return ("tg_profile", ch.lower(), "")

        # t.me/<username>/s/<story_id>
        if len(segs) >= 3 and segs[1].lower() == "s" and segs[2].isdigit():
            return ("tg_story", segs[0].lstrip("@").lower(), segs[2])

        # t.me/<channel>/<post_id>
        if len(segs) >= 2 and segs[1].isdigit():
            return ("tg_post", segs[0].lstrip("@").lower(), segs[1])

        cand = segs[0].lstrip("@")
        if cand.startswith("+") or cand.lower() == "joinchat":
            raise TelegramFetchError(
                "Private invite link (`t.me/+...`) se bina join kiye info nahi nikalti. "
                "Public username ya public post link bhejein."
            )
        if TG_USER_RE.match(cand):
            return ("tg_profile", cand.lower(), "")

    cand = text.lstrip("@").strip().strip("/")
    if TG_USER_RE.match(cand):
        return ("tg_profile", cand.lower(), "")

    raise TelegramFetchError(
        "Invalid Telegram username ya link! Example: `/tg durov` ya `https://t.me/durov/340`"
    )


def _strip_html(raw_html: str) -> str:
    txt = re.sub(r"<br\s*/?>", "\n", raw_html, flags=re.I)
    txt = re.sub(r"<[^>]+>", "", txt)
    return htmllib.unescape(txt).strip()


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _fmt_date(iso_ts: str) -> str:
    """`2025-05-01T14:43:07+00:00` -> `01 May 2025`."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso_ts or "")
    if not m:
        return ""
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    y, mo, d = m.group(1), int(m.group(2)), m.group(3)
    if not 1 <= mo <= 12:
        return ""
    return f"{d} {months[mo - 1]} {y}"


# --------------------------------------------------------------------------- #
# Service
# --------------------------------------------------------------------------- #
class TelegramMediaService:
    """Zero-login Telegram fetcher + optional Telethon MTProto story engine."""

    CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tg_mtproto.json")
    SESSION_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tg_mtproto")

    def __init__(self, cache_ttl: int = 120, *, timeout: int = 15, proxy: Optional[str] = None) -> None:
        self.cache_ttl = cache_ttl
        self.timeout = timeout
        self.proxy = (
            proxy or os.getenv("TG_PROXY") or os.getenv("HTTPS_PROXY") or None
        )
        self.api_id: Optional[int] = None
        self.api_hash: str = ""
        self.logged_in_label: Optional[str] = None
        self._load_config()
        # Pending interactive /tglogin state
        self._pending_client: Any = None
        self._pending_phone: str = ""
        self._pending_phone_hash: str = ""
        self._pending_api_id: Optional[int] = None
        self._pending_api_hash: str = ""
        self._cache: Dict[str, Tuple[float, Any]] = {}
        self._session = requests.Session()
        self._session.headers.update(
            {"User-Agent": TG_UA, "Accept-Language": "en-US,en;q=0.9"}
        )

    # ---------------------------------------------------------------- config
    def _load_config(self) -> None:
        env_id = (os.getenv("TG_API_ID") or "").strip()
        env_hash = (os.getenv("TG_API_HASH") or "").strip()
        if env_id.isdigit() and env_hash:
            self.api_id = int(env_id)
            self.api_hash = env_hash
        if os.path.exists(self.CONFIG_FILE):
            try:
                with open(self.CONFIG_FILE, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                if str(cfg.get("api_id", "")).isdigit() and cfg.get("api_hash"):
                    self.api_id = int(cfg["api_id"])
                    self.api_hash = str(cfg["api_hash"])
                    self.logged_in_label = cfg.get("user_label")
            except Exception:
                pass

    def _save_config(self, api_id: int, api_hash: str, user_label: str) -> None:
        self.api_id = api_id
        self.api_hash = api_hash
        self.logged_in_label = user_label
        try:
            with open(self.CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(
                    {"api_id": api_id, "api_hash": api_hash, "user_label": user_label},
                    f,
                    indent=2,
                )
            os.chmod(self.CONFIG_FILE, 0o600)
        except Exception as exc:
            logger.warning("Could not write tg_mtproto.json: %s", exc)

    @property
    def has_story_mtproto(self) -> bool:
        return bool(
            self.api_id
            and self.api_hash
            and os.path.exists(self.SESSION_PATH + ".session")
        )

    def mtproto_status(self) -> Dict[str, Any]:
        """Bot ke `/tgstatus` command ke liye chhota status dict."""
        return {
            "has_session": self.has_story_mtproto,
            "api_id": self.api_id or 0,
            "label": self.logged_in_label or "",
            "session_file": os.path.exists(self.SESSION_PATH + ".session"),
            "config_file": os.path.exists(self.CONFIG_FILE),
        }

    # ------------------------------------------------------------ http utils
    def _get(self, url: str, *, referer: str = "", tries: int = 2) -> requests.Response:
        """Simple GET with UA + retry (Telegram web ka koi WAF nahi hota)."""
        headers = {"User-Agent": TG_UA, "Accept-Language": "en-US,en;q=0.9"}
        if referer:
            headers["Referer"] = referer
        last: Optional[Exception] = None
        for attempt in range(tries):
            try:
                resp = self._session.get(
                    url, headers=headers, timeout=self.timeout, proxies=self._proxies()
                )
                if resp.status_code in (429, 500, 502, 503) and attempt < tries - 1:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                return resp
            except Exception as exc:
                last = exc
                if attempt < tries - 1:
                    time.sleep(0.6 * (attempt + 1))
        raise TelegramFetchError(f"Telegram se connect nahi ho paya. Thodi der baad try karein. ({last})")

    def _proxies(self) -> Optional[Dict[str, str]]:
        return {"http": self.proxy, "https": self.proxy} if self.proxy else None

    def _cached(self, key: str) -> Any:
        hit = self._cache.get(key)
        if hit and (time.time() - hit[0]) < self.cache_ttl:
            return hit[1]
        return None

    def _store(self, key: str, value: Any) -> Any:
        self._cache[key] = (time.time(), value)
        return value

    def clear_cache(self) -> None:
        self._cache.clear()

    def _avatar_bytes(self, url: str, max_bytes: int = 8 * 1024 * 1024) -> Optional[bytes]:
        """DP / channel photo bytes (telesco.pe original = asli HD)."""
        if not url.startswith("http") or "telegram.org/img/t_logo" in url:
            return None
        try:
            ir = self._get(url, referer="https://t.me/", tries=2)
            if ir.status_code == 200 and 500 < len(ir.content) <= max_bytes:
                return ir.content
        except Exception as exc:
            logger.debug("TG avatar download failed: %s", exc)
        return None

    # ------------------------------------------------------ profile (public)
    def get_public_profile(self, username: str) -> TgProfileResult:
        """
        Public user / channel / group / bot ka profile:
        HD DP (telesco.pe original), title, bio, links, subscribers/members/online, verified.
        """
        clean = (username or "").strip().lstrip("@").lower().strip("/")
        if not TG_USER_RE.match(clean):
            raise TelegramFetchError(
                f"`{username}` valid Telegram username nahi hai (4-32 chars, letters/digits/_)."
            )
        cached = self._cached(f"prof:{clean}")
        if cached is not None:
            return cached

        resp = self._get(f"https://t.me/{clean}")
        if resp.status_code != 200:
            raise TelegramFetchError(f"Telegram `@{clean}` open nahi ho paya (HTTP {resp.status_code}).")

        page = resp.text
        title_m = _RE_TITLE.search(page)
        if not title_m:
            raise TelegramFetchError(
                f"✈️ Telegram par `@{clean}` naam ka koi active public user/channel nahi mila!"
            )

        title = _strip_html(title_m.group(1))
        verified = 'class="verified-icon"' in page

        extra_m = _RE_EXTRA.search(page)
        extra = _squash(_strip_html(extra_m.group(1))) if extra_m else ""

        desc_m = _RE_DESC.search(page)
        bio = _strip_html(desc_m.group(1)) if desc_m else ""
        desc_html = desc_m.group(1) if desc_m else ""

        action_m = _RE_ACTION.search(page)
        action_text = _squash(_strip_html(action_m.group(1))) if action_m else ""
        context_m = _RE_CONTEXT.search(page)
        context_text = _squash(_strip_html(context_m.group(1))) if context_m else ""

        low_extra = extra.lower()
        is_ch_or_grp = (
            any(kw in low_extra for kw in ("subscriber", "member", "online"))
            or ("Preview channel" in page)
            or action_text.lower().startswith(("join", "view", "open"))
        )
        # kind detect: bot / channel / group / user
        if "bot" in title.lower() and ("start bot" in page.lower() or action_text.lower() == "start"):
            kind = "bot"
        elif "subscriber" in low_extra or "preview channel" in page.lower():
            kind = "channel"
        elif "member" in low_extra or "online" in low_extra:
            kind = "group"
        else:
            kind = "user"

        subscriber_text = ""
        online_text = ""
        online_m = re.search(r"([\d\s,.]+)\s*online", extra, re.I)
        if online_m:
            online_text = _squash(online_m.group(0))
        sub_m = re.search(r"([\d\s,.]+)\s*(subscribers?|members?)", extra, re.I)
        if sub_m:
            subscriber_text = _squash(sub_m.group(0))

        og_m = _RE_OG_IMAGE.search(page)
        img_url = htmllib.unescape(og_m.group(1)).strip() if og_m else ""
        avatar_bytes = self._avatar_bytes(img_url)

        # bio ke andar ke links (t.me/... ya external)
        links: List[str] = []
        for href in re.findall(r'href="(https?://[^"]+)"', desc_html):
            href = htmllib.unescape(href).strip()
            if href and href not in links and "t.me/" not in href:
                links.append(href)
        for href in re.findall(r'href="(https?://t\.me/[^"]+)"', page):
            href = htmllib.unescape(href).strip()
            if href not in links and not href.rstrip("/").endswith(clean):
                links.append(href)

        user_id = ""
        id_m = re.search(r'data-user-id="(\d+)"', page) or re.search(r'"peer_id":\s*"?(-?\d+)', page)
        if id_m:
            user_id = id_m.group(1)

        result = TgProfileResult(
            username=clean,
            title=title,
            bio=bio,
            extra_stats=extra,
            is_verified=verified,
            is_channel_or_group=is_ch_or_grp,
            avatar_bytes=avatar_bytes,
            avatar_url=img_url,
            kind=kind,
            user_id=user_id,
            subscriber_text=subscriber_text,
            online_text=online_text,
            context_text=context_text or action_text,
            links=links[:6],
            description_html=desc_html[:4000],
        )
        return self._store(f"prof:{clean}", result)

    # ------------------------------------------------- channel info (/s/..)
    def get_channel_info(self, username: str) -> TgChannelInfo:
        """
        `t.me/s/<channel>` se channel ka detailed info: title, description,
        subscribers/photos/videos/files/links counters, verified, HD photo.
        """
        clean = (username or "").strip().lstrip("@").lower().strip("/")
        cached = self._cached(f"chinfo:{clean}")
        if cached is not None:
            return cached

        resp = self._get(f"https://t.me/s/{clean}")
        if resp.status_code != 200:
            raise TelegramFetchError(
                f"`@{clean}` ka public channel preview nahi mila — username galat hai "
                "ya ye private channel/group hai."
            )
        page = resp.text
        if "tgme_channel_info" not in page and "tgme_page_title" not in page:
            raise TelegramFetchError(f"`@{clean}` koi public channel nahi hai.")

        title = ""
        title_m = re.search(
            r'class="tgme_channel_info_header_title"[^>]*>\s*<span[^>]*>(.*?)</span>', page, re.S
        ) or _RE_TITLE.search(page)
        if title_m:
            title = _strip_html(title_m.group(1))

        desc_m = re.search(r'class="tgme_channel_info_description"[^>]*>(.*?)</div>', page, re.S)
        description = _strip_html(desc_m.group(1)) if desc_m else ""

        counts: Dict[str, str] = {}
        for value, ctype in _RE_COUNTER.findall(page):
            counts[_squash(ctype).lower()] = _squash(value)

        photo_m = re.search(
            r'class="tgme_page_photo_image[^"]*"[^>]*>\s*<img src="([^"]+)"', page, re.S
        )
        avatar_url = htmllib.unescape(photo_m.group(1)) if photo_m else ""
        if not avatar_url:
            og_m = _RE_OG_IMAGE.search(page)
            avatar_url = htmllib.unescape(og_m.group(1)) if og_m else ""

        preview_m = re.search(r'class="tgme_channel_info_header_extra"[^>]*>(.*?)</div>', page, re.S)
        preview_text = _squash(_strip_html(preview_m.group(1))) if preview_m else ""

        info = TgChannelInfo(
            username=clean,
            title=title or clean,
            description=description,
            is_verified='class="verified-icon"' in page,
            counts=counts,
            avatar_url=avatar_url,
            avatar_bytes=self._avatar_bytes(avatar_url),
            preview_text=preview_text,
        )
        return self._store(f"chinfo:{clean}", info)

    # ------------------------------------------------------ post parsing core
    @staticmethod
    def _parse_post_block(block: str, channel: str, post_id: str) -> TgPostMedia:
        """Ek `tgme_widget_message` HTML block -> TgPostMedia (photo/video/audio/document)."""
        cap_m = _RE_POST_TEXT.search(block)
        caption = _strip_html(cap_m.group(1)) if cap_m else ""

        views_m = _RE_POST_VIEWS.search(block)
        views = _strip_html(views_m.group(1)) if views_m else ""

        date_m = _RE_POST_DATE.search(block)
        date_text = _fmt_date(date_m.group(1)) if date_m else ""

        author_m = _RE_POST_AUTHOR.search(block)
        author_sign = _strip_html(author_m.group(1)) if author_m else ""

        fwd_m = _RE_POST_FORWARDS.search(block)
        forwarded_from = _strip_html(fwd_m.group(1)) if fwd_m else ""

        reactions = " ".join(
            _squash(_strip_html(r)) for r in _RE_REACTION.findall(block) if _strip_html(r).strip()
        )[:40]

        items: List[MediaItem] = []
        seen: set = set()

        videos = _RE_VIDEO_SRC.findall(block) + _RE_ROUND_VIDEO.findall(block)
        for v_url in videos:
            u = htmllib.unescape(v_url).strip()
            if u.startswith("http") and u not in seen:
                seen.add(u)
                items.append(MediaItem(is_video=True, media_url=u, shortcode=post_id))

        for p_m in _RE_PHOTO_WRAP.finditer(block):
            u = htmllib.unescape(p_m.group(1)).strip()
            if u.startswith("http") and u not in seen:
                seen.add(u)
                items.append(MediaItem(is_video=False, media_url=u, shortcode=post_id))

        audios = [
            htmllib.unescape(a).strip()
            for a in _RE_AUDIO.findall(block)
            if htmllib.unescape(a).strip().startswith("http")
        ]

        return TgPostMedia(
            channel=channel,
            post_id=post_id,
            caption=caption,
            views=views,
            items=items,
            date_text=date_text,
            author_sign=author_sign,
            forwarded_from=forwarded_from,
            reactions=reactions,
            has_video=any(i.is_video for i in items),
            has_photo=any(not i.is_video for i in items),
            audios=audios[:5],
            round_videos=_RE_ROUND_VIDEO.findall(block)[:3],
        )

    def download_channel_post(self, channel: str, post_id: str) -> TgPostMedia:
        """Ek public channel post ka saara media (photo/video/voice) + metadata."""
        clean = (channel or "").strip().lstrip("@").lower()
        pid = str(post_id).strip()
        if not TG_USER_RE.match(clean) or not TG_POST_ID_RE.match(pid):
            raise TelegramFetchError("Post link galat hai. Example: `https://t.me/telegram/459`")

        resp = self._get(
            f"https://t.me/{clean}/{pid}?embed=1&mode=tme",
            referer=f"https://t.me/{clean}/{pid}",
        )
        if resp.status_code != 200 or "tgme_widget_message_error" in resp.text:
            raise TelegramFetchError(
                f"Post `t.me/{clean}/{pid}` nahi mili ya private group mein hai."
            )

        page = resp.text
        # embed page me poora message block hota hai; full page par bhi try karo
        block = page
        post = self._parse_post_block(block, clean, pid)

        if not post.items and not post.audios:
            # fallback: normal (non-embed) page se dobara
            alt = self._get(f"https://t.me/{clean}/{pid}", referer="https://t.me/")
            if alt.status_code == 200:
                post = self._parse_post_block(alt.text, clean, pid)

        if not post.items and not post.audios:
            raise TelegramFetchError(
                f"`t.me/{clean}/{pid}` mein koi downloadable photo/video/audio nahi hai "
                "(text-only post, ya file 50MB+ web preview ke bahar hai)."
            )
        return post

    # --------------------------------------------------- channel post listing
    def _parse_post_blocks(self, page: str, channel: str, limit: int) -> List[TgPostSummary]:
        out: List[TgPostSummary] = []
        for blk in reversed(page.split('data-post="')[1:]):
            ref = blk.split('"', 1)[0]
            if "/" not in ref:
                continue
            pid = ref.split("/", 1)[1].strip()
            if not TG_POST_ID_RE.match(pid):
                continue
            has_vid = bool(_RE_VIDEO_SRC.search(blk)) or "tgme_widget_message_video" in blk
            has_pic = bool(_RE_PHOTO_WRAP.search(blk))
            cap_m = _RE_POST_TEXT.search(blk)
            snip = _squash(_strip_html(cap_m.group(1)))[:70] if cap_m else ""
            views_m = _RE_POST_VIEWS.search(blk)
            date_m = _RE_POST_DATE.search(blk)
            reactions = " ".join(
                _squash(_strip_html(r)) for r in _RE_REACTION.findall(blk) if _strip_html(r).strip()
            )[:20]
            out.append(
                TgPostSummary(
                    channel=channel,
                    post_id=pid,
                    snippet=snip or f"Post #{pid}",
                    date_text=_fmt_date(date_m.group(1)) if date_m else "",
                    views=_strip_html(views_m.group(1)) if views_m else "",
                    has_video=has_vid,
                    has_photo=has_pic,
                    reactions=reactions,
                )
            )
            if len(out) >= limit:
                break
        return out

    def get_recent_channel_posts(self, channel: str, limit: int = 8) -> List[Dict[str, str]]:
        """
        `https://t.me/s/<channel>` se recent posts.
        Purane callers ke liye `List[Dict]` hi return karta hai (post_id, icon, snippet)
        plus extra keys: date, views, has_video, has_photo, url.
        """
        clean = (channel or "").strip().lstrip("@").lower()
        summaries = self.get_channel_posts(clean, limit=limit)
        return [
            {
                "post_id": s.post_id,
                "icon": s.icon,
                "snippet": s.snippet[:40] or f"Post #{s.post_id}",
                "date": s.date_text,
                "views": s.views,
                "has_video": "1" if s.has_video else "",
                "has_photo": "1" if s.has_photo else "",
                "url": s.url,
            }
            for s in summaries
        ]

    def get_channel_posts(
        self, channel: str, limit: int = 8, *, media_only: bool = True
    ) -> List[TgPostSummary]:
        """Channel ke recent posts (default: sirf jinme photo/video hai)."""
        clean = (channel or "").strip().lstrip("@").lower()
        if not TG_USER_RE.match(clean):
            raise TelegramFetchError(f"`{channel}` valid channel username nahi hai.")
        cache_key = f"posts:{clean}:{limit}:{int(media_only)}"
        cached = self._cached(cache_key)
        if cached is not None:
            return cached

        resp = self._get(f"https://t.me/s/{clean}")
        if resp.status_code != 200:
            raise TelegramFetchError(
                f"`@{clean}` ka public channel preview nahi mila (private channel ya galat username)."
            )
        pool = self._parse_post_blocks(resp.text, clean, limit * 4 if media_only else limit)
        if media_only:
            pool = [p for p in pool if p.has_video or p.has_photo]
        return self._store(cache_key, pool[:limit])

    def search_channel_posts(
        self, channel: str, query: str, limit: int = 10
    ) -> Tuple[str, List[TgPostSummary]]:
        """
        Public channel ke andar keyword se post search (`t.me/s/<ch>?q=...`).
        Returns (channel_title, posts).
        """
        clean = (channel or "").strip().lstrip("@").lower()
        q = (query or "").strip()
        if not TG_USER_RE.match(clean):
            raise TelegramFetchError(f"`{channel}` valid channel username nahi hai.")
        if len(q) < 2:
            raise TelegramFetchError("Search ke liye kam se kam 2 letters ka keyword bhejein.")

        resp = self._get(f"https://t.me/s/{clean}?q={requests.utils.quote(q)}")
        if resp.status_code != 200:
            raise TelegramFetchError(
                f"`@{clean}` me search nahi ho paya — channel public nahi hai ya keyword galat."
            )
        page = resp.text
        if "tgme_channel_info" not in page and "tgme_widget_message" not in page:
            raise TelegramFetchError(f"`@{clean}` public channel nahi hai (search sirf public channels me chalta hai).")

        title_m = re.search(
            r'class="tgme_channel_info_header_title"[^>]*>\s*<span[^>]*>(.*?)</span>', page, re.S
        )
        title = _strip_html(title_m.group(1)) if title_m else clean

        posts = self._parse_post_blocks(page, clean, limit)
        posts = [p for p in posts if p.has_video or p.has_photo or p.snippet]
        if not posts:
            raise TelegramFetchError(
                f"`@{clean}` me **{q}** ke liye koi post nahi mili. Doosra keyword try karein."
            )
        return title, posts

    def download_channel_posts(self, channel: str, limit: int = 5) -> TgBulkResult:
        """
        Bulk: channel ke last N media posts ka **saara** media ek call me.
        (Bot isse "📥 Bulk Download" button chalata hai.)
        """
        clean = (channel or "").strip().lstrip("@").lower()
        posts = self.get_channel_posts(clean, limit=limit, media_only=True)
        result = TgBulkResult(channel=clean, posts_checked=len(posts))
        seen: set = set()
        for p in posts:
            try:
                media = self.download_channel_post(clean, p.post_id)
            except TelegramFetchError as exc:
                result.skipped.append(f"#{p.post_id}: {str(exc)[:60]}")
                continue
            before = len(result.items)
            for item in media.items:
                if item.media_url in seen:
                    continue
                seen.add(item.media_url)
                result.items.append(item)
            if len(result.items) > before:
                result.posts_with_media += 1
        if not result.items:
            raise TelegramFetchError(
                f"`@{clean}` ke last {limit} posts me koi downloadable media nahi mila."
            )
        return result

    # ------------------------------------------------------------------
    # Optional Telethon MTProto Setup & Story / Highlight Downloader
    # ------------------------------------------------------------------

    async def start_mtproto_login(self, api_id: int, api_hash: str, phone: str) -> None:
        from telethon import TelegramClient

        if self._pending_client:
            try:
                await self._pending_client.disconnect()
            except Exception:
                pass

        client = TelegramClient(self.SESSION_PATH, api_id, api_hash)
        await client.connect()
        sent = await client.send_code_request(phone)
        self._pending_client = client
        self._pending_phone = phone
        self._pending_phone_hash = sent.phone_code_hash
        self._pending_api_id = api_id
        self._pending_api_hash = api_hash

    async def verify_mtproto_otp(self, code: str) -> Tuple[str, str]:
        """Returns ('ok', user_label) or ('need_2fa', '')."""
        from telethon.errors import SessionPasswordNeededError

        if not self._pending_client:
            raise TelegramFetchError("Koi active `/tglogin` process nahi mila. Dobara `/tglogin` karein.")
        try:
            me = await self._pending_client.sign_in(
                phone=self._pending_phone,
                code=code.strip().replace(" ", "").replace("-", ""),
                phone_code_hash=self._pending_phone_hash,
            )
        except SessionPasswordNeededError:
            return ("need_2fa", "")
        except Exception as exc:
            raise TelegramFetchError(f"OTP verify nahi ho paya: {exc}") from exc

        label = f"@{me.username}" if getattr(me, "username", None) else str(me.first_name or me.id)
        assert self._pending_api_id is not None
        self._save_config(self._pending_api_id, self._pending_api_hash, label)
        await self._pending_client.disconnect()
        self._pending_client = None
        return ("ok", label)

    async def verify_mtproto_2fa(self, password: str) -> str:
        if not self._pending_client:
            raise TelegramFetchError("Koi active `/tglogin` process nahi mila.")
        try:
            me = await self._pending_client.sign_in(password=password)
        except Exception as exc:
            raise TelegramFetchError(f"2FA password galat ya error: {exc}") from exc

        label = f"@{me.username}" if getattr(me, "username", None) else str(me.first_name or me.id)
        assert self._pending_api_id is not None
        self._save_config(self._pending_api_id, self._pending_api_hash, label)
        await self._pending_client.disconnect()
        self._pending_client = None
        return label

    async def logout_mtproto(self) -> bool:
        """MTProto session + config delete (stories access band, zero-login features chalte rahenge)."""
        removed = False
        if self._pending_client:
            try:
                await self._pending_client.disconnect()
            except Exception:
                pass
            self._pending_client = None
        try:
            from telethon import TelegramClient

            if self.has_story_mtproto and self.api_id and self.api_hash:
                client = TelegramClient(self.SESSION_PATH, self.api_id, self.api_hash)
                await client.connect()
                try:
                    await client.log_out()
                except Exception:
                    pass
                await client.disconnect()
        except Exception as exc:
            logger.debug("MTProto logout best-effort failed: %s", exc)
        for path in (self.SESSION_PATH + ".session", self.SESSION_PATH + ".session-journal", self.CONFIG_FILE):
            try:
                if os.path.exists(path):
                    os.remove(path)
                    removed = True
            except Exception:
                pass
        self.api_id = None
        self.api_hash = ""
        self.logged_in_label = None
        return removed

    async def _story_client(self):
        from telethon import TelegramClient

        client = TelegramClient(self.SESSION_PATH, self.api_id, self.api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            raise TelegramFetchError(
                "Telegram MTProto session expire ho gaya. `/tglogin` dobara karein."
            )
        return client

    async def fetch_stories_mtproto(
        self,
        username: str,
        pinned: bool = False,
        story_id: Optional[int] = None,
        limit: int = 10,
    ) -> List[TgDownloadedStory]:
        """Download active Telegram Stories ya Pinned Highlights (MTProto)."""
        if not self.has_story_mtproto or not self.api_id:
            raise TelegramFetchError(
                "Telegram Stories download karne ke liye pehle `/tglogin` se MTProto connect karein!"
            )

        from telethon.tl.functions import stories as tl_stories
        from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto

        clean = username.strip().lstrip("@")
        out: List[TgDownloadedStory] = []
        client = await self._story_client()
        try:
            entity = await client.get_entity(clean)
            if story_id is not None:
                res = await client(tl_stories.GetStoriesByIDRequest(peer=entity, id=[story_id]))
                story_items = getattr(res, "stories", []) or []
            elif pinned:
                res = await client(
                    tl_stories.GetPinnedStoriesRequest(peer=entity, offset_id=0, limit=limit)
                )
                story_items = getattr(res, "stories", []) or []
            else:
                res = await client(tl_stories.GetPeerStoriesRequest(peer=entity))
                peer_stories = getattr(res, "stories", None)
                story_items = getattr(peer_stories, "stories", []) if peer_stories else []

            out = await self._download_story_items(client, story_items, limit)
        finally:
            await client.disconnect()

        return out

    async def _download_story_items(self, client, story_items, limit: int) -> List[TgDownloadedStory]:
        from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto

        out: List[TgDownloadedStory] = []
        for st in list(story_items)[:limit]:
            media = getattr(st, "media", None)
            if not media:
                continue
            is_vid = isinstance(media, MessageMediaDocument)
            if not (is_vid or isinstance(media, MessageMediaPhoto)):
                continue
            buf = io.BytesIO()
            try:
                await client.download_media(media, file=buf)
            except Exception as exc:
                logger.debug("story %s download failed: %s", getattr(st, "id", "?"), exc)
                continue
            raw = buf.getvalue()
            if len(raw) > 400:
                out.append(
                    TgDownloadedStory(
                        is_video=is_vid,
                        data=raw,
                        caption=str(getattr(st, "caption", "") or ""),
                        story_id=int(getattr(st, "id", 0) or 0),
                    )
                )
        return out

    async def fetch_all_highlights(self, username: str, limit: int = 60) -> List[TgDownloadedStory]:
        """
        Ek user ke **saare** pinned highlights (pagination ke saath), na sirf pehle 10.
        Snapchat ke "Send All" jaisa TG-only feature.
        """
        if not self.has_story_mtproto or not self.api_id:
            raise TelegramFetchError(
                "Highlights download karne ke liye pehle `/tglogin` se MTProto connect karein!"
            )
        from telethon.tl.functions import stories as tl_stories

        clean = username.strip().lstrip("@")
        collected: List[TgDownloadedStory] = []
        client = await self._story_client()
        try:
            entity = await client.get_entity(clean)
            offset_id = 0
            while len(collected) < limit:
                res = await client(
                    tl_stories.GetPinnedStoriesRequest(
                        peer=entity, offset_id=offset_id, limit=min(20, limit - len(collected))
                    )
                )
                items = getattr(res, "stories", []) or []
                if not items:
                    break
                got = await self._download_story_items(
                    client, items, limit - len(collected)
                )
                collected.extend(got)
                offset_id = int(getattr(items[-1], "id", 0) or 0)
                if len(items) < 20 or not offset_id:
                    break
        finally:
            await client.disconnect()
        return collected[:limit]

    async def story_counts(self, username: str) -> Dict[str, int]:
        """Kitni active stories / highlights hain (download kiye bina) — UI me dikhane ke liye."""
        if not self.has_story_mtproto or not self.api_id:
            return {"active": 0, "pinned": 0}
        from telethon.tl.functions import stories as tl_stories

        clean = username.strip().lstrip("@")
        client = await self._story_client()
        active = pinned = 0
        try:
            entity = await client.get_entity(clean)
            try:
                res = await client(tl_stories.GetPeerStoriesRequest(peer=entity))
                peer = getattr(res, "stories", None)
                active = len(getattr(peer, "stories", []) or []) if peer else 0
            except Exception:
                active = 0
            try:
                res2 = await client(
                    tl_stories.GetPinnedStoriesRequest(peer=entity, offset_id=0, limit=100)
                )
                pinned = len(getattr(res2, "stories", []) or [])
            except Exception:
                pinned = 0
        finally:
            await client.disconnect()
        return {"active": active, "pinned": pinned}


# --------------------------------------------------------------------------- #
# CLI self-test:  python3 telegram_service.py <user-or-link> [--posts 5] [--search q]
# --------------------------------------------------------------------------- #
def _main() -> None:  # pragma: no cover
    import argparse

    parser = argparse.ArgumentParser(description="Telegram service self-test")
    parser.add_argument("target", nargs="?", default="", help="@user / t.me link / post link")
    parser.add_argument("--posts", type=int, default=0, help="channel ke last N posts list karo")
    parser.add_argument("--bulk", type=int, default=0, help="last N posts ka saara media count karo")
    parser.add_argument("--search", default="", help="channel ke andar keyword search")
    parser.add_argument("--stats", action="store_true", help="channel info + counters")
    parser.add_argument("--status", action="store_true", help="MTProto session status")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if os.getenv("TG_DEBUG") else logging.WARNING)
    svc = TelegramMediaService()

    if args.status or not args.target:
        print("✈️ Telegram service status")
        print(f"   MTProto session : {'✅ connected' if svc.has_story_mtproto else '❌ none (/tglogin)'}")
        print(f"   api_id          : {svc.api_id or '—'}")
        print(f"   logged in as    : {svc.logged_in_label or '—'}")
        print(f"   proxy           : {svc.proxy or '—'}")
        print(f"   cache ttl       : {svc.cache_ttl}s")
        if not args.target:
            return

    kind, v1, v2 = classify_telegram_input(args.target)
    print(f"→ input kind={kind} channel={v1} post={v2 or '—'}")

    if kind == "tg_profile":
        prof = svc.get_public_profile(v1)
        print(f"{prof.kind_icon} {prof.title} (@{prof.username}) {'☑️' if prof.is_verified else ''}")
        print(f"   kind={prof.kind} | {prof.extra_stats or '—'}")
        if prof.online_text:
            print(f"   online: {prof.online_text}")
        if prof.bio:
            print(f"   bio: {prof.bio[:150]!r}")
        if prof.links:
            print(f"   links: {prof.links}")
        print(f"   avatar: {len(prof.avatar_bytes or b'')}B | url={prof.avatar_url[:60]}")
        if args.stats or args.posts:
            try:
                info = svc.get_channel_info(v1)
                print(f"   📊 {info.title} | {info.counts}")
                if info.description:
                    print(f"   desc: {info.description[:120]!r}")
            except TelegramFetchError as exc:
                print(f"   📊 channel info: {exc}")
        if args.posts:
            for p in svc.get_channel_posts(v1, limit=args.posts):
                print(f"   {p.icon} #{p.post_id} {p.date_text:>12} {p.views:>9}  {p.snippet[:52]}")
        if args.search:
            title, posts = svc.search_channel_posts(v1, args.search, limit=10)
            print(f"   🔎 {title}: {len(posts)} results for {args.search!r}")
            for p in posts:
                print(f"      {p.icon} #{p.post_id} {p.date_text:>12} {p.snippet[:50]}")
        if args.bulk:
            bulk = svc.download_channel_posts(v1, limit=args.bulk)
            print(f"   📥 bulk: {len(bulk.items)} media from {bulk.posts_with_media}/{bulk.posts_checked} posts")
            for item in bulk.items[:10]:
                print(f"      {'🎬' if item.is_video else '🖼'} {item.media_url[:80]}")
        return

    if kind == "tg_post":
        post = svc.download_channel_post(v1, v2)
        print(f"📢 @{post.channel} #{post.post_id} | {post.media_kind} | {post.date_text} | 👁 {post.views}")
        print(f"   items={len(post.items)} audios={len(post.audios)} reactions={post.reactions!r}")
        if post.caption:
            print(f"   caption: {post.caption[:150]!r}")
        for item in post.items[:10]:
            print(f"   {'🎬' if item.is_video else '🖼'} {item.media_url[:90]}")
        return

    print(f"🎬 story link detected: @{v1} story #{v2} (MTProto chahiye — /tglogin)")


if __name__ == "__main__":  # pragma: no cover
    _main()
