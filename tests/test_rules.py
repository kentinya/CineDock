"""结构化过滤与一句话规则。"""
from __future__ import annotations


from media_inbox.core import rules
from media_inbox.core.config import normalize_config
from media_inbox.core.contracts import Decision, ParsedResource
from media_inbox.providers.decision import DefaultDecision

from tests.fakes import ServiceCase, media, message


class TestStructuredFilters(ServiceCase):
    async def decide(self, filters, **fields):
        ctx = message()
        ctx.parsed = ParsedResource(**{**media(), **fields}, share_code="abc123")
        ctx.source_rule = {"approval_mode": "auto", "filters": filters}
        return await DefaultDecision().decide(ctx), ctx

    async def test_allow_deny_and_minimum_resolution(self):
        allow = {"allow": [{"media_type": "tv", "origin_country": "CN"}, {"genre_ids": "16", "origin_country": "JP"}]}
        self.assertEqual((await self.decide(allow))[0], Decision.SAVE)
        self.assertEqual((await self.decide(allow, origin_country=["US"]))[0], Decision.SKIP)
        self.assertEqual((await self.decide(allow, media_type="anime", genre_ids=[16], origin_country=["JP"]))[0],
                         Decision.SAVE)
        self.assertEqual((await self.decide({"deny": [{"genre_ids": "10764,10767"}]}, genre_ids=[10764]))[0],
                         Decision.SKIP)
        self.assertEqual((await self.decide({"min_resolution": "2160p"}))[0], Decision.SKIP)
        decision, ctx = await self.decide({"min_resolution": "1080p"}, resolution=None)
        self.assertEqual(decision, Decision.ASK)
        self.assertTrue(any("清晰度未知" in line for line in ctx.trail))

    def test_invalid_filters_are_rejected_by_config(self):
        for filters in ({"allow": [{"genre_ids": "动画"}]}, {"deny": [{}]}, {"min_resolution": "4k"},
                        {"allow": [{"media_type": "music"}]}, {"unknown": []}):
            with self.subTest(filters=filters), self.assertRaises(ValueError):
                normalize_config({**self.CFG, "defaults": {"save_to": "默认", "filters": filters}})
        rules.validate_filters({"allow": [{"origin_country": "cn,jp"}], "min_resolution": "720p"}, "ok")
