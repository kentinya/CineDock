"""管理台的近期任务概况。"""
from __future__ import annotations


from ..contracts import TaskState
from .base import _locked
from .tasks import TaskRepository


class ReportRepository(TaskRepository):
    """汇总查询。"""

    @_locked
    def latest_backdrop(self) -> str | None:
        """最近入库、带 TMDB 剧照的作品的剧照路径（管理台的毛玻璃背景）；没有时为 None。"""
        row = self._conn.execute(
            "SELECT json_extract(snapshot,'$.parsed.raw_fields.backdrop_path') AS b FROM tasks "
            "WHERE state=? AND json_extract(snapshot,'$.parsed.raw_fields.backdrop_path') IS NOT NULL "
            "ORDER BY updated_at DESC LIMIT 1", (TaskState.DONE.value,)).fetchone()
        return row["b"] if row else None


    @_locked
    def recent_counts(self, since: float) -> dict[str, int]:
        """检片台过去 N 小时新收与入库条数：只做带索引的 COUNT(*)，不反序列化任务快照。"""
        received = self._conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE created_at>=?", (since,)).fetchone()[0]
        done = self._conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE state=? AND updated_at>=?",
            (TaskState.DONE.value, since)).fetchone()[0]
        return {"received_24h": int(received), "done_24h": int(done)}
