"""
Snapchat Public Profile, Story, Highlight & Spotlight Downloader Service
========================================================================
Zero-login fetcher for Snapchat's public web pages.

2026 FIX NOTES (kyun purana code kaam nahi kar raha tha)
--------------------------------------------------------
1. Snapchat ne `www.snapchat.com/@user` ko Next.js **Pages Router -> App Router**
   par shift kar diya hai. Ab page me `<script id="__NEXT_DATA__">` nahi hota,
   data React Server Component (RSC) "flight" payload me aata hai:
       self.__next_f.push([1, "0:{...}"]) ...
   Isliye purana `__NEXT_DATA__` regex 100% miss hota tha ->
   "profile data load nahi ho paya".
2. Profile/story/highlight payload ka shape bhi badal gaya hai:
   `userProfile.publicProfileInfo.snapList` gaya, ab `publicProfile` object +
   `tile` / `playback` items aate hain (playback.kind = "spotlight" | "story").
3. Snapchat ka WAF plain `requests` (curl/urllib TLS fingerprint) ko
   **HTTP 403 "Forbidden"** de deta hai — khaas kar VPS/datacenter IPs par.
   Fix: `curl_cffi` se real Chrome TLS/JA3 impersonation (optional dependency,
   `pip install curl_cffi`). Na ho to `SNAP_PROXY` / `HTTPS_PROXY` env se proxy.
4. Snapcode endpoint `app.snapchat.com/web/deeplink/snapcode` ab 404 hai.
   Naya host: `gcp.api.snapchat.com/web/deeplink/snapcode` (verified working).
5. Normal (non-creator) accounts "simplified" layout dete hain — usme
   `publicProfile` nahi hota, naam JSON-LD `ProfilePage` se aur snapcode page
   ke andar inline data-URI SVG se nikalta hai. Wo bhi handle kiya gaya hai.
6. Avatar upscale `._RS0,90_FMpng` -> `._RS0,1080_FMpng` valid hai, lekin agar
   upgrade fail ho to original URL par fallback hota hai (purana code hard-fail
   karta tha).
7. Highlight tile par sirf pehla snap aata hai; poora highlight `get_highlight()`
   se `/@user/highlight/<id>` page parse kar ke milta hai.
"""

from __future__ import annotations

import base64
import html as htmllib
import inspect
import json
import logging
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

import requests

# --------------------------------------------------------------------------- #
# Optional TLS-impersonation client (Snapchat WAF ke liye almost mandatory)
# --------------------------------------------------------------------------- #
try:  # pragma: no cover
    from curl_cffi import requests as _curl_requests  # type: ignore
except Exception:  # pragma: no cover
    _curl_requests = None

# --------------------------------------------------------------------------- #
# Project models (graceful fallback so file akela bhi chal jaye)
# --------------------------------------------------------------------------- #
try:  # pragma: no cover
    from instagram_service import InstagramFetchError, MediaItem  # type: ignore
except Exception:  # pragma: no cover

    class InstagramFetchError(Exception):  # type: ignore
        """Fallback base error (jab instagram_service available na ho)."""

    @dataclass
    class MediaItem:  # type: ignore
        is_video: bool = False
        media_url: str = ""
        thumbnail_url: str = ""
        shortcode: str = ""
        taken_at: Optional[int] = None


logger = logging.getLogger(__name__)

SNAP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
SNAP_USER_RE = re.compile(r"^[A-Za-z0-9._-]{3,35}$")

BASE = "https://www.snapchat.com"
SNAPCODE_URL = "https://gcp.api.snapchat.com/web/deeplink/snapcode?username={user}&type=PNG&size=1000"
SNAPCODE_SVG_URL = "https://gcp.api.snapchat.com/web/deeplink/snapcode?username={user}&type=SVG&bitmoji=enable"
PREVIEW_SQUARE_URL = BASE + "/@{user}/preview/square.jpeg"

# Chrome TLS fingerprints — har retry par alag (WAF ko confuse karta hai)
_IMPERSONATIONS = ("chrome", "chrome124", "chrome131", "safari17_0", "edge101")

_JSON_DECODER = json.JSONDecoder()


class SnapchatError(InstagramFetchError):
    """User-friendly Snapchat fetch error."""


# --------------------------------------------------------------------------- #
# Dataclasses (public API — bot code inhi par depend karta hai)
# --------------------------------------------------------------------------- #
@dataclass
class SnapHighlight:
    index: int
    highlight_id: str
    title: str
    snaps: List[MediaItem] = field(default_factory=list)


@dataclass
class SnapProfileResult:
    username: str
    display_name: str
    bio: str
    subscribers: Optional[int]
    is_verified: bool
    website_url: str
    address: str
    is_public_creator: bool
    avatar_url: str
    avatar_bytes: bytes
    background_url: str = ""
    background_bytes: Optional[bytes] = None
    snapcode_url: str = ""
    has_bitmoji_3d: bool = False
    stories: List[MediaItem] = field(default_factory=list)
    highlights: List[SnapHighlight] = field(default_factory=list)
    spotlights: List[MediaItem] = field(default_factory=list)
    category: str = ""
    related_accounts: List[Dict[str, str]] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Input parsing
# --------------------------------------------------------------------------- #
_MEDIA_URL_RE = re.compile(
    r"((?:https?://)?"
    r"(?:"
    r"t\.snapchat\.com/[A-Za-z0-9_-]+"
    r"|(?:www\.)?snapchat\.com/"
    r"(?:"
    r"@[A-Za-z0-9._-]+/(?:spotlight|highlight|story|snap)/[^\s]+"
    r"|(?:t|spotlight|p|highlight|story)/[^\s]+"
    r")"
    r"))",
    re.I,
)
_PROFILE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|story\.)?snapchat\.com/(?:add/|@|s/)?([A-Za-z0-9._-]+)",
    re.I,
)
_RESERVED = {"add", "spotlight", "discover", "p", "t", "highlight", "story", "snap", "web"}


def parse_snapchat_input(raw_text: str) -> Tuple[str, str]:
    """
    Parse user input into:
      - ('spotlight_url', full_url) for /spotlight|/highlight|/story links + t.snapchat.com shares
      - ('username', username)      for @username, username, snapchat.com/@user, snapchat.com/add/user
    """
    text = (raw_text or "").strip()
    if text.startswith("/"):
        parts = text.split(maxsplit=1)
        text = parts[1].strip() if len(parts) > 1 else ""

    if not text:
        raise SnapchatError(
            "Kripya Snapchat username ya link bhejein! Example: `/snap khloekardashian`"
        )

    m_share = _MEDIA_URL_RE.search(text)
    if m_share:
        url = m_share.group(1)
        if not url.lower().startswith("http"):
            url = f"https://{url}"
        return ("spotlight_url", url)

    m_url = _PROFILE_URL_RE.search(text)
    if m_url:
        cand = m_url.group(1).lstrip("@").strip()
        if SNAP_USER_RE.match(cand) and cand.lower() not in _RESERVED:
            return ("username", cand.lower())

    cand = text.lstrip("@").strip().strip("/")
    if SNAP_USER_RE.match(cand) and cand.lower() not in _RESERVED:
        return ("username", cand.lower())

    raise SnapchatError("Invalid Snapchat username ya link! Example: `/snap mrbeast`")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
_MEDIA_ALIASES = {
    "media_url": ("media_url", "url", "mediaUrl", "video_url", "download_url"),
    "thumbnail_url": ("thumbnail_url", "thumbnail", "preview_url", "thumbnailUrl"),
    "is_video": ("is_video", "isVideo", "video", "media_type"),
    "shortcode": ("shortcode", "id", "pk", "snap_id"),
    "taken_at": ("taken_at", "timestamp", "date", "created_at", "taken_at_ts"),
}


def _media(**kw: Any) -> MediaItem:
    """
    MediaItem() banata hai — project ke MediaItem signature ke hisaab se.
    Unknown signature/fields ho to bhi URL wali value force-set kar dete hain.
    """
    kwargs = {k: v for k, v in kw.items() if v is not None}
    item: Any = None
    try:
        params = inspect.signature(MediaItem).parameters
        accepted = {k: v for k, v in kwargs.items() if k in params}
        for name, prm in params.items():
            if name not in accepted and prm.default is inspect.Parameter.empty and prm.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            ):
                accepted[name] = None
        item = MediaItem(**accepted)  # type: ignore[call-arg]
    except Exception:
        try:
            item = MediaItem(**{k: v for k, v in kwargs.items() if k in ("is_video", "media_url", "thumbnail_url")})  # type: ignore[call-arg]
        except Exception:
            item = MediaItem()  # type: ignore[call-arg]

    # attribute-level fallback (agar project ke model me field ka naam alag hai)
    for canonical, aliases in _MEDIA_ALIASES.items():
        if canonical not in kwargs:
            continue
        if any(getattr(item, alias, None) not in (None, "", False) for alias in aliases):
            continue
        for alias in aliases:
            try:
                setattr(item, alias, kwargs[canonical])
            except Exception:
                continue
    try:  # is_video bool hi rahe
        item.is_video = bool(kwargs.get("is_video", getattr(item, "is_video", False)))
    except Exception:
        pass
    return item


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, dict):  # legacy {"value": 123}
        return _as_int(value.get("value"))
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _first_str(*values: Any) -> str:
    for v in values:
        if isinstance(v, dict):
            v = v.get("value")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _unescape_json_url(url: str) -> str:
    return htmllib.unescape(url.replace("\\u0026", "&").replace("\\/", "/")).strip()


def _walk_json(node: Any, _seen: Optional[set] = None) -> Iterator[Any]:
    """Recursively yield every dict/list inside a parsed payload (cycle-safe)."""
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


# --------------------------------------------------------------------------- #
# HTML payload extraction (App Router flight + legacy __NEXT_DATA__)
# --------------------------------------------------------------------------- #
def extract_flight_text(page_html: str) -> str:
    """
    Saare `self.__next_f.push([1, "..."])` chunks jod kar ek RSC stream deta hai.

    Note: regex `\\[.*?\\]` use NA karein — payload ke andar `]` aata hai
    (data-URI snapcodes etc.) aur chunk cut ho jata hai. Isliye json raw_decode.
    """
    marker = "self.__next_f.push("
    out: List[str] = []
    pos = 0
    while True:
        idx = page_html.find(marker, pos)
        if idx < 0:
            break
        start = idx + len(marker)
        try:
            arr, end = _JSON_DECODER.raw_decode(page_html[start:])
        except ValueError:
            pos = start
            continue
        pos = start + end
        if isinstance(arr, list) and len(arr) > 1 and isinstance(arr[1], str):
            out.append(arr[1])
    return "".join(out)


def flight_values(flight_text: str) -> List[Any]:
    """Flight stream ke har line-payload ko parse karta hai (`1a:{...}`, `22:[...]`)."""
    values: List[Any] = []
    for line in flight_text.split("\n"):
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^[0-9a-fA-F]+:(.*)$", line, re.S)
        chunk = m.group(1) if m else line
        if not chunk:
            continue
        # "T<hex>," prefixed lines = raw text payload (JSON-LD / data-URI)
        if chunk[0] in "T" and len(chunk) > 1:
            continue
        if chunk[0] not in "{[\"tfn:":
            continue
        try:
            values.append(_JSON_DECODER.raw_decode(chunk)[0])
        except ValueError:
            continue
    return values


def iter_json_after_key(text: str, key: str) -> Iterator[Any]:
    """`"key":` ke baad aane wala JSON value (balanced) parse karta hai."""
    pattern = re.compile(r'"%s"\s*:\s*' % re.escape(key))
    for m in pattern.finditer(text):
        start = m.end()
        if text[start : start + 1] not in "{[\"":
            continue
        try:
            yield _JSON_DECODER.raw_decode(text[start:])[0]
        except ValueError:
            continue


def extract_next_data(page_html: str) -> Optional[Dict[str, Any]]:
    """Legacy Pages-Router payload (agar Snapchat kabhi wapas switch kare)."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page_html, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def extract_meta(page_html: str) -> Dict[str, str]:
    """og:/twitter: meta tags (share cards — Snapchat inhe stable rakhta hai)."""
    meta: Dict[str, str] = {}
    for m in re.finditer(r"<meta\b[^>]*>", page_html):
        tag = m.group(0)
        key = re.search(r'(?:property|name)="([^"]+)"', tag)
        val = re.search(r'content="([^"]*)"', tag)
        if key and val:
            meta.setdefault(key.group(1).lower(), htmllib.unescape(val.group(1)))
    canonical = re.search(r'<link rel="canonical" href="([^"]+)"', page_html)
    if canonical:
        meta["canonical"] = canonical.group(1)
    return meta


def extract_json_ld(page_html: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', page_html, re.S):
        try:
            data = json.loads(m.group(1))
        except Exception:
            continue
        if isinstance(data, dict):
            out.append(data)
        elif isinstance(data, list):
            out.extend(d for d in data if isinstance(d, dict))
    return out


def extract_inline_snapcode_svg(page_html: str) -> str:
    """Simplified layout me snapcode inline data-URI SVG ke roop me hota hai."""
    m = re.search(r"(data:image/svg\+xml;base64,[A-Za-z0-9+/=]+)", page_html)
    return m.group(1) if m else ""


# --------------------------------------------------------------------------- #
# Snapchat CDN URL helpers
# --------------------------------------------------------------------------- #
def _snap_bitmoji_1080p(url: str) -> str:
    """
    Cropped Bolt/APS bitmoji (`?scale=0&trim=circle`, webp) ko uncropped
    1080px PNG me badalta hai. (Legacy bitmoji3d objects ke liye.)
    """
    if not url or "/3d/render/" not in url:
        return url
    full = re.sub(r"[?&]scale=0", "", url)
    full = re.sub(r"[?&]trim=circle", "", full)
    if "?" not in full and "&" in full:
        full = full.replace("&", "?", 1)
    try:
        b64 = base64.urlsafe_b64encode(full.encode("utf-8")).decode("ascii").rstrip("=")
        return f"https://cf-st.sc-cdn.net/aps/bolt/{b64}._FMpng"
    except Exception:
        return url


def upgrade_snap_image_url(url: str, size: int = 1080) -> str:
    """
    `._RS0,90_FMpng` / `._RS0,640_FMjpeg` -> `._RS0,1080_FMpng` (format preserve).
    Transform na ho to URL waisa hi return hota hai.
    """
    if not url:
        return ""
    url = url.strip()
    if "/3d/render/" in url:
        return _snap_bitmoji_1080p(url)
    return re.sub(r"(\._RS0,)\d+(?=_)", rf"\g<1>{size}", url)


# Backwards-compatible private alias (purana naam)
_upgrade_snap_avatar_to_1080p = upgrade_snap_image_url


# --------------------------------------------------------------------------- #
# Legacy snapList parser (__NEXT_DATA__ waale payloads ke liye)
# --------------------------------------------------------------------------- #
def _parse_snap_list(snap_list: Any) -> List[MediaItem]:
    if not isinstance(snap_list, list):
        return []
    out: List[MediaItem] = []
    for sn in snap_list:
        if not isinstance(sn, dict):
            continue
        urls = sn.get("snapUrls") or {}
        media_url = _first_str(urls.get("mediaUrl"))
        if not media_url:
            continue
        prev = urls.get("mediaPreviewUrl")
        prev_url = _first_str(prev.get("value") if isinstance(prev, dict) else prev)
        is_video = sn.get("snapMediaType") == 1
        out.append(
            _media(
                is_video=is_video,
                media_url=_unescape_json_url(media_url),
                thumbnail_url=_unescape_json_url(prev_url),
                shortcode=_first_str(sn.get("snapId"))[:24],
                taken_at=_as_int(sn.get("timestampInSec")),
            )
        )
    return out


# --------------------------------------------------------------------------- #
# New payload parsing (tile / playback items)
# --------------------------------------------------------------------------- #
@dataclass
class _Tile:
    kind: str  # "highlight" | "spotlight" | "story"
    media_id: str
    title: str
    snaps: List[MediaItem]
    posted_at: Optional[int]
    thumbnail: str


def _sequence_to_media(sequence: Dict[str, Any]) -> List[MediaItem]:
    items = sequence.get("items") if isinstance(sequence, dict) else None
    if not isinstance(items, list):
        return []
    out: List[MediaItem] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        src = _first_str(it.get("src"), it.get("srcUrl"), it.get("mediaUrl"))
        if not src:
            continue
        kind = str(it.get("kind") or it.get("type") or "").lower()
        out.append(
            _media(
                is_video=kind in ("video", "mp4"),
                media_url=_unescape_json_url(src),
                thumbnail_url=_unescape_json_url(
                    _first_str(it.get("posterSrc"), it.get("posterUrl"), it.get("thumbnailUrl"))
                ),
                shortcode=_first_str(it.get("id"))[:24],
            )
        )
    return out


def _video_to_media(video: Dict[str, Any], fallback_thumb: str = "") -> List[MediaItem]:
    url = _first_str(video.get("videoUrl"), video.get("mediaUrl"))
    if not url:
        return []
    ts_ms = _as_int(video.get("uploadTimestampMs")) or _as_int(video.get("timestampMs"))
    return [
        _media(
            is_video=True,
            media_url=_unescape_json_url(url),
            thumbnail_url=_unescape_json_url(
                _first_str(video.get("posterUrl"), video.get("thumbnailUrl"), fallback_thumb)
            ),
            shortcode=_first_str(video.get("id"), video.get("rawSnapId"))[:24],
            taken_at=(ts_ms // 1000) if ts_ms else None,
        )
    ]


def collect_tiles(flight_text: str) -> List[_Tile]:
    """
    RSC flight stream se saare `playback` items nikaal ke classify karta hai.

    Shapes jo handle hote hain:
      {"playback": {"kind": "spotlight", "video": {...}}, "tile": {...}}
      {"playback": {"kind": "story", "sequence": {"items": [...]}}, "tile": {...}}
    """
    tiles: List[_Tile] = []
    seen: set = set()
    for value in flight_values(flight_text):
        for node in _walk_json(value):
            playback = node.get("playback")
            if not isinstance(playback, dict):
                continue
            tile_meta = node.get("tile") if isinstance(node.get("tile"), dict) else {}
            href = _first_str(tile_meta.get("href"))
            media_id = _first_str(
                tile_meta.get("id"), playback.get("video", {}).get("id") if isinstance(playback.get("video"), dict) else ""
            )
            title = _first_str(tile_meta.get("title"), playback.get("title"), playback.get("video", {}).get("caption") if isinstance(playback.get("video"), dict) else "")
            posted_at = None
            posted_ms = _as_int(node.get("postedAtMs")) or _as_int(playback.get("dateMs"))
            if posted_ms:
                posted_at = posted_ms // 1000 if posted_ms > 10_000_000_000 else posted_ms

            snaps: List[MediaItem] = []
            kind = str(playback.get("kind") or "").lower()

            video = playback.get("video")
            if isinstance(video, dict):
                snaps = _video_to_media(video, _first_str(tile_meta.get("videoPreviewUrl"), tile_meta.get("thumbnailUrl")))
                if not title:
                    title = _first_str(video.get("caption"), tile_meta.get("title"))

            if not snaps:
                sequence = playback.get("sequence")
                if not isinstance(sequence, dict) and isinstance(playback.get("story"), dict):
                    sequence = playback.get("story", {}).get("sequence")
                if isinstance(sequence, dict):
                    snaps = _sequence_to_media(sequence)

            if not snaps:
                continue

            if "/highlight/" in href:
                bucket = "highlight"
                media_id = href.rstrip("/").rsplit("/", 1)[-1] or media_id
            elif "/spotlight/" in href or kind == "spotlight":
                bucket = "spotlight"
                if "/spotlight/" in href:
                    media_id = href.rstrip("/").rsplit("/", 1)[-1] or media_id
            else:
                bucket = "story"

            key = (bucket, media_id or snaps[0].media_url)
            if key in seen:
                continue
            seen.add(key)

            tiles.append(
                _Tile(
                    kind=bucket,
                    media_id=media_id,
                    title=title or media_id,
                    snaps=snaps,
                    posted_at=posted_at,
                    thumbnail=_first_str(tile_meta.get("thumbnailUrl"), snaps[0].thumbnail_url),
                )
            )
    return tiles


# --------------------------------------------------------------------------- #
# Service
# --------------------------------------------------------------------------- #
class SnapchatService:
    """Snapchat Public Profiles, 1080p DPs, Stories, Highlights & Spotlights (2026 layout)."""

    def __init__(
        self,
        cache_ttl: int = 300,
        *,
        timeout: int = 20,
        proxy: Optional[str] = None,
        expand_highlights: bool = True,
        max_highlights: int = 12,
    ) -> None:
        self.cache_ttl = cache_ttl
        self.timeout = timeout
        self.expand_highlights = expand_highlights
        self.max_highlights = max_highlights
        self.proxy = (
            proxy
            or os.getenv("SNAP_PROXY")
            or os.getenv("SNAPCHAT_PROXY")
            or os.getenv("HTTPS_PROXY")
            or os.getenv("https_proxy")
            or None
        )
        self._cache: Dict[str, Tuple[float, SnapProfileResult]] = {}
        self._highlight_cache: Dict[str, Tuple[float, SnapHighlight]] = {}
        self._session = requests.Session()
        self._session.headers.update(self._headers())

    # ---------------------------------------------------------------- HTTP
    @staticmethod
    def _headers(referer: str = "") -> Dict[str, str]:
        headers = {
            "User-Agent": SNAP_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none" if not referer else "same-origin",
            "Sec-Fetch-User": "?1",
            "sec-ch-ua": '"Chromium";v="142", "Google Chrome";v="142", "Not.A/Brand";v="24"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
        }
        if referer:
            headers["Referer"] = referer
        return headers

    @property
    def proxies(self) -> Optional[Dict[str, str]]:
        return {"http": self.proxy, "https": self.proxy} if self.proxy else None

    def _fetch(self, url: str, *, binary: bool = False, tries: int = 3, referer: str = ""):
        """
        GET with TLS impersonation + fingerprint rotation.

        Returns a tiny response object: .status_code / .text / .content / .url.
        """
        last_error: Optional[Exception] = None
        for attempt in range(tries):
            impersonate = _IMPERSONATIONS[attempt % len(_IMPERSONATIONS)]
            try:
                if _curl_requests is not None:
                    resp = _curl_requests.get(
                        url,
                        impersonate=impersonate,
                        headers=self._headers(referer),
                        timeout=self.timeout,
                        allow_redirects=True,
                        proxies=self.proxies,
                    )
                else:
                    resp = self._session.get(
                        url,
                        headers=self._headers(referer),
                        timeout=self.timeout,
                        allow_redirects=True,
                        proxies=self.proxies,
                    )
                if resp.status_code in (403, 429, 503) and attempt < tries - 1:
                    logger.debug("Snapchat %s on %s (attempt %s) — retrying", resp.status_code, url, attempt + 1)
                    time.sleep(0.6 * (attempt + 1) + random.random() * 0.4)
                    continue
                return resp
            except Exception as exc:  # network / TLS errors
                last_error = exc
                logger.debug("Snapchat fetch error %s: %s", url, exc)
                if attempt < tries - 1:
                    time.sleep(0.6 * (attempt + 1))

        if _curl_requests is None:
            raise SnapchatError(
                "Snapchat ne request block kar di (bot protection). Fix:\n"
                "`pip install curl_cffi` (Chrome TLS impersonation) "
                "ya `SNAP_PROXY=http://user:pass@host:port` env set karein."
            )
        raise SnapchatError(f"Snapchat se connect nahi ho paya: {last_error}")

    def _get_html(self, url: str) -> str:
        resp = self._fetch(url)
        if resp.status_code == 404:
            raise SnapchatError("404", )  # caller friendly message banata hai
        if resp.status_code == 403:
            raise SnapchatError(
                "Snapchat ne HTTP 403 (Forbidden) diya — IP/WAF block.\n"
                "Fix: `pip install curl_cffi` ya `SNAP_PROXY` env set karein."
            )
        if resp.status_code != 200:
            raise SnapchatError(f"Snapchat server response HTTP {resp.status_code}. Thodi der baad try karein.")
        return resp.text

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _split_flight(page_html: str) -> Tuple[str, List[Any]]:
        flight = extract_flight_text(page_html)
        return flight, flight_values(flight)

    def _download_image(self, urls: Iterable[str]) -> Tuple[str, bytes]:
        """Pehla successful image URL + bytes deta hai (1080p try, phir original)."""
        tried: set = set()
        for url in urls:
            if not url:
                continue
            # pehle 1080p upgrade, phir original (original kabhi kabhi 403/400 deta hai)
            for candidate in (upgrade_snap_image_url(url), url):
                if not candidate or candidate in tried:
                    continue
                tried.add(candidate)
                try:
                    resp = self._fetch(candidate, binary=True, tries=2)
                    if resp.status_code == 200 and len(resp.content) > 500:
                        return candidate, resp.content
                except Exception as exc:
                    logger.debug("image fetch failed %s: %s", candidate[:90], exc)
        return "", b""

    # ------------------------------------------------------------- profile
    def get_profile(self, username: str) -> SnapProfileResult:
        clean = (username or "").strip().lstrip("@").lower()
        if not SNAP_USER_RE.match(clean):
            raise SnapchatError("Invalid Snapchat username! Example: `/snap mrbeast`")

        now = time.time()
        cached = self._cache.get(clean)
        if cached and (now - cached[0]) < self.cache_ttl:
            return cached[1]

        profile_url = f"{BASE}/@{clean}"
        try:
            page_html = self._get_html(profile_url)
        except SnapchatError as exc:
            if str(exc).strip() == "404":
                raise SnapchatError(
                    f"👻 Snapchat par `@{clean}` naam ka koi public account nahi mila!"
                ) from None
            raise
        flight, values = self._split_flight(page_html)
        meta = extract_meta(page_html)
        json_ld = extract_json_ld(page_html)

        # ---- 1. Public (creator) profile object ------------------------
        pinfo: Dict[str, Any] = {}
        for value in values:
            for node in _walk_json(value):
                candidate = node.get("publicProfile")
                if isinstance(candidate, dict) and candidate.get("username"):
                    pinfo = candidate
                    break
            if pinfo:
                break
        if not pinfo:
            for candidate in iter_json_after_key(flight, "publicProfile"):
                if isinstance(candidate, dict) and candidate.get("username"):
                    pinfo = candidate
                    break

        # ---- 2. Legacy __NEXT_DATA__ fallback --------------------------
        legacy = extract_next_data(page_html)
        legacy_up: Dict[str, Any] = {}
        legacy_stories: List[MediaItem] = []
        legacy_highlights: List[SnapHighlight] = []
        legacy_spotlights: List[MediaItem] = []
        if legacy:
            page_props = ((legacy.get("props") or {}).get("pageProps")) or {}
            legacy_up = page_props.get("userProfile") or {}
            legacy_stories = _parse_snap_list((page_props.get("story") or {}).get("snapList"))
            for idx, hl in enumerate(page_props.get("curatedHighlights") or []):
                if not isinstance(hl, dict):
                    continue
                snaps = _parse_snap_list(hl.get("snapList"))
                if not snaps:
                    continue
                title = _first_str(hl.get("storyTitle")) or f"Highlight #{idx + 1}"
                hid = _first_str(hl.get("highlightId"), hl.get("storyId")) or str(idx)
                legacy_highlights.append(
                    SnapHighlight(index=len(legacy_highlights), highlight_id=hid, title=title, snaps=snaps)
                )
            for sp in page_props.get("spotlightHighlights") or []:
                if isinstance(sp, dict):
                    legacy_spotlights.extend(_parse_snap_list(sp.get("snapList")))

        if not pinfo and not legacy_up:
            # Simplified (normal account) layout — JSON-LD ProfilePage se naam
            person = next(
                (
                    ld.get("mainEntity")
                    for ld in json_ld
                    if ld.get("@type") == "ProfilePage" and isinstance(ld.get("mainEntity"), dict)
                ),
                None,
            )
            if not person and not meta.get("og:title"):
                raise SnapchatError(f"👻 Snapchat par `@{clean}` naam ka koi account nahi mila!")

        uname = clean
        display_name = ""
        bio = ""
        subscribers: Optional[int] = None
        verified = False
        website = ""
        address = ""
        category = ""
        is_creator = False
        raw_front = ""
        raw_bg = ""
        has_bitmoji = False
        related: List[Dict[str, str]] = []
        bitmoji_front = bitmoji_bg = ""

        def _bitmoji_pair(blob: Any) -> Tuple[str, str]:
            if not isinstance(blob, dict):
                return ("", "")
            avatar = blob.get("avatarImage") or {}
            background = blob.get("backgroundImage") or {}
            front = _first_str(avatar.get("fallbackUrl"), avatar.get("url"))
            bg = _first_str(background.get("fallbackUrl"), background.get("url"))
            return (front, bg)

        if pinfo:
            is_creator = True
            uname = _first_str(pinfo.get("username")) or clean
            display_name = _first_str(pinfo.get("title")) or uname
            bio = _first_str(pinfo.get("bio"))
            subscribers = _as_int(pinfo.get("subscriberCount"))
            badge = pinfo.get("badge")
            verified = bool(badge) and badge not in (0, "0", "NONE", "none", False)
            website = _first_str(pinfo.get("websiteUrl"))
            address = _first_str(pinfo.get("address"))
            raw_front = _first_str(pinfo.get("profilePictureUrl"))
            raw_bg = _first_str(
                pinfo.get("squareHeroImageUrl"), pinfo.get("heroImageUrl"), pinfo.get("backgroundImageUrl")
            )
            bitmoji_front, bitmoji_bg = _bitmoji_pair(pinfo.get("bitmoji3d"))
            has_bitmoji = bool(bitmoji_front or bitmoji_bg or pinfo.get("bitmojiAvatarId"))
            sub_label = _first_str(pinfo.get("subcategoryLabelId"))
            cat = _as_int(pinfo.get("category"))
            category = _first_str(
                pinfo.get("categoryName"),
                re.sub(r"^public-profile-subcategory-(?:v\d+-)?", "", sub_label).replace("-", " "),
                cat if cat is not None else "",
            )
            for rel in pinfo.get("relatedAccounts") or []:
                if isinstance(rel, dict) and rel.get("username"):
                    related.append(
                        {
                            "username": _first_str(rel.get("username")),
                            "display_name": _first_str(rel.get("displayName")),
                            "avatar_url": _first_str(rel.get("profilePictureUrl")),
                        }
                    )
        elif legacy_up:
            is_creator = bool(legacy_up.get("publicProfileInfo"))
            node = legacy_up.get("publicProfileInfo") or legacy_up.get("userInfo") or {}
            uname = _first_str(node.get("username")) or clean
            display_name = _first_str(node.get("title"), node.get("displayName")) or uname
            bio = _first_str(node.get("bio"))
            subscribers = _as_int(node.get("subscriberCount"))
            badge = node.get("badge")
            verified = badge == 1 or (bool(badge) and badge not in (0, "0", False))
            website = _first_str(node.get("websiteUrl"))
            address = _first_str(node.get("address"))
            raw_front = _first_str(node.get("profilePictureUrl"))
            raw_bg = _first_str(node.get("squareHeroImageUrl"), node.get("heroImageUrl"))
            bitmoji_front, bitmoji_bg = _bitmoji_pair(node.get("bitmoji3d"))
            has_bitmoji = bool(bitmoji_front or bitmoji_bg)
        else:
            person = next(
                (
                    ld.get("mainEntity")
                    for ld in json_ld
                    if ld.get("@type") == "ProfilePage" and isinstance(ld.get("mainEntity"), dict)
                ),
                {},
            ) or {}
            display_name = (
                _first_str(person.get("name"))
                or re.sub(r"\s+on Snapchat$", "", meta.get("og:title", "")).strip()
                or clean
            )
            bio = re.sub(r"\s*\(@[^)]+\).*$", "", meta.get("og:description", "")).strip()
            if bio.lower().startswith(f"{display_name.lower()} is on snapchat"):
                bio = ""
            raw_front = meta.get("og:image", "")

        # ---- avatar / background / snapcode ---------------------------
        snapcode_url = SNAPCODE_URL.format(user=uname)
        candidates: List[str] = []
        # share-card image (`/@user/preview/facebook.jpg`) square avatar nahi hota
        if raw_front and "/preview/" not in raw_front:
            candidates.append(raw_front)
        if bitmoji_front:
            candidates.append(_snap_bitmoji_1080p(bitmoji_front))
        candidates.append(PREVIEW_SQUARE_URL.format(user=uname))
        if raw_front:
            candidates.append(raw_front)
        candidates.append(snapcode_url)

        avatar_url, avatar_bytes = self._download_image(candidates)
        if not avatar_bytes:
            inline = extract_inline_snapcode_svg(page_html)
            if inline:
                try:
                    avatar_bytes = base64.b64decode(inline.split(",", 1)[1])
                    avatar_url = SNAPCODE_URL.format(user=uname)
                except Exception:
                    avatar_bytes = b""
        if not avatar_bytes:
            raise SnapchatError(f"@{uname} ki Snapchat image download nahi ho payi.")

        background_url, background_bytes = "", None
        if raw_bg or bitmoji_bg:
            background_url, background_bytes = self._download_image(
                [u for u in (raw_bg, _snap_bitmoji_1080p(bitmoji_bg)) if u]
            )
            if background_bytes and background_bytes == avatar_bytes:
                background_url, background_bytes = "", None
            if not background_bytes:
                background_url = ""

        # ---- stories / highlights / spotlights ------------------------
        stories: List[MediaItem] = []
        spotlights: List[MediaItem] = []
        highlights: List[SnapHighlight] = []

        if legacy_stories or legacy_highlights or legacy_spotlights:
            stories = legacy_stories
            highlights = legacy_highlights
            spotlights = legacy_spotlights

        tiles = collect_tiles(flight) if flight else []
        # Non-creator accounts: og:image preview me story aksar tile ke roop me
        seen_spotlights: set = set()
        for tile in tiles:
            if tile.kind == "highlight":
                highlights.append(
                    SnapHighlight(
                        index=len(highlights),
                        highlight_id=tile.media_id,
                        title=tile.title,
                        snaps=tile.snaps,
                    )
                )
            elif tile.kind == "spotlight":
                for item in tile.snaps:
                    key = item.media_url.split("?")[0]
                    if key in seen_spotlights:
                        continue
                    seen_spotlights.add(key)
                    spotlights.append(item)
            else:
                stories.extend(tile.snaps)

        # highlight click-through: poore snaps `/@user/highlight/<id>` page se
        if highlights and self.expand_highlights:
            # NOTE: saari highlights list me rehti hain — sirf pehli `max_highlights`
            # ka full album expand hota hai (warna 30+ extra requests lagti hain).
            targets = list(enumerate(highlights))[: self.max_highlights]

            def _expand(pair: Tuple[int, SnapHighlight]) -> Optional[Tuple[int, SnapHighlight]]:
                idx, hl = pair
                try:
                    full = self.get_highlight(uname, hl.highlight_id, title=hl.title)
                except Exception as exc:
                    logger.debug("highlight expand failed %s: %s", hl.highlight_id, exc)
                    return None
                if not full.snaps:
                    return None
                return (
                    idx,
                    SnapHighlight(
                        index=idx,
                        highlight_id=full.highlight_id,
                        title=full.title or hl.title,
                        snaps=full.snaps,
                    ),
                )

            if _curl_requests is not None and len(targets) > 1:
                # parallel expansion (curl_cffi per-call session => thread safe)
                with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
                    for done in pool.map(_expand, targets):
                        if done:
                            highlights[done[0]] = done[1]
            else:
                for pair in targets:
                    done = _expand(pair)
                    if done:
                        highlights[done[0]] = done[1]

        result = SnapProfileResult(
            username=uname,
            display_name=display_name or uname,
            bio=bio,
            subscribers=subscribers,
            is_verified=verified,
            website_url=website,
            address=address,
            is_public_creator=is_creator,
            avatar_url=avatar_url,
            avatar_bytes=avatar_bytes,
            background_url=background_url,
            background_bytes=background_bytes,
            snapcode_url=snapcode_url,
            has_bitmoji_3d=has_bitmoji,
            stories=stories,
            highlights=highlights,
            spotlights=spotlights,
            category=category,
            related_accounts=related,
        )
        self._cache[clean] = (now, result)
        self._cache[uname.lower()] = (now, result)
        return result

    # ----------------------------------------------------------- highlight
    def get_highlight(self, username: str, highlight_id: str, title: str = "") -> SnapHighlight:
        """`/@user/highlight/<id>` page se highlight ke saare snaps."""
        uname = (username or "").strip().lstrip("@").lower()
        key = f"{uname}:{highlight_id}"
        now = time.time()
        cached = self._highlight_cache.get(key)
        if cached and (now - cached[0]) < self.cache_ttl:
            return cached[1]

        page_html = self._get_html(f"{BASE}/@{uname}/highlight/{highlight_id}")
        flight, _ = self._split_flight(page_html)

        snaps: List[MediaItem] = []
        seq_title = ""
        meta = extract_meta(page_html)
        for sequence in iter_json_after_key(flight, "sequence"):
            if isinstance(sequence, dict):
                parsed = _sequence_to_media(sequence)
                if len(parsed) >= len(snaps):
                    snaps = parsed
        # fallback: tiles (kabhi highlight page tile list deta hai)
        if not snaps:
            for tile in collect_tiles(flight):
                if tile.kind == "highlight" and tile.media_id == highlight_id:
                    snaps = tile.snaps
                    break
            if not snaps:
                for tile in collect_tiles(flight):
                    snaps = tile.snaps
                    break
        snap_title = _first_str(meta.get("og:description"))
        if snap_title:
            m = re.match(r"(.+?) by .+? \(@", snap_title)
            seq_title = m.group(1).strip() if m else ""

        if not snaps:
            raise SnapchatError("Ye Snapchat highlight ab available nahi hai (expire/private).")

        highlight = SnapHighlight(
            index=0,
            highlight_id=highlight_id,
            title=title or seq_title or highlight_id,
            snaps=snaps,
        )
        self._highlight_cache[key] = (now, highlight)
        return highlight

    # ------------------------------------------------------------ snapcode
    def download_snapcode_bytes(self, username: str, png: bool = True) -> bytes:
        uname = (username or "").strip().lstrip("@").lower()
        if not SNAP_USER_RE.match(uname):
            raise SnapchatError("Invalid Snapchat username!")
        url = (SNAPCODE_URL if png else SNAPCODE_SVG_URL).format(user=uname)
        try:
            resp = self._fetch(url)
        except SnapchatError:
            raise
        if resp.status_code == 200 and len(resp.content) > 500:
            return resp.content
        # fallback: profile page ke inline SVG snapcode se PNG nahi banta, to SVG do
        try:
            svg = self._fetch(SNAPCODE_SVG_URL.format(user=uname))
            if svg.status_code == 200 and len(svg.content) > 500:
                return svg.content
        except Exception:
            pass
        raise SnapchatError(f"@{uname} ka Snapcode download nahi ho paya (username exist nahi karta?).")

    # ------------------------------------------- spotlight / share links
    def _parse_spotlight_page(self, page_html: str, spotlight_id: str = "") -> Tuple[str, List[MediaItem]]:
        flight, values = self._split_flight(page_html)
        meta = extract_meta(page_html)
        title = _first_str(meta.get("og:title")) or "🔥 Snapchat Spotlight"

        best: Optional[MediaItem] = None
        fallback: Optional[MediaItem] = None
        for value in values:
            for node in _walk_json(value):
                if not isinstance(node, dict):
                    continue
                urls_candidate = node.get("videoUrl")
                if not isinstance(urls_candidate, str) or not urls_candidate.startswith("http"):
                    continue
                media = _video_to_media(node)[0] if _video_to_media(node) else None
                if media is None:
                    continue
                vid = _first_str(node.get("id"), node.get("rawSnapId"))
                if spotlight_id and vid == spotlight_id:
                    best = media
                    break
                if fallback is None and _first_str(node.get("postingUsername")):
                    fallback = media
            if best:
                break
        chosen = best or fallback
        if chosen is None:
            # page ke andar plain JSON string form me videoUrl
            for value in iter_json_after_key(flight, "videoUrl"):
                if isinstance(value, str) and value.startswith("http"):
                    chosen = _media(is_video=True, media_url=_unescape_json_url(value))
                    break
        if chosen is not None:
            caption = _first_str(meta.get("og:title"))
            return (title if not caption else caption, [chosen])
        return (title, [])

    def download_share_or_spotlight_url(self, url: str) -> Tuple[str, List[MediaItem]]:
        """
        Kisi bhi Snapchat share link ko resolve karta hai:
          t.snapchat.com/<id>, /@user/spotlight/<id>, /@user/highlight/<id>,
          /@user/story/<id>, /spotlight/<id>, /t/<id>
        """
        resp = self._fetch(url)
        if resp.status_code == 404:
            raise SnapchatError("Ye Snapchat link expire ho chuka hai ya private hai.")
        if resp.status_code != 200:
            raise SnapchatError(
                f"Ye Snapchat link open nahi ho paya (HTTP {resp.status_code}). "
                "`pip install curl_cffi` ya SNAP_PROXY try karein."
            )

        final_url = resp.url or url
        page_html = resp.text or ""
        flight, _ = self._split_flight(page_html)

        m_spot = re.search(r"/spotlight/([^/?#]+)", final_url)
        m_hl = re.search(r"/highlight/([^/?#]+)", final_url)
        m_story = re.search(r"/@([A-Za-z0-9._-]+)/story/([^/?#]+)", final_url)
        m_prof = re.search(r"snapchat\.com/(?:@|add/)([A-Za-z0-9._-]+)", final_url)

        # ---- spotlight ------------------------------------------------
        if m_spot:
            sid = m_spot.group(1)
            title, media = self._parse_spotlight_page(page_html, sid)
            if media:
                return (title, media)
            for tile in collect_tiles(flight):
                if tile.kind == "spotlight" and (not sid or tile.media_id == sid):
                    return (tile.title, tile.snaps)
            raise SnapchatError("Spotlight video ka media URL nahi mila (link expire ho sakta hai).")

        # ---- highlight ------------------------------------------------
        if m_hl:
            hid = m_hl.group(1)
            snaps: List[MediaItem] = []
            for sequence in iter_json_after_key(flight, "sequence"):
                if isinstance(sequence, dict):
                    parsed = _sequence_to_media(sequence)
                    if len(parsed) >= len(snaps):
                        snaps = parsed
            if not snaps:
                for tile in collect_tiles(flight):
                    snaps = tile.snaps
                    if snaps:
                        break
            if snaps:
                user = m_prof.group(1) if m_prof else ""
                title = f"👻 @{user} — Highlight" if user else "👻 Snapchat Highlight"
                return (title, snaps)
            raise SnapchatError("Ye Snapchat highlight expire ho chuka hai ya private hai.")

        # ---- story (single snap / legacy story link) ------------------
        if m_story and not re.search(r"/highlight/|/spotlight/", final_url):
            for tile in collect_tiles(flight):
                if tile.snaps:
                    return (tile.title, tile.snaps)
            for sequence in iter_json_after_key(flight, "sequence"):
                if isinstance(sequence, dict):
                    snaps = _sequence_to_media(sequence)
                    if snaps:
                        return (f"👻 @{m_story.group(1)} — Snapchat Story", snaps)

        # ---- redirect landed on a profile -----------------------------
        if m_prof and not re.search(r"/spotlight/|/highlight/", final_url):
            prof = self.get_profile(m_prof.group(1))
            items = prof.stories or [s for hl in prof.highlights for s in hl.snaps]
            if items:
                return (f"👻 @{prof.username} — Snapchat Story & Highlights", items)
            if prof.spotlights:
                return (f"👻 @{prof.username} — Snapchat Spotlight", prof.spotlights)
            raise SnapchatError(f"@{prof.username} ki abhi koi active Public Snapchat Story nahi hai.")

        # ---- legacy / generic fallbacks --------------------------------
        title = _first_str(extract_meta(page_html).get("og:title")) or "🔥 Snapchat Spotlight"

        og_video = extract_meta(page_html).get("og:video")
        if og_video and og_video.startswith("http"):
            return (title, [_media(is_video=True, media_url=_unescape_json_url(og_video))])

        m_content = re.search(r'"contentUrl"\s*:\s*"(https://[^"]+)"', page_html)
        if m_content:
            return (
                title,
                [_media(is_video=True, media_url=_unescape_json_url(m_content.group(1)))],
            )

        norm = page_html.split('"upNext"', 1)[0].replace("\\u0026", "&").replace("\\/", "/")
        for candidate in re.findall(
            r"https://(?:cf-st|bolt-gcdn)\.sc-cdn\.net/(?:d|n|br)/[A-Za-z0-9_-]+\.\d+\.[A-Za-z0-9._?=&%-]+",
            norm,
        ):
            return (title, [_media(is_video=True, media_url=htmllib.unescape(candidate))])

        raise SnapchatError("Ye Snapchat Spotlight/Story link expire ho chuka hai ya private hai.")


# --------------------------------------------------------------------------- #
# CLI self-test:  python snapchat_service.py mrbeast
# --------------------------------------------------------------------------- #
def _main() -> None:  # pragma: no cover
    import argparse

    parser = argparse.ArgumentParser(description="Snapchat downloader self-test")
    parser.add_argument("target", help="username, @username, profile URL or spotlight/highlight link")
    parser.add_argument("--json", action="store_true", help="raw JSON dump")
    parser.add_argument("--no-highlights", action="store_true", help="skip highlight expansion")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if os.getenv("SNAP_DEBUG") else logging.WARNING)
    service = SnapchatService(expand_highlights=not args.no_highlights)
    kind, value = parse_snapchat_input(args.target)

    if kind == "username":
        profile = service.get_profile(value)
        if args.json:
            print(
                json.dumps(
                    {
                        "username": profile.username,
                        "display_name": profile.display_name,
                        "bio": profile.bio,
                        "subscribers": profile.subscribers,
                        "verified": profile.is_verified,
                        "website": profile.website_url,
                        "creator": profile.is_public_creator,
                        "avatar_url": profile.avatar_url,
                        "avatar_bytes": len(profile.avatar_bytes),
                        "background_url": profile.background_url,
                        "background_bytes": len(profile.background_bytes or b""),
                        "snapcode_url": profile.snapcode_url,
                        "bitmoji3d": profile.has_bitmoji_3d,
                        "stories": len(profile.stories),
                        "highlights": [
                            {"title": h.title, "id": h.highlight_id, "snaps": len(h.snaps)}
                            for h in profile.highlights
                        ],
                        "spotlights": [
                            {"video": s.is_video, "url": s.media_url[:110]} for s in profile.spotlights
                        ],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return
        print(f"👻 @{profile.username} — {profile.display_name}")
        print(f"   creator: {profile.is_public_creator} | verified: {profile.is_verified} | subs: {profile.subscribers}")
        if profile.bio:
            print(f"   bio: {profile.bio[:120]}")
        if profile.website_url:
            print(f"   site: {profile.website_url}")
        print(f"   avatar: {profile.avatar_url} ({len(profile.avatar_bytes)} bytes)")
        print(f"   cover : {profile.background_url or '-'} ({len(profile.background_bytes or b'')} bytes)")
        print(f"   snapcode: {profile.snapcode_url}")
        print(f"   stories: {len(profile.stories)} | highlights: {len(profile.highlights)} | spotlights: {len(profile.spotlights)}")
        for hl in profile.highlights:
            first = hl.snaps[0].media_url[:90] if hl.snaps else "-"
            print(f"     • {hl.title[:40]:40s} {len(hl.snaps):2d} snaps  {first}")
        for sp in profile.spotlights[:5]:
            print(f"     ▶ {sp.media_url[:100]}")
    else:
        title, items = service.download_share_or_spotlight_url(value)
        print(f"🎬 {title} — {len(items)} item(s)")
        for item in items:
            print(f"   {'VIDEO' if item.is_video else 'IMAGE'} {item.media_url[:120]}")


if __name__ == "__main__":  # pragma: no cover
    try:
        _main()
    except SnapchatError as err:
        print(f"❌ {err}")
        raise SystemExit(1)
