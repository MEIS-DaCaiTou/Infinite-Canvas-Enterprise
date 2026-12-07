"""三层空间（个人 / 部门公共 / 公司公共）与跨空间资源授权的 Schema v5 版本化迁移。

保持既有 v1/v2/v3/v4 表结构与快照哈希完全不变，以独立增量表承接项目、画布、
素材库、提示词库、本地素材目录、角色库的空间归属与跨空间只读媒体引用保护。
普通应用启动绝不隐式调用本迁移。
"""
from __future__ import annotations

import hashlib
import sqlite3
import time

from enterprise.migrations.canvas_workspace import release_registry as canvas_workspace_registry
from enterprise.migrations.versioned import MigrationStep


DDL: tuple[str, ...] = (
    """CREATE TABLE workspace_project_scopes (
        project_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL DEFAULT 'personal'
            CHECK (scope IN ('personal', 'department', 'company')),
        department_id TEXT NOT NULL DEFAULT '',
        owner_user_id TEXT NOT NULL DEFAULT '',
        contributor_user_id TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE workspace_canvas_scopes (
        canvas_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL DEFAULT 'personal'
            CHECK (scope IN ('personal', 'department', 'company')),
        department_id TEXT NOT NULL DEFAULT '',
        owner_user_id TEXT NOT NULL DEFAULT '',
        contributor_user_id TEXT NOT NULL DEFAULT '',
        source_canvas_id TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE workspace_asset_scopes (
        object_type TEXT NOT NULL
            CHECK (object_type IN ('library', 'category', 'item')),
        object_id TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT 'personal'
            CHECK (scope IN ('personal', 'department', 'company')),
        department_id TEXT NOT NULL DEFAULT '',
        owner_user_id TEXT NOT NULL DEFAULT '',
        contributor_user_id TEXT NOT NULL DEFAULT '',
        parent_library_id TEXT NOT NULL DEFAULT '',
        parent_category_id TEXT NOT NULL DEFAULT '',
        source_item_id TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (object_type, object_id)
    )""",
    """CREATE TABLE workspace_prompt_scopes (
        object_type TEXT NOT NULL
            CHECK (object_type IN ('library', 'category', 'item')),
        object_id TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT 'personal'
            CHECK (scope IN ('personal', 'department', 'company')),
        department_id TEXT NOT NULL DEFAULT '',
        owner_user_id TEXT NOT NULL DEFAULT '',
        contributor_user_id TEXT NOT NULL DEFAULT '',
        parent_library_id TEXT NOT NULL DEFAULT '',
        parent_category_id TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (object_type, object_id)
    )""",
    """CREATE TABLE workspace_local_folder_scopes (
        folder_path TEXT PRIMARY KEY,
        scope TEXT NOT NULL DEFAULT 'personal'
            CHECK (scope IN ('personal', 'department', 'company')),
        department_id TEXT NOT NULL DEFAULT '',
        owner_user_id TEXT NOT NULL DEFAULT '',
        contributor_user_id TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE workspace_character_scopes (
        character_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL DEFAULT 'personal'
            CHECK (scope IN ('personal', 'department', 'company')),
        department_id TEXT NOT NULL DEFAULT '',
        owner_user_id TEXT NOT NULL DEFAULT '',
        contributor_user_id TEXT NOT NULL DEFAULT '',
        storage_path TEXT NOT NULL DEFAULT '',
        source_character_id TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE resource_scope_grants (
        resource_url TEXT NOT NULL,
        scope TEXT NOT NULL
            CHECK (scope IN ('personal', 'department', 'company')),
        department_id TEXT NOT NULL DEFAULT '',
        granted_by TEXT NOT NULL DEFAULT '',
        ref_count INTEGER NOT NULL DEFAULT 1 CHECK (ref_count >= 0),
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (resource_url, scope, department_id)
    )""",
    """CREATE INDEX idx_workspace_project_scope_dept
        ON workspace_project_scopes (scope, department_id, owner_user_id)""",
    """CREATE INDEX idx_workspace_canvas_scope_dept
        ON workspace_canvas_scopes (scope, department_id, owner_user_id)""",
    """CREATE INDEX idx_workspace_asset_scope_dept
        ON workspace_asset_scopes (scope, department_id, owner_user_id, object_type)""",
    """CREATE INDEX idx_workspace_prompt_scope_dept
        ON workspace_prompt_scopes (scope, department_id, owner_user_id, object_type)""",
    """CREATE INDEX idx_workspace_local_folder_scope_dept
        ON workspace_local_folder_scopes (scope, department_id, owner_user_id)""",
    """CREATE INDEX idx_workspace_character_scope_dept
        ON workspace_character_scopes (scope, department_id, owner_user_id)""",
    """CREATE INDEX idx_resource_scope_grants_url
        ON resource_scope_grants (resource_url, ref_count)""",
)

REQUIRED_TABLES: tuple[str, ...] = (
    "workspace_project_scopes",
    "workspace_canvas_scopes",
    "workspace_asset_scopes",
    "workspace_prompt_scopes",
    "workspace_local_folder_scopes",
    "workspace_character_scopes",
    "resource_scope_grants",
)


def _ddl_object_name(sql: str) -> str:
    tokens = sql.split()
    return tokens[2]


def _backfill_existing_personal_records(conn: sqlite3.Connection) -> None:
    """将 11.3 存量已有 owner 映射的项目、画布、素材对象平滑回填为 personal 空间。"""
    now = int(time.time())
    conn.execute(
        """
        INSERT OR IGNORE INTO workspace_project_scopes
            (project_id, scope, department_id, owner_user_id, contributor_user_id, created_at, updated_at)
        SELECT project_id, 'personal', '', user_id, user_id, COALESCE(created_at, ?), COALESCE(created_at, ?)
        FROM user_project_map
        WHERE user_id IS NOT NULL AND trim(user_id) <> ''
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO workspace_canvas_scopes
            (canvas_id, scope, department_id, owner_user_id, contributor_user_id, source_canvas_id, created_at, updated_at)
        SELECT canvas_id, 'personal', '', user_id, user_id, '', COALESCE(created_at, ?), COALESCE(created_at, ?)
        FROM user_canvas_map
        WHERE user_id IS NOT NULL AND trim(user_id) <> ''
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO workspace_asset_scopes
            (object_type, object_id, scope, department_id, owner_user_id, contributor_user_id,
             parent_library_id, parent_category_id, source_item_id, created_at, updated_at)
        SELECT object_type, object_id, 'personal', '', user_id, user_id,
               COALESCE(parent_library_id, ''), COALESCE(parent_category_id, ''), '',
               COALESCE(created_at, ?), COALESCE(updated_at, COALESCE(created_at, ?))
        FROM user_asset_object_map
        WHERE object_type IN ('library', 'category', 'item')
          AND user_id IS NOT NULL AND trim(user_id) <> ''
        """,
        (now, now),
    )


def apply_in_transaction(conn: sqlite3.Connection) -> None:
    """在显式事务内创建 Schema v5 表与索引，并幂等回填存量个人归属记录。"""
    if not conn.in_transaction:
        raise RuntimeError("WORKSPACE_SCOPE_MIGRATION_TRANSACTION_REQUIRED")
    for sql in DDL:
        conn.execute(sql)
    _backfill_existing_personal_records(conn)


def validate_in_transaction(conn: sqlite3.Connection) -> bool:
    """核对 Schema v5 全部表和索引定义与外键完整性。"""
    for sql in DDL:
        name = _ddl_object_name(sql)
        row = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
        if not row or " ".join(str(row[0]).split()) != " ".join(sql.split()):
            return False
    return conn.execute("PRAGMA foreign_key_check").fetchone() is None


def is_workspace_scope_schema_ready(conn: sqlite3.Connection) -> bool:
    """只读检查当前数据库连接是否已包含全部 Schema v5 表。"""
    placeholders = ",".join("?" for _ in REQUIRED_TABLES)
    rows = conn.execute(
        f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",
        REQUIRED_TABLES,
    ).fetchall()
    found = {row[0] for row in rows}
    return found == set(REQUIRED_TABLES)


def release_registry() -> tuple[MigrationStep, ...]:
    """返回包含 v1 -> v5 的完整版本化迁移注册表。"""
    step = MigrationStep(
        "ice_workspace_scope_v5",
        4,
        5,
        hashlib.sha256("\n".join(DDL).encode("utf-8")).hexdigest(),
        apply_in_transaction,
        validate_in_transaction,
    )
    return (*canvas_workspace_registry(), step)


def candidate_registry() -> tuple[MigrationStep, ...]:
    return release_registry()
