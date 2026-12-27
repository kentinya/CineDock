"""RSS/Atom 与 Telegram 走同一个 emit。"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
from html.parser import HTMLParser

from ..core.contracts import RawMessage
from ..core.io import read_capped
from ..core.rss_subscriptions import source_names, subscription_url

log = logging.getLogger("cinedock.rss")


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
            url = subscription_url(source)
            if not url:
                log.warning("订阅 %s 未设置地址，请在管理台填写", source)
                return

            async def emit_current(raw):
                # 拉取期间可能删掉来源或替换地址。旧条目不能按已经变化的来源规则入队。
                if (source in source_names(pipeline.cfg["sources"]) and subscription_url(source) == url):
                    await emit(raw)

            await poll(pipeline.store, emit_current, source, url)
        except Exception as exc:
            log.warning("订阅 %s 拉取失败，稍后重试 (%s)", source, type(exc).__name__)

    while True:
        await asyncio.gather(*(run_one(name) for name in source_names(pipeline.cfg["sources"])))
        await asyncio.sleep(300)
