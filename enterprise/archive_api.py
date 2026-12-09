"""跨环境大画布流式 ZIP64 导出与分片上传导入网关路由装配层。

全部核心逻辑收口于共享模块 `enterprise/media/archive_stream.py` 与 `enterprise/media/zip64_stream.py`，
本模块仅负责薄装配 HTTP 请求解析、认证鉴权与 StreamingResponse 输出。
"""
from __future__ import annotations

import urllib.parse
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from enterprise import db as edb
from enterprise import interceptors
from enterprise.local_json import read_json
from enterprise.media.archive_stream import (
    ArchiveExportError,
    ArchiveImportError,
    MAX_CHUNK_BYTES,
    cancel_import_session,
    commit_import_session,
    get_import_session,
    init_import_session,
    prepare_portable_canvas_archive,
    write_import_chunk,
)
from enterprise.proxy_transport import read_request_body
from enterprise.media.zip64_stream import ArchiveStreamingResponse


class ArchiveImportInitRequest(BaseModel):
    filename: str = "canvas-archive.zip"
    total_size: int
    mode: str = "new_canvas"
    target_project_id: str = "default"
    target_canvas_id: str = ""
    target_scope: str = "personal"
    target_department_id: str = ""
    expected_archive_sha256: str = ""
    chunk_size: int | None = None
    idempotency_key: str = ""


def _require_user(request: Request) -> dict[str, Any]:
    user = getattr(request.state, "user", None)
    if not isinstance(user, dict) or not (user.get("user_id") or user.get("id")):
        raise HTTPException(status_code=401, detail="未授权，请先登录")
    return user


def _load_canvas_for_export(user: dict[str, Any], canvas_id: str) -> dict[str, Any]:
    cid = str(canvas_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,159}", cid):
        raise HTTPException(status_code=400, detail="画布标识无效")
    if not interceptors.can_access_canvas(user, cid):
        raise HTTPException(status_code=404, detail="画布不存在或无权限访问")
    canvas_path = Path(edb.PATH_ROOTS.DATA_ROOT).resolve() / "canvases" / f"{cid}.json"
    if not canvas_path.is_file():
        raise HTTPException(status_code=404, detail="画布文件不存在")
    try:
        doc = read_json(canvas_path)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"画布文档不可读：{exc}") from None
    if not isinstance(doc, dict):
        raise HTTPException(status_code=503, detail="画布文档格式异常")
    if doc.get("deleted_at"):
        raise HTTPException(status_code=404, detail="画布不存在或已撤下")
    return doc


def create_router() -> APIRouter:
    router = APIRouter(tags=["archive-transfer"])

    @router.get("/api/canvases/{canvas_id}/export-archive")
    async def export_canvas_archive(canvas_id: str, request: Request, preflight: int = 0):
        """跨环境流式 ZIP64 完整导出画布（0 截断、包内 SHA-256 去重、缺失资源返回 409 清单）。"""
        user = _require_user(request)

        def _prepare():
            doc = _load_canvas_for_export(user, canvas_id)
            return prepare_portable_canvas_archive(
                doc,
                canvas_id=canvas_id,
                user=user,
                access_checker=interceptors.can_access_resource,
                upload_root=Path(edb.PATH_ROOTS.UPLOAD_ROOT).resolve(),
            )

        try:
            prepared = await run_in_threadpool(_prepare)
        except ArchiveExportError as exc:
            return JSONResponse(exc.to_payload(), status_code=exc.status_code)

        if int(preflight or 0) == 1:
            return JSONResponse(
                {
                    "ok": True,
                    "filename": prepared.filename,
                    "export_mode": prepared.export_mode,
                    "resource_count": prepared.resource_count,
                    "unique_blob_count": prepared.unique_blob_count,
                    "total_resource_bytes": prepared.total_resource_bytes,
                },
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )

        encoded = urllib.parse.quote(prepared.filename)
        headers = {
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded}",
            "X-Archive-Export-Mode": prepared.export_mode,
            "X-Archive-Resource-Count": str(prepared.resource_count),
            "X-Archive-Unique-Blob-Count": str(prepared.unique_blob_count),
            "Cache-Control": "no-store",
        }
        return ArchiveStreamingResponse(
            prepared.iter_bytes(),
            media_type="application/zip",
            headers=headers,
        )

    @router.post("/api/archive-imports/init")
    async def archive_import_init(payload: ArchiveImportInitRequest, request: Request):
        """初始化或幂等复用跨环境归档分片导入会话。"""
        user = _require_user(request)
        header_idem = str(request.headers.get("idempotency-key") or "").strip()
        idem_key = payload.idempotency_key or header_idem
        try:
            session = await run_in_threadpool(
                init_import_session,
                user,
                filename=payload.filename,
                total_size=payload.total_size,
                mode=payload.mode,
                target_project_id=payload.target_project_id,
                target_canvas_id=payload.target_canvas_id,
                target_scope=payload.target_scope,
                target_department_id=payload.target_department_id,
                expected_archive_sha256=payload.expected_archive_sha256,
                chunk_size=payload.chunk_size,
                idempotency_key=idem_key,
            )
            return JSONResponse(session, status_code=200, headers={"Cache-Control": "no-store"})
        except ArchiveImportError as exc:
            return JSONResponse(exc.to_payload(), status_code=exc.status_code)

    @router.put("/api/archive-imports/{session_id}/chunks/{chunk_index}")
    async def archive_import_put_chunk(session_id: str, chunk_index: int, request: Request):
        """上传并精确校验单个分片（强制 X-Chunk-SHA256 与精确字节长度）。"""
        user = _require_user(request)
        chunk_sha = str(request.headers.get("x-chunk-sha256") or "").strip()
        try:
            body = await read_request_body(request, limit=MAX_CHUNK_BYTES)
        except HTTPException as exc:
            if exc.status_code == 413:
                return JSONResponse(
                    {"error": f"分片大小超过上限 {MAX_CHUNK_BYTES} 字节", "code": "ARCHIVE_CHUNK_TOO_LARGE"},
                    status_code=413,
                )
            raise
        try:
            session = await run_in_threadpool(
                write_import_chunk,
                user,
                session_id=session_id,
                chunk_index=chunk_index,
                chunk_bytes=body,
                chunk_sha256=chunk_sha,
            )
            return JSONResponse(session, status_code=200, headers={"Cache-Control": "no-store"})
        except ArchiveImportError as exc:
            return JSONResponse(exc.to_payload(), status_code=exc.status_code)

    @router.post("/api/archive-imports/{session_id}/commit")
    async def archive_import_commit(session_id: str, request: Request, wait_seconds: float = 0.5):
        """提交导入会话（执行二次鉴权、流式 CAS 去重入库与不可逆 finalizing 写盘）。"""
        user = _require_user(request)
        bounded_wait = max(0.0, min(5.0, float(wait_seconds or 0.0)))
        try:
            status_code, session = await run_in_threadpool(
                commit_import_session,
                user,
                session_id=session_id,
                wait_seconds=bounded_wait,
            )
            return JSONResponse(session, status_code=status_code, headers={"Cache-Control": "no-store"})
        except ArchiveImportError as exc:
            return JSONResponse(exc.to_payload(), status_code=exc.status_code)

    @router.get("/api/archive-imports/{session_id}")
    async def archive_import_status(session_id: str, request: Request):
        """查询导入会话实时状态与进度。"""
        user = _require_user(request)
        try:
            session = await run_in_threadpool(get_import_session, user, session_id=session_id)
            return JSONResponse(session, status_code=200, headers={"Cache-Control": "no-store"})
        except ArchiveImportError as exc:
            return JSONResponse(exc.to_payload(), status_code=exc.status_code)

    @router.delete("/api/archive-imports/{session_id}")
    async def archive_import_cancel(session_id: str, request: Request):
        """取消导入会话（遵守 v2.2 不可逆 finalizing 屏障与协作排空协议）。"""
        user = _require_user(request)
        try:
            status_code, session = await run_in_threadpool(
                cancel_import_session,
                user,
                session_id=session_id,
            )
            return JSONResponse(session, status_code=status_code, headers={"Cache-Control": "no-store"})
        except ArchiveImportError as exc:
            return JSONResponse(exc.to_payload(), status_code=exc.status_code)

    return router
