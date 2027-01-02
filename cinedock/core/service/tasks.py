"""任务操作：批准、忽略、重试、重新识别、核验转存、修正识别结果。

人工裁决（批准、忽略、修正）在这里记成带标签的样本（``feedback`` 表），供解析示例、偏好决策、通过率统计与本地评测使用。
"""
from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any


from .. import messages, runtime, works
from ..contracts import NeedsManual, ParsedResource, PipelineContext, ShareUnavailable, StorageBusy, TaskState
from ..file_selection import validate_choices
from ..media import is_episodic
from ..validation import MEDIA_SCHEMA, validate_resource
from .base import _BUSY, ConflictError, NotFoundError, ServiceBase

log = logging.getLogger("cinedock.service")

class TaskOpsMixin(ServiceBase):
    """任务的人工操作；只改任务状态，115 操作由 Worker 执行。"""

    async def approve(self, task_id: str, *, save_dir_alias: str | None = None,
                      approval_round: int | None = None) -> None:
        ctx = self._require_context(task_id)
        if ctx.state != TaskState.PENDING_APPROVAL:
            raise ConflictError("任务不是待审批状态")
        current = ctx.ns("task").get("approval_round", 0)
        if (approval_round or 0) != current:
            raise ConflictError("审批已更新，请重新打开任务")
        if save_dir_alias:
            self._validate_alias(save_dir_alias, ctx)
            ctx.save_dir_alias = save_dir_alias
        ctx.ns("task")["approved_by_user"] = True
        ctx.state = TaskState.QUEUED
        ctx.log("管理端批准转存")
        self._update(ctx, expected=TaskState.PENDING_APPROVAL)
        self._record(ctx, "approve", {"save_dir_alias": save_dir_alias})

    def task_actions(self, ctx: PipelineContext) -> list[str]:
        """这条任务现在允许的人工操作（管理台按它显示按钮）；判断与各操作自己的检查一致。"""
        state, storage = ctx.state, ctx.meta.get("storage") or {}
        unknown_transfer = storage.get("phase") == "receiving" and bool(storage.get("manifest"))
        out: list[str] = []
        if state == TaskState.PENDING_APPROVAL:
            out += ["approve", "reject"]
        if state == TaskState.FAILED:
            out.append("retry")
        if state == TaskState.NEED_MANUAL:
            out.append("confirm_retain")
            if unknown_transfer:
                out += ["reconcile", *(["accept_partial"] if storage.get("partial") else []), "abandon"]
        if state in (TaskState.FAILED, TaskState.NEED_MANUAL) and not unknown_transfer and not storage.get("landed"):
            out.append("dismiss")
        if state not in _BUSY and not storage.get("manifest") and not storage.get("landed"):
            out.append("reparse")
        if messages.correctable(ctx):
            out.append("correct")
        if self._file_review_provider(ctx):
            out.append("select_files")
        return out

    def _file_review_provider(self, ctx: PipelineContext):
        storage = ctx.meta.get("storage") or {}
        if (ctx.state != TaskState.FAILED or not ctx.parsed or not ctx.parsed.has_link()
                or storage.get("manifest") or storage.get("landed")
                or (ctx.meta.get("task") or {}).get("retry_from") != TaskState.QUEUED.value):
            return None
        try:
            name = runtime.storage_name(ctx, self.pipeline.task_config(ctx))
            provider = self.pipeline.reg.get_provider("storage", name)
        except KeyError:
            return None
        return provider if hasattr(provider, "transfer_listing") and hasattr(provider, "review_files") else None

    async def review_files(self, task_id: str) -> dict:
        ctx = self._require_context(task_id)
        provider = self._file_review_provider(ctx)
        if not provider:
            raise ConflictError("只有尚未发出转存的失败任务可以人工选文件")
        try:
            with self.pipeline.scope(ctx):
                review = await provider.review_files(ctx)
                return {**review, "can_rename": callable(getattr(provider, "rename_landed", None))}
        except (NeedsManual, ShareUnavailable) as exc:
            raise ValueError(str(exc)) from exc

    def queue_file_selection(self, task_id: str, *, version: int, revision: str, files: list[dict]) -> None:
        ctx = self._require_context(task_id)
        provider = self._file_review_provider(ctx)
        if not provider:
            raise ConflictError("只有尚未发出转存的失败任务可以人工选文件")
        if ctx.version != version:
            raise ConflictError("任务已更新，请重新读取文件清单")
        validate_choices(files)
        if any(file.get("rename_to") is not None for file in files) and not callable(getattr(provider, "rename_landed", None)):
            raise ValueError("当前存储不支持转存后重命名")
        episodic = is_episodic(ctx.parsed, ctx.meta.get("tmdb"))
        if episodic and any(not file["pairs"] for file in files):
            raise ValueError("请为所有选中的剧集文件指定季集")
        if not episodic and (len(files) != 1 or files[0]["pairs"]):
            raise ValueError("电影只能选择一个正片，不应指定季集")
        ctx.meta["file_selection"] = {"revision": revision, "files": files}
        task = ctx.ns("task")
        task["generation"] = task.get("generation", 0) + 1
        task.pop("no_auto_retry", None)
        ctx.state = TaskState.QUEUED
        ctx.log(f"管理端确认了 {len(files)} 个文件，重新核对分享和库存后转存")
        self._update(ctx, expected=TaskState.FAILED, reset_retries=True)

    async def bulk(self, action: str, task_ids: list[str], *, save_dir_alias: str | None = None) -> list[dict[str, Any]]:
        """逐条批准 / 忽略 / 重试 / 重新识别，一条失败不影响其余。

        每条返回 ``{task_id, ok, state}``，失败时 ``{task_id, ok: False, error, stale}``：stale 表示任务不在可操作的
        状态（多半是期间已被处理）或已不存在。
        """
        unique_ids = list(dict.fromkeys(task_ids))
        operations = {
            "approve": lambda task_id: self.approve(task_id, save_dir_alias=save_dir_alias),
            "reject": self.reject,
            "retry": self.retry,
            "reparse": self.reparse,
        }
        if action not in operations:
            raise ValueError(f"批量操作只能是 {'、'.join(operations)}")
        results = []
        for task_id in unique_ids:
            try:
                await operations[action](task_id)
            except (ConflictError, NotFoundError) as exc:
                results.append({"task_id": task_id, "ok": False, "error": str(exc), "stale": True})
                continue
            except Exception as exc:  # noqa: BLE001 - 逐条报告，不中断其余任务
                if not isinstance(exc, ValueError):
                    log.exception("批量操作 %s %s 出错", action, task_id)
                results.append({"task_id": task_id, "ok": False, "error": str(exc) or type(exc).__name__,
                                "stale": False})
                continue
            ctx = self.store.get_task(task_id)
            results.append({"task_id": task_id, "ok": True, "state": ctx.state.value if ctx else None})
        return results

    async def reject(self, task_id: str) -> None:
        """忽略：待审批的资源不转存；失败或待人工的任务不再处理（见 dismiss）。"""
        ctx = self.store.get_task(task_id)
        if not ctx:
            raise NotFoundError("任务不存在")
        if ctx.state in (TaskState.FAILED, TaskState.NEED_MANUAL):
            self.dismiss(ctx)
            return
        if ctx.state != TaskState.PENDING_APPROVAL:
            raise ConflictError("任务不是待审批状态")
        if not self.store.set_state(task_id, TaskState.SKIPPED, expected=TaskState.PENDING_APPROVAL,
                                    version=ctx.version):
            raise ConflictError("任务已被其他操作修改，请刷新后重试")
        if not works.already_stored(self.pipeline.known_series(), ctx):
            self._record(ctx, "reject", {})

    def dismiss(self, ctx: PipelineContext) -> None:
        """失败或待人工的任务不再处理，转为已忽略（如分享已失效）。

        只限网盘里没有留下这次转存的任务：结果不明（receiving）的要先核验，文件已转存的保留记录。115 明确拒绝时阶段已退回 ready、暂存目录已清理，可以忽略。
        不记为反馈样本：这不代表你不想要这部资源。
        """
        storage = ctx.ns("storage")
        if storage.get("phase") == "receiving":
            raise ConflictError("转存结果还没核验，不能直接忽略；请先核验转存")
        if storage.get("landed"):
            raise ConflictError("文件已经转存，不能直接忽略")
        previous = ctx.state
        ctx.state = TaskState.SKIPPED
        ctx.log("管理端忽略了这条任务，不再处理")
        self._update(ctx, expected=previous)

    async def retry(self, task_id: str) -> None:
        ctx = self._require_context(task_id)
        if ctx.state != TaskState.FAILED:
            raise ConflictError("只有失败任务可以重试")
        retry_from = ctx.ns("task").get("retry_from", TaskState.QUEUED.value)
        try:
            next_state = TaskState(retry_from)
        except ValueError:
            next_state = TaskState.QUEUED
        if next_state not in (TaskState.RECEIVED, TaskState.QUEUED, TaskState.STORED):
            raise ConflictError("任务重试阶段无效，请核验检查点")
        if next_state == TaskState.QUEUED and ctx.ns("task").get("approved_by_user") and not ctx.ns("storage").get("manifest"):
            if not (ctx.meta.get("external_library") or {}):
                target = self.pipeline.target_preview(ctx)
                self._apply_movie_upgrade_basis(ctx, target_binding=self._effective_target_binding(ctx, target_preview=target))
        ctx.state = next_state
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        ctx.ns("task").pop("no_auto_retry", None)  # 人工已介入，之后的失败可再自动重试
        ctx.log("管理端请求重试")
        self._update(ctx, expected=TaskState.FAILED, reset_retries=True)

    async def reparse(self, task_id: str) -> None:
        ctx = self._require_context(task_id)
        self._require_editable(ctx)
        if ctx.ns("storage").get("manifest") or ctx.ns("storage").get("landed"):
            raise ConflictError("已有转存检查点，不能重新解析；请核验转存")
        previous = ctx.state
        ctx.ns("task")["generation"] = ctx.ns("task").get("generation", 0) + 1
        ctx.parsed = None
        ctx.decision = None
        ctx.result = None
        ctx.source_rule = self.pipeline.rule_for(ctx.raw.source)
        self.pipeline.stamp_config(ctx)
        ctx.meta.pop("parse", None)
        ctx.meta.pop("preference", None)
        ctx.meta.pop("external_library", None)
        ctx.meta.pop("share", None)  # 重新识别后不再沿用旧分享探测清单，避免关闭 share_probe 时误用旧 pairs 跳过新集
        ctx.meta.pop("file_selection", None)
        ctx.meta.pop("storage", None)  # 无远端写检查点，显式重新解析可重新选择 Provider。
        ctx.ns("task").pop("approved_by_user", None)
        ctx.meta["parse_request"] = {"bypass_cache": True}  # 人工要求重新解析，不复用缓存结果
        ctx.state = TaskState.RECEIVED
        ctx.ns("task")["retry_from"] = TaskState.RECEIVED.value
        ctx.log("由管理端请求重新解析")
        self._update(ctx, expected=previous, reset_retries=True)

    def _require_unknown_transfer(self, task_id: str) -> PipelineContext:
        ctx = self._require_context(task_id)
        storage = ctx.ns("storage")
        if ctx.state != TaskState.NEED_MANUAL or storage.get("phase") != "receiving" \
                or not storage.get("manifest"):
            raise ConflictError("只有转存结果未知且有清单的任务可以核验")
        return ctx

    def _retention_provider(self, ctx: PipelineContext):
        storage = ctx.ns("storage")
        if ctx.state != TaskState.NEED_MANUAL or storage.get("phase") != "receiving" \
                or not (storage.get("manifest") or {}).get("files"):
            raise ConflictError("只有待人工且已发出过转存、有清单的任务才能确认保留文件")
        name = runtime.storage_name(ctx, self.pipeline.task_config(ctx))
        provider = self.pipeline.reg.providers.get("storage", {}).get(name)
        if not (hasattr(provider, "preview_retention") and hasattr(provider, "retain_landed")):
            raise ConflictError("此存储不支持人工确认并保留")
        return provider

    async def preview_retention(self, task_id: str) -> dict:
        ctx = self._require_context(task_id)
        provider = self._retention_provider(ctx)
        try:
            with self.pipeline.scope(ctx):
                return {**await provider.preview_retention(ctx), "version": ctx.version}
        except (NeedsManual, FileNotFoundError) as exc:
            raise ConflictError(str(exc)) from exc
        except StorageBusy:
            raise
        except Exception as exc:
            raise ConflictError("无法读取任务目录，请检查网盘连接后重试") from exc

    def queue_retention(self, task_id: str, *, version: int, revision: str) -> None:
        ctx = self._require_context(task_id)
        self._retention_provider(ctx)
        if ctx.version != version:
            raise ConflictError("任务已更新，请重新查看已落盘的文件后确认")
        storage = ctx.ns("storage")
        for key in ("abandon", "accept_partial", "auto_recheck_run"):
            storage.pop(key, None)
        storage["retain_revision"] = revision
        ctx.state = TaskState.QUEUED
        ctx.log("管理端确认保留已落盘文件，等待只读复核")
        self._update(ctx, expected=TaskState.NEED_MANUAL)

    async def accept_partial_transfer(self, task_id: str) -> None:
        """转存只到了一部分：只记录已核验的文件，没到的不补转存、不记为已入库（以后可再转存）。"""
        ctx = self._require_unknown_transfer(task_id)
        storage = ctx.ns("storage")
        if not storage.get("partial"):
            raise ConflictError("核验时暂存目录里没有能对上清单的部分文件，不能按已到的文件继续")
        storage.pop("abandon", None)
        storage.pop("retain_revision", None)
        storage["accept_partial"] = True
        ctx.state = TaskState.QUEUED
        ctx.log("管理端选择按已到的文件继续，核验后按原选择处理，不补转存没到的文件")
        self._update(ctx, expected=TaskState.NEED_MANUAL)

    async def abandon_transfer(self, task_id: str) -> None:
        """放弃这次转存：删除暂存目录（进 115 回收站）后忽略任务。由 Worker 执行并读回确认。"""
        ctx = self._require_unknown_transfer(task_id)
        storage = ctx.ns("storage")
        storage.pop("accept_partial", None)
        storage.pop("retain_revision", None)
        storage["abandon"] = True
        ctx.state = TaskState.QUEUED
        ctx.log("管理端选择放弃这次转存，删除暂存目录后忽略")
        self._update(ctx, expected=TaskState.NEED_MANUAL)

    async def reconcile_transfer(self, task_id: str) -> None:
        ctx = self._require_unknown_transfer(task_id)
        storage = ctx.ns("storage")
        storage.pop("accept_partial", None)
        storage.pop("abandon", None)
        storage.pop("retain_revision", None)
        ctx.state = TaskState.QUEUED
        ctx.log("管理端请求只读核验转存，不重发转存请求")
        self._update(ctx, expected=TaskState.NEED_MANUAL)

    def patch_parsed(self, task_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        ctx = self._require_context(task_id)
        self._require_editable(ctx)
        storage = ctx.ns("storage")
        if storage.get("manifest") and storage.get("phase") != "stored":
            raise ConflictError("转存结果未核验，不能修改解析结果")
        if "ed2k" in patch:
            raise ValueError("电驴链接按消息原文识别，不能修改")
        validate_resource(patch)
        if storage.get("landed") and set(patch) & {"share_code", "receive_code", "links"}:
            raise ConflictError("已转存任务不能修改分享标识")
        before = asdict(ctx.parsed or ParsedResource())
        values = dict(before)
        values.update(patch)
        ctx.parsed = ParsedResource(**validate_resource(values))
        if patch.get("is_ad"):
            ctx.ns("parse")["ad_by_user"] = True  # 随后重新匹配 TMDB 时不撤销人工判断；重新解析时随 parse 一起清掉
        if any(before.get(key) != getattr(ctx.parsed, key) for key in ("title", "year", "media_type")):
            # 片名或类型改了，原来的 TMDB 匹配（含 tmdbid、海报）不再可信；待审批任务随后按新片名重新匹配
            ctx.meta.pop("tmdb", None)
            for key in ("tmdbid", "poster_path", "backdrop_path", "rating", "languages", "cast", "original_title",
                        "overview"):
                ctx.parsed.raw_fields.pop(key, None)
        share_changed = any(before.get(key) != getattr(ctx.parsed, key) for key in ("share_code", "receive_code", "links"))
        identity_changed = any(before.get(key) != getattr(ctx.parsed, key) for key in ("title", "year", "media_type"))
        qual_or_ep_changed = any(before.get(key) != getattr(ctx.parsed, key) for key in ("resolution", "season", "episodes"))
        if share_changed or identity_changed or qual_or_ep_changed:
            ctx.meta.pop("file_selection", None)
            ctx.meta.pop("external_library", None)
            task_ns = ctx.ns("task")
            cur_round = int(task_ns.get("approval_round") or 0)
            if ctx.state == TaskState.PENDING_APPROVAL and (share_changed or cur_round > 0):
                # 授权对象（分享链接）变更或已进入二次确认轮次后再改识别信息：作废旧轮次卡片/动作
                task_ns["approval_round"] = cur_round + 1
                task_ns["generation"] = int(task_ns.get("generation") or 0) + 1
            if not storage.get("landed") and (share_changed or identity_changed):
                task_ns.pop("approved_by_user", None)
        if share_changed:
            ctx.meta.pop("share", None)
        ctx.log("管理端修正了解析结果")
        self._update(ctx, expected=ctx.state)
        after = asdict(ctx.parsed)
        changes = {key: [before[key], after[key]] for key in MEDIA_SCHEMA["properties"]
                   if key in after and before.get(key) != after[key]}
        if changes:
            # result 是修正后的完整识别结果，作为同来源后续解析的示例与本地评测的标准答案。
            self._record(ctx, "correct", {"changes": changes, "result": {
                key: after[key] for key in MEDIA_SCHEMA["properties"] if key in after}})
        return self.get_task(task_id)

    async def correct_parsed(self, task_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """修正识别结果，待审批任务随后按修正后的片名重新核对 TMDB 并重算置信度（不调用 LLM）。"""
        self.patch_parsed(task_id, patch)
        await self.pipeline.refresh_task(task_id)
        return self.get_task(task_id)
