"""配置：读取、按块保存（带版本号）、校验与测试网络代理。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel

from ..core.config import config_revision


class SectionsPayload(BaseModel):
    revision: str
    sections: dict[str, Any]
    # 只写：服务端校验，不让请求验证错误回显私有订阅地址。
    rss_urls: Any = None


class ConfigPayload(BaseModel):
    config: Any


class ProxyTestPayload(BaseModel):
    url: str
    # 地址与已保存的不同时，已保存的密码不会发过去；需要认证就带上这个地址的密码
    password: str | None = None
    services: list[str] | None = None


def router(service, registry) -> APIRouter:
    api = APIRouter()

    @api.get("/api/config")
    async def get_config():
        config = service.get_config()
        return {
            "config": config,
            "revision": config_revision(config),
            "config_error": service.pipeline.config_error,
            "connections": service.connection_status(),
            "extensions": registry.catalog(config),
            "secrets": service.secret_status(),
            "rss_urls_set": service.rss_urls_set(config),
            # 各目录别名在网盘里的路径（主进程读到后记录），管理台显示目录名不用再查 115
            "save_dir_paths": service.pipeline.dir_paths(),
        }

    @api.patch("/api/config/sections")
    async def save_sections(payload: SectionsPayload):
        result = await service.save_config_sections(payload.sections, payload.revision, rss_urls=payload.rss_urls)
        return {**result, "rss_urls_set": service.rss_urls_set(result["config"])}

    @api.post("/api/config/validate")
    async def validate(payload: ConfigPayload):
        service.check_config(payload.config)
        return {"ok": True}

    @api.post("/api/proxy/test")
    async def test_proxy(payload: ProxyTestPayload):
        return await service.test_proxy(url=payload.url, password=payload.password, services=payload.services)

    return api
