"""SQLite 存储层：设置、订阅、挂载记录、换链历史、签到记录、运行日志。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tmdb_id TEXT NOT NULL,
    media_type TEXT NOT NULL DEFAULT 'movie',
    title TEXT NOT NULL DEFAULT '',
    original_title TEXT DEFAULT '',
    year TEXT DEFAULT '',
    season INTEGER,
    include TEXT DEFAULT '',
    exclude TEXT DEFAULT '',
    resolution TEXT DEFAULT '',
    status TEXT DEFAULT 'active',
    poster_path TEXT DEFAULT '',
    overview TEXT DEFAULT '',
    vote_average REAL DEFAULT 0,
    source TEXT DEFAULT 'manual',
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_sub_tmdb ON subscriptions(tmdb_id, media_type, season);
CREATE TABLE IF NOT EXISTS records (
    key TEXT PRIMARY KEY,
    sub_id INTEGER,
    tmdb_id TEXT DEFAULT '',
    media_type TEXT DEFAULT '',
    title TEXT DEFAULT '',
    year TEXT DEFAULT '',
    type TEXT DEFAULT '',
    season INTEGER,
    keyword TEXT DEFAULT '',
    share_code TEXT DEFAULT '',
    url TEXT DEFAULT '',
    note TEXT DEFAULT '',
    mount_id TEXT DEFAULT '',
    library_name TEXT DEFAULT '',
    status TEXT DEFAULT 'mounted',
    last_error TEXT DEFAULT '',
    score REAL DEFAULT 0,
    reason TEXT DEFAULT '',
    added_at TEXT,
    checked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_rec_code ON records(share_code);
CREATE TABLE IF NOT EXISTS used_codes (
    code TEXT PRIMARY KEY,
    sub_key TEXT DEFAULT '',
    at TEXT
);
CREATE TABLE IF NOT EXISTS replace_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mount_id TEXT DEFAULT '',
    tmdb_id TEXT DEFAULT '',
    title TEXT DEFAULT '',
    old_code TEXT DEFAULT '',
    new_code TEXT DEFAULT '',
    new_url TEXT DEFAULT '',
    ok INTEGER DEFAULT 0,
    message TEXT DEFAULT '',
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_hist_tmdb ON replace_history(tmdb_id);
CREATE TABLE IF NOT EXISTS checkin_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service TEXT DEFAULT '',
    status TEXT DEFAULT '',
    message TEXT DEFAULT '',
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS task_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT DEFAULT 'INFO',
    message TEXT DEFAULT '',
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS cache (
    key TEXT PRIMARY KEY,
    value TEXT,
    expires_at REAL
);
"""


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # -- low level -----------------------------------------------------
    def _query(self, sql: str, params: tuple = ()) -> List[sqlite3.Row]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return cur.fetchall()

    def _execute(self, sql: str, params: tuple = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur.lastrowid

    # -- settings ------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        rows = self._query("SELECT value FROM settings WHERE key=?", (key,))
        if not rows:
            return default
        try:
            return json.loads(rows[0]["value"])
        except (TypeError, ValueError):
            return default

    def set_setting(self, key: str, value: Any) -> None:
        self._execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def all_settings(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for row in self._query("SELECT key, value FROM settings"):
            try:
                out[row["key"]] = json.loads(row["value"])
            except (TypeError, ValueError):
                out[row["key"]] = row["value"]
        return out

    # -- simple kv cache ------------------------------------------------
    def cache_get(self, key: str) -> Optional[Any]:
        rows = self._query("SELECT value, expires_at FROM cache WHERE key=?", (key,))
        if not rows:
            return None
        if float(rows[0]["expires_at"] or 0) < time.time():
            return None
        try:
            return json.loads(rows[0]["value"])
        except (TypeError, ValueError):
            return None

    def cache_set(self, key: str, value: Any, ttl: float) -> None:
        self._execute(
            "INSERT INTO cache(key, value, expires_at) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, expires_at=excluded.expires_at",
            (key, json.dumps(value, ensure_ascii=False), time.time() + ttl),
        )

    # -- subscriptions ---------------------------------------------------
    def list_subscriptions(self) -> List[dict]:
        rows = self._query("SELECT * FROM subscriptions ORDER BY id DESC")
        return [dict(r) for r in rows]

    def get_subscription(self, sub_id: int) -> Optional[dict]:
        rows = self._query("SELECT * FROM subscriptions WHERE id=?", (int(sub_id),))
        return dict(rows[0]) if rows else None

    def find_subscription(self, tmdb_id: str, media_type: str, season: Optional[int]) -> Optional[dict]:
        if season is None:
            rows = self._query(
                "SELECT * FROM subscriptions WHERE tmdb_id=? AND media_type=? AND season IS NULL",
                (str(tmdb_id), media_type),
            )
        else:
            rows = self._query(
                "SELECT * FROM subscriptions WHERE tmdb_id=? AND media_type=? AND season=?",
                (str(tmdb_id), media_type, int(season)),
            )
        return dict(rows[0]) if rows else None

    def add_subscription(self, data: dict) -> Optional[int]:
        existing = self.find_subscription(data.get("tmdb_id"), data.get("media_type") or "movie", data.get("season"))
        if existing:
            return None
        now = now_text()
        return self._execute(
            "INSERT INTO subscriptions(tmdb_id, media_type, title, original_title, year, season, "
            "include, exclude, resolution, status, poster_path, overview, vote_average, source, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(data.get("tmdb_id") or ""), data.get("media_type") or "movie",
                data.get("title") or "", data.get("original_title") or "", str(data.get("year") or ""),
                data.get("season"), data.get("include") or "", data.get("exclude") or "",
                data.get("resolution") or "", data.get("status") or "active",
                data.get("poster_path") or "", data.get("overview") or "",
                float(data.get("vote_average") or 0), data.get("source") or "manual", now, now,
            ),
        )

    def update_subscription(self, sub_id: int, fields: dict) -> None:
        allowed = ("status", "include", "exclude", "resolution", "title", "year", "season")
        sets, vals = [], []
        for key in allowed:
            if key in fields:
                sets.append(f"{key}=?")
                vals.append(fields[key])
        if not sets:
            return
        sets.append("updated_at=?")
        vals.append(now_text())
        vals.append(int(sub_id))
        self._execute(f"UPDATE subscriptions SET {', '.join(sets)} WHERE id=?", tuple(vals))

    def delete_subscription(self, sub_id: int) -> None:
        self._execute("DELETE FROM subscriptions WHERE id=?", (int(sub_id),))

    # -- records (mount tracking) -----------------------------------------
    def get_record(self, key: str) -> Optional[dict]:
        rows = self._query("SELECT * FROM records WHERE key=?", (key,))
        return dict(rows[0]) if rows else None

    def all_records(self) -> Dict[str, dict]:
        return {r["key"]: dict(r) for r in self._query("SELECT * FROM records ORDER BY added_at ASC")}

    def upsert_record(self, key: str, data: dict) -> None:
        existing = self.get_record(key) or {}
        merged = {**existing, **data}
        cols = [
            "key", "sub_id", "tmdb_id", "media_type", "title", "year", "type", "season",
            "keyword", "share_code", "url", "note", "mount_id", "library_name",
            "status", "last_error", "score", "reason", "added_at", "checked_at",
        ]
        vals = []
        for col in cols:
            val = merged.get(col)
            if col == "key":
                val = key
            elif col in ("sub_id", "season"):
                val = int(val) if val not in (None, "") else None
            elif col == "score":
                val = float(val or 0)
            elif val is None:
                val = ""
            vals.append(val)
        placeholders = ",".join("?" for _ in cols)
        self._execute(
            f"INSERT INTO records({','.join(cols)}) VALUES({placeholders}) "
            f"ON CONFLICT(key) DO UPDATE SET " + ",".join(f"{c}=excluded.{c}" for c in cols if c != "key"),
            tuple(vals),
        )

    # -- used share codes -----------------------------------------------
    def get_used_code(self, code: str) -> Optional[dict]:
        rows = self._query("SELECT * FROM used_codes WHERE code=?", (code,))
        return dict(rows[0]) if rows else None

    def set_used_code(self, code: str, sub_key: str) -> None:
        self._execute(
            "INSERT INTO used_codes(code, sub_key, at) VALUES(?,?,?) "
            "ON CONFLICT(code) DO UPDATE SET sub_key=excluded.sub_key, at=excluded.at",
            (code, sub_key, now_text()),
        )

    # -- replace history -------------------------------------------------
    def add_replace(self, mount_id: str, tmdb_id: str, title: str, old_code: str,
                    new_code: str, new_url: str, ok: bool, message: str) -> int:
        return self._execute(
            "INSERT INTO replace_history(mount_id, tmdb_id, title, old_code, new_code, new_url, ok, message, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (mount_id or "", str(tmdb_id or ""), title or "", old_code or "", new_code or "",
             new_url or "", 1 if ok else 0, message or "", now_text()),
        )

    def list_replace_history(self, limit: int = 100, tmdb_id: str = "") -> List[dict]:
        if tmdb_id:
            rows = self._query(
                "SELECT * FROM replace_history WHERE tmdb_id=? ORDER BY id DESC LIMIT ?", (str(tmdb_id), int(limit))
            )
        else:
            rows = self._query("SELECT * FROM replace_history ORDER BY id DESC LIMIT ?", (int(limit),))
        return [dict(r) for r in rows]

    # -- checkin logs ------------------------------------------------------
    def add_checkin_log(self, service: str, status: str, message: str) -> int:
        return self._execute(
            "INSERT INTO checkin_logs(service, status, message, created_at) VALUES(?,?,?,?)",
            (service, status, message, now_text()),
        )

    def list_checkin_logs(self, limit: int = 100) -> List[dict]:
        rows = self._query("SELECT * FROM checkin_logs ORDER BY id DESC LIMIT ?", (int(limit),))
        return [dict(r) for r in rows]

    # -- task logs ---------------------------------------------------------
    def add_log(self, level: str, message: str) -> None:
        self._execute(
            "INSERT INTO task_logs(level, message, created_at) VALUES(?,?,?)",
            (level, message, now_text()),
        )

    def list_logs(self, limit: int = 200) -> List[dict]:
        rows = self._query("SELECT * FROM task_logs ORDER BY id DESC LIMIT ?", (int(limit),))
        return [dict(r) for r in reversed(rows)]

    def clear_logs(self) -> None:
        self._execute("DELETE FROM task_logs")

    def prune_logs(self, keep: int = 2000) -> None:
        self._execute(
            "DELETE FROM task_logs WHERE id NOT IN (SELECT id FROM task_logs ORDER BY id DESC LIMIT ?)",
            (int(keep),),
        )
