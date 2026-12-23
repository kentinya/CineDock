"""Jellyfin 的系统配置段。API Key 单独保存在 secrets.json。"""
from __future__ import annotations

from typing import Any


DEFAULTS: dict[str, Any] = {"url": "", "library_ids": ""}


def normalize(section: dict[str, Any]) -> None:
    for key in ("url", "library_ids"):
        value = section.get(key, "")
        if type(value) is not str:
            raise ValueError(f"jellyfin.{key} 必须是字符串")
        section[key] = value.strip()
    section["url"] = section["url"].rstrip("/")


SECTIONS = {"jellyfin": (DEFAULTS, normalize)}
