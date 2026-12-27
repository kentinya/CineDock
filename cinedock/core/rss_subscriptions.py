"""RSS 标识与私有订阅地址：配置只保留标识，地址通过密钥文件跨进程读取。"""
from __future__ import annotations

import os
from urllib.parse import urlsplit

from . import secret_store
from .config import RSS_SOURCE_ID, source_bots


def source_names(sources: list[dict]) -> set[str]:
    return {bot.lower() for rule in sources for bot in source_bots(rule) if bot.lower().startswith("rss:")}


def subscription_url(source: str) -> str | None:
    if not RSS_SOURCE_ID.fullmatch(source):
        return None
    # 兼容旧安装。管理台保存的地址优先，迁移后可删除旧环境变量。
    return secret_store.get(source) or os.getenv(f"RSS_{source[4:].upper()}_URL") or None


def validate_url(value: object) -> str:
    if isinstance(value, str):
        url = value.strip()
        if len(url) <= 8192 and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
            try:
                parts = urlsplit(url)
                if parts.scheme in ("http", "https") and parts.hostname:
                    _ = parts.port  # 同时检查端口是否合法
                    return url
            except ValueError:
                pass
    raise ValueError("sources 中的 RSS 订阅地址必须是有效的 HTTP 或 HTTPS URL")
