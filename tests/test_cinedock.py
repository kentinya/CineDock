import asyncio
import os
import time
from unittest.mock import AsyncMock, patch

import httpx2

from cinedock.core import secret_store
from cinedock.core.contracts import Decision, TaskState
from cinedock.core.pipeline import Pipeline
from cinedock.core.registry import discover
from cinedock.plugins import jellyfin
from cinedock.providers import dryrun, rss
from tests.fakes import PipelineCase, tv_ctx


class TestCineDock(PipelineCase):
    def setUp(self):
        super().setUp()
        reg = discover()
        self.storage = dryrun.install(reg)
        self.pl = Pipeline(reg, self.store, {
            "save_dirs": {"默认": "1"},
            "defaults": {"storage": "dryrun", "decision": "default", "approval_mode": "auto"},
            "plugins": {"jellyfin": {"enabled": True}},
        }, require_inventory=True)
        self.set_inventory([])

    def set_inventory(self, items):
        self.store.state_set("jellyfin", "inventory", {
            **jellyfin.inventory(items), "fingerprint": jellyfin.connection()[-1],
            "version": str(time.time_ns()), "scanned_at": time.time(),
        })

    def task(self, msg, episodes=(), tmdb=100):
        ctx = tv_ctx(msg_id=msg, tmdbid=tmdb, episodes=episodes, media_type="tv" if episodes else "movie",
                     season=1 if episodes else None)
        ctx.parsed.share_code = "share" + msg
        ctx.source_rule = self.pl.rule_for(ctx.raw.source)
        ctx.state = TaskState.QUEUED
        self.store.save_task(ctx)
        return ctx

    async def test_two_sources_one_movie_one_write(self):
        a, b = self.task("1"), self.task("2")
        b.raw.source = "rss:film"
        with patch.object(self.storage, "save", wraps=self.storage.save) as save:
            await asyncio.gather(self.pl.execute_save(a), self.pl.execute_save(b))
            for task in (a, b):
                if task.state == TaskState.QUEUED:
                    await self.pl.execute_save(task)
            self.assertEqual({a.state, b.state}, {TaskState.DONE, TaskState.SKIPPED})
            self.assertEqual(save.await_count, 1)
            self.assertFalse(hasattr(self.storage.drive, "move"))
        self.assertTrue(self.store.seen("movie", "dryrun:1:movie:100"))
        self.assertEqual(len(self.storage.drive.iterdir(1)), 1)
        other = self.task("3", tmdb=101)
        await self.pl.execute_save(other)
        self.assertEqual(other.state, TaskState.DONE)

    async def test_series_union_keeps_only_episode_8(self):
        self.set_inventory([
            {"Type": "Episode", "SeriesId": "s", "ParentIndexNumber": 1, "IndexNumber": 1, "IndexNumberEnd": 6},
            {"Type": "Series", "Id": "s", "Name": "剧", "ProviderIds": {"Tmdb": "100"}},
            {"Type": "Episode", "SeriesId": "s", "ParentIndexNumber": 1, "IndexNumber": 8, "LocationType": "Virtual"},
        ])
        old = self.task("1", [7])
        await self.pl.execute_save(old)
        self.assertEqual(old.state, TaskState.DONE)
        new = self.task("2", range(1, 9))
        await self.pl.execute_save(new)
        self.assertEqual(new.state, TaskState.DONE, new.trail)
        manifest = new.meta["storage"]["manifest"]
        self.assertEqual(manifest["episodes"], [8])
        self.assertEqual(self.storage.drive.iterdir(manifest["staging_cid"])[0]["name"], manifest["files"][0]["name"])

    async def test_ed2k_pack_skips_jellyfin_and_verified_share_episodes(self):
        from cinedock.core.parse_rules import parse_ed2k

        self.set_inventory([
            {"Type": "Series", "Id": "s", "Name": "剧", "ProviderIds": {"Tmdb": "100"}},
            {"Type": "Episode", "SeriesId": "s", "ParentIndexNumber": 1, "IndexNumber": 1},
        ])
        old = self.task("1", [2])
        await self.pl.execute_save(old)
        pack = self.task("2", [1, 2, 3])
        pack.parsed.share_code = None
        pack.parsed.ed2k = parse_ed2k("", [
            f"ed2k://|file|Show.S01E0{i}.1080p.mkv|1000000000|{i:032x}|/" for i in range(1, 4)
        ])
        await self.pl.execute_save(pack)
        self.assertEqual(pack.state, TaskState.DONE, pack.trail)
        self.assertEqual(pack.result["saved_files"], ["Show.S01E03.1080p.mkv"])
        share = self.task("3", [3])
        await self.pl.execute_save(share)
        self.assertEqual(share.state, TaskState.SKIPPED)

    async def test_legacy_config_cannot_skip_jellyfin(self):
        self.pl.apply_config({**self.pl.cfg, "runtime": {"transfer_only": False},
                              "plugins": {"jellyfin": {"enabled": False}}})
        task = self.task("1")
        await self.pl.execute_save(task)
        self.assertEqual(task.state, TaskState.PENDING_APPROVAL)
        self.assertEqual(self.storage.drive.iterdir(1), [])

    async def test_movie_exists_or_index_missing(self):
        self.set_inventory([{"Type": "Movie", "Id": "m", "Name": "电影", "ProviderIds": {"Tmdb": "100"}}])
        a = self.task("1")
        await self.pl.execute_save(a)
        self.assertEqual(a.state, TaskState.SKIPPED)
        self.store.state_delete("jellyfin", "inventory")
        for task in (self.task("2"), self.task("3", [1])):
            await self.pl.execute_save(task)
            self.assertEqual(task.state, TaskState.PENDING_APPROVAL)
        self.assertEqual(self.storage.drive.iterdir(1), [])

    async def test_unknown_tmdb_no_auto_save(self):
        ctx = self.task("4")
        ctx.meta["tmdb"] = {"matched": False}
        ctx.parsed.confidence = 1.0
        self.assertEqual(await self.pl.decide(ctx), Decision.ASK)

    async def test_rss_first_poll_and_replay(self):
        def feed(n):
            return list(rss.entries("rss:film", f"""<rss version="2.0"><channel><item><guid>abc</guid>
                <title>Show S01E0{n}</title><description><![CDATA[<a href="https://115.com/s/abc">115</a>]]>
                </description></item></channel></rss>""".encode()))
        received = []

        async def emit(raw):
            from cinedock.core.contracts import PipelineContext
            if await self.pl.accept(PipelineContext(raw)):
                received.append(raw)

        with patch.object(rss, "fetch", side_effect=[feed(1), feed(2), feed(2)]):
            for _ in range(3):
                await rss.poll(self.store, emit, "rss:film", "example")
        self.assertEqual(len(received), 1)
        self.assertIn("S01E02", received[0].text)
        self.assertIn("https://115.com/s/abc", received[0].urls)

    async def test_rss_worker_uses_saved_url_before_legacy_env(self):
        self.pl.apply_config({**self.pl.cfg, "sources": [{"bot": ["rss:film", "@bot"]}, {"bot": "RSS:TV"}]})
        emit = AsyncMock()
        with (secret_store.override(**{"rss:film": "https://example.com/saved"}),
              patch.dict(os.environ, {"RSS_FILM_URL": "https://example.com/old", "RSS_TV_URL": "https://example.com/tv"}),
              patch.object(rss, "poll", new_callable=AsyncMock) as poll,
              patch.object(rss.asyncio, "sleep", side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await rss.listen_rss(self.pl, emit)
        feeds = {call.args[2]: call.args[3] for call in poll.await_args_list}
        self.assertEqual(feeds, {"rss:film": "https://example.com/saved", "rss:tv": "https://example.com/tv"})

    async def test_jellyfin_paging(self):
        def reply(request):
            params = request.url.params
            self.assertEqual(params["ParentId"], "lib")
            start = int(params["StartIndex"])
            return httpx2.Response(200, json={"StartIndex": start, "TotalRecordCount": 2,
                "Items": [{"Id": str(start), "Name": "A", "Type": "Movie", "ProviderIds": {"Tmdb": str(start + 1)}}]})
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(reply)) as client:
            data = await jellyfin.read_library(client, "http://mock", ["lib"])
        self.assertEqual([item["work"]["tmdb"] for item in data["movies"]], ["movie:1", "movie:2"])

    async def test_telegram_ai_ed2k_preserves_file_and_keeps_link_local(self):
        from cinedock.core import secret_store, tmdb
        from tests.fakes import FakeAI, ingest, media, message

        model = FakeAI(media())
        self.pl.reg.get_provider("parser", "llm")._client = model
        self.pl.apply_config({**self.pl.cfg, "sources": [{"bot": "@tv", "parser": "llm"}]})
        digest = "0123456789abcdef" * 2
        ctx = message("剧 (2026) S01E03 1080p", urls=[f"ed2k://|file|Show.S01E03.mkv|2000000000|{digest}|/"],
                      source="@tv")
        hit = {"id": 100, "name": "剧", "first_air_date": "2026-01-01", "_kind": "tv", "_score": 1}
        with secret_store.override(tmdb_api_key="fake"), patch.object(tmdb, "best_match", return_value=(hit, [])), \
                patch.object(tmdb, "details", return_value={}):
            await ingest(self.pl, ctx)
        self.assertTrue(model.calls)
        self.assertNotIn(digest, str(model.calls))
        self.assertEqual(ctx.state, TaskState.QUEUED, ctx.trail)
        await self.pl.execute_save(ctx)
        self.assertEqual(ctx.state, TaskState.DONE, ctx.trail)
        self.assertEqual(ctx.result["saved_files"], ["Show.S01E03.mkv"])

    async def test_rss_to_automatic_transfer(self):
        from cinedock.core import secret_store, tmdb
        from cinedock.core.contracts import PipelineContext
        from tests.fakes import ingest
        self.pl.apply_config({**self.pl.cfg, "sources": [{"bot": "rss:film", "parser": "regex"}]})
        item = next(rss.entries("rss:film", b"""<rss version="2.0"><channel><item>
            <title>Arrival (2016) 1080p</title><link>https://115.com/s/abc123?password=abcd</link>
            </item></channel></rss>"""))
        ctx = PipelineContext(item)
        hit = {"id": 329865, "title": "Arrival", "release_date": "2016-01-01", "_kind": "movie", "_score": 1}
        with secret_store.override(tmdb_api_key="fake"), patch.object(tmdb, "best_match", return_value=(hit, [])), \
                patch.object(tmdb, "details", return_value={}):
            await ingest(self.pl, ctx)
        self.assertEqual(ctx.state, TaskState.QUEUED, ctx.trail)
        await self.pl.execute_save(ctx)
        self.assertEqual(ctx.state, TaskState.DONE, ctx.trail)
        self.assertTrue(self.store.seen("movie", "dryrun:1:movie:329865"))

    async def test_jellyfin_standard_auth_and_retry_after_401(self):
        plugin = jellyfin.Jellyfin()
        requests = []

        def reply(request):
            requests.append(request)
            if len(requests) == 1:
                return httpx2.Response(401, text="private-response")
            return httpx2.Response(200, json={"TotalRecordCount": 1,
                                               "Items": [{"Id": "1", "Name": "A", "Type": "Movie"}]})

        client = httpx2.AsyncClient
        with self.pl.scope(), patch.dict("os.environ", {"JELLYFIN_URL": "https://mock",
                                                        "JELLYFIN_API_KEY": "test-token"}), \
                patch.object(httpx2, "AsyncClient", lambda **kw: client(transport=httpx2.MockTransport(reply), **kw)), \
                self.assertLogs("cinedock.jellyfin", level="INFO") as logs:
            await plugin.tick()
            self.assertTrue(plugin.snapshot()["unavailable"])
            self.assertEqual(self.store.state_get("jellyfin", "last")["delay"], 60)
            self.store.state_delete("jellyfin", "last")
            await plugin.tick()
            self.assertEqual(len(plugin.snapshot()["movies"]), 1)
            self.assertEqual(self.store.state_get("jellyfin", "last")["delay"], 600)
        self.assertEqual(len(requests), 2)
        for request in requests:
            self.assertTrue(request.headers["Authorization"].startswith("MediaBrowser "))
            self.assertIn('Token="test-token"', request.headers["Authorization"])
            self.assertNotIn("X-Emby-Token", request.headers)
            self.assertNotIn("test-token", str(request.url))
        messages = "\n".join(logs.output)
        self.assertIn("HTTP 401", messages)
        self.assertIn("同步成功", messages)
        self.assertNotIn("test-token", messages)
        self.assertNotIn("private-response", messages)

    async def test_jellyfin_unavailable_clears_inventory(self):
        plugin = jellyfin.Jellyfin()
        with self.pl.scope(), patch.dict("os.environ", {"JELLYFIN_URL": "http://mock", "JELLYFIN_API_KEY": "fake"}):
            with patch.object(jellyfin, "read_library", return_value=jellyfin.inventory([])):
                await plugin.tick()
            self.assertTrue(plugin.snapshot()["complete"])
            self.store.state_delete("jellyfin", "last")
            with patch.object(jellyfin, "read_library", side_effect=TimeoutError):
                await plugin.tick()
            self.assertTrue(plugin.snapshot()["unavailable"])

    async def test_verified_write_recovers_without_organizing(self):
        ctx = self.task("7")
        with patch.object(self.store, "finish_transfer", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                await self.pl.execute_save(ctx)
        ctx.state = TaskState.STORED
        with patch.object(self.storage, "save", new_callable=AsyncMock) as save:
            await self.pl.execute_save(ctx)
            save.assert_not_awaited()
            self.assertFalse(hasattr(self.storage.drive, "move"))
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.DONE)
        self.assertTrue(self.store.seen("movie", "dryrun:1:movie:100"))
