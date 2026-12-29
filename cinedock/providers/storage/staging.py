"""转存任务目录：片名、已匹配的 TMDB ID 与稳定的任务标记。"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

from ...core.contracts import PipelineContext

_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f]')
# 留足跨网盘客户端的余量，超长片名只截断前缀，不截断 ID 标记。
_MAX_NAME_BYTES = 180


def ensure_task_directory(ctx: PipelineContext, siblings: Iterable[dict[str, Any]],
                          mkdir: Callable[[str], int]) -> int:
    """复用同一任务之前建好的目录；片名修订或版本升级后也不会重建。"""
    legacy = f".cinedock-{ctx.task_id}"
    suffix = f" [cinedock-{ctx.task_id}]"
    matches = [item for item in siblings if item["name"] == legacy or item["name"].endswith(suffix)]
    if matches:
        if len(matches) != 1 or not matches[0]["is_dir"]:
            raise RuntimeError("暂存目录名称冲突，需人工处理")
        return int(matches[0]["id"])

    tmdb = ctx.meta.get("tmdb") or {}
    tmdb_id = str(tmdb.get("tmdbid"))
    if tmdb.get("matched") is True and re.fullmatch(r"[1-9][0-9]{0,14}", tmdb_id):
        suffix = f" [tmdbid-{tmdb_id}]" + suffix

    raw_title = ctx.parsed.title if ctx.parsed else None
    title = " ".join(_UNSAFE_NAME.sub(" ", raw_title or "").split()).strip(". ")
    limit = _MAX_NAME_BYTES - len(suffix.encode("utf-8"))
    title = title.encode("utf-8", errors="ignore")[:limit].decode("utf-8", errors="ignore").rstrip(". ")
    return mkdir((title or "未识别作品") + suffix)
