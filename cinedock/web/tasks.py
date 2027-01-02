"""任务：列表、详情与人工操作（批准、忽略、重试、重新识别、核验转存、修正识别）。"""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field, StrictInt

from ..core.file_selection import MAX_FILE_COVERAGE, MAX_RENAME_BYTES, MAX_SELECTED_FILES


class ActionPayload(BaseModel):
    save_dir_alias: str | None = None
    approval_round: int | None = None  # 绑定当前审批轮次，拒绝过时重试/旧卡片回调


class ParsePatchPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


class FileChoice(BaseModel):
    id: str = Field(min_length=1, max_length=256)
    pairs: list[tuple[StrictInt, StrictInt]] = Field(max_length=MAX_FILE_COVERAGE)
    rename_to: str | None = Field(default=None, min_length=1, max_length=MAX_RENAME_BYTES)


class FileSelectionPayload(BaseModel):
    version: StrictInt = Field(ge=1)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    files: list[FileChoice] = Field(min_length=1, max_length=MAX_SELECTED_FILES)


class RetentionPayload(BaseModel):
    version: StrictInt = Field(ge=1)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class BatchPayload(BaseModel):
    task_ids: list[str] = Field(default_factory=list)
    action: Literal["approve", "reject", "retry", "reparse"]
    save_dir_alias: str | None = None  # 仅 approve：统一改投到该目录


def router(service) -> APIRouter:
    api = APIRouter()

    @api.get("/api/tasks")
    async def tasks(state: str | None = None, source: str | None = None, query: str | None = None,
                    limit: int = Query(default=100, ge=1, le=500), offset: int = Query(default=0, ge=0)):
        return {"items": service.list_tasks(state=state, source=source, query=query, limit=limit, offset=offset)}

    @api.post("/api/tasks/batch")
    async def batch(payload: BatchPayload):
        results = await service.bulk(payload.action, payload.task_ids, save_dir_alias=payload.save_dir_alias)
        return {"done": sum(1 for item in results if item["ok"]),
                "failed": [{"task_id": item["task_id"], "error": item["error"]} for item in results if not item["ok"]]}

    @api.get("/api/tasks/{task_id}")
    async def task_detail(task_id: str):
        return service.get_task(task_id)

    @api.post("/api/tasks/{task_id}/approve")
    async def approve(task_id: str, payload: ActionPayload | None = None):
        await service.approve(task_id, save_dir_alias=payload.save_dir_alias if payload else None,
                              approval_round=payload.approval_round if payload else None)
        return {"ok": True}

    @api.post("/api/tasks/{task_id}/reject")
    async def reject(task_id: str):
        await service.reject(task_id)
        return {"ok": True}

    @api.post("/api/tasks/{task_id}/retry")
    async def retry(task_id: str):
        await service.retry(task_id)
        return {"ok": True}

    @api.post("/api/tasks/{task_id}/reparse")
    async def reparse(task_id: str):
        await service.reparse(task_id)
        return {"ok": True}

    @api.post("/api/tasks/{task_id}/accept-partial")
    async def accept_partial(task_id: str):
        await service.accept_partial_transfer(task_id)
        return {"ok": True}

    @api.get("/api/tasks/{task_id}/confirm-retain")
    async def preview_retention(task_id: str):
        return await service.preview_retention(task_id)

    @api.post("/api/tasks/{task_id}/confirm-retain")
    async def queue_retention(task_id: str, payload: RetentionPayload):
        service.queue_retention(task_id, version=payload.version, revision=payload.revision)
        return {"ok": True}

    @api.post("/api/tasks/{task_id}/abandon")
    async def abandon(task_id: str):
        await service.abandon_transfer(task_id)
        return {"ok": True}

    @api.post("/api/tasks/{task_id}/reconcile")
    async def reconcile(task_id: str):
        await service.reconcile_transfer(task_id)
        return {"ok": True}

    @api.get("/api/tasks/{task_id}/files")
    async def review_files(task_id: str):
        return await service.review_files(task_id)

    @api.post("/api/tasks/{task_id}/files")
    async def queue_files(task_id: str, payload: FileSelectionPayload):
        service.queue_file_selection(task_id, version=payload.version, revision=payload.revision,
                                   files=[file.model_dump(mode="json", exclude_none=True) for file in payload.files])
        return {"ok": True}

    @api.patch("/api/tasks/{task_id}/parsed")
    async def patch_parsed(task_id: str, payload: ParsePatchPayload):
        return await service.correct_parsed(task_id, payload.values)

    return api
