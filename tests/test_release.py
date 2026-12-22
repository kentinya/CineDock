"""发布版本信息：抽取、校验、同集版本择优与收件箱建议。"""
from __future__ import annotations

import unittest

from media_inbox.core import release
from media_inbox.core.validation import validate_resource
from media_inbox.providers.parser import LLMParser

from tests.fakes import FakeAI, SHARE, media, message


class TestReleaseInfo(unittest.IsolatedAsyncioTestCase):
    def test_rule_extraction_reads_explicit_markers_only(self):
        value = release.from_text("某剧 S01E03 2160p WEB-DL H265 HDR10+ DV 内封简繁 国粤双语")
        self.assertEqual(value["subtitles"], ["chs", "cht"])
        self.assertEqual(value["audio"], ["mandarin", "cantonese"])
        self.assertEqual(value["hdr"], ["hdr10plus", "dolby_vision"])
        self.assertEqual((value["source"], value["codec"], value["subtitle_formats"]), ("web-dl", "h265", ["embedded"]))
        self.assertEqual(release.from_text("繁中 简英 外挂 内封 4K REMUX")["subtitle_formats"], ["embedded", "external"])
        self.assertEqual(release.from_text("DVD 合集")["source"], "dvd")
        self.assertEqual(release.from_text("ADVENTURE 1080p")["hdr"], [])


    async def test_llm_release_is_validated_and_completed_from_text(self):
        parser = LLMParser()
        llm_release = {**release.empty(), "subtitles": ["chs"]}
        parser._client = FakeAI(media(release=llm_release))
        ctx = message(text=f"剧 第3集 2160p HDR 中字 {SHARE}")
        result = await parser.parse(ctx)
        self.assertEqual(result.release["subtitles"], ["chs"])
        self.assertEqual(result.release["hdr"], ["hdr10"])
        schema = parser._client.calls[0]["response_format"]["json_schema"]["schema"]
        self.assertIn("release", schema["required"])
        bad = LLMParser()
        bad._client = FakeAI(media(release={**release.empty(), "hdr": ["8k"]}))
        ctx = message()
        await bad.parse(ctx)
        self.assertTrue(ctx.meta["parse"]["fallback"])

    async def test_subtitle_formats_are_a_list_so_embedded_and_external_can_coexist(self):
        """「外挂 内封」同时出现很常见：字幕形式是数组。以前是单值，模型照样回数组（中转不严格执行 schema 时），
        校验不通过、整条降级成正则识别、转人工。"""
        parser = LLMParser()
        both = {**release.empty(), "subtitles": ["chs", "cht"], "subtitle_formats": ["external", "embedded"]}
        parser._client = FakeAI(media(release=both))
        ctx = message(text=f"剧 第3集 繁中 简英 外挂 内封 {SHARE}")
        result = await parser.parse(ctx)
        self.assertNotIn("fallback", ctx.meta["parse"])
        self.assertEqual(result.release["subtitle_formats"], ["external", "embedded"])
        self.assertEqual(release.describe(result.release)[2:], ["外挂字幕", "内封字幕"])
        call = parser._client.calls[0]
        spec = call["response_format"]["json_schema"]["schema"]["properties"]["release"]["properties"]
        self.assertEqual(spec["subtitle_formats"]["type"], "array")
        # 提示词写清楚：数组字段没写给 []，单值字段给 null
        self.assertIn("数组字段给 []", call["messages"][0]["content"])
        with self.assertRaises(ValueError):  # 旧的单值字段名不再接受
            release.validate({**release.empty(), "subtitle_format": "embedded"})
        with self.assertRaises(ValueError):
            release.validate({**release.empty(), "subtitle_formats": ["embedded", "embedded"]})

    def test_release_is_optional_for_older_models_and_validated_on_patch(self):
        without_release = media()  # 不带 release 字段
        validate_resource(dict(without_release), complete=True)
        with self.assertRaises(ValueError):
            validate_resource({"release": {"audio": ["klingon"]}})
