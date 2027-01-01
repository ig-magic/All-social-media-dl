"""
Lightweight Temp-File Admin Store & Live Search Tracker (NO Database!)
======================================================================
Stores runtime bot statistics, user profiles, and per-user search histories
strictly in memory + a single temporary file in `/tmp` (no SQLite/SQL/DB).
Also generates on-demand temporary `.txt` report files in `/tmp` for the Admin.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_TMP_PATH = os.path.join(tempfile.gettempdir(), "instprodl_admin_history.tmp.json")


def now_ist_str() -> str:
    return datetime.now(IST).strftime("%d %b %Y, %I:%M:%S %p")


class AdminTempStore:
    """Thread-safe temp-file-backed tracker for users, searches, and bot metrics."""

    def __init__(self, tmp_path: str = DEFAULT_TMP_PATH) -> None:
        self.tmp_path = tmp_path
        self._lock = threading.Lock()
        self.started_at = time.time()
        self.started_ist = now_ist_str()

        # Parse ADMIN_IDS from env (defaults include owner chat_id 7707859083)
        raw_ids = os.getenv("ADMIN_IDS", "7707859083")
        self.admin_ids: Set[int] = set()
        for part in raw_ids.replace(";", ",").split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                self.admin_ids.add(int(part))
        if not self.admin_ids:
            self.admin_ids.add(7707859083)

        self.live_alerts_enabled: bool = True
        self.self_alerts_enabled: bool = True

        self.metrics: Dict[str, int] = {
            "total_searches": 0,
            "ig_searches": 0,
            "snap_searches": 0,
            "tg_searches": 0,
            "yt_searches": 0,
            "pics_sent": 0,
            "stories_sent": 0,
            "posts_sent": 0,
            "videos_sent": 0,
            "errors_caught": 0,
        }
        # uid_str -> user dict
        self.users: Dict[str, Dict[str, Any]] = {}
        # latest global searches (newest first, capped at 500)
        self.global_searches: List[Dict[str, Any]] = []

        self._load_from_tmp()

    def is_admin(self, user_id: Optional[int]) -> bool:
        return bool(user_id is not None and int(user_id) in self.admin_ids)

    def _load_from_tmp(self) -> None:
        if not os.path.exists(self.tmp_path):
            self._flush_to_tmp_unlocked()
            return
        try:
            with open(self.tmp_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                saved_metrics = data.get("metrics") or {}
                for k in self.metrics:
                    if isinstance(saved_metrics.get(k), int):
                        self.metrics[k] = saved_metrics[k]
                if isinstance(data.get("users"), dict):
                    self.users = data["users"]
                if isinstance(data.get("global_searches"), list):
                    self.global_searches = data["global_searches"][:500]
                if isinstance(data.get("live_alerts_enabled"), bool):
                    self.live_alerts_enabled = data["live_alerts_enabled"]
                if isinstance(data.get("self_alerts_enabled"), bool):
                    self.self_alerts_enabled = data["self_alerts_enabled"]
        except Exception as exc:
            logger.warning("Could not read temp admin file %s: %s", self.tmp_path, exc)

    def _flush_to_tmp_unlocked(self) -> None:
        payload = {
            "updated_at": now_ist_str(),
            "live_alerts_enabled": self.live_alerts_enabled,
            "self_alerts_enabled": self.self_alerts_enabled,
            "metrics": self.metrics,
            "users": self.users,
            "global_searches": self.global_searches[:500],
        }
        try:
            tmp_dir = os.path.dirname(self.tmp_path) or tempfile.gettempdir()
            fd, swap_path = tempfile.mkstemp(prefix="adm_swap_", suffix=".tmp", dir=tmp_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(swap_path, self.tmp_path)
        except Exception as exc:
            logger.warning("Could not write temp admin file %s: %s", self.tmp_path, exc)

    def touch_user(self, tg_user: Any) -> Dict[str, Any]:
        """Register or update basic Telegram user metadata when they open/use the bot."""
        if tg_user is None:
            return {}
        uid = str(tg_user.id)
        full_name = " ".join(
            p for p in [getattr(tg_user, "first_name", ""), getattr(tg_user, "last_name", "")] if p
        ).strip() or "Unknown"
        uname = getattr(tg_user, "username", None) or ""
        lang = getattr(tg_user, "language_code", None) or ""
        ts = now_ist_str()

        with self._lock:
            u = self.users.get(uid)
            if not u:
                u = {
                    "user_id": int(tg_user.id),
                    "full_name": full_name,
                    "username": uname,
                    "language_code": lang,
                    "first_seen": ts,
                    "last_seen": ts,
                    "total_searches": 0,
                    "ig_count": 0,
                    "snap_count": 0,
                    "tg_count": 0,
                    "yt_count": 0,
                    "searches": [],
                }
                self.users[uid] = u
            else:
                u["full_name"] = full_name
                u["username"] = uname
                if lang:
                    u["language_code"] = lang
                u["last_seen"] = ts
            self._flush_to_tmp_unlocked()
            return dict(u)

    def record_search(
        self,
        tg_user: Any,
        app_code: str,
        action_label: str,
        query_text: str,
        result_status: str,
    ) -> Dict[str, Any]:
        """Record a user search in memory + `/tmp` temp file and return entry metadata."""
        ts = now_ist_str()
        uid_int = int(getattr(tg_user, "id", 0) or 0)
        uid = str(uid_int)
        full_name = " ".join(
            p for p in [getattr(tg_user, "first_name", ""), getattr(tg_user, "last_name", "")] if p
        ).strip() or "Unknown"
        uname = getattr(tg_user, "username", None) or ""
        lang = getattr(tg_user, "language_code", None) or ""

        app_norm = app_code.lower().strip()
        app_display = {
            "ig": "📸 Instagram",
            "snap": "👻 Snapchat",
            "tg": "✈️ Telegram",
            "yt": "🎬 YouTube",
        }.get(app_norm, app_code)

        entry = {
            "time": ts,
            "user_id": uid_int,
            "full_name": full_name,
            "username": uname,
            "app_code": app_norm,
            "app": app_display,
            "action": action_label,
            "query": query_text[:300],
            "status": result_status[:200],
        }

        with self._lock:
            self.metrics["total_searches"] += 1
            if app_norm == "ig":
                self.metrics["ig_searches"] += 1
            elif app_norm == "snap":
                self.metrics["snap_searches"] += 1
            elif app_norm == "tg":
                self.metrics["tg_searches"] += 1
            elif app_norm == "yt":
                self.metrics["yt_searches"] += 1

            u = self.users.get(uid)
            if not u:
                u = {
                    "user_id": uid_int,
                    "full_name": full_name,
                    "username": uname,
                    "language_code": lang,
                    "first_seen": ts,
                    "last_seen": ts,
                    "total_searches": 0,
                    "ig_count": 0,
                    "snap_count": 0,
                    "tg_count": 0,
                    "yt_count": 0,
                    "searches": [],
                }
                self.users[uid] = u

            u["full_name"] = full_name
            u["username"] = uname
            u["last_seen"] = ts
            u["total_searches"] = int(u.get("total_searches", 0)) + 1
            if app_norm == "ig":
                u["ig_count"] = int(u.get("ig_count", 0)) + 1
            elif app_norm == "snap":
                u["snap_count"] = int(u.get("snap_count", 0)) + 1
            elif app_norm == "tg":
                u["tg_count"] = int(u.get("tg_count", 0)) + 1
            elif app_norm == "yt":
                u["yt_count"] = int(u.get("yt_count", 0)) + 1

            u_searches: List[Dict[str, Any]] = u.setdefault("searches", [])
            u_searches.insert(0, entry)
            del u_searches[200:]  # keep latest 200 per user in temp file

            self.global_searches.insert(0, entry)
            del self.global_searches[500:]

            user_total = u["total_searches"]
            self._flush_to_tmp_unlocked()

        entry_out = dict(entry)
        entry_out["user_total_searches"] = user_total
        return entry_out

    def bump_metric(self, key: str, delta: int = 1) -> None:
        with self._lock:
            self.metrics[key] = int(self.metrics.get(key, 0)) + delta
            self._flush_to_tmp_unlocked()

    def toggle_live_alerts(self) -> bool:
        with self._lock:
            self.live_alerts_enabled = not self.live_alerts_enabled
            self._flush_to_tmp_unlocked()
            return self.live_alerts_enabled

    def toggle_self_alerts(self) -> bool:
        with self._lock:
            self.self_alerts_enabled = not self.self_alerts_enabled
            self._flush_to_tmp_unlocked()
            return self.self_alerts_enabled

    def clear_history(self) -> None:
        with self._lock:
            for k in self.metrics:
                self.metrics[k] = 0
            self.users.clear()
            self.global_searches.clear()
            self._flush_to_tmp_unlocked()

    def tmp_file_size_kb(self) -> float:
        try:
            return round(os.path.getsize(self.tmp_path) / 1024.0, 1)
        except Exception:
            return 0.0

    def uptime_human(self) -> str:
        sec = max(0, int(time.time() - self.started_at))
        hrs, rem = divmod(sec, 3600)
        mins, s = divmod(rem, 60)
        if hrs > 0:
            return f"{hrs}h {mins}m {s}s"
        if mins > 0:
            return f"{mins}m {s}s"
        return f"{s}s"

    def get_sorted_users(self) -> List[Dict[str, Any]]:
        with self._lock:
            items = [dict(v) for v in self.users.values()]
        items.sort(key=lambda u: int(u.get("total_searches", 0)), reverse=True)
        return items

    def get_user(self, uid: str | int) -> Optional[Dict[str, Any]]:
        with self._lock:
            u = self.users.get(str(uid))
            return dict(u) if u else None

    def get_recent_searches(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(x) for x in self.global_searches[:limit]]

    def create_export_temp_txt(self, target_uid: Optional[str] = None) -> str:
        """Write a human-readable `.txt` report into `/tmp` and return its file path."""
        with self._lock:
            lines: List[str] = [
                "============================================================",
                "   3-IN-1 SOCIAL DOWNLOADER BOT — ADMIN TEMP REPORT",
                f"   Generated (IST): {now_ist_str()}",
                f"   Temp Store File: {self.tmp_path} ({self.tmp_file_size_kb()} KB)",
                "============================================================",
                "",
            ]
            if target_uid:
                u = self.users.get(str(target_uid))
                if not u:
                    lines.append(f"User ID {target_uid} not found.")
                else:
                    lines.extend(
                        [
                            f"USER DETAILS:",
                            f"  Name           : {u.get('full_name')}",
                            f"  Username       : @{u.get('username') or 'N/A'}",
                            f"  User ID        : {u.get('user_id')}",
                            f"  Language       : {u.get('language_code') or 'N/A'}",
                            f"  First Seen     : {u.get('first_seen')}",
                            f"  Last Active    : {u.get('last_seen')}",
                            f"  Total Searches : {u.get('total_searches')} "
                            f"(IG: {u.get('ig_count', 0)}, Snap: {u.get('snap_count', 0)}, TG: {u.get('tg_count', 0)})",
                            "",
                            "SEARCH HISTORY (Newest First):",
                            "------------------------------------------------------------",
                        ]
                    )
                    for idx, s in enumerate(u.get("searches") or [], 1):
                        lines.append(
                            f"{idx}. [{s.get('time')}] {s.get('app')} | {s.get('action')} | "
                            f"Query: {s.get('query')} | {s.get('status')}"
                        )
            else:
                lines.extend(
                    [
                        "BOT SUMMARY METRICS:",
                        f"  Bot Started (IST) : {self.started_ist}",
                        f"  Uptime            : {self.uptime_human()}",
                        f"  Unique Users      : {len(self.users)}",
                        f"  Total Searches    : {self.metrics['total_searches']}",
                        f"    - Instagram     : {self.metrics['ig_searches']}",
                        f"    - Snapchat      : {self.metrics['snap_searches']}",
                        f"    - Telegram      : {self.metrics['tg_searches']}",
                        f"  HD DPs Sent       : {self.metrics['pics_sent']}",
                        f"  Stories/HL Sent   : {self.metrics['stories_sent']}",
                        f"  Posts/Reels Sent  : {self.metrics['posts_sent']}",
                        f"  Errors Handled    : {self.metrics['errors_caught']}",
                        "",
                        "ALL USERS & THEIR SEARCH HISTORIES:",
                        "============================================================",
                    ]
                )
                sorted_u = sorted(
                    self.users.values(),
                    key=lambda item: int(item.get("total_searches", 0)),
                    reverse=True,
                )
                if not sorted_u:
                    lines.append("  (No user searches recorded yet.)")
                for u in sorted_u:
                    lines.extend(
                        [
                            "",
                            f"👤 {u.get('full_name')} (@{u.get('username') or 'no_username'}) [ID: {u.get('user_id')}]",
                            f"   First Seen: {u.get('first_seen')} | Last Active: {u.get('last_seen')}",
                            f"   Searches  : {u.get('total_searches')} (IG={u.get('ig_count', 0)}, Snap={u.get('snap_count', 0)}, TG={u.get('tg_count', 0)})",
                        ]
                    )
                    for idx, s in enumerate((u.get("searches") or [])[:50], 1):
                        lines.append(
                            f"     {idx:02d}. [{s.get('time')}] {s.get('app')} ({s.get('action')}) -> {s.get('query')} [{s.get('status')}]"
                        )

        fd, out_path = tempfile.mkstemp(
            prefix=f"admin_report_{target_uid or 'all'}_",
            suffix=".txt",
            dir=tempfile.gettempdir(),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return out_path
