import asyncio
import time
from unittest.mock import AsyncMock, patch

import httpx2

from reelay.core.contracts import Decision, TaskState
from reelay.core.registry import discover
from reelay.plugins import jellyfin
from reelay.providers import dryrun, rss
from tests.fakes import PipelineCase, tv_ctx


class TestInbox(PipelineCase):
    def setUp(self):
        super().setUp()
        reg = discover()
        self.storage = dryrun.install(reg)
        self.pl = self.pipeline({
            "runtime": {"transfer_only": True}, "save_dirs": {"默认": "1"},
            "defaults": {"storage": "dryrun", "decision": "default", "approval_mode": "auto"},
            "plugins": {"jellyfin": {"enabled": True}, "organizer": {"enabled": False}},
        }, reg)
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
        with patch.object(self.storage, "save", wraps=self.storage.save) as save, \
                patch.object(self.pl, "_organize", new_callable=AsyncMock) as organize:
            await asyncio.gather(self.pl.execute_save(a), self.pl.execute_save(b))
            for task in (a, b):
                if task.state == TaskState.QUEUED:
                    await self.pl.execute_save(task)
            self.assertEqual({a.state, b.state}, {TaskState.DONE, TaskState.SKIPPED})
            self.assertEqual(save.await_count, 1)
            organize.assert_not_awaited()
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
            from reelay.core.contracts import PipelineContext
            if await self.pl.accept(PipelineContext(raw)):
                received.append(raw)

        with patch.object(rss, "fetch", side_effect=[feed(1), feed(2), feed(2)]):
            for _ in range(3):
                await rss.poll(self.store, emit, "rss:film", "example")
        self.assertEqual(len(received), 1)
        self.assertIn("S01E02", received[0].text)
        self.assertIn("https://115.com/s/abc", received[0].urls)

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

    async def test_rss_to_automatic_transfer(self):
        from reelay.core import secret_store, tmdb
        from reelay.core.contracts import PipelineContext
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
        with patch.object(self.storage, "save", new_callable=AsyncMock) as save, \
                patch.object(self.pl, "_organize", new_callable=AsyncMock) as organize:
            await self.pl.execute_save(ctx)
            save.assert_not_awaited()
            organize.assert_not_awaited()
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.DONE)
        self.assertTrue(self.store.seen("movie", "dryrun:1:movie:100"))
