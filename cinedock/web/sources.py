"""来源：测试识别、新来源接入向导、来源的识别规则（取样例、AI 起草、试跑）与来源质量。

起草与建议都只返回草案，写入仍走带版本号的配置接口，由用户确认。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field


class ParseTestPayload(BaseModel):
    text: str
    urls: list[str] = Field(default_factory=list)
    source: str | None = None
    # 来源卡片上还没保存的设置（sources[] 的一项）；省略时按已保存的来源规则
    draft: dict[str, Any] | None = None


class ParseRulesPayload(BaseModel):
    bot: str = ""
    samples: list[str] = Field(default_factory=list)
    rules: dict[str, str] = Field(default_factory=dict)


class HistoryTransferPayload(BaseModel):
    bot: str = ""
    messages: list[dict[str, Any]] = Field(default_factory=list)


def router(service) -> APIRouter:
    api = APIRouter()

    @api.post("/api/sources/test-parse")
    async def test_parse(payload: ParseTestPayload):
        """与真实管线一致：合并默认规则 → 解析 → after_parse 扩展 → 确定性置信度 → 决策；不落库。"""
        rule = service.draft_source_rule(payload.draft) if payload.draft is not None else None
        return await service.test_parse(payload.text, payload.urls, payload.source, rule=rule)

    @api.get("/api/sources/messages")
    async def source_messages(bot: str, limit: int = Query(default=10, ge=1, le=100),
                              randomize: bool = False, before_id: int = Query(default=0, ge=0, le=2147483647)):
        return await service.source_messages(bot, limit, randomize=randomize, before_id=before_id)

    @api.post("/api/sources/history-transfer")
    async def history_transfer(payload: HistoryTransferPayload):
        return await service.enqueue_source_messages(payload.bot, payload.messages)

    @api.post("/api/sources/parse-rules/draft")
    async def draft_parse_rules(payload: ParseRulesPayload):
        return await service.draft_parse_rules(payload.bot, payload.samples)

    @api.post("/api/sources/parse-rules/preview")
    async def preview_parse_rules(payload: ParseRulesPayload):
        return service.preview_parse_rules(payload.rules, payload.samples)

    return api
