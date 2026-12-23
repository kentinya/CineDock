"""将 Jellyfin 的只读条目映射到 CineDock 的 external_library 快照。"""
from __future__ import annotations

import hashlib
import logging
import os
import time
from urllib.parse import quote
from uuid import uuid4

from .. import __version__
from ..core import runtime, secret_store, works
from ..core.registry import register

log = logging.getLogger("cinedock.jellyfin")


def connection():
    config = runtime.get_config().get("jellyfin") or {}
    url = str(config.get("url") or os.getenv("JELLYFIN_URL", "")).strip().rstrip("/")
    key = secret_store.get("jellyfin_api_key") or os.getenv("JELLYFIN_API_KEY", "").strip()
    raw_libraries = str(config.get("library_ids") or os.getenv("JELLYFIN_LIBRARY_IDS", ""))
    libraries = [v.strip() for v in raw_libraries.split(",") if v.strip()]
    fingerprint = hashlib.sha256("\0".join([url, key, *libraries]).encode()).hexdigest()
    return url, key, libraries, fingerprint


def auth_headers(key: str) -> dict[str, str]:
    # 新版 Jellyfin 可关闭旧的 X-Emby-Token 认证。密钥只放在标准认证头里。
    return {"Authorization": (
        'MediaBrowser Client="CineDock", Device="CineDock", DeviceId="cinedock", '
        f'Version="{__version__}", Token="{quote(key, safe="")}"'
    )}


def inventory(items):
    movies, shows, seasons = {}, {}, {}
    episodes = []
    for item in items:
        if item.get("LocationType") == "Virtual" or item.get("IsPlaceHolder") or item.get("IsMissing"):
            continue
        kind = item["Type"]
        if kind == "Episode":
            episodes.append(item)
            continue
        if kind not in ("Movie", "Series"):
            continue
        name = item["Name"]
        tmdb = (item.get("ProviderIds") or {}).get("Tmdb")
        work = works.identity(name, item.get("ProductionYear"), tmdb, "movie" if kind == "Movie" else "tv")
        if not work["tmdb"] and not work["title"]:
            raise ValueError("作品缺少身份信息")
        (movies if kind == "Movie" else shows)[item["Id"]] = {"name": name, "work": work}
    for item in episodes:
        sid = item["SeriesId"]
        season, first = item.get("ParentIndexNumber"), item.get("IndexNumber")
        last = item.get("IndexNumberEnd") or first
        if not all(type(n) is int and n >= 0 for n in (season, first, last)) or not 0 <= last - first <= 1000:
            raise ValueError("Jellyfin 集号不完整")
        group = seasons.setdefault((sid, season), {**shows[sid], "season": season, "episodes": set()})
        group["episodes"].update(range(first, last + 1))
    return {"movies": list(movies.values()),
            "series": [{**row, "episodes": sorted(row["episodes"])} for row in seasons.values()]}


async def read_library(client, url, libraries):
    items = []
    for parent in libraries or [None]:
        params = {"Recursive": "true", "IncludeItemTypes": "Movie,Series,Episode", "Fields": "ProviderIds",
                  "EnableImages": "false", "EnableUserData": "false", "Limit": 500, "StartIndex": 0}
        if parent:
            params["ParentId"] = parent
        total = None
        while True:
            response = await client.get(url + "/Items", params=params)
            response.raise_for_status()
            page = response.json()
            if total is None:
                total = page["TotalRecordCount"]
            batch = page["Items"]
            if (page["TotalRecordCount"] != total or page.get("StartIndex", params["StartIndex"]) != params["StartIndex"]
                    or not batch and params["StartIndex"] < total):
                raise ValueError("Jellyfin 分页不完整")
            items.extend(batch)
            params["StartIndex"] += len(batch)
            if params["StartIndex"] >= total:
                break
    return inventory(items)


@register(kind="event", event="on_daily")
class Jellyfin:
    name = "jellyfin"
    default_enabled = False
    ui_label = "Jellyfin 只读查重"
    ui_description = "从设置页读取只读连接信息，每 10 分钟同步。未就绪时暂停自动转存。"
    provides = {"periodic_tick": "tick", "external_library": "snapshot"}

    def snapshot(self):
        try:
            data = runtime.services().state(self.name).get("inventory")
            if data and data["fingerprint"] == connection()[-1] and 0 <= time.time() - data["scanned_at"] < 1800:
                return {**data, "plugin": self.name, "complete": True, "unavailable": False}
        except Exception as exc:
            log.warning("Jellyfin 库存读取失败 (%s)", type(exc).__name__)
        return {"plugin": self.name, "unavailable": True, "complete": False,
                "series": [], "movies": []}

    async def tick(self):
        import httpx2
        state = runtime.services().state(self.name)
        url, key, libraries, fingerprint = connection()
        last = state.get("last", {})
        if last.get("fingerprint") == fingerprint and 0 <= time.time() - last["time"] < last["delay"]:
            return
        try:
            if not url or not key:
                raise ValueError("未配置 Jellyfin")
            async with httpx2.AsyncClient(headers=auth_headers(key), timeout=15, trust_env=False,
                                          follow_redirects=False) as client:
                data = await read_library(client, url, libraries)
            state.set("inventory", {**data, "fingerprint": fingerprint, "version": uuid4().hex,
                                    "scanned_at": time.time()})
            log.info("Jellyfin 同步成功，电影 %d 部，剧集 %d 集", len(data["movies"]),
                     sum(len(row["episodes"]) for row in data["series"]))
            delay = 600
        except Exception as exc:
            state.delete("inventory")
            # 仅记录状态码与固定提示，避免把请求或服务器返回的敏感信息写入日志。
            if not url or not key:
                reason = "请在设置中填写服务器地址和 API Key"
            elif isinstance(exc, httpx2.HTTPStatusError):
                code = exc.response.status_code
                reason = f"HTTP {code}"
                if code in (401, 403):
                    reason += "，请检查 API Key、访问权限和反向代理的 Authorization 转发"
            else:
                reason = type(exc).__name__
            log.warning("Jellyfin 同步失败，暂停自动转存，60 秒后重试（%s）", reason)
            delay = 60
        state.set("last", {"fingerprint": fingerprint, "time": time.time(), "delay": delay})

    async def handle(self, ctx):
        await self.tick()
