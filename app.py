"""FBZ 订阅助手：独立容器入口（HTTP 服务 + 定时调度 + 任务执行）。

只用 Python 标准库（http.server / sqlite3 / threading）+ requests + httpx。
启动：python app.py，监听环境变量 PORT（默认 8899），数据目录 DATA_DIR（默认 /data）。
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import threading
import time
import traceback
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import core
from core import (
    FbzClient, PanSouClient, TmdbClient, _build_keyword, _clean_mount_title, _is_expired,
    _keyword_ladder, _match_sub_by_title, _mount_title, _normalize_link, _parse_display_path,
    _rank_candidates, _search_ladder, _share_code_from_url, _sub_key, _virtual_subscription,
)
from db import Database, now_text

APP_NAME = "FBZ 订阅助手"
APP_VERSION = "1.0.3"
GITHUB_URL = "https://github.com/uaena112/fbz-assistant"
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

DEFAULT_CONFIG: Dict[str, Any] = {
    # TMDB
    "tmdb_api_key": "",
    "tmdb_proxy": "",
    "tmdb_language": "zh-CN",
    # 盘搜
    "pansou_url": "",
    "pansou_proxy": "",
    "pansou_token": "",
    "pansou_timeout": 20,
    # FBZ
    "fbz_url": "",
    "fbz_token": "",
    "fbz_library_type": "mixed",
    "fbz_nfo_source": "cloud",
    "fbz_import_policy": "keep_best",
    "fbz_is_adult": False,
    "fbz_auto_probe": True,
    # 匹配
    "match_strict": True,
    "include_season": True,
    "use_sub_rule": True,
    "max_candidates": 3,
    "replace_expired": True,
    "missing_auto_subscribe": True,
    "missing_auto_fix": True,
    # 定时（标准 5 位 cron）
    "cron_search": "0 */6 * * *",
    "cron_check": "*/10 * * * *",
    "cron_checkin": "5 8 * * *",
    "cron_missing": "0 4 * * *",
    # 通知：Telegram + 通用 Webhook
    "notify_tg_token": "",
    "notify_tg_chat_id": "",
    "notify_webhook_url": "",
    "notify_proxy": "",
    # 签到
    "p115_cookie": "",
    "re0_cookie": "",
    "re0_ua": "",
    "re0_proxy": "",
    "re0_normal_enabled": True,
    "re0_gambler_enabled": False,
}

BOOL_KEYS = {
    "fbz_is_adult", "fbz_auto_probe", "match_strict", "include_season", "use_sub_rule",
    "replace_expired", "missing_auto_subscribe", "missing_auto_fix",
    "re0_normal_enabled", "re0_gambler_enabled",
}
INT_KEYS = {"pansou_timeout", "max_candidates"}


# ----------------------------------------------------------------------
# cron 匹配（5 位标准 crontab，分钟 时 日 月 周，周 0/7=周日）
# ----------------------------------------------------------------------

def _cron_field(field: str, value: int, lo: int, hi: int) -> bool:
    for part in str(field).split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, _, step_text = part.partition("/")
            try:
                step = max(1, int(step_text))
            except ValueError:
                step = 1
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, _, b = part.partition("-")
            try:
                start, end = int(a), int(b)
            except ValueError:
                continue
        else:
            try:
                start = end = int(part)
            except ValueError:
                continue
        if start == 7 and hi == 6:
            start = 0
        if end == 7 and hi == 6:
            end = 0
        if start > end:
            start, end = end, start
        for v in range(start, end + 1, step):
            if v == value:
                return True
    return False


def cron_match(expr: str, dt: datetime) -> bool:
    fields = str(expr or "").split()
    if len(fields) != 5:
        return False
    minute, hour, dom, month, dow = fields
    dow_value = (dt.weekday() + 1) % 7  # 周日=0
    return (
        _cron_field(minute, dt.minute, 0, 59)
        and _cron_field(hour, dt.hour, 0, 23)
        and _cron_field(dom, dt.day, 1, 31)
        and _cron_field(month, dt.month, 1, 12)
        and _cron_field(dow, dow_value, 0, 6)
    )


def sub_view(sub: dict) -> dict:
    """把数据库订阅行转换成打分/关键词函数需要的结构。"""
    return {
        "id": sub.get("id"),
        "name": sub.get("title") or "",
        "title": sub.get("title") or "",
        "year": str(sub.get("year") or ""),
        "type": "电视剧" if sub.get("media_type") == "tv" else "电影",
        "media_type": sub.get("media_type") or "movie",
        "media_source": "tmdb",
        "media_id": str(sub.get("tmdb_id") or ""),
        "tmdb_id": str(sub.get("tmdb_id") or ""),
        "season": sub.get("season"),
        "include": sub.get("include") or "",
        "exclude": sub.get("exclude") or "",
        "resolution": sub.get("resolution") or "",
        "status": sub.get("status") or "active",
    }


class App:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(str(self.data_dir / "data.db"))
        self._running: Dict[str, bool] = {"sync": False, "check": False, "missing": False, "checkin": False}
        self._run_lock = threading.Lock()
        self._stop = threading.Event()
        self._last_fired: Dict[str, str] = {}
        self._scheduler: Optional[threading.Thread] = None

    # -- 配置 ----------------------------------------------------------
    def config(self) -> Dict[str, Any]:
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(self.db.all_settings())
        return cfg

    def save_config(self, patch: dict) -> dict:
        saved = {}
        for key, value in (patch or {}).items():
            if key not in DEFAULT_CONFIG:
                continue
            if key in BOOL_KEYS:
                value = bool(value)
            elif key in INT_KEYS:
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    continue
            else:
                value = "" if value is None else str(value)
            self.db.set_setting(key, value)
            saved[key] = value
        return saved

    # -- 日志与通知 ------------------------------------------------------
    def log(self, level: str, message: str) -> None:
        text = f"{now_text()} [{level}] {message}"
        try:
            print(text, flush=True)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.db.add_log(level, message)
        except Exception:  # noqa: BLE001
            pass

    def notify(self, title: str, text: str) -> None:
        cfg = self.config()
        proxy = str(cfg.get("notify_proxy") or "").strip()
        tg_token = str(cfg.get("notify_tg_token") or "").strip()
        tg_chat = str(cfg.get("notify_tg_chat_id") or "").strip()
        if tg_token and tg_chat:
            try:
                core._request_json(
                    "POST", f"https://api.telegram.org/bot{tg_token}/sendMessage", 15,
                    {"Content-Type": "application/json"},
                    {"chat_id": tg_chat, "text": f"{title}\n{text}", "disable_web_page_preview": True},
                    proxy,
                )
            except Exception as err:  # noqa: BLE001
                self.log("WARN", f"Telegram 通知失败：{err}")
        url = str(cfg.get("notify_webhook_url") or "").strip()
        if url:
            try:
                core._request_json(
                    "POST", url, 15, {"Content-Type": "application/json"},
                    {"title": title, "text": text, "content": f"{title}\n{text}", "timestamp": now_text()},
                    proxy,
                )
            except Exception as err:  # noqa: BLE001
                self.log("WARN", f"Webhook 通知失败：{err}")

    # -- 客户端 ----------------------------------------------------------
    def tmdb(self) -> TmdbClient:
        cfg = self.config()
        return TmdbClient(
            cfg.get("tmdb_api_key") or "", cfg.get("tmdb_language") or "zh-CN",
            cfg.get("tmdb_proxy") or "",
        )

    def mounts_live(self, max_age: int = 60) -> List[dict]:
        """实时读取 FBZ 挂载列表（60 秒短缓存），用于页面打开即有数据。"""
        hit = self.db.cache_get("mounts_live")
        if isinstance(hit, list):
            return hit
        cfg = self.config()
        if not cfg.get("fbz_url") or not cfg.get("fbz_token"):
            return []
        try:
            items = FbzClient(cfg).mounts().get("items") or []
        except Exception as err:  # noqa: BLE001
            self.log("WARN", f"读取 FBZ 挂载列表失败：{err}")
            return []
        self.db.cache_set("mounts_live", items, max_age)
        return items

    # -- 手动取消订阅后的忽略名单（防止缺集任务把它又自动订阅回来）----------
    @staticmethod
    def _sub_ignore_key(tmdb_id: Any, media_type: Any, season: Any) -> str:
        return f"{media_type or 'movie'}:{tmdb_id}:{season if season is not None else '-'}"

    def ignored_subs(self) -> List[str]:
        data = self.db.get_setting("ignored_subs") or []
        return [str(x) for x in data] if isinstance(data, list) else []

    def ignore_sub(self, sub: dict) -> str:
        key = self._sub_ignore_key(sub.get("tmdb_id"), sub.get("media_type"), sub.get("season"))
        keys = self.ignored_subs()
        if key not in keys:
            keys.append(key)
            self.db.set_setting("ignored_subs", keys)
        return key

    def unignore_sub(self, key: str) -> None:
        keys = [k for k in self.ignored_subs() if k != str(key)]
        self.db.set_setting("ignored_subs", keys)

    # -- 任务调度 ---------------------------------------------------------
    def run_async(self, job: str, func) -> bool:
        with self._run_lock:
            if self._running.get(job):
                return False
            self._running[job] = True

        def _wrapper():
            try:
                func()
            except Exception as err:  # noqa: BLE001
                self.log("ERROR", f"任务 {job} 异常终止：{err}")
                traceback.print_exc()
            finally:
                with self._run_lock:
                    self._running[job] = False

        threading.Thread(target=_wrapper, name=f"task-{job}", daemon=True).start()
        return True

    def start_scheduler(self) -> None:
        if self._scheduler and self._scheduler.is_alive():
            return
        self._scheduler = threading.Thread(target=self._scheduler_loop, name="scheduler", daemon=True)
        self._scheduler.start()

    def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            try:
                cfg = self.config()
                now = datetime.now()
                minute_key = now.strftime("%Y%m%d%H%M")
                jobs = (
                    ("sync", cfg.get("cron_search"), "cron_search", lambda: self.task_sync()),
                    ("check", cfg.get("cron_check"), "cron_check", lambda: self.task_check()),
                    ("checkin", cfg.get("cron_checkin"), "cron_checkin", lambda: self.task_checkin("all")),
                    ("missing", cfg.get("cron_missing"), "cron_missing", lambda: self.task_missing()),
                )
                for job, expr, attr, func in jobs:
                    if not str(expr or "").strip():
                        continue
                    if self._last_fired.get(job) == minute_key:
                        continue
                    if cron_match(str(expr), now):
                        self._last_fired[job] = minute_key
                        if self.run_async(job, func):
                            self.log("INFO", f"定时任务触发：{attr} = {expr}")
            except Exception as err:  # noqa: BLE001
                self.log("WARN", f"调度器异常：{err}")
            self._stop.wait(10)

    def stop(self) -> None:
        self._stop.set()

    def start_first_sync(self, delay: int = 20) -> None:
        """启动后先补一次全量同步：挂载对账 + 缺集检测，避免装完页面一直空白。"""

        def _run():
            if self._stop.wait(delay):
                return
            cfg = self.config()
            if not cfg.get("fbz_url") or not cfg.get("fbz_token"):
                self.log("WARN", "首次同步跳过：未配置 FBZ 地址或 API Token")
                return
            try:
                if self.run_async("check", self.task_check):
                    self.log("INFO", "首次同步：开始挂载对账")
                if cfg.get("tmdb_api_key") and self.run_async("missing", self.task_missing):
                    # 挂载先跑完再检测缺集，避免 Emby 侧还没就绪
                    while self._running.get("check"):
                        if self._stop.wait(2):
                            return
                    self.log("INFO", "首次同步：开始缺集检测")
            except Exception as err:  # noqa: BLE001
                self.log("WARN", f"首次同步失败：{err}")

        threading.Thread(target=_run, name="first-sync", daemon=True).start()

    # ------------------------------------------------------------------
    # 任务一：订阅轮巡搜索 → FBZ 入库（或对已失效挂载原地替换）
    # ------------------------------------------------------------------
    def task_sync(self, sub_id: Optional[int] = None) -> None:
        started = time.time()
        cfg = self.config()
        stats: Dict[str, Any] = {
            "subscriptions": 0, "already": 0, "searched": 0, "imported": 0,
            "duplicated": 0, "failed": 0, "no_result": 0, "replaced": 0,
        }
        rows: List[dict] = []
        errors: List[str] = []
        try:
            if not cfg.get("fbz_url") or not cfg.get("fbz_token"):
                raise RuntimeError("未配置 FBZ 地址或 API Token")
            subs = self.db.list_subscriptions()
            if sub_id is not None:
                subs = [s for s in subs if int(s.get("id") or 0) == int(sub_id)]
            subs = [s for s in subs if str(s.get("status") or "active") != "paused"]
            stats["subscriptions"] = len(subs)
            pansou = PanSouClient(cfg)
            try:
                pansou.ensure_ready()
            except Exception as err:  # noqa: BLE001
                raise RuntimeError(f"盘搜不可用：{err}") from err
            fbz = FbzClient(cfg)
            tmdb = self.tmdb()
            limit = max(1, int(cfg.get("max_candidates") or 3))
            for sub in subs:
                item = sub_view(sub)
                key = _sub_key(item)
                rec = self.db.get_record(key) or {}
                if rec.get("share_code") and rec.get("status") not in ("expired", "removed"):
                    stats["already"] += 1
                    continue
                ladder = _keyword_ladder(item, bool(cfg.get("include_season")))
                if not ladder:
                    continue
                stats["searched"] += 1
                keyword = ladder[0]
                try:
                    candidates, keyword = _search_ladder(pansou, ladder)
                    stats["search_ok"] = stats.get("search_ok", 0) + 1
                except Exception as err:  # noqa: BLE001
                    stats["failed"] += 1
                    if not stats.get("search_ok"):
                        errors.append(f"盘搜不可用，已中止本轮：{err}")
                        self.log("ERROR", f"盘搜不可用，已中止本轮：{err}")
                        break
                    errors.append(f"《{sub.get('title')}》搜索失败：{err}")
                    self.log("WARN", f"搜索失败：《{sub.get('title')}》：{err}")
                    continue
                ranked = _rank_candidates(
                    candidates, item, bool(cfg.get("match_strict")),
                    bool(cfg.get("use_sub_rule")), tmdb,
                )
                if not ranked:
                    stats["no_result"] += 1
                    rows.append({"title": sub.get("title") or "", "keyword": keyword, "shareCode": "",
                                 "action": "无合适资源", "message": f"{len(candidates)} 个候选均未通过匹配"})
                    self.log("INFO", f"《{sub.get('title')}》：{len(candidates)} 个 115 候选均未通过匹配")
                    continue
                replace_mount_id = ""
                if rec.get("status") in ("expired", "removed") and rec.get("mount_id"):
                    replace_mount_id = str(rec.get("mount_id"))
                old_code = str(rec.get("share_code") or "")
                result = self._push_candidates(
                    fbz, item, ranked, cfg, limit, replace_key=key if replace_mount_id else None,
                    replace_mount_id=replace_mount_id, old_code=old_code,
                )
                if result["ok"]:
                    if replace_mount_id:
                        stats["replaced"] += 1
                        rows.append({"title": sub.get("title") or "", "keyword": keyword,
                                     "shareCode": result.get("shareCode") or "", "action": "已换新链接",
                                     "message": result["message"]})
                    else:
                        stats["imported"] += 1
                        rows.append({"title": sub.get("title") or "", "keyword": keyword,
                                     "shareCode": result.get("shareCode") or "", "action": "已入库",
                                     "message": result["message"]})
                elif result.get("duplicated"):
                    stats["duplicated"] += 1
                    rows.append({"title": sub.get("title") or "", "keyword": keyword,
                                 "shareCode": result.get("shareCode") or "", "action": "已存在挂载",
                                 "message": result["message"]})
                else:
                    stats["failed"] += 1
                    rows.append({"title": sub.get("title") or "", "keyword": keyword,
                                 "shareCode": "", "action": "入库失败", "message": result["message"]})
        except Exception as err:  # noqa: BLE001
            errors.append(str(err))
            self.log("ERROR", f"搜索入库异常终止：{err}")
        finally:
            stats["duration_seconds"] = round(time.time() - started, 1)
            stats["errors"] = len(errors)
            self.db.set_setting("last_result_sync", {
                "finished_at": now_text(), "stats": stats, "rows": rows[:500], "errors": errors[:20],
            })
        summary = (
            f"订阅 {stats['subscriptions']} 个，搜索 {stats['searched']} 个，新入库 {stats['imported']} 个，"
            f"换链 {stats['replaced']} 个，已存在 {stats['duplicated'] + stats['already']} 个，"
            f"无资源 {stats['no_result']} 个，失败 {stats['failed']} 个"
        )
        self.log("INFO" if not errors else "WARN", f"搜索入库完成（{stats['duration_seconds']} 秒）：{summary}")
        self.notify("FBZ 订阅助手 · 搜索入库完成",
                    summary + (f"\n异常 {len(errors)} 条，详见日志" if errors else ""))

    # ------------------------------------------------------------------
    # 任务二：巡检 FBZ 挂载全量 → 失效重搜 → 调 replace 原地换链
    # ------------------------------------------------------------------
    def task_check(self) -> None:
        started = time.time()
        cfg = self.config()
        stats: Dict[str, Any] = {"mounts": 0, "checked": 0, "managed": 0, "unmanaged": 0,
                                 "expired": 0, "replaced": 0, "failed": 0}
        rows: List[dict] = []
        errors: List[str] = []
        try:
            if not cfg.get("fbz_url") or not cfg.get("fbz_token"):
                raise RuntimeError("未配置 FBZ 地址或 API Token")
            fbz = FbzClient(cfg)
            mounts = fbz.mounts()
            items = mounts.get("items") or []
            stats["mounts"] = len(items)
            self.db.cache_set("mounts_snapshot", items, 3600)
            records = self.db.all_records()
            managed = {str(r.get("share_code") or ""): (k, r) for k, r in records.items() if r.get("share_code")}
            baseline_keys = set(records.keys())
            touched_keys = set()  # 本轮已核对/已换链的记录，收尾时不再判「挂载已不存在」
            now_ts = time.time()
            pansou = PanSouClient(cfg)
            try:
                pansou.ensure_ready()
            except Exception as err:  # noqa: BLE001
                raise RuntimeError(f"盘搜不可用：{err}") from err
            tmdb = self.tmdb()
            sub_rows = self.db.list_subscriptions()
            subs: List[dict] = []
            for s in sub_rows:
                v = sub_view(s)
                v["media_source"] = "tmdb"
                subs.append(v)
            limit = max(1, int(cfg.get("max_candidates") or 3))

            for entry in items:
                code = str(entry.get("shareCode") or "")
                if not code:
                    continue
                stats["checked"] += 1
                mount_id = str(entry.get("mountId") or "")
                found = managed.get(code)
                if found is not None:
                    key, rec = found
                    stats["managed"] += 1
                else:
                    key, rec = self._adopt_mount(entry, subs, records)
                    if rec is None:
                        stats["unmanaged"] += 1
                        if not _is_expired(entry, now_ts):
                            continue
                        stats["expired"] += 1
                        title, detail = _mount_title(entry)
                        rows.append({"title": title, "action": "已失效·未纳管", "message": detail,
                                     "shareCode": code, "mountId": mount_id})
                        self.log("WARN", f"挂载 {code} 已失效但未纳入管理：{title}")
                        virtual = _virtual_subscription(entry)
                        if not cfg.get("replace_expired") or virtual is None:
                            continue
                        ladder = _keyword_ladder(virtual, bool(cfg.get("include_season")))
                        if not ladder:
                            continue
                        keyword = ladder[0]
                        try:
                            candidates, keyword = _search_ladder(pansou, ladder)
                            stats["search_ok"] = stats.get("search_ok", 0) + 1
                        except Exception as err:  # noqa: BLE001
                            stats["failed"] += 1
                            errors.append(f"未纳管《{title}》重搜失败：{err}")
                            self.log("WARN", f"未纳管《{title}》重搜失败：{err}")
                            continue
                        candidates = [c for c in candidates if c.get("shareCode") != code]
                        ranked = _rank_candidates(candidates, virtual, True, bool(cfg.get("use_sub_rule")), tmdb)
                        vkey = _sub_key(virtual)
                        if not ranked:
                            stats["failed"] += 1
                            rows.append({"title": title, "keyword": keyword, "action": "已失效·未纳管·重搜无资源",
                                         "message": f"{len(candidates)} 个候选均未通过匹配", "shareCode": "",
                                         "mountId": mount_id})
                            self.db.add_replace(mount_id, str(virtual.get("tmdb_id") or ""), title, code, "", "",
                                                False, "重搜无资源")
                            continue
                        result = self._push_candidates(
                            fbz, virtual, ranked, cfg, limit, replace_key=vkey,
                            replace_mount_id=mount_id, old_code=code,
                        )
                        touched_keys.add(vkey)
                        if result["ok"]:
                            stats["replaced"] += 1
                            rows.append({"title": title, "keyword": keyword, "action": "已失效·未纳管·已换新链接",
                                         "message": result["message"], "shareCode": result.get("shareCode") or "",
                                         "mountId": mount_id})
                        else:
                            stats["failed"] += 1
                            rows.append({"title": title, "keyword": keyword, "action": "已失效·未纳管·换链失败",
                                         "message": result["message"], "shareCode": "", "mountId": mount_id})
                        continue
                    stats["managed"] += 1
                    self.log("INFO", f"《{rec.get('title')}》挂载 {code} 不在记录里，已按 TMDB/片名反查订阅接管")
                expired = _is_expired(entry, now_ts)
                reason = str(entry.get("lastError") or entry.get("status") or "")
                rec["mount_id"] = mount_id or rec.get("mount_id") or ""
                rec["library_name"] = str(entry.get("libraryName") or rec.get("library_name") or "")
                rec["checked_at"] = now_text()
                touched_keys.add(key)
                if not expired:
                    rec["status"] = "mounted"
                    rec["last_error"] = ""
                    self.db.upsert_record(key, rec)
                    continue
                stats["expired"] += 1
                rec["status"] = "expired"
                rec["last_error"] = reason
                self.db.upsert_record(key, rec)
                title = rec.get("title") or _mount_title(entry)[0]
                self.log("WARN", f"《{title}》分享 {code} 已失效（{reason}）")
                rows.append({"title": title, "action": "已失效", "message": reason,
                             "shareCode": code, "mountId": mount_id})
                if not cfg.get("replace_expired"):
                    continue
                item = self._item_from_record(rec, sub_rows)
                ladder = _keyword_ladder(item, bool(cfg.get("include_season")))
                old_keyword = str(rec.get("keyword") or "").strip()
                if old_keyword and old_keyword not in ladder:
                    ladder.insert(0, old_keyword)
                if not ladder:
                    stats["failed"] += 1
                    continue
                keyword = ladder[0]
                try:
                    candidates, keyword = _search_ladder(pansou, ladder)
                    stats["search_ok"] = stats.get("search_ok", 0) + 1
                except Exception as err:  # noqa: BLE001
                    stats["failed"] += 1
                    if not stats.get("search_ok"):
                        errors.append(f"盘搜不可用，已中止本轮：{err}")
                        self.log("ERROR", f"盘搜不可用，已中止本轮：{err}")
                        break
                    errors.append(f"《{title}》重搜失败：{err}")
                    continue
                candidates = [c for c in candidates if c.get("shareCode") != code]
                ranked = _rank_candidates(candidates, item, bool(cfg.get("match_strict")),
                                          bool(cfg.get("use_sub_rule")), tmdb)
                if not ranked:
                    stats["failed"] += 1
                    rows.append({"title": title, "keyword": keyword, "action": "重搜无资源",
                                 "message": "候选均未通过匹配", "shareCode": "", "mountId": mount_id})
                    self.db.add_replace(mount_id, str(rec.get("tmdb_id") or ""), title, code, "", "", False, "重搜无资源")
                    continue
                result = self._push_candidates(
                    fbz, item, ranked, cfg, limit, replace_key=key,
                    replace_mount_id=mount_id, old_code=code,
                )
                if result["ok"]:
                    # replace 后 FBZ 侧 shareCode 会变，旧快照里查不到新 code，属已处理不算丢失
                    stats["replaced"] += 1
                    rows.append({"title": title, "keyword": keyword, "action": "已换新链接",
                                 "message": result["message"], "shareCode": result.get("shareCode") or "",
                                 "mountId": mount_id})
                else:
                    stats["failed"] += 1
                    rows.append({"title": title, "keyword": keyword, "action": "换链接失败",
                                 "message": result["message"], "shareCode": "", "mountId": mount_id})
            # 收尾：记录里有、FBZ 挂载里已经没有的
            seen = {str(entry.get("shareCode") or "") for entry in items}
            for key in baseline_keys:
                if key in touched_keys:
                    continue
                rec = self.db.get_record(key)
                if not rec:
                    continue
                code = str(rec.get("share_code") or "")
                if not code or code in seen or rec.get("status") == "expired":
                    continue
                rec["status"] = "expired"
                rec["last_error"] = "挂载已不存在"
                rec["checked_at"] = now_text()
                self.db.upsert_record(key, rec)
                stats["expired"] += 1
                rows.append({"title": rec.get("title") or "", "action": "已失效·挂载已不存在",
                             "message": "FBZ 里找不到这个挂载", "shareCode": code})
                self.log("WARN", f"《{rec.get('title')}》分享 {code} 已不在 FBZ 挂载列表")
        except Exception as err:  # noqa: BLE001
            errors.append(str(err))
            self.log("ERROR", f"失效巡检异常终止：{err}")
        finally:
            stats["duration_seconds"] = round(time.time() - started, 1)
            stats["errors"] = len(errors)
            self.db.set_setting("last_result_check", {
                "finished_at": now_text(), "stats": stats, "rows": rows[:500], "errors": errors[:20],
            })
        summary = (
            f"巡检 {stats['checked']}/{stats['mounts']} 项（纳管 {stats['managed']}，未纳管 {stats['unmanaged']}），"
            f"失效 {stats['expired']} 项，已换新链接 {stats['replaced']} 项，失败 {stats['failed']} 项"
        )
        self.log("INFO" if not errors else "WARN", f"失效巡检完成（{stats['duration_seconds']} 秒）：{summary}")
        if stats["expired"] or errors:
            self.notify("FBZ 订阅助手 · 分享失效巡检", summary + (f"\n异常 {len(errors)} 条" if errors else ""))

    def _adopt_mount(self, entry: dict, subs: List[dict], records: Dict[str, dict]):
        """未纳管挂载反查订阅：先按 displayPath 里的 tmdbid，再按片名兜底。"""
        tmdbid, year, title = _parse_display_path(entry.get("displayPath") or "")
        target = None
        if tmdbid:
            target = next((s for s in subs if str(s.get("media_id") or "") == tmdbid), None)
        if target is None:
            target = _match_sub_by_title(subs, title, year)
        if target is None:
            return None, None
        key = _sub_key(target)
        rec = records.get(key) or self.db.get_record(key) or {}
        rec.update({
            "key": key, "sub_id": target.get("id"), "tmdb_id": str(target.get("media_id") or ""),
            "media_type": target.get("media_type") or "", "title": target.get("name") or title,
            "year": str(target.get("year") or year or ""), "type": target.get("type") or "",
            "season": target.get("season"), "share_code": str(entry.get("shareCode") or ""),
            "mount_id": str(entry.get("mountId") or ""),
            "library_name": str(entry.get("libraryName") or ""),
            "status": "mounted", "checked_at": now_text(),
        })
        return key, rec

    def _item_from_record(self, rec: dict, sub_rows: List[dict]) -> dict:
        item = {
            "id": rec.get("sub_id"), "name": rec.get("title") or "", "title": rec.get("title") or "",
            "year": str(rec.get("year") or ""), "type": rec.get("type") or "",
            "media_source": "tmdb", "media_id": str(rec.get("tmdb_id") or ""),
            "tmdb_id": str(rec.get("tmdb_id") or ""), "media_type": rec.get("media_type") or "",
            "season": rec.get("season"), "include": "", "exclude": "", "resolution": "",
        }
        for s in sub_rows:
            if str(s.get("tmdb_id") or "") == item["tmdb_id"] and s.get("season") == item["season"] \
                    and (s.get("media_type") or "") == item["media_type"]:
                item.update({"id": s.get("id"), "include": s.get("include") or "",
                             "exclude": s.get("exclude") or "", "resolution": s.get("resolution") or ""})
                break
        return item

    def _push_candidates(self, fbz: FbzClient, item: dict, ranked: List[dict], cfg: dict,
                         tries: int, replace_key: Optional[str] = None,
                         replace_mount_id: str = "", old_code: str = "") -> Dict[str, Any]:
        """按排序依次尝试候选：预览通过就导入；换链走 FBZ 原生 replace 接口原地替换。"""
        notes: List[str] = []
        key = replace_key or _sub_key(item)
        old_code = old_code or ""
        for candidate in ranked[:tries]:
            code = candidate.get("shareCode") or ""
            link = _normalize_link(candidate.get("url") or "", candidate.get("password") or "")
            if not link or not code:
                continue
            used = self.db.get_used_code(code)
            if used and str(used.get("sub_key") or "") not in ("", key):
                notes.append(f"{code} 已被其他订阅占用")
                continue
            try:
                preview = fbz.preview([link])
            except Exception as err:  # noqa: BLE001
                notes.append(f"{code} 预览失败：{err}")
                continue
            preview_item = self._first_item(preview)
            if not preview_item.get("ok"):
                notes.append(f"{code} 预览不通过：{preview_item.get('message') or preview_item.get('error') or ''}")
                continue
            if preview_item.get("shareState") not in (None, 1, "1"):
                notes.append(f"{code} 分享状态异常：{preview_item.get('shareState')}")
                continue
            time.sleep(0.2)
            title = preview_item.get("shareTitle") or candidate.get("note") or ""
            if replace_mount_id:
                if preview_item.get("alreadyMounted"):
                    notes.append(f"{code} 已被其他挂载占用")
                    continue
                try:
                    replaced = fbz.replace_mount(replace_mount_id, link)
                except Exception as err:  # noqa: BLE001
                    notes.append(f"{code} 替换失败：{err}")
                    self.db.add_replace(replace_mount_id, str(item.get("tmdb_id") or ""),
                                        str(item.get("name") or ""), old_code, code, link, False, f"替换失败：{err}")
                    continue
                time.sleep(0.2)
                replaced = replaced if isinstance(replaced, dict) else {}
                mount_id = str(replaced.get("mountId") or replace_mount_id)
                self._save_record(key, item, candidate, link, mount_id, str(replaced.get("libraryName") or ""))
                self.db.add_replace(replace_mount_id, str(item.get("tmdb_id") or ""),
                                    str(item.get("name") or ""), old_code, code, link, True,
                                    f"已替换分享链接：{title}")
                return {"ok": True, "duplicated": False, "shareCode": code, "link": link,
                        "message": f"已替换分享链接：{title}（{replaced.get('displayPath') or mount_id}）"}
            if preview_item.get("alreadyMounted"):
                mount_id = str(preview_item.get("existingMountId") or "")
                self._save_record(key, item, candidate, link, mount_id,
                                  str(preview_item.get("existingLibraryName") or ""))
                return {"ok": False, "duplicated": True, "shareCode": code, "link": link,
                        "message": f"FBZ 已有挂载（{preview_item.get('existingLibraryName') or mount_id}）"}
            try:
                imported = fbz.import_share([link])
            except Exception as err:  # noqa: BLE001
                notes.append(f"{code} 导入失败：{err}")
                continue
            time.sleep(0.2)
            imported_item = self._first_item(imported)
            if imported.get("failed"):
                notes.append(f"{code} 导入被拒：{imported_item.get('message') or imported_item.get('status') or ''}")
                continue
            mount_id = str(imported_item.get("mountId") or "")
            self._save_record(key, item, candidate, link, mount_id, str(imported.get("libraryName") or ""))
            return {"ok": True, "duplicated": False, "shareCode": code, "link": link,
                    "message": f"入库成功：{title}（{imported_item.get('status') or 'created'}）"}
        return {"ok": False, "duplicated": False, "shareCode": "", "link": "",
                "message": "；".join(notes[:3]) or "没有可用候选"}

    def _save_record(self, key: str, item: dict, candidate: dict, link: str,
                     mount_id: str, library_name: str) -> None:
        self.db.upsert_record(key, {
            "key": key, "sub_id": item.get("id"), "tmdb_id": str(item.get("tmdb_id") or item.get("media_id") or ""),
            "media_type": item.get("media_type") or "", "title": item.get("name") or item.get("title") or "",
            "year": str(item.get("year") or ""), "type": item.get("type") or "",
            "season": item.get("season"),
            "keyword": _build_keyword(item, bool(self.config().get("include_season"))),
            "share_code": candidate.get("shareCode") or "", "url": link, "note": candidate.get("note") or "",
            "mount_id": mount_id, "library_name": library_name, "status": "mounted", "last_error": "",
            "score": candidate.get("score"), "reason": candidate.get("reason") or "",
            "added_at": now_text(), "checked_at": now_text(),
        })
        self.db.set_used_code(str(candidate.get("shareCode") or ""), key)
        self.log("INFO", f"《{item.get('name') or item.get('title')}》入库 {candidate.get('shareCode')} → 挂载 {mount_id or '-'}")

    @staticmethod
    def _first_item(payload: Any) -> dict:
        if isinstance(payload, dict):
            items = payload.get("items") or []
            if isinstance(items, list) and items and isinstance(items[0], dict):
                return items[0]
            if "ok" in payload or "mountId" in payload:
                return payload
        return {}

    # ------------------------------------------------------------------
    # 任务三：缺集检测（TMDB 已播集数 vs FBZ Emby 单集）+ 自动订阅
    # ------------------------------------------------------------------
    def task_missing(self) -> None:
        started = time.time()
        cfg = self.config()
        stats = {"series": 0, "subs": 0, "missing_items": 0, "missing_episodes": 0,
                 "auto_subscribed": 0, "fixed": 0, "failed": 0}
        rows: List[dict] = []
        errors: List[str] = []
        try:
            if not cfg.get("fbz_url") or not cfg.get("fbz_token"):
                raise RuntimeError("未配置 FBZ 地址或 API Token")
            tmdb = self.tmdb()
            if not tmdb.configured():
                raise RuntimeError("未配置 TMDB API Key")
            fbz = FbzClient(cfg)
            subs = self.db.list_subscriptions()
            today = date.today().isoformat()
            series_map = self._fbz_series_map(fbz)
            stats["series"] = len(series_map)
            # 1) 已订阅的剧集：对比已播集数，找缺集
            for sub in subs:
                if (sub.get("media_type") or "") != "tv" or sub.get("status") == "paused":
                    continue
                if str(sub.get("tmdb_id") or "") not in series_map:
                    continue  # 还没入库的不算缺集
                stats["subs"] += 1
                try:
                    seasons = self._aired_seasons(tmdb, sub, today)
                except Exception as err:  # noqa: BLE001
                    errors.append(f"TMDB 读取《{sub.get('title')}》失败：{err}")
                    continue
                have = self._fbz_have_map(fbz, series_map[str(sub.get("tmdb_id"))])
                seasons_to_check = [int(sub["season"])] if sub.get("season") is not None else sorted(seasons)
                for season in seasons_to_check:
                    aired = seasons.get(season) or set()
                    if not aired:
                        continue
                    missing = sorted(aired - (have.get(season) or set()))
                    if not missing:
                        continue
                    stats["missing_items"] += 1
                    stats["missing_episodes"] += len(missing)
                    row = {
                        "tmdb_id": str(sub.get("tmdb_id") or ""), "title": sub.get("title") or "",
                        "season": season, "missing": missing, "missing_count": len(missing),
                        "action": "缺集", "message": f"第 {season} 季缺 {len(missing)} 集",
                        "subscribed": True,
                    }
                    # 有缺集：尝试重搜换一个更新更全的分享
                    if cfg.get("missing_auto_fix"):
                        fixed, msg = self._fix_missing(sub, cfg)
                        if fixed:
                            stats["fixed"] += 1
                            row["action"] = "缺集·已自动换链"
                            row["message"] += f"；{msg}"
                        else:
                            row["message"] += f"；自动换链：{msg}"
                    rows.append(row)
            # 2) FBZ 库里未订阅的剧集：有缺集就自动建订阅
            if cfg.get("missing_auto_subscribe"):
                known = {str(s.get("tmdb_id") or "") for s in subs if (s.get("media_type") or "") == "tv"}
                ignored = set(self.ignored_subs())
                for tmdb_id, series_id in series_map.items():
                    if tmdb_id in known:
                        continue
                    try:
                        info = tmdb.details("tv", tmdb_id)
                    except Exception:  # noqa: BLE001
                        continue
                    have = self._fbz_have_map(fbz, series_id)
                    for season in sorted(have):
                        if season <= 0:
                            continue
                        if self._sub_ignore_key(tmdb_id, "tv", season) in ignored:
                            continue  # 用户手动取消过这一季，不再自动订阅
                        eps = tmdb.season(tmdb_id, season).get("episodes") or []
                        aired = {int(e["episode_number"]) for e in eps
                                 if e.get("air_date") and e["air_date"] <= today and e.get("episode_number")}
                        missing = sorted(aired - (have.get(season) or set()))
                        if not missing:
                            continue
                        created = self.db.add_subscription({
                            "tmdb_id": tmdb_id, "media_type": "tv", "title": info.get("title") or "",
                            "original_title": info.get("original_title") or "",
                            "year": str(info.get("year") or ""), "season": season,
                            "poster_path": info.get("poster_path") or "",
                            "overview": info.get("overview") or "",
                            "vote_average": info.get("vote_average") or 0,
                            "source": "missing",
                        })
                        if created:
                            stats["auto_subscribed"] += 1
                        stats["missing_items"] += 1
                        stats["missing_episodes"] += len(missing)
                        rows.append({
                            "tmdb_id": tmdb_id, "title": info.get("title") or "", "season": season,
                            "missing": missing, "missing_count": len(missing),
                            "action": "缺集·已自动订阅" if created else "缺集",
                            "message": f"第 {season} 季缺 {len(missing)} 集" + ("（已自动创建订阅）" if created else ""),
                            "subscribed": True,
                        })
        except Exception as err:  # noqa: BLE001
            errors.append(str(err))
            self.log("ERROR", f"缺集检测异常终止：{err}")
        finally:
            stats["duration_seconds"] = round(time.time() - started, 1)
            stats["errors"] = len(errors)
            self.db.set_setting("last_result_missing", {
                "finished_at": now_text(), "stats": stats, "rows": rows[:500], "errors": errors[:20],
            })
        summary = (f"已订阅剧集 {stats['subs']} 部，缺集项 {stats['missing_items']} 个（缺 {stats['missing_episodes']} 集），"
                   f"自动订阅 {stats['auto_subscribed']} 个，自动换链 {stats['fixed']} 个，失败 {stats['failed']} 个")
        self.log("INFO" if not errors else "WARN", f"缺集检测完成（{stats['duration_seconds']} 秒）：{summary}")
        if stats["missing_items"] or errors:
            self.notify("FBZ 订阅助手 · 缺集检测", summary + (f"\n异常 {len(errors)} 条" if errors else ""))

    def _fbz_series_map(self, fbz: FbzClient) -> Dict[str, str]:
        """读取 FBZ Emby 剧集列表，返回 tmdb_id -> emby series id。"""
        data = fbz._emby_get("Items", {
            "IncludeItemTypes": "Series", "Recursive": "true", "Fields": "ProviderIds",
            "EnableImages": "false", "EnableTotalRecordCount": "false", "Limit": 2000,
        })
        out: Dict[str, str] = {}
        for item in (data or {}).get("Items") or []:
            if not isinstance(item, dict):
                continue
            providers = item.get("ProviderIds") or {}
            if not isinstance(providers, dict):
                continue
            tmdb_id = ""
            for key, value in providers.items():
                if str(key).lower() == "tmdb":
                    tmdb_id = str(value or "")
                    break
            if tmdb_id and item.get("Id"):
                out[tmdb_id] = str(item["Id"])
        return out

    @staticmethod
    def _fbz_have_map(fbz: FbzClient, series_id: str) -> Dict[int, set]:
        """把 FBZ 里某部剧的单集聚合为 季号 -> 已有集号集合（支持多集 IndexNumberEnd）。"""
        out: Dict[int, set] = {}
        for item in fbz.emby_series_episodes(series_id):
            season = core._as_int(item.get("ParentIndexNumber"))
            ep = core._as_int(item.get("IndexNumber"))
            if season is None or ep is None:
                continue
            end = core._as_int(item.get("IndexNumberEnd"))
            if end is None or end < ep or end - ep > 50:
                end = ep
            out.setdefault(season, set()).update(range(ep, end + 1))
        return out

    @staticmethod
    def _aired_seasons(tmdb: TmdbClient, sub: dict, today: str) -> Dict[int, set]:
        """TMDB 某部剧在 today 之前已播出的集号（按季）。"""
        tmdb_id = sub.get("tmdb_id")
        out: Dict[int, set] = {}
        season_range: List[int] = []
        if sub.get("season") is not None:
            season_range = [int(sub["season"])]
        else:
            info = tmdb.details("tv", tmdb_id)
            season_range = [int(s.get("season_number")) for s in info.get("seasons") or []
                            if isinstance(s.get("season_number"), int) and s["season_number"] > 0]
        for season in season_range:
            eps = tmdb.season(tmdb_id, season).get("episodes") or []
            aired = {int(e["episode_number"]) for e in eps
                     if e.get("episode_number") and e.get("air_date") and e["air_date"] <= today}
            if aired:
                out[season] = aired
        return out

    def _fix_missing(self, sub: dict, cfg: dict) -> tuple:
        """缺集时尝试重搜换一个不同的分享（原地 replace），失败不新建挂载。"""
        item = sub_view(sub)
        key = _sub_key(item)
        rec = self.db.get_record(key) or {}
        mount_id = str(rec.get("mount_id") or "")
        if not mount_id:
            return False, "没有已挂载的 mountId"
        ladder = _keyword_ladder(item, bool(cfg.get("include_season")))
        try:
            pansou = PanSouClient(cfg)
            candidates, keyword = _search_ladder(pansou, ladder)
        except Exception as err:  # noqa: BLE001
            return False, f"重搜失败：{err}"
        code = str(rec.get("share_code") or "")
        candidates = [c for c in candidates if c.get("shareCode") != code]
        tmdb = self.tmdb()
        ranked = _rank_candidates(candidates, item, bool(cfg.get("match_strict")),
                                  bool(cfg.get("use_sub_rule")), tmdb)
        if not ranked:
            return False, "没有更合适的候选"
        fbz = FbzClient(cfg)
        result = self._push_candidates(
            fbz, item, ranked, cfg, max(1, int(cfg.get("max_candidates") or 3)),
            replace_key=key, replace_mount_id=mount_id, old_code=code,
        )
        if result["ok"]:
            return True, f"已换链 {result.get('shareCode')}"
        return False, result["message"]

    # ------------------------------------------------------------------
    # 任务四：每日签到（115 枫叶 + re0.me 普通 / 赌狗）
    # ------------------------------------------------------------------
    def task_checkin(self, which: str = "all") -> Dict[str, Any]:
        cfg = self.config()
        started = time.time()
        results: List[dict] = []
        which = which or "all"
        if which in ("all", "115"):
            res = core.run_p115_checkin(cfg.get("p115_cookie") or "", "")
            results.append({"service": "115", **res})
        if which in ("all", "re0_normal"):
            if which != "all" or cfg.get("re0_normal_enabled"):
                res = core.run_re0_checkin(cfg.get("re0_cookie") or "", cfg.get("re0_ua") or "",
                                           False, cfg.get("re0_proxy") or "")
                results.append({"service": "re0-normal", **res})
        if which in ("all", "re0_gambler"):
            if which != "all" or cfg.get("re0_gambler_enabled"):
                res = core.run_re0_checkin(cfg.get("re0_cookie") or "", cfg.get("re0_ua") or "",
                                           True, cfg.get("re0_proxy") or "")
                results.append({"service": "re0-gambler", **res})
        for r in results:
            self.db.add_checkin_log(r["service"], r["status"], r["message"])
            level = "INFO" if r["status"] in core.STATUS_OK_SET else "WARN"
            self.log(level, f"签到 {r['service']}：{r['status']} · {r['message']}")
        summary = {
            "finished_at": now_text(), "duration_seconds": round(time.time() - started, 1),
            "items": results,
        }
        self.db.set_setting("last_result_checkin", summary)
        if results:
            text = "\n".join(f"{r['service']}：{r['status']} · {r['message']}" for r in results)
            self.notify("FBZ 订阅助手 · 每日签到", text)
        return summary

    # ------------------------------------------------------------------
    # 连通性探测
    # ------------------------------------------------------------------
    def probe(self) -> Dict[str, str]:
        cfg = self.config()
        detail: Dict[str, str] = {}
        try:
            health = PanSouClient(cfg).health()
            detail["盘搜"] = f"可用（{health.get('status') or 'ok'}）"
        except Exception as err:  # noqa: BLE001
            detail["盘搜"] = f"不可用：{err}"
        try:
            mounts = FbzClient(cfg).mounts()
            detail["FBZ"] = f"可用（{len(mounts.get('items') or [])} 个挂载）"
        except Exception as err:  # noqa: BLE001
            detail["FBZ"] = f"不可用：{err}"
        try:
            tmdb = self.tmdb()
            if not tmdb.configured():
                detail["TMDB"] = "不可用：未配置 API Key"
            else:
                tmdb.genres("movie")
                detail["TMDB"] = "可用"
        except Exception as err:  # noqa: BLE001
            detail["TMDB"] = f"不可用：{err}"
        ok = all(not str(v).startswith("不可用") for v in detail.values())
        self.log("INFO" if ok else "WARN", f"连通性探测：{detail}")
        return detail


# ----------------------------------------------------------------------
# HTTP 服务
# ----------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    app: App = None  # type: ignore

    server_version = "FbzAssistant/1.0"

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    # -- 响应工具 --------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"ok": False, "error": message}, status)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 2_000_000))
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    # -- 分发 ------------------------------------------------------------
    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self):  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self):  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        try:
            if path.startswith("/api/"):
                self._api(method, path, query)
            else:
                self._static(path)
        except Exception as err:  # noqa: BLE001
            traceback.print_exc()
            self._error(f"服务器内部错误：{err}", 500)

    def _static(self, path: str) -> None:
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        if rel.startswith("static/"):
            rel = rel[len("static/"):]
        target = (STATIC_DIR / rel).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            self._send(404, b"Not Found", "text/plain; charset=utf-8")
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    # -- API -------------------------------------------------------------
    def _api(self, method: str, path: str, query: dict) -> None:
        app = self.app
        # ---- 基础 ----
        if method == "GET" and path == "/api/health":
            self._json({"ok": True, "name": APP_NAME, "version": APP_VERSION, "github": GITHUB_URL})
            return
        if method == "GET" and path == "/api/bootstrap":
            self._json({
                "ok": True, "name": APP_NAME, "version": APP_VERSION, "github": GITHUB_URL,
                "config": app.config(),
                "running": dict(app._running),
                "status": self._status_payload(),
                "categories": CATEGORIES,
            })
            return
        if method == "GET" and path == "/api/settings":
            self._json({"ok": True, "config": app.config()})
            return
        if method == "POST" and path == "/api/settings":
            saved = app.save_config(self._body())
            app.log("INFO", f"设置已保存：{', '.join(sorted(saved.keys())) or '无'}")
            self._json({"ok": True, "config": app.config()})
            return
        if method == "GET" and path == "/api/status":
            self._json({"ok": True, "running": dict(app._running), **self._status_payload()})
            return
        if method == "GET" and path == "/api/logs":
            self._json({"ok": True, "items": app.db.list_logs(int(query.get("limit") or 200))})
            return
        if method == "DELETE" and path == "/api/logs":
            app.db.clear_logs()
            self._json({"ok": True})
            return
        if method == "GET" and path == "/api/checkin/logs":
            self._json({"ok": True, "items": app.db.list_checkin_logs(int(query.get("limit") or 100))})
            return
        if method == "POST" and path == "/api/probe":
            detail = app.probe()
            self._json({"ok": True, "detail": detail})
            return

        # ---- 榜单 / 搜索 / 详情 ----
        if method == "GET" and path == "/api/rank":
            self._api_rank(query)
            return
        if method == "GET" and path == "/api/search":
            self._api_search(query)
            return
        if method == "GET" and path == "/api/genres":
            tmdb = app.tmdb()
            if not tmdb.configured():
                self._json({"ok": False, "items": [], "error": "未配置 TMDB API Key"})
                return
            try:
                items = tmdb.genres(str(query.get("media_type") or "movie"))
            except Exception as err:  # noqa: BLE001
                self._json({"ok": False, "items": [], "error": str(err)})
                return
            self._json({"ok": True, "items": items})
            return
        if method == "GET" and path == "/api/detail":
            self._api_detail(query)
            return
        if method == "GET" and path == "/api/image":
            self._api_image(query)
            return

        # ---- 订阅 ----
        if method == "GET" and path == "/api/subscriptions":
            self._json({"ok": True, "items": self._subs_payload()})
            return
        if method == "POST" and path == "/api/subscriptions":
            body = self._body()
            if not body.get("tmdb_id") or not body.get("title"):
                self._error("缺少 tmdb_id 或 title")
                return
            if body.get("media_type") == "tv" and body.get("season") in (None, ""):
                body["season"] = 1
            body["season"] = int(body["season"]) if body.get("media_type") == "tv" and body.get("season") not in (None, "") else None
            new_id = app.db.add_subscription(body)
            if new_id is None:
                self._json({"ok": False, "error": "该订阅已存在"})
                return
            app.log("INFO", f"新增订阅：《{body.get('title')}》")
            app.unignore_sub(app._sub_ignore_key(body.get("tmdb_id"), body.get("media_type"), body.get("season")))
            self._json({"ok": True, "id": new_id})
            return
        m = re.match(r"^/api/subscriptions/(\d+)$", path)
        if m and method == "PUT":
            app.db.update_subscription(int(m.group(1)), self._body())
            self._json({"ok": True})
            return
        if m and method == "DELETE":
            sub = app.db.get_subscription(int(m.group(1)))
            if sub:
                app.ignore_sub(sub)
                app.log("INFO", f"取消订阅：《{sub.get('title')}》"
                                f"（已加入忽略名单，缺集任务不会自动订阅回来）")
            app.db.delete_subscription(int(m.group(1)))
            self._json({"ok": True})
            return
        if method == "GET" and path == "/api/ignored":
            items = []
            for key in app.ignored_subs():
                media_type, _, rest = key.partition(":")
                tmdb_id, _, season = rest.partition(":")
                items.append({"key": key, "tmdb_id": tmdb_id, "media_type": media_type, "season": season})
            self._json({"ok": True, "items": items})
            return
        m = re.match(r"^/api/ignored/(.+)$", path)
        if m and method == "DELETE":
            app.unignore_sub(m.group(1))
            self._json({"ok": True})
            return
        m = re.match(r"^/api/subscriptions/(\d+)/search$", path)
        if m and method == "POST":
            sub = app.db.get_subscription(int(m.group(1)))
            if not sub:
                self._error("订阅不存在", 404)
                return
            started = app.run_async("sync", lambda: app.task_sync(sub_id=int(m.group(1))))
            self._json({"ok": started, "message": "" if started else "已有搜索任务在执行"})
            return

        # ---- 任务触发 ----
        if method == "POST" and path.startswith("/api/run/"):
            job = path[len("/api/run/"):]
            body = self._body()
            if job == "sync":
                ok = app.run_async("sync", lambda: app.task_sync())
            elif job == "check":
                ok = app.run_async("check", lambda: app.task_check())
            elif job == "missing":
                ok = app.run_async("missing", lambda: app.task_missing())
            elif job == "checkin":
                which = str(body.get("which") or "all")
                ok = app.run_async("checkin", lambda: app.task_checkin(which))
            else:
                self._error("未知任务")
                return
            self._json({"ok": ok, "message": "" if ok else "该任务正在执行中"})
            return

        # ---- 挂载与历史 ----
        if method == "GET" and path == "/api/mounts":
            records = app.db.all_records()
            snap = app.db.cache_get("mounts_snapshot") or []
            if not snap:
                snap = app.mounts_live()
            snap_by_code = {str(x.get("shareCode") or ""): x for x in snap if isinstance(x, dict)}
            items = []
            for key, rec in records.items():
                live = snap_by_code.get(str(rec.get("share_code") or "")) or {}
                items.append({
                    **rec,
                    "live": {k: live.get(k) for k in
                             ("status", "lastError", "lastHealthCheckedAt", "fileCount", "importTotal",
                              "importDone", "scanned", "displayPath", "shareCode") if live}
                    if live else None,
                })
            for code, live in snap_by_code.items():
                if not any(str(r.get("share_code") or "") == code for r in records.values()):
                    tmdbid, year, title = _parse_display_path(live.get("displayPath") or "")
                    items.append({
                        "key": "", "title": title or code, "year": year, "tmdb_id": tmdbid,
                        "share_code": code, "mount_id": live.get("mountId") or "",
                        "status": "unmanaged", "last_error": live.get("lastError") or "",
                        "live": live,
                    })
            self._json({
                "ok": True, "items": items,
                "history": app.db.list_replace_history(int(query.get("history") or 100)),
                "mounts_snapshot_at": now_text(),
            })
            return

        self._error("接口不存在", 404)

    # -- API 实现细节 -----------------------------------------------------
    def _status_payload(self) -> dict:
        db = self.app.db
        return {
            "last_sync": db.get_setting("last_result_sync"),
            "last_check": db.get_setting("last_result_check"),
            "last_missing": db.get_setting("last_result_missing"),
            "last_checkin": db.get_setting("last_result_checkin"),
            "counts": {
                "subscriptions": len(db.list_subscriptions()),
                "records": len(db.all_records()),
                "replace_history": len(db.list_replace_history(100000)),
            },
        }

    def _api_rank(self, query: dict) -> None:
        app = self.app
        tmdb = app.tmdb()
        if not tmdb.configured():
            self._json({"ok": False, "error": "未配置 TMDB API Key，请到「设置」里填写", "items": []})
            return
        category = str(query.get("category") or "popular_movie")
        genre = str(query.get("genre") or "")
        media_type = str(query.get("media_type") or "")
        page = int(query.get("page") or 1)
        cache_key = f"rank:{category}:{genre}:{media_type}:{page}"
        cached = app.db.cache_get(cache_key)
        if cached is not None:
            self._json({"ok": True, "items": cached, "cached": True})
            return
        try:
            if genre:
                items = tmdb.discover(media_type or ("tv" if category.endswith("tv") else "movie"), genre, page)
            else:
                items = tmdb.category(category, page)
            app.db.cache_set(cache_key, items, 1800)
            self._json({"ok": True, "items": items})
        except Exception as err:  # noqa: BLE001
            self._json({"ok": False, "error": str(err), "items": []})

    def _api_search(self, query: dict) -> None:
        tmdb = self.app.tmdb()
        if not tmdb.configured():
            self._json({"ok": False, "error": "未配置 TMDB API Key，请到「设置」里填写", "items": []})
            return
        try:
            items = tmdb.search(str(query.get("q") or ""), str(query.get("media_type") or "multi"))
            self._json({"ok": True, "items": items})
        except Exception as err:  # noqa: BLE001
            self._json({"ok": False, "error": str(err), "items": []})

    def _api_detail(self, query: dict) -> None:
        app = self.app
        tmdb = app.tmdb()
        if not tmdb.configured():
            self._json({"ok": False, "error": "未配置 TMDB API Key，请到「设置」里填写"})
            return
        media_type = str(query.get("media_type") or "movie")
        tmdb_id = str(query.get("tmdb_id") or "")
        if not tmdb_id:
            self._error("缺少 tmdb_id")
            return
        try:
            info = tmdb.details(media_type, tmdb_id)
        except Exception as err:  # noqa: BLE001
            self._json({"ok": False, "error": str(err)})
            return
        subs = [s for s in app.db.list_subscriptions()
                if str(s.get("tmdb_id") or "") == tmdb_id and (s.get("media_type") or "") == media_type]
        recs = [r for r in app.db.all_records().values() if str(r.get("tmdb_id") or "") == tmdb_id]
        snapshot = app.db.cache_get("mounts_snapshot") or []
        live_by_code = {str(x.get("shareCode") or ""): x for x in snapshot if isinstance(x, dict)}
        for rec in recs:
            live = live_by_code.get(str(rec.get("share_code") or ""))
            rec["live"] = {k: live.get(k) for k in
                           ("status", "lastError", "lastHealthCheckedAt", "fileCount", "importTotal",
                            "importDone", "scanned", "displayPath") if live} if live else None
        hist = app.db.list_replace_history(30, tmdb_id)
        self._json({"ok": True, "detail": info, "subscriptions": subs, "records": recs, "history": hist})

    def _api_image(self, query: dict) -> None:
        app = self.app
        path = str(query.get("path") or "")
        size = str(query.get("size") or "w342")
        if not path.startswith("/") or ".." in path:
            self._send(400, b"bad path", "text/plain")
            return
        cache_file = app.data_dir / "images" / f"{size}{path}"
        if cache_file.is_file() and cache_file.stat().st_size > 0:
            ctype = mimetypes.guess_type(str(cache_file))[0] or "image/jpeg"
            self._send(200, cache_file.read_bytes(), ctype)
            return
        import requests
        cfg = app.config()
        proxy = str(cfg.get("tmdb_proxy") or "").strip()
        proxies = {"http": proxy, "https": proxy} if proxy else None
        try:
            resp = requests.get(f"{core.TMDB_IMAGE_BASE}/{size}{path}", timeout=15, proxies=proxies)
            if resp.status_code != 200 or not resp.content:
                self._send(404, b"", "text/plain")
                return
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_bytes(resp.content)
            ctype = resp.headers.get("Content-Type") or "image/jpeg"
            self._send(200, resp.content, ctype.split(";")[0])
        except Exception:  # noqa: BLE001
            self._send(404, b"", "text/plain")

    def _subs_payload(self) -> List[dict]:
        app = self.app
        records = app.db.all_records()
        out = []
        for sub in app.db.list_subscriptions():
            item = sub_view(sub)
            key = _sub_key(item)
            rec = records.get(key) or {}
            out.append({**sub, "key": key, "record": rec or None})
        return out


CATEGORIES = [
    {"key": "popular_movie", "label": "热门电影", "media_type": "movie"},
    {"key": "popular_tv", "label": "热门剧集", "media_type": "tv"},
    {"key": "now_playing", "label": "正在热映", "media_type": "movie"},
    {"key": "upcoming", "label": "即将上映", "media_type": "movie"},
    {"key": "trending_week", "label": "本周趋势", "media_type": ""},
    {"key": "top_movie", "label": "高分电影", "media_type": "movie"},
    {"key": "top_tv", "label": "高分剧集", "media_type": "tv"},
]


def main() -> None:
    port = int(os.environ.get("PORT") or 8899)
    data_dir = os.environ.get("DATA_DIR") or "/data"
    app = App(data_dir)
    app.log("INFO", f"{APP_NAME} v{APP_VERSION} 启动，端口 {port}，数据目录 {data_dir}")
    app.start_scheduler()
    app.start_first_sync(delay=20)
    Handler.app = app
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    httpd.daemon_threads = True
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()