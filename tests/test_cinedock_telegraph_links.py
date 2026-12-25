"""Telegram 消息中的 Telegraph 页面链接。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from cinedock.core.contracts import PipelineContext, RawMessage
from cinedock.plugins.telegraph_links import TelegraphLinks, page_links, page_paths


PAGE = "https://telegra.ph/剧-2026-11-13"
SHARE = "https://115.com/s/swabc123?password=k9x2"


def link(href: str, text: str = "查看链接") -> dict:
    return {"tag": "a", "attrs": {"href": href}, "children": [text]}


class TelegraphLinksTest(unittest.IsolatedAsyncioTestCase):
    def test_page_paths_and_page_links(self):
        self.assertEqual(page_paths("正文 " + PAGE, [PAGE, "https://telegra.ph/file/a.jpg"]), ["剧-2026-11-13"])
        content = [{"tag": "p", "children": [link("https://115.com/s/swabc123")]},
                   {"tag": "p", "children": ["访问码：k9x2"]}]
        self.assertEqual(page_links(content), [SHARE])

    async def test_hook_adds_links_from_clickable_telegraph_url(self):
        ctx = PipelineContext(RawMessage("@channel", "1", "资源详情", [PAGE]))
        with patch("cinedock.plugins.telegraph_links.fetch_links", return_value=[SHARE]), \
                patch("cinedock.plugins.telegraph_links.RETRY_DELAY", 0):
            self.assertTrue(await TelegraphLinks().run(ctx))
        self.assertEqual(ctx.raw.urls, [PAGE, SHARE])
        self.assertEqual(ctx.meta["telegraph_links"]["links"], 1)
        self.assertIn("从 telegra.ph 页面取到 1 条链接", ctx.trail[-1])


if __name__ == "__main__":
    unittest.main()
