"""RSS/Atom 与 Telegram 走同一个 emit，私有订阅地址只在进程环境中读取。"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import re
from html.parser import HTMLParser

from ..core.config import source_bots
from ..core.contracts import RawMessage
from ..core.io import read_capped

log = logging.getLogger("media_inbox.rss")


class _Body(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.urls = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href")
        if tag == "a" and href:
            self.urls.append(href)


def entries(source, body):
    import feedparser
    # feedparser 默认过滤 HTML 中的 ed2k: 地址。原文只交给 _Body 提取文本与链接，不呈现 HTML。
    feed = feedparser.parse(io.BytesIO(body), sanitize_html=False)
    if not feed.version or feed.bozo:
        raise ValueError("无法完整解析订阅")
    for entry in reversed(feed.entries):
        parsed = _Body()
        parsed.feed(entry.get("summary", ""))
        for part in entry.get("content", []):
            parsed.feed(part.get("value", ""))
        parsed.close()
        text = "\n".join([entry.get("title", ""), *parsed.parts]).strip()
        links = [item["href"] for item in entry.get("links", []) if item.get("href")]
        urls = list(dict.fromkeys(links + parsed.urls))
        # 相同 GUID 也可能更新集数。正文或链接改变才视为修订。
        key = "\0".join([entry.get("id", ""), text, *urls])
        yield RawMessage(source, hashlib.sha256(key.encode()).hexdigest(), text, urls)


def fetch(source, url):
    import httpx2
    with httpx2.stream("GET", url, timeout=15, follow_redirects=True) as response:
        response.raise_for_status()
        body = read_capped(response.iter_bytes(), 4 * 1024 * 1024)
    return list(entries(source, body))


async def poll(store, emit, source, url):
    incoming = await asyncio.to_thread(fetch, source, url)
    # 首次只记基线。保留整份基线，即使旧条目离开 feed 后再次出现也不补转。
    key = source + ":" + hashlib.sha256(url.encode()).hexdigest()
    initial = store.state_get("rss", key)
    if initial is None:
        store.state_set("rss", key, [raw.msg_id for raw in incoming])
        return
    known = set(initial)
    for raw in incoming:
        if raw.msg_id not in known:
            await emit(raw)  # accept_task 在同一事务中完成入队和消息级去重


async def listen_rss(pipeline, emit):
    async def run_one(source):
        try:
            key = "RSS_" + source[4:].upper() + "_URL"
            if not re.fullmatch(r"rss:[a-z0-9_]+", source) or not os.getenv(key):
                log.warning("请检查 RSS 标识和对应的订阅地址环境变量")
                return
            await poll(pipeline.store, emit, source, os.environ[key])
        except Exception as exc:
            log.warning("订阅 %s 拉取失败，稍后重试 (%s)", source, type(exc).__name__)

    while True:
        names = {name.lower() for rule in pipeline.cfg["sources"] for name in source_bots(rule)
                 if name.lower().startswith("rss:")}
        await asyncio.gather(*(run_one(name) for name in names))
        await asyncio.sleep(300)
