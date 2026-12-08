"""媒体去重入库（Phase 1：用户上传与归档导入）与逻辑软删除服务。

核心规则：
1. 流式写入 `.blobs/.tmp/*.part` 计算 SHA-256 → 命中既有 `media_blobs` 直接复用（0 新增占盘）
   → 未命中则经 `LocalCasDriver` 原子发布到 `.blobs/h01/h23/<sha256><ext>`；
2. 单 SQLite `BEGIN IMMEDIATE` 事务内写入 `media_blobs`（`INSERT OR IGNORE`）、
   `media_logical_refs`（独立逻辑 URL，含归属与生命周期）及兼容写入 `user_resource_map`；
3. 当企业数据库尚未升级至 Schema v6 时（例如纯上游单测或未迁移旧库），严禁静默建表，
   平滑回落传统 `assets/input/` 落盘行为；
4. 逻辑删除仅标记 `media_logical_refs.deleted_at`，**绝不物理删除 `.blobs/` 底层对象**。
"""
from __future__ import annotations

import io
import os
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from enterprise import db as edb
from enterprise.media.drivers import LocalCasDriver, stripe_lock
from enterprise.media.paths import normalize_extension, normalize_media_logical_url, safe_join_under
from enterprise.migrations.media_cas_v6 import is_media_cas_schema_ready


_VALID_MEDIA_KINDS = frozenset({"image", "video", "audio", "workflow", "file"})
_VALID_SCOPES = frozenset({"personal", "department", "company"})


@dataclass(frozen=True)
class IngestResult:
    """媒体入库结果（逻辑 URL 对外保持 `/assets/...` 契约不变）。"""

    logical_url: str
    blob_sha256: str
    storage_key: str
    size_bytes: int
    deduplicated: bool
    used_cas: bool
    media_kind: str
    original_name: str
    mime_type: str
    physical_path: Path


def _normalize_media_kind(kind: str | None) -> str:
    val = str(kind or "file").strip().lower()
    return val if val in _VALID_MEDIA_KINDS else "file"


def _normalize_scope(scope: str | None) -> str:
    val = str(scope or "personal").strip().lower()
    return val if val in _VALID_SCOPES else "personal"


def _open_existing_db_if_v6_ready(eff_upload_root: Path | None = None) -> sqlite3.Connection | None:
    """仅当企业库存在、归属当前 upload_root 且已完成 Schema v6 迁移时返回可写连接；绝不静默建库或建表。"""
    if eff_upload_root is not None:
        try:
            default_root = Path(edb.PATH_ROOTS.UPLOAD_ROOT).resolve()
            if eff_upload_root.resolve() != default_root:
                return None
        except OSError:
            return None
    try:
        db_path = Path(edb.resolve_database_path(edb.PATH_ROOTS, edb.DB_PATH))
    except Exception:
        try:
            db_path = Path(edb.DB_PATH)
        except Exception:
            return None
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(str(db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if not is_media_cas_schema_ready(conn):
            conn.close()
            return None
        return conn
    except sqlite3.Error:
        return None


def _legacy_fallback_write(
    stream: BinaryIO,
    *,
    logical_url: str,
    upload_root: Path,
    assets_dir: Path | None,
    media_kind: str,
    original_name: str,
    mime_type: str,
    max_bytes: int | None,
) -> IngestResult:
    rel = logical_url[len("/assets/"):] if logical_url.startswith("/assets/") else logical_url.lstrip("/")
    base = Path(assets_dir).resolve() if assets_dir is not None else (upload_root / "assets").resolve()
    dest = safe_join_under(base, rel)
    if dest is None:
        raise ValueError("MEDIA_LEGACY_DEST_INVALID")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".tmp_{uuid.uuid4().hex}"
    total = 0
    try:
        with tmp.open("wb") as handle:
            while True:
                chunk = stream.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise ValueError("MEDIA_CAS_PAYLOAD_TOO_LARGE")
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return IngestResult(
        logical_url=logical_url,
        blob_sha256="",
        storage_key="",
        size_bytes=total,
        deduplicated=False,
        used_cas=False,
        media_kind=media_kind,
        original_name=original_name,
        mime_type=mime_type,
        physical_path=dest,
    )


def ingest_media_stream(
    stream: BinaryIO,
    *,
    logical_url: str,
    ext: str,
    original_name: str = "",
    media_kind: str = "file",
    mime_type: str = "",
    owner_user_id: str = "",
    scope: str = "personal",
    department_id: str = "",
    source: str = "upload",
    max_bytes: int | None = None,
    upload_root: Path | str | None = None,
    assets_dir: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> IngestResult:
    """将输入流按内容 SHA-256 去重写入不可变 `.blobs/` 并登记独立逻辑资产记录。"""
    norm_url = normalize_media_logical_url(logical_url)
    if not norm_url:
        raise ValueError("MEDIA_LOGICAL_URL_INVALID")
    norm_kind = _normalize_media_kind(media_kind)
    norm_scope = _normalize_scope(scope)
    norm_dept = str(department_id or "").strip() if norm_scope == "department" else ""
    norm_owner = str(owner_user_id or "").strip()
    norm_ext = normalize_extension(ext or Path(norm_url).suffix, ".bin")
    eff_assets_dir = Path(assets_dir).resolve() if assets_dir is not None else None
    if upload_root is not None:
        eff_upload_root = Path(upload_root).resolve()
    elif eff_assets_dir is not None and eff_assets_dir.name.lower() == "assets":
        eff_upload_root = eff_assets_dir.parent
    else:
        eff_upload_root = Path(edb.PATH_ROOTS.UPLOAD_ROOT).resolve()

    own_conn = conn is None
    db_conn = _open_existing_db_if_v6_ready(eff_upload_root) if own_conn else conn
    if db_conn is None or (not own_conn and not is_media_cas_schema_ready(db_conn)):
        return _legacy_fallback_write(
            stream,
            logical_url=norm_url,
            upload_root=eff_upload_root,
            assets_dir=eff_assets_dir,
            media_kind=norm_kind,
            original_name=original_name or Path(norm_url).name,
            mime_type=mime_type,
            max_bytes=max_bytes,
        )

    driver = LocalCasDriver(eff_upload_root)
    part_path: Path | None = None
    try:
        # 1. 在锁外流式写入 .blobs/.tmp/<uuid>.part 并边写边计算 SHA-256，不阻塞并发大文件 I/O
        part_path, sha256_hex, size_bytes = driver.stage_stream(stream, max_bytes=max_bytes)

        # 2. 按内容 SHA-256 分片锁 + SQLite BEGIN IMMEDIATE 原子串行化“查重→发布→入库”，
        #    彻底消除同内容不同扩展名（如 .png 与 .jpg）并发上传产生孤立物理 Blob 的竞态
        now = int(time.time())
        with stripe_lock(sha256_hex):
            if own_conn:
                db_conn.execute("BEGIN IMMEDIATE")

            existing_row = db_conn.execute(
                "SELECT storage_key, size_bytes, ext, mime_type FROM media_blobs WHERE sha256 = ?",
                (sha256_hex,),
            ).fetchone()
            existing_key = str(existing_row["storage_key"]) if existing_row is not None else ""

            blob_obj, created_new = driver.publish_staged(
                part_path,
                sha256_hex=sha256_hex,
                size_bytes=size_bytes,
                ext=norm_ext,
                mime_type=mime_type,
                existing_storage_key=existing_key,
            )
            part_path = None  # publish_staged 的 finally 已确保清理

            db_conn.execute(
                """
                INSERT OR IGNORE INTO media_blobs
                    (sha256, storage_driver, storage_key, size_bytes, mime_type, ext, immutability_verified, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    blob_obj.sha256,
                    blob_obj.storage_driver,
                    blob_obj.storage_key,
                    blob_obj.size_bytes,
                    blob_obj.mime_type,
                    blob_obj.ext,
                    blob_obj.immutability_verified,
                    now,
                ),
            )
            # 以数据库中实际胜出记录的 storage_key 为准（兼容多进程并发或崩溃恢复复用）
            winner = db_conn.execute(
                "SELECT storage_key, size_bytes, mime_type FROM media_blobs WHERE sha256 = ?",
                (blob_obj.sha256,),
            ).fetchone()
            canonical_key = str(winner["storage_key"]) if winner is not None else blob_obj.storage_key
            db_conn.execute(
                """
                INSERT INTO media_logical_refs
                    (logical_url, blob_sha256, owner_user_id, scope, department_id,
                     original_name, media_kind, source, deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                ON CONFLICT(logical_url) DO UPDATE SET
                    blob_sha256 = excluded.blob_sha256,
                    owner_user_id = CASE WHEN media_logical_refs.owner_user_id = '' THEN excluded.owner_user_id ELSE media_logical_refs.owner_user_id END,
                    original_name = COALESCE(NULLIF(excluded.original_name, ''), media_logical_refs.original_name),
                    media_kind = excluded.media_kind,
                    deleted_at = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    norm_url,
                    blob_obj.sha256,
                    norm_owner,
                    norm_scope,
                    norm_dept,
                    str(original_name or Path(norm_url).name)[:260],
                    norm_kind,
                    str(source or "upload")[:80],
                    now,
                    now,
                ),
            )
            if norm_owner:
                db_conn.execute(
                    """
                    INSERT OR IGNORE INTO user_resource_map (resource_url, user_id, source, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (norm_url, norm_owner, str(source or "upload")[:80], now),
                )
            if own_conn:
                db_conn.commit()

        physical_path = driver.resolve_local_path(canonical_key) or (driver.blobs_root / canonical_key)
        return IngestResult(
            logical_url=norm_url,
            blob_sha256=blob_obj.sha256,
            storage_key=canonical_key,
            size_bytes=size_bytes,
            deduplicated=(existing_row is not None) or (not created_new),
            used_cas=True,
            media_kind=norm_kind,
            original_name=str(original_name or Path(norm_url).name),
            mime_type=mime_type,
            physical_path=physical_path,
        )
    except Exception:
        if own_conn and db_conn.in_transaction:
            try:
                db_conn.rollback()
            except sqlite3.Error:
                pass
        if part_path is not None:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    finally:
        if own_conn:
            db_conn.close()


def ingest_media_bytes(data: bytes, **kwargs) -> IngestResult:
    """将内存字节块通过统一流式 CAS 去重入库。"""
    return ingest_media_stream(io.BytesIO(data), **kwargs)


def ingest_media_file(src_path: Path | str, **kwargs) -> IngestResult:
    """将本机可读文件流式去重入库（源文件保持原样不动）。"""
    with Path(src_path).open("rb") as handle:
        return ingest_media_stream(handle, **kwargs)


def soft_delete_logical_ref(
    logical_url: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """逻辑软删除指定媒体引用（仅设置 `deleted_at`，绝不删除物理 `.blobs/` 文件）。"""
    norm_url = normalize_media_logical_url(logical_url)
    if not norm_url:
        return False
    own_conn = conn is None
    db_conn = _open_existing_db_if_v6_ready() if own_conn else conn
    if db_conn is None:
        return False
    try:
        if not is_media_cas_schema_ready(db_conn):
            return False
        now = int(time.time())
        cur = db_conn.execute(
            """
            UPDATE media_logical_refs
            SET deleted_at = ?, updated_at = ?
            WHERE logical_url = ? AND deleted_at IS NULL
            """,
            (now, now, norm_url),
        )
        if own_conn:
            db_conn.commit()
        return cur.rowcount > 0
    finally:
        if own_conn:
            db_conn.close()


def restore_logical_ref(
    logical_url: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """恢复已软删除的逻辑媒体引用（因物理 Blob 完整保留，立即可再次读取）。"""
    norm_url = normalize_media_logical_url(logical_url)
    if not norm_url:
        return False
    own_conn = conn is None
    db_conn = _open_existing_db_if_v6_ready() if own_conn else conn
    if db_conn is None:
        return False
    try:
        if not is_media_cas_schema_ready(db_conn):
            return False
        now = int(time.time())
        cur = db_conn.execute(
            """
            UPDATE media_logical_refs
            SET deleted_at = NULL, updated_at = ?
            WHERE logical_url = ? AND deleted_at IS NOT NULL
            """,
            (now, norm_url),
        )
        if own_conn:
            db_conn.commit()
        return cur.rowcount > 0
    finally:
        if own_conn:
            db_conn.close()
