from __future__ import annotations

import datetime as dt
import unittest
from unittest.mock import AsyncMock, patch

from cinedock.core import tmdb, works
from cinedock.core.registry import discover
from cinedock.core.contracts import TaskState
from cinedock.plugins.episode_tracker import NAME, candidate, inspect_library
from cinedock.providers.storage.selection import ShareStorage
from tests.fakes import SHARE, WebCase, done_task, needs_web

from cinedock.core import runtime
from cinedock.core.contracts import PipelineContext, RawMessage
from cinedock.plugins.episode_tracker import aired_episodes, message_pairs
from cinedock.core.tracking import restrict_episodes
from cinedock.providers.source import TelegramUserbotSource
from tests.fakes import FakeTelegram, PipelineCase, tg_message, tv_ctx


class TestEpisodeTrackerHelpers(unittest.TestCase):
    def test_aired_pairs_only_includes_valid_dates_not_in_future(self):
        result = aired_episodes([
            {"episode": 1, "air_date": "2026-12-23"},
            {"episode": 2, "air_date": "2026-12-24"},
            {"episode": 3, "air_date": "2026-12-25"},
            {"episode": 4, "air_date": None},
            {"episode": "5", "air_date": "2026-12-20"},
        ], today=dt.date(2026, 12, 24))
        self.assertEqual(result, {1, 2})

    def test_message_parser_handles_common_episode_formats_and_ranges(self):
        self.assertEqual(message_pairs("Show S02E03-E05"), {(2, 3), (2, 4), (2, 5)})
        self.assertEqual(message_pairs("Show E03"), {(None, 3)})
        self.assertEqual(message_pairs("Show 第4集"), {(None, 4)})


class TestEpisodeTrackerIngest(PipelineCase):
    async def test_services_entry_uses_normal_message_dedup(self):
        pipeline = self.pipeline()
        raw = RawMessage("@source", "123", "series S01E01", [])
        with pipeline.scope():
            accepted = await runtime.services().accept_raw(raw)
            repeated = await runtime.services().accept_raw(raw)
        self.assertIsNotNone(accepted)
        self.assertIsNone(repeated)

    async def test_pending_target_pairs_prevent_duplicate_daily_queueing(self):
        pipeline = self.pipeline()
        raw = RawMessage("@source", "123", "series S01E03", [],
                         extra={"episode_tracker": {"tmdbid": 100, "pairs": [[1, 3]], "source": "@source"}})
        await pipeline.accept(PipelineContext(raw=raw))
        self.assertEqual(self.store.pending_episodes(), {(100, 1, 3)})

    async def test_tracker_rejects_tmdb_or_episode_mismatch_and_limits_matching_episodes(self):
        ctx = tv_ctx(episodes=(3, 4))
        ctx.meta["tmdb"]["kind"] = "tv"
        ctx.raw.extra["episode_tracker"] = {"tmdbid": 100, "pairs": [[1, 3]], "source": "@bot"}
        self.assertTrue(restrict_episodes(ctx))
        self.assertEqual(ctx.parsed.episodes, [3])
        self.assertEqual(ctx.source_rule["episodes_from"], "message")
        ctx.raw.extra["episode_tracker"]["tmdbid"] = 101
        self.assertFalse(restrict_episodes(ctx))


class TestTelegramHistorySearch(unittest.IsolatedAsyncioTestCase):
    async def test_search_history_filters_by_query_and_returns_normalized_messages(self):
        source = TelegramUserbotSource()
        source._client = FakeTelegram([tg_message(1), tg_message(2)])
        source._authorized = True
        result = await source.search_history("@bot", "消息 2", limit=10)
        self.assertEqual([item["msg_id"] for item in result], ["2"])
        self.assertEqual(result[0]["source"], "@Bot")


class TestTrackingFlow(PipelineCase):
    def setUp(self):
        super().setUp()
        self.pipeline_live = self.pipeline({
            "sources": [{"bot": "@bot", "parser": "regex", "approval_mode": "auto"}, {"bot": "rss:news"}],
            "plugins": {NAME: {"enabled": True, "hour": 0}},
        }, discover(plugin_dirs=[]))
        self.enterContext(self.pipeline_live.scope())
        self.state = runtime.services().state(NAME)
        self.source = runtime.services().source()
        self.source.health = lambda: {"status": "connected"}
        self.source.search_history = AsyncMock(return_value=[])
        self.tick = next(obj.tick for obj in self.pipeline_live.reg.listeners["on_daily"] if obj.name == NAME)
        self.enterContext(patch.object(tmdb, "api_key", return_value="test"))
        self.details = self.enterContext(patch.object(tmdb, "tv_details", return_value={
            "id": 100, "name": "示例剧", "seasons": [{"season": 0}, {"season": 1}, {"season": 2}]}))
        self.episodes = self.enterContext(patch.object(tmdb, "season_episodes", side_effect=lambda tv, season, **kw: [
            {"episode": n, "air_date": "2020-01-01" if n < 4 and (season == 1 or n == 1) else "2099-01-01"}
            for n in range(1, 5)]))
        done_task(self.store, "a", title="示例剧", tmdbid=100, episodes=(1,))
        self.enterContext(patch.object(runtime.services(), "external_libraries", return_value=[
            {"plugin": "jellyfin", "complete": True, "series": [
                {"work": works.identity("别名", tmdbid=100), "season": 1, "episodes": [2]}]}]))

    async def test_real_pipeline_limits_selection_and_does_not_probe_115(self):
        report, missing = await inspect_library()
        self.assertEqual(missing, {100: {(1, 3), (2, 1)}})
        self.assertEqual(report["missing"], 2)
        self.source.search_history.assert_not_called()
        self.source.search_history.return_value = [
            {"source": "@Bot", "msg_id": str(i), "text": f"示例剧 (2026) {mark} {SHARE}", "urls": [SHARE]}
            for i, mark in enumerate(["S01E02", "S01E04", "S01E01-E04", "S01E03", "S02E01"], 1)]
        await self.tick()
        self.source.search_history.assert_awaited_once_with("@bot", "示例剧", limit=50)
        self.assertEqual(self.state.get("last_result")["found"], 2)
        self.assertEqual(self.store.pending_episodes(), {(100, 1, 3), (100, 2, 1)})
        self.assertIsNone(self.store.source_watermark("@Bot"))
        await self.tick()
        self.state.set("scan_requested", True)
        await self.tick()
        self.assertEqual(self.source.search_history.await_count, 1)
        self.assertEqual(self.state.get("last_result")["found"], 0)
        received = [self.store.get_task(r["task_id"]) for r in self.store.list_by_state(TaskState.RECEIVED, 10)]
        ctx = next(x for x in received if x.raw.msg_id == "3")
        hit = {"_kind": "tv", "_score": 1, "name": "示例剧", "id": 100}
        with patch.object(tmdb, "best_match", return_value=(hit, [])), patch.object(tmdb, "details", return_value={}), \
                patch.object(runtime.services().storage("p115"), "inspect_share") as probe:
            await self.pipeline_live.process_received(ctx)
            probe.assert_not_called()
        self.assertEqual(ctx.state, TaskState.QUEUED, ctx.trail)
        self.assertEqual(ctx.episode_pairs(), [(1, 3)])
        listing = [{"name": f"示例剧.S01E0{i}.mkv", "size": 1234, "id": str(i)} for i in range(1, 5)]
        self.assertEqual(ShareStorage._select(ctx, listing)["pairs"], [[1, 3]])

    async def test_unavailable_library_and_failed_tmdb_never_submit(self):
        with patch.object(runtime.services(), "external_libraries", return_value=[{"unavailable": True}]):
            await self.tick()
            self.details.assert_not_called()
        self.details.side_effect = TimeoutError()
        self.state.set("scan_requested", True)
        await self.tick()
        self.assertTrue(self.state.get("last_result")["errors"])
        self.source.search_history.assert_not_called()

    async def test_preview_respects_custom_order_and_retries_failed_batch(self):
        settings = self.pipeline_live.cfg["plugins"][NAME]
        settings.update(tmdb_ids="300,100,200", max_series=1)
        show = self.enterContext(patch("cinedock.plugins.episode_tracker.inspect_show"))
        show.side_effect = lambda tv_id, *_: ({"id": tv_id, "title": f"剧 {tv_id}"}, set())

        async def ids():
            report, _ = await inspect_library(preview=True)
            return [show["id"] for show in report["shows"]]

        self.assertEqual(await ids(), [300])
        with patch("cinedock.plugins.episode_tracker.inspect_show", side_effect=TimeoutError()):
            self.assertEqual(await ids(), [])
        self.assertEqual(await ids(), [100])
        settings["tmdb_ids"] = "200,100,300"
        self.assertEqual(await ids(), [200])
        settings["tmdb_ids"] = ""
        self.assertEqual(await ids(), [100])
        self.source.search_history.assert_not_called()

    async def test_cooling_and_immediate_scan_before_scheduled_hour(self):
        self.pipeline_live.cfg["plugins"][NAME]["hour"] = 23
        self.state.set("last_scan_day", dt.date.today().isoformat())
        self.state.set("scan_requested", True)
        self.store.heartbeat("worker", paused="冷却")
        await self.tick()
        self.details.assert_not_called()
        self.store.heartbeat("worker", paused=None)
        self.state.set("scan_requested", True)
        await self.tick()
        self.source.search_history.assert_awaited_once()

    async def test_ed2k_filename_and_telegraph_link(self):
        url = "ed2k://|file|Show.S02E01.mkv|1000|" + "a" * 32 + "|/"
        self.assertEqual(candidate({"text": "Show", "urls": [url]}, {(2, 1)}, None), (2, [1]))
        msg = {"text": "Show 第3集", "urls": ["https://telegra.ph/demo"]}
        self.assertEqual(candidate(msg, {(1, 3)}, None), (1, [3]))
        self.assertIsNone(candidate(msg, {(2, 3)}, None))


@needs_web
class TestTrackerAPI(WebCase):
    def test_preview_advances_across_requests_without_moving_worker_cursor(self):
        store = self.app.state.store
        services = self.app.state.pipeline.services
        store.state_set(NAME, "cursor", 9)
        store.state_set(NAME, "preview_cursor", {"tmdb_ids": "", "after": 20})
        known = [{"work": {"tmdb": f"tv:{i}"}, "season": 1} for i in range(1, 46)]
        self.enterContext(patch.object(services, "external_library_view",
                                       return_value={"episode_unavailable": False, "snaps": []}))
        self.enterContext(patch.object(services, "known_series", return_value=known))
        self.enterContext(patch.object(tmdb, "api_key", return_value="test"))
        self.enterContext(patch("cinedock.plugins.episode_tracker.inspect_show",
                                side_effect=lambda tv_id, *_: ({"id": tv_id, "title": f"剧 {tv_id}"}, set())))

        def check(start, end, next_cursor, restart=False):
            path = "/api/episode-tracker/preview" + ("?restart=true" if restart else "")
            result = self.client.post(path).json()
            self.assertEqual((result["start"], result["end"], result["next"]), (start, end, next_cursor))
            self.assertEqual([item["id"] for item in result["shows"]], list(range(start, end + 1)))

        check(1, 20, 20)
        check(21, 40, 40)
        check(41, 45, 0)
        check(1, 20, 20)
        check(1, 20, 20, restart=True)
        known.pop(0)
        result = self.client.post("/api/episode-tracker/preview").json()
        self.assertEqual(result["shows"][0]["id"], 21)
        self.assertEqual(store.state_get(NAME, "cursor"), 9)
        self.assertIsNone(store.state_get(NAME, "scan_requested"))
        self.assertIsNone(store.state_get(NAME, "last_result"))

    def test_export_includes_all_batches_and_untruncated_gaps_after_last_batch(self):
        services = self.app.state.pipeline.services
        known = [{"work": {"tmdb": f"tv:{i}"}, "season": 1} for i in range(1, 22)]
        self.enterContext(patch.object(services, "external_library_view",
                                       return_value={"episode_unavailable": False, "snaps": []}))
        self.enterContext(patch.object(services, "known_series", return_value=known))
        self.enterContext(patch.object(tmdb, "api_key", return_value="test"))
        failing = {2, 21}

        def inspect(tv_id, *_):
            if tv_id in failing:
                raise TimeoutError()
            missing = {1: {(1, ep) for ep in range(1, 28, 2)}, 21: {(2, 4), (2, 5)}}
            return {"id": tv_id, "title": f"示例剧 {tv_id}"}, missing.get(tv_id, set())

        show = self.enterContext(patch("cinedock.plugins.episode_tracker.inspect_show", side_effect=inspect))
        preview = "/api/episode-tracker/preview"
        export = preview + "/export"
        self.assertIsNone(self.client.post(preview).json()["export"])
        self.assertEqual(self.client.get(export).status_code, 409)
        failed = self.client.post(preview).json()
        self.assertEqual(failed["next"], 20)
        self.assertIsNone(failed["export"])

        failing.remove(21)
        last = self.client.post(preview).json()
        self.assertEqual(last["next"], 0)
        summary = last["export"]
        self.assertEqual(summary, {"date": last["date"], "checked": 20, "total": 21, "missing": 16})
        show.reset_mock()
        self.assertEqual(self.client.get("/api/episode-tracker/status").json()["preview_export"], summary)
        result = self.client.get(export)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["content-type"], "text/plain; charset=utf-8")
        self.assertIn("attachment", result.headers["content-disposition"])
        self.assertIn("示例剧 1（TMDB 1）", result.text)
        self.assertIn("E25、E27", result.text)
        self.assertIn("示例剧 21（TMDB 21）\n  第 2 季 · E04-E05", result.text)
        self.assertIn("查询失败或未覆盖（TMDB ID）：2\n", result.text)
        self.assertNotIn("示例剧 3（", result.text)
        show.assert_not_called()

        self.assertIsNone(self.client.post(preview + "?restart=true").json()["export"])
        self.assertEqual(self.client.get(export).status_code, 409)

    def test_off_by_default_and_preview_is_read_only(self):
        config = self.client.get("/api/config").json()["config"]
        self.assertFalse(config["plugins"][NAME]["enabled"])
        self.assertEqual(self.client.post("/api/episode-tracker/scan").status_code, 409)
        with patch("cinedock.plugins.episode_tracker.inspect_library", return_value=({"missing": 2}, {})):
            self.assertEqual(self.client.post("/api/episode-tracker/preview").json(), {"missing": 2})
        self.assertIsNone(self.client.get("/api/episode-tracker/status").json()["result"])
