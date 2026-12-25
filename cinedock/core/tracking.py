"""限制追剧任务只接收本次确认缺少的剧集。"""
from __future__ import annotations


def restrict_episodes(ctx) -> bool:
    target = ctx.raw.extra.get("episode_tracker")
    if target is None:
        return True
    match = ctx.meta.get("tmdb", {})
    p = ctx.parsed
    seasons = {int(season) for season, _ in target["pairs"]}
    try:
        identity_matches = (int(match.get("tmdbid") or 0) == target["tmdbid"]
                            and int((p.raw_fields if p else {}).get("tmdbid") or 0) == target["tmdbid"])
    except (TypeError, ValueError):
        identity_matches = False
    if not (p and match.get("matched") and match.get("kind") == "tv" and identity_matches
            and p.season in (None, *seasons)):
        ctx.log("追剧补全未确认目标剧集的 TMDB ID 或季号，跳过")
        return False
    if p.episodes:
        parsed_pairs = set()
        for ep in p.episodes:
            possible = {(season, number) for season, number in target["pairs"]
                        if number == ep and (p.season is None or season == p.season)}
            if len(possible) == 1:
                parsed_pairs.update(possible)
    else:
        parsed_pairs = set(map(tuple, target["pairs"]))
    matched = sorted(set(map(tuple, target["pairs"])).intersection(parsed_pairs))
    if not matched:
        ctx.log("识别结果未命中本次缺集，跳过")
        return False
    p.season = next(iter(seasons)) if len(seasons) == 1 else p.season
    p.episodes = sorted({ep for _, ep in matched})
    ctx.source_rule["episodes_from"] = "message"
    return True
