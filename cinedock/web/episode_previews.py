"""管理只查缺集的后台任务，不依赖浏览器连接或 Worker。"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from uuid import uuid4

from ..core import filelock

log = logging.getLogger("cinedock.web.episode_previews")
INTERRUPTED = "缺集查询因服务停止而中断，进度未推进，请重试"


class EpisodePreviews:
    def __init__(self, service) -> None:
        self._service = service
        self._state = service.pipeline.services.state("episode_tracker")
        self._runner = str(Path(service.store.db_path).resolve()) + ".episode-preview"
        self._admission = self._runner + ".admission"
        self._task: asyncio.Task | None = None

    def _recover(self, job):
        """持有准入锁时检查运行锁。进程退出会释放运行锁，不用按耗时猜测是否中断。"""
        if job and job["status"] == "running":
            with filelock.exclusive(self._runner, blocking=False) as idle:
                if idle:
                    # 任务可能在我们拿到运行锁前刚完成，不能覆盖已落库的结果。
                    job = self._state.get("preview_job")
                    if job["status"] == "running":
                        job.update(status="failed", error=INTERRUPTED)
                        self._state.set("preview_job", job)
        return job

    def snapshot(self):
        job = self._state.get("preview_job")
        if job and job["status"] == "running":
            with filelock.exclusive(self._admission):
                job = self._recover(self._state.get("preview_job"))
        return job

    def submit(self, *, restart: bool, after: str | None):
        # 准入锁只保护领取与状态发布，不会让重复 POST 等待 TMDB。
        with filelock.exclusive(self._admission):
            job = self._recover(self._state.get("preview_job"))
            if job and (job["status"] == "running" or (after is not None and after != job["id"])):
                # 多标签页基于相同状态提交时，哪怕上一请求刚查完，也认领同一批。
                return self._ack(job)
            lock = filelock.hold(self._runner)
            if lock is None:
                return self._ack(job)  # 刚完成落库，运行锁正在释放
            try:
                job = {"result": None, "result_id": None, **(job or {}),
                       "id": uuid4().hex, "status": "running", "error": None}
                self._state.set("preview_job", job)
                self._task = asyncio.create_task(self._run(job, restart, lock), name="episode-preview")
                # 即使任务在协程开始前就被取消，也释放锁。
                self._task.add_done_callback(lambda task: self._finished(task, lock))
            except BaseException:
                lock.close()
                raise
            return self._ack(job)

    @staticmethod
    def _ack(job):
        return {key: job[key] for key in ("id", "status", "error")}

    @staticmethod
    def _finished(task, lock) -> None:
        lock.close()
        if not task.cancelled() and (exc := task.exception()):
            log.error("保存缺集预览任务失败", exc_info=exc)

    async def _run(self, job, restart, lock) -> None:
        from ..plugins.episode_tracker import inspect_preview

        with lock:
            try:
                cfg = self._service.get_config()
                with self._service.pipeline.scope(cfg):
                    report, progress = await inspect_preview(self._state.get("preview_cursor"), restart=restart)
            except ValueError as exc:
                job.update(status="failed", error=str(exc))
            except Exception:
                log.exception("缺集预览查询失败")
                job.update(status="failed", error="缺集查询失败，详情见运行日志，可重试")
            else:
                failed = bool(report["errors"] and not report["shows"])
                job.update(status="failed" if failed else "succeeded",
                           error="整批查询失败，进度未推进，请重试" if failed else None,
                           result=report, result_id=job["id"])
                self._state.set_many({"preview_job": job, "preview_cursor": progress})
                return
            self._state.set("preview_job", job)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
