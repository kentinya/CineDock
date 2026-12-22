"""对 AI 或规则识别的结果按来源规则和库存进行决策。"""
from __future__ import annotations

import inspect

from ..core import rules, runtime, works
from ..core.contracts import ApprovalMode, Decision, PipelineContext
from ..core.media import (
    is_episodic,
    pairs_text,
    planned_pairs,
)
from ..core.parse_rules import keyword_filter_reason
from ..core.registry import register
from .parser import missing_link_text, storage_for


CONFIDENCE_ASK_THRESHOLD = 0.5   # 低于此值即便命中，也转人工


def _is_movie_candidate(ctx: PipelineContext) -> bool:
    """按可信 TMDB 类型和实际季集判定是否为电影（覆盖解析成 anime 但 TMDB 确认为 movie 的动画电影）。"""
    p = ctx.parsed
    if not p or not (ctx.meta.get("tmdb") or {}).get("matched"):
        return False
    return not is_episodic(p, ctx.meta.get("tmdb"), pairs=planned_pairs(ctx))


def _storage_is_ready(ctx: PipelineContext, services) -> tuple[bool, bool]:
    """返回 ``(存储 Provider 是否就绪, 是否支持 inspect_share)``。"""
    try:
        storage = services.storage_for(ctx)
    except KeyError:
        return False, False
    ready = bool(getattr(storage, "ready", lambda: True)())
    return ready, hasattr(storage, "inspect_share")


async def _describe_share_via_plugin(ctx: PipelineContext, services) -> bool:
    """经已启用的 ``share_describe`` 能力补读完整分享清单（严格遵守分享读取插件开关与并发上限）。"""
    res = services.query("share_describe", ctx)
    if res is None:
        return False
    if inspect.isawaitable(res):
        res = await res
    return isinstance(res, dict)


async def _already_stored(ctx: PipelineContext) -> tuple[list[tuple[int, int]], str | None]:
    """核对本次涉及的季集与已知库存（内部 ∪ 外部）：

    - 默认 ``episodes_from=share`` 且尚无完整分享清单、即将仅按消息集数 SKIP 时：
      - 仅在 ``share_probe`` 开启且分享状态为 ``available``（或尚未读过且存储支持探测）时经插件能力补探测；
      - ``share_probe`` 已关闭、存储就绪但不支持探测、或分享状态为 ``error`` / ``incomplete`` / ``issue`` 时，
        不凭消息中的旧集误跳整包，留到 ``prepare`` 选集阶段做最终去重；
    - 若参与剧集去重的外部库当前配置代次不可用，转人工确认而不自动放行。
    """
    if not (ctx.meta.get("tmdb") or {}).get("matched"):
        return [], None
    p = ctx.parsed
    if not (p and p.title):
        return [], None
    try:
        services = runtime.services()
        ext_view = services.external_library_view()
        stored = services.known_series(_snaps=ext_view["snaps"])
        ep_unavailable = bool(ext_view["episode_unavailable"])
    except RuntimeError:
        return [], None

    scope = (ctx.source_rule or {}).get("episodes_from", "share")
    work = works.of(p, ctx.meta.get("tmdb"))

    def _classify(items: list[tuple[int, int]]) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
        owned = [(s, ep) for s, ep in items if ep in works.episodes(stored, work, s)]
        owned_set = set(owned)
        missing = [pair for pair in items if pair not in owned_set]
        return owned, missing

    pairs = sorted(set(planned_pairs(ctx)))
    if not pairs:
        if is_episodic(p, ctx.meta.get("tmdb")) and ep_unavailable:
            ctx.ns("external_library")["unavailable"] = True
            ctx.log("Jellyfin 库存尚未就绪，暂转人工确认")
            return [(-1, -1)], "unavailable"
        return [], None
    owned_pairs, missing_pairs = _classify(pairs)
    if not owned_pairs:
        if ep_unavailable:
            ctx.ns("external_library")["unavailable"] = True
            ctx.log("Jellyfin 库存尚未就绪，暂转人工确认")
            return pairs, "unavailable"
        return [], None

    share = ctx.meta.get("share") or {}
    share_status = share.get("status")
    share_known = (scope == "message") or share_status in ("ok", "unavailable")
    if scope == "share" and not missing_pairs and not share_known:
        if share_status not in ("error", "incomplete", "issue"):
            storage_ready, can_inspect = _storage_is_ready(ctx, services)
            probe_enabled = runtime.get("plugins.share_probe.enabled", True) is not False
            if probe_enabled and (share_status == "available" or (share_status is None and storage_ready and can_inspect)):
                probed = await _describe_share_via_plugin(ctx, services)
                share = ctx.meta.get("share") or {}
                share_status = share.get("status")
                if probed and share_status == "ok" and share.get("pairs"):
                    share_known = True
                    pairs = sorted(set(planned_pairs(ctx)))
                    owned_pairs, missing_pairs = _classify(pairs)
                    if not owned_pairs:
                        if ep_unavailable:
                            ctx.ns("external_library")["unavailable"] = True
                            ctx.log("Jellyfin 库存尚未就绪，暂转人工确认")
                            return pairs, "unavailable"
                        return [], None

    if not missing_pairs:
        if share_known:
            return pairs, "skip"
        # share 模式但缺少完整清单（关闭分享预读、探测失败/不完整、或存储暂未就绪）：
        # 绝不凭消息旧集跳过整包，交由人工确认或转存 prepare 阶段核验完整分享内容
        if ep_unavailable:
            ctx.ns("external_library")["unavailable"] = True
            ctx.log("Jellyfin 库存尚未就绪，暂转人工确认")
            return pairs, "unavailable"
        return [], None
    if ep_unavailable:
        ctx.ns("external_library")["unavailable"] = True
        ctx.log("Jellyfin 库存尚未就绪，暂转人工确认")
        return pairs, "unavailable"
    return [], None


def _movie_library_decision(ctx: PipelineContext) -> Decision | None:
    """已有电影跳过，Jellyfin 未就绪时转人工。"""
    if not _is_movie_candidate(ctx):
        return None
    p = ctx.parsed
    try:
        services = runtime.services()
        view = services.external_library_view()
    except RuntimeError:
        return None
    work = works.of(p, ctx.meta.get("tmdb"))
    candidates = [item for item in view["movies"] if item.get("work") and works.same(item["work"], work)]
    if not candidates:
        if view["movie_unavailable"]:
            ctx.ns("external_library")["unavailable"] = True
            ctx.log("Jellyfin 库存尚未就绪，暂转人工确认")
            return Decision.ASK
        return None
    ctx.log("Jellyfin 已有该电影，跳过")
    return Decision.SKIP


@register(kind="provider", ptype="decision")
class DefaultDecision:
    name = "default"

    async def decide(self, ctx: PipelineContext) -> Decision:
        ctx.meta.pop("external_library", None)
        p = ctx.parsed
        rule = ctx.source_rule or {}

        # 1) 硬过滤
        if not p or not p.is_media or p.is_ad:
            ctx.log("过滤：非影视 / 广告")
            return Decision.SKIP
        if not p.has_link():
            ctx.log(f"过滤：{missing_link_text(storage_for(ctx))}")
            return Decision.SKIP

        filters = rule.get("filters", {}) or {}
        filtered = keyword_filter_reason(ctx, has_115_share=bool(p.share_code))
        if filtered:
            ctx.log(f"过滤：{filtered}")
            return Decision.SKIP
        verdict = rules.check(filters, p)
        if verdict and verdict[0] == "skip":
            ctx.log(f"过滤：{verdict[1]}")
            return Decision.SKIP

        # 2) 低置信度转人工
        if ctx.meta.get("parse", {}).get("fallback"):
            ctx.log("LLM 降级结果只允许人工确认")
            return Decision.ASK
        threshold = rule.get("confidence_threshold", CONFIDENCE_ASK_THRESHOLD)
        if p.confidence < threshold:
            ctx.log(f"置信度低({p.confidence:.2f})，转人工")
            return Decision.ASK

        # 3) 重复：消息里的集都已入库，或电影命中本地影视库策略。TMDB 没匹配上时不跳过，仍交给你确认
        stored, ep_action = await _already_stored(ctx)
        if stored:
            if ep_action == "unavailable":
                return Decision.ASK
            ctx.log(f"去重命中：消息里的 {pairs_text(stored, with_season=True)} 都已入库，跳过")
            return Decision.SKIP
        movie_verdict = _movie_library_decision(ctx)
        if movie_verdict is not None:
            return movie_verdict
        if verdict:
            ctx.log(f"{verdict[1]}，转人工")
            return Decision.ASK

        # 4) 审批模式
        mode = ApprovalMode.parse(rule.get("approval_mode"))
        if mode == ApprovalMode.MANUAL:
            return Decision.ASK
        return Decision.SAVE   # auto：AI 处理
