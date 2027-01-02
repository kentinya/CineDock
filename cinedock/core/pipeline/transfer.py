"""阶段 3：转存、恢复核验、部分接收、放弃清理。"""
from __future__ import annotations

import logging
import time

from .. import runtime, tracking, works
from ..contracts import (
    AlreadyStored,
    NeedsManual,
    PipelineContext,
    ShareUnavailable,
    StorageBusy,
    TaskState,
    TransferRejected,
    TransferUncertain,
)
from ..media import (
    file_episode_pairs,
    is_episodic,
    manifest_episode_pairs,
    pairs_label,
    summarize_pairs,
)
from .hooks import _DeliveryMixin

log = logging.getLogger("cinedock.pipeline")


class _TransferMixin(_DeliveryMixin):
    """转存检查点、只读核验、去重占位。"""

    def _resolve_directory(self, ctx: PipelineContext, storage=None, provider_name: str | None = None) -> None:
        alias = ctx.save_dir_alias or ctx.source_rule.get("save_to") or self.cfg["defaults"]["save_to"]
        if alias not in self.save_dirs:
            raise ValueError(f"目标目录别名不存在：{alias}")
        cid = str(self.save_dirs[alias])  # 配置校验已保证非空、不含冒号与控制字符
        if storage is None:
            storage = self.reg.providers.get("storage", {}).get(provider_name or runtime.storage_name(ctx, self.task_config(ctx)))
        if storage is not None and hasattr(storage, "validate_dir_id"):
            try:
                cid = storage.validate_dir_id(cid)
            except ValueError as exc:
                raise ValueError(f"目标目录 CID 无效：{alias}") from exc
        ctx.save_dir_alias, ctx.save_dir_cid = alias, cid

    def _complete_transfer(self, ctx: PipelineContext) -> None:
        ctx.state = TaskState.DONE
        ctx.result["verified"] = True
        if ctx.result.get("manual_retained"):
            ctx.log(f"人工确认并保留 {len(ctx.result['landed'])} 个已落盘文件，未重新转存、改名或删除")
        else:
            ctx.log("115 转存及指定的重命名已核验" if ctx.result.get("rename_verified")
                    else "115 转存已核验，保留原文件名和任务目录")
        self.store.finish_transfer(ctx, overwrite=bool(ctx.ns("storage").get("pending_dedup_commit")))

    async def _finish_stored(self, ctx: PipelineContext, storage=None) -> None:
        ns = ctx.ns("storage")
        if ns.get("rename_pending"):
            if storage is None:
                storage = self.reg.get_provider("storage", ns["provider"])
            try:
                with self.scope(ctx):
                    landed = await storage.rename_landed(ctx)
            except StorageBusy:
                raise
            except Exception as exc:
                await self._fail(ctx, f"文件已转存，重命名未完成（不会重新转存）：{exc}",
                                 retry_from=TaskState.STORED, auto_retry=not isinstance(exc, NeedsManual))
                return
            ctx.result.update(landed=landed, saved_files=[file["name"] for file in landed], rename_verified=True)
            ns["landed"] = landed
            ns.pop("rename_pending", None)
        self._complete_transfer(ctx)

    async def execute_save(self, ctx: PipelineContext) -> None:
        """新任务先核验；恢复已核验的任务只继续改名（如有）和补记回执。"""
        if ctx.state in (TaskState.STORED, TaskState.ORGANIZING):
            await self._finish_stored(ctx)
            return
        if ctx.state != TaskState.QUEUED:
            return
        ns = ctx.ns("storage")
        if ns.get("phase") == "stored":
            await self._finish_stored(ctx)
            return

        provider_name = runtime.storage_name(ctx, self.task_config(ctx))
        storage = self.reg.get_provider("storage", provider_name)
        ns["provider"] = provider_name
        if (revision := ns.get("retain_revision")) is not None:
            # 人工确认绝不能落到新转存、放弃删除或重命名的分支。
            await self._retain_transfer(ctx, storage, provider_name, revision)
            return
        if ns.get("abandon") and ns.get("phase") == "receiving":
            await self._abandon(ctx, storage)
            return
        step = self._resume_transfer if ns.get("manifest") else self._prepare_transfer
        if not await step(ctx, storage, provider_name):
            return
        receipt = await self._send_or_verify(ctx, storage)
        if receipt is None:
            return

        ctx.result = receipt
        ns["landed"] = receipt["landed"]
        ns["phase"] = "stored"
        ns["pending_dedup_commit"] = True
        if any(file.get("rename_to") for file in ns["manifest"].get("files", ())):
            ctx.state = TaskState.STORED
            ns["rename_pending"] = True
            self.store.save_task(ctx)  # 持久化已核验的落地 ID；改名中断后不再转存
        await self._finish_stored(ctx, storage)

    async def _retain_transfer(self, ctx: PipelineContext, storage, provider_name: str, revision: str) -> None:
        ns = ctx.ns("storage")
        try:
            if ns.get("phase") != "receiving" or not ns.get("manifest") or not hasattr(storage, "retain_landed"):
                raise TransferUncertain("当前任务没有可人工确认的转存清单")
            if not await self._resume_transfer(ctx, storage, provider_name):
                return
            with self.scope(ctx):
                receipt = await storage.retain_landed(ctx, revision)
            if receipt.get("storage_verified") is not True or not receipt.get("landed"):
                raise TransferUncertain("没有可确认的已落盘文件")
        except StorageBusy:
            raise  # 保留人工操作，冷却后仍只读复核
        except Exception as exc:
            ns.pop("retain_revision", None)
            ctx.state = TaskState.NEED_MANUAL
            ctx.log(f"人工确认未完成：{exc}")
            self.store.save_task(ctx, error=f"人工确认未完成：{exc}")
            return

        self._accept_partial(ctx, receipt)  # 只登记实际存在的文件，没到的集数不能参与去重
        for key in ("retain_revision", "auto_recheck", "auto_recheck_run", "abandon", "rename_pending"):
            ns.pop(key, None)
        ctx.result = receipt
        ns.update(landed=receipt["landed"], phase="stored", pending_dedup_commit=True)
        self._complete_transfer(ctx)

    async def _prepare_transfer(self, ctx: PipelineContext, storage, provider_name: str) -> bool:
        """第一次执行：占位、去重，列出分享并把清单落库。返回 False 表示这次不发送（任务已落库）。"""
        ns = ctx.ns("storage")
        if not tracking.restrict_episodes(ctx):
            ctx.state = TaskState.SKIPPED
            self.store.save_task(ctx)
            return False
        if self.services.require_inventory and not (ctx.parsed and (ctx.parsed.share_code or ctx.parsed.ed2k)):
            ctx.state = TaskState.SKIPPED
            ctx.log("仅接受 115 分享或 ed2k 离线下载")
            self.store.save_task(ctx)
            return False
        self._resolve_directory(ctx, storage=storage, provider_name=provider_name)
        # 没有任何可转存链接时不能构造 "...:None" 资源键去占位（正常决策层已拦截无链接消息；
        # 这里兜底人工修正把链接清空的边界）：确定性失败、不自动重试，交回人工修正。
        code = ctx.parsed.link_code() if ctx.parsed else None
        if not code:
            await self._fail(ctx, "缺少可转存的分享或电驴链接，请修正识别结果",
                             retry_from=TaskState.QUEUED, auto_retry=False)
            return False
        ctx.state = TaskState.SAVING
        ns["phase"] = "preparing"
        # 资源键：分享码、电驴哈希摘要或第三方存储 Provider 链接键（见 ParsedResource.link_code）
        key = f"{storage.name}:{ctx.save_dir_cid}:{code}"
        ns.pop("movie_key", None)
        if self._is_movie(ctx):
            tmdb = works.of(ctx.parsed, ctx.meta.get("tmdb")).get("tmdb")
            if tmdb and tmdb.startswith("movie:"):
                ns["movie_key"] = f"{provider_name}:{ctx.save_dir_cid}:{tmdb}"
        # 先按消息提示的集数占位，尽早串行化同一集的不同分享；清单确定后再按实际集数占位。
        if not self.store.claim_resource(ctx, key, content_keys=self._content_keys(storage.name, ctx)):
            ctx.state = TaskState.QUEUED
            self.store.save_task(ctx)  # 移到轮询末尾，避免等待资源的任务阻塞新任务
            return False
        # 剧集分享链接常在追更中原地增加新集：剧集按集去重，其他按分享去重。
        if not self._episodic(ctx) and self.store.saved_share(
                ctx.parsed.link_code(), ctx.save_dir_cid, provider_name):
            ctx.state = TaskState.SKIPPED
            ctx.log("执行前去重命中，分享已转存到该目录")
            self.store.save_task(ctx)
            return False
        view = self.external_library_view(ctx)
        reason = self._skip_reason(ctx, view)
        if reason or view["movie_unavailable"] or view["episode_unavailable"]:
            self._stop_transfer(ctx, reason)
            return False
        # work 是作品身份（TMDB ID、规范片名与年份）：同名的不同作品不会互相当成已入库
        ns["identity"] = {
            "provider": provider_name,
            "cid": ctx.save_dir_cid, "share_code": ctx.parsed.link_code(),
            "title": ctx.parsed.title, "season": ctx.parsed.season,
            "episodes": list(ctx.parsed.episodes), "work": works.of(ctx.parsed, ctx.meta.get("tmdb")),
        }
        stored_episodes = self._stored_pairs(ctx, view, provider_name)
        try:
            ns["stored_episodes"] = stored_episodes
            try:
                with self.scope(ctx):
                    manifest = await storage.prepare(ctx)
            finally:
                ns.pop("stored_episodes", None)
        except AlreadyStored as exc:
            ctx.state = TaskState.SKIPPED
            ctx.log(f"执行前去重命中：{exc}")
            self.store.save_task(ctx)
            return False
        except ShareUnavailable as exc:
            # 读不到分享就无法按清单去重；消息写明的集都已入库时，这条只是重复消息，不算失败
            declared = ctx.episode_pairs()
            stored = {tuple(pair) for pair in stored_episodes}
            if self._episodic(ctx) and declared and stored.issuperset(declared):
                ctx.state = TaskState.SKIPPED
                ctx.log(f"执行前去重命中：分享不可用（{exc}），但消息写明的 {pairs_label(declared)} 均已入库")
                self.store.save_task(ctx)
                return False
            await self._fail(ctx, f"分享不可用，无法转存：{exc}", retry_from=TaskState.QUEUED, auto_retry=False)
            return False
        except NeedsManual as exc:
            # 确定性校验失败：重试不会改变结果，不自动重试，修正后由人工重试。
            await self._fail(ctx, f"转存前校验未通过，需人工处理：{exc}", retry_from=TaskState.QUEUED,
                             auto_retry=False)
            return False
        except StorageBusy:
            raise
        except Exception as exc:
            await self._fail(ctx, f"转存准备失败：{exc}", retry_from=TaskState.QUEUED)
            return False
        # 清单会改写识别出的季与集；记下消息原本的写法，丢掉清单重新准备时据此还原（见 _drop_transfer_plan）
        p = ctx.parsed
        ns["message_hints"] = {"season": p.season, "episodes": list(p.episodes), "media_type": p.media_type}
        self._adopt_manifest(ctx, manifest)
        ns["manifest"] = manifest
        ns["phase"] = "ready"
        ns["content_keys"] = self._content_keys(storage.name, ctx)
        self.store.save_task(ctx)
        if not self.store.claim_resource(ctx, key, content_keys=ns["content_keys"]):
            # 释放全部占位再排队，避免两个任务各持一集、互相等待。
            self.store.release_resource(ctx.task_id)
            ctx.state = TaskState.QUEUED
            ctx.log("分享中的部分集正由其他任务转存，稍后重新核对")
            self.store.save_task(ctx)
            return False
        # 慢分享列目录期间可能已有其他任务完成或本地库更新：外部写操作前按最新库存复核清单
        if not await self._recheck_manifest(ctx, storage, provider_name):
            return False
        return True

    async def _resume_transfer(self, ctx: PipelineContext, storage, provider_name: str) -> bool:
        """已有清单：重新占位；还没发送的话，发送前重新核对。返回 False 表示这次不发送（任务已落库）。"""
        ns = ctx.ns("storage")
        ctx.state = TaskState.SAVING
        ns["content_keys"] = self._content_keys(storage.name, ctx)  # 集数已按清单确定
        if not self.store.claim_resource(ctx, ns["resource_key"], content_keys=ns["content_keys"]):
            ctx.state = TaskState.QUEUED
            self.store.save_task(ctx)
            return False
        if ns["phase"] != "ready":
            return True  # 已发送的任务只核验，不因分享后来变化就放弃已发送的清单
        if ctx.meta.get("file_selection") and hasattr(storage, "recheck_file_review"):
            try:
                with self.scope(ctx):
                    await storage.recheck_file_review(ctx)
            except (NeedsManual, ShareUnavailable) as exc:
                await self._discard_transfer_plan(ctx, storage)
                await self._fail(ctx, f"人工选择待重新确认：{exc}", retry_from=TaskState.QUEUED, auto_retry=False)
                return False
            except StorageBusy:
                raise
            except Exception as exc:
                await self._fail(ctx, f"发送前重新读取人工清单失败：{exc}", retry_from=TaskState.QUEUED)
                return False
        # 尚未发送：等待期间其他任务可能已入库同一分享或部分集，发送前重新核对。
        return await self._recheck_manifest(ctx, storage, provider_name)

    async def _send_or_verify(self, ctx: PipelineContext, storage) -> dict | None:
        """发送一次转存或只读核验，返回完整核验的回执；结果不明时转待人工，已落库并返回 None。"""
        ns = ctx.ns("storage")
        auto_recheck = ns.pop("auto_recheck_run", False)  # 这一轮是 Worker 的后台自动复查
        sending = ns["phase"] == "ready"
        try:
            if sending:
                ns["phase"] = "receiving"
                self.store.save_task(ctx)  # 必须在远端写请求之前提交
                try:
                    with self.scope(ctx):
                        receipt = await storage.save(ctx)
                except StorageBusy:
                    ns["phase"] = "ready"  # 只有 save() 自己抛 StorageBusy 才表示转存请求没有发出，回到发送前
                    raise
                except TransferRejected:
                    raise
                except Exception as error:
                    ctx.log(f"转存请求没有确认结果（{type(error).__name__}），改为只读核验，不重发")
                    if isinstance(error, TransferUncertain) and error.response:
                        ctx.log(f"网盘对这次转存请求的回应：{error.response}")
                    with self.scope(ctx):
                        receipt = await storage.reconcile(ctx)
            elif ns["phase"] == "receiving" and ns.get("accept_partial") and hasattr(storage, "reconcile_partial"):
                with self.scope(ctx):
                    receipt = await storage.reconcile_partial(ctx)
                self._accept_partial(ctx, receipt)
            elif ns["phase"] == "receiving":
                with self.scope(ctx):
                    receipt = await storage.reconcile(ctx)
            else:
                raise TransferUncertain("转存检查点状态异常，需人工核验")
            if receipt.get("storage_verified") is not True or not receipt.get("landed"):
                raise TransferUncertain("转存回执未确认全部文件落地")
        except StorageBusy:
            # 转存已经发出（或是恢复后的核验），只是核验被挡下：保持 receiving，到点只核验，绝不重发
            raise
        except TransferRejected as rejected:
            await self._transfer_rejected(ctx, storage, rejected)
            return None
        except Exception as exc:
            if getattr(storage, "is_auth_failure", None) and storage.is_auth_failure(str(exc)):
                # 凭证失效（如 cookie 过期）读不了网盘，与转存结果无关：保持检查点，Worker 暂停存储，
                # 重新登录后从这里继续只读核验，不消耗重试次数
                await self._fail(ctx, f"转存核验暂停：{exc}", retry_from=TaskState.QUEUED)
                return None
            ctx.state = TaskState.NEED_MANUAL
            # 只到了一部分（到的都对得上）：记下进度，管理台可选「按已到的文件继续」
            partial = getattr(exc, "partial", None)
            if partial:
                ns["partial"] = partial
            else:
                ns.pop("partial", None)
            ctx.log(f"转存结果待核验，不自动重发：{exc}")
            if not self.auto_rechecks(ctx):
                await self.notify_uncertain(ctx)
            elif auto_recheck:
                log.info("任务 %s 自动复查仍未核验通过：%s", ctx.task_id, exc)
            else:
                # 落地慢时多数几分钟内就能复查通过，这期间不提醒；24 小时仍未通过时 Worker 再通知
                log.info("任务 %s《%s》转存待核验，后台自动复查，24 小时内仍未通过再通知：%s",
                         ctx.task_id, ctx.parsed.title or "未识别片名", exc)
            self.store.save_task(ctx, error=str(exc))
            return None  # 保留资源占位，防止另一条消息绕过核验再次转存
        return receipt

    def _accept_partial(self, ctx: PipelineContext, receipt: dict) -> None:
        """按已到的文件继续：清单只留到了的文件，集数、去重身份随之缩小，没到的集不记为已入库。"""
        ns = ctx.ns("storage")
        missing = receipt.get("missing") or []
        ns.pop("accept_partial", None)
        ns.pop("partial", None)
        if not missing:
            return
        manifest = ns["manifest"]
        missing_names = set(missing)  # 回执里的落地文件名可能与清单原名只差扩展名大小写
        manifest["missing"] = missing
        manifest["files"] = [f for f in manifest["files"] if f["name"] not in missing_names]
        if manifest.get("episodes"):
            self._update_manifest_pairs(ctx, manifest)
        ctx.log(f"按已到的 {len(receipt['landed'])} 个文件继续；没到的 {len(missing)} 个不转存、不记为已入库："
                f"{'、'.join(missing[:3])}{' 等' if len(missing) > 3 else ''}")

    def defer(self, ctx: PipelineContext, busy: StorageBusy) -> None:
        """网盘暂时拒绝一切请求（如风控冷却），这次请求没有发出：回到所在阶段，到点后 Worker 再领取。

        不算失败、不消耗自动重试次数、不发提醒。转存还没发出时放开资源占位，让其他任务也能排队。
        """
        ns = ctx.ns("storage")
        if ctx.state in (TaskState.STORED, TaskState.ORGANIZING) or ns.get("phase") == "stored":
            ctx.state = TaskState.STORED
        elif ctx.state in (TaskState.RECEIVED, TaskState.PARSED):
            ctx.state = TaskState.RECEIVED
        else:
            ctx.state = TaskState.QUEUED
            if ns.get("phase") == "preparing":
                for key in ("phase", "identity"):
                    ns.pop(key, None)
                self.store.release_resource(ctx.task_id)
        resume = time.strftime("%H:%M", time.localtime(busy.until))
        ctx.log(f"{busy}，{resume} 后自动继续")
        self.store.defer_task(ctx, until=busy.until)

    async def _abandon(self, ctx: PipelineContext, storage) -> None:
        """放弃这次转存：删除暂存目录（进回收站）并读回确认，然后忽略任务、释放占位。"""
        ns = ctx.ns("storage")
        if not hasattr(storage, "abandon"):
            ctx.state = TaskState.NEED_MANUAL
            ns.pop("abandon", None)
            ctx.log(f"存储 {storage.name} 不支持放弃转存，请到网盘里手动删除暂存目录")
            self.store.save_task(ctx, error="存储不支持放弃转存")
            return
        try:
            with self.scope(ctx):
                await storage.abandon(ctx)
        except StorageBusy:
            raise  # 网盘暂时推迟了删除（风控冷却、上一个操作还没执行完）：Worker 到点再执行这次放弃
        except Exception as exc:  # noqa: BLE001 - 删除结果不明：保留决定，再点一次会先读回再删
            ctx.state = TaskState.NEED_MANUAL
            ctx.log(f"删除暂存目录没有完成：{exc}")
            self.store.save_task(ctx, error=f"删除暂存目录没有完成：{exc}")
            return
        for key in ("abandon", "partial", "accept_partial", "auto_recheck"):
            ns.pop(key, None)
        ns["phase"] = "abandoned"
        ctx.state = TaskState.SKIPPED
        ctx.log("已放弃这次转存：暂存目录连同已到的文件移进回收站，不再处理")
        self.store.save_task(ctx)
        self.store.release_resource(ctx.task_id)

    @staticmethod
    def auto_rechecks(ctx: PipelineContext) -> bool:
        """转存结果待核验的任务是否由 Worker 后台自动复查（已发出转存、有清单、还没放弃复查）。"""
        ns = ctx.ns("storage")
        return (ns.get("phase") == "receiving" and bool(ns.get("manifest"))
                and not (ns.get("auto_recheck") or {}).get("gave_up"))

    async def notify_uncertain(self, ctx: PipelineContext) -> None:
        """提醒转存结果待人工核验（通知渠道与 on_failed 事件）；由调用方保存任务。"""
        await self.notify_all(ctx, "transfer_uncertain", persist=False)
        await self.emit("on_failed", ctx, persist=False)

    @staticmethod
    def _episodic(ctx: PipelineContext) -> bool:
        p = ctx.parsed
        return bool(p and p.title) and is_episodic(p, ctx.meta.get("tmdb"))

    @staticmethod
    def _content_keys(storage_name: str, ctx: PipelineContext) -> list[str]:
        p = ctx.parsed
        if not p or not p.title:
            return []
        work = works.of(p, ctx.meta.get("tmdb"))
        movie_key = ctx.meta.get("storage", {}).get("movie_key")
        keys: list[str] = [movie_key] if movie_key else []
        for season, ep in ctx.episode_pairs():
            keys.append(f"{storage_name}:{ctx.save_dir_cid}:episode:{works.claim_key(p.title, season, ep)}")
            if work.get("tmdb"):
                keys.append(f"{storage_name}:{ctx.save_dir_cid}:episode:tmdb:{work['tmdb']}|S{season:02d}|E{ep:02d}")
        return keys

    def _update_manifest_pairs(self, ctx: PipelineContext, manifest: dict) -> None:
        manifest["pairs"] = manifest_episode_pairs(manifest["files"])
        manifest["season"], manifest["episodes"] = summarize_pairs(manifest["pairs"])
        self._adopt_manifest(ctx, manifest)

    @staticmethod
    def _adopt_manifest(ctx: PipelineContext, manifest: dict) -> None:
        """分享清单是集数的事实来源；记录与消息提示的差异，去重身份随之更新。

        跨多季时识别结果的季记为 None、集为各季集号的并集；按季区分的（季, 集）以清单的 pairs 为准。
        """
        if not manifest.get("episodes"):
            return
        p = ctx.parsed
        if manifest.get("season") is None and manifest.get("pairs"):
            ctx.log(f"分享跨多季（{pairs_label(manifest['pairs'])}），按季分别转存")
        elif p.episodes and sorted(p.episodes) != manifest["episodes"]:
            ctx.log(f"集数以分享文件为准：消息提示 {p.episodes} → 本次转存 {manifest['episodes']}")
        p.episodes = list(manifest["episodes"])
        p.season = manifest["season"]
        if p.media_type is None:
            p.media_type = "tv"
        identity = ctx.ns("storage").get("identity")
        if identity is not None:
            identity.update(episodes=list(p.episodes), season=p.season)
            if manifest.get("pairs"):
                identity["pairs"] = [list(pair) for pair in manifest["pairs"]]

    @staticmethod
    def _is_movie(ctx):
        return bool(ctx.parsed and ctx.meta.get("tmdb", {}).get("matched")
                    and not is_episodic(ctx.parsed, ctx.meta.get("tmdb")))

    def _skip_reason(self, ctx, view):
        if self._episodic(ctx):
            return None
        key = ctx.ns("storage").get("movie_key")
        if key and self.store.seen("movie", key):
            return "同一电影已通过其他分享转存"
        work = works.of(ctx.parsed, ctx.meta.get("tmdb"))
        if any(works.same(item["work"], work) for item in view["movies"]):
            return "Jellyfin 已收录该电影"
        return None

    def _stored_pairs(self, ctx, view, provider):
        if not self._episodic(ctx):
            return []
        work = ctx.ns("storage")["identity"]["work"]
        pairs = {tuple(pair) for pair in self.store.stored_episode_pairs(work, ctx.save_dir_cid, provider)}
        for row in view["series"]:
            if works.same(row["work"], work):
                pairs.update((int(row["season"]), int(ep)) for ep in row["episodes"])
        return [list(pair) for pair in sorted(pairs)]

    def _stop_transfer(self, ctx, reason):
        if reason:
            ctx.state = TaskState.SKIPPED
            ctx.log(f"执行前去重命中：{reason}")
        else:
            ctx.state = TaskState.PENDING_APPROVAL
            ctx.log("Jellyfin 库存不可用，恢复后请重新识别")
        self.store.save_task(ctx)

    async def _recheck_manifest(self, ctx, storage, provider_name):
        """准备分享期间其他任务可能已完成。发送前按最新库存再次剔除重复文件。"""
        ns = ctx.ns("storage")
        manifest = ns["manifest"]
        view = self.external_library_view(ctx)
        reason = self._skip_reason(ctx, view)
        if not manifest.get("episodes") and self.store.saved_share(
                ctx.parsed.link_code(), ctx.save_dir_cid, provider_name):
            reason = "分享已转存到该目录"
        if not reason and not view["episode_unavailable"] and not view["movie_unavailable"]:
            if not manifest.get("episodes"):
                return True
            stored = {tuple(pair) for pair in self._stored_pairs(ctx, view, provider_name)}
            remaining = []
            for file in manifest["files"]:
                pairs = file_episode_pairs(file)
                # 一个合并文件不可拆分。不能缩小它的集数元数据后照常转存整个文件。
                if pairs and pairs.issubset(stored):
                    continue
                if pairs & stored:
                    await self._discard_transfer_plan(ctx, storage)
                    await self._fail(ctx, f"「{file['name']}」已有部分集入库，不能仅转存缺集；请选择逐集文件",
                                     retry_from=TaskState.QUEUED, auto_retry=False)
                    return False
                remaining.append(file)
            if remaining:
                if len(remaining) < len(manifest["files"]):
                    manifest["files"] = remaining
                    self._update_manifest_pairs(ctx, manifest)
                    ns["content_keys"] = self._content_keys(storage.name, ctx)
                    ctx.log("部分集已由其他任务转存，重新筛选缺集")
                    self.store.save_task(ctx)
                return True
            reason = "分享内各集均已收录"
        await self._discard_transfer_plan(ctx, storage)
        self._stop_transfer(ctx, reason)
        return False

    async def _discard_transfer_plan(self, ctx: PipelineContext, storage) -> None:
        if hasattr(storage, "discard"):
            try:
                with self.scope(ctx):
                    await storage.discard(ctx)
            except Exception as exc:  # noqa: BLE001 - 不影响去重，且非空目录绝不删除
                log.warning("清理未使用的暂存目录失败：%s", exc)
        self._drop_transfer_plan(ctx)

    async def _transfer_rejected(self, ctx: PipelineContext, storage, exc: TransferRejected) -> None:
        """网盘明确拒绝且暂存目录为空：没有发生转存。分享已不可用时清掉暂存目录、不再重试；暂存目录已不在了
        （``exc.restage``）时丢掉清单，下次从准备开始；其他原因（如请求过于频繁）回到发送前，退避后重新发送。"""
        ns = ctx.ns("storage")
        label = getattr(storage, "display_name", None) or storage.name
        has_share = bool(ctx.parsed.share_code or ctx.parsed.links)
        # 上一轮「结果待核验」的复查记录与部分到达的进度说的是上一次发送，不论接下来怎么处理都作废
        for key in ("auto_recheck", "partial", "accept_partial"):
            ns.pop(key, None)
        if exc.permanent:
            if hasattr(storage, "discard"):
                try:
                    with self.scope(ctx):
                        await storage.discard(ctx)
                except Exception as error:  # noqa: BLE001 - 空暂存目录残留不影响结果
                    log.warning("清理未使用的暂存目录失败：%s", error)
            self._drop_transfer_plan(ctx)
            await self._fail(ctx, f"分享不可用，无法转存：{exc}" if has_share else f"无法转存：{exc}",
                             retry_from=TaskState.QUEUED, auto_retry=False)
            return
        if exc.restage:
            # 清单指着的暂存目录已经不在了（转存没有发出）：丢掉清单，下次重试从准备开始，重新列分享、
            # 建暂存目录，新清单先落库再发送。占位随失败状态在同一事务里释放（见 store.save_task）
            self._drop_transfer_plan(ctx)
            await self._fail(ctx, f"{exc}", retry_from=TaskState.QUEUED)
            return
        # 回到发送前
        ns["phase"] = "ready"
        if exc.busy:
            # 风控拒绝、冷却结束后确认什么都没转存：与冷却一样不算失败、不消耗重试次数，回到发送前直接重发
            ctx.state = TaskState.QUEUED
            ctx.log(f"{exc}；已确认没有转存，重新发送")
            self.store.defer_task(ctx, until=0)
            return
        await self._fail(ctx, f"{label} 拒绝转存：{exc}，稍后重试" if has_share else f"{exc}，稍后重试",
                         retry_from=TaskState.QUEUED)

    @staticmethod
    def _drop_transfer_plan(ctx: PipelineContext) -> None:
        """丢掉这次转存的清单与检查点：任务回到准备之前。清单改写过的季与集还原成消息原本的写法，
        否则重新准备时会把上一份清单的结果当成消息的提示（如跨多季的合集被当成「消息只写了集数」）。"""
        ns = ctx.ns("storage")
        for key in ("manifest", "phase", "identity", "content_keys", "cloud_busy"):
            ns.pop(key, None)
        hints = ns.pop("message_hints", None)
        if hints is not None:
            ctx.parsed.season = hints["season"]
            ctx.parsed.episodes = list(hints["episodes"])
            ctx.parsed.media_type = hints["media_type"]

    async def _fail(self, ctx: PipelineContext, message: str, *, retry_from: TaskState,
                    auto_retry: bool = True) -> None:
        ctx.state = TaskState.FAILED
        task = ctx.ns("task")
        task["retry_from"] = retry_from.value
        if auto_retry:
            task.pop("no_auto_retry", None)
        else:
            task["no_auto_retry"] = True
        ctx.log(message)
        await self.emit("on_failed", ctx, persist=False)
        await self.notify_all(ctx, "failed", persist=False)
        self.store.save_task(ctx, error=message)
