"""用于离线调试的日志输出。"""
import logging

from ..core.registry import register


@register(kind="provider", ptype="notify")
class ConsoleNotify:
    name = "console"

    async def notify(self, ctx, event):
        logging.getLogger("media_inbox").info("任务 %s %s", ctx.task_id, event)

    async def notice(self, text, **kwargs):
        logging.getLogger("media_inbox").info("%s", text)
