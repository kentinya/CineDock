"""自动追剧设置。旧版只提醒的配置不得自行开启转存。"""
from __future__ import annotations

DEFAULTS = {"enabled": False, "max_series": 20, "search_limit": 50, "max_messages": 5,
            "hour": 9, "tmdb_ids": ""}


def normalize(section: dict) -> None:
    if "track_all" in section or "lookback_days" in section:
        section.pop("track_all", None)
        section.pop("lookback_days", None)
        section["enabled"] = False
    for key, low, high in (("max_series", 1, 100), ("search_limit", 1, 100),
                           ("max_messages", 1, 50), ("hour", 0, 23)):
        value = section.get(key)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"plugins.episode_tracker.{key} 必须是 {low} 到 {high} 的整数")
    ids = section["tmdb_ids"]
    if not isinstance(ids, str):
        raise ValueError("追剧 TMDB ID 请用逗号分隔")
    values = ids.replace("，", ",").split(",") if ids.strip() else []
    if any(not s.strip().isascii() or not s.strip().isdigit() or len(s.strip()) > 9 or int(s) < 1 for s in values):
        raise ValueError("追剧 TMDB ID 请填写正整数，多个用逗号分隔")
    section["tmdb_ids"] = ",".join(dict.fromkeys(str(int(s)) for s in values))
