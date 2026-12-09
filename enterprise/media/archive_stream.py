"""跨环境大画布 / 工作流分片上传导入与 v2.2 故障恢复状态机。

严格落实 v2.2 架构设计契约：
1. 生产默认配额：16 MiB 分片、8 GiB 单包上传、12 GiB 总展开 + 双分区磁盘动态封顶与 507 预留保护、
   并发会话配额、每片强制 X-Chunk-SHA256 与精确字节长度校验；
2. 零二次整包拼装：按会话写锁以精确字节偏移写入 `CACHE_ROOT/archive_imports/<sid>/archive.zip`；
3. 不可逆提交屏障 `finalizing` + 不可抹除取消意图 `cancel_requested_at`：
   - 写画布 JSON 前在 `BEGIN IMMEDIATE` 原子执行 `committing -> finalizing`（条件 `cancel_requested_at IS NULL`）；
   - 跨过 `finalizing` 屏障后，`DELETE` 一律返回 `409`（`ARCHIVE_IMPORT_FINALIZING_NON_CANCELLABLE` 或
     `ARCHIVE_IMPORT_ALREADY_COMPLETED`），杜绝「先报告取消、重启后又完成」；
   - `committing` 中途取消经 `cancelling` 协作停止 worker 并释放全部句柄后再清暂存转 `aborted`；
   - 进程崩溃重启严格分状态收敛：`cancelling` 保留 `cancel_requested_at` 直接清暂存转 `aborted`；
     仅 `finalizing` 且无取消意图且画布已原子落盘时走 Finalize-Only（0 重复画布）；
4. 全链路复用 `enterprise.media.ingest` 写入不可变 `.blobs/`（二次导入 0 新增占盘），绝不物理删除业务媒体；
5. 同时兼容 v2 ZIP64 归档、历史旧版 `canvas.json + resources-manifest.json` ZIP、历史 `workflow.json` ZIP 与纯 JSON。
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
import zipfile
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from enterprise import db as edb
from enterprise.local_json import atomic_write_json, document_lock, read_json
from enterprise.media.drivers import LocalCasDriver, stripe_lock
from enterprise.media.ingest import ingest_media_stream
from enterprise.media.paths import (
    has_unsafe_media_path_segment,
    is_forbidden_blob_url,
    normalize_extension,
    normalize_media_logical_url,
)
from enterprise.media.zip64_stream import (
    EXPORT_MODE_IN_SITE_REFERENCE,
    EXPORT_MODE_PORTABLE_FULL,
    IN_SITE_REFERENCE_LABEL,
    IN_SITE_REFERENCE_NOTICE,
    ArchiveExportError,
    PreparedArchiveExport,
    Zip64StreamEntry,
    build_in_site_reference_workflow,
    collect_archive_media_urls,
    iter_zip64_stream,
    preflight_export_resources,
    prepare_portable_canvas_archive,
    prepare_portable_workflow_archive,
    sanitize_archive_filename,
    strip_ephemeral_export_state,
)
from enterprise.migrations.media_cas_v6 import is_media_cas_schema_ready
from enterprise.policies import workspace_scope as ws_scope

# ── 默认配额常量（§5.3） ──────────────────────────────────

MIN_CHUNK_BYTES = 1 * 1024 * 1024          # 1 MiB（Schema CHECK 下限）
DEFAULT_CHUNK_BYTES = 16 * 1024 * 1024     # 16 MiB（候选生产默认值）
MAX_CHUNK_BYTES = 32 * 1024 * 1024         # 32 MiB（Schema CHECK 上限）
MAX_CHUNKS_PER_SESSION = 8192              # Schema CHECK 上限

DEFAULT_MAX_ARCHIVE_IMPORT_BYTES = 8 * 1024 * 1024 * 1024    # 8 GiB（覆盖 4.83 GB 真实大包）
DEFAULT_MAX_ARCHIVE_UNPACK_BYTES = 12 * 1024 * 1024 * 1024   # 12 GiB
DEFAULT_MAX_STAGING_TOTAL_BYTES = 16 * 1024 * 1024 * 1024    # 16 GiB
DEFAULT_MIN_RESERVE_FLOOR_BYTES = 10 * 1024 * 1024 * 1024    # 10 GiB
DEFAULT_MIN_RESERVE_CEIL_BYTES = 20 * 1024 * 1024 * 1024     # 20 GiB（大盘 10% 上限保护）
DEFAULT_MAX_CONCURRENT_PER_USER = 1
DEFAULT_MAX_CONCURRENT_GLOBAL = 3
DEFAULT_SESSION_TTL_SECONDS = 86400

MAX_ARCHIVE_ENTRIES = 20000
MAX_JSON_ENTRY_BYTES = 64 * 1024 * 1024
MAX_MEDIA_COMPRESSION_RATIO = 100
MAX_JSON_COMPRESSION_RATIO = 1000
_CANCEL_CHECK_STEP_BYTES = 1 * 1024 * 1024  # 每 1 MiB 媒体流检查一次协作取消信号

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,159}$")
_ACTIVE_STATUSES = ("uploading", "interrupted", "committing", "cancelling", "finalizing")
_VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov", ".m4v", ".avi", ".mkv"})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
_AUDIO_EXTS = frozenset({".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"})


class ArchiveImportError(Exception):
    """跨环境分片导入领域异常（携带稳定 HTTP 状态码、错误码与附加载荷）。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)
        self.extra = dict(extra or {})

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": self.message,
            "code": self.code,
        }
        payload.update(self.extra)
        return payload


class _ImportCancelled(Exception):
    """内部协作取消信号（仅在 Step ② / ③a 检查点触发）。"""


@dataclass(frozen=True)
class ArchiveQuotaConfig:
    """跨环境分片导入动态配额配置（每次调用实时读取环境变量，方便运维与测试注入）。"""

    chunk_bytes: int
    max_import_bytes: int
    max_unpack_bytes: int
    min_disk_reserve_override: int | None
    max_concurrent_per_user: int
    max_concurrent_global: int
    session_ttl_seconds: int


def _env_int(name: str, default: int | None, *, minimum: int | None = None, maximum: int | None = None) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except ValueError:
        return default
    if minimum is not None:
        val = max(minimum, val)
    if maximum is not None:
        val = min(maximum, val)
    return val


def load_quota_config() -> ArchiveQuotaConfig:
    """加载当前生效的跨环境归档导入配额参数。"""
    chunk_bytes = _env_int("ICE_ARCHIVE_CHUNK_BYTES", DEFAULT_CHUNK_BYTES, minimum=MIN_CHUNK_BYTES, maximum=MAX_CHUNK_BYTES)
    max_import = _env_int("ICE_MAX_ARCHIVE_IMPORT_BYTES", DEFAULT_MAX_ARCHIVE_IMPORT_BYTES, minimum=MIN_CHUNK_BYTES)
    max_unpack = _env_int("ICE_MAX_ARCHIVE_UNPACK_BYTES", DEFAULT_MAX_ARCHIVE_UNPACK_BYTES, minimum=MIN_CHUNK_BYTES)
    reserve_override = _env_int("ICE_MIN_DISK_RESERVE_BYTES", None, minimum=0)
    per_user = _env_int("ICE_MAX_CONCURRENT_IMPORTS_PER_USER", DEFAULT_MAX_CONCURRENT_PER_USER, minimum=1, maximum=32)
    global_cap = _env_int("ICE_MAX_CONCURRENT_IMPORTS_GLOBAL", DEFAULT_MAX_CONCURRENT_GLOBAL, minimum=1, maximum=64)
    ttl = _env_int("ICE_ARCHIVE_SESSION_TTL_SECONDS", DEFAULT_SESSION_TTL_SECONDS, minimum=60, maximum=7 * 86400)
    return ArchiveQuotaConfig(
        chunk_bytes=int(chunk_bytes or DEFAULT_CHUNK_BYTES),
        max_import_bytes=int(max_import or DEFAULT_MAX_ARCHIVE_IMPORT_BYTES),
        max_unpack_bytes=int(max_unpack or DEFAULT_MAX_ARCHIVE_UNPACK_BYTES),
        min_disk_reserve_override=reserve_override,
        max_concurrent_per_user=int(per_user or DEFAULT_MAX_CONCURRENT_PER_USER),
        max_concurrent_global=int(global_cap or DEFAULT_MAX_CONCURRENT_GLOBAL),
        session_ttl_seconds=int(ttl or DEFAULT_SESSION_TTL_SECONDS),
    )


def _disk_usage(path: Path):
    target = path
    while not target.exists() and target.parent != target:
        target = target.parent
    return shutil.disk_usage(target)


def _partition_reserve_bytes(total_bytes: int, cfg: ArchiveQuotaConfig) -> int:
    if cfg.min_disk_reserve_override is not None:
        return cfg.min_disk_reserve_override
    ten_pct = int(total_bytes * 0.10)
    return max(DEFAULT_MIN_RESERVE_FLOOR_BYTES, min(DEFAULT_MIN_RESERVE_CEIL_BYTES, ten_pct))


def evaluate_storage_quota(
    required_bytes: int,
    *,
    cache_root: Path,
    upload_root: Path,
    active_reserved_bytes: int = 0,
    already_staged: bool = False,
    cfg: ArchiveQuotaConfig | None = None,
    disk_usage_fn: Callable[[Path], Any] | None = None,
) -> dict[str, int]:
    """核验静态体积上限、双分区预留空间、动态可用封顶与全局暂存总配额。

    参数 `already_staged=True` 用于 `commit` 阶段：此时 `archive.zip` 已完整写入 `CACHE_ROOT`，
    避免对同一份已落盘暂存包重复扣减双倍空闲配额造成 100% 上传完成后的误报 507。
    """
    conf = cfg or load_quota_config()
    usage_fn = disk_usage_fn or _disk_usage
    req = int(required_bytes)

    if req <= 0:
        raise ArchiveImportError(400, "ARCHIVE_IMPORT_INVALID_SIZE", "归档文件大小无效")
    if req > conf.max_import_bytes:
        raise ArchiveImportError(
            413,
            "ARCHIVE_IMPORT_TOO_LARGE",
            f"归档体积 {req} 字节超过单包上限 {conf.max_import_bytes} 字节。",
            extra={"max_import_bytes": conf.max_import_bytes},
        )

    cache_usage = usage_fn(cache_root)
    upload_usage = usage_fn(upload_root)
    cache_reserve = _partition_reserve_bytes(int(cache_usage.total), conf)
    upload_reserve = _partition_reserve_bytes(int(upload_usage.total), conf)

    if already_staged:
        cache_effective = conf.max_import_bytes if int(cache_usage.free) >= cache_reserve else 0
        upload_effective = min(conf.max_import_bytes, max(0, int(upload_usage.free) - upload_reserve))
        effective_max = min(cache_effective, upload_effective)
        insufficient = (
            int(cache_usage.free) < cache_reserve
            or int(upload_usage.free) < req + upload_reserve
            or req > effective_max
        )
    else:
        cache_effective = min(conf.max_import_bytes, max(0, (int(cache_usage.free) - cache_reserve) // 2))
        upload_effective = min(conf.max_import_bytes, max(0, (int(upload_usage.free) - upload_reserve) // 2))
        effective_max = min(cache_effective, upload_effective)
        insufficient = (
            int(cache_usage.free) < req * 2 + cache_reserve
            or int(upload_usage.free) < req * 2 + upload_reserve
            or req > effective_max
        )

    if insufficient:
        raise ArchiveImportError(
            507,
            "ARCHIVE_IMPORT_INSUFFICIENT_STORAGE",
            "宿主机缓存或媒体分区可用磁盘空间不足，已拒绝本次归档导入以保护系统稳定。",
            extra={
                "effective_max_bytes": effective_max,
                "cache_free_bytes": int(cache_usage.free),
                "upload_free_bytes": int(upload_usage.free),
                "cache_reserve_bytes": cache_reserve,
                "upload_reserve_bytes": upload_reserve,
            },
        )

    staging_cap = min(DEFAULT_MAX_STAGING_TOTAL_BYTES, int(int(cache_usage.free) * 0.25))
    if not already_staged and active_reserved_bytes + req > staging_cap:
        raise ArchiveImportError(
            507,
            "ARCHIVE_IMPORT_STAGING_QUOTA_EXCEEDED",
            "当前全局导入暂存区配额已满，请等待其他导入完成或取消后再试。",
            extra={
                "staging_cap_bytes": staging_cap,
                "active_reserved_bytes": active_reserved_bytes,
            },
        )

    effective_unpack_max = min(conf.max_unpack_bytes, max(req, int(upload_usage.free) - upload_reserve))
    return {
        "effective_max_bytes": effective_max,
        "effective_unpack_max": effective_unpack_max,
        "staging_cap_bytes": staging_cap,
        "cache_free_bytes": int(cache_usage.free),
        "upload_free_bytes": int(upload_usage.free),
    }


# ── 运行态并发与进程内 worker 注册表 ──────────────────────


@dataclass
class _CommitWorkerState:
    cancel_event: threading.Event
    done_event: threading.Event
    thread: threading.Thread | None = None


_WORKERS_LOCK = threading.Lock()
_ACTIVE_COMMIT_WORKERS: dict[str, _CommitWorkerState] = {}
_CHUNK_LOCKS_GUARD = threading.Lock()
_SESSION_CHUNK_LOCKS: dict[str, threading.Lock] = {}
_STORAGE_WRITE_LOCK = threading.Lock()


@contextmanager
def _archive_storage_write_budget(
    cache_root: Path,
    upload_root: Path,
    required_bytes: int,
    *,
    target: str = "upload",
    cancel_event: threading.Event | None = None,
):
    """Serialize actual archive writes across processes and preserve disk reserve.

    Deduplication reads need no lease. The caller holds this lease until newly
    written bytes are visible to disk_usage, so another writer cannot spend the
    same free bytes. Both cache and media writers use the same sidecar lock.
    """
    while not _STORAGE_WRITE_LOCK.acquire(timeout=0.1):
        if cancel_event is not None and cancel_event.is_set():
            raise _ImportCancelled()
    stack = ExitStack()
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise _ImportCancelled()
            try:
                stack.enter_context(document_lock(_staging_root(cache_root) / ".storage-budget", timeout=0.1))
                break
            except TimeoutError:
                continue
        usage = _disk_usage(cache_root if target == "cache" else upload_root)
        reserve = _partition_reserve_bytes(int(usage.total), load_quota_config())
        if int(usage.free) - max(0, int(required_bytes)) < reserve:
            raise ArchiveImportError(507, "ARCHIVE_IMPORT_INSUFFICIENT_STORAGE", "归档写入将超出磁盘安全预留，已停止导入")
        yield
    finally:
        stack.close()
        _STORAGE_WRITE_LOCK.release()


def _chunk_lock(session_id: str) -> threading.Lock:
    with _CHUNK_LOCKS_GUARD:
        lock = _SESSION_CHUNK_LOCKS.get(session_id)
        if lock is None:
            lock = threading.Lock()
            _SESSION_CHUNK_LOCKS[session_id] = lock
        return lock


def _drop_chunk_lock(session_id: str) -> None:
    with _CHUNK_LOCKS_GUARD:
        _SESSION_CHUNK_LOCKS.pop(session_id, None)


def _staging_root(cache_root: Path) -> Path:
    return cache_root.resolve() / "archive_imports"


def _staging_dir_for(cache_root: Path, session_id: str) -> Path:
    safe_sid = re.sub(r"[^A-Za-z0-9_-]", "", str(session_id or ""))
    if not safe_sid:
        raise ArchiveImportError(400, "ARCHIVE_IMPORT_SESSION_INVALID", "导入会话标识无效")
    return _staging_root(cache_root) / safe_sid


def _safe_cleanup_staging(cache_root: Path, session_id: str) -> None:
    """安全删除指定导入会话在 `CACHE_ROOT/archive_imports/<sid>` 下的临时暂存目录（绝不触碰业务媒体）。"""
    base = _staging_root(cache_root)
    target = _staging_dir_for(cache_root, session_id)
    try:
        resolved_base = base.resolve()
        resolved_target = target.resolve()
        if resolved_target == resolved_base or resolved_base not in resolved_target.parents:
            return
    except OSError:
        return
    for attempt in range(5):
        if not resolved_target.is_dir():
            return
        try:
            shutil.rmtree(resolved_target, ignore_errors=False)
            return
        except OSError:
            if attempt < 4:
                time.sleep(0.05)


def _open_v6_db(db_path: Path | None = None) -> sqlite3.Connection:
    """连接已初始化 Schema v6 的企业数据库；未升级时显式报错 503，绝不静默建表。"""
    resolved_path = Path(db_path) if db_path is not None else Path(edb.resolve_database_path(edb.PATH_ROOTS, edb.DB_PATH))
    if not resolved_path.is_file():
        raise ArchiveImportError(503, "ARCHIVE_IMPORT_SCHEMA_V6_REQUIRED", "企业数据库尚未初始化至 Schema v6")
    conn = sqlite3.connect(str(resolved_path), timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if not is_media_cas_schema_ready(conn):
        conn.close()
        raise ArchiveImportError(503, "ARCHIVE_IMPORT_SCHEMA_V6_REQUIRED", "当前数据库尚未升级至 Schema v6，暂不支持分片归档导入")
    return conn


def _serialize_session_row(row: Mapping[str, Any]) -> dict[str, Any]:
    received_raw = str(row["received_chunks_json"] or "{}")
    try:
        received_map = json.loads(received_raw)
        if not isinstance(received_map, dict):
            received_map = {}
    except json.JSONDecodeError:
        received_map = {}
    result_raw = str(row["result_json"] or "").strip()
    result_obj = None
    if result_raw:
        try:
            result_obj = json.loads(result_raw)
        except json.JSONDecodeError:
            result_obj = None
    received_indices = sorted(int(k) for k in received_map.keys() if str(k).isdigit())
    return {
        "session_id": str(row["session_id"]),
        "owner_user_id": str(row["owner_user_id"]),
        "idempotency_key": str(row["idempotency_key"] or ""),
        "mode": str(row["mode"]),
        "target_project_id": str(row["target_project_id"] or "default"),
        "target_canvas_id": str(row["target_canvas_id"] or ""),
        "target_scope": str(row["target_scope"] or "personal"),
        "target_department_id": str(row["target_department_id"] or ""),
        "filename": str(row["filename"] or ""),
        "total_size": int(row["total_size"]),
        "expected_archive_sha256": str(row["expected_archive_sha256"] or ""),
        "chunk_size": int(row["chunk_size"]),
        "total_chunks": int(row["total_chunks"]),
        "received_count": len(received_indices),
        "received_chunks": received_indices,
        "reserved_bytes": int(row["reserved_bytes"] or 0),
        "result_canvas_id": str(row["result_canvas_id"] or ""),
        "applied_batch_id": str(row["applied_batch_id"] or ""),
        "status": str(row["status"]),
        "cancel_requested_at": row["cancel_requested_at"],
        "cancel_requested_by": str(row["cancel_requested_by"] or ""),
        "result": result_obj,
        "error_code": str(row["error_code"] or ""),
        "error_message": str(row["error_message"] or ""),
        "expires_at": int(row["expires_at"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


# ── 实时二次权限复核（E3） ──────────────────────────────────


def _load_live_user(user_id: str) -> dict[str, Any] | None:
    """从企业数据库实时加载账号状态（绝不依赖过期会话快照）。"""
    uid = str(user_id or "").strip()
    if not uid:
        return None
    record = edb.get_user_by_id(uid)
    if not record:
        return None
    return {
        "id": str(record["id"]),
        "user_id": str(record["id"]),
        "username": str(record.get("username") or ""),
        "display_name": str(record.get("display_name") or ""),
        "is_admin": bool(record.get("is_admin")),
        "role": str(record.get("role") or ("admin" if record.get("is_admin") else "user")),
        "auth_version": int(record.get("auth_version") or 1),
        "is_active": int(record.get("is_active") if record.get("is_active") is not None else 1),
    }


def _verify_live_import_permission(
    owner_user_id: str,
    *,
    mode: str,
    target_project_id: str,
    target_canvas_id: str,
    target_scope: str,
    target_department_id: str,
    data_root: Path,
) -> tuple[dict[str, Any], str, str]:
    """实时查询数据库复核操作者是否仍为启用态且对目标空间／项目／画布拥有写权限。"""
    from enterprise import interceptors

    live_user = _load_live_user(owner_user_id)
    if not live_user or int(live_user.get("is_active") or 0) != 1:
        raise ArchiveImportError(401, "ARCHIVE_IMPORT_USER_INACTIVE", "当前账号已停用或不存在，已中止导入")

    actor = ws_scope.resolve_actor_context(live_user)
    if not actor.is_active:
        raise ArchiveImportError(401, "ARCHIVE_IMPORT_USER_INACTIVE", "当前账号已停用，已中止导入")

    if mode == "new_canvas":
        try:
            eff_scope, eff_dept = ws_scope.resolve_target_scope(
                actor,
                target_scope or "personal",
                target_department_id or "",
                action="append_archive",
            )
        except ws_scope.WorkspaceScopeError as exc:
            raise ArchiveImportError(exc.status_code, str(exc.code or "ARCHIVE_IMPORT_SCOPE_DENIED"), exc.message) from None

        proj = str(target_project_id or "default").strip() or "default"
        if proj != "default" and not interceptors.can_access_project(live_user, proj):
            raise ArchiveImportError(403, "ARCHIVE_IMPORT_PROJECT_DENIED", "无权向目标项目导入画布")
        if proj != "default" and ws_scope.is_v5_ready():
            pmeta = ws_scope.get_project_scope(proj)
            if (pmeta.scope, pmeta.department_id or "") != (eff_scope, eff_dept) or not ws_scope.can_write(actor, pmeta, action="append_archive"):
                raise ArchiveImportError(403, "ARCHIVE_IMPORT_PROJECT_DENIED", "目标项目当前不可写入")
        return live_user, eff_scope, eff_dept

    if mode == "append_workflow":
        cid = str(target_canvas_id or "").strip()
        if not cid or not _SAFE_ID_RE.fullmatch(cid):
            raise ArchiveImportError(400, "ARCHIVE_IMPORT_CANVAS_REQUIRED", "追加导入必须指定有效的目标画布标识")
        canvas_file = data_root / "canvases" / f"{cid}.json"
        if not canvas_file.is_file():
            raise ArchiveImportError(404, "ARCHIVE_IMPORT_CANVAS_NOT_FOUND", "目标画布不存在")
        if not interceptors.can_access_canvas(live_user, cid):
            raise ArchiveImportError(403, "ARCHIVE_IMPORT_CANVAS_DENIED", "无权访问目标画布")
        cmeta = ws_scope.get_canvas_scope(cid)
        if not ws_scope.can_write(actor, cmeta, action="edit"):
            raise ArchiveImportError(403, "ARCHIVE_IMPORT_CANVAS_READONLY", "目标画布当前为只读状态，禁止追加写入")
        target = read_json(canvas_file)
        if not isinstance(target, dict) or target.get("deleted_at"):
            raise ArchiveImportError(404, "ARCHIVE_IMPORT_CANVAS_NOT_FOUND", "目标画布不存在")
        return live_user, cmeta.scope, cmeta.department_id

    raise ArchiveImportError(400, "ARCHIVE_IMPORT_INVALID_MODE", "不支持的导入模式")


# ── 分片会话初始化（init） ──────────────────────────────────


def _cleanup_expired_import_sessions(cache_root: Path, now: int) -> None:
    """Release expired idle reservations only after their staging is removed."""
    conn = _open_v6_db()
    try:
        expired = conn.execute(
            "SELECT session_id FROM archive_import_sessions WHERE status IN ('uploading', 'interrupted') AND expires_at < ?",
            (now,),
        ).fetchall()
    finally:
        conn.close()
    for item in expired:
        sid = str(item["session_id"])
        with _chunk_lock(sid):
            conn = _open_v6_db()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT status, expires_at FROM archive_import_sessions WHERE session_id = ?", (sid,)).fetchone()
                if row is None or str(row["status"]) not in {"uploading", "interrupted"} or int(row["expires_at"]) >= now:
                    conn.rollback()
                    continue
                _safe_cleanup_staging(cache_root, sid)
                if _staging_dir_for(cache_root, sid).exists():
                    conn.rollback()
                    continue
                conn.execute(
                    "UPDATE archive_import_sessions SET status = 'aborted', error_code = 'ARCHIVE_IMPORT_EXPIRED', error_message = '导入会话已过期并清理暂存', updated_at = ? WHERE session_id = ?",
                    (now, sid),
                )
                conn.commit()
                _drop_chunk_lock(sid)
            finally:
                conn.close()


def init_import_session(
    user: Mapping[str, Any],
    *,
    filename: str,
    total_size: int,
    mode: str = "new_canvas",
    target_project_id: str = "default",
    target_canvas_id: str = "",
    target_scope: str = "personal",
    target_department_id: str = "",
    expected_archive_sha256: str = "",
    chunk_size: int | None = None,
    idempotency_key: str = "",
    disk_usage_fn: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """初始化或幂等复用跨环境分片上传导入会话。"""
    owner_user_id = str(user.get("user_id") or user.get("id") or "").strip()
    if not owner_user_id:
        raise ArchiveImportError(401, "ARCHIVE_IMPORT_UNAUTHORIZED", "请先登录后再导入归档")

    norm_mode = str(mode or "new_canvas").strip().lower()
    if norm_mode not in {"new_canvas", "append_workflow"}:
        raise ArchiveImportError(400, "ARCHIVE_IMPORT_INVALID_MODE", "mode 仅支持 new_canvas 或 append_workflow")

    safe_filename = sanitize_archive_filename(filename or "archive.zip", "archive.zip")
    norm_sha = str(expected_archive_sha256 or "").strip().lower()
    if norm_sha and not _SHA256_RE.fullmatch(norm_sha):
        raise ArchiveImportError(400, "ARCHIVE_IMPORT_INVALID_SHA256", "expected_archive_sha256 必须为 64 位小写 SHA-256")
    norm_idem = str(idempotency_key or "").strip()[:120]

    cfg = load_quota_config()
    eff_chunk_size = int(chunk_size) if chunk_size is not None else cfg.chunk_bytes
    if eff_chunk_size < MIN_CHUNK_BYTES or eff_chunk_size > MAX_CHUNK_BYTES:
        raise ArchiveImportError(
            400,
            "ARCHIVE_IMPORT_INVALID_CHUNK_SIZE",
            f"分片大小必须在 {MIN_CHUNK_BYTES} 至 {MAX_CHUNK_BYTES} 字节之间。",
        )

    size_int = int(total_size or 0)
    if size_int <= 0:
        raise ArchiveImportError(400, "ARCHIVE_IMPORT_INVALID_SIZE", "归档体积必须大于 0")
    total_chunks = int(math.ceil(size_int / eff_chunk_size))
    if total_chunks <= 0 or total_chunks > MAX_CHUNKS_PER_SESSION:
        raise ArchiveImportError(
            413,
            "ARCHIVE_IMPORT_TOO_MANY_CHUNKS",
            f"分片数 {total_chunks} 超出单会话上限 {MAX_CHUNKS_PER_SESSION}。",
        )

    data_root = Path(edb.PATH_ROOTS.DATA_ROOT).resolve()
    cache_root = Path(edb.PATH_ROOTS.CACHE_ROOT).resolve()
    upload_root = Path(edb.PATH_ROOTS.UPLOAD_ROOT).resolve()

    _, eff_scope, eff_dept = _verify_live_import_permission(
        owner_user_id,
        mode=norm_mode,
        target_project_id=target_project_id,
        target_canvas_id=target_canvas_id,
        target_scope=target_scope,
        target_department_id=target_department_id,
        data_root=data_root,
    )

    _cleanup_expired_import_sessions(cache_root, int(time.time()))
    conn = _open_v6_db()
    try:
        now = int(time.time())
        conn.execute("BEGIN IMMEDIATE")

        # 1. 幂等键检查：命中同用户已有会话时直接校验参数并返回（支持断点续传）
        if norm_idem:
            existing = conn.execute(
                "SELECT * FROM archive_import_sessions WHERE owner_user_id = ? AND idempotency_key = ?",
                (owner_user_id, norm_idem),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["mode"]) != norm_mode
                    or int(existing["total_size"]) != size_int
                    or str(existing["expected_archive_sha256"] or "") != norm_sha
                    or str(existing["target_project_id"] or "default") != (str(target_project_id or "default").strip() or "default")
                    or str(existing["target_canvas_id"] or "") != str(target_canvas_id or "").strip()
                    or str(existing["target_scope"] or "personal") != eff_scope
                    or str(existing["target_department_id"] or "") != eff_dept
                    or int(existing["chunk_size"]) != eff_chunk_size
                    or str(existing["filename"] or "") != safe_filename
                ):
                    conn.rollback()
                    raise ArchiveImportError(
                        409,
                        "ARCHIVE_IMPORT_IDEMPOTENCY_CONFLICT",
                        "相同 Idempotency-Key 已被用于不同参数的导入会话。",
                    )
                conn.commit()
                return _serialize_session_row(existing)

        # Retained staging and live workers keep their quota, even past TTL.
        placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)
        user_active = conn.execute(
            f"SELECT count(*) FROM archive_import_sessions WHERE owner_user_id = ? AND status IN ({placeholders})",
            (owner_user_id, *_ACTIVE_STATUSES),
        ).fetchone()[0]
        if int(user_active) >= cfg.max_concurrent_per_user:
            conn.rollback()
            raise ArchiveImportError(
                429,
                "ARCHIVE_IMPORT_USER_CONCURRENCY_LIMIT",
                f"当前账号已有 {user_active} 个进行中的导入会话，请等待完成或取消后再试。",
            )

        global_active_row = conn.execute(
            f"SELECT count(*) AS cnt, COALESCE(SUM(reserved_bytes), 0) AS total_res FROM archive_import_sessions WHERE status IN ({placeholders})",
            _ACTIVE_STATUSES,
        ).fetchone()
        if int(global_active_row["cnt"]) >= cfg.max_concurrent_global:
            conn.rollback()
            raise ArchiveImportError(
                429,
                "ARCHIVE_IMPORT_GLOBAL_CONCURRENCY_LIMIT",
                "全站并发导入任务数已达上限，请稍后再试。",
            )
        active_reserved = int(global_active_row["total_res"] or 0)

        # 3. 静态上限 + 双分区磁盘预留 + 动态封顶 + 全局暂存上限检查
        quota_info = evaluate_storage_quota(
            size_int,
            cache_root=cache_root,
            upload_root=upload_root,
            active_reserved_bytes=active_reserved,
            cfg=cfg,
            disk_usage_fn=disk_usage_fn,
        )

        session_id = f"imp_{uuid.uuid4().hex[:24]}"
        temp_rel_dir = f"archive_imports/{session_id}"
        staging_dir = _staging_dir_for(cache_root, session_id)
        staging_dir.mkdir(parents=True, exist_ok=True)
        expires_at = now + cfg.session_ttl_seconds

        conn.execute(
            """
            INSERT INTO archive_import_sessions (
                session_id, owner_user_id, idempotency_key, mode,
                target_project_id, target_canvas_id, target_scope, target_department_id,
                filename, total_size, expected_archive_sha256, chunk_size, total_chunks,
                received_chunks_json, reserved_bytes, result_canvas_id, applied_batch_id,
                status, cancel_requested_at, cancel_requested_by, temp_rel_dir,
                result_json, error_code, error_message, expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, '', '', 'uploading', NULL, '', ?, '', '', '', ?, ?, ?)
            """,
            (
                session_id,
                owner_user_id,
                norm_idem,
                norm_mode,
                str(target_project_id or "default").strip() or "default",
                str(target_canvas_id or "").strip(),
                eff_scope,
                eff_dept,
                safe_filename,
                size_int,
                norm_sha,
                eff_chunk_size,
                total_chunks,
                size_int,
                temp_rel_dir,
                expires_at,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM archive_import_sessions WHERE session_id = ?", (session_id,)).fetchone()
        conn.commit()
        payload = _serialize_session_row(row)
        payload["quota"] = quota_info
        return payload
    except Exception:
        if conn.in_transaction:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


# ── 分片精确校验与随机偏移写入（PUT chunk） ────────────────


def write_import_chunk(
    user: Mapping[str, Any],
    *,
    session_id: str,
    chunk_index: int,
    chunk_bytes: bytes,
    chunk_sha256: str,
) -> dict[str, Any]:
    """接收并精确校验单个分片，按偏移直接落盘至 `archive.zip`（零二次整包拼装）。"""
    owner_user_id = str(user.get("user_id") or user.get("id") or "").strip()
    if not owner_user_id:
        raise ArchiveImportError(401, "ARCHIVE_IMPORT_UNAUTHORIZED", "请先登录后再上传分片")

    expected_sha = str(chunk_sha256 or "").strip().lower()
    if not _SHA256_RE.fullmatch(expected_sha):
        raise ArchiveImportError(400, "ARCHIVE_CHUNK_SHA256_REQUIRED", "必须提供合法的 64 位小写 X-Chunk-SHA256 校验头")

    actual_sha = hashlib.sha256(chunk_bytes).hexdigest()
    if actual_sha != expected_sha:
        raise ArchiveImportError(
            400,
            "ARCHIVE_CHUNK_CHECKSUM_MISMATCH",
            f"分片 #{chunk_index} SHA-256 校验失败，请重传该分片。",
            extra={"expected": expected_sha, "actual": actual_sha},
        )

    cache_root = Path(edb.PATH_ROOTS.CACHE_ROOT).resolve()
    lock = _chunk_lock(session_id)
    with lock:
        conn = _open_v6_db()
        try:
            row = conn.execute("SELECT * FROM archive_import_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None or str(row["owner_user_id"]) != owner_user_id:
                raise ArchiveImportError(404, "ARCHIVE_IMPORT_SESSION_NOT_FOUND", "导入会话不存在或无权访问")
            if str(row["status"]) != "uploading" or row["cancel_requested_at"] is not None:
                raise ArchiveImportError(
                    409,
                    "ARCHIVE_IMPORT_NOT_UPLOADING",
                    f"导入会话当前状态为 {row['status']}，不再接受分片上传。",
                    extra={"status": str(row["status"])},
                )
            now = int(time.time())
            if int(row["expires_at"]) < now:
                raise ArchiveImportError(410, "ARCHIVE_IMPORT_EXPIRED", "导入会话已过期，请重新发起导入")

            total_chunks = int(row["total_chunks"])
            chunk_size = int(row["chunk_size"])
            total_size = int(row["total_size"])
            if chunk_index < 0 or chunk_index >= total_chunks:
                raise ArchiveImportError(400, "ARCHIVE_CHUNK_INDEX_OUT_OF_RANGE", f"分片序号 {chunk_index} 超出范围 0..{total_chunks - 1}")

            expected_len = (
                total_size - (total_chunks - 1) * chunk_size
                if chunk_index == total_chunks - 1
                else chunk_size
            )
            if len(chunk_bytes) != expected_len:
                raise ArchiveImportError(
                    400,
                    "ARCHIVE_CHUNK_SIZE_MISMATCH",
                    f"分片 #{chunk_index} 长度不匹配（期望 {expected_len} 字节，实际 {len(chunk_bytes)} 字节）。",
                    extra={"expected_size": expected_len, "actual_size": len(chunk_bytes)},
                )

            try:
                received_before = json.loads(str(row["received_chunks_json"] or "{}"))
            except json.JSONDecodeError:
                received_before = {}
            previous = received_before.get(str(chunk_index), {}) if isinstance(received_before, dict) else {}
            staging_dir = _staging_dir_for(cache_root, session_id)
            archive_file = staging_dir / "archive.zip"
            if (isinstance(previous, dict) and previous.get("sha256") == actual_sha
                    and previous.get("size") == len(chunk_bytes) and archive_file.is_file()
                    and archive_file.stat().st_size >= chunk_index * chunk_size + len(chunk_bytes)):
                return _serialize_session_row(row)

            staging_dir.mkdir(parents=True, exist_ok=True)
            mode_open = "r+b" if archive_file.is_file() else "w+b"
            current_size = archive_file.stat().st_size if archive_file.is_file() else 0
            allocation = max(len(chunk_bytes), (chunk_index + 1) * chunk_size - current_size)
            if chunk_index == total_chunks - 1:
                allocation = max(len(chunk_bytes), total_size - current_size)
            with _archive_storage_write_budget(cache_root, Path(edb.PATH_ROOTS.UPLOAD_ROOT).resolve(), allocation, target="cache"):
                with archive_file.open(mode_open) as fh:
                    fh.seek(chunk_index * chunk_size)
                    fh.write(chunk_bytes)
                    fh.flush()

            conn.execute("BEGIN IMMEDIATE")
            latest = conn.execute("SELECT * FROM archive_import_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if latest is None or str(latest["status"]) != "uploading" or latest["cancel_requested_at"] is not None:
                conn.rollback()
                raise ArchiveImportError(409, "ARCHIVE_IMPORT_NOT_UPLOADING", "导入会话已取消或已进入提交阶段")

            try:
                received = json.loads(str(latest["received_chunks_json"] or "{}"))
                if not isinstance(received, dict):
                    received = {}
            except json.JSONDecodeError:
                received = {}
            received[str(chunk_index)] = {"sha256": actual_sha, "size": len(chunk_bytes)}
            conn.execute(
                """
                UPDATE archive_import_sessions
                SET received_chunks_json = ?, updated_at = ?
                WHERE session_id = ? AND status = 'uploading' AND cancel_requested_at IS NULL
                """,
                (json.dumps(received, separators=(",", ":"), sort_keys=True), now, session_id),
            )
            updated = conn.execute("SELECT * FROM archive_import_sessions WHERE session_id = ?", (session_id,)).fetchone()
            conn.commit()
            return _serialize_session_row(updated)
        except Exception:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()


# ── 安全 ZIP 解析、协作取消流与多格式兼容 ──────────────────


class _CancellableBoundedStream:
    """带协作取消检查点（每 1 MiB）与展开字节硬封顶的只读流包装器。"""

    def __init__(
        self,
        raw_stream,
        *,
        cancel_event: threading.Event,
        max_entry_bytes: int,
        remaining_total_bytes: int,
    ) -> None:
        self._raw = raw_stream
        self._cancel_event = cancel_event
        self._max_entry_bytes = int(max_entry_bytes)
        self._remaining_total = int(remaining_total_bytes)
        self.bytes_read = 0
        self._since_check = 0

    def read(self, size: int = -1) -> bytes:
        if self._cancel_event.is_set():
            raise _ImportCancelled()
        to_read = 256 * 1024 if size is None or size < 0 else min(size, 256 * 1024)
        chunk = self._raw.read(to_read)
        if not chunk:
            return b""
        self.bytes_read += len(chunk)
        self._since_check += len(chunk)
        if self.bytes_read > self._max_entry_bytes or self.bytes_read > self._remaining_total:
            raise ArchiveImportError(413, "ARCHIVE_UNPACK_LIMIT_EXCEEDED", "归档实际展开体积超过安全上限")
        if self._since_check >= _CANCEL_CHECK_STEP_BYTES:
            self._since_check = 0
            if self._cancel_event.is_set():
                raise _ImportCancelled()
        return chunk


def _is_safe_zip_entry_name(name: str) -> bool:
    """拦截 Zip-Slip 目录穿越、绝对路径、盘符、反斜杠及非法控制字符。"""
    raw = str(name or "")
    if not raw or raw.startswith(("/", "\\")) or "\\" in raw:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return False
    if ":" in raw:
        return False
    parts = [p for p in raw.split("/") if p]
    if not parts:
        return False
    for seg in parts:
        if seg in {".", ".."} or seg != seg.rstrip(". "):
            return False
    return True


def _inspect_zip_security(zf: zipfile.ZipFile, *, max_unpack_bytes: int) -> dict[str, zipfile.ZipInfo]:
    """全量安全审查 ZIP/ZIP64 条目（防 Zip-Slip、加密、重名、超条目、超展开与高压缩比炸弹）。"""
    infos = zf.infolist()
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise ArchiveImportError(413, "ARCHIVE_TOO_MANY_ENTRIES", f"归档文件条目数 {len(infos)} 超过上限 {MAX_ARCHIVE_ENTRIES}")

    by_name: dict[str, zipfile.ZipInfo] = {}
    total_uncompressed = 0
    for info in infos:
        if info.flag_bits & 0x1:
            raise ArchiveImportError(400, "ARCHIVE_ENCRYPTED_ENTRY", "不支持导入包含加密条目的归档包")
        if info.is_dir():
            continue
        norm_name = info.filename
        if not _is_safe_zip_entry_name(norm_name):
            raise ArchiveImportError(400, "ARCHIVE_UNSAFE_ENTRY_PATH", f"归档包含不安全的路径条目：{norm_name[:120]}")
        if norm_name in by_name:
            raise ArchiveImportError(400, "ARCHIVE_DUPLICATE_ENTRY", f"归档包含重复路径条目：{norm_name[:120]}")

        uncomp = int(info.file_size or 0)
        comp = max(1, int(info.compress_size or 0))
        is_json = norm_name.lower().endswith(".json")
        ratio_limit = MAX_JSON_COMPRESSION_RATIO if is_json else MAX_MEDIA_COMPRESSION_RATIO
        if uncomp > comp * ratio_limit and uncomp > 1024 * 1024:
            raise ArchiveImportError(413, "ARCHIVE_COMPRESSION_BOMB", f"归档条目 {norm_name[:120]} 压缩比异常")
        if is_json and uncomp > MAX_JSON_ENTRY_BYTES:
            raise ArchiveImportError(413, "ARCHIVE_JSON_TOO_LARGE", f"归档 JSON 文件 {norm_name[:120]} 超过大小上限")

        total_uncompressed += uncomp
        if total_uncompressed > max_unpack_bytes:
            raise ArchiveImportError(
                413,
                "ARCHIVE_UNPACK_LIMIT_EXCEEDED",
                f"归档总展开大小 {total_uncompressed} 字节超过安全上限 {max_unpack_bytes} 字节。",
            )
        by_name[norm_name] = info
    return by_name


def _read_bounded_json_from_zip(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> Any:
    with zf.open(info, "r") as fh:
        raw = fh.read(MAX_JSON_ENTRY_BYTES + 1)
    if len(raw) > MAX_JSON_ENTRY_BYTES:
        raise ArchiveImportError(413, "ARCHIVE_JSON_TOO_LARGE", "归档 JSON 实际展开体积超限")
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except Exception as exc:
        raise ArchiveImportError(400, "ARCHIVE_INVALID_JSON", f"归档 JSON 解析失败：{exc}") from None


def _replace_media_strings(value: Any, mapping: Mapping[str, str]) -> Any:
    from enterprise.media.zip64_stream import replace_archive_media_references

    return replace_archive_media_references(value, mapping)


def _media_kind_for_ext(ext: str) -> str:
    low = ext.lower()
    if low in _IMAGE_EXTS:
        return "image"
    if low in _VIDEO_EXTS:
        return "video"
    if low in _AUDIO_EXTS:
        return "audio"
    return "file"


def _guess_mime_for_ext(ext: str) -> str:
    import mimetypes

    return mimetypes.guess_type(f"file{ext}")[0] or "application/octet-stream"


def _parse_archive_structure(
    zf: zipfile.ZipFile,
    entries: dict[str, zipfile.ZipInfo],
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """自动识别 v2 规范包、历史整画布包与历史工作流包，返回 `(doc_kind, primary_doc, resource_specs)`。"""
    manifest = _read_bounded_json_from_zip(zf, entries["archive-manifest.json"]) if "archive-manifest.json" in entries else None
    legacy_manifest = _read_bounded_json_from_zip(zf, entries["resources-manifest.json"]) if "resources-manifest.json" in entries else None

    canvas_entry = entries.get("canvas.json")
    if canvas_entry is None:
        for k, info in entries.items():
            if k.lower().endswith("/canvas.json"):
                canvas_entry = info
                break

    workflow_entry = entries.get("workflow.json")
    if workflow_entry is None:
        for k, info in entries.items():
            if k.lower().endswith("/workflow.json"):
                workflow_entry = info
                break

    if canvas_entry is not None:
        doc = _read_bounded_json_from_zip(zf, canvas_entry)
        if not isinstance(doc, dict):
            raise ArchiveImportError(400, "ARCHIVE_INVALID_CANVAS", "canvas.json 必须为 JSON 对象")
        doc_kind = "canvas"
    elif workflow_entry is not None:
        doc = _read_bounded_json_from_zip(zf, workflow_entry)
        if isinstance(doc, list):
            doc = {"nodes": doc, "connections": []}
        if not isinstance(doc, dict):
            raise ArchiveImportError(400, "ARCHIVE_INVALID_WORKFLOW", "workflow.json 必须为 JSON 对象")
        doc_kind = "workflow"
    else:
        raise ArchiveImportError(400, "ARCHIVE_MISSING_MANIFEST", "归档包中缺少 canvas.json 或 workflow.json")

    specs_raw: list[dict[str, Any]] = []
    current_manifest = isinstance(manifest, dict) and manifest.get("format") == "infinite-canvas-archive" and manifest.get("version") == 2
    if current_manifest:
        if not isinstance(manifest.get("resources"), list):
            raise ArchiveImportError(400, "ARCHIVE_INVALID_MANIFEST", "归档资源清单格式无效")
        if any(not isinstance(resource, dict) for resource in manifest["resources"]):
            raise ArchiveImportError(400, "ARCHIVE_INVALID_MANIFEST", "归档资源记录格式无效")
        specs_raw = manifest["resources"]
    elif isinstance(manifest, dict) and isinstance(manifest.get("resources"), list):
        specs_raw = [r for r in manifest["resources"] if isinstance(r, dict)]
    elif isinstance(legacy_manifest, dict) and isinstance(legacy_manifest.get("resources"), list):
        specs_raw = [r for r in legacy_manifest["resources"] if isinstance(r, dict) and not r.get("skipped")]
    elif isinstance(doc.get("resources"), list):
        specs_raw = [r for r in doc["resources"] if isinstance(r, dict)]

    normalized_specs: list[dict[str, Any]] = []
    seen_archive_entries: set[str] = set()
    for spec in specs_raw:
        arc = str(spec.get("archive") or spec.get("file") or "").replace("\\", "/").lstrip("/")
        if not arc or arc not in entries:
            if current_manifest and manifest.get("export_mode") == EXPORT_MODE_PORTABLE_FULL:
                raise ArchiveImportError(400, "ARCHIVE_RESOURCE_MISSING", "归档缺少清单中声明的资源条目")
            continue
        url = str(spec.get("url") or "").strip()
        raw_urls = [str(x) for x in (spec.get("raw_urls") or []) if isinstance(x, str) and x.strip()]
        if url and url not in raw_urls:
            raw_urls.append(url)
        normalized_specs.append(
            {
                "archive": arc,
                "url": url,
                "raw_urls": raw_urls,
                "name": str(spec.get("name") or Path(arc).name),
                "mime_type": str(spec.get("mime_type") or ""),
                "sha256": str(spec.get("sha256") or "").strip().lower(),
            }
        )
        seen_archive_entries.add(arc)

    # 兼容没有 manifest 但散落附带资源文件的历史包（按文件名兜底匹配）
    if not normalized_specs and not current_manifest:
        reserved_json = {"canvas.json", "workflow.json", "archive-manifest.json", "resources-manifest.json"}
        for name in sorted(entries.keys()):
            if name.lower() in reserved_json or name.lower().endswith(".json"):
                continue
            normalized_specs.append(
                {
                    "archive": name,
                    "url": "",
                    "raw_urls": [],
                    "name": Path(name).name,
                    "mime_type": "",
                }
            )
            seen_archive_entries.add(name)

    return doc_kind, doc, normalized_specs


def _verify_whole_archive_sha256(
    archive_path: Path,
    expected_sha256: str,
    *,
    cancel_event: threading.Event,
) -> None:
    if not expected_sha256:
        return
    hasher = hashlib.sha256()
    since_check = 0
    with archive_path.open("rb") as fh:
        while True:
            if cancel_event.is_set():
                raise _ImportCancelled()
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
            since_check += len(chunk)
            if since_check >= _CANCEL_CHECK_STEP_BYTES:
                since_check = 0
                if cancel_event.is_set():
                    raise _ImportCancelled()
    actual = hasher.hexdigest()
    if actual != expected_sha256.lower():
        raise ArchiveImportError(
            400,
            "ARCHIVE_CHECKSUM_MISMATCH",
            "整包 SHA-256 校验与预期不一致，请重新上传。",
            extra={"expected": expected_sha256.lower(), "actual": actual},
        )


def _try_reuse_existing_cas_blob(
    *,
    db_path: Path,
    upload_root: Path,
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    expected_sha256: str,
    logical_url: str,
    original_name: str,
    media_kind: str,
    owner_user_id: str,
    cancel_event: threading.Event,
    max_entry_bytes: int,
    remaining_unpack: int,
) -> tuple[str, int] | None:
    """当归档声明的 SHA-256 已存在于本地不可变 CAS 仓时，纯内存流式核验内容哈希后直接复用，避免无意义 `.part` 写盘与 `fsync`。"""
    digest = str(expected_sha256 or "").strip().lower()
    if not _SHA256_RE.fullmatch(digest):
        return None

    driver = LocalCasDriver(upload_root)
    probe_conn = _open_v6_db(db_path)
    try:
        blob_row = probe_conn.execute(
            "SELECT sha256, size_bytes, storage_key FROM media_blobs WHERE sha256 = ?",
            (digest,),
        ).fetchone()
    finally:
        probe_conn.close()
    if blob_row is None:
        return None

    expected_size = int(blob_row["size_bytes"] or 0)
    if expected_size <= 0 or int(info.file_size or 0) != expected_size:
        return None
    existing_path = driver.resolve_local_path(str(blob_row["storage_key"] or ""))
    if existing_path is None:
        return None
    try:
        if existing_path.stat().st_size != expected_size:
            return None
    except OSError:
        return None

    # 严格逐块流式核验 ZIP 条目真实 SHA-256（防清单篡改伪造哈希），全程 0 字节写 .blobs/.tmp/*.part
    hasher = hashlib.sha256()
    actual_size = 0
    with zf.open(info, "r") as raw_src:
        bounded = _CancellableBoundedStream(
            raw_src,
            cancel_event=cancel_event,
            max_entry_bytes=max_entry_bytes,
            remaining_total_bytes=remaining_unpack,
        )
        while True:
            chunk = bounded.read(256 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
            actual_size += len(chunk)

    if actual_size != expected_size or hasher.hexdigest() != digest:
        return None

    with stripe_lock(digest):
        conn = _open_v6_db(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            recheck = conn.execute(
                "SELECT storage_key, size_bytes FROM media_blobs WHERE sha256 = ?",
                (digest,),
            ).fetchone()
            if recheck is None or driver.resolve_local_path(str(recheck["storage_key"] or "")) is None:
                conn.rollback()
                return None
            now_ts = int(time.time())
            conn.execute(
                """
                INSERT INTO media_logical_refs
                    (logical_url, blob_sha256, owner_user_id, scope, department_id,
                     original_name, media_kind, source, deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, 'personal', '', ?, ?, 'archive_import_v6', NULL, ?, ?)
                ON CONFLICT(logical_url) DO UPDATE SET
                    blob_sha256 = excluded.blob_sha256,
                    owner_user_id = excluded.owner_user_id,
                    original_name = excluded.original_name,
                    media_kind = excluded.media_kind,
                    source = excluded.source,
                    deleted_at = NULL,
                    updated_at = excluded.updated_at
                """,
                (logical_url, digest, owner_user_id, original_name, media_kind, now_ts, now_ts),
            )
            conn.execute(
                "INSERT OR IGNORE INTO user_resource_map (resource_url, user_id, source, created_at) VALUES (?, ?, ?, ?)",
                (logical_url, owner_user_id, "archive_import_v6", now_ts),
            )
            conn.commit()
            return logical_url, actual_size
        except Exception:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()


# ── Finalize-Only 公共收尾函数（供正常完成与崩溃重启共用） ──


def _finalize_completed_canvas_in_db(
    conn: sqlite3.Connection,
    *,
    session_row: Mapping[str, Any],
    canvas_doc: Mapping[str, Any],
    result_payload: dict[str, Any],
    now: int,
) -> None:
    """在单 SQLite 事务内完成画布归属、空间授权写入及会话 `finalizing -> completed` 收尾。"""
    mode = str(session_row["mode"])
    owner_user_id = str(session_row["owner_user_id"])
    target_scope = str(session_row["target_scope"] or "personal")
    target_dept = str(session_row["target_department_id"] or "")
    session_id = str(session_row["session_id"])

    if mode == "new_canvas":
        cid = str(session_row["result_canvas_id"])
        conn.execute(
            """
            INSERT OR IGNORE INTO user_canvas_map (canvas_id, user_id, created_at)
            VALUES (?, ?, ?)
            """,
            (cid, owner_user_id, now),
        )
        conn.execute(
            """
            INSERT INTO workspace_canvas_scopes
                (canvas_id, scope, department_id, owner_user_id, contributor_user_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(canvas_id) DO UPDATE SET
                scope = excluded.scope,
                department_id = excluded.department_id,
                updated_at = excluded.updated_at
            """,
            (
                cid,
                target_scope,
                target_dept if target_scope == "department" else "",
                owner_user_id if target_scope == "personal" else "",
                owner_user_id,
                now,
                now,
            ),
        )
        if target_scope in {"department", "company"}:
            refs = collect_archive_media_urls(canvas_doc, exclude_transient=True)
            media_urls = {r.normalized_url for r in refs if not r.invalid_reason}
            if media_urls:
                ws_scope.sync_resource_scope_diff(
                    set(),
                    media_urls,
                    scope=target_scope,
                    department_id=target_dept if target_scope == "department" else "",
                    conn=conn,
                )
    elif mode == "append_workflow":
        if target_scope in {"department", "company"}:
            pending = json.loads(str(session_row["result_json"] or "{}"))
            media_urls = set(pending.get("new_shared_resources", []))
            if media_urls:
                ws_scope.sync_resource_scope_diff(
                    set(),
                    media_urls,
                    scope=target_scope,
                    department_id=target_dept if target_scope == "department" else "",
                    conn=conn,
                )

    cur = conn.execute(
        """
        UPDATE archive_import_sessions
        SET status = 'completed',
            result_json = ?,
            error_code = '',
            error_message = '',
            updated_at = ?
        WHERE session_id = ? AND status = 'finalizing' AND cancel_requested_at IS NULL
        """,
        (json.dumps(result_payload, ensure_ascii=False), now, session_id),
    )
    if cur.rowcount != 1:
        raise RuntimeError(f"ARCHIVE_FINALIZE_STATE_INVARIANT_FAILED:{session_id}")


# ── 后台导入 Worker（完整实现 Step ①–⑤ 与 v2.2 不可逆屏障） ──


def _run_commit_worker(
    session_id: str,
    worker_state: _CommitWorkerState,
    *,
    test_hooks: Mapping[str, Callable[..., Any]] | None = None,
) -> None:
    hooks = dict(test_hooks or {})
    db_path = Path(edb.resolve_database_path(edb.PATH_ROOTS, edb.DB_PATH))
    data_root = Path(edb.PATH_ROOTS.DATA_ROOT).resolve()
    cache_root = Path(edb.PATH_ROOTS.CACHE_ROOT).resolve()
    upload_root = Path(edb.PATH_ROOTS.UPLOAD_ROOT).resolve()
    staging_dir = _staging_dir_for(cache_root, session_id)
    archive_path = staging_dir / "archive.zip"

    zf: zipfile.ZipFile | None = None
    final_status = ""
    err_code = ""
    err_msg = ""
    should_cleanup_staging = False
    crossed_barrier = False

    def _check_db_cancel() -> bool:
        if worker_state.cancel_event.is_set():
            return True
        c = _open_v6_db(db_path)
        try:
            r = c.execute(
                "SELECT status, cancel_requested_at FROM archive_import_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if r is None or str(r["status"]) in {"cancelling", "aborted"} or r["cancel_requested_at"] is not None:
                worker_state.cancel_event.set()
                return True
            return False
        finally:
            c.close()

    try:
        conn = _open_v6_db(db_path)
        try:
            session_row = conn.execute(
                "SELECT * FROM archive_import_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if session_row is None:
                return
            session_dict = dict(session_row)
        finally:
            conn.close()

        if _check_db_cancel():
            raise _ImportCancelled()

        if not archive_path.is_file():
            raise ArchiveImportError(400, "ARCHIVE_STAGING_MISSING", "归档暂存文件缺失，请重新上传")

        cfg = load_quota_config()
        quota_info = evaluate_storage_quota(
            int(session_dict["total_size"]),
            cache_root=cache_root,
            upload_root=upload_root,
            active_reserved_bytes=0,
            already_staged=True,
            cfg=cfg,
        )
        max_unpack_bytes = int(quota_info["effective_unpack_max"])

        # Step ①：整包校验与 ZIP / 纯 JSON 格式解析
        _verify_whole_archive_sha256(
            archive_path,
            str(session_dict.get("expected_archive_sha256") or ""),
            cancel_event=worker_state.cancel_event,
        )

        with archive_path.open("rb") as probe_fh:
            magic = probe_fh.read(2)

        is_zip = magic == b"PK" or str(session_dict.get("filename") or "").lower().endswith(".zip")
        url_mapping: dict[str, str] = {}
        ingested_stats = {"imported_resources": 0, "deduplicated_resources": 0, "new_blob_bytes": 0}
        now_ms = int(time.time() * 1000)

        if is_zip:
            try:
                zf = zipfile.ZipFile(archive_path, "r")
            except zipfile.BadZipFile as exc:
                raise ArchiveImportError(400, "ARCHIVE_BAD_ZIP", f"归档 ZIP 文件损坏：{exc}") from None

            entries = _inspect_zip_security(zf, max_unpack_bytes=max_unpack_bytes)
            doc_kind, primary_doc, resource_specs = _parse_archive_structure(zf, entries)

            # Step ②：流式解压资源进入不可变 .blobs/（高频响应协作取消）
            remaining_unpack = max_unpack_bytes
            archive_to_logical: dict[str, str] = {}
            owner_uid = str(session_dict["owner_user_id"])
            target_scope = str(session_dict["target_scope"] or "personal")
            target_dept = str(session_dict["target_department_id"] or "")

            for idx, spec in enumerate(resource_specs):
                if worker_state.cancel_event.is_set():
                    raise _ImportCancelled()

                arc_name = spec["archive"]
                if arc_name not in archive_to_logical:
                    if _check_db_cancel():
                        raise _ImportCancelled()
                    if "on_before_blob_entry" in hooks:
                        hooks["on_before_blob_entry"](idx, arc_name)
                    if _check_db_cancel():
                        raise _ImportCancelled()

                    info = entries[arc_name]
                    safe_base = sanitize_archive_filename(spec["name"] or Path(arc_name).name, "resource.bin")
                    ext = normalize_extension(Path(safe_base).suffix or Path(arc_name).suffix, ".bin")
                    logical_url = f"/assets/input/archive_imp_{session_id[4:14]}_{idx:04d}_{safe_base}"
                    logical_url = normalize_media_logical_url(logical_url)
                    if not logical_url:
                        logical_url = f"/assets/input/archive_imp_{session_id[4:14]}_{idx:04d}{ext}"

                    reused = _try_reuse_existing_cas_blob(
                        db_path=db_path,
                        upload_root=upload_root,
                        zf=zf,
                        info=info,
                        expected_sha256=str(spec.get("sha256") or ""),
                        logical_url=logical_url,
                        original_name=safe_base,
                        media_kind=_media_kind_for_ext(ext),
                        owner_user_id=owner_uid,
                        cancel_event=worker_state.cancel_event,
                        max_entry_bytes=min(max_unpack_bytes, remaining_unpack),
                        remaining_unpack=remaining_unpack,
                    )
                    if reused is not None:
                        reused_url, reused_size = reused
                        remaining_unpack = max(0, remaining_unpack - reused_size)
                        archive_to_logical[arc_name] = reused_url
                        ingested_stats["imported_resources"] += 1
                        ingested_stats["deduplicated_resources"] += 1
                    else:
                        with _archive_storage_write_budget(cache_root, upload_root, info.file_size, cancel_event=worker_state.cancel_event), zf.open(info, "r") as raw_src:
                            bounded = _CancellableBoundedStream(
                                raw_src,
                                cancel_event=worker_state.cancel_event,
                                max_entry_bytes=min(max_unpack_bytes, remaining_unpack),
                                remaining_total_bytes=remaining_unpack,
                            )
                            ing = ingest_media_stream(
                                bounded,
                                logical_url=logical_url,
                                ext=ext,
                                original_name=safe_base,
                                media_kind=_media_kind_for_ext(ext),
                                mime_type=spec.get("mime_type") or _guess_mime_for_ext(ext),
                                owner_user_id=owner_uid,
                                scope="personal",
                                department_id="",
                                source="archive_import_v6",
                                max_bytes=remaining_unpack,
                                upload_root=upload_root,
                            )
                        remaining_unpack = max(0, remaining_unpack - ing.size_bytes)
                        archive_to_logical[arc_name] = ing.logical_url
                        ingested_stats["imported_resources"] += 1
                        if ing.deduplicated:
                            ingested_stats["deduplicated_resources"] += 1
                        else:
                            ingested_stats["new_blob_bytes"] += ing.size_bytes
                elif idx % 128 == 0 and _check_db_cancel():
                    raise _ImportCancelled()

                new_url = archive_to_logical[arc_name]
                for old_raw in spec.get("raw_urls") or []:
                    url_mapping[old_raw] = new_url
                    norm_old = normalize_media_logical_url(old_raw)
                    if norm_old:
                        url_mapping[norm_old] = new_url
                url_mapping[arc_name] = new_url
                url_mapping[f"./{arc_name}"] = new_url
                url_mapping[Path(arc_name).name] = new_url

            # 解压完成后先关闭 ZipFile 句柄，避免 Windows 文件锁残留
            zf.close()
            zf = None
        else:
            with archive_path.open("rb") as json_file:
                raw_json = json_file.read(MAX_JSON_ENTRY_BYTES + 1)
            if len(raw_json) > MAX_JSON_ENTRY_BYTES:
                raise ArchiveImportError(413, "ARCHIVE_JSON_TOO_LARGE", "JSON 文件超过 64 MiB 上限")
            try:
                primary_doc = json.loads(raw_json.decode("utf-8-sig"))
            except Exception as exc:
                raise ArchiveImportError(400, "ARCHIVE_INVALID_JSON", f"JSON 解析失败：{exc}") from None
            if isinstance(primary_doc, list):
                primary_doc = {"nodes": primary_doc, "connections": []}
            if not isinstance(primary_doc, dict):
                raise ArchiveImportError(400, "ARCHIVE_INVALID_JSON", "导入 JSON 必须为对象")
            doc_kind = "canvas" if ("title" in primary_doc or "kind" in primary_doc) and "format" not in primary_doc else "workflow"

        if _check_db_cancel():
            raise _ImportCancelled()

        rewritten_doc = _replace_media_strings(primary_doc, url_mapping) if url_mapping else copy.deepcopy(primary_doc)
        rewritten_doc = strip_ephemeral_export_state(rewritten_doc)
        if not isinstance(rewritten_doc.get("nodes"), list) and isinstance(rewritten_doc.get("workflow"), dict):
            workflow = rewritten_doc["workflow"]
            if isinstance(workflow.get("nodes"), list):
                rewritten_doc["nodes"] = workflow["nodes"]
                rewritten_doc["connections"] = workflow.get("connections", [])
        if not isinstance(rewritten_doc.get("nodes", []), list) or not isinstance(rewritten_doc.get("connections", []), list):
            raise ArchiveImportError(400, "ARCHIVE_INVALID_WORKFLOW", "节点与连线必须为数组")
        if session_dict["mode"] == "append_workflow":
            target = read_json(data_root / "canvases" / f"{session_dict['target_canvas_id']}.json")
            target_kind = target.get("kind", "classic")
            source_kind = str(rewritten_doc.get("canvas_type") or rewritten_doc.get("canvas_kind") or rewritten_doc.get("kind") or "").lower()
            workflow_nodes = rewritten_doc.get("nodes", [])
            node_kinds = {str(node.get("_canvas_kind") or "") for node in workflow_nodes if isinstance(node, dict)}
            node_types = {node.get("type") for node in workflow_nodes if isinstance(node, dict) and isinstance(node.get("type"), str)}
            if str(rewritten_doc.get("format") or "").lower() == "infinite-smart-canvas-workflow" or node_types & {"smart", "smart-group"}:
                node_kinds.add("smart")
            if node_types & {"comfy", "rh", "ltxDirector", "generator", "output", "promptGroup"}:
                node_kinds.add("classic")
            if not any(isinstance(node, dict) for node in workflow_nodes):
                raise ArchiveImportError(400, "ARCHIVE_INVALID_WORKFLOW", "工作流中没有可导入的节点")
            if ({source_kind} | node_kinds) & ({"smart", "classic"} - {target_kind}):
                raise ArchiveImportError(409, "ARCHIVE_IMPORT_CANVAS_KIND_MISMATCH", "工作流类型与目标画布不一致")

        # Step ③a：不可逆提交屏障（committing -> finalizing）+ 二次实时权限复核
        barrier_conn = _open_v6_db(db_path)
        try:
            barrier_conn.execute("BEGIN IMMEDIATE")
            live_user, live_scope, live_dept = _verify_live_import_permission(
                str(session_dict["owner_user_id"]),
                mode=str(session_dict["mode"]),
                target_project_id=str(session_dict["target_project_id"] or "default"),
                target_canvas_id=str(session_dict["target_canvas_id"] or ""),
                target_scope=str(session_dict["target_scope"] or "personal"),
                target_department_id=str(session_dict["target_department_id"] or ""),
                data_root=data_root,
            )
            if (live_scope, live_dept) != (session_dict["target_scope"], session_dict["target_department_id"]):
                raise ArchiveImportError(409, "ARCHIVE_IMPORT_TARGET_CHANGED", "目标画布所属空间已变更，请重新导入")
            from enterprise.interceptors import can_access_resource

            imported_urls = set(url_mapping.values())
            for ref in collect_archive_media_urls(rewritten_doc, exclude_transient=True):
                if ref.invalid_reason or (ref.normalized_url not in imported_urls and not can_access_resource(live_user, ref.normalized_url)):
                    raise ArchiveImportError(403, "ARCHIVE_IMPORT_RESOURCE_DENIED", "导入引用了当前不可访问的站内素材")
            now_barrier = int(time.time())
            cur = barrier_conn.execute(
                """
                UPDATE archive_import_sessions
                SET status = 'finalizing', updated_at = ?
                WHERE session_id = ?
                  AND status = 'committing'
                  AND cancel_requested_at IS NULL
                """,
                (now_barrier, session_id),
            )
            if cur.rowcount != 1:
                barrier_conn.rollback()
                raise _ImportCancelled()
            session_dict = dict(
                barrier_conn.execute(
                    "SELECT * FROM archive_import_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            )
            barrier_conn.commit()
            crossed_barrier = True
        except Exception:
            if barrier_conn.in_transaction:
                try:
                    barrier_conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            barrier_conn.close()

        # 自此已跨过 finalizing 不可逆屏障，不再响应任何取消！
        if "on_after_finalizing_before_write" in hooks:
            hooks["on_after_finalizing_before_write"](session_id)

        # Step ③b：原子落盘画布 JSON 到固定确定性路径
        mode = str(session_dict["mode"])
        canvases_dir = data_root / "canvases"
        canvases_dir.mkdir(parents=True, exist_ok=True)
        persisted_doc: dict[str, Any]
        result_payload: dict[str, Any]

        if mode == "new_canvas":
            result_cid = str(session_dict["result_canvas_id"])
            dest_path = canvases_dir / f"{result_cid}.json"
            base_title = str(rewritten_doc.get("title") or Path(str(session_dict["filename"] or "导入画布")).stem or "导入画布")
            canvas_kind = str(rewritten_doc.get("kind") or rewritten_doc.get("canvas_kind") or "classic")
            if canvas_kind not in {"classic", "smart"}:
                canvas_kind = "classic"
            persisted_doc = dict(rewritten_doc)
            persisted_doc["id"] = result_cid
            persisted_doc["title"] = base_title[:120]
            persisted_doc["kind"] = canvas_kind
            persisted_doc["project"] = str(session_dict["target_project_id"] or "default")
            persisted_doc["nodes"] = list(rewritten_doc.get("nodes") or [])
            persisted_doc["connections"] = list(rewritten_doc.get("connections") or [])
            persisted_doc["enterprise_import_session_id"] = session_id
            persisted_doc["created_at"] = int(persisted_doc.get("created_at") or now_ms)
            persisted_doc["updated_at"] = now_ms
            persisted_doc.pop("deleted_at", None)
            persisted_doc.pop("enterprise_applied_import_batches", None)

            with document_lock(dest_path):
                atomic_write_json(dest_path, persisted_doc, create_parent=True)

            result_payload = {
                "mode": "new_canvas",
                "canvas_id": result_cid,
                "title": persisted_doc["title"],
                "kind": canvas_kind,
                "project": persisted_doc["project"],
                "node_count": len(persisted_doc["nodes"]),
                "connection_count": len(persisted_doc["connections"]),
                **ingested_stats,
            }
            if "on_after_canvas_write_before_complete" in hooks:
                hooks["on_after_canvas_write_before_complete"](session_id, dest_path)
        else:
            target_cid = str(session_dict["target_canvas_id"])
            dest_path = canvases_dir / f"{target_cid}.json"
            src_nodes = [n for n in (rewritten_doc.get("nodes") or []) if isinstance(n, dict)]
            src_conns = [c for c in (rewritten_doc.get("connections") or []) if isinstance(c, dict)]

            with document_lock(dest_path):
                current_doc = read_json(dest_path)
                if not isinstance(current_doc, dict):
                    raise ArchiveImportError(500, "ARCHIVE_TARGET_CANVAS_CORRUPT", "目标画布文档不可读")
                if current_doc.get("deleted_at"):
                    raise ArchiveImportError(404, "ARCHIVE_IMPORT_CANVAS_NOT_FOUND", "目标画布不存在")
                batches = list(current_doc.get("enterprise_applied_import_batches") or [])
                if session_id not in batches:
                    id_map: dict[str, str] = {}
                    appended_nodes: list[dict[str, Any]] = []
                    for i, raw_node in enumerate(src_nodes):
                        node_copy = copy.deepcopy(raw_node)
                        old_id = str(node_copy.get("id") or f"node_{i}")
                        new_id = f"imp_{session_id[4:12]}_{i}_{uuid.uuid4().hex[:6]}"
                        node_copy["id"] = new_id
                        id_map[old_id] = new_id
                        appended_nodes.append(node_copy)
                    for node in appended_nodes:
                        if node.get("type") in {"group", "promptGroup", "smart-group"} and isinstance(node.get("items"), list):
                            node["items"] = [id_map[item] for item in node["items"] if isinstance(item, str) and item in id_map]
                    appended_conns: list[dict[str, Any]] = []
                    for raw_conn in src_conns:
                        c_copy = copy.deepcopy(raw_conn)
                        nf = id_map.get(str(c_copy.get("from") or ""))
                        nt = id_map.get(str(c_copy.get("to") or ""))
                        if nf and nt:
                            c_copy["id"] = uuid.uuid4().hex
                            c_copy["from"] = nf
                            c_copy["to"] = nt
                            appended_conns.append(c_copy)
                    old_media = {r.normalized_url for r in collect_archive_media_urls(current_doc) if not r.invalid_reason}
                    current_doc.setdefault("nodes", []).extend(appended_nodes)
                    current_doc.setdefault("connections", []).extend(appended_conns)
                    batches.append(session_id)
                    current_doc["enterprise_applied_import_batches"] = batches
                    current_doc["updated_at"] = max(int(time.time() * 1000), int(current_doc.get("updated_at") or 0) + 1)
                    new_media = {r.normalized_url for r in collect_archive_media_urls(current_doc) if not r.invalid_reason}
                    if session_dict["target_scope"] in {"department", "company"}:
                        session_dict["result_json"] = json.dumps({"new_shared_resources": sorted(new_media - old_media)})
                        with closing(_open_v6_db(db_path)) as pending_conn:
                            pending_conn.execute(
                                "UPDATE archive_import_sessions SET result_json = ? WHERE session_id = ? AND status = 'finalizing'",
                                (session_dict["result_json"], session_id),
                            )
                            pending_conn.commit()
                    atomic_write_json(dest_path, current_doc, create_parent=True)
                persisted_doc = current_doc

            result_payload = {
                "mode": "append_workflow",
                "canvas_id": target_cid,
                "applied_batch_id": session_id,
                "appended_node_count": len(src_nodes),
                "appended_connection_count": len(src_conns),
                **ingested_stats,
            }
            if "on_after_canvas_write_before_complete" in hooks:
                hooks["on_after_canvas_write_before_complete"](session_id, dest_path)

        # 画布 JSON 已原子落盘且所有媒体块已入库，先释放暂存大包再对外暴露 completed，
        # 避免客户端在轮询看到 completed 后立即发起下一次大包上传时撞上尚未清理完毕的旧暂存。
        _safe_cleanup_staging(cache_root, session_id)
        if staging_dir.exists():
            raise OSError("archive staging cleanup is pending")
        _drop_chunk_lock(session_id)

        # Step ④：单 SQLite 事务收尾 finalizing -> completed
        fin_conn = _open_v6_db(db_path)
        try:
            fin_conn.execute("BEGIN IMMEDIATE")
            _finalize_completed_canvas_in_db(
                fin_conn,
                session_row=session_dict,
                canvas_doc=persisted_doc,
                result_payload=result_payload,
                now=int(time.time()),
            )
            fin_conn.commit()
            final_status = "completed"
            should_cleanup_staging = True
        except Exception:
            if fin_conn.in_transaction:
                try:
                    fin_conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            fin_conn.close()

    except _ImportCancelled:
        final_status = "aborted"
        should_cleanup_staging = True
    except ArchiveImportError as exc:
        final_status = "failed"
        err_code = exc.code
        err_msg = exc.message
        should_cleanup_staging = True
    except BaseException as exc:
        # 特殊支持模拟进程崩溃（SystemExit / 显式测试崩溃异常）：直接退出 worker 保持 DB 停留在崩溃前状态，不改状态、不清暂存！
        if isinstance(exc, RuntimeError) and str(exc).startswith("__SIMULATED_CRASH__"):
            with _WORKERS_LOCK:
                _ACTIVE_COMMIT_WORKERS.pop(session_id, None)
            worker_state.done_event.set()
            return
        final_status = "failed"
        err_code = "ARCHIVE_IMPORT_INTERNAL_ERROR"
        err_msg = str(exc)[:300] or "归档导入处理失败"
        should_cleanup_staging = True
    finally:
        # Step ⑤：先关闭全部文件与 ZIP 句柄，再按最终态安全清理暂存目录与更新状态
        if zf is not None:
            try:
                zf.close()
            except Exception:
                pass

        if final_status == "aborted":
            simulated_abort_crash = False
            if "on_before_cancelling_abort" in hooks:
                try:
                    hooks["on_before_cancelling_abort"](session_id)
                except RuntimeError as crash_exc:
                    if str(crash_exc).startswith("__SIMULATED_CRASH__"):
                        simulated_abort_crash = True
                    else:
                        raise
            if not simulated_abort_crash:
                _safe_cleanup_staging(cache_root, session_id)
            if not simulated_abort_crash and not staging_dir.exists():
                _drop_chunk_lock(session_id)
                c = _open_v6_db(db_path)
                try:
                    now_ab = int(time.time())
                    c.execute("BEGIN IMMEDIATE")
                    c.execute(
                        """
                        UPDATE archive_import_sessions
                        SET status = 'aborted',
                            cancel_requested_at = COALESCE(cancel_requested_at, ?),
                            error_code = 'ARCHIVE_IMPORT_CANCELLED',
                            error_message = '导入已取消',
                            updated_at = ?
                        WHERE session_id = ? AND status IN ('committing', 'cancelling', 'uploading', 'interrupted')
                        """,
                        (now_ab, now_ab, session_id),
                    )
                    c.commit()
                finally:
                    c.close()
        elif final_status == "failed" and not crossed_barrier:
            if should_cleanup_staging:
                _safe_cleanup_staging(cache_root, session_id)
                _drop_chunk_lock(session_id)
            c = _open_v6_db(db_path)
            try:
                now_f = int(time.time())
                c.execute("BEGIN IMMEDIATE")
                c.execute(
                    """
                    UPDATE archive_import_sessions
                    SET status = 'failed',
                        error_code = ?,
                        error_message = ?,
                        updated_at = ?
                    WHERE session_id = ? AND status = 'committing' AND cancel_requested_at IS NULL
                    """,
                    (err_code, err_msg, now_f, session_id),
                )
                c.commit()
            finally:
                c.close()
        elif final_status == "completed":
            if should_cleanup_staging:
                _safe_cleanup_staging(cache_root, session_id)
                _drop_chunk_lock(session_id)

        with _WORKERS_LOCK:
            _ACTIVE_COMMIT_WORKERS.pop(session_id, None)
        worker_state.done_event.set()


# ── 提交会话（commit） ──────────────────────────────────────


def commit_import_session(
    user: Mapping[str, Any],
    *,
    session_id: str,
    wait_seconds: float = 0.0,
    test_hooks: Mapping[str, Callable[..., Any]] | None = None,
) -> tuple[int, dict[str, Any]]:
    """启动或幂等查询分片导入提交（严格保证重复提交 0 双画布与提交前二次实时鉴权）。"""
    owner_user_id = str(user.get("user_id") or user.get("id") or "").strip()
    if not owner_user_id:
        raise ArchiveImportError(401, "ARCHIVE_IMPORT_UNAUTHORIZED", "请先登录后再提交导入")

    data_root = Path(edb.PATH_ROOTS.DATA_ROOT).resolve()
    cache_root = Path(edb.PATH_ROOTS.CACHE_ROOT).resolve()
    upload_root = Path(edb.PATH_ROOTS.UPLOAD_ROOT).resolve()

    chunk_guard = _chunk_lock(session_id)
    chunk_guard.acquire()
    try:
        conn = _open_v6_db()
    except BaseException:
        chunk_guard.release()
        raise
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM archive_import_sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None or str(row["owner_user_id"]) != owner_user_id:
            conn.rollback()
            raise ArchiveImportError(404, "ARCHIVE_IMPORT_SESSION_NOT_FOUND", "导入会话不存在或无权访问")

        status = str(row["status"])
        if status == "completed":
            payload = _serialize_session_row(row)
            conn.commit()
            return 200, payload

        if status in {"committing", "finalizing"}:
            payload = _serialize_session_row(row)
            conn.rollback()
            raise ArchiveImportError(
                409,
                "ARCHIVE_IMPORT_IN_PROGRESS",
                "该导入会话正在提交处理中，请轮询查询状态。",
                extra={"status": status, "session": payload},
            )

        if status in {"cancelling", "aborted"} or row["cancel_requested_at"] is not None:
            payload = _serialize_session_row(row)
            conn.rollback()
            raise ArchiveImportError(
                409,
                "ARCHIVE_IMPORT_CANCELLED",
                "该导入会话已取消，无法再次提交。",
                extra={"status": status, "session": payload},
            )

        if status == "failed":
            payload = _serialize_session_row(row)
            conn.rollback()
            raise ArchiveImportError(
                409,
                "ARCHIVE_IMPORT_FAILED",
                str(row["error_message"] or "该导入会话已失败，请重新发起导入。"),
                extra={"status": status, "session": payload},
            )

        # status in ('uploading', 'interrupted')
        now = int(time.time())
        if int(row["expires_at"]) < now:
            conn.rollback()
            raise ArchiveImportError(410, "ARCHIVE_IMPORT_EXPIRED", "导入会话已过期，请重新上传")

        # 校验分片完整性（0..total_chunks-1 全部齐备且总字节数一致）
        total_chunks = int(row["total_chunks"])
        total_size = int(row["total_size"])
        try:
            received = json.loads(str(row["received_chunks_json"] or "{}"))
            if not isinstance(received, dict):
                received = {}
        except json.JSONDecodeError:
            received = {}
        missing_chunks = [i for i in range(total_chunks) if str(i) not in received]
        if missing_chunks:
            conn.rollback()
            raise ArchiveImportError(
                400,
                "ARCHIVE_CHUNKS_INCOMPLETE",
                f"尚有 {len(missing_chunks)} 个分片未上传完成。",
                extra={"missing_chunks": missing_chunks[:64]},
            )
        received_bytes = sum(int((received[str(i)] or {}).get("size") or 0) for i in range(total_chunks))
        if received_bytes != total_size:
            conn.rollback()
            raise ArchiveImportError(400, "ARCHIVE_SIZE_MISMATCH", "已接收分片总大小与声明大小不一致")

        archive_path = _staging_dir_for(cache_root, session_id) / "archive.zip"
        if not archive_path.is_file() or archive_path.stat().st_size != total_size:
            conn.rollback()
            raise ArchiveImportError(400, "ARCHIVE_STAGING_MISMATCH", "暂存归档文件不完整，请重新上传缺失分片")

        # 提交前实时二次权限复核（E3）：权限失效直接清暂存并标 failed，绝不建画布
        try:
            _verify_live_import_permission(
                owner_user_id,
                mode=str(row["mode"]),
                target_project_id=str(row["target_project_id"] or "default"),
                target_canvas_id=str(row["target_canvas_id"] or ""),
                target_scope=str(row["target_scope"] or "personal"),
                target_department_id=str(row["target_department_id"] or ""),
                data_root=data_root,
            )
        except ArchiveImportError as perm_err:
            conn.execute(
                """
                UPDATE archive_import_sessions
                SET status = 'failed', error_code = ?, error_message = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (perm_err.code, perm_err.message, now, session_id),
            )
            conn.commit()
            _safe_cleanup_staging(cache_root, session_id)
            _drop_chunk_lock(session_id)
            raise

        # 磁盘空间复核（此时 archive.zip 已落盘暂存，仅需校验缓存保底与媒体区 1× 解包余量）
        evaluate_storage_quota(
            total_size,
            cache_root=cache_root,
            upload_root=upload_root,
            active_reserved_bytes=0,
            already_staged=True,
        )

        # 预分配并持久化固定 result_canvas_id / applied_batch_id（防重复创建画布）
        result_canvas_id = str(row["result_canvas_id"] or "")
        applied_batch_id = str(row["applied_batch_id"] or "")
        if str(row["mode"]) == "new_canvas" and not result_canvas_id:
            result_canvas_id = f"canvas_imp_{session_id.replace('imp_', '')[:16]}"
        elif str(row["mode"]) == "append_workflow" and not applied_batch_id:
            applied_batch_id = session_id

        cur = conn.execute(
            """
            UPDATE archive_import_sessions
            SET status = 'committing',
                result_canvas_id = ?,
                applied_batch_id = ?,
                error_code = '',
                error_message = '',
                updated_at = ?
            WHERE session_id = ?
              AND status IN ('uploading', 'interrupted')
              AND cancel_requested_at IS NULL
            """,
            (result_canvas_id, applied_batch_id, now, session_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            raise ArchiveImportError(409, "ARCHIVE_IMPORT_IN_PROGRESS", "导入会话状态已变化，请刷新查询")

        committed_row = conn.execute("SELECT * FROM archive_import_sessions WHERE session_id = ?", (session_id,)).fetchone()
        conn.commit()
        session_payload = _serialize_session_row(committed_row)
        worker_state = _CommitWorkerState(cancel_event=threading.Event(), done_event=threading.Event())
        with _WORKERS_LOCK:
            _ACTIVE_COMMIT_WORKERS[session_id] = worker_state
    except Exception:
        if conn.in_transaction:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()
        chunk_guard.release()

    thread = threading.Thread(
        target=_run_commit_worker,
        args=(session_id, worker_state),
        kwargs={"test_hooks": test_hooks},
        name=f"archive-import-{session_id[:12]}",
        daemon=True,
    )
    worker_state.thread = thread
    thread.start()

    if wait_seconds > 0:
        worker_state.done_event.wait(timeout=float(wait_seconds))
        latest = get_import_session(user, session_id=session_id)
        if latest["status"] == "completed":
            return 200, latest
        if latest["status"] == "failed":
            raise ArchiveImportError(
                400,
                latest["error_code"] or "ARCHIVE_IMPORT_FAILED",
                latest["error_message"] or "归档导入失败",
                extra={"session": latest},
            )
        return 202, latest

    return 202, session_payload


# ── 查询与取消会话（GET / DELETE，严格遵循 v2.2 §5.3.1） ────


def get_import_session(user: Mapping[str, Any], *, session_id: str) -> dict[str, Any]:
    """查询导入会话状态（仅本人或管理员可读）。"""
    uid = str(user.get("user_id") or user.get("id") or "").strip()
    is_admin = bool(user.get("is_admin"))
    if not uid:
        raise ArchiveImportError(401, "ARCHIVE_IMPORT_UNAUTHORIZED", "请先登录")
    conn = _open_v6_db()
    try:
        row = conn.execute("SELECT * FROM archive_import_sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            raise ArchiveImportError(404, "ARCHIVE_IMPORT_SESSION_NOT_FOUND", "导入会话不存在")
        if not is_admin and str(row["owner_user_id"]) != uid:
            raise ArchiveImportError(404, "ARCHIVE_IMPORT_SESSION_NOT_FOUND", "导入会话不存在或无权访问")
        return _serialize_session_row(row)
    finally:
        conn.close()


def cancel_import_session(
    user: Mapping[str, Any],
    *,
    session_id: str,
    drain_timeout: float = 2.0,
) -> tuple[int, dict[str, Any]]:
    """取消导入会话（严格执行 v2.2 §5.3.1 不可逆屏障与协作排空协议）。"""
    uid = str(user.get("user_id") or user.get("id") or "").strip()
    if not uid:
        raise ArchiveImportError(401, "ARCHIVE_IMPORT_UNAUTHORIZED", "请先登录")

    cache_root = Path(edb.PATH_ROOTS.CACHE_ROOT).resolve()
    now = int(time.time())

    # 若仍在 uploading，先获取分片写锁确保没有在途分片写入后再清理暂存
    with _chunk_lock(session_id):
        conn = _open_v6_db()
        worker_to_wait: _CommitWorkerState | None = None
        action = ""
        snapshot: dict[str, Any] = {}
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM archive_import_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None or str(row["owner_user_id"]) != uid:
                conn.rollback()
                raise ArchiveImportError(404, "ARCHIVE_IMPORT_SESSION_NOT_FOUND", "导入会话不存在或无权操作")

            status = str(row["status"])
            if status == "aborted":
                snapshot = _serialize_session_row(row)
                conn.commit()
                return 200, snapshot

            if status == "completed":
                snapshot = _serialize_session_row(row)
                conn.rollback()
                raise ArchiveImportError(
                    409,
                    "ARCHIVE_IMPORT_ALREADY_COMPLETED",
                    "画布已创建完成，无法取消；如需撤回请走常规画布软删除（进回收站）。",
                    extra={
                        "status": "completed",
                        "result_canvas_id": snapshot["result_canvas_id"],
                        "result": snapshot["result"],
                    },
                )

            if status == "finalizing":
                # 已跨过不可逆提交屏障：严禁写 cancel_requested_at、严禁改 cancelling！
                snapshot = _serialize_session_row(row)
                conn.rollback()
                with _WORKERS_LOCK:
                    worker_to_wait = _ACTIVE_COMMIT_WORKERS.get(session_id)
                action = "finalizing_reject"
            elif status in {"uploading", "interrupted", "failed"}:
                conn.execute(
                    """
                    UPDATE archive_import_sessions
                    SET status = 'cancelling',
                        cancel_requested_at = COALESCE(cancel_requested_at, ?),
                        cancel_requested_by = CASE WHEN cancel_requested_by = '' THEN ? ELSE cancel_requested_by END,
                        updated_at = ?
                    WHERE session_id = ? AND status IN ('uploading', 'interrupted', 'failed')
                    """,
                    (now, uid, now, session_id),
                )
                updated = conn.execute("SELECT * FROM archive_import_sessions WHERE session_id = ?", (session_id,)).fetchone()
                conn.commit()
                snapshot = _serialize_session_row(updated)
                action = "drain_cancelling"
            elif status == "committing":
                conn.execute(
                    """
                    UPDATE archive_import_sessions
                    SET status = 'cancelling',
                        cancel_requested_at = COALESCE(cancel_requested_at, ?),
                        cancel_requested_by = CASE WHEN cancel_requested_by = '' THEN ? ELSE cancel_requested_by END,
                        updated_at = ?
                    WHERE session_id = ? AND status = 'committing'
                    """,
                    (now, uid, now, session_id),
                )
                updated = conn.execute("SELECT * FROM archive_import_sessions WHERE session_id = ?", (session_id,)).fetchone()
                conn.commit()
                snapshot = _serialize_session_row(updated)
                with _WORKERS_LOCK:
                    worker_to_wait = _ACTIVE_COMMIT_WORKERS.get(session_id)
                if worker_to_wait is not None:
                    worker_to_wait.cancel_event.set()
                action = "drain_cancelling"
            elif status == "cancelling":
                snapshot = _serialize_session_row(row)
                conn.commit()
                with _WORKERS_LOCK:
                    worker_to_wait = _ACTIVE_COMMIT_WORKERS.get(session_id)
                if worker_to_wait is not None:
                    worker_to_wait.cancel_event.set()
                action = "drain_cancelling"
            else:
                conn.rollback()
                raise ArchiveImportError(409, "ARCHIVE_IMPORT_STATE_CONFLICT", f"当前状态 {status} 不支持取消")
        except Exception:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    # 离开分片锁后再等待后台 worker 排空（避免持锁阻塞）
    if action == "finalizing_reject":
        if worker_to_wait is not None and drain_timeout > 0:
            worker_to_wait.done_event.wait(timeout=float(drain_timeout))
        latest = get_import_session(user, session_id=session_id)
        if latest["status"] == "completed":
            raise ArchiveImportError(
                409,
                "ARCHIVE_IMPORT_ALREADY_COMPLETED",
                "画布已创建完成，无法取消；如需撤回请走常规画布软删除（进回收站）。",
                extra={
                    "status": "completed",
                    "result_canvas_id": latest["result_canvas_id"],
                    "result": latest["result"],
                },
            )
        raise ArchiveImportError(
            409,
            "ARCHIVE_IMPORT_FINALIZING_NON_CANCELLABLE",
            "导入已进入画布最终落盘临界阶段，无法取消；请轮询完成结果后再决定是否软删除该画布。",
            extra={
                "status": latest["status"],
                "result_canvas_id": latest["result_canvas_id"],
            },
        )

    if action == "drain_cancelling":
        if worker_to_wait is not None and drain_timeout > 0:
            worker_to_wait.done_event.wait(timeout=float(drain_timeout))
        elif worker_to_wait is None:
            # 无在途 worker（例如上次异常退出遗留）：直接清理暂存并收敛为 aborted
            _safe_cleanup_staging(cache_root, session_id)
            if _staging_dir_for(cache_root, session_id).exists():
                return 202, get_import_session(user, session_id=session_id)
            _drop_chunk_lock(session_id)
            c = _open_v6_db()
            try:
                now_c = int(time.time())
                c.execute("BEGIN IMMEDIATE")
                c.execute(
                    """
                    UPDATE archive_import_sessions
                    SET status = 'aborted',
                        error_code = 'ARCHIVE_IMPORT_CANCELLED',
                        error_message = '导入已取消',
                        updated_at = ?
                    WHERE session_id = ? AND status = 'cancelling'
                    """,
                    (now_c, session_id),
                )
                c.commit()
            finally:
                c.close()

        latest = get_import_session(user, session_id=session_id)
        if latest["status"] == "aborted":
            return 200, latest
        return 202, latest

    return 200, snapshot


# ── 服务启动确定性恢复器（严格遵循 v2.2 §3.2.1 恢复矩阵） ────


def recover_archive_import_sessions_on_startup() -> dict[str, int]:
    """在网关启动阶段扫描未终态导入会话并严格按 v2.2 协议收敛（绝不静默建表，绝不丢失取消意图）。"""
    stats = {
        "aborted_from_cancelling": 0,
        "finalized_completed": 0,
        "downgraded_to_interrupted": 0,
        "expired_aborted": 0,
    }
    try:
        db_path = Path(edb.resolve_database_path(edb.PATH_ROOTS, edb.DB_PATH))
    except Exception:
        return stats
    if not db_path.is_file():
        return stats

    conn = sqlite3.connect(str(db_path), timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        if not is_media_cas_schema_ready(conn):
            return stats

        data_root = Path(edb.PATH_ROOTS.DATA_ROOT).resolve()
        cache_root = Path(edb.PATH_ROOTS.CACHE_ROOT).resolve()
        now = int(time.time())

        rows = conn.execute(
            """
            SELECT * FROM archive_import_sessions
            WHERE status IN ('uploading', 'committing', 'cancelling', 'finalizing', 'interrupted')
            """
        ).fetchall()

        for row in rows:
            sid = str(row["session_id"])
            status = str(row["status"])
            cancel_req = row["cancel_requested_at"]

            # 规则 1：只要存在取消意图或状态为 cancelling，绝不先转为 interrupted 丢失意图，直接清暂存收敛 aborted！
            if status == "cancelling" or cancel_req is not None:
                _safe_cleanup_staging(cache_root, sid)
                if _staging_dir_for(cache_root, sid).exists():
                    continue
                _drop_chunk_lock(sid)
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE archive_import_sessions
                    SET status = 'aborted',
                        cancel_requested_at = COALESCE(cancel_requested_at, ?),
                        error_code = 'ARCHIVE_IMPORT_CANCELLED',
                        error_message = '服务重启恢复：已按取消意图终止导入并清理暂存。',
                        updated_at = ?
                    WHERE session_id = ? AND status NOT IN ('completed', 'aborted')
                    """,
                    (now, now, sid),
                )
                conn.commit()
                stats["aborted_from_cancelling"] += 1
                continue

            # 规则 2：崩溃前处于 finalizing 且无取消意图 -> 检查确定性画布是否已原子落盘
            if status == "finalizing":
                mode = str(row["mode"])
                persisted_doc: dict[str, Any] | None = None
                result_payload: dict[str, Any] | None = None

                if mode == "new_canvas" and str(row["result_canvas_id"] or ""):
                    cid = str(row["result_canvas_id"])
                    cpath = data_root / "canvases" / f"{cid}.json"
                    if cpath.is_file():
                        try:
                            doc = read_json(cpath)
                            if isinstance(doc, dict) and str(doc.get("enterprise_import_session_id") or "") == sid:
                                persisted_doc = doc
                                result_payload = {
                                    "mode": "new_canvas",
                                    "canvas_id": cid,
                                    "title": str(doc.get("title") or "导入画布"),
                                    "kind": str(doc.get("kind") or "classic"),
                                    "project": str(doc.get("project") or row["target_project_id"] or "default"),
                                    "node_count": len(doc.get("nodes") or []),
                                    "connection_count": len(doc.get("connections") or []),
                                    "recovered_finalize_only": True,
                                }
                        except (OSError, ValueError):
                            # A temporary read failure is not proof that the
                            # atomic write did not happen. Keep cancellation blocked.
                            continue
                elif mode == "append_workflow" and str(row["target_canvas_id"] or ""):
                    cid = str(row["target_canvas_id"])
                    cpath = data_root / "canvases" / f"{cid}.json"
                    if cpath.is_file():
                        try:
                            doc = read_json(cpath)
                            batches = doc.get("enterprise_applied_import_batches") if isinstance(doc, dict) else []
                            if isinstance(batches, list) and sid in batches:
                                persisted_doc = doc
                                result_payload = {
                                    "mode": "append_workflow",
                                    "canvas_id": cid,
                                    "applied_batch_id": sid,
                                    "recovered_finalize_only": True,
                                }
                        except (OSError, ValueError):
                            continue

                if persisted_doc is not None and result_payload is not None:
                    # Finalize-Only：补齐 DB 归属／空间授权并标 completed（0 重复画布）
                    _safe_cleanup_staging(cache_root, sid)
                    if _staging_dir_for(cache_root, sid).exists():
                        continue
                    conn.execute("BEGIN IMMEDIATE")
                    _finalize_completed_canvas_in_db(
                        conn,
                        session_row=row,
                        canvas_doc=persisted_doc,
                        result_payload=result_payload,
                        now=now,
                    )
                    conn.commit()
                    _drop_chunk_lock(sid)
                    stats["finalized_completed"] += 1
                else:
                    # 崩溃发生在原子落盘 rename 之前：降级为 interrupted，保留已校验分片支持复用 result_canvas_id 重试或取消
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        UPDATE archive_import_sessions
                        SET status = 'interrupted',
                            error_code = 'ARCHIVE_IMPORT_INTERRUPTED',
                            error_message = '导入在落盘前中断，可重试提交或取消。',
                            updated_at = ?
                        WHERE session_id = ? AND status = 'finalizing' AND cancel_requested_at IS NULL
                        """,
                        (now, sid),
                    )
                    conn.commit()
                    stats["downgraded_to_interrupted"] += 1
                continue

            # 规则 3：崩溃前处于 committing（尚未触碰画布） -> 转 interrupted（保留分片）
            if status == "committing":
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE archive_import_sessions
                    SET status = 'interrupted',
                        error_code = 'ARCHIVE_IMPORT_INTERRUPTED',
                        error_message = '导入任务因服务重启中断，可重试提交或取消。',
                        updated_at = ?
                    WHERE session_id = ? AND status = 'committing' AND cancel_requested_at IS NULL
                    """,
                    (now, sid),
                )
                conn.commit()
                stats["downgraded_to_interrupted"] += 1
                continue

            # 规则 4：过期的 uploading / interrupted 会话清理暂存并标记 aborted
            if status in {"uploading", "interrupted"} and int(row["expires_at"]) < now:
                _safe_cleanup_staging(cache_root, sid)
                if _staging_dir_for(cache_root, sid).exists():
                    continue
                _drop_chunk_lock(sid)
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE archive_import_sessions
                    SET status = 'aborted',
                        error_code = 'ARCHIVE_IMPORT_EXPIRED',
                        error_message = '导入会话已过期并自动清理暂存。',
                        updated_at = ?
                    WHERE session_id = ? AND status IN ('uploading', 'interrupted')
                    """,
                    (now, sid),
                )
                conn.commit()
                stats["expired_aborted"] += 1

        return stats
    finally:
        conn.close()


__all__ = [
    "ArchiveExportError",
    "ArchiveImportError",
    "ArchiveQuotaConfig",
    "DEFAULT_CHUNK_BYTES",
    "DEFAULT_MAX_ARCHIVE_IMPORT_BYTES",
    "DEFAULT_MAX_ARCHIVE_UNPACK_BYTES",
    "EXPORT_MODE_IN_SITE_REFERENCE",
    "EXPORT_MODE_PORTABLE_FULL",
    "IN_SITE_REFERENCE_LABEL",
    "IN_SITE_REFERENCE_NOTICE",
    "PreparedArchiveExport",
    "Zip64StreamEntry",
    "build_in_site_reference_workflow",
    "cancel_import_session",
    "collect_archive_media_urls",
    "commit_import_session",
    "evaluate_storage_quota",
    "get_import_session",
    "init_import_session",
    "iter_zip64_stream",
    "load_quota_config",
    "preflight_export_resources",
    "prepare_portable_canvas_archive",
    "prepare_portable_workflow_archive",
    "recover_archive_import_sessions_on_startup",
    "sanitize_archive_filename",
    "strip_ephemeral_export_state",
    "write_import_chunk",
]
