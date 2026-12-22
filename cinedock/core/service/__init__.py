"""Web 管理服务。"""
from .ai_service import AIServiceMixin
from .base import ConflictError, NotFoundError, parsed_sample
from .overview import OverviewMixin
from .settings import SettingsMixin
from .sources import SourceMixin
from .tasks import TaskOpsMixin

__all__ = ["ManagementService", "ConflictError", "NotFoundError", "parsed_sample"]


class ManagementService(OverviewMixin, TaskOpsMixin, SourceMixin, AIServiceMixin, SettingsMixin):
    """转存任务、来源、AI 识别与连接设置。"""
