"""检片台：运行概况、连接状态、任务列表与任务详情。"""
from __future__ import annotations

import time
import logging
from typing import Any


from ... import __version__
from .. import runtime, secret_store
from ..contracts import PipelineContext, TaskState
from ..media import multi_season
from .base import NotFoundError, ServiceBase

log = logging.getLogger("cinedock.service")


class OverviewMixin(ServiceBase):
    """运行概况与任务查询。"""

    def dashboard(self) -> dict[str, Any]:
        counts = self.store.counts_by_state()
        pending = counts.get(TaskState.PENDING_APPROVAL.value, 0) + counts.get(
            TaskState.NEED_MANUAL.value, 0
        )
        active = sum(counts.get(state.value, 0) for state in (
            TaskState.RECEIVED, TaskState.PARSED, TaskState.QUEUED,
            TaskState.SAVING, TaskState.STORED, TaskState.ORGANIZING,
        ))
        connections = self.connection_status()
        storage_key = self._default_storage_name()
        storage_conn = connections.get(storage_key) or {}
        live_ready = connections["telegram"]["configured"] and bool(storage_conn.get("configured"))
        health = self.store.health_status()
        worker = health.get("worker", {})
        source = health.get("source", {})
        live_running = (worker.get("status") == "running" and not worker.get("stale", True)
                        and source.get("status") == "connected" and not source.get("stale", True))
        self.pipeline.reload_config()
        return {
            "counts": counts,
            "pending": pending,
            "active": active,
            "failed": counts.get(TaskState.FAILED.value, 0),
            "done": counts.get(TaskState.DONE.value, 0),
            "connections": connections,
            "runtime": health,
            "alerts": self.store.active_alerts(),
            "recent": self._recent(),
            "deliveries": self.store.delivery_counts(),
            "config_revision": self.pipeline.revision,
            "mode": "live" if live_running else ("not_running" if live_ready else "not_configured"),
            "version": __version__,
            "backdrop": self.store.latest_backdrop(),  # 管理台背景：最近入库作品的剧照
        }

    def _recent(self) -> dict[str, int]:
        return self.store.recent_counts(time.time() - 86400)

    def _default_storage_name(self) -> str:
        return runtime.storage_name(None, self.pipeline.cfg)

    def _storage_connection(self, health: dict[str, Any]) -> tuple[str, dict[str, Any], str | None]:
        """返回默认存储的连接摘要：(connections 键, 基础字典, runtime_health 观察键)。"""
        name = self._default_storage_name()
        storage = self.pipeline.reg.providers.get("storage", {}).get(name)
        if storage is not None and hasattr(storage, "connection_info"):
            info = dict(storage.connection_info(health))
            observed = info.pop("health_key", None)
            return name, info, observed
        ready = bool(getattr(storage, "ready", lambda: True)()) if storage is not None else False
        label = getattr(storage, "display_name", None) or name
        return name, {"configured": ready, "label": str(label)}, f"{name}_auth"

    def connection_status(self) -> dict[str, dict[str, Any]]:
        health = self.store.health_status()
        storage_key, storage_entry, storage_health_key = self._storage_connection(health)
        connections: dict[str, dict[str, Any]] = {
            "telegram": {
                "configured": bool(secret_store.get("telegram_api_id") and secret_store.get("telegram_api_hash")),
                "label": "Telegram 监听",
            },
            storage_key: storage_entry,
            "llm": {
                "configured": bool(secret_store.get("llm_api_key")),
                "label": "AI 解析",
            },
            "tmdb": {
                "configured": bool(secret_store.get("tmdb_api_key")),
                "label": "TMDB 元数据",
            },
        }
        observed_as = {"telegram": "source"}
        if storage_health_key:
            observed_as[storage_key] = storage_health_key
        for key, conn in connections.items():
            if "status" in conn:
                continue
            conn["status"] = "unverified" if conn["configured"] else "not_configured"
            observation = health.get(observed_as.get(key, key))
            if observation and observation.get("status") != "unknown":
                # 是否过期按组件的心跳方式判断（定时探活、只在调用时记录等），见 store.health_status
                conn["status"] = "stale" if observation["stale"] else observation.get("status", "unverified")
                conn["observed_at"] = observation["updated_at"]
                if observation.get("error"):
                    conn["error"] = observation["error"]
        return connections

    def list_tasks(self, **filters: Any) -> list[dict[str, Any]]:
        """state 可以是逗号分隔的多个状态，如 "received,queued,saving"。"""
        state_value = filters.pop("state", None)
        states = [TaskState(item.strip()) for item in str(state_value).split(",") if item.strip()] \
            if state_value else None
        items = self.store.list_tasks(states=states, **filters)
        for item in items:
            # 跨多季的合集附带（季, 集），界面显示「S01–S03 · 30 集」；单季为 None，界面沿用季与集
            item["episode_pairs"] = multi_season(item["episode_pairs"])
        return items

    def _auto_target(self, ctx: PipelineContext | None, *, paths: dict[str, str] | None = None) -> dict[str, str | None]:
        """待审批任务不改目录时的去向：auto_dir 是「别名/分类」，auto_path 是网盘真实路径（未知时为 None）。"""
        if not ctx:
            return {"auto_dir": None, "auto_path": None}
        label = self.pipeline.target_preview(ctx)
        path = self.pipeline.display_target(label, paths=paths)
        return {"auto_dir": label, "auto_path": path if path != label else None}

    def get_task(self, task_id: str) -> dict[str, Any]:
        record = self.store.get_task_record(task_id)
        if not record:
            raise NotFoundError("任务不存在")
        storage = record["context"]["meta"].get("storage", {})
        cid = (storage.get("manifest") or {}).get("staging_cid")
        if cid and storage.get("provider") == "p115" and storage.get("phase") != "abandoned":
            # 115 的目录编号可能超过 JavaScript 的安全整数范围。
            record["task_dir_cid"] = str(cid)
        ctx = self.store.get_task(task_id)
        record["actions"] = self.task_actions(ctx)
        record.update(self._auto_target(ctx if record["state"] == TaskState.PENDING_APPROVAL.value else None))
        return record
