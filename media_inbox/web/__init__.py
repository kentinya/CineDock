"""FastAPI 管理服务，提供任务、配置、网盘、登录、运行状态和日志接口。"""
from .app import create_app, main

__all__ = ["create_app", "main"]
