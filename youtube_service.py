"""
YouTube Downloader Service (Video / Shorts / Live / Channel / Playlist)
=======================================================================
Zero-login fetcher + downloader for YouTube, repo ke baaki services
(`instagram_service`, `snapchat_service`, `telegram_service`) ke same contract par:

    from youtube_service import YouTubeError, YouTubeService, parse_youtube_input
    yt = YouTubeService()
    info = yt.get_video("https://youtu.be/aqz-KE-bpKQ")

2026 LAYOUT NOTES (kyun naive scraping kaam nahi karta)
-------------------------------------------------------
1. Watch page ka basic data `ytInitialData` me aata hai, aur uske andar
   `contents.twoColumnWatchNextResults.results.results.contents[]` me
   `videoPrimaryInfoRenderer` (title/views/date) + `videoSecondaryInfoRenderer`
   (owner/description) hote hain. `ytInitialData` ko regex se nahi, JSON
   `raw_decode` se nikalna padta hai — uske andar `}` / `]` / `;` bhare hote hain.
2. Channel page ka header ab `header.pageHeaderRenderer.content.pageHeaderViewModel`
   hai (`c4TabbedHeaderRenderer` gaya). Ise se title/avatar/handle/a11y-verified milta
   hai; clean numbers (subscribers/videos/views/country/joined) `/about` page ke
   `aboutChannelViewModel` se aate hain — wahi "533M subscribers" jaisa saaf text deta hai.
3. Channel ke video cards ab `lockupViewModel` hain (`videoRenderer` nahi), shorts
   ke `shortsLockupViewModel` (`entityId` = shorts-shelf-item-<id>).
4. **Bot-check**: datacenter IP par InnerTube `player` "Sign in to confirm you're not
   a bot" (LOGIN_REQUIRED) deta hai aur `streamingData` khaali hota hai. Isliye:
     • downloads `yt-dlp` se hote hain (cookies + player-client tricks support),
     • `YT_COOKIES_FILE` (browser se export kiya `cookies.txt`) set karo to 100% chalega,
     • ya `YT_PROXY` (residential proxy) lagao.
   Metadata (title/views/channel/thumbnail) bot-check ke bina bhi milta hai.
5. Telegram Bot API ka upload limit 50MB hai, isliye `download_video_bytes(max_bytes=...)`
   limit cross hone par `VideoTooLargeError` raise karta hai jisme `direct_url` hota hai —
   bot usse "📥 Download Full HD" button bana sakta hai (repo ke baaki handlers jaisa).
"""

from __future__ import annotations

import base64
import http.cookiejar
import json
import logging
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

import requests

from instagram_service import InstagramFetchError, MediaItem

try:  # optional: Chrome TLS impersonation (YouTube ke WAF ke liye best)
    from curl_cffi import requests as _curl_requests  # type: ignore
except Exception:  # pragma: no cover
    _curl_requests = None

try:  # optional but strongly recommended: asli download engine
    import yt_dlp  # type: ignore
    from yt_dlp.utils import DownloadError as _YtDlpError  # type: ignore
except Exception:  # pragma: no cover
    yt_dlp = None

    class _YtDlpError(Exception):  # type: ignore
        """Fallback stub jab yt-dlp installed na ho."""


class _YdlSilentLogger:
    """yt-dlp apni ERROR lines stdout par nahi chhode (bot logs clean rahein)."""

    def debug(self, msg: str) -> None:  # noqa: D102
        pass

    def info(self, msg: str) -> None:  # noqa: D102
        pass

    def warning(self, msg: str) -> None:  # noqa: D102
        pass

    def error(self, msg: str) -> None:  # noqa: D102
        logger.debug("yt-dlp: %s", msg)


logger = logging.getLogger(__name__)

YT_HOST = "https://www.youtube.com"
YT_INNERTUBE_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
YT_OEMBED = "https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid}&format=json"
YT_THUMB = "https://i.ytimg.com/vi/{vid}/maxresdefault.jpg"
YT_THUMB_FALLBACK = "https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
YT_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
HANDLE_RE = re.compile(r"^@?[A-Za-z0-9._-]{3,30}$")
PLAYLIST_ID_RE = re.compile(r"^(?:PL|UU|LL|FL|OL|RD|WL)[A-Za-z0-9_-]{10,60}$")

VIDEO_URL_PATTERNS = (
    r"(?:youtube\.com/watch\?(?:[^#\s]*&)?v=)([A-Za-z0-9_-]{11})",
    r"(?:youtu\.be/)([A-Za-z0-9_-]{11})",
    r"(?:youtube\.com/shorts/)([A-Za-z0-9_-]{11})",
    r"(?:youtube\.com/live/)([A-Za-z0-9_-]{11})",
    r"(?:youtube\.com/embed/)([A-Za-z0-9_-]{11})",
    r"(?:youtube\.com/v/)([A-Za-z0-9_-]{11})",
    r"(?:music\.youtube\.com/watch\?(?:[^#\s]*&)?v=)([A-Za-z0-9_-]{11})",
)
CHANNEL_URL_PATTERNS = (
    r"youtube\.com/@([A-Za-z0-9._-]{3,30})",
    r"youtube\.com/c/([A-Za-z0-9._-]{3,30})",
    r"youtube\.com/user/([A-Za-z0-9._-]{3,30})",
    r"youtube\.com/channel/(UC[A-Za-z0-9_-]{22})",
)
# Channel ke "Playlists" tab ka InnerTube browse params (YouTube har channel ke liye same rakhta hai)
CHANNEL_PLAYLISTS_PARAMS = "EglwbGF5bGlzdHPyBgoKCEIGCgIQaCIA"

# cookies.txt auto-detect locations (env var set na ho to yahan dhoonda jata hai)
COOKIE_AUTODETECT_PATHS = (
    "cookies.txt",
    "youtube_cookies.txt",
    "yt_cookies.txt",
    "www.youtube.com_cookies.txt",
    "cookies/youtube.txt",
    "cookies/cookies.txt",
    "data/cookies.txt",
)

# bot-check par yt-dlp ke player-client combos (retry me use hote hain)
PLAYER_CLIENT_FALLBACKS = (
    "tv_simply,web_safari",
    "android_vr,ios",
    "mweb,web_embedded",
)

PLAYLIST_URL_PATTERNS = (
    r"[?&]list=([A-Za-z0-9_-]{12,60})",
    r"youtube\.com/playlist\?[^#\s]*list=([A-Za-z0-9_-]{12,60})",
)

# Quality presets -> max height (None = best available)
QUALITY_HEIGHTS: Dict[str, Optional[int]] = {
    "144": 144, "144p": 144,
    "240": 240, "240p": 240,
    "360": 360, "360p": 360,
    "480": 480, "480p": 480,
    "720": 720, "720p": 720, "hd": 720,
    "1080": 1080, "1080p": 1080, "fullhd": 1080, "fhd": 1080,
    "1440": 1440, "1440p": 1440, "2k": 1440,
    "2160": 2160, "2160p": 2160, "4k": 2160,
    "best": None, "max": None, "highest": None,
    "audio": 0, "mp3": 0, "m4a": 0,
}

_JSON_DECODER = json.JSONDecoder()


# --------------------------------------------------------------------------- #
# Errors (repo pattern: base error = InstagramFetchError se derive)
# --------------------------------------------------------------------------- #
class YouTubeError(InstagramFetchError):
    """User-friendly YouTube fetch/download error."""


class InvalidYouTubeInputError(YouTubeError):
    """Input valid YouTube URL / ID / handle nahi hai."""


class VideoNotFoundError(YouTubeError):
    """Video private, removed ya galat ID."""


class VideoBlockedError(YouTubeError):
    """YouTube ne bot-check / age-gate / region block lagaya hai."""


class VideoTooLargeError(YouTubeError):
    """Media Telegram limit se badi hai — `direct_url` button ke liye use karein."""

    def __init__(self, message: str, direct_url: str = "", size: Optional[int] = None) -> None:
        super().__init__(message)
        self.direct_url = direct_url
        self.size = size


class ChannelNotFoundError(YouTubeError):
    """Channel/handle exist nahi karta."""


# --------------------------------------------------------------------------- #
# Dataclasses
# --------------------------------------------------------------------------- #
@dataclass
class VideoFormat:
    """Ek single downloadable stream (progressive ya adaptive)."""
    itag: str
    ext: str = "mp4"
    quality_label: str = ""
    height: Optional[int] = None
    fps: Optional[int] = None
    has_video: bool = True
    has_audio: bool = False
    filesize: Optional[int] = None
    url: str = ""
    mime_type: str = ""


@dataclass
class VideoInfo:
    """Video / Shorts / Live ka poora metadata + available formats."""
    video_id: str
    title: str = ""
    author: str = ""
    channel_id: str = ""
    channel_handle: str = ""
    duration: Optional[int] = None
    view_count: Optional[int] = None
    like_count: Optional[int] = None
    upload_date: str = ""
    description: str = ""
    thumbnail_url: str = ""
    thumbnail_bytes: bytes = b""
    is_shorts: bool = False
    is_live: bool = False
    formats: List[VideoFormat] = field(default_factory=list)
    stream_available: bool = False
    blocked_reason: str = ""
    engine: str = ""

    @property
    def url(self) -> str:
        return f"{YT_HOST}/watch?v={self.video_id}"

    @property
    def short_url(self) -> str:
        return f"https://youtu.be/{self.video_id}"

    @property
    def duration_text(self) -> str:
        return _fmt_duration(self.duration)

    @property
    def quality_labels(self) -> List[str]:
        """
        UI buttons ke liye standard unique labels (360p / 720p / 1080p ...).
        Height se banate hain kyunki YouTube ke raw labels `2160p60`, `3840x2160`
        jaise aate hain jo button/quality match ke liye theek nahi.
        """
        heights = sorted(
            {int(f.height) for f in self.formats if f.has_video and f.height},
            reverse=True,
        )
        standard = [h for h in heights if h in (2160, 1440, 1080, 720, 480, 360, 240, 144)]
        if not standard:  # unusual heights -> unke labels hi dikha do
            return [f.quality_label for f in self.formats if f.has_video and f.quality_label][:6]
        return [f"{h}p" for h in standard]

    def as_media_item(self) -> MediaItem:
        """Thumbnail ko repo ke MediaItem shape me (albums/backup ke liye)."""
        return MediaItem(is_video=False, media_url=self.thumbnail_url, thumbnail_url=self.thumbnail_url,
                         shortcode=self.video_id, taken_at=None)


@dataclass
class ChannelInfo:
    """YouTube channel / creator profile."""
    channel_id: str
    title: str = ""
    handle: str = ""
    description: str = ""
    country: str = ""
    joined_date: str = ""
    subscriber_text: str = ""
    subscriber_count: Optional[int] = None
    video_count: Optional[int] = None
    view_count: Optional[int] = None
    is_verified: bool = False
    avatar_url: str = ""
    avatar_bytes: bytes = b""
    banner_url: str = ""
    banner_bytes: Optional[bytes] = None
    playlists: List["PlaylistSummary"] = field(default_factory=list)
    playlist_count: Optional[int] = None

    @property
    def url(self) -> str:
        if self.handle:
            return f"{YT_HOST}/{self.handle}"
        return f"{YT_HOST}/channel/{self.channel_id}"


@dataclass
class VideoSummary:
    """Channel / playlist listing ka ek card."""
    video_id: str
    title: str = ""
    view_text: str = ""
    published_text: str = ""
    duration_text: str = ""
    thumbnail_url: str = ""
    is_short: bool = False

    @property
    def url(self) -> str:
        return f"https://youtu.be/{self.video_id}"


@dataclass
class PlaylistSummary:
    """Channel ke playlists tab ka ek card (kaun si playlist, kitne videos)."""
    playlist_id: str
    title: str = ""
    video_count: Optional[int] = None
    video_count_text: str = ""
    thumbnail_url: str = ""
    author: str = ""
    is_podcast: bool = False

    @property
    def url(self) -> str:
        return f"{YT_HOST}/playlist?list={self.playlist_id}"

    @property
    def count_text(self) -> str:
        if self.video_count is not None:
            return f"{self.video_count} videos"
        return self.video_count_text or "?"


@dataclass
class PlaylistInfo:
    """Playlist ka basic info + first N videos."""
    playlist_id: str
    title: str = ""
    author: str = ""
    video_count: Optional[int] = None
    videos: List[VideoSummary] = field(default_factory=list)


@dataclass
class DownloadResult:
    """Downloaded media bytes + metadata (bot ko direct send karne ke liye)."""
    data: bytes
    filename: str
    video_id: str
    title: str = ""
    quality_label: str = ""
    is_audio: bool = False
    mime_type: str = "video/mp4"

    @property
    def size(self) -> int:
        return len(self.data)


# --------------------------------------------------------------------------- #
# Input parsing
# --------------------------------------------------------------------------- #
def classify_youtube_input(raw_text: str) -> str:
    """
    Input ka type batata hai: 'video' | 'shorts' | 'playlist' | 'channel'.
    """
    text = (raw_text or "").strip()
    if not text:
        raise InvalidYouTubeInputError(
            "Kripya YouTube link ya naam bhejein! Example: `https://youtu.be/dQw4w9WgXcQ`"
        )

    low = text.lower()

    if any(re.search(p, text, re.I) for p in PLAYLIST_URL_PATTERNS) and "watch?v=" not in low:
        return "playlist"

    for pattern in VIDEO_URL_PATTERNS:
        if re.search(pattern, text, re.I):
            return "shorts" if "/shorts/" in low else "video"

    for pattern in CHANNEL_URL_PATTERNS:
        if re.search(pattern, text, re.I):
            return "channel"

    if "list=" in low:
        return "playlist"

    if VIDEO_ID_RE.match(text):
        return "video"

    if PLAYLIST_ID_RE.match(text) and not text.startswith("UC"):
        return "playlist"

    if CHANNEL_ID_RE.match(text) or HANDLE_RE.match(text):
        return "channel"

    raise InvalidYouTubeInputError(
        "Ye valid YouTube link nahi lagta. Video link, Shorts link, `@channel` ya channel URL bhejein."
    )


def parse_youtube_input(raw_text: str) -> Tuple[str, str]:
    """
    Input ko (kind, value) me todta hai — repo ke `parse_snapchat_input` jaisa contract.

    kind  : 'video' | 'shorts' | 'channel' | 'playlist'
    value : video/playlist id, 'handle' (with @), ya channel id (UC...)
    """
    text = (raw_text or "").strip()
    if text.startswith("/"):
        parts = text.split(maxsplit=1)
        text = parts[1].strip() if len(parts) > 1 else ""
    if not text:
        raise InvalidYouTubeInputError(
            "Kripya YouTube link ya naam bhejein! Example: `/yt https://youtu.be/dQw4w9WgXcQ`"
        )

    kind = classify_youtube_input(text)

    if kind == "playlist":
        for pattern in PLAYLIST_URL_PATTERNS:
            m = re.search(pattern, text, re.I)
            if m:
                return ("playlist", m.group(1))
        return ("playlist", text)

    if kind in ("video", "shorts"):
        for pattern in VIDEO_URL_PATTERNS:
            m = re.search(pattern, text, re.I)
            if m:
                return (kind, m.group(1))
        if VIDEO_ID_RE.match(text):
            return ("video", text)

    # channel
    for pattern in CHANNEL_URL_PATTERNS:
        m = re.search(pattern, text, re.I)
        if m:
            if pattern.endswith("(UC[A-Za-z0-9_-]{22})"):
                return ("channel", m.group(1))
            return ("channel", "@" + m.group(1).lstrip("@"))
    if CHANNEL_ID_RE.match(text):
        return ("channel", text)
    return ("channel", "@" + text.lstrip("@"))


# --------------------------------------------------------------------------- #
# Small helpers (text / numbers / json)
# --------------------------------------------------------------------------- #
def _fmt_duration(seconds: Optional[int]) -> str:
    if not seconds:
        return ""
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _fmt_size(num: Optional[int]) -> str:
    if not num:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num = num / 1024.0
    return ""


def _text(value: Any) -> str:
    """YouTube ke text objects (`simpleText` / `runs` / `content`) ko plain text banata hai."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        if isinstance(value.get("simpleText"), str):
            return value["simpleText"].strip()
        if isinstance(value.get("content"), str):
            return value["content"].strip()
        runs = value.get("runs")
        if isinstance(runs, list):
            return "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict)).strip()
        if isinstance(value.get("text"), str):
            return value["text"].strip()
    if isinstance(value, list):
        return "".join(_text(v) for v in value).strip()
    return ""


def _num(value: Any) -> Optional[int]:
    """'23,732,712 views', '533M subscribers', '1.2K' -> int."""
    txt = _text(value) if not isinstance(value, str) else value
    if not txt:
        return None
    m = re.search(r"([\d][\d,.\s]*)\s*([KMB])?", txt.replace("\u00a0", " "), re.I)
    if not m:
        return None
    raw = m.group(1).replace(",", "").replace(" ", "").rstrip(".")
    suffix = (m.group(2) or "").upper()
    try:
        val = float(raw)
    except ValueError:
        return None
    mult = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[suffix]
    return int(val * mult)


def _parse_clock(text: str) -> Optional[int]:
    """'23:06' / '1:02:03' -> seconds."""
    if not text:
        return None
    parts = [p for p in str(text).replace(" ", "").split(":") if p.isdigit()]
    if not parts:
        return None
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0]


def _upscale_yt_image(url: str, size: int = 900) -> str:
    """`=s88-c-k-...` / `=s176` -> `=s900` (YouTube ki image-size suffix)."""
    if not url:
        return ""
    return re.sub(r"=s\d+", f"=s{size}", url, count=1) or url


def _walk_json(node: Any, _seen: Optional[set] = None) -> Iterator[Any]:
    if _seen is None:
        _seen = set()
    if isinstance(node, (dict, list)):
        if id(node) in _seen:
            return
        _seen.add(id(node))
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk_json(v, _seen)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_json(v, _seen)


def _find_all(node: Any, key: str) -> List[Any]:
    """Poore JSON tree me `key` ki saari values (nested)."""
    out: List[Any] = []
    for item in _walk_json(node):
        if isinstance(item, dict) and key in item:
            out.append(item[key])
    return out


def _find_first(node: Any, key: str) -> Any:
    for value in _find_all(node, key):
        return value
    return None


def _extract_json_after(html: str, markers: Tuple[str, ...]) -> Optional[Dict[str, Any]]:
    """
    `ytInitialData = {..}` / `ytInitialPlayerResponse = {..}` ko safely parse karta hai.
    Regex `{.+?}` use NAHI karte — payload ke andar braces hote hain, isliye raw_decode.
    """
    for marker in markers:
        pos = 0
        while True:
            idx = html.find(marker, pos)
            if idx < 0:
                break
            pos = idx + len(marker)
            brace = html.find("{", idx + len(marker) - 1)
            if brace < 0:
                continue
            try:
                value, _ = _JSON_DECODER.raw_decode(html[brace:])
            except ValueError:
                continue
            if isinstance(value, dict) and value:
                return value
    return None


def _extract_initial_data(html: str) -> Optional[Dict[str, Any]]:
    return _extract_json_after(
        html,
        ("ytInitialData = ", "ytInitialData=", 'window["ytInitialData"] = ', '"ytInitialData":'),
    )


def _extract_player_response(html: str) -> Optional[Dict[str, Any]]:
    return _extract_json_after(
        html,
        ("ytInitialPlayerResponse = ", "ytInitialPlayerResponse=", '"ytInitialPlayerResponse":'),
    )


def _meta_content(html: str, prop: str) -> str:
    m = re.search(rf'<meta[^>]+(?:property|name)="{re.escape(prop)}"[^>]+content="([^"]*)"', html)
    if not m:
        m = re.search(rf'<meta[^>]+content="([^"]*)"[^>]+(?:property|name)="{re.escape(prop)}"', html)
    return m.group(1) if m else ""


# --------------------------------------------------------------------------- #
# Service
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Cookies helpers  (YT_COOKIES_FILE / YT_COOKIES(_B64) / --cookies-from-browser)
# --------------------------------------------------------------------------- #
def _cookies_from_browser_spec() -> Optional[Tuple[str, ...]]:
    """
    `YT_COOKIES_FROM_BROWSER=chrome` (ya `chrome:Default`, `firefox`) -> yt-dlp tuple.
    VPS par browser nahi hoga, par local/desktop bot ke liye handy hai.
    """
    raw = (os.getenv("YT_COOKIES_FROM_BROWSER") or os.getenv("YT_COOKIES_BROWSER") or "").strip()
    if not raw:
        return None
    parts = [p.strip() for p in raw.split(":") if p.strip()]
    if not parts:
        return None
    return tuple(parts)


def _cookies_text_to_file(text: str) -> str:
    """Netscape cookies (env var me paste kiye hue) -> temp file, jisse yt-dlp padh sake."""
    text = (text or "").strip()
    if not text or "\t" not in text:
        return ""
    path = os.path.join(tempfile.gettempdir(), f"yt_cookies_{abs(hash(text)) % (10 ** 12)}.txt")
    try:
        if not os.path.exists(path) or os.path.getsize(path) != len(text):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text if text.endswith("\n") else text + "\n")
            os.chmod(path, 0o600)
        return path
    except Exception as exc:  # pragma: no cover
        logger.warning("cookies temp file banayi nahi ja saki: %s", exc)
        return ""


_COOKIE_LAST_ERROR = ""


def _resolve_cookies_file(explicit: Optional[str] = None) -> str:
    """
    cookies.txt ka path dhondta hai — priority:
      1. explicit argument  2. env (YT_COOKIES_FILE / YOUTUBE_COOKIES_FILE / YTDLP_COOKIES)
      3. env CONTENT (YT_COOKIES_B64 / YT_COOKIES / YOUTUBE_COOKIES -> temp file)
      4. auto-detect (cwd aur module ke folder me cookies.txt / youtube_cookies.txt ...)
    """
    global _COOKIE_LAST_ERROR
    candidate = (explicit or "").strip()
    if not candidate:
        for var in ("YT_COOKIES_FILE", "YOUTUBE_COOKIES_FILE", "YTDLP_COOKIES"):
            candidate = (os.getenv(var) or "").strip()
            if candidate:
                break
    if candidate:
        candidate = os.path.expanduser(os.path.expandvars(candidate))
        if os.path.isdir(candidate):  # galti se folder de diya
            for rel in COOKIE_AUTODETECT_PATHS:
                nested = os.path.join(candidate, rel)
                if os.path.exists(nested):
                    return os.path.abspath(nested)
            return ""
        if os.path.exists(candidate):
            return os.path.abspath(candidate)
        _COOKIE_LAST_ERROR = f"cookies file mili nahi: {candidate}"
        logger.warning("YT cookies file mili nahi: %s (path check karein)", candidate)

    # env me poora cookies.txt content (Heroku/Railway/Docker env style)
    raw_b64 = (os.getenv("YT_COOKIES_B64") or "").strip()
    if raw_b64:
        try:
            text = base64.b64decode(raw_b64).decode("utf-8", "ignore")
        except Exception:
            text = ""
        made = _cookies_text_to_file(text)
        if made:
            return made
    for var in ("YT_COOKIES", "YOUTUBE_COOKIES"):
        val = (os.getenv(var) or "").strip()
        if not val:
            continue
        made = _cookies_text_to_file(val) or _cookies_text_to_file(
            base64.b64decode(val).decode("utf-8", "ignore") if not val.startswith("#") else ""
        )
        if made:
            return made

    # auto-detect
    bases = [os.getcwd(), os.path.dirname(os.path.abspath(__file__))]
    for base in bases:
        for rel in COOKIE_AUTODETECT_PATHS:
            path = os.path.join(base, rel)
            if os.path.exists(path) and os.path.getsize(path) > 0:
                logger.info("YouTube cookies auto-detect: %s", path)
                return os.path.abspath(path)
    return ""


def _parse_cookie_file(path: str) -> Tuple[List[Any], int]:
    """
    Netscape cookies.txt -> (youtube/google cookies, expired count).
    MozillaCookieJar parse fail ho to manual tab-split fallback (kaafi exporters
    `#HttpOnly_` lines bina newline ke likhte hain).
    """
    if not path or not os.path.exists(path):
        return [], 0
    jar_cookies: List[Any] = []
    try:
        jar = http.cookiejar.MozillaCookieJar(path)
        jar.load(ignore_discard=True, ignore_expires=True)
        jar_cookies = list(jar)
    except Exception:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                        continue
                    line = line.replace("#HttpOnly_", "", 1)
                    parts = line.split("\t")
                    if len(parts) < 7:
                        continue
                    cookie = http.cookiejar.Cookie(
                        version=0, name=parts[5], value=parts[6], port=None, port_specified=False,
                        domain=parts[0], domain_specified=True, domain_initial_dot=parts[0].startswith("."),
                        path=parts[2], path_specified=True, secure=parts[3].upper() == "TRUE",
                        expires=int(parts[4]) if parts[4].isdigit() else None,
                        discard=False, comment=None, comment_url=None, rest={}, rfc2109=False,
                    )
                    jar_cookies.append(cookie)
        except Exception as exc:
            logger.debug("cookies manual parse failed: %s", exc)
            return [], 0
    yt = [c for c in jar_cookies if "youtube" in (c.domain or "") or "google" in (c.domain or "")]
    now = time.time()
    expired = sum(1 for c in yt if c.expires and c.expires < now)
    return yt, expired


def _is_bot_error(message: str) -> bool:
    """yt-dlp error message bata raha hai ki bot-check / login zaroori hai (retry ka fayda hai)."""
    low = (message or "").lower()
    needles = (
        "sign in to confirm",
        "not a bot",
        "login required",
        "please sign in",
        "cookies",
        "http error 403",
        "403: forbidden",
        "confirm you're not a bot",
        "confirm your age",
        "this video is only available to music premium",
    )
    return any(n in low for n in needles)


def _cookies_header_from(yt_cookies: List[Any], names: Tuple[str, ...] = ()) -> str:
    """Cookie list -> `a=b; c=d` header value (sirf zaroori cookies, value me ';' na ho)."""
    pairs: List[str] = []
    now = time.time()
    for c in yt_cookies:
        if c.expires and c.expires < now:
            continue
        if names and c.name not in names:
            continue
        val = str(c.value or "")
        if not val or ";" in val or "\n" in val:
            continue
        pairs.append(f"{c.name}={val}")
        if len(pairs) >= 40:
            break
    return "; ".join(pairs)


class YouTubeService:
    """
    YouTube Video / Shorts / Channel / Playlist fetch + download (zero-login).

    Engine order:
      1. `yt-dlp` (agar installed)  -> metadata + streams + download (best)
      2. Direct HTTP (curl_cffi + InnerTube) -> metadata + progressive stream fallback
      3. HTML `ytInitialData` / oEmbed -> kam se kam metadata (bot-check ke baad bhi)
    """

    def __init__(
        self,
        cache_ttl: int = 300,
        *,
        timeout: int = 30,
        proxy: Optional[str] = None,
        cookies_file: Optional[str] = None,
        player_clients: Optional[str] = None,
    ) -> None:
        self.cache_ttl = cache_ttl
        self.timeout = timeout
        self.proxy = (
            proxy
            or os.getenv("YT_PROXY")
            or os.getenv("YOUTUBE_PROXY")
            or os.getenv("HTTPS_PROXY")
            or None
        )
        self.cookies_file = _resolve_cookies_file(cookies_file)
        self.cookies_browser = _cookies_from_browser_spec()
        self._cookie_header: Optional[str] = None
        self._cookie_state: Optional[Dict[str, Any]] = None
        self._last_ytdlp_error: str = ""
        self.player_clients = (
            player_clients
            or os.getenv("YT_PLAYER_CLIENTS")
            or "default,tv_simply,web_safari,mweb"
        )
        self.ffmpeg_path = shutil.which("ffmpeg") or ""
        self._cache: Dict[str, Tuple[float, Any]] = {}
        self._visitor_data: str = ""
        self._session = requests.Session()
        self._session.headers.update(self._headers())
        if not yt_dlp:
            logger.warning(
                "yt-dlp installed nahi hai — downloads limited rahenge. `pip install yt-dlp` karein."
            )
        if not self.ffmpeg_path:
            logger.warning(
                "ffmpeg nahi mila — sirf progressive (360p tak mp4) milega. "
                "`apt install ffmpeg` karein to 720p/1080p/MP3 bhi chalega."
            )
        ck = self.cookies_status()
        if ck["usable"]:
            logger.info(
                "YouTube cookies ✅ %s (%d youtube cookies, %d expired)",
                ck["source"], ck["youtube"], ck["expired"],
            )
        elif ck["source"] != "none":
            logger.warning(
                "YouTube cookies ⚠️ %s — usable nahi (%d youtube cookies, %d expired). "
                "Browser se naye cookies.txt export karein.",
                ck["source"], ck["youtube"], ck["expired"],
            )
        elif self.cookies_browser:
            logger.info("YouTube cookies: browser se (%s)", ":".join(self.cookies_browser))
        else:
            logger.info(
                "YouTube cookies nahi mile (optional). Bot-check aaye to "
                "YT_COOKIES_FILE=/path/cookies.txt set karein."
            )

    # ---------------------------------------------------------------- HTTP
    def cookies_status(self) -> Dict[str, Any]:
        """
        Cookies ki asli halat (bot-check debug ke liye):
        `{"source", "file_exists", "total", "youtube", "expired", "usable", "browser"}`.
        """
        if self._cookie_state is not None:
            return dict(self._cookie_state)
        path = self.cookies_file or ""
        yt_cookies, expired = _parse_cookie_file(path)
        usable = bool(yt_cookies) and (len(yt_cookies) - expired) > 0
        state: Dict[str, Any] = {
            "source": path or ("browser:" + ":".join(self.cookies_browser) if self.cookies_browser else "none"),
            "file_exists": bool(path and os.path.exists(path)),
            "total": len(yt_cookies),
            "youtube": len(yt_cookies),
            "expired": expired,
            "usable": usable,
            "browser": list(self.cookies_browser or ()),
            "path": path,
            "note": _COOKIE_LAST_ERROR,
        }
        if usable:
            self._cookie_header = _cookies_header_from(yt_cookies)
        self._cookie_state = state
        return dict(state)

    def refresh_cookies(self) -> Dict[str, Any]:
        """Cookies file badalne ke baad (bot restart ke bina) dobara padhta hai."""
        self._cookie_state = None
        self._cookie_header = None
        return self.cookies_status()

    def _headers(self, referer: str = YT_HOST + "/") -> Dict[str, str]:
        headers = {
            "User-Agent": YT_WEB_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": referer,
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin" if referer != YT_HOST + "/" else "none",
            "Upgrade-Insecure-Requests": "1",
        }
        if self._cookie_header:
            headers["Cookie"] = self._cookie_header
        return headers

    @property
    def proxies(self) -> Optional[Dict[str, str]]:
        return {"http": self.proxy, "https": self.proxy} if self.proxy else None

    def _get(self, url: str, *, tries: int = 3, referer: str = YT_HOST + "/"):
        """GET with curl_cffi impersonation + retries (403 par UA/fingerprint rotate)."""
        if self._cookie_header is None and self._cookie_state is None:
            self.cookies_status()
        impersonations = ("chrome", "chrome124", "safari17_0")
        last_error: Optional[Exception] = None
        for attempt in range(tries):
            try:
                if _curl_requests is not None:
                    resp = _curl_requests.get(
                        url,
                        impersonate=impersonations[attempt % len(impersonations)],
                        headers=self._headers(referer),
                        timeout=self.timeout,
                        allow_redirects=True,
                        proxies=self.proxies,
                    )
                else:
                    resp = self._session.get(
                        url, headers=self._headers(referer), timeout=self.timeout, allow_redirects=True,
                        proxies=self.proxies,
                    )
                if resp.status_code in (403, 429, 500, 503) and attempt < tries - 1:
                    time.sleep(0.7 * (attempt + 1))
                    continue
                return resp
            except Exception as exc:
                last_error = exc
                logger.debug("YouTube GET failed %s (%s)", url, exc)
                if attempt < tries - 1:
                    time.sleep(0.7 * (attempt + 1))
        raise YouTubeError(f"YouTube se connect nahi ho paya. Thodi der baad try karein. ({last_error})")

    def _visitor(self) -> str:
        """InnerTube requests ke liye visitorData (ek baar fetch hota hai)."""
        if self._visitor_data:
            return self._visitor_data
        try:
            html = self._get(YT_HOST + "/").text
            m = re.search(r'"visitorData":"([^"]{10,})"', html)
            if m:
                self._visitor_data = m.group(1).replace("\\u003d", "=")
        except Exception:
            pass
        return self._visitor_data

    def _innertube(self, endpoint: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """POST youtubei/v1/<endpoint> (WEB client). Bot-check par khaali dict."""
        body = {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": "2.20260101.00.00",
                    "hl": "en",
                    "gl": "US",
                    "originalUrl": YT_HOST + "/",
                    **({"visitorData": self._visitor()} if self._visitor() else {}),
                },
            },
            **payload,
        }
        headers = {
            **self._headers(YT_HOST + "/watch"),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": YT_HOST,
            "X-Youtube-Client-Name": "1",
            "X-Youtube-Client-Version": "2.20260101.00.00",
        }
        if self._visitor():
            headers["X-Goog-Visitor-Id"] = self._visitor()
        url = f"{YT_HOST}/youtubei/v1/{endpoint}?key={YT_INNERTUBE_KEY}&prettyPrint=false"
        try:
            if _curl_requests is not None:
                resp = _curl_requests.post(
                    url, json=body, headers=headers, impersonate="chrome",
                    timeout=self.timeout, proxies=self.proxies,
                )
            else:
                resp = self._session.post(
                    url, json=body, headers=headers, timeout=self.timeout, proxies=self.proxies
                )
            if resp.status_code != 200:
                return {}
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            logger.debug("InnerTube %s failed: %s", endpoint, exc)
            return {}

    def _cookies_dict(self) -> Dict[str, str]:
        """`YT_COOKIES_FILE` (Netscape cookies.txt) -> dict (direct HTTP fallback ke liye)."""
        if not self.cookies_file or not os.path.exists(self.cookies_file):
            return {}
        try:
            jar = http.cookiejar.MozillaCookieJar(self.cookies_file)
            jar.load(ignore_discard=True, ignore_expires=True)
            return {c.name: c.value for c in jar if "youtube" in (c.domain or "") or "google" in (c.domain or "")}
        except Exception as exc:
            logger.debug("cookies load failed: %s", exc)
            return {}

    # ---------------------------------------------------------- yt-dlp layer
    def _ydl_opts(self, **extra: Any) -> Dict[str, Any]:
        opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "socket_timeout": self.timeout,
            "retries": 2,
            "nocheckcertificate": True,
            "logger": _YdlSilentLogger(),
            "color": "no_color",
            "extractor_args": {
                "youtube": self._extractor_args(),
            },
        }
        if self.cookies_file and os.path.exists(self.cookies_file):
            opts["cookiefile"] = self.cookies_file
        elif self.cookies_browser:
            opts["cookiesfrombrowser"] = self.cookies_browser
        if self.proxy:
            opts["proxy"] = self.proxy
        if self.ffmpeg_path:
            opts["ffmpeg_location"] = self.ffmpeg_path
        opts.update(extra)
        return opts

    def _extractor_args(self, client_override: Optional[str] = None) -> Dict[str, List[str]]:
        """
        yt-dlp ke `youtube` extractor args: player_client + optional po_token/visitor_data.
        `YT_PO_TOKEN=web+XXXX` set karo to uske saath hi request jayegi (IP block bypass).
        """
        clients = client_override or self.player_clients
        args: Dict[str, List[str]] = {
            "player_client": [c.strip() for c in str(clients).split(",") if c.strip()],
        }
        po_token = (os.getenv("YT_PO_TOKEN") or "").strip()
        if po_token:
            args["po_token"] = [p.strip() for p in po_token.split(",") if p.strip()]
        visitor = (os.getenv("YT_VISITOR_DATA") or "").strip() or self._visitor_data
        if visitor:
            args["visitor_data"] = [visitor]
        return args

    def _ydl_info(self, url: str) -> Optional[Dict[str, Any]]:
        if not yt_dlp:
            return None
        try:
            with yt_dlp.YoutubeDL(self._ydl_opts()) as ydl:  # type: ignore[union-attr]
                info = ydl.extract_info(url, download=False)
            return info if isinstance(info, dict) else None
        except _YtDlpError as exc:
            msg = str(exc)
            logger.debug("yt-dlp info error: %s", msg)
            if "Sign in to confirm" in msg or "bot" in msg.lower():
                logger.info("yt-dlp bot-check hit — YT_COOKIES_FILE set karein.")
            return None
        except Exception as exc:
            logger.debug("yt-dlp unexpected error: %s", exc)
            return None

    def _formats_from_ydl(self, info: Dict[str, Any]) -> List[VideoFormat]:
        out: List[VideoFormat] = []
        for f in info.get("formats") or []:
            if not isinstance(f, dict):
                continue
            proto = str(f.get("protocol") or "")
            if proto.startswith("mhtml") or f.get("ext") == "mhtml":
                continue
            vcodec = str(f.get("vcodec") or "none")
            acodec = str(f.get("acodec") or "none")
            has_video = vcodec != "none"
            has_audio = acodec != "none"
            if not has_video and not has_audio:
                continue
            out.append(
                VideoFormat(
                    itag=str(f.get("format_id") or ""),
                    ext=str(f.get("ext") or "mp4"),
                    quality_label=str(f.get("format_note") or f.get("resolution") or ""),
                    height=f.get("height"),
                    fps=f.get("fps"),
                    has_video=has_video,
                    has_audio=has_audio,
                    filesize=f.get("filesize") or f.get("filesize_approx"),
                    url=str(f.get("url") or ""),
                    mime_type=str(
                        f.get("mime_type")
                        or (
                            (
                                "audio/mp4"
                                if (f.get("ext") or "m4a") in ("m4a", "mp4")
                                else f"audio/{(f.get('ext') or 'm4a')}"
                            )
                            if not has_video
                            else f"video/{(f.get('ext') or 'mp4')}"
                        )
                    ),
                )
            )
        # quality sort: video-only aur progressive dono height ke hisaab se
        out.sort(key=lambda f: (f.height or 0), reverse=True)
        return out

    # ----------------------------------------------------- innerTube streams
    def _player_response(self, video_id: str) -> Dict[str, Any]:
        return self._innertube(
            "player",
            {"videoId": video_id, "contentCheckOk": True, "racyCheckOk": True},
        )

    def _formats_from_player(self, player: Dict[str, Any]) -> List[VideoFormat]:
        streaming = player.get("streamingData") if isinstance(player, dict) else None
        if not isinstance(streaming, dict):
            return []
        out: List[VideoFormat] = []
        for group, muxed in ((streaming.get("formats") or [], True), (streaming.get("adaptiveFormats") or [], False)):
            for f in group:
                if not isinstance(f, dict):
                    continue
                mime = str(f.get("mimeType") or "")
                url = str(f.get("url") or "")
                if not url:  # cipher/signature wale formats yahin chhod dete hain
                    continue
                ext = "mp4"
                if "webm" in mime:
                    ext = "webm"
                elif "3gpp" in mime:
                    ext = "3gp"
                elif mime.startswith("audio/"):
                    ext = "m4a" if "mp4" in mime else "opus"
                has_video = mime.startswith("video/")
                has_audio = mime.startswith("audio/") or (muxed and has_video)
                if not has_video and not has_audio:
                    continue
                out.append(
                    VideoFormat(
                        itag=str(f.get("itag") or ""),
                        ext=ext,
                        quality_label=str(f.get("qualityLabel") or f.get("audioQuality") or ""),
                        height=f.get("height"),
                        fps=f.get("fps"),
                        has_video=has_video,
                        has_audio=has_audio,
                        filesize=int(f["contentLength"]) if str(f.get("contentLength") or "").isdigit() else None,
                        url=url,
                        mime_type=mime,
                    )
                )
        out.sort(key=lambda f: (f.height or 0), reverse=True)
        return out

    # ================================================================= VIDEO
    def get_video(self, raw_input: str, *, with_thumbnail: bool = True) -> VideoInfo:
        """
        Video / Shorts / Live ka full metadata + formats.

        Note: bot-check hone par bhi metadata milta hai (title/views/channel/thumbnail);
        sirf `stream_available=False` hoga — download par `VideoBlockedError` aayega.
        """
        kind, value = parse_youtube_input(raw_input)
        if kind not in ("video", "shorts"):
            raise InvalidYouTubeInputError("Ye YouTube video/shorts link nahi hai. Channel ke liye `get_channel()` use karein.")
        video_id = value

        cache_key = f"video:{video_id}"
        cached = self._cache.get(cache_key)
        if cached and (time.time() - cached[0]) < self.cache_ttl:
            return cached[1]

        info = VideoInfo(video_id=video_id, is_shorts=(kind == "shorts"))

        # ---- Layer 1: yt-dlp (best: title + formats + duration ek saath)
        ydl = self._ydl_info(f"{YT_HOST}/watch?v={video_id}")
        if ydl:
            info.title = str(ydl.get("title") or "")
            info.author = str(ydl.get("uploader") or ydl.get("channel") or "")
            info.channel_id = str(ydl.get("channel_id") or "")
            handle = str(ydl.get("uploader_id") or ydl.get("channel_url") or "")
            if handle and "@" in handle and not handle.startswith("@"):
                handle = "@" + handle.rsplit("@", 1)[-1]
            info.channel_handle = handle
            info.duration = ydl.get("duration")
            info.view_count = ydl.get("view_count")
            info.like_count = ydl.get("like_count")
            info.upload_date = str(ydl.get("upload_date") or "")
            info.description = str(ydl.get("description") or "")
            info.thumbnail_url = str(ydl.get("thumbnail") or "")
            info.is_live = bool(ydl.get("is_live"))
            info.formats = self._formats_from_ydl(ydl)
            info.stream_available = bool(info.formats)
            info.engine = "yt-dlp"

        # ---- Layer 2: HTML page (ytInitialData) — bot-check ke baad bhi chalta hai
        if not info.title or not info.formats:
            try:
                page = self._get(f"{YT_HOST}/watch?v={video_id}", referer=YT_HOST + "/")
                if page.status_code == 404:
                    raise VideoNotFoundError("Ye YouTube video exist nahi karta (404).")
                html = page.text
                self._fill_from_watch_html(info, html)
                if not info.formats:
                    player = _extract_player_response(html) or {}
                    if player:
                        info.formats = self._formats_from_player(player)
                        info.stream_available = bool(info.formats)
                        status = (player.get("playabilityStatus") or {})
                        if not info.formats:
                            info.blocked_reason = str(status.get("reason") or status.get("status") or "")
                        if player.get("videoDetails"):
                            vd = player["videoDetails"]
                            info.title = info.title or str(vd.get("title") or "")
                            info.author = info.author or str(vd.get("author") or "")
                            info.duration = info.duration or (int(vd["lengthSeconds"]) if str(vd.get("lengthSeconds") or "").isdigit() else None)
                            info.view_count = info.view_count or (int(vd["viewCount"]) if str(vd.get("viewCount") or "").isdigit() else None)
                            info.is_live = info.is_live or bool(vd.get("isLiveContent"))
                        info.engine = info.engine or "html+player"
                    if info.engine == "":
                        info.engine = "html"
            except VideoNotFoundError:
                raise
            except YouTubeError as exc:
                logger.debug("watch page fetch failed: %s", exc)

        # ---- Layer 3: InnerTube player (clean IP par streams yahin se aate hain)
        if not info.formats:
            player = self._player_response(video_id)
            if player:
                info.formats = self._formats_from_player(player)
                info.stream_available = bool(info.formats)
                info.engine = info.engine or "innertube"
                status = player.get("playabilityStatus") or {}
                if not info.formats:
                    info.blocked_reason = str(status.get("reason") or "")
                vd = player.get("videoDetails") or {}
                if vd:
                    info.title = info.title or str(vd.get("title") or "")
                    info.author = info.author or str(vd.get("author") or "")
                    if not info.duration and str(vd.get("lengthSeconds") or "").isdigit():
                        info.duration = int(vd["lengthSeconds"])
                    if not info.view_count and str(vd.get("viewCount") or "").isdigit():
                        info.view_count = int(vd["viewCount"])

        # ---- Layer 4: oEmbed (sabse sasta fallback: title/author)
        if not info.title:
            try:
                resp = self._get(YT_OEMBED.format(vid=video_id))
                if resp.status_code == 200:
                    data = resp.json()
                    info.title = str(data.get("title") or "")
                    info.author = info.author or str(data.get("author_name") or "")
                    info.thumbnail_url = info.thumbnail_url or str(data.get("thumbnail_url") or "")
                    info.engine = info.engine or "oembed"
                elif resp.status_code in (401, 404):
                    raise VideoNotFoundError("Ye YouTube video private, removed ya galat ID hai.")
            except VideoNotFoundError:
                raise
            except Exception as exc:
                logger.debug("oembed failed: %s", exc)

        if not info.title:
            raise VideoNotFoundError(
                "Video ki details nahi mil payi. Ho sakta hai video private/removed ho ya ID galat ho."
            )

        if not info.thumbnail_url:
            info.thumbnail_url = YT_THUMB.format(vid=video_id)
        if with_thumbnail:
            try:
                info.thumbnail_bytes = self.download_image_bytes(info.thumbnail_url)
            except Exception:
                try:
                    info.thumbnail_url = YT_THUMB_FALLBACK.format(vid=video_id)
                    info.thumbnail_bytes = self.download_image_bytes(info.thumbnail_url)
                except Exception:
                    info.thumbnail_bytes = b""

        self._cache[cache_key] = (time.time(), info)
        return info

    def _fill_from_watch_html(self, info: VideoInfo, html: str) -> None:
        """Watch page ke `ytInitialData` + meta tags se metadata."""
        data = _extract_initial_data(html) or {}
        contents: List[Dict[str, Any]] = []
        try:
            contents = (
                data["contents"]["twoColumnWatchNextResults"]["results"]["results"]["contents"] or []
            )
        except Exception:
            contents = []

        primary: Dict[str, Any] = {}
        secondary: Dict[str, Any] = {}
        for node in contents:
            if isinstance(node, dict):
                primary = primary or (node.get("videoPrimaryInfoRenderer") or {})
                secondary = secondary or (node.get("videoSecondaryInfoRenderer") or {})

        if primary:
            info.title = info.title or _text(primary.get("title"))
            views = primary.get("viewCount") or {}
            view_renderer = views.get("videoViewCountRenderer") or {}
            raw_views = view_renderer.get("originalViewCount") or _text(view_renderer.get("viewCount"))
            info.view_count = info.view_count or _num(raw_views)
            info.upload_date = info.upload_date or _text(primary.get("dateText"))

        if secondary:
            owner = ((secondary.get("owner") or {}).get("videoOwnerRenderer")) or {}
            if owner:
                info.author = info.author or _text(owner.get("title"))
                endpoint = ((owner.get("navigationEndpoint") or {}).get("browseEndpoint")) or {}
                info.channel_id = info.channel_id or str(endpoint.get("browseId") or "")
                canonical = str(endpoint.get("canonicalBaseUrl") or "").lstrip("/")
                info.channel_handle = info.channel_handle or canonical
            desc = _text(secondary.get("attributedDescription")) or _text(secondary.get("description"))
            info.description = info.description or desc

        # likes: accessibility text ("like this video along with 111,177 other people")
        if not info.like_count:
            m = re.search(r"like this video along with ([\d,\.]+[KMB]?) other people", html)
            if m:
                info.like_count = _num(m.group(1))

        # duration / live: player response ya meta tags
        if not info.duration:
            m = re.search(r'"lengthSeconds":"(\d+)"', html) or re.search(
                r'itemprop="duration"\s+content="PT(\d+)M?(\d+)?S?"', html
            )
            if m:
                info.duration = int(m.group(1)) if m.lastindex == 1 else (
                    int(m.group(1)) * 60 + int(m.group(2) or 0)
                )
        if not info.upload_date:
            published = _meta_content(html, "datePublished") or _meta_content(html, "uploadDate")
            if published:
                info.upload_date = published[:10]

    # -------------------------------------------------------------- streams
    def get_stream_url(self, raw_input: str, quality: str = "720") -> str:
        """
        Direct (time-limited) stream URL — "📥 Download Full HD" button ke liye.
        Progressive format prefer hota hai (audio included, ffmpeg ki zarurat nahi).
        """
        _, video_id = parse_youtube_input(raw_input)
        want_audio = quality.lower() in ("audio", "mp3", "m4a")
        max_h = 0 if want_audio else QUALITY_HEIGHTS.get(quality.lower(), 720)

        # 1) yt-dlp: -g (get-url) — cookies/proxy ke saath sabse reliable
        if yt_dlp:
            selector = self._format_selector(quality, merge=self._has_ffmpeg())
            try:
                with yt_dlp.YoutubeDL(self._ydl_opts(format=selector)) as ydl:  # type: ignore[union-attr]
                    info = ydl.extract_info(f"{YT_HOST}/watch?v={video_id}", download=False)
                if info:
                    if info.get("url"):
                        return str(info["url"])
                    reqs = info.get("requested_formats") or []
                    if reqs and reqs[0].get("url"):
                        return str(reqs[0]["url"])
            except Exception as exc:
                logger.debug("yt-dlp get-url failed: %s", exc)

        # 2) InnerTube / HTML player response se progressive stream
        info = self.get_video(video_id, with_thumbnail=False)
        chosen = self._pick_format(info.formats, max_h, want_audio)
        if chosen and chosen.url:
            return chosen.url
        raise VideoBlockedError(self._blocked_message(info))

    def _has_ffmpeg(self) -> bool:
        return bool(self.ffmpeg_path)

    @staticmethod
    def _format_selector(quality: str, merge: bool = True) -> str:
        q = quality.lower()
        if q in ("audio", "mp3", "m4a"):
            return "bestaudio[ext=m4a]/bestaudio/best"
        max_h = QUALITY_HEIGHTS.get(q, 720)
        if merge:
            if max_h is None:
                return "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
            return (
                f"bv*[height<={max_h}][ext=mp4]+ba[ext=m4a]/"
                f"bv*[height<={max_h}]+ba/b[height<={max_h}]/b"
            )
        # ffmpeg nahi hai -> sirf progressive (audio+video muxed), mp4 preferred
        if max_h is None:
            return "b[ext=mp4]/b[ext=m4a]/b"
        return (
            f"b[height<={max_h}][ext=mp4]/"
            f"b[ext=mp4][height<={max_h}]/"
            f"b[height<={max_h}]/b[ext=mp4]/b"
        )

    @staticmethod
    def _pick_format(formats: List[VideoFormat], max_height: Optional[int], audio_only: bool = False) -> Optional[VideoFormat]:
        """Progressive (video+audio) prefer karta hai, phir height ke hisaab se best."""
        if not formats:
            return None
        if audio_only:
            audios = [f for f in formats if f.has_audio and not f.has_video]
            audios.sort(key=lambda f: (f.filesize or 0), reverse=True)
            return audios[0] if audios else None
        progressive = [f for f in formats if f.has_video and f.has_audio]
        pool = progressive or [f for f in formats if f.has_video]
        if max_height:
            limited = [f for f in pool if (f.height or 0) <= max_height]
            pool = limited or pool
        if not pool:
            return None
        ext_rank = {"mp4": 2, "m4a": 2, "3gp": 1, "webm": 0}
        pool.sort(
            key=lambda f: (f.height or 0, ext_rank.get((f.ext or "").lower(), 1), f.filesize or 0),
            reverse=True,
        )
        return pool[0]

    # ------------------------------------------------------------- download
    def download_video_bytes(
        self,
        raw_input: str,
        quality: str = "720",
        max_bytes: int = 48 * 1024 * 1024,
    ) -> DownloadResult:
        """
        Video (ya audio) download kar ke bytes deta hai.

        `max_bytes` se badi file hone par `VideoTooLargeError` (with `.direct_url`)
        raise hota hai — bot usse "Download Full HD" button bana sakta hai.
        """
        _, video_id = parse_youtube_input(raw_input)
        want_audio = quality.lower() in ("audio", "mp3", "m4a")
        info = self.get_video(video_id, with_thumbnail=False)

        # ---- yt-dlp engine (merge + cookies + proxy)
        self._last_ytdlp_error = ""
        if yt_dlp:
            result = self._download_with_ytdlp(info, quality, max_bytes, want_audio)
            if result is not None:
                return result
            # Sirf bot-check wale error par alternate player clients se retry
            # ("format available nahi" par retry bekaar hai — direct HTTP fallback chalega)
            if _is_bot_error(self._last_ytdlp_error):
                for alt_clients in PLAYER_CLIENT_FALLBACKS:
                    logger.info("yt-dlp retry (bot-check): player_client=%s", alt_clients)
                    result = self._download_with_ytdlp(
                        info, quality, max_bytes, want_audio, client_override=alt_clients
                    )
                    if result is not None:
                        return result
            else:
                logger.debug("yt-dlp fail (non-block): %s", self._last_ytdlp_error[:160])

        # ---- direct HTTP fallback (progressive only)
        chosen = self._pick_format(info.formats, 0 if want_audio else QUALITY_HEIGHTS.get(quality.lower(), 720), want_audio)
        if chosen and chosen.url:
            data = self._download_http(chosen.url, max_bytes=max_bytes)
            if data is not None:
                ext = "m4a" if want_audio else (chosen.ext or "mp4")
                return DownloadResult(
                    data=data,
                    filename=self._safe_filename(info.title or video_id, ext),
                    video_id=video_id,
                    title=info.title,
                    quality_label=chosen.quality_label or quality,
                    is_audio=want_audio,
                    mime_type=chosen.mime_type or ("audio/mp4" if want_audio else "video/mp4"),
                )
            direct = chosen.url
            raise VideoTooLargeError(
                f"Video {_fmt_size(chosen.filesize or 0)} ki hai — Telegram limit se badi. "
                "Niche button se download karein.",
                direct_url=direct,
                size=chosen.filesize,
            )

        # ---- kuch bhi resolve nahi hua
        direct = ""
        try:
            direct = self.get_stream_url(video_id, quality)
        except Exception:
            direct = ""
        if direct:
            return self._download_from_direct(info, direct, max_bytes)
        raise VideoBlockedError(self._blocked_message(info))

    def _download_from_direct(self, info: VideoInfo, direct: str, max_bytes: int) -> DownloadResult:
        """`get_stream_url()` se aaye direct URL ko bytes me convert karta hai."""
        data = self._download_http(direct, max_bytes=max_bytes)
        if data is None:
            raise VideoTooLargeError(
                "Video Telegram limit se badi hai. Niche button se download karein.",
                direct_url=direct,
            )
        return DownloadResult(
            data=data,
            filename=self._safe_filename(info.title or info.video_id, "mp4"),
            video_id=info.video_id,
            title=info.title,
            quality_label="",
        )

    def _download_with_ytdlp(
        self,
        info: VideoInfo,
        quality: str,
        max_bytes: int,
        want_audio: bool,
        client_override: Optional[str] = None,
    ) -> Optional[DownloadResult]:
        if not yt_dlp:
            return None
        selector = self._format_selector(quality, merge=self._has_ffmpeg())
        tmpdir = tempfile.mkdtemp(prefix="ytdl_")
        outtmpl = os.path.join(tmpdir, "%(id)s.%(ext)s")
        try:
            opts = self._ydl_opts(
                format=selector,
                outtmpl=outtmpl,
                merge_output_format="mp4",
                prefer_ffmpeg=True,
            )
            if client_override:
                opts["extractor_args"] = {"youtube": self._extractor_args(client_override)}
            if self._has_ffmpeg() and not want_audio:
                # webm/mkv mila to Telegram ke liye mp4 me remux
                opts["postprocessors"] = [
                    {"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"},
                ]
            if want_audio and self._has_ffmpeg():
                opts.update({"postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]})
            with yt_dlp.YoutubeDL(opts) as ydl:  # type: ignore[union-attr]
                result = ydl.extract_info(f"{YT_HOST}/watch?v={info.video_id}", download=True)
            if not isinstance(result, dict):
                return None
            path = result.get("requested_downloads", [{}])[0].get("filepath") if result.get("requested_downloads") else None
            if not path or not os.path.exists(path):
                candidates = [os.path.join(tmpdir, f) for f in os.listdir(tmpdir)]
                candidates = [c for c in candidates if os.path.isfile(c)]
                if not candidates:
                    return None
                path = max(candidates, key=os.path.getsize)
            size = os.path.getsize(path)
            if size > max_bytes:
                direct = ""
                try:
                    with yt_dlp.YoutubeDL(self._ydl_opts(format=selector)) as ydl2:  # type: ignore[union-attr]
                        info2 = ydl2.extract_info(f"{YT_HOST}/watch?v={info.video_id}", download=False)
                    direct = str((info2 or {}).get("url") or "")
                except Exception:
                    direct = ""
                raise VideoTooLargeError(
                    f"Video {_fmt_size(size)} ki hai — Telegram limit se badi. Niche button se download karein.",
                    direct_url=direct,
                    size=size,
                )
            with open(path, "rb") as fh:
                data = fh.read()
            ext = os.path.splitext(path)[1].lstrip(".") or ("mp3" if want_audio else "mp4")
            return DownloadResult(
                data=data,
                filename=self._safe_filename(str(result.get("title") or info.video_id), ext),
                video_id=info.video_id,
                title=str(result.get("title") or info.title),
                quality_label=str(result.get("format_note") or result.get("format") or quality),
                is_audio=want_audio,
                mime_type=(
                    "audio/mpeg" if ext == "mp3"
                    else "audio/mp4" if ext in ("m4a", "mp4")
                    else "audio/webm" if ext in ("webm", "weba", "opus")
                    else f"video/{ext}"
                ),
            )
        except VideoTooLargeError:
            raise
        except Exception as exc:
            msg = str(exc)
            self._last_ytdlp_error = msg
            logger.debug("yt-dlp download failed: %s", msg)
            if "Sign in to confirm" in msg or "bot" in msg.lower():
                raise VideoBlockedError(self._blocked_message(info)) from None
            return None
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def _download_http(self, url: str, *, max_bytes: int) -> Optional[bytes]:
        """Direct URL se stream-download with hard size cap (memory safe)."""
        headers = {**self._headers(), "Range": "bytes=0-"}
        chunk_size = 256 * 1024
        buf = bytearray()
        try:
            if _curl_requests is not None:
                resp = _curl_requests.get(
                    url, headers=headers, impersonate="chrome", timeout=self.timeout,
                    allow_redirects=True, stream=True, proxies=self.proxies,
                )
                iterator = resp.iter_content(chunk_size)
            else:
                resp = self._session.get(url, headers=headers, timeout=self.timeout, stream=True, proxies=self.proxies)
                iterator = resp.iter_content(chunk_size)
            if resp.status_code not in (200, 206):
                return None
            for chunk in iterator:
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    logger.info("Media %s bytes se bada — download abort (limit %s).", len(buf), max_bytes)
                    return None
            return bytes(buf)
        except Exception as exc:
            logger.debug("direct download failed: %s", exc)
            return None

    # ------------------------------------------------------------- channel
    def get_channel(
        self,
        raw_input: str,
        *,
        with_playlists: bool = True,
        playlist_limit: int = 12,
    ) -> ChannelInfo:
        """Channel ka profile (avatar 900px, subs, videos, country, joined, playlists) — zero login."""
        kind, value = parse_youtube_input(raw_input)
        if kind in ("video", "shorts", "playlist"):
            raise InvalidYouTubeInputError("Ye channel link nahi hai. Channel ke liye `@handle` ya channel URL bhejein.")

        cache_key = f"channel:{value.lower()}"
        cached = self._cache.get(cache_key)
        if cached and (time.time() - cached[0]) < self.cache_ttl:
            return cached[1]

        url = f"{YT_HOST}/{value}" if value.startswith("@") else f"{YT_HOST}/channel/{value}"
        page = self._get(url)
        if page.status_code == 404:
            raise ChannelNotFoundError(f"YouTube par `{value}` naam ka channel nahi mila.")
        if page.status_code != 200:
            raise YouTubeError(f"YouTube server response HTTP {page.status_code}. Thodi der baad try karein.")

        html = page.text
        data = _extract_initial_data(html) or {}
        info = ChannelInfo(channel_id=value if CHANNEL_ID_RE.match(value) else "")

        # ---- metadata.channelMetadataRenderer (clean: title/avatar/desc/id)
        meta_renderer = ((data.get("metadata") or {}).get("channelMetadataRenderer")) or {}
        if meta_renderer:
            info.title = _text(meta_renderer.get("title")) or info.title
            info.channel_id = info.channel_id or str(meta_renderer.get("externalId") or "")
            info.description = _text(meta_renderer.get("description")) or info.description
            thumbs = ((meta_renderer.get("avatar") or {}).get("thumbnails")) or []
            if thumbs:
                info.avatar_url = _upscale_yt_image(str(thumbs[0].get("url") or ""), 900)
            vanity = str(meta_renderer.get("vanityChannelUrl") or "")
            if "@" in vanity:
                info.handle = "@" + vanity.rsplit("@", 1)[-1]

        # ---- pageHeaderViewModel (naya header: avatar/handle/verified)
        header = ((data.get("header") or {}).get("pageHeaderRenderer")) or {}
        view_model = ((header.get("content") or {}).get("pageHeaderViewModel")) or {}
        if view_model:
            info.title = info.title or _text(view_model.get("title")) or str(header.get("pageTitle") or "")
            sources = _find_all(view_model, "sources")
            for src in sources:
                if isinstance(src, list) and src and isinstance(src[0], dict):
                    candidate = str(src[0].get("url") or "")
                    if "yt3." in candidate and not info.avatar_url:
                        info.avatar_url = _upscale_yt_image(candidate, 900)
                        break
            label = json.dumps(view_model.get("title") or {}, ensure_ascii=False)
            info.is_verified = ("Verified" in label) or ("CHECK_CIRCLE_FILLED" in label)
            for part in re.finditer(r'"content":"(@[^"]{2,40})"', json.dumps(view_model.get("metadata") or {})):
                info.handle = info.handle or part.group(1)
                break

        if not info.handle:
            m = re.search(r'youtube\.com/(@[A-Za-z0-9._-]{3,30})', html)
            info.handle = m.group(1) if m else (value if value.startswith("@") else "")

        # ---- about page (clean numbers: subscribers / videos / views / country)
        about_url = f"{YT_HOST}/{info.handle}/about" if info.handle else f"{YT_HOST}/channel/{info.channel_id}/about"
        try:
            about_page = self._get(about_url)
            if about_page.status_code == 200:
                about_data = _extract_initial_data(about_page.text) or {}
                about = _find_first(about_data, "aboutChannelViewModel") or {}
                if isinstance(about, dict) and about:
                    info.subscriber_text = _text(about.get("subscriberCountText"))
                    info.subscriber_count = _num(info.subscriber_text)
                    info.video_count = _num(_text(about.get("videoCountText")))
                    info.view_count = _num(_text(about.get("viewCountText")))
                    info.country = _text(about.get("country"))
                    info.joined_date = _text(about.get("joinedDateText"))
                    info.description = info.description or _text(about.get("description"))
                    info.channel_id = info.channel_id or _text(about.get("channelId"))
                    if not info.handle:
                        canonical = _text(about.get("canonicalChannelUrl"))
                        if "@" in canonical:
                            info.handle = "@" + canonical.rsplit("@", 1)[-1]
        except Exception as exc:
            logger.debug("about page failed: %s", exc)

        # ---- avatar / banner bytes
        if not info.avatar_url:
            info.avatar_url = _meta_content(html, "og:image")
        if info.avatar_url:
            try:
                info.avatar_bytes = self.download_image_bytes(info.avatar_url)
            except Exception:
                info.avatar_bytes = b""
        banner_url = ""
        try:
            banner_node = _find_first(data, "imageBannerViewModel") or {}
            sources = (banner_node.get("image") or {}).get("sources") or []
            if sources:
                banner_url = str(sources[-1].get("url") or "")
        except Exception:
            banner_url = ""
        if banner_url:
            info.banner_url = banner_url
            try:
                info.banner_bytes = self.download_image_bytes(banner_url)
            except Exception:
                info.banner_bytes = None

        # ---- playlists tab (kaun si playlist hai + har playlist me kitne videos)
        if with_playlists and info.channel_id:
            try:
                info.playlists = self._playlists_for_channel_id(info.channel_id, limit=playlist_limit)
                info.playlist_count = len(info.playlists)
            except Exception as exc:
                logger.debug("channel playlists parse failed: %s", exc)

        if not info.title and not info.avatar_bytes:
            raise ChannelNotFoundError(f"YouTube par `{value}` ka channel data nahi mila.")

        self._cache[cache_key] = (time.time(), info)
        return info

    @staticmethod
    def _lockup_to_summary(node: Dict[str, Any]) -> Optional[VideoSummary]:
        """Naya card format (`lockupViewModel`) -> VideoSummary (title/views/date/duration/thumb)."""
        if not isinstance(node, dict):
            return None
        vid = str(node.get("contentId") or "")
        if not VIDEO_ID_RE.match(vid):
            return None
        meta_vm = ((node.get("metadata") or {}).get("lockupMetadataViewModel")) or {}
        title = _text(meta_vm.get("title"))

        view_text = published = ""
        for row_list in _find_all(meta_vm.get("metadata") or {}, "metadataRows"):
            for row in row_list or []:
                for part in (row or {}).get("metadataParts") or []:
                    part = part or {}
                    txt = re.sub(r"\s+", " ", _text(part.get("text"))).strip()
                    a11y = re.sub(r"\s+", " ", str(part.get("accessibilityLabel") or "")).strip()
                    icon = str(((part.get("leadingIcon") or {}).get("name")) or "")
                    is_views = (
                        "PLAY_ARROW" in icon
                        or "view" in a11y.lower()
                        or "view" in txt.lower()
                    )
                    if is_views:
                        view_text = view_text or a11y or txt
                    elif "ago" in txt.lower():
                        published = published or txt

        duration_text = ""
        for badge in _find_all(node.get("contentImage") or {}, "thumbnailBadgeViewModel"):
            if isinstance(badge, dict) and badge.get("text"):
                duration_text = str(badge["text"])
                break

        thumbnail = ""
        for sources in _find_all(node.get("contentImage") or {}, "sources"):
            if isinstance(sources, list) and sources and isinstance(sources[-1], dict):
                thumbnail = str(sources[-1].get("url") or "")

        return VideoSummary(
            video_id=vid,
            title=title,
            view_text=view_text,
            published_text=published,
            duration_text=duration_text,
            thumbnail_url=thumbnail or YT_THUMB_FALLBACK.format(vid=vid),
        )

    @staticmethod
    def _lockup_to_playlist(node: Dict[str, Any]) -> Optional[PlaylistSummary]:
        """
        `lockupViewModel` (channel ke Playlists tab) -> PlaylistSummary.
        Video count thumbnail ke `thumbnailBadgeViewModel` badge me "13 videos" aata hai.
        """
        if not isinstance(node, dict):
            return None
        ctype = str(node.get("contentType") or "")
        if "PLAYLIST" not in ctype and "PODCAST" not in ctype:
            return None
        pid = str(node.get("contentId") or "")
        if not pid or not re.match(r"^[A-Za-z0-9_-]{10,60}$", pid):
            return None

        meta_vm = ((node.get("metadata") or {}).get("lockupMetadataViewModel")) or {}
        title = _text(meta_vm.get("title"))

        count_text = ""
        count: Optional[int] = None
        for badge in _find_all(node.get("contentImage") or {}, "thumbnailBadgeViewModel"):
            txt = str((badge or {}).get("text") or "").strip()
            m = re.search(r"([\d.,]+\s*[KMB]?)\s*(?:videos?|lectures?|episodes?|lessons?|songs?|vlogs?)", txt, re.I)
            if m:
                count_text = txt
                count = _num(m.group(1))
                break

        thumbnail = ""
        for sources in _find_all(node.get("contentImage") or {}, "sources"):
            if isinstance(sources, list):
                best = max(
                    (src for src in sources if isinstance(src, dict)),
                    key=lambda src: src.get("width") or 0,
                    default=None,
                )
                if best and best.get("url"):
                    thumbnail = str(best["url"])
                    break

        return PlaylistSummary(
            playlist_id=pid,
            title=title,
            video_count=count,
            video_count_text=count_text,
            thumbnail_url=thumbnail,
            is_podcast="PODCAST" in ctype,
        )

    def _channel_identity(self, raw_input: str) -> Tuple[str, str]:
        """(channel_id, handle) — halka resolver (sirf channel page ka metadata padhta hai)."""
        kind, value = parse_youtube_input(raw_input)
        if kind in ("video", "shorts", "playlist"):
            raise InvalidYouTubeInputError(
                "Channel ka `@handle` ya channel URL bhejein (video/playlist link nahi)."
            )
        cache_key = f"cid:{value.lower()}"
        cached = self._cache.get(cache_key)
        if cached and (time.time() - cached[0]) < self.cache_ttl:
            return cached[1]

        url = f"{YT_HOST}/{value}" if value.startswith("@") else f"{YT_HOST}/channel/{value}"
        page = self._get(url)
        if page.status_code == 404:
            raise ChannelNotFoundError(f"YouTube par `{value}` naam ka channel nahi mila.")
        html = page.text
        data = _extract_initial_data(html) or {}
        meta = ((data.get("metadata") or {}).get("channelMetadataRenderer")) or {}
        cid = str(meta.get("externalId") or "")
        if not cid:
            m = re.search(r'"externalId":"(UC[A-Za-z0-9_-]{22})"', html) or re.search(
                r"channel/(UC[A-Za-z0-9_-]{22})", html
            )
            cid = m.group(1) if m else ""
        handle = value if value.startswith("@") else ""
        vanity = str(meta.get("vanityChannelUrl") or "")
        if "@" in vanity:
            handle = "@" + vanity.rsplit("@", 1)[-1]
        if not handle:
            m = re.search(r'youtube\.com/(@[A-Za-z0-9._-]{3,30})', html)
            handle = m.group(1) if m else ""
        if not cid:
            raise ChannelNotFoundError(f"`{value}` ka channel ID nahi mila.")
        out = (cid, handle or value)
        self._cache[cache_key] = (time.time(), out)
        return out

    def _playlists_for_channel_id(self, channel_id: str, limit: int = 12) -> List[PlaylistSummary]:
        """Channel ke Playlists tab ko InnerTube browse se padhta hai."""
        cache_key = f"chanpls:{channel_id}"
        cached = self._cache.get(cache_key)
        if cached and (time.time() - cached[0]) < self.cache_ttl:
            return cached[1]

        data = self._innertube(
            "browse", {"browseId": channel_id, "params": CHANNEL_PLAYLISTS_PARAMS}
        )
        out: List[PlaylistSummary] = []
        for node in _find_all(data, "lockupViewModel"):
            summary = self._lockup_to_playlist(node)
            if summary is None:
                continue
            out.append(summary)
            if len(out) >= limit:
                break

        # legacy fallback (kuch channels purane renderer par hote hain)
        if not out:
            for node in _find_all(data, "gridPlaylistRenderer"):
                if not isinstance(node, dict):
                    continue
                pid = str(node.get("playlistId") or "")
                if not re.match(r"^[A-Za-z0-9_-]{10,60}$", pid):
                    continue
                count_text = _text(node.get("videoCountText"))
                thumbs = _find_all(node, "thumbnails")
                thumb = ""
                for group in thumbs:
                    if isinstance(group, list) and group and isinstance(group[-1], dict):
                        thumb = str(group[-1].get("url") or "")
                out.append(
                    PlaylistSummary(
                        playlist_id=pid,
                        title=_text(node.get("title")),
                        video_count=_num(count_text) if count_text else None,
                        video_count_text=count_text,
                        thumbnail_url=thumb,
                    )
                )
                if len(out) >= limit:
                    break

        self._cache[cache_key] = (time.time(), out)
        return out

    def get_channel_playlists(self, raw_input: str, limit: int = 12) -> List[PlaylistSummary]:
        """
        Channel ki saari playlists + har playlist me kitne videos hain.
        Khali list mile to `YouTubeError` (channel ne koi playlist nahi banayi / tab hidden).
        """
        channel_id, handle = self._channel_identity(raw_input)
        playlists = self._playlists_for_channel_id(channel_id, limit=limit)
        if not playlists:
            raise YouTubeError(
                f"`{handle}` ke koi playlist nahi mile — channel ne abhi koi playlist nahi banayi "
                "(ya playlists tab hidden hai)."
            )
        for pl in playlists:
            pl.author = pl.author or handle
        return playlists[:limit]

    def get_channel_videos(
        self, raw_input: str, limit: int = 10, tab: str = "videos"
    ) -> List[VideoSummary]:
        """
        Channel ke latest videos / shorts ki list.
        `tab`: 'videos' | 'shorts' | 'streams' | 'playlists'(videos hi milenge)
        """
        kind, value = parse_youtube_input(raw_input)
        if kind in ("video", "shorts"):
            raise InvalidYouTubeInputError("Channel ka `@handle` ya channel URL bhejein (video link nahi).")
        base = f"{YT_HOST}/{value}" if value.startswith("@") else f"{YT_HOST}/channel/{value}"
        tab = (tab or "videos").lower().strip("/")
        url = f"{base}/{tab}" if tab and tab != "home" else base

        page = self._get(url)
        if page.status_code == 404:
            raise ChannelNotFoundError(f"`{value}` ke {tab} page nahi mile.")
        data = _extract_initial_data(page.text) or {}

        out: List[VideoSummary] = []

        # ---- naya format: lockupViewModel (videos)
        for node in _find_all(data, "lockupViewModel"):
            summary = self._lockup_to_summary(node)
            if summary is None:
                continue
            out.append(summary)
            if len(out) >= limit:
                return out[:limit]

        # ---- shorts: shortsLockupViewModel
        for node in _find_all(data, "shortsLockupViewModel"):
            if not isinstance(node, dict):
                continue
            vid = ""
            entity = str(node.get("entityId") or "")
            if entity.startswith("shorts-shelf-item-"):
                vid = entity.replace("shorts-shelf-item-", "", 1)
            if not VIDEO_ID_RE.match(vid):
                reel = ((node.get("onTap") or {}).get("innertubeCommand") or {}).get("reelWatchEndpoint") or {}
                vid = str(reel.get("videoId") or "")
            if not VIDEO_ID_RE.match(vid):
                continue
            a11y = str(node.get("accessibilityText") or "")
            title = a11y.split(",")[0].strip() if a11y else ""
            view_text = ""
            m = re.search(
                r"([\d.,]+\s*(?:thousand|million|billion|[KMB])?\s*views?)", a11y or "", re.I
            )
            if m:
                view_text = re.sub(r"\s+", " ", m.group(1)).strip()
            thumbnail = YT_THUMB_FALLBACK.format(vid=vid)
            for sources in _find_all(node.get("thumbnailViewModel") or {}, "sources"):
                if isinstance(sources, list) and sources and isinstance(sources[-1], dict):
                    thumbnail = str(sources[-1].get("url") or thumbnail)
            out.append(
                VideoSummary(video_id=vid, title=title, view_text=view_text, thumbnail_url=thumbnail, is_short=True)
            )
            if len(out) >= limit:
                break

        # ---- legacy fallback: videoRenderer / richItemRenderer
        if not out:
            for renderer in _find_all(data, "videoRenderer") + _find_all(data, "gridVideoRenderer"):
                if not isinstance(renderer, dict):
                    continue
                vid = str(renderer.get("videoId") or "")
                if not VIDEO_ID_RE.match(vid):
                    continue
                out.append(
                    VideoSummary(
                        video_id=vid,
                        title=_text(renderer.get("title")),
                        view_text=_text(renderer.get("viewCountText")),
                        published_text=_text(renderer.get("publishedTimeText")),
                        duration_text=_text(renderer.get("lengthText")),
                        thumbnail_url=YT_THUMB_FALLBACK.format(vid=vid),
                    )
                )
                if len(out) >= limit:
                    break

        return out[:limit]

    def get_channel_shorts(self, raw_input: str, limit: int = 10) -> List[VideoSummary]:
        """Convenience wrapper: shorts tab."""
        return self.get_channel_videos(raw_input, limit=limit, tab="shorts")

    # ------------------------------------------------------------ playlist
    def get_playlist(self, raw_input: str, limit: int = 20) -> PlaylistInfo:
        kind, value = parse_youtube_input(raw_input)
        if kind != "playlist":
            raise InvalidYouTubeInputError("Ye playlist link nahi hai (`...playlist?list=...` bhejein).")
        page = self._get(f"{YT_HOST}/playlist?list={value}")
        if page.status_code == 404:
            raise VideoNotFoundError("Ye playlist exist nahi karti ya private hai.")
        data = _extract_initial_data(page.text) or {}
        meta = ((data.get("metadata") or {}).get("playlistMetadataRenderer")) or {}
        info = PlaylistInfo(playlist_id=value, title=_text(meta.get("title")))

        # ---- header: "by NASA" (author) + "13 videos" (total, limit se zyada ho sakta hai)
        header_vm = (((data.get("header") or {}).get("pageHeaderRenderer") or {}).get("content") or {}).get(
            "pageHeaderViewModel"
        ) or {}
        info.title = info.title or _text(header_vm.get("title"))
        for row_list in _find_all(header_vm.get("metadata") or {}, "metadataRows"):
            for row in row_list or []:
                for part in (row or {}).get("metadataParts") or []:
                    part = part or {}
                    txt = re.sub(r"\s+", " ", str((part.get("text") or {}).get("content") or "")).strip()
                    avatar_txt = re.sub(
                        r"\s+", " ",
                        str((((part.get("avatarStack") or {}).get("avatarStackViewModel") or {}).get("text") or {}).get("content") or ""),
                    ).strip()
                    if not info.author:
                        for candidate in (avatar_txt, txt):
                            m = re.match(r"^by\s+(.+)$", candidate or "", re.I)
                            if m:
                                info.author = m.group(1).strip()
                                break
                    m = re.match(r"^([\d.,]+\s*[KMB]?)\s*videos?$", txt, re.I)
                    if m and info.video_count is None:
                        info.video_count = _num(m.group(1))
        if not info.title:
            info.title = _text(_find_first(data, "playlistHeaderRenderer"))
        for node in _find_all(data, "playlistVideoRenderer"):
            if not isinstance(node, dict):
                continue
            vid = str(node.get("videoId") or "")
            if not VIDEO_ID_RE.match(vid):
                continue
            info.videos.append(
                VideoSummary(
                    video_id=vid,
                    title=_text(node.get("title")),
                    duration_text=_text(node.get("lengthText")),
                    thumbnail_url=YT_THUMB_FALLBACK.format(vid=vid),
                )
            )
            if len(info.videos) >= limit:
                break
        if not info.videos:
            for node in _find_all(data, "lockupViewModel"):
                summary = self._lockup_to_summary(node)
                if summary is None:
                    continue
                info.videos.append(summary)
                if len(info.videos) >= limit:
                    break
        info.video_count = info.video_count or len(info.videos) or _num(
            _text(_find_first(data, "videoCountText"))
        )
        return info

    # --------------------------------------------------------------- utils
    def download_image_bytes(self, url: str, max_bytes: int = 8 * 1024 * 1024) -> bytes:
        """Thumbnail / avatar / banner bytes (1080p maxres fallback ke saath)."""
        if not url:
            raise YouTubeError("Image URL khaali hai.")
        resp = self._get(url, tries=2, referer=YT_HOST + "/")
        if resp.status_code != 200 or not resp.content:
            raise YouTubeError("YouTube image download nahi ho payi.")
        if len(resp.content) > max_bytes:
            raise YouTubeError("Image bahut badi hai.")
        return resp.content

    def get_thumbnail_bytes(self, raw_input: str) -> bytes:
        """Video ka maxres thumbnail (na mile to hqdefault)."""
        _, video_id = parse_youtube_input(raw_input)
        for url in (YT_THUMB.format(vid=video_id), YT_THUMB_FALLBACK.format(vid=video_id)):
            try:
                return self.download_image_bytes(url)
            except Exception:
                continue
        raise YouTubeError("Is video ka thumbnail download nahi ho paya.")

    @staticmethod
    def _safe_filename(name: str, ext: str) -> str:
        clean = re.sub(r"[^\w\s.-]", "", (name or "youtube")).strip().replace(" ", "_")[:60] or "youtube"
        return f"{clean}.{ext.lstrip('.')}"

    def _blocked_message(self, info: "VideoInfo") -> str:
        """
        Bot-check ka message — cookies ki halat ke hisaab se exact next step batata hai
        (user ko andaza na lagana pade ki cookies lage ya nahi).
        """
        reason = (info.blocked_reason or "").strip()
        ck = self.cookies_status()
        if ck["usable"]:
            body = (
                f"Cookies lage hue hain ({ck['youtube']} youtube cookies, {ck['expired']} expired) "
                "par YouTube ne phir bhi block kiya.\n"
                "Iska matlab: cookies purane/expire ho gaye hain, ya wo account flagged hai, ya IP blocked hai.\n"
                "Fix: (1) browser me YouTube login kar ke naye `cookies.txt` export karein, "
                "bot restart karein; (2) na ho to `YT_PROXY` (residential/mobile proxy) lagayein; "
                "(3) `pip install -U yt-dlp`."
            )
        elif ck["source"] != "none":
            body = (
                f"Cookies file mili par usable nahi — {ck['youtube']} youtube cookies, {ck['expired']} expired.\n"
                "Fix: browser (jo YouTube me login hai) se fresh `cookies.txt` export karein (Netscape format), "
                "`YT_COOKIES_FILE=/path/cookies.txt` set karein aur bot restart karein."
            )
        else:
            body = (
                "Cookies nahi mile — isliye YouTube bot-check lag gaya.\n"
                "Fix: browser se `cookies.txt` export karein (Netscape format) aur "
                "`YT_COOKIES_FILE=/path/cookies.txt` set karke bot restart karein. "
                "Ya `YT_PROXY` (residential proxy) lagayein."
            )
        base = f"YouTube ne download block kar diya (bot-check)\n{body}"
        return f"{base}\nReason: {reason[:300]}" if reason else base

    def clear_cache(self) -> None:
        self._cache.clear()


# --------------------------------------------------------------------------- #
# CLI self-test:  python youtube_service.py <url-or-@handle> [--download 720]
# --------------------------------------------------------------------------- #
def _main() -> None:  # pragma: no cover
    import argparse

    parser = argparse.ArgumentParser(description="YouTube service self-test")
    parser.add_argument("target", nargs="?", default="", help="video/shorts URL, video id, @handle, channel URL ya playlist")
    parser.add_argument("--videos", type=int, default=0, help="channel ke latest N videos")
    parser.add_argument("--shorts", type=int, default=0, help="channel ke latest N shorts")
    parser.add_argument("--download", metavar="QUALITY", help="720 / 1080 / best / audio")
    parser.add_argument("--out", default="", help="output file path (download ke saath)")
    parser.add_argument("--json", action="store_true", help="raw JSON dump")
    parser.add_argument("--playlists", type=int, default=0, help="channel ki N playlists (count ke saath)")
    parser.add_argument("--cookies-check", action="store_true", help="cookies.txt status check karo (koi network call nahi)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if os.getenv("YT_DEBUG") else logging.WARNING)
    svc = YouTubeService()

    if args.cookies_check or not args.target:
        ck = svc.cookies_status()
        print("🍪 Cookies status")
        print(f"   source       : {ck['source']}")
        print(f"   file exists  : {ck['file_exists']}")
        print(f"   youtube ck   : {ck['youtube']} (expired: {ck['expired']})")
        print(f"   usable       : {'✅ YES' if ck['usable'] else '❌ NO'}")
        if ck.get("note"):
            print(f"   note         : {ck['note']}")
        if ck["browser"]:
            print(f"   from browser : {':'.join(ck['browser'])}")
        print(f"   ffmpeg       : {svc.ffmpeg_path or '❌ missing (apt install ffmpeg)'}")
        try:
            import yt_dlp as _y
            print(f"   yt-dlp       : {_y.version.__version__}")
        except Exception:
            print("   yt-dlp       : ❌ missing (pip install -U yt-dlp)")
        if not ck["usable"]:
            print("   📌 Set: YT_COOKIES_FILE=/path/cookies.txt  (Netscape format)")
            print("      ya: YT_COOKIES_FROM_BROWSER=chrome   (jahan browser available ho)")
        if not args.target:
            return

    kind, value = parse_youtube_input(args.target)
    print(f"→ input kind={kind} value={value}")

    if kind in ("video", "shorts"):
        info = svc.get_video(value)
        if args.json:
            print(json.dumps(
                {
                    "video_id": info.video_id, "title": info.title, "author": info.author,
                    "channel_id": info.channel_id, "handle": info.channel_handle,
                    "duration": info.duration, "views": info.view_count, "likes": info.like_count,
                    "upload_date": info.upload_date, "is_shorts": info.is_shorts,
                    "thumbnail_bytes": len(info.thumbnail_bytes),
                    "stream_available": info.stream_available, "engine": info.engine,
                    "blocked_reason": info.blocked_reason,
                    "qualities": info.quality_labels[:8],
                    "formats": len(info.formats),
                }, indent=2, ensure_ascii=False))
        else:
            print(f"🎬 {info.title}")
            print(f"   {info.author} {info.channel_handle} | {info.duration_text or '—'} | "
                  f"views={info.view_count} likes={info.like_count} | {info.upload_date}")
            print(f"   thumbnail: {len(info.thumbnail_bytes)}B | engine={info.engine} | "
                  f"streams={len(info.formats)} available={info.stream_available}")
            if info.quality_labels:
                print(f"   qualities: {', '.join(info.quality_labels[:10])}")
            if info.blocked_reason:
                print(f"   ⚠ blocked: {info.blocked_reason}")
        if args.download:
            try:
                res = svc.download_video_bytes(value, quality=args.download)
                out = args.out or res.filename
                with open(out, "wb") as fh:
                    fh.write(res.data)
                print(f"⬇️  saved {out} ({_fmt_size(res.size)}) quality={res.quality_label}")
            except VideoTooLargeError as exc:
                print(f"⚠ oversize: {exc} | direct_url={exc.direct_url[:80]}...")
        return

    if kind == "channel":
        ch = svc.get_channel(value)
        if args.json:
            print(json.dumps(
                {
                    "channel_id": ch.channel_id, "title": ch.title, "handle": ch.handle,
                    "subscribers": ch.subscriber_text, "subs_num": ch.subscriber_count,
                    "videos": ch.video_count, "views": ch.view_count, "country": ch.country,
                    "joined": ch.joined_date, "verified": ch.is_verified,
                    "avatar_bytes": len(ch.avatar_bytes), "banner_bytes": len(ch.banner_bytes or b""),
                    "playlist_count": ch.playlist_count,
                    "playlists": [
                        {"id": pl.playlist_id, "title": pl.title, "videos": pl.video_count}
                        for pl in ch.playlists
                    ],
                }, indent=2, ensure_ascii=False))
        else:
            print(f"📺 {ch.title} ({ch.handle}) {'⭐' if ch.is_verified else ''}")
            print(f"   subs={ch.subscriber_text} videos={ch.video_count} views={ch.view_count}")
            print(f"   {ch.country} | {ch.joined_date} | avatar={len(ch.avatar_bytes)}B")
            if ch.description:
                print(f"   {ch.description[:120]!r}")
            if ch.playlists:
                print(f"   📂 playlists: {len(ch.playlists)}")
                for pl in ch.playlists[:12]:
                    print(f"      • {pl.title[:46]:<46} {pl.count_text:>10}  ({pl.playlist_id})")
        if args.playlists:
            print(f"\n--- playlists ({args.playlists}) ---")
            for pl in svc.get_channel_playlists(value, limit=args.playlists):
                print(f"   📂 {pl.title[:50]:<50} {pl.count_text:>10}  ({pl.playlist_id})")
        for tab, n in (("videos", args.videos), ("shorts", args.shorts)):
            if n:
                print(f"\n--- {tab} ({n}) ---")
                for v in svc.get_channel_videos(value, limit=n, tab=tab):
                    print(f"   {'🔹' if v.is_short else '▶'} {v.video_id} {v.duration_text:>7} {v.view_text:>12}  {v.title[:52]}")
        return

    pl = svc.get_playlist(value)
    print(f"📃 {pl.title} — {pl.video_count or len(pl.videos)} videos" + (f" · by {pl.author}" if pl.author else ""))
    for v in pl.videos:
        print(f"   ▶ {v.video_id} {v.duration_text:>7} {v.title[:60]}")


if __name__ == "__main__":  # pragma: no cover
    try:
        _main()
    except YouTubeError as err:
        print(f"❌ {err}")
        raise SystemExit(1)
