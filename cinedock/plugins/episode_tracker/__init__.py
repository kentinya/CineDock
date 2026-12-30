"""按已播日期计算缺集，使用已登录的 Telegram 来源搜索并提交候选。"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from bisect import bisect_right

from ...core import link_text, runtime, tmdb, works
from ...core.config import source_bots
from ...core.contracts import RawMessage
from ...core.media import format_episodes, parse_episodes_in_filename
from ...core.parse_rules import parse_115_url, parse_ed2k, regex_fields
from ...core.registry import register
from ..telegraph_links import page_paths

log = logging.getLogger("cinedock.episode_tracker")
NAME = "episode_tracker"


def _aired(value, today):
    try:
        return dt.date.fromisoformat(value) <= today
    except (ValueError, TypeError):
        return False


def aired_episodes(episodes, today):
    return {e["episode"] for e in episodes if type(e.get("episode")) is int and e["episode"] > 0
            and _aired(e.get("air_date"), today)}


def message_pairs(text, rules=None):
    fields = regex_fields(text, rules)
    season = fields["season"]
    if "episodes" in fields["from_rules"]:
        return {(season, ep) for ep in fields["episodes"]}
    pairs, ambiguous = parse_episodes_in_filename(link_text.metadata_text(text))
    if pairs and not ambiguous:
        return {(s if s is not None else season, ep) for s, ep in pairs}
    return {(season, ep) for ep in fields["episodes"]}


def candidate(item, missing, rules):
    text, urls = item["text"], item["urls"]
    links = parse_ed2k(text, urls)
    if not (links or parse_115_url(text, urls)[1] or
            (runtime.get("plugins.telegraph_links.enabled", True) and page_paths(text, urls))):
        return None
    pairs = message_pairs(text, rules)
    if links and not parse_115_url(text, urls)[1]:
        files = {pair for link in links for pair in message_pairs(link["name"])}
        if files:
            pairs = files
    # 未写季号按正常选集规则仅接受第一季，不根据缺集反推季号。
    seasons = {s if s is not None else 1 for s, _ in pairs}
    if len(seasons) != 1:
        return None
    season = seasons.pop()
    hits = sorted(ep for _, ep in pairs if (season, ep) in missing)
    return (season, hits) if hits else None


async def inspect_show(tv_id, known, today):
    opts = {key: runtime.get(f"tmdb.{key}") for key in ("language", "timeout")}
    details = await asyncio.to_thread(tmdb.tv_details, tv_id, **opts)
    title = (details.get("name") or details.get("original_name") or "").strip()
    if details.get("id") != tv_id or not title or not details.get("seasons"):
        raise ValueError("TMDB 条目不完整")
    work = works.identity(title, tmdb.candidate_year(details), tv_id)
    seasons = sorted({s["season"] for s in details["seasons"] if s["season"] > 0
                      and (not s.get("air_date") or _aired(s["air_date"], today))}, reverse=True)
    missing, rows = set(), []
    for season in seasons:
        episodes = await asyncio.to_thread(tmdb.season_episodes, tv_id, season, **opts)
        aired = aired_episodes(episodes, today)
        if not aired:
            continue
        gaps = aired - works.episodes(known, work, season)
        missing.update((season, ep) for ep in gaps)
        rows.append({"season": season, "latest": max(aired), "missing": format_episodes(sorted(gaps)) if gaps else ""})
    return {"id": tv_id, "title": title, "seasons": rows}, missing


def _preview_start(ids, specified, progress):
    """按上次最后一个 TMDB ID 续查，避免库存前面增删剧目导致重复或跳过。"""
    # 旧版游标没有前面几批的结果，必须重新查一轮才能导出完整清单。
    if not progress or progress.get("after") is None or "results" not in progress or progress["tmdb_ids"] != specified:
        return 0
    last = progress["after"]
    if specified:  # 指定列表保留用户顺序，改过列表会从头开始
        return ids.index(last) + 1 if last in ids else 0
    return bisect_right(ids, last)


def _preview_progress(progress, report, ids, selected, specified, gaps):
    if not selected:
        return {}
    if not report["shows"]:
        # 整批失败不记入已检查结果；若是新一轮，则清掉上一轮。
        return progress or {}

    results = dict(progress["results"]) if progress else {}
    for show in report["shows"]:
        key = str(show["id"])
        results[key] = {"title": show["title"], "gaps": sorted(gaps[show["id"]])}
    summary = None
    if not report["next"]:
        # 按末批的剧目范围整理：库存可能在批次之间增删。
        results = {str(tv_id): results.get(str(tv_id)) for tv_id in ids}
        checked = [row for row in results.values() if row is not None]
        summary = {"date": report["date"], "checked": len(checked), "total": len(ids),
                   "missing": sum(len(row["gaps"]) for row in checked)}
    return {"tmdb_ids": specified, "after": selected[-1] if summary is None else None,
            "results": results, "export": summary}


def preview_export_text(preview):
    summary = preview["export"]
    lines = [
        f"缺集清单 · {summary['date']}",
        f"已检查 {summary['checked']} / {summary['total']} 部 · 缺 {summary['missing']} 集",
    ]
    unchecked = [key for key, row in preview["results"].items() if row is None]
    if unchecked:
        lines.append("查询失败或未覆盖（TMDB ID）：" + "、".join(unchecked))
    for tv_id, row in preview["results"].items():
        if not row or not row["gaps"]:
            continue
        title = " ".join(row["title"].split())
        lines.extend(["", f"{title}（TMDB {tv_id}）"])
        seasons = {}
        for season, episode in row["gaps"]:
            seasons.setdefault(season, []).append(episode)
        for season, episodes in seasons.items():
            lines.append(f"  第 {season} 季 · {format_episodes(episodes, limit=len(episodes))}")
    return "\n".join(lines) + "\n"


def _library_targets():
    services = runtime.services()
    view = services.external_library_view()
    if view["episode_unavailable"]:
        raise ValueError("Jellyfin 库存尚未就绪，已暂停补集")
    if not tmdb.api_key():
        raise ValueError("请先在 AI 与 TMDB 中配置 TMDB 密钥")
    known = services.known_series(_snaps=view["snaps"])
    opts = runtime.plugin_config(NAME)
    ids = [int(s) for s in opts["tmdb_ids"].split(",") if s]
    if not ids:
        ids = sorted({int(key[3:]) for row in known if (key := row["work"].get("tmdb"))
                      and key.startswith("tv:") and key[3:].isdigit() and row["season"] > 0})
    return known, ids, opts


async def _inspect_batch(known, selected, total):
    today = dt.date.today()
    report = {"date": today.isoformat(), "total": total, "shows": [], "missing": 0, "found": 0, "errors": []}
    gaps = {}
    for tv_id in selected:
        try:
            show, missing = await inspect_show(tv_id, known, today)
        except Exception as exc:
            report["errors"].append(f"TMDB {tv_id} 查询失败（{type(exc).__name__}）")
            continue
        report["shows"].append(show)
        report["missing"] += len(missing)
        gaps[tv_id] = missing
    return report, gaps


async def inspect_library(cursor=0):
    """自动补集继续使用 Worker 自己的游标。"""
    known, ids, opts = _library_targets()
    cursor = cursor % len(ids) if ids else 0
    selected = (ids[cursor:] + ids[:cursor])[:opts["max_series"]]
    report, gaps = await _inspect_batch(known, selected, len(ids))
    if ids:
        report["next"] = (cursor + len(selected)) % len(ids)
    return report, gaps


async def inspect_preview(progress, *, restart=False):
    """只计算预览结果与下一游标，由调用方在同一事务中保存。"""
    known, ids, opts = _library_targets()
    cursor = 0 if restart else _preview_start(ids, opts["tmdb_ids"], progress)
    if cursor >= len(ids):
        cursor = 0
    # 最后一批只查剩余剧目，不从第一批再取剧目凑数。
    selected = ids[cursor:cursor + opts["max_series"]]
    report, gaps = await _inspect_batch(known, selected, len(ids))
    end = cursor + len(selected)
    next_cursor = end % len(ids) if ids else 0
    # TMDB 整批失败时，保留原检查位置供重试。
    if selected and not report["shows"]:
        next_cursor = cursor
    report.update(start=cursor + 1 if ids else 0, end=end, next=next_cursor)
    progress = _preview_progress(progress if cursor else None, report, ids, selected, opts["tmdb_ids"], gaps)
    report["export"] = progress.get("export")
    return report, progress


def paused():
    services = runtime.services()
    worker = services.health_status().get("worker", {})
    return bool(worker.get("paused") or
                services.state("kernel").get("p115_cooldown", {}).get("until", 0) > time.time())


async def search(report, gaps, targets, source, state):
    services = runtime.services()
    opts = runtime.plugin_config(NAME)
    pending = services.pending_episodes()
    count = 0
    for show in report["shows"]:
        tv_id = show["id"]
        missing = {(s, ep) for s, ep in gaps[tv_id] if (tv_id, s, ep) not in pending}
        for target, rules in targets:
            if not missing:
                break
            if report["found"] >= opts["max_messages"]:
                return True
            if count:
                await asyncio.sleep(1)
            count += 1
            try:
                messages = await asyncio.wait_for(
                    source.search_history(target, show["title"], limit=opts["search_limit"]), 90)
            except Exception as exc:
                report["errors"].append(f"{target} 搜索失败（{type(exc).__name__}）")
                if getattr(exc, "seconds", 0):
                    state.set("wait_until", time.time() + exc.seconds)
                    return False
                continue
            for item in messages:
                if not missing or report["found"] >= opts["max_messages"]:
                    break
                match = candidate(item, missing, rules)
                if not match:
                    continue
                if paused() or services.external_library_view()["episode_unavailable"]:
                    report["errors"].append("存储暂停或 Jellyfin 库存已失效，停止入队")
                    return False
                season, episodes = match
                target_info = {"tmdbid": tv_id, "pairs": [[season, ep] for ep in episodes], "source": target}
                raw = RawMessage(item["source"], item["msg_id"], item["text"], item["urls"],
                                 extra={"backfill": True, NAME: target_info})
                if await services.accept_raw(raw) is not None:
                    report["found"] += 1
                    missing.difference_update((season, ep) for ep in episodes)
    return True


@register(kind="event", event="on_daily")
class EpisodeTracker:
    name = NAME
    default_enabled = False
    ui_label = "追剧补全"
    provides = {"periodic_tick": "tick"}

    async def handle(self, ctx):
        await self.tick()

    async def tick(self):
        cfg = runtime.get_config()
        services = runtime.services()
        state = services.state(NAME)
        now = dt.datetime.now()
        day = now.date().isoformat()
        request = state.get("scan_requested")
        forced = bool(request)
        if not forced and (now.hour < cfg["plugins"][NAME]["hour"] or state.get("last_scan_day") == day
                           or state.get("retry_at", 0) > time.time()):
            return
        if request:
            state.delete("scan_requested")
        state.set("retry_at", time.time() + 300)
        state.set("scan_started_at", time.time())
        state.set("status", "检查中")
        try:
            targets = [(bot, rule.get("parse_rules")) for rule in cfg["sources"]
                       for bot in source_bots(rule) if not bot.lower().startswith("rss:")]
            source = services.source()
            if not targets or source.name != "telegram":
                raise ValueError("请先添加 Telegram 监听来源")
            if source.health()["status"] != "connected":
                raise ValueError("Telegram 尚未连接")
            if paused() or state.get("wait_until", 0) > time.time():
                raise ValueError("存储暂停或 Telegram 要求等待，稍后再试")
            if not runtime.get("plugins.tmdb_enrich.enabled", True):
                raise ValueError("请先启用 TMDB 元数据补全")
            report, gaps = await inspect_library(state.get("cursor", 0))
            complete = True
            if report["shows"] or not report["errors"]:
                state.set("cursor", report.get("next", 0))
                complete = await search(report, gaps, targets, source, state)
            if complete:
                state.set("last_scan_day", day)
            state.set("last_result", report)
            status = "检查完成" if not report["errors"] else "检查有错误"
            log.info("追剧检查 %d 部，缺 %d 集，新入队 %d 条，错误 %d 项",
                     len(report["shows"]), report["missing"], report["found"], len(report["errors"]))
        except ValueError as exc:
            status = str(exc)
        except Exception as exc:
            status = f"检查失败（{type(exc).__name__}）"
            log.warning("追剧%s", status)
        state.set("status", status)
        state.set("scan_started_at", 0)
