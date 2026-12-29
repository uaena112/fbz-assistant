"""FBZ 订阅助手核心逻辑测试：纯标准库 unittest，外部服务用本地 Mock HTTP 替代。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as app_mod  # noqa: E402
import core  # noqa: E402
from db import Database  # noqa: E402


class FakeTmdb:
    """最小 TMDB 替身：剧集 1396 第 1 季已播 E1-E3；剧集 999 第 1 季已播 E1-E2。"""

    def __init__(self, details=None, seasons=None):
        self._details = details or {}
        self._seasons = seasons or {}

    def configured(self):
        return True

    def details(self, media_type, tmdb_id):
        info = dict(self._details.get(str(tmdb_id)) or {})
        info.setdefault("tmdb_id", tmdb_id)
        info.setdefault("media_type", media_type)
        info.setdefault("title", info.get("name") or f"tmdb-{tmdb_id}")
        info.setdefault("original_title", info.get("title"))
        info.setdefault("year", "2008")
        info.setdefault("poster_path", "")
        info.setdefault("overview", "")
        info.setdefault("vote_average", 8.0)
        info.setdefault("names", [info["title"]])
        info.setdefault("seasons", [{"season_number": 1}])
        return info

    def season(self, tv_id, season_number):
        eps = (self._seasons.get(str(tv_id)) or {}).get(int(season_number)) or []
        return {"season_number": int(season_number), "episodes": [{"episode_number": e, "air_date": "2020-01-01"} for e in eps]}

    def genres(self, media_type="movie"):
        return [{"id": 28, "name": "动作"}, {"id": 18, "name": "剧情"}]


class MockState:
    def __init__(self):
        self.mounts = []
        self.search_map = {}          # keyword -> list of merged 115 entries
        self.preview_items = {}       # shareCode -> preview item
        self.import_calls = []
        self.replace_calls = []
        self.emby_series = []         # [{"Id": "...", "ProviderIds": {"Tmdb": "..."}}]
        self.emby_episodes = {}       # series_id -> [{"ParentIndexNumber":1,"IndexNumber":1}]
        self.import_seq = 0
        self.lock = threading.Lock()

    def next_mount_id(self):
        self.import_seq += 1
        return f"m_new_{self.import_seq}"


STATE = MockState()


class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _send(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except ValueError:
            return {}

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if path == "/api/health":
            return self._send({"status": "ok"})
        if path == "/api/admin/storage/cloud115-share/mounts":
            return self._send({"items": STATE.mounts})
        if path in ("/emby/Items", "/Items"):
            if query.get("IncludeItemTypes") == "Series":
                return self._send({"Items": STATE.emby_series})
            return self._send({"Items": []})
        if path.startswith("/emby/Shows/") or path.startswith("/Shows/"):
            tail = path.split("/Shows/", 1)[1]
            series_id = tail.split("/")[0]
            return self._send({"Items": STATE.emby_episodes.get(series_id) or []})
        if path in ("/emby/Library/VirtualFolders", "/Library/VirtualFolders"):
            return self._send([])
        return self._send({"error": "not found"}, 404)

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        body = self._json_body()
        if path == "/api/search":
            kw = str(body.get("kw") or "")
            entries = STATE.search_map.get(kw) or []
            return self._send({"data": {"merged_by_type": {"115": entries}}})
        if path == "/api/admin/storage/cloud115-share/preview-batch":
            links = body.get("links") or []
            items = []
            for link in links:
                code = core._share_code_from_url(link)
                item = STATE.preview_items.get(code) or {"ok": True, "shareTitle": code, "shareState": 1}
                item = {"ok": True, "shareTitle": code, "shareState": 1, "alreadyMounted": False, **item}
                items.append(item)
            return self._send({"items": items})
        if path == "/api/admin/storage/cloud115-share/import-batch":
            links = body.get("links") or []
            STATE.import_calls.append(links)
            mount_id = STATE.next_mount_id()
            code = core._share_code_from_url(links[0]) if links else ""
            STATE.mounts.append({
                "mountId": mount_id, "shareCode": code, "status": "ok", "lastError": "",
                "displayPath": f"115分享://{code} (mock)", "libraryName": "115 分享",
            })
            return self._send({"items": [{"ok": True, "mountId": mount_id, "status": "created"}], "libraryName": "115 分享"})
        if path.startswith("/api/admin/storage/cloud115-share/mounts/") and path.endswith("/replace"):
            mount_id = path.split("/mounts/", 1)[1].rsplit("/replace", 1)[0]
            link = str(body.get("link") or "")
            STATE.replace_calls.append((mount_id, link))
            new_code = core._share_code_from_url(link)
            entry = next((m for m in STATE.mounts if m.get("mountId") == mount_id), None)
            if entry is None:
                return self._send({"error": "mount not found"}, 404)
            entry["shareCode"] = new_code
            entry["lastError"] = ""
            entry["status"] = "ok"
            entry["displayPath"] = f"115分享://{new_code} (replaced)"
            return self._send({"mountId": mount_id, "displayPath": entry["displayPath"], "libraryName": "115 分享"})
        return self._send({"error": "not found"}, 404)


def _entry(code, note, url=None, password="abcd", day="2026-12-20T10:00:00"):
    return {"url": url or f"https://115.com/s/{code}?password=xxx", "password": password, "note": note, "datetime": day}


class BaseCase(unittest.TestCase):
    server_thread = None
    httpd = None

    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.server_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        STATE.__init__()
        self.tmp = tempfile.mkdtemp(prefix="fbz-test-")
        self.app = app_mod.App(self.tmp)
        self.base = f"http://127.0.0.1:{self.port}"
        self.app.save_config({
            "pansou_url": self.base,
            "fbz_url": self.base,
            "fbz_token": "test-token",
            "tmdb_api_key": "fake",
            "cron_search": "", "cron_check": "", "cron_checkin": "", "cron_missing": "",
        })
        self.app.tmdb = lambda: FakeTmdb(
            details={
                "1396": {"title": "绝命毒师", "year": "2008", "names": ["绝命毒师", "Breaking Bad"]},
                "999": {"title": "某部未订阅剧", "year": "2020"},
            },
            seasons={"1396": {1: [1, 2, 3]}, "999": {1: [1, 2]}},
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestPureFunctions(unittest.TestCase):
    def test_cron_match(self):
        dt = datetime(2026, 12, 29, 8, 5)  # 周二
        self.assertTrue(app_mod.cron_match("5 8 * * *", dt))
        self.assertFalse(app_mod.cron_match("0 8 * * *", dt))
        self.assertTrue(app_mod.cron_match("*/10 * * * *", datetime(2026, 12, 29, 10, 30)))
        self.assertFalse(app_mod.cron_match("*/10 * * * *", datetime(2026, 12, 29, 10, 35)))
        self.assertTrue(app_mod.cron_match("0 */6 * * *", datetime(2026, 12, 29, 12, 0)))
        self.assertTrue(app_mod.cron_match("5 8 * * 2", dt))  # 周二
        self.assertFalse(app_mod.cron_match("5 8 * * 1", dt))
        self.assertFalse(app_mod.cron_match("bad expr", dt))
        self.assertTrue(app_mod.cron_match("5 8 * * 0,2", dt))

    def test_keyword_ladder(self):
        tv = {"name": "绝命毒师", "type": "电视剧", "season": 2}
        self.assertEqual(core._keyword_ladder(tv, True), ["绝命毒师 S02", "绝命毒师"])
        self.assertEqual(core._keyword_ladder(tv, False), ["绝命毒师"])
        movie = {"name": "悲惨世界", "type": "电影"}
        self.assertEqual(core._keyword_ladder(movie, True), ["悲惨世界"])

    def test_score_candidate_year_and_season(self):
        item = {"name": "悲惨世界", "title": "悲惨世界", "year": "2012", "type": "电影"}
        meta = {"names": {"悲惨世界", "Les Misérables"}, "year": "2012", "type": "movie"}
        score, _ = core._score_candidate({"note": "悲惨世界 2012 1080p"}, item, True, False, meta)
        self.assertIsNotNone(score)
        score, reason = core._score_candidate({"note": "悲惨世界 2026 2160p"}, item, True, False, meta)
        self.assertIsNone(score)
        self.assertIn("年份不符", reason)
        score, reason = core._score_candidate({"note": "悲惨世界 1080p"}, item, True, False, meta)
        self.assertIsNone(score)
        self.assertIn("未标年份", reason)
        # 非严格模式放行错年份
        score, _ = core._score_candidate({"note": "悲惨世界 2026 2160p"}, item, False, False, meta)
        self.assertIsNotNone(score)

        tv = {"name": "绝命毒师", "title": "绝命毒师", "year": "2008", "type": "电视剧", "season": 2}
        tv_meta = {"names": {"绝命毒师"}, "year": "2008", "type": "tv"}
        score, _ = core._score_candidate({"note": "绝命毒师 S02 2008 1080p"}, tv, True, False, tv_meta)
        self.assertIsNotNone(score)
        score, reason = core._score_candidate({"note": "绝命毒师 S01 2008 1080p"}, tv, True, False, tv_meta)
        self.assertIsNone(score)
        self.assertIn("季不符", reason)
        score, reason = core._score_candidate({"note": "绝命毒师 2008 1080p"}, tv, True, False, tv_meta)
        self.assertIsNone(score)
        self.assertIn("未标注第 2 季", reason)

    def test_score_candidate_rules(self):
        item = {"name": "盗梦空间", "title": "盗梦空间", "year": "2010", "type": "电影",
                "exclude": "Remux", "include": "2160p,1080p", "resolution": "2160p"}
        meta = {"names": {"盗梦空间"}, "year": "2010", "type": "movie"}
        self.assertIsNone(core._score_candidate({"note": "盗梦空间 2010 2160p Remux"}, item, True, True, meta)[0])
        self.assertIsNone(core._score_candidate({"note": "盗梦空间 2010 720p"}, item, True, True, meta)[0])
        score, _ = core._score_candidate({"note": "盗梦空间 2010 2160p"}, item, True, True, meta)
        self.assertIsNotNone(score)

    def test_parse_display_path(self):
        tmdbid, year, title = core._parse_display_path("115分享://swl7ckn36jl (不为人知的故事 (2026) [tmdbid=292044])")
        self.assertEqual((tmdbid, year, title), ("292044", "2026", "不为人知的故事"))

    def test_is_expired(self):
        now = 1_800_000_000.0
        self.assertTrue(core._is_expired({"lastError": "分享已失效"}, now))
        self.assertTrue(core._is_expired({"status": "expired"}, now))
        self.assertFalse(core._is_expired({"status": "ok", "lastError": ""}, now))
        self.assertFalse(core._is_expired({"status": "ok", "expiredAt": now + 3600}, now))
        self.assertTrue(core._is_expired({"status": "ok", "expiredAt": (now - 60) * 1000}, now))


class TestDatabase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbz-db-")
        self.db = Database(os.path.join(self.tmp, "data.db"))

    def tearDown(self):
        self.db._conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_subscriptions(self):
        sid = self.db.add_subscription({"tmdb_id": "550", "media_type": "movie", "title": "搏击俱乐部", "year": "1999"})
        self.assertIsNotNone(sid)
        self.assertIsNone(self.db.add_subscription({"tmdb_id": "550", "media_type": "movie", "title": "搏击俱乐部"}))
        tv1 = self.db.add_subscription({"tmdb_id": "1396", "media_type": "tv", "title": "绝命毒师", "season": 1})
        tv2 = self.db.add_subscription({"tmdb_id": "1396", "media_type": "tv", "title": "绝命毒师", "season": 2})
        self.assertNotEqual(tv1, tv2)
        self.db.update_subscription(sid, {"status": "paused", "include": "2160p"})
        sub = self.db.get_subscription(sid)
        self.assertEqual(sub["status"], "paused")
        self.assertEqual(sub["include"], "2160p")
        self.assertEqual(len(self.db.list_subscriptions()), 3)
        self.db.delete_subscription(sid)
        self.assertIsNone(self.db.get_subscription(sid))

    def test_records_and_history(self):
        self.db.upsert_record("tmdb:550:-", {"tmdb_id": "550", "title": "搏击俱乐部", "share_code": "abc12345678",
                                            "mount_id": "m1", "status": "mounted", "season": None})
        rec = self.db.get_record("tmdb:550:-")
        self.assertEqual(rec["share_code"], "abc12345678")
        self.assertIsNone(rec["season"])
        self.db.upsert_record("tmdb:550:-", {"status": "expired", "last_error": "分享已失效"})
        rec = self.db.get_record("tmdb:550:-")
        self.assertEqual(rec["status"], "expired")
        self.assertEqual(rec["share_code"], "abc12345678")  # 合并保留旧字段
        self.assertEqual(list(self.db.all_records().keys()), ["tmdb:550:-"])

        self.db.set_used_code("abc12345678", "tmdb:550:-")
        self.assertEqual(self.db.get_used_code("abc12345678")["sub_key"], "tmdb:550:-")

        self.db.add_replace("m1", "550", "搏击俱乐部", "abc12345678", "new12345678", "https://115.com/s/new12345678", True, "ok")
        hist = self.db.list_replace_history(10, "550")
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["new_code"], "new12345678")
        self.assertEqual(hist[0]["ok"], 1)

    def test_cache_logs_checkin(self):
        self.assertIsNone(self.db.cache_get("k"))
        self.db.cache_set("k", {"a": 1}, 60)
        self.assertEqual(self.db.cache_get("k"), {"a": 1})
        self.db.cache_set("k", {"a": 1}, -1)
        self.assertIsNone(self.db.cache_get("k"))

        self.db.add_log("INFO", "hello")
        self.db.add_log("WARN", "world")
        logs = self.db.list_logs(10)
        self.assertEqual([l["message"] for l in logs], ["hello", "world"])
        self.db.prune_logs(1)
        logs = self.db.list_logs(10)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["message"], "world")
        self.db.clear_logs()
        self.assertEqual(self.db.list_logs(10), [])

        self.db.add_checkin_log("115", "success", "ok")
        self.assertEqual(self.db.list_checkin_logs(5)[0]["service"], "115")


class TestTasks(BaseCase):
    def test_sync_import_then_check_replace_native(self):
        sid = self.app.db.add_subscription({"tmdb_id": "550", "media_type": "movie", "title": "搏击俱乐部", "year": "1999"})
        self.assertIsNotNone(sid)
        STATE.search_map["搏击俱乐部"] = [_entry("abc12345678", "搏击俱乐部 1999 1080p 中字")]

        self.app.task_sync()
        sync = self.app.db.get_setting("last_result_sync")
        self.assertEqual(sync["stats"]["imported"], 1, sync)
        self.assertEqual(len(STATE.import_calls), 1)
        rec = self.app.db.get_record("tmdb:550:-")
        self.assertEqual(rec["status"], "mounted")
        self.assertEqual(rec["share_code"], "abc12345678")

        # 挂载失效 + 出现新分享 → 巡检必须走 replace 原地替换，不能重新 import
        STATE.mounts[0]["lastError"] = "分享已失效"
        STATE.search_map["搏击俱乐部"] = [
            _entry("abc12345678", "搏击俱乐部 1999 1080p 中字"),
            _entry("newcode9999", "搏击俱乐部 1999 2160p 中字 合集"),
        ]
        self.app.task_check()
        check = self.app.db.get_setting("last_result_check")
        self.assertEqual(check["stats"]["expired"], 1, check)
        self.assertEqual(check["stats"]["replaced"], 1, check)
        self.assertEqual(len(STATE.replace_calls), 1)
        old_mount_id = "m_new_1"
        self.assertEqual(STATE.replace_calls[0][0], old_mount_id)
        self.assertIn("newcode9999", STATE.replace_calls[0][1])
        self.assertEqual(len(STATE.import_calls), 1, "换链不允许走 import-batch 新建挂载")
        rec = self.app.db.get_record("tmdb:550:-")
        self.assertEqual(rec["share_code"], "newcode9999")
        self.assertEqual(rec["mount_id"], old_mount_id)
        self.assertEqual(rec["status"], "mounted")
        self.assertEqual(len(self.app.db.list_replace_history(10)), 1)

    def test_check_adopts_unmanaged_and_skips_normal(self):
        # 订阅 1396 已在库（挂载是外部工具建的，不在插件 records 里）
        self.app.db.add_subscription({"tmdb_id": "1396", "media_type": "tv", "title": "绝命毒师", "year": "2008", "season": 1})
        STATE.mounts = [
            {"mountId": "m_ext_1", "shareCode": "extcode1111", "status": "ok", "lastError": "",
             "displayPath": "115分享://extcode1111 (绝命毒师 (2008) [tmdbid=1396])", "libraryName": "115 分享 · 剧集"},
            {"mountId": "m_ext_2", "shareCode": "extcode2222", "status": "ok", "lastError": "",
             "displayPath": "115分享://extcode2222 (完全无关的东西 (2025) [tmdbid=777777])", "libraryName": "115 分享 · 电影"},
        ]
        self.app.task_check()
        check = self.app.db.get_setting("last_result_check")
        self.assertEqual(check["stats"]["checked"], 2)
        self.assertEqual(check["stats"]["managed"], 1)
        self.assertEqual(check["stats"]["unmanaged"], 1)
        self.assertEqual(check["stats"]["expired"], 0)
        self.assertEqual(check["stats"]["replaced"], 0)
        rec = self.app.db.get_record("tmdb:1396:1")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["status"], "mounted")
        self.assertEqual(rec["mount_id"], "m_ext_1")
        # 正常挂载绝不能被误替换
        self.assertEqual(STATE.replace_calls, [])

    def test_check_removed_mount_marked_expired(self):
        self.app.db.upsert_record("tmdb:550:-", {
            "key": "tmdb:550:-", "tmdb_id": "550", "media_type": "movie", "title": "搏击俱乐部",
            "year": "1999", "type": "电影", "share_code": "gonecode1234", "mount_id": "m_gone",
            "status": "mounted",
        })
        STATE.mounts = []
        self.app.task_check()
        rec = self.app.db.get_record("tmdb:550:-")
        self.assertEqual(rec["status"], "expired")
        self.assertIn("挂载已不存在", rec["last_error"])

    def test_missing_detect_and_auto_subscribe(self):
        self.app.save_config({"missing_auto_fix": False, "missing_auto_subscribe": True})
        self.app.db.add_subscription({"tmdb_id": "1396", "media_type": "tv", "title": "绝命毒师", "year": "2008", "season": 1})
        STATE.emby_series = [
            {"Id": "s_1396", "ProviderIds": {"Tmdb": "1396"}},
            {"Id": "s_999", "ProviderIds": {"Tmdb": "999"}},
        ]
        STATE.emby_episodes = {
            "s_1396": [{"ParentIndexNumber": 1, "IndexNumber": 1}, {"ParentIndexNumber": 1, "IndexNumber": 2}],
            "s_999": [{"ParentIndexNumber": 1, "IndexNumber": 1}],
        }
        self.app.task_missing()
        res = self.app.db.get_setting("last_result_missing")
        rows = res["rows"]
        self.assertEqual(res["stats"]["missing_items"], 2, res)
        self.assertEqual(res["stats"]["auto_subscribed"], 1, res)
        by_tmdb = {r["tmdb_id"]: r for r in rows}
        self.assertEqual(by_tmdb["1396"]["missing"], [3])
        self.assertEqual(by_tmdb["999"]["missing"], [2])
        created = self.app.db.find_subscription("999", "tv", 1)
        self.assertIsNotNone(created)
        self.assertEqual(created["source"], "missing")

    def test_checkin_requires_config_not_crash(self):
        self.app.save_config({"p115_cookie": "", "re0_cookie": "", "re0_normal_enabled": True, "re0_gambler_enabled": False})
        summary = self.app.task_checkin("all")
        services = [r["service"] for r in summary["items"]]
        self.assertEqual(services, ["115", "re0-normal"])
        self.assertTrue(all(r["status"] != "success" for r in summary["items"]))


class TestHttpApi(BaseCase):
    def test_api_smoke(self):
        import urllib.request

        app_mod.Handler.app = self.app
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), app_mod.Handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"

        def call(method, path, body=None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            req = urllib.request.Request(base + path, data=data, method=method,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        try:
            status, data = call("GET", "/api/health")
            self.assertEqual(status, 200)
            self.assertTrue(data["ok"])
            status, data = call("GET", "/api/bootstrap")
            self.assertTrue(data["ok"])
            self.assertEqual(len(data["categories"]), 7)

            status, data = call("POST", "/api/settings", {"tmdb_language": "zh-CN", "max_candidates": "4"})
            self.assertEqual(data["config"]["max_candidates"], 4)

            status, data = call("POST", "/api/subscriptions", {"tmdb_id": "550", "media_type": "movie", "title": "搏击俱乐部", "year": "1999"})
            self.assertTrue(data["ok"])
            sid = data["id"]
            status, data = call("POST", "/api/subscriptions", {"tmdb_id": "550", "media_type": "movie", "title": "搏击俱乐部"})
            self.assertFalse(data["ok"])
            status, data = call("GET", "/api/subscriptions")
            self.assertEqual(len(data["items"]), 1)
            status, data = call("PUT", f"/api/subscriptions/{sid}", {"status": "paused"})
            self.assertTrue(data["ok"])
            self.assertEqual(call("GET", "/api/subscriptions")[1]["items"][0]["status"], "paused")
            status, data = call("DELETE", f"/api/subscriptions/{sid}")
            self.assertTrue(data["ok"])
            self.assertEqual(call("GET", "/api/subscriptions")[1]["items"], [])

            status, data = call("GET", "/api/mounts")
            self.assertTrue(data["ok"])
            status, data = call("GET", "/api/status")
            self.assertEqual(set(data["running"].keys()), {"sync", "check", "missing", "checkin"})
            status, data = call("GET", "/api/logs?limit=10")
            self.assertTrue(data["ok"])
            status, data = call("GET", "/api/genres?media_type=movie")
            self.assertTrue(data["ok"])
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
