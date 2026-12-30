"""运行时共享上下文。

Hook / EventListener 的 ``run(ctx)`` 签名里只有单条任务的 ctx，拿不到全局配置。
Pipeline 用 ContextVar 注入当前任务的配置和内核服务，协程和 to_thread 互相隔离；
作用域之外读到的是进程配置（``set_process_config``）。

扩展通过 ``services()`` 使用内核能力，而不是直接持有 Store：

- ``notify(text)``：给所有通知渠道发一条系统通知（经 Outbox 持久化投递）；
- ``state(name)``：按扩展名称隔离的持久化 KV；
- ``storage(name)`` / ``storage_for(ctx)``：存储 Provider（如读取分享、整理用的网盘接口，见 contracts.StorageProvider）；
- ``health_status()`` / ``heartbeat(component, ...)``：读组件状态、回报自己的状态（如存储凭证）；
- ``query(capability, ...)``：调用其他扩展声明的能力（``provides``），没有扩展提供或已关闭时返回 None；
- 只读数据包括转存历史、Jellyfin 库存与识别修正记录。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any


log = logging.getLogger("cinedock.runtime")

# 进程当前的有效配置（Pipeline 设置）：不在任务作用域里的调用（如 Web 发起的 TMDB 查询）读系统配置用
_PROCESS: dict[str, Any] = {}
_SCOPED: ContextVar[dict[str, Any] | None] = ContextVar("cinedock_config", default=None)
_SERVICES: ContextVar["Services | None"] = ContextVar("cinedock_services", default=None)


class PluginState:
    """单个扩展的持久化状态；值必须可 JSON 序列化。"""

    def __init__(self, store, plugin: str) -> None:
        self._store, self._plugin = store, plugin

    def get(self, key: str, default: Any = None) -> Any:
        return self._store.state_get(self._plugin, key, default)

    def set(self, key: str, value: Any) -> None:
        self._store.state_set(self._plugin, key, value)

    def set_many(self, values: dict[str, Any]) -> None:
        self._store.state_set_many(self._plugin, values)

    def delete(self, key: str) -> None:
        self._store.state_delete(self._plugin, key)

    def items(self) -> dict[str, Any]:
        return self._store.state_items(self._plugin)


class Services:
    """内核暴露给扩展的能力集。``store`` 只供内核模块使用，扩展用下面的方法。"""

    def __init__(self, store, notify_targets, registry=None, *, require_inventory: bool = False) -> None:
        self.require_inventory = require_inventory
        self.store = store
        self._targets = notify_targets
        self._registry = registry
        self._ingest = None

    def data_dir(self) -> Path | None:
        """当前 Store 所在的数据目录（内存库返回 None，供扩展把大索引文件写在数据目录下）。"""
        db_path = getattr(self.store, "db_path", None)
        if not db_path or db_path == ":memory:":
            return None
        return Path(db_path).resolve().parent

    def notify(self, text: str, *, key: str = "plugin", html: bool = False, buttons: list | None = None) -> None:
        targets = self._targets()
        if targets:
            self.store.stage_notice(key, text, targets, html=html, buttons=buttons)

    def state(self, plugin: str) -> PluginState:
        return PluginState(self.store, plugin)

    def storage(self, name: str):
        """名为 name 的存储 Provider；没有注册时抛 KeyError。"""
        if self._registry is None:
            raise KeyError(f"未找到 provider storage/{name}")
        return self._registry.get_provider("storage", name)

    def storage_for(self, ctx):
        """这个任务使用的存储 Provider（见 ``storage_name``）；没有注册时抛 KeyError。"""
        return self.storage(storage_name(ctx))

    def source(self, name: str | None = None):
        """消息源 Provider；扩展通过它读取来源的历史消息。"""
        if self._registry is None:
            raise KeyError("未找到消息源 Provider")
        provider = name or str(get_config().get("providers", {}).get("source") or "")
        return self._registry.get_provider("source", provider)

    def bind_ingest(self, callback) -> None:
        """绑定内核的统一消息接收入口，供需要补拉消息的扩展使用。"""
        self._ingest = callback

    async def accept_raw(self, raw) -> Any:
        """把补拉的原始消息送进与实时监听相同的接收、识别和转存链路。"""
        if self._ingest is None:
            raise RuntimeError("消息接收入口尚未绑定")
        return await self._ingest(raw)

    def health_status(self) -> dict[str, Any]:
        """各组件最近的心跳与调用结果（只读），如存储 Provider 的路由回报凭证状态时使用。"""
        return self.store.health_status()

    def heartbeat(self, component: str, **payload: Any) -> None:
        """写入组件心跳（管理台检片台的「运行状态与连接」读取）；内容不变时最多 10 秒写一次库。"""
        self.store.heartbeat(component, **payload)

    def query(self, capability: str, *args: Any, **kwargs: Any) -> Any:
        """调用某个已启用的扩展声明的能力（``provides = {能力名: 方法名}``）；没有扩展提供时返回 None。"""
        method = self._registry.capability(capability, get_config()) if self._registry is not None else None
        return method(*args, **kwargs) if method else None

    def query_all(self, capability: str, *args: Any, **kwargs: Any) -> list[Any]:
        """调用所有已启用的扩展声明的同一能力（单个扩展失败会被隔离并记日志）。"""
        if self._registry is None:
            return []
        results: list[Any] = []
        for method in self._registry.capabilities(capability, get_config()):
            try:
                value = method(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 外部扩展失败隔离
                log.warning("调用扩展能力 %s 失败（已隔离）：%s", capability, exc)
                continue
            if value is not None:
                results.append(value)
        return results

    def external_libraries(self) -> list[dict[str, Any]]:
        """所有已启用的外部影视库插件返回的只读库存快照。"""
        if self.store is None:
            return []
        return [snap for snap in self.query_all("external_library") if isinstance(snap, dict)]

    def external_library_view(self) -> dict[str, Any]:
        """单次原子读取全部已启用外部影视库快照，同时产出电影、剧集与可用性判定，杜绝跨代次拼装。"""
        snaps = self.external_libraries()
        # 插件缺失或异常被隔离时，不能把查不到快照当作空库。
        if self.require_inventory and not any(
            snap.get("plugin") == "jellyfin" and snap.get("complete") for snap in snaps
        ):
            return {"snaps": snaps, "movies": [], "series": [], "movie_unavailable": True, "episode_unavailable": True}
        unavailable = any(snap.get("unavailable") for snap in snaps)
        return {
            "snaps": snaps,
            "movies": [item for snap in snaps for item in snap.get("movies", [])],
            "series": [item for snap in snaps for item in snap.get("series", [])],
            "movie_unavailable": unavailable,
            "episode_unavailable": unavailable,
        }

    def active_task_configs(self) -> list[dict[str, Any]]:
        """所有尚未终结的任务引用的配置快照，供外部库 GC 保留对应索引代次。"""
        if self.store is None or not hasattr(self.store, "active_task_configs"):
            return []
        return self.store.active_task_configs()

    def active_config_seq(self) -> int:
        """当前存储中最新权威配置的递增序号（供跨进程异步请求防过时回调误取消）。"""
        if self.store is None or not hasattr(self.store, "active_config_state"):
            return 0
        state = self.store.active_config_state()
        return int(state.get("seq") or 0) if isinstance(state, dict) else 0

    def known_series(self, *, _snaps: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """按作品和季查询时，works.episodes 会合并所有匹配行的集数。"""
        if self.store is None:
            return []
        snaps = self.external_libraries() if _snaps is None else _snaps
        return [*self.store.stored_series(), *(item for snap in snaps if snap.get("complete")
                                              for item in snap.get("series", []))]

    def pending_episodes(self) -> set[tuple[int, int, int]]:
        return self.store.pending_episodes()

    def save_task(self, ctx) -> None:
        """持久化任务快照（供有中途检查点需求的 Hook 使用，避免直接访问内部 store）。"""
        self.store.save_task(ctx)

    def save_dir_paths(self) -> dict[str, dict[str, Any]]:
        """各保存目录别名在网盘中的路径缓存（Worker 定期更新）。"""
        return self.store.state_get("kernel", "save_dir_paths", {}) or {}

    def task(self, task_id: str):
        return self.store.get_task(task_id)

    def task_record(self, task_id: str) -> dict[str, Any] | None:
        return self.store.get_task_record(task_id)

    def recent_feedback(self, *, source: str | None, kinds: tuple[str, ...], limit: int,
                        exclude_task: str | None = None) -> list[dict[str, Any]]:
        return self.store.recent_feedback(source=source, kinds=kinds, limit=limit, exclude_task=exclude_task)


@contextmanager
def scope(cfg: dict[str, Any], services: Services | None = None):
    """配置属于当前协程/应用；to_thread 也会继承它。"""
    token = _SCOPED.set(cfg)
    service_token = _SERVICES.set(services) if services is not None else None
    try:
        yield
    finally:
        if service_token is not None:
            _SERVICES.reset(service_token)
        _SCOPED.reset(token)


def services() -> Services:
    current = _SERVICES.get()
    if current is None:
        raise RuntimeError("当前不在 Pipeline 作用域内，无法使用内核服务")
    return current


def observe(component: str, status: str, error: str = "") -> None:
    """记录一次真实调用的结果（如 LLM、TMDB），管理台「运行状态与连接」显示最近一次结果。

    这类观察只在实际调用时产生，不会因为一段时间没有调用而过期；不在管线作用域内时忽略。
    """
    current = _SERVICES.get()
    if current is not None:
        current.store.heartbeat(component, status=status, error=error, event_driven=True)


def storage_name(ctx, cfg: dict[str, Any] | None = None) -> str:
    """任务使用的存储 Provider 名：已绑定的（转存检查点里记下的）优先，其次来源规则，最后默认存储。

    cfg 省略时用当前作用域的配置。内核、Worker 与扩展都按这一条规则取，不各自写默认值。
    """
    bound = (ctx.meta.get("storage") or {}).get("provider") if ctx is not None else None
    if bound:
        return str(bound)
    rule = ctx.source_rule.get("storage") if ctx is not None else None
    if rule:
        return str(rule)
    return str(((get_config() if cfg is None else cfg).get("defaults") or {}).get("storage") or "")


def set_process_config(cfg: dict[str, Any]) -> None:
    global _PROCESS
    _PROCESS = cfg or {}


def get_config() -> dict[str, Any]:
    scoped = _SCOPED.get()
    if scoped is not None:
        return scoped
    return _PROCESS


def plugin_config(name: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """插件自己的设置 ``plugins.<name>``（不含 enabled）；cfg 省略时用当前作用域的配置。"""
    section = ((get_config() if cfg is None else cfg).get("plugins") or {}).get(name) or {}
    return {key: value for key, value in section.items() if key != "enabled"} if isinstance(section, dict) else {}


def get(path: str, default: Any = None) -> Any:
    """点路径取配置，如 get('plugins.jellyfin.enabled')。"""
    cur: Any = get_config()
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur
