"""核心逻辑：盘搜、FBZ、TMDB 客户端 + 订阅打分匹配 + 115 / re0.me 签到。

本模块不依赖 Web 框架，可单独导入做单元测试。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

# ----------------------------------------------------------------------
# 常量（沿用 PanSouFBZ 插件的已验证口径）
# ----------------------------------------------------------------------

DEFAULT_PANSOU_URL = "https://so.252035.xyz"
SHARE_CODE_RE = re.compile(r"/(?:s|share)/([A-Za-z0-9_-]{4,})")
YEAR_RE = re.compile(r"(19|20)\d{2}")
MOUNT_TMDB_RE = re.compile(r"\[tmdbid=(\d+)\]", re.I)
RESOLUTION_RE = re.compile(r"(2160p|1080p|720p|480p|4k|8k)", re.I)
EXPIRED_STATUS = {"expired", "invalid", "failed", "error", "missing", "dead"}

TMDB_API_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p"

STATUS_SUCCESS = "success"
STATUS_ALREADY = "already"
STATUS_INVALID = "invalid_cookie"
STATUS_ERROR = "error"
STATUS_OK_SET = (STATUS_SUCCESS, STATUS_ALREADY)


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ----------------------------------------------------------------------
# 文本 / 链接小工具
# ----------------------------------------------------------------------

def _split_endpoints(value: str) -> List[str]:
    parts = re.split(r"[,;，；\s]+", str(value or "").strip())
    out: List[str] = []
    for part in parts:
        part = part.strip().rstrip("/")
        if not part:
            continue
        if not re.match(r"^https?://", part, re.I):
            part = "http://" + part
        if part not in out:
            out.append(part)
    return out


def _normalize_text(text: str) -> str:
    raw = str(text or "").lower()
    return re.sub(r"[\s·・,，.。:：;；!！?？'\"“”‘’()（）\[\]【】《》<>/\\|+_\-—~]+", "", raw)


def _compact_title(text: str) -> str:
    raw = _normalize_text(text)
    raw = re.sub(r"s\d{1,2}(e\d{1,2})?", "", raw)
    raw = re.sub(r"(19|20)\d{2}", "", raw)
    raw = re.sub(r"第[0-9一二三四五六七八九十]+季", "", raw)
    return raw


def _season_markers(season: int) -> List[str]:
    chinese = "零一二三四五六七八九十"
    cn = chinese[season] if 0 <= season < len(chinese) else str(season)
    return [f"s{season:02d}", f"s{season}", f"第{season}季", f"第{cn}季", f"{season}季"]


def _share_code_from_url(url: str) -> str:
    match = SHARE_CODE_RE.search(url or "")
    return match.group(1) if match else ""


def _with_password(url: str, password: str) -> str:
    url = str(url or "").strip()
    if not url or not password:
        return url
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if query.get("password"):
        return url
    query["password"] = password
    return urlunparse(parsed._replace(query=urlencode(query)))


def _normalize_link(url: str, password: str = "") -> str:
    link = str(url or "").strip()
    if not link:
        return ""
    if link.startswith("//"):
        link = "https:" + link
    elif not re.match(r"^https?://", link, re.I):
        link = "https://" + link.lstrip("/")
    if link.startswith("http://115"):
        link = link.replace("http://", "https://", 1)
    return _with_password(link, password)


def _is_expired(item: dict, now_ts: float) -> bool:
    status = str(item.get("status") or "").lower()
    if status in EXPIRED_STATUS or "expire" in status or "invalid" in status:
        return True
    expired_at = item.get("expiredAt")
    if isinstance(expired_at, (int, float)) and expired_at > 0:
        stamp = float(expired_at)
        if stamp > 1e11:
            stamp /= 1000.0
        if stamp < now_ts:
            return True
    if item.get("lastError"):
        return True
    return False


def _parse_display_path(text: str) -> Tuple[str, str, str]:
    """从 FBZ 挂载的 displayPath 解析 (tmdbid, 年份, 标题)。"""
    raw = str(text or "")
    tmdbid = ""
    matched = MOUNT_TMDB_RE.search(raw)
    if matched:
        tmdbid = matched.group(1)
    title = MOUNT_TMDB_RE.sub("", raw)
    title = re.sub(r"^115分享://[A-Za-z0-9_-]+", "", title).strip()
    if title.startswith("(") and title.endswith(")"):
        title = title[1:-1].strip()
    year = ""
    year_hit = re.search(r"\((\d{4})\)", title)
    if year_hit:
        year = year_hit.group(1)
        title = re.sub(r"\(\d{4}\)", "", title).strip()
    return tmdbid, year, title


def _clean_mount_title(title: str) -> str:
    text = str(title or "")
    text = re.sub(r"\.(mp4|mkv|ts|avi|rmvb|mov|flv|iso|m2ts)$", "", text, flags=re.I)
    text = re.sub(r"[.．]?[Ss]\d{1,2}[Ee]\d{1,4}.*$", "", text)
    text = re.sub(r"[.．]?第\d+[集话期].*$", "", text)
    text = re.sub(
        r"[.．]?(2160p|1080p|720p|480p|4k|8k|web-?dl|webrip|bluray|h\.?26[45]|aac|dts).*$",
        "", text, flags=re.I,
    )
    return text.strip(" .-_·")


def _match_sub_by_title(subs: List[dict], title: str, year: str) -> Optional[dict]:
    flat = _compact_title(_clean_mount_title(title))
    if not flat:
        return None
    for sub in subs:
        sub_flat = _compact_title(str(sub.get("name") or sub.get("title") or ""))
        if not sub_flat:
            continue
        if not (flat == sub_flat or flat.startswith(sub_flat) or sub_flat.startswith(flat)):
            continue
        sub_year = str(sub.get("year") or "").strip()
        if year and sub_year and sub_year != year:
            continue
        return sub
    return None


def _virtual_subscription(entry: dict) -> Optional[dict]:
    tmdbid, year, title = _parse_display_path(entry.get("displayPath") or "")
    name = _clean_mount_title(title)
    if not name:
        return None
    return {
        "name": name, "year": year, "type": "",
        "media_source": "tmdb" if tmdbid else "",
        "media_id": tmdbid, "tmdb_id": tmdbid,
        "media_type": "tv" if entry.get("libraryType") == "tv" else "",
        "season": None, "exact_title": not tmdbid,
    }


def _mount_title(entry: dict) -> Tuple[str, str]:
    _, _, title = _parse_display_path(entry.get("displayPath") or "")
    if not title:
        title = str(entry.get("shareCode") or "")
    detail = str(entry.get("lastError") or entry.get("status") or "")
    return title, detail


# ----------------------------------------------------------------------
# HTTP 请求
# ----------------------------------------------------------------------

class _HttpError(RuntimeError):
    """外部接口错误。"""


def _looks_like_html(resp: Any) -> bool:
    content_type = str(resp.headers.get("Content-Type") or "").lower()
    if "html" in content_type:
        return True
    head = (resp.text or "").lstrip()[:1]
    return head == "<"


def _request_json(
    method: str, url: str, timeout: int = 20, headers: Optional[dict] = None,
    payload: Optional[dict] = None, proxy: str = "",
) -> Any:
    import requests

    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        resp = requests.request(
            method.upper(), url, timeout=timeout, headers=headers or {}, json=payload, proxies=proxies,
        )
    except Exception as err:  # noqa: BLE001
        raise _HttpError(f"{url} 请求失败：{err}") from err
    if resp.status_code >= 400 or _looks_like_html(resp):
        if _looks_like_html(resp):
            raise _HttpError(f"{url} 被网关拦截（HTTP {resp.status_code}，返回 HTML 提示页）")
        raise _HttpError(f"{url} 返回 HTTP {resp.status_code}：{(resp.text or '')[:200]}")
    if not resp.content:
        return {}
    try:
        return resp.json()
    except ValueError as err:
        raise _HttpError(f"{url} 返回内容不是 JSON：{(resp.text or '')[:200]}") from err


# ----------------------------------------------------------------------
# PanSou 盘搜
# ----------------------------------------------------------------------

class PanSouClient:
    def __init__(self, config: dict) -> None:
        raw = str(config.get("pansou_url") or "")
        self.bases = _split_endpoints(raw) or [DEFAULT_PANSOU_URL]
        self.base = self.bases[0]
        self.proxy = str(config.get("pansou_proxy") or "").strip()
        self.token = str(config.get("pansou_token") or "").strip()
        self.timeout = int(config.get("pansou_timeout") or 20)

    @property
    def endpoints(self) -> List[str]:
        return [self.base] + [b for b in self.bases if b != self.base]

    def _headers(self) -> dict:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _call(self, method: str, path: str, payload: Optional[dict] = None) -> Any:
        errors: List[str] = []
        for base in self.endpoints:
            try:
                data = _request_json(method, f"{base}{path}", self.timeout, self._headers(), payload, self.proxy)
            except _HttpError as err:
                errors.append(str(err))
                continue
            self.base = base
            return data
        if not errors:
            raise _HttpError("没有可用的盘搜地址")
        if len(errors) == 1:
            raise _HttpError(errors[0])
        raise _HttpError("所有盘搜地址都不可用：" + " | ".join(errors[:4]))

    def health(self) -> dict:
        try:
            return self._call("GET", "/api/health")
        except _HttpError as err:
            if "404" in str(err):
                return {"status": "unknown"}
            raise

    def ensure_ready(self) -> None:
        try:
            health = self.health()
            if str(health.get("status") or "").lower() not in ("", "unknown"):
                return
        except _HttpError:
            pass
        self.search_115("测试")

    def search_115(self, keyword: str) -> List[dict]:
        payload: Dict[str, Any] = {"kw": keyword, "res": "merge", "src": "all", "cloud_types": ["115"]}
        return _extract_115(self._call("POST", "/api/search", payload))


def _unwrap(data: Any) -> Any:
    if isinstance(data, dict) and isinstance(data.get("data"), dict) and "merged_by_type" in data["data"]:
        return data["data"]
    if isinstance(data, dict) and "code" in data and isinstance(data.get("data"), dict) and "results" in data["data"]:
        return data["data"]
    return data


def _extract_115(data: Any) -> List[dict]:
    items: List[dict] = []
    seen = set()
    data = _unwrap(data)
    if not isinstance(data, dict):
        return items
    merged = data.get("merged_by_type") or data.get("merged") or {}
    if isinstance(merged, dict):
        for entry in merged.get("115") or []:
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("url") or "").strip()
            code = _share_code_from_url(url)
            if not url or not code or code in seen:
                continue
            seen.add(code)
            items.append({
                "url": url,
                "password": str(entry.get("password") or "").strip(),
                "note": str(entry.get("note") or entry.get("title") or "").strip(),
                "datetime": str(entry.get("datetime") or "").strip(),
                "shareCode": code,
            })
    for result in data.get("results") or []:
        if not isinstance(result, dict):
            continue
        title = str(result.get("title") or "")
        for link in result.get("links") or []:
            if not isinstance(link, dict) or str(link.get("type") or "").lower() != "115":
                continue
            url = str(link.get("url") or "").strip()
            code = _share_code_from_url(url)
            if not url or not code or code in seen:
                continue
            seen.add(code)
            items.append({
                "url": url,
                "password": str(link.get("password") or "").strip(),
                "note": title or str(result.get("content") or "").strip(),
                "datetime": str(result.get("datetime") or "").strip(),
                "shareCode": code,
            })
    return items


# ----------------------------------------------------------------------
# FBZ 客户端
# ----------------------------------------------------------------------

class FbzClient:
    """FBZ 115 免转存分享接口（mounts / preview-batch / import-batch / replace）。"""

    def __init__(self, config: dict) -> None:
        self.base = str(config.get("fbz_url") or "").strip().rstrip("/")
        self.token = str(config.get("fbz_token") or "").strip()
        self.timeout = int(config.get("pansou_timeout") or 20)
        self.config = config

    def _headers(self) -> dict:
        return {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "X-Emby-Token": self.token,
            "x-emby-client": "FBZ Web",
        }

    def _url(self, path: str) -> str:
        if not self.base:
            raise _HttpError("未配置 FBZ 地址")
        return f"{self.base}{path}"

    def mounts(self) -> dict:
        return _request_json("GET", self._url("/api/admin/storage/cloud115-share/mounts"), self.timeout, self._headers())

    def preview(self, links: List[str]) -> dict:
        return _request_json(
            "POST", self._url("/api/admin/storage/cloud115-share/preview-batch"),
            self.timeout, self._headers(), {"links": links},
        )

    def replace_mount(self, mount_id: str, link: str) -> dict:
        return _request_json(
            "POST",
            self._url(f"/api/admin/storage/cloud115-share/mounts/{quote(str(mount_id), safe='')}/replace"),
            self.timeout, self._headers(), {"link": link},
        )

    def import_share(self, links: List[str]) -> dict:
        payload = {
            "links": links,
            "libraryType": self.config.get("fbz_library_type") or "mixed",
            "nfoSource": self.config.get("fbz_nfo_source") or "cloud",
            "importPolicy": self.config.get("fbz_import_policy") or "keep_best",
            "isAdult": bool(self.config.get("fbz_is_adult")),
            "autoProbeMediaInfo": bool(self.config.get("fbz_auto_probe")),
        }
        return _request_json(
            "POST", self._url("/api/admin/storage/cloud115-share/import-batch"),
            self.timeout, self._headers(), payload,
        )

    # -- Emby 兼容只读接口（缺集检测用） --------------------------------
    def _emby_get(self, path: str, params: Optional[dict] = None) -> Any:
        """调用 FBZ 的 Emby 兼容只读接口：先试 /emby 前缀，404 再试根路径。"""
        headers = {"Accept": "application/json", "X-Emby-Token": self.token}
        query = dict(params or {})
        query["api_key"] = self.token
        last_err: Optional[Exception] = None
        for prefix in ("/emby", ""):
            url = f"{self.base}{prefix}/{path}?{urlencode(query)}"
            try:
                return _request_json("GET", url, self.timeout, headers)
            except _HttpError as err:
                last_err = err
                if "404" not in str(err):
                    break
        raise last_err or _HttpError("Emby 接口不可用")

    def emby_libraries(self) -> List[dict]:
        data = self._emby_get("Library/VirtualFolders")
        return [x for x in (data or []) if isinstance(x, dict)]

    def emby_items(self, parent_id: str, item_types: str, fields: str) -> List[dict]:
        out: List[dict] = []
        start = 0
        while True:
            data = self._emby_get("Items", {
                "ParentId": parent_id, "Recursive": "true", "IncludeItemTypes": item_types,
                "Fields": fields, "StartIndex": start, "Limit": 200,
                "EnableImages": "false", "EnableTotalRecordCount": "false",
            })
            items = [i for i in (data or {}).get("Items") or [] if isinstance(i, dict)]
            out.extend(items)
            if len(items) < 200:
                break
            start += 200
            if start > 20000:
                break
        return out

    def emby_series_episodes(self, series_id: str) -> List[dict]:
        data = self._emby_get(f"Shows/{quote(str(series_id), safe='')}/Episodes", {
            "Fields": "ParentIndexNumber,IndexNumber,IndexNumberEnd",
            "IsMissing": "false", "EnableImages": "false",
        })
        return [i for i in (data or {}).get("Items") or [] if isinstance(i, dict)]


# ----------------------------------------------------------------------
# TMDB 客户端
# ----------------------------------------------------------------------

class TmdbClient:
    def __init__(self, api_key: str, language: str = "zh-CN", proxy: str = "", timeout: int = 15) -> None:
        self.api_key = str(api_key or "").strip()
        self.language = language or "zh-CN"
        self.proxy = str(proxy or "").strip()
        self.timeout = timeout
        self._cache: Dict[str, Tuple[float, Any]] = {}

    def configured(self) -> bool:
        return bool(self.api_key)

    def _get(self, path: str, params: Optional[dict] = None, ttl: float = 0) -> Any:
        if not self.api_key:
            raise _HttpError("未配置 TMDB API Key")
        query = {"api_key": self.api_key, "language": self.language}
        query.update(params or {})
        url = f"{TMDB_API_BASE}{path}?{urlencode({k: v for k, v in query.items() if v not in (None, '')})}"
        key = url
        if ttl > 0:
            hit = self._cache.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
        data = _request_json("GET", url, self.timeout, {"Accept": "application/json"}, None, self.proxy)
        if ttl > 0:
            self._cache[key] = (time.time() + ttl, data)
        return data

    # -- 列表 ----------------------------------------------------------
    @staticmethod
    def _media_type(raw: dict, fallback: str = "") -> str:
        mt = str(raw.get("media_type") or "").lower()
        if mt in ("movie", "tv"):
            return mt
        if fallback in ("movie", "tv"):
            return fallback
        return "tv" if raw.get("first_air_date") is not None and raw.get("title") is None else "movie"

    def normalize(self, raw: dict, media_type: str = "") -> dict:
        raw = raw or {}
        mt = self._media_type(raw, media_type)
        date = str(raw.get("release_date") or raw.get("first_air_date") or "")
        return {
            "tmdb_id": raw.get("id"),
            "media_type": mt,
            "title": raw.get("title") or raw.get("name") or "",
            "original_title": raw.get("original_title") or raw.get("original_name") or "",
            "year": date[:4],
            "date": date,
            "poster_path": raw.get("poster_path") or "",
            "backdrop_path": raw.get("backdrop_path") or "",
            "overview": raw.get("overview") or "",
            "vote_average": round(float(raw.get("vote_average") or 0), 1),
            "popularity": round(float(raw.get("popularity") or 0), 1),
            "genre_ids": raw.get("genre_ids") or [],
        }

    def category(self, category: str, page: int = 1) -> List[dict]:
        """榜单：返回标准化条目列表。"""
        page = max(1, int(page or 1))
        if category in ("trending_week", "trending_day"):
            window = "week" if category.endswith("week") else "day"
            data = self._get(f"/trending/all/{window}", {"page": page}, ttl=1800)
            return [self.normalize(x) for x in (data or {}).get("results") or []]
        table = {
            "popular_movie": ("/movie/popular", "movie"),
            "popular_tv": ("/tv/popular", "tv"),
            "now_playing": ("/movie/now_playing", "movie"),
            "upcoming": ("/movie/upcoming", "movie"),
            "top_movie": ("/movie/top_rated", "movie"),
            "top_tv": ("/tv/top_rated", "tv"),
        }
        if category not in table:
            category = "popular_movie"
        path, mt = table[category]
        data = self._get(path, {"page": page}, ttl=1800)
        return [self.normalize(x, mt) for x in (data or {}).get("results") or []]

    def discover(self, media_type: str, genre: str = "", page: int = 1) -> List[dict]:
        mt = "tv" if media_type == "tv" else "movie"
        params = {"page": max(1, int(page or 1)), "sort_by": "popularity.desc", "vote_count.gte": 50}
        if genre:
            params["with_genres"] = str(genre)
        data = self._get(f"/discover/{mt}", params, ttl=1800)
        return [self.normalize(x, mt) for x in (data or {}).get("results") or []]

    def search(self, query: str, media_type: str = "multi") -> List[dict]:
        query = str(query or "").strip()
        if not query:
            return []
        mt = media_type if media_type in ("movie", "tv", "multi") else "multi"
        data = self._get(f"/search/{mt}", {"query": query, "include_adult": "false"}, ttl=600)
        return [self.normalize(x, "" if mt == "multi" else mt) for x in (data or {}).get("results") or []]

    def genres(self, media_type: str = "movie") -> List[dict]:
        mt = "tv" if media_type == "tv" else "movie"
        data = self._get(f"/genre/{mt}/list", None, ttl=86400)
        return [{"id": g.get("id"), "name": g.get("name")} for g in (data or {}).get("genres") or []]

    # -- 详情 ----------------------------------------------------------
    def details(self, media_type: str, tmdb_id: Any) -> dict:
        mt = "tv" if media_type == "tv" else "movie"
        raw = self._get(
            f"/{mt}/{tmdb_id}",
            {"append_to_response": "credits,similar,recommendations,alternative_titles"},
            ttl=1800,
        )
        if not isinstance(raw, dict) or not raw.get("id"):
            raise _HttpError(f"TMDB 未找到 {mt} {tmdb_id}")
        base = self.normalize(raw, mt)
        names = [base["title"], base["original_title"]]
        alt = raw.get("alternative_titles") or {}
        for item in (alt.get("titles") or alt.get("results") or []):
            if isinstance(item, dict) and item.get("title"):
                names.append(str(item["title"]))
        for tr in raw.get("translations", {}).get("translations", []) if isinstance(raw.get("translations"), dict) else []:
            td = tr.get("data") if isinstance(tr, dict) else None
            if isinstance(td, dict):
                names.append(td.get("title") or td.get("name") or "")
        cast = []
        for person in ((raw.get("credits") or {}).get("cast") or [])[:14]:
            cast.append({
                "name": person.get("name") or "",
                "character": person.get("character") or "",
                "profile_path": person.get("profile_path") or "",
            })
        similar_raw = ((raw.get("recommendations") or {}).get("results")
                       or (raw.get("similar") or {}).get("results") or [])
        similar = [self.normalize(x, mt) for x in similar_raw][:12]
        seasons = []
        for s in raw.get("seasons") or []:
            seasons.append({
                "season_number": s.get("season_number"),
                "name": s.get("name") or "",
                "air_date": s.get("air_date") or "",
                "episode_count": s.get("episode_count") or 0,
                "poster_path": s.get("poster_path") or "",
            })
        return {
            **base,
            "runtime": raw.get("runtime") or (raw.get("episode_run_time") or [0])[0] or 0,
            "status": raw.get("status") or "",
            "number_of_seasons": raw.get("number_of_seasons") or 0,
            "number_of_episodes": raw.get("number_of_episodes") or 0,
            "genres": [{"id": g.get("id"), "name": g.get("name")} for g in raw.get("genres") or []],
            "tagline": raw.get("tagline") or "",
            "seasons": seasons,
            "cast": cast,
            "similar": similar,
            "names": sorted({n.strip() for n in names if str(n or "").strip()}),
        }

    def season(self, tv_id: Any, season_number: int) -> dict:
        raw = self._get(f"/tv/{tv_id}/season/{int(season_number)}", None, ttl=1800)
        episodes = []
        for ep in (raw or {}).get("episodes") or []:
            episodes.append({
                "episode_number": ep.get("episode_number"),
                "name": ep.get("name") or "",
                "air_date": (ep.get("air_date") or "")[:10],
                "overview": ep.get("overview") or "",
                "still_path": ep.get("still_path") or "",
            })
        return {"season_number": int(season_number), "episodes": episodes}


def tmdb_meta(client: Optional[TmdbClient], item: dict) -> Optional[dict]:
    """给打分用的权威元数据：全部译名 + 上映年。"""
    if client is None or not client.configured():
        return None
    tmdb_id = str(item.get("tmdb_id") or item.get("media_id") or "").strip()
    if not tmdb_id.isdigit():
        return None
    media_type = str(item.get("media_type") or "")
    if not media_type:
        media_type = "tv" if item.get("type") == "电视剧" else "movie"
    try:
        info = client.details(media_type, tmdb_id)
    except Exception:  # noqa: BLE001
        return None
    names = set(info.get("names") or [])
    if info.get("title"):
        names.add(info["title"])
    return {"names": names, "year": info.get("year") or str(item.get("year") or ""), "type": media_type}


# ----------------------------------------------------------------------
# 订阅打分（沿用 PanSouFBZ 1.0.6 口径）
# ----------------------------------------------------------------------

def _sub_key(item: dict) -> str:
    media = str(item.get("tmdb_id") or item.get("media_id") or item.get("name") or "").strip()
    season = item.get("season")
    source = item.get("media_source") or "tmdb"
    return f"{source}:{media}:{season if season is not None else '-'}"


def _build_keyword(item: dict, include_season: bool) -> str:
    name = str(item.get("name") or item.get("title") or "").strip()
    if not name:
        return ""
    if include_season and item.get("type") == "电视剧" and item.get("season"):
        season = int(item["season"])
        if season > 1:
            return f"{name} S{season:02d}"
    return name


def _keyword_ladder(item: dict, include_season: bool) -> List[str]:
    ladder: List[str] = []
    first = _build_keyword(item, include_season)
    name = str(item.get("name") or item.get("title") or "").strip()
    if first:
        ladder.append(first)
    if name and name not in ladder:
        ladder.append(name)
    return ladder


def _score_candidate(candidate: dict, item: dict, strict: bool, use_rule: bool,
                     meta: Optional[dict] = None) -> Tuple[Optional[float], str]:
    note = str(candidate.get("note") or "")
    flat_note = _normalize_text(note)
    flat_note_title = _compact_title(note)
    sub_title = str(item.get("name") or item.get("title") or "").strip()
    titles = [t for t in ({sub_title} | set((meta or {}).get("names") or ())) if t]
    if not titles:
        return None, "订阅标题为空"
    exact = bool(item.get("exact_title"))
    matched = ""
    for title in sorted(titles, key=len, reverse=True):
        flat_title = _compact_title(title)
        if not flat_title:
            continue
        if exact:
            if not flat_note_title.startswith(flat_title):
                continue
        elif flat_title not in flat_note_title:
            continue
        matched = title
        break
    if not matched:
        return None, "标题不匹配"

    score = 4.0
    reason = ["标题匹配" if matched == sub_title else f"别名匹配 {matched}"]
    wanted_years = {
        int(v) for v in (str((meta or {}).get("year") or "").strip(), str(item.get("year") or "").strip())
        if v.isdigit()
    }
    note_years = {int(m.group(0)) for m in YEAR_RE.finditer(flat_note)}
    if wanted_years:
        if any(abs(f - w) <= 1 for f in note_years for w in wanted_years):
            score += 2.0
            reason.append(f"年份匹配 {'/'.join(str(w) for w in sorted(wanted_years))}")
        elif strict and note_years:
            found_text = "/".join(str(y) for y in sorted(note_years))
            wanted_text = "/".join(str(w) for w in sorted(wanted_years))
            return None, f"年份不符（资源 {found_text}，订阅 {wanted_text}）"
        elif strict:
            return None, "资源未标年份"

    if item.get("type") == "电视剧" and item.get("season") is not None:
        season = int(item["season"])
        if any(marker in flat_note for marker in _season_markers(season)):
            score += 2.0
            reason.append(f"季匹配 S{season:02d}")
        elif strict and season > 1:
            others = re.findall(r"s\d{2}", flat_note)
            if others:
                return None, f"季不符（资源 {others[0]}）"
            return None, f"未标注第 {season} 季"
    if any(w in note for w in ("合集", "全集", "全季", "完整版")):
        score += 1.0
        reason.append("合集")
    resolution = str(item.get("resolution") or "").strip()
    if use_rule and resolution:
        wanted = [p.strip().lower() for p in re.split(r"[,，]", resolution) if p.strip()]
        found = [m.lower() for m in RESOLUTION_RE.findall(note)]
        if found and wanted and not any(x.replace("4k", "2160p") in wanted for x in found):
            return None, f"分辨率不符（要求 {resolution}，资源 {found[0]}）"
        if found:
            score += 0.5
    if use_rule:
        exclude = str(item.get("exclude") or "").strip()
        if exclude:
            for word in re.split(r"[,，]", exclude):
                word = word.strip()
                if word and re.search(word, note, re.I):
                    return None, f"命中排除词 {word}"
        include = str(item.get("include") or "").strip()
        if include:
            words = [w.strip() for w in re.split(r"[,，]", include) if w.strip()]
            if words and not any(re.search(w, note, re.I) for w in words):
                return None, f"未命中包含词 {include}"
    stamp = str(candidate.get("datetime") or "")
    if stamp:
        try:
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00")).replace(tzinfo=None)
            days = (datetime.now() - parsed).days
            if 0 <= days <= 120:
                score += 1.0
                reason.append("近 120 天")
        except ValueError:
            pass
    return score, "，".join(reason)


def _timestamp(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value or "").replace("Z", "+00:00")).replace(tzinfo=None).timestamp()
    except ValueError:
        return 0.0


def _rank_candidates(candidates: List[dict], item: dict, strict: bool, use_rule: bool,
                     tmdb_client: Optional[TmdbClient] = None) -> List[dict]:
    meta = tmdb_meta(tmdb_client, item)
    scored: List[Tuple[float, dict]] = []
    for candidate in candidates:
        score, reason = _score_candidate(candidate, item, strict, use_rule, meta)
        if score is None:
            continue
        enriched = dict(candidate)
        enriched["score"] = score
        enriched["reason"] = reason
        scored.append((score, enriched))
    scored.sort(key=lambda pair: (-pair[0], -_timestamp(pair[1].get("datetime"))))
    return [entry for _, entry in scored]


def _search_ladder(client: Any, ladder: List[str]) -> Tuple[List[dict], str]:
    hits: List[dict] = []
    used = ladder[0] if ladder else ""
    for index, kw in enumerate(ladder):
        if index:
            time.sleep(0.3)
        hits = client.search_115(kw)
        used = kw
        if hits:
            break
    return hits, used


# ----------------------------------------------------------------------
# 签到：115 枫叶签到 + re0.me（普通 / 赌狗）
# ----------------------------------------------------------------------

RE0_BASE = "https://re0.me"
RE0_CHECKIN_NAME = "checkIn"
RE0_DEFAULT_ACTION = "4035ea1f3d636dc87ddf10196c2103e4c8b9d442c2"
RE0_ROUTER_STATE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%22(app)%22%2C%7B%22children%22%3A"
    "%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%2Ctrue%5D"
)
RE0_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0"
)
RE0_SA_TOKEN_COOKIE = "hdh_sa_token"
RE0_CHUNK_RE = re.compile(r'/_next/static/chunks/[^"\\\s>]+?\.js')
RE0_ACTION_RE = re.compile(r'createServerReference\)\("([0-9a-f]{40,})"[^)]{0,200}?"' + RE0_CHECKIN_NAME + r'"')
RE0_MAX_CHUNKS = 12

P115_UA = "Mozilla/5.0"
P115_SIGN_URL = "https://proapi.115.com/android/2.0/user/points_sign"


class CheckinError(Exception):
    pass


def normalize_cookie(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.lower().startswith("cookie:"):
        text = text[len("cookie:"):]
    parts = [part.strip() for part in re.split(r"[;\r\n]+", text) if part.strip()]
    return "; ".join(parts)


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        try:
            return int(float(str(value).strip()))
        except (TypeError, ValueError):
            return None


def _checkin_result(status: str, message: str, **extra: Any) -> Dict[str, Any]:
    data = {"status": status, "message": message}
    data.update(extra)
    return data


def _make_httpx_client(proxy: str = "", timeout: float = 30.0):
    import httpx
    kwargs: Dict[str, Any] = {
        "timeout": timeout, "follow_redirects": False,
        "headers": {"accept-language": "zh-CN,zh;q=0.9,en;q=0.8"},
    }
    if proxy and proxy.strip():
        kwargs["proxy"] = proxy.strip()
    return httpx.Client(**kwargs)


def _re0_base_headers(ua: str, cookie: str) -> Dict[str, str]:
    headers = {"user-agent": ua or RE0_DEFAULT_UA, "accept-language": "zh-CN,zh;q=0.9,en;q=0.8"}
    if cookie:
        headers["cookie"] = cookie
    return headers


def _re0_seed_cookie_jar(client: Any, cookie: str) -> None:
    for part in (cookie or "").split(";"):
        name, sep, value = part.strip().partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not name or name.lower() in ("path", "domain", "expires", "max-age"):
            continue
        if name == RE0_SA_TOKEN_COOKIE:
            continue
        try:
            client.cookies.set(name, value, domain="re0.me", path="/")
        except Exception:  # noqa: BLE001
            continue


def _re0_cookie_names(client: Any) -> List[str]:
    names: List[str] = []
    try:
        for c in client.cookies.jar:
            n = str(c.name or "").strip()
            if n and n not in names:
                names.append(n)
    except Exception:  # noqa: BLE001
        pass
    return names


def re0_discover_action(client: Any, cookie: str, ua: str) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    import httpx

    headers = _re0_base_headers(ua, cookie)
    headers.update({
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "upgrade-insecure-requests": "1", "sec-fetch-dest": "document",
        "sec-fetch-mode": "navigate", "sec-fetch-site": "same-origin", "sec-fetch-user": "?1",
        "cache-control": "no-cache", "pragma": "no-cache",
    })
    try:
        resp = client.get(RE0_BASE + "/", headers=headers)
    except httpx.HTTPError as err:
        return None, _checkin_result(STATUS_ERROR, f"访问 re0.me 失败：{err}", kind="network")
    if resp.status_code == 403:
        return None, _checkin_result(STATUS_INVALID, "re0.me 返回 403（Cloudflare）：出口 IP 被屏蔽或 Cookie 失效", kind="cf_block")
    if resp.status_code != 200:
        return None, _checkin_result(STATUS_ERROR, f"re0.me 首页返回 HTTP {resp.status_code}", kind="http_status")
    html = resp.text or ""
    chunks = RE0_CHUNK_RE.findall(html)
    layout = [c for c in chunks if re.search(r"app/\(app\)/layout-", c)]
    candidates = layout + [c for c in chunks if c not in layout][:RE0_MAX_CHUNKS]
    seen = set()
    for url in candidates:
        if url in seen:
            continue
        seen.add(url)
        try:
            sep = "&" if "?" in url else "?"
            chunk = client.get(
                f"{RE0_BASE}{quote(url, safe='/()@:._-~')}{sep}_={time.time_ns()}",
                headers={
                    **_re0_base_headers(ua, cookie), "accept": "*/*",
                    "sec-fetch-dest": "script", "sec-fetch-mode": "no-cors",
                    "sec-fetch-site": "same-origin", "cache-control": "no-cache", "pragma": "no-cache",
                },
            )
        except httpx.HTTPError:
            continue
        if chunk.status_code != 200:
            continue
        match = RE0_ACTION_RE.search(chunk.text or "")
        if match:
            return match.group(1), None
    return None, None


def _parse_re0_flight(text: str) -> Optional[Dict[str, Any]]:
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or ":" not in line or not line[0].isdigit():
            continue
        _, _, rest = line.partition(":")
        rest = rest.strip()
        if not rest.startswith("{"):
            continue
        try:
            obj = json.loads(rest)
        except ValueError:
            continue
        if isinstance(obj, dict) and ("error" in obj or "response" in obj or "success" in obj or "code" in obj):
            return obj
    body = (text or "").strip()
    if body.startswith("{"):
        try:
            obj = json.loads(body)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and ("error" in obj or "response" in obj or "success" in obj or "code" in obj):
            return obj
    return None


def _re0_snippet(text: str, limit: int = 160) -> str:
    flat = re.sub(r"\s+", " ", text or "").strip()
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _re0_parse_conflict(text: str) -> Dict[str, Any]:
    obj = _parse_re0_flight(text)
    message, description, code = "", "", ""
    if isinstance(obj, dict):
        code = str(obj.get("code") or "").strip()
        err = obj.get("error")
        if isinstance(err, dict):
            message = str(err.get("message") or "").strip()
            description = str(err.get("description") or "").strip()
            code = code or str(err.get("code") or "").strip()
        elif err is not None:
            message = str(err).strip()
        else:
            resp = obj.get("response")
            if isinstance(resp, dict):
                message = str(resp.get("message") or resp.get("msg") or "").strip()
            elif resp is not None:
                message = str(resp).strip()
            if not message and not description:
                message = str(obj.get("message") or obj.get("msg") or "").strip()
    if message or description:
        detail = "：".join(p for p in (message, description) if p)
        if code:
            detail = f"{detail}（{code}）"
    else:
        detail = _re0_snippet(text, 120)
    combined = f"{message} {description} {text or ''}".strip()
    low = combined.lower()
    if (code.lower() in ("action_token_invalid", "invalid_action_token", "invalid_server_action")
            or "安全验证已更新" in combined or "请重试" in message or "please retry" in low):
        return _checkin_result(STATUS_ERROR, f"re0.me 安全验证已更新：{detail}", kind="stale_action")
    if any(w in combined for w in ("已经签到", "已签到", "已经参与", "已完成", "明天再来")):
        return _checkin_result(STATUS_ALREADY, detail or "今日已签到")
    if "server action" in low or "older or newer deployment" in low or "failed to find" in low:
        return _checkin_result(STATUS_ERROR, f"re0.me 签到接口返回 409（Server Action 过期）：{detail}", kind="stale_action")
    return _checkin_result(STATUS_ERROR, f"re0.me 返回 409（冲突）：{detail}", kind="conflict")


def _re0_parse_response(status_code: int, text: str) -> Dict[str, Any]:
    if status_code == 403:
        return _checkin_result(STATUS_INVALID, "re0.me 返回 403（Cloudflare）：出口 IP 被屏蔽或 Cookie 失效", kind="cf_block")
    if status_code == 409:
        return _re0_parse_conflict(text)
    if status_code == 428:
        return _checkin_result(STATUS_ERROR, f"re0.me 安全验证 token 缺失或过期（HTTP 428）：{_re0_snippet(text, 120)}", kind="stale_action")
    detail = _re0_snippet(text, 120)
    suffix = f"：{detail}" if detail else ""
    if status_code == 404:
        return _checkin_result(STATUS_ERROR, f"re0.me 签到接口返回 404（Server Action 可能已更新）{suffix}", kind="unknown_action")
    if status_code >= 500:
        return _checkin_result(STATUS_ERROR, f"re0.me 服务器异常（HTTP {status_code}）{suffix}", kind="http_status")
    if status_code != 200:
        return _checkin_result(STATUS_ERROR, f"re0.me 签到返回 HTTP {status_code}{suffix}", kind="http_status")
    obj = _parse_re0_flight(text)
    if obj is None:
        low = (text or "").lower()
        if "login" in low or "登录" in (text or ""):
            return _checkin_result(STATUS_INVALID, "re0.me Cookie 已失效（未登录）", kind="need_login")
        return _checkin_result(STATUS_ERROR, "未能解析 re0.me 返回结果", kind="unparsed")
    if "error" in obj and obj.get("error") is not None:
        err = obj.get("error")
        if not isinstance(err, dict):
            err = {"message": str(err)}
        message = str(err.get("message") or "").strip()
        description = str(err.get("description") or "").strip()
        combined = f"{message} {description}"
        code = str(err.get("code") or "").strip()
        if "已经签到" in combined or "已签到" in combined:
            return _checkin_result(STATUS_ALREADY, description or message or "今日已签到")
        if "登录" in combined or code in ("401", "403"):
            return _checkin_result(STATUS_INVALID, description or message or "re0.me Cookie 已失效", kind="need_login")
        detail = description or message or "未知错误"
        if message and description and message not in description:
            detail = f"{message}：{description}"
        return _checkin_result(STATUS_ERROR, detail, kind="api_error", code=code)
    if obj.get("success") is False:
        message = str(obj.get("message") or obj.get("msg") or "").strip()
        code = str(obj.get("code") or "").strip()
        combined = f"{message} {code}".lower()
        if code.lower() == "action_token_invalid" or "安全验证已更新" in message or "请重试" in message:
            return _checkin_result(STATUS_ERROR, f"re0.me 安全验证已更新：{message}", kind="stale_action")
        if any(w in message for w in ("已经签到", "已签到", "已经参与", "明天再来")):
            return _checkin_result(STATUS_ALREADY, message)
        if "登录" in combined or code in ("401", "403"):
            return _checkin_result(STATUS_INVALID, message or "re0.me Cookie 已失效", kind="need_login")
        return _checkin_result(STATUS_ERROR, message or f"re0.me 返回失败（code={code or '未知'}）", kind="api_error", code=code)
    response = obj.get("response")
    if isinstance(response, dict):
        message = str(response.get("message") or response.get("msg") or "").strip() or "签到成功"
        return _checkin_result(STATUS_SUCCESS, message)
    if response is not None:
        return _checkin_result(STATUS_SUCCESS, str(response) or "签到成功")
    return _checkin_result(STATUS_ERROR, "re0.me 返回结果为空", kind="unparsed")


def re0_checkin(client: Any, cookie: str, ua: str, action_id: str, gambler: bool = False) -> Dict[str, Any]:
    import httpx

    headers = _re0_base_headers(ua, cookie)
    headers.update({
        "accept": "text/x-component", "content-type": "text/plain;charset=UTF-8",
        "next-action": action_id, "next-router-state-tree": RE0_ROUTER_STATE,
        "origin": RE0_BASE, "referer": RE0_BASE + "/",
        "sec-fetch-dest": "empty", "sec-fetch-mode": "cors", "sec-fetch-site": "same-origin",
    })
    payload = b"[true]" if gambler else b"[false]"
    try:
        resp = client.post(RE0_BASE + "/", headers=headers, content=payload)
    except httpx.HTTPError as err:
        return _checkin_result(STATUS_ERROR, f"请求 re0.me 签到失败：{err}", kind="network")
    return _re0_parse_response(resp.status_code, resp.text or "")


def run_re0_checkin(cookie: str, ua: str = "", gambler: bool = False, proxy: str = "") -> Dict[str, Any]:
    """完整跑一次 re0.me 签到（自动刷新安全令牌、自动重试）。"""
    cookie = normalize_cookie(cookie)
    if not cookie:
        return _checkin_result(STATUS_ERROR, "未配置 re0.me Cookie", kind="no_cookie")
    ua = ua or RE0_DEFAULT_UA
    client = _make_httpx_client(proxy)
    try:
        _re0_seed_cookie_jar(client, cookie)
        last: Dict[str, Any] = _checkin_result(STATUS_ERROR, "未知错误")
        for _attempt in range(2):
            action, err = re0_discover_action(client, cookie, ua)
            if err is not None:
                return err
            if not action:
                action = RE0_DEFAULT_ACTION
            last = re0_checkin(client, cookie, ua, action, gambler)
            if last.get("kind") != "stale_action":
                return last
        return last
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def p115_user_id(cookie: str) -> Optional[str]:
    for part in normalize_cookie(cookie).split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name.strip() == "UID":
            head = value.strip().partition("_")[0]
            return head if head.isdigit() else None
    return None


def _p115_error(resp: Any) -> Optional[Dict[str, Any]]:
    if resp.status_code in (401, 403):
        return _checkin_result(STATUS_INVALID, f"115 鉴权失败（HTTP {resp.status_code}），Cookie 已失效", kind="invalid")
    try:
        body = resp.json()
    except ValueError:
        return _checkin_result(STATUS_ERROR, f"115 返回非 JSON（HTTP {resp.status_code}）", kind="bad_json")
    if not isinstance(body, dict):
        return _checkin_result(STATUS_ERROR, "115 返回格式异常", kind="bad_json")
    if body.get("state", True) is not False:
        return None
    errno_value = _as_int(body.get("errno") or body.get("errNo") or body.get("errcode") or body.get("errCode"))
    error = str(body.get("error") or body.get("message") or body.get("msg") or "").strip()
    if errno_value in (99, 911) or "登录" in error or "验证账号" in error:
        detail = error or (f"错误码 {errno_value}" if errno_value is not None else "未登录")
        return _checkin_result(STATUS_INVALID, f"115 Cookie 已失效：{detail}", kind="invalid")
    return _checkin_result(STATUS_ERROR, f"115 返回错误：{error or f'错误码 {errno_value}'}", kind="api_error")


def run_p115_checkin(cookie: str, proxy: str = "") -> Dict[str, Any]:
    import httpx

    cookie = normalize_cookie(cookie)
    if not cookie:
        return _checkin_result(STATUS_ERROR, "未配置 115 Cookie", kind="no_cookie")
    user_id = p115_user_id(cookie)
    if not user_id:
        return _checkin_result(STATUS_ERROR, "115 Cookie 缺少 UID 字段，请使用安卓端 Cookie", kind="no_uid")
    headers = {
        "cookie": cookie, "user-agent": P115_UA, "accept": "application/json, text/plain, */*",
        "origin": "https://115.com", "referer": "https://115.com/",
    }
    client = _make_httpx_client(proxy)
    try:
        try:
            resp = client.get(P115_SIGN_URL, headers=headers)
        except httpx.HTTPError as err:
            return _checkin_result(STATUS_ERROR, f"请求 115 签到状态失败：{err}", kind="network")
        error = _p115_error(resp)
        if error is not None:
            return error
        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        data = data if isinstance(data, dict) else {}
        if _as_int(data.get("is_sign_today")) == 1:
            return _checkin_result(STATUS_ALREADY, "今日已签到")
        timestamp = int(time.time())
        token = hashlib.sha1(f"{user_id}-Points_Sign@#115-{timestamp}".encode("utf-8")).hexdigest()
        try:
            resp = client.post(P115_SIGN_URL, headers=headers, data={"token": token, "token_time": timestamp})
        except httpx.HTTPError as err:
            return _checkin_result(STATUS_ERROR, f"提交 115 签到失败：{err}", kind="network")
        error = _p115_error(resp)
        if error is not None:
            return error
        try:
            body = resp.json()
        except ValueError:
            return _checkin_result(STATUS_ERROR, "115 签到返回非 JSON", kind="bad_json")
        data = body.get("data") if isinstance(body, dict) else None
        data = data if isinstance(data, dict) else {}
        days = _as_int(data.get("continuous_day"))
        points = _as_int(data.get("points_num"))
        parts = ["签到成功"]
        if days is not None:
            parts.append(f"连续签到 {days} 天")
        if points is not None:
            parts.append(f"获得 {points} 积分")
        return _checkin_result(STATUS_SUCCESS, "，".join(parts))
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
