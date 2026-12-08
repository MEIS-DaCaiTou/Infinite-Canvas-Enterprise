"""企业级媒体内容寻址去重（CAS）与跨环境分片归档会话的 Schema v6 版本化迁移。

严格延续 v1 → v2 → v3 → v4 → v5 → v6 连续迁移链，不修改已执行迁移 v1..v5 的
任何 DDL 或校验和；普通应用启动绝不隐式调用本迁移。
"""
from __future__ import annotations

import hashlib
import sqlite3

from enterprise.migrations.versioned import MigrationStep
from enterprise.migrations.workspace_scope_v5 import release_registry as workspace_scope_registry


DDL: tuple[str, ...] = (
    """CREATE TABLE media_blobs (
        sha256 TEXT PRIMARY KEY
            CHECK (length(sha256) = 64 AND sha256 = lower(sha256)),
        storage_driver TEXT NOT NULL DEFAULT 'local'
            CHECK (storage_driver IN ('local', 's3')),
        storage_key TEXT NOT NULL
            CHECK (length(trim(storage_key)) > 0),
        size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
        mime_type TEXT NOT NULL DEFAULT '',
        ext TEXT NOT NULL DEFAULT '',
        immutability_verified INTEGER NOT NULL DEFAULT 1
            CHECK (immutability_verified IN (0, 1)),
        created_at INTEGER NOT NULL CHECK (created_at >= 0)
    )""",
    """CREATE TABLE media_logical_refs (
        logical_url TEXT PRIMARY KEY
            CHECK (logical_url LIKE '/assets/%' OR logical_url LIKE '/output/%'),
        blob_sha256 TEXT NOT NULL
            REFERENCES media_blobs(sha256),
        owner_user_id TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT 'personal'
            CHECK (scope IN ('personal', 'department', 'company')),
        department_id TEXT NOT NULL DEFAULT '',
        original_name TEXT NOT NULL DEFAULT '',
        media_kind TEXT NOT NULL DEFAULT 'file'
            CHECK (media_kind IN ('image', 'video', 'audio', 'workflow', 'file')),
        source TEXT NOT NULL DEFAULT '',
        deleted_at INTEGER DEFAULT NULL,
        created_at INTEGER NOT NULL CHECK (created_at >= 0),
        updated_at INTEGER NOT NULL CHECK (updated_at >= 0)
    )""",
    """CREATE TABLE archive_import_sessions (
        session_id TEXT PRIMARY KEY
            CHECK (length(trim(session_id)) BETWEEN 8 AND 64),
        owner_user_id TEXT NOT NULL
            CHECK (length(trim(owner_user_id)) > 0),
        idempotency_key TEXT NOT NULL DEFAULT '',
        mode TEXT NOT NULL
            CHECK (mode IN ('new_canvas', 'append_workflow')),
        target_project_id TEXT NOT NULL DEFAULT 'default',
        target_canvas_id TEXT NOT NULL DEFAULT '',
        target_scope TEXT NOT NULL DEFAULT 'personal'
            CHECK (target_scope IN ('personal', 'department', 'company')),
        target_department_id TEXT NOT NULL DEFAULT '',
        filename TEXT NOT NULL DEFAULT '',
        total_size INTEGER NOT NULL CHECK (total_size > 0),
        expected_archive_sha256 TEXT NOT NULL DEFAULT '',
        chunk_size INTEGER NOT NULL CHECK (chunk_size >= 1048576 AND chunk_size <= 33554432),
        total_chunks INTEGER NOT NULL CHECK (total_chunks > 0 AND total_chunks <= 8192),
        received_chunks_json TEXT NOT NULL DEFAULT '{}',
        reserved_bytes INTEGER NOT NULL DEFAULT 0 CHECK (reserved_bytes >= 0),
        result_canvas_id TEXT NOT NULL DEFAULT '',
        applied_batch_id TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'uploading'
            CHECK (status IN ('uploading', 'committing', 'cancelling', 'finalizing', 'completed', 'failed', 'aborted', 'interrupted')),
        cancel_requested_at INTEGER DEFAULT NULL
            CHECK (cancel_requested_at IS NULL OR cancel_requested_at >= 0),
        cancel_requested_by TEXT NOT NULL DEFAULT '',
        temp_rel_dir TEXT NOT NULL DEFAULT '',
        result_json TEXT NOT NULL DEFAULT '',
        error_code TEXT NOT NULL DEFAULT '',
        error_message TEXT NOT NULL DEFAULT '',
        expires_at INTEGER NOT NULL CHECK (expires_at >= 0),
        created_at INTEGER NOT NULL CHECK (created_at >= 0),
        updated_at INTEGER NOT NULL CHECK (updated_at >= 0),
        CHECK (NOT (status IN ('finalizing', 'completed') AND cancel_requested_at IS NOT NULL))
    )""",
    """CREATE INDEX idx_media_blobs_driver_key
        ON media_blobs (storage_driver, storage_key)""",
    """CREATE INDEX idx_media_logical_refs_blob
        ON media_logical_refs (blob_sha256, deleted_at)""",
    """CREATE INDEX idx_media_logical_refs_owner
        ON media_logical_refs (owner_user_id, deleted_at, created_at)""",
    """CREATE INDEX idx_media_logical_refs_scope
        ON media_logical_refs (scope, department_id, deleted_at)""",
    """CREATE INDEX idx_archive_import_owner_status
        ON archive_import_sessions (owner_user_id, status, expires_at)""",
    """CREATE UNIQUE INDEX idx_archive_import_owner_idempotency
        ON archive_import_sessions (owner_user_id, idempotency_key)
        WHERE idempotency_key != ''""",
    """CREATE UNIQUE INDEX idx_archive_import_result_canvas
        ON archive_import_sessions (result_canvas_id)
        WHERE result_canvas_id != ''""",
)

REQUIRED_TABLES: tuple[str, ...] = (
    "media_blobs",
    "media_logical_refs",
    "archive_import_sessions",
)


def _ddl_object_name(sql: str) -> str:
    """从 CREATE TABLE / CREATE [UNIQUE] INDEX 语句中解析对象名。"""
    tokens = sql.split()
    if len(tokens) >= 4 and tokens[0].upper() == "CREATE" and tokens[1].upper() == "UNIQUE":
        return tokens[3]
    return tokens[2]


def apply_in_transaction(conn: sqlite3.Connection) -> None:
    """在显式事务内创建 Schema v6 全部增量表与索引（零改动既有业务数据与物理文件）。"""
    if not conn.in_transaction:
        raise RuntimeError("MEDIA_CAS_MIGRATION_TRANSACTION_REQUIRED")
    for sql in DDL:
        conn.execute(sql)


def validate_in_transaction(conn: sqlite3.Connection) -> bool:
    """核对 Schema v6 全部表与索引定义与外键完整性。"""
    for sql in DDL:
        name = _ddl_object_name(sql)
        row = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
        if not row or " ".join(str(row[0]).split()) != " ".join(sql.split()):
            return False
    return conn.execute("PRAGMA foreign_key_check").fetchone() is None


def is_media_cas_schema_ready(conn: sqlite3.Connection) -> bool:
    """只读检查当前数据库连接是否已包含全部 Schema v6 表。"""
    placeholders = ",".join("?" for _ in REQUIRED_TABLES)
    rows = conn.execute(
        f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",
        REQUIRED_TABLES,
    ).fetchall()
    found = {row[0] for row in rows}
    return found == set(REQUIRED_TABLES)


def release_registry() -> tuple[MigrationStep, ...]:
    """返回包含 v1 -> v6 的完整连续版本化迁移注册表。"""
    step = MigrationStep(
        "ice_media_cas_v6",
        5,
        6,
        hashlib.sha256("\n".join(DDL).encode("utf-8")).hexdigest(),
        apply_in_transaction,
        validate_in_transaction,
    )
    return (*workspace_scope_registry(), step)


def candidate_registry() -> tuple[MigrationStep, ...]:
    return release_registry()
