"""通用文本与任务编辑检查。"""
from __future__ import annotations

import html
import re

from .contracts import PipelineContext


def plain(text: str) -> str:
    """去掉 HTML 标签（写日志用）。"""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def correctable(ctx: PipelineContext) -> bool:
    """能不能修正识别结果（与管理台一致）：排队、执行中与已完成的不行，转存结果还没核验的也不行。"""
    from .contracts import TaskState
    storage = ctx.meta.get("storage") or {}
    busy = ctx.state in (TaskState.RECEIVED, TaskState.PARSED, TaskState.QUEUED, TaskState.SAVING,
                         TaskState.STORED, TaskState.ORGANIZING, TaskState.DONE, TaskState.SKIPPED,
                         TaskState.REJECTED)
    return not busy and not (storage.get("manifest") and storage.get("phase") != "stored")
