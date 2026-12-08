"""Schema v6 第一阶段（上传去重、旧素材双栈兼容、连续升级与故障恢复）全项验收测试。

覆盖设计文档 v2.2 阶段 1 全部准出门禁：
- A1–A4：共用注册表一致性、v4→v5→v6 两步预置与未预置拒绝、普通启动零静默改表、迁移/启动失败恢复；
- B1–B2：全量读取入口 R1–R9 双栈解析（CAS + 存量旧图 + Range 视频 + 防写 .blobs）、可变目录与 AI 产物零破坏；
- C1–C3：上传/工作流导入去重与多租户隔离、v5+v6 软删/公共撤下/个人副本联合生命周期与 /.blobs/ 硬阻断、Windows NTFS 10 并发同文件上传。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import io
import json
import sqlite3
import struct
import threading
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from enterprise import db as edb
from enterprise import interceptors
from enterprise.character_repository import CharacterRepository
from enterprise.characters import Characters
from enterprise.media.drivers import LocalCasDriver
from enterprise.media.ingest import (
    ingest_media_bytes,
    restore_logical_ref,
    soft_delete_logical_ref,
)
from enterprise.media.paths import is_forbidden_blob_url, is_path_inside_blobs
from enterprise.media.resolver import resolve_readable_file, resolve_readable_media
from enterprise.migrations.canvas_workspace import release_registry as v4_registry
from enterprise.migrations.media_cas_v6 import (
    is_media_cas_schema_ready,
    release_registry as v6_registry,
)
from enterprise.migrations.versioned import (
    LEDGER_TABLE,
    apply_versioned_migrations,
    initialize_current_schema_in_transaction,
    inspect_schema_metadata,
    migration_registry_sha256,
    schema_snapshot_sha256,
)
from enterprise.migrations.workspace_scope_v5 import (
    is_workspace_scope_schema_ready,
    release_registry as v5_registry,
)
from enterprise.ops.update.mvp import (
    RELEASE_MIGRATIONS,
    UpdateMvpError,
    _database_update_plan,
    execute_update_job,
)
from enterprise.paths import derive_development_path_roots
from enterprise.policies import workspace_scope as ws_scope
from enterprise.release.release_builder_v2 import _versioned_database_snapshot
from enterprise.tests.test_department_governance import baseline
from enterprise.tests.test_update_mvp_1 import _execution_fixture


def _make_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """生成真实有效的纯色 PNG 图片字节。"""
    r, g, b = rgb
    raw = b"".join(b"\x00" + bytes([r, g, b]) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


@pytest.fixture(scope="module")
def v6_snapshots(tmp_path_factory):
    root = tmp_path_factory.mktemp("v6-release-snapshots")
    repo = Path(__file__).resolve().parents[2]
    return {
        v: json.loads(_versioned_database_snapshot(repo, root / f"v{v}.json", schema_version=v))
        for v in (2, 4, 5, 6)
    }


class _ManifestStub:
    def __init__(self, evidence: dict, *, forward: bool = False):
        self.evidence = evidence
        self.forward = forward

    def section(self, name: str):
        assert name == "database_contract"
        raw = json.dumps(self.evidence).encode("utf-8")
        return {
            "schema_id": self.evidence["schema_id"],
            "migration_ids": self.evidence["migration_ids"],
            "ops3b_activation_eligible": True,
            "migration_compatibility": "versioned-forward-migration" if self.forward else "same-schema-no-migration",
            "rollback_classification": "database-backup-restore" if self.forward else "code-release-pointer",
            "schema_snapshot_path": "release-evidence/database-schema.json",
            "schema_snapshot_sha256": hashlib.sha256(raw).hexdigest(),
        }


def _plan_v6(root: Path, database: Path, source: dict, target: dict, *, forward: bool = False, registry=None):
    for side, payload in (("source", source), ("target", target)):
        path = root / side / "release-evidence" / "database-schema.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    return _database_update_plan(
        source_root=root / "source",
        target_root=root / "target",
        source_manifest=_ManifestStub(source, forward=forward),
        target_manifest=_ManifestStub(target, forward=forward),
        database_path=database,
        registry=RELEASE_MIGRATIONS if registry is None else registry,
        operation_id="v6-upgrade-test",
    )


def _seed_v4_11_3_copy(tmp_path: Path, snap_v4: dict) -> Path:
    db_path = tmp_path / "data" / "enterprise.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    baseline(db_path)
    apply_versioned_migrations(
        db_path,
        tmp_path / "seed-backups",
        operation_id="seed-11-3-v4",
        target_version=4,
        expected_target_schema_sha256=snap_v4["schema_objects_sha256"],
        registry=v4_registry(),
    )
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) "
            "VALUES ('u_113_a','designer_113','hash_v4','11.3设计师',0,'user',1,1,1000)"
        )
        conn.execute("INSERT INTO user_project_map(user_id,project_id,created_at) VALUES ('u_113_a','proj_113_1',1000)")
        conn.execute("INSERT INTO user_canvas_map(user_id,canvas_id,created_at) VALUES ('u_113_a','canvas_113_1',1000)")
        conn.execute(
            "INSERT INTO user_resource_map(user_id,resource_url,source,created_at) "
            "VALUES ('u_113_a','/assets/output/legacy_113.png','generation',1000)"
        )
        conn.commit()
    assert inspect_schema_metadata(db_path)["schema_version"] == 4
    assert inspect_schema_metadata(db_path)["schema_sha256"] == snap_v4["schema_objects_sha256"]
    return db_path


@pytest.fixture
def env_v6(tmp_path: Path, monkeypatch):
    """构建隔离的 Schema v6 运行环境与多租户账号，并将 main.py / enterprise 指向隔离路径。"""
    from enterprise import paths as enterprise_paths

    roots = derive_development_path_roots(tmp_path)
    # The path-contract suite deliberately clears the process root after each
    # test. Install this fixture's own roots before main's first import, and
    # restore the previous process context through monkeypatch on teardown.
    monkeypatch.setattr(enterprise_paths, "_installed_roots", None)
    enterprise_paths.install_path_roots_for_process(roots)
    for d in (
        roots.APP_ROOT / "static",
        roots.DATA_ROOT / "canvases",
        roots.DATA_ROOT / "conversations",
        roots.UPLOAD_ROOT / "assets" / "input",
        roots.UPLOAD_ROOT / "assets" / "output",
        roots.UPLOAD_ROOT / "assets" / "library",
        roots.UPLOAD_ROOT / "assets" / "uploads",
        roots.UPLOAD_ROOT / "output",
        roots.CACHE_ROOT / "media_previews",
    ):
        d.mkdir(parents=True, exist_ok=True)

    import main as app_main

    db_path = roots.DATA_ROOT / "enterprise.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        edb.ensure_db_schema_in_connection(conn)
        conn.execute("BEGIN IMMEDIATE")
        initialize_current_schema_in_transaction(conn, registry=v6_registry())
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_sys", "sysadmin", "h", "系统管理员", 1, "super_admin", 1, 1, 100),
        )
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_a", "member_a", "h", "设计成员A", 0, "user", 1, 1, 100),
        )
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_b", "member_b", "h", "设计成员B", 0, "user", 1, 1, 100),
        )
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_d", "member_d", "h", "设计成员D", 0, "user", 1, 1, 100),
        )
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_c", "member_c", "h", "市场成员C", 0, "user", 1, 1, 100),
        )
        conn.execute("INSERT INTO departments(id,name,active) VALUES ('dept_design','设计部',1)")
        conn.execute("INSERT INTO departments(id,name,active) VALUES ('dept_mkt','市场部',1)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_a','dept_design',0)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_b','dept_design',0)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_d','dept_design',0)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_c','dept_mkt',0)")
        conn.commit()

    monkeypatch.setattr(edb, "PATH_ROOTS", roots)
    monkeypatch.setattr(edb, "DB_PATH", str(db_path))
    monkeypatch.setattr(interceptors, "PATH_ROOTS", roots)
    monkeypatch.setattr(interceptors, "_CANVAS_DATA_DIR", roots.DATA_ROOT / "canvases")
    monkeypatch.setattr(interceptors, "_ASSET_LIBRARY_FILE", roots.DATA_ROOT / "asset_library.json")

    assets_dir = str(roots.UPLOAD_ROOT / "assets")
    output_dir = str(roots.UPLOAD_ROOT / "output")
    monkeypatch.setattr(app_main, "ASSETS_DIR", assets_dir)
    monkeypatch.setattr(app_main, "OUTPUT_DIR", output_dir)
    monkeypatch.setattr(app_main, "OUTPUT_INPUT_DIR", str(roots.UPLOAD_ROOT / "assets" / "input"))
    monkeypatch.setattr(app_main, "OUTPUT_OUTPUT_DIR", str(roots.UPLOAD_ROOT / "assets" / "output"))
    monkeypatch.setattr(app_main, "ASSET_LIBRARY_DIR", str(roots.UPLOAD_ROOT / "assets" / "library"))
    monkeypatch.setattr(app_main, "LOCAL_UPLOAD_DIR", str(roots.UPLOAD_ROOT / "assets" / "uploads"))
    monkeypatch.setattr(app_main, "MEDIA_PREVIEW_DIR", str(roots.CACHE_ROOT / "media_previews"))
    monkeypatch.setattr(app_main, "COMFYUI_INSTANCES", [])
    # 同步刷新静态挂载目录，使 CasFallbackStaticFiles 使用隔离目录
    for route in app_main.app.routes:
        if getattr(route, "name", "") == "assets":
            monkeypatch.setattr(route.app, "directory", assets_dir)
        elif getattr(route, "name", "") == "output":
            monkeypatch.setattr(route.app, "directory", output_dir)

    users = {
        "sys": {"user_id": "u_sys", "username": "sysadmin", "role": "super_admin", "is_admin": True, "auth_version": 1},
        "a": {"user_id": "u_a", "username": "member_a", "role": "user", "is_admin": False, "auth_version": 1},
        "b": {"user_id": "u_b", "username": "member_b", "role": "user", "is_admin": False, "auth_version": 1},
        "d": {"user_id": "u_d", "username": "member_d", "role": "user", "is_admin": False, "auth_version": 1},
        "c": {"user_id": "u_c", "username": "member_c", "role": "user", "is_admin": False, "auth_version": 1},
    }
    return {"roots": roots, "db_path": db_path, "users": users, "main": app_main}


# ── A1–A4：Schema v6 迁移链、统一注册表、普通启动零改表与故障恢复 ─────────────

def test_a1_a2_v6_fresh_install_and_v4_v5_v6_continuous_upgrade_match_exact_schema_sha(
    tmp_path, monkeypatch, v6_snapshots
):
    """A1 & A2：全新 v6 安装、11.3(v4)→v5→v6 连续升级、v5→v6 升级三者 schema_sha256 100% 一致，且校验和与 CHECK 约束完好。"""
    from enterprise.tests import test_install_mvp_1 as fixture

    # 1. 全新安装直接落地 v6
    monkeypatch.setattr(fixture._Manifest, "schema_version", 6)
    monkeypatch.setattr(fixture, "_fixture_schema_bytes", lambda: json.dumps(v6_snapshots[6]).encode("utf-8"))
    original_section = fixture._Manifest.section

    def section(self, name):
        result = original_section(self, name)
        if name == "database_contract":
            result["migration_ids"] = v6_snapshots[6]["migration_ids"]
        return result

    monkeypatch.setattr(fixture._Manifest, "section", section)
    result, roots = fixture._install(monkeypatch, tmp_path / "fresh-v6")
    fresh_db = roots.DATA_ROOT / "enterprise.db"
    fresh_meta = inspect_schema_metadata(fresh_db)
    assert fresh_meta["schema_version"] == 6
    assert fresh_meta["migration_ids"] == [step.migration_id for step in v6_registry()]
    assert result.pointer_published and result.active_super_admin_count == 1

    # 校验 v2.2 表级 CHECK 约束：带 cancel_requested_at 的会话严禁跃迁到 finalizing/completed
    with closing(sqlite3.connect(fresh_db)) as conn:
        assert is_media_cas_schema_ready(conn) is True
        conn.execute(
            """
            INSERT INTO archive_import_sessions
                (session_id, owner_user_id, mode, total_size, chunk_size, total_chunks,
                 status, cancel_requested_at, cancel_requested_by, expires_at, created_at, updated_at)
            VALUES ('sess_check_001', 'u1', 'new_canvas', 1024, 1048576, 1,
                    'cancelling', 1796600000, 'u1', 1796686400, 1796600000, 1796600000)
            """
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE archive_import_sessions SET status='finalizing' WHERE session_id='sess_check_001'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE archive_import_sessions SET status='completed' WHERE session_id='sess_check_001'")
        conn.rollback()

    # 2. 11.3 (v4) 副本：未预置 v6 注册表直接跨步升级被拒绝且零改库
    v4_db = _seed_v4_11_3_copy(tmp_path / "upgrade-v4-to-v6", v6_snapshots[4])
    original_v4_bytes = v4_db.read_bytes()
    with closing(sqlite3.connect(v4_db)) as conn:
        v1_to_v4_checksums = conn.execute(
            f"SELECT migration_id, checksum_sha256 FROM {LEDGER_TABLE} ORDER BY to_version"
        ).fetchall()

    legacy_113_evidence = {
        **v6_snapshots[4],
        "migration_registry_sha256": migration_registry_sha256(v4_registry()),
        "versioned_migration_ids": [step.migration_id for step in v4_registry()],
    }
    with pytest.raises(UpdateMvpError, match="SYSTEM_UPDATE_DATABASE_SOURCE_IDENTITY_MISMATCH"):
        _plan_v6(tmp_path / "unstaged", v4_db, legacy_113_evidence, v6_snapshots[6], forward=True)
    assert v4_db.read_bytes() == original_v4_bytes

    # 先预置 v6 注册表（不改库）
    staged = _plan_v6(tmp_path / "stage", v4_db, legacy_113_evidence, v6_snapshots[4], forward=False)
    assert staged["mode"] == "same-schema-no-migration" and staged["registry_staged"] is True
    assert v4_db.read_bytes() == original_v4_bytes

    # 再连续执行 v4 -> v5 -> v6 前向迁移
    ready = _plan_v6(tmp_path / "forward", v4_db, v6_snapshots[4], v6_snapshots[6], forward=True)
    assert ready["mode"] == "versioned-forward-migration"
    assert ready["source_schema_version"] == 4
    assert ready["target_schema_version"] == 6
    assert ready["migration_ids"] == ["ice_workspace_scope_v5", "ice_media_cas_v6"]

    exec_roots, store, job, pointer, calls, launcher = _execution_fixture(
        tmp_path / "exec-v4-v6",
        monkeypatch,
        target_health_exit=0,
        database_update=ready,
        migration_target=True,
    )
    assert execute_update_job(exec_roots, job, database_path=v4_db, launcher=launcher) == 0
    assert store.read_status(job)["state"] == "SUCCEEDED"
    assert pointer.release.release_id == "release-B"

    upgraded_v4_meta = inspect_schema_metadata(v4_db)
    assert upgraded_v4_meta["schema_version"] == 6
    assert upgraded_v4_meta["schema_sha256"] == fresh_meta["schema_sha256"]

    with closing(sqlite3.connect(v4_db)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert is_workspace_scope_schema_ready(conn) is True
        assert is_media_cas_schema_ready(conn) is True
        assert (
            conn.execute(
                f"SELECT migration_id, checksum_sha256 FROM {LEDGER_TABLE} WHERE to_version <= 4 ORDER BY to_version"
            ).fetchall()
            == v1_to_v4_checksums
        )
        # 11.3 存量数据与 v5 个人空间回填完整保留
        assert conn.execute("SELECT username FROM users WHERE id='u_113_a'").fetchone()[0] == "designer_113"
        assert conn.execute(
            "SELECT scope, owner_user_id FROM workspace_canvas_scopes WHERE canvas_id='canvas_113_1'"
        ).fetchone() == ("personal", "u_113_a")

    # 3. v5 -> v6 单步升级最终 schema_sha256 与全新安装及 v4→v5→v6 完全一致
    v5_db = _seed_v4_11_3_copy(tmp_path / "upgrade-v5-to-v6", v6_snapshots[4])
    apply_versioned_migrations(
        v5_db,
        tmp_path / "b-v5",
        operation_id="to-v5",
        target_version=5,
        expected_target_schema_sha256=v6_snapshots[5]["schema_objects_sha256"],
        registry=v5_registry(),
    )
    with closing(sqlite3.connect(v5_db)) as conn:
        v1_to_v5_checksums = conn.execute(
            f"SELECT migration_id, checksum_sha256 FROM {LEDGER_TABLE} ORDER BY to_version"
        ).fetchall()
    apply_versioned_migrations(
        v5_db,
        tmp_path / "b-v6",
        operation_id="to-v6",
        target_version=6,
        expected_target_schema_sha256=v6_snapshots[6]["schema_objects_sha256"],
        registry=v6_registry(),
    )
    v5_to_v6_meta = inspect_schema_metadata(v5_db)
    assert v5_to_v6_meta["schema_version"] == 6
    assert v5_to_v6_meta["schema_sha256"] == fresh_meta["schema_sha256"]
    with closing(sqlite3.connect(v5_db)) as conn:
        assert (
            conn.execute(
                f"SELECT migration_id, checksum_sha256 FROM {LEDGER_TABLE} WHERE to_version <= 5 ORDER BY to_version"
            ).fetchall()
            == v1_to_v5_checksums
        )


def test_a3_normal_startup_never_mutates_v4_or_v5_and_cli_accepts_v6(tmp_path, monkeypatch, v6_snapshots):
    """A3：普通启动 db.init_db() 绝不在 v4/v5 库上静默建 v6 表；开发预检只报错不改库；CLI 支持 --database-schema-version 6。"""
    from tools.check_development_runtime import check_instance, initialize_instance

    v5_db = _seed_v4_11_3_copy(tmp_path / "v5-base", v6_snapshots[4])
    apply_versioned_migrations(
        v5_db,
        tmp_path / "b-v5",
        operation_id="init-v5",
        target_version=5,
        expected_target_schema_sha256=v6_snapshots[5]["schema_objects_sha256"],
        registry=v5_registry(),
    )
    meta_before = inspect_schema_metadata(v5_db)
    monkeypatch.setattr(edb, "PATH_ROOTS", derive_development_path_roots(tmp_path / "v5-base"))
    monkeypatch.setattr(edb, "DB_PATH", str(v5_db))
    edb.init_db()
    meta_after = inspect_schema_metadata(v5_db)
    assert meta_after["schema_version"] == 5
    assert meta_after["schema_sha256"] == meta_before["schema_sha256"]
    with closing(sqlite3.connect(v5_db)) as conn:
        assert is_media_cas_schema_ready(conn) is False

    # 开发预检面对 v5 只报错不改库
    dev_v5_root = tmp_path / "dev-v5"
    (dev_v5_root / "data").mkdir(parents=True)
    (dev_v5_root / "enterprise.env").write_text(
        "ADMIN_USERNAME=devadmin\nADMIN_PASSWORD=fixture-local-dev-password-123\n",
        encoding="utf-8",
    )
    dev_v5_db = dev_v5_root / "data" / "enterprise.db"
    dev_v5_db.write_bytes(v5_db.read_bytes())
    before_bytes = dev_v5_db.read_bytes()
    errs = check_instance(dev_v5_root)
    assert any("schema 6" in e for e in errs)
    assert dev_v5_db.read_bytes() == before_bytes

    # 新开发实例初始化直接落地 v6
    dev_v6_root = tmp_path / "dev-v6"
    dev_v6_root.mkdir()
    (dev_v6_root / "enterprise.env").write_text(
        "ADMIN_USERNAME=devadmin\nADMIN_PASSWORD=fixture-local-dev-password-123\n",
        encoding="utf-8",
    )
    initialize_instance(dev_v6_root)
    assert check_instance(dev_v6_root) == []
    assert inspect_schema_metadata(dev_v6_root / "data" / "enterprise.db")["schema_version"] == 6

    # 发布构建 CLI 接受 --database-schema-version 6
    cli_path = Path(__file__).resolve().parents[2] / "tools" / "build_release_manifest_v2.py"
    spec = importlib.util.spec_from_file_location("ice_build_release_v2_cli_v6", cli_path)
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)
    parsed = cli_mod._parser().parse_args([
        "build",
        "--repo", str(tmp_path),
        "--output-root", str(tmp_path / "out"),
        "--runtime-root", str(tmp_path / "rt"),
        "--runtime-evidence-root", str(tmp_path / "ev"),
        "--database-schema-version", "6",
        "--database-contract-mode", "versioned-forward-migration",
    ])
    assert parsed.database_schema_version == 6


@pytest.mark.parametrize("failure_mode", ["migration_validation", "target_start", "target_health"])
def test_a4_v4_to_v6_migration_or_startup_failure_restores_exact_v4_database(
    tmp_path, monkeypatch, v6_snapshots, failure_mode
):
    """A4：v4 → v6 迁移校验失败、目标启动失败或健康检查失败时，均自动还原字节级一致的 v4 备份并拉起原版本。"""
    import enterprise.ops.update.mvp as mvp_mod

    database = _seed_v4_11_3_copy(tmp_path / failure_mode, v6_snapshots[4])
    before_sha = hashlib.sha256(database.read_bytes()).hexdigest()
    ready = _plan_v6(tmp_path / f"plan-{failure_mode}", database, v6_snapshots[4], v6_snapshots[6], forward=True)
    roots, store, job, pointer, calls, launcher = _execution_fixture(
        tmp_path / f"exec-{failure_mode}",
        monkeypatch,
        target_start_exit=2 if failure_mode == "target_start" else 0,
        target_health_exit=2 if failure_mode == "target_health" else 0,
        database_update=ready,
        migration_target=True,
    )

    if failure_mode == "migration_validation":
        real_apply = mvp_mod.apply_versioned_migrations

        def _inject_fail(*args, **kwargs):
            kwargs["expected_target_schema_sha256"] = "0" * 64
            return real_apply(*args, **kwargs)

        monkeypatch.setattr(mvp_mod, "apply_versioned_migrations", _inject_fail)

    exit_code = execute_update_job(roots, job, database_path=database, launcher=launcher)
    assert exit_code != 0
    assert pointer.release.release_id == "release-A"
    status = store.read_status(job)
    if failure_mode == "migration_validation":
        assert status["state"] == "FAILED"
        assert hashlib.sha256(database.read_bytes()).hexdigest() == before_sha
    else:
        assert status["state"] == "ROLLED_BACK"
        assert status["database_restored"] is True
    assert inspect_schema_metadata(database)["schema_version"] == 4
    assert calls[-2:] == [("release-A", "start"), ("release-A", "health")]
    with closing(sqlite3.connect(database)) as conn:
        assert is_media_cas_schema_ready(conn) is False
        assert conn.execute("SELECT username FROM users WHERE id='u_113_a'").fetchone()[0] == "designer_113"


# ── B1–B2：全量读入口 R1–R9 双栈解析、旧素材与可变目录兼容 ──────────────────

def test_b1_b2_all_read_entries_r1_to_r9_dual_stack_cas_and_legacy_plus_mutable_dir_safety(env_v6):
    """B1 & B2：对仅存于 .blobs/ 的新上传媒体与存量旧目录媒体跑通 R1–R9 全量读取入口，且不破坏可变目录与 .blobs 不可变性。"""
    roots = env_v6["roots"]
    app_main = env_v6["main"]

    legacy_png = _make_png(48, 32, (20, 140, 220))
    cas_png = _make_png(64, 48, (220, 90, 40))
    cas_video_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"V" * 2048)

    # 1. 写入存量旧目录文件（AI 输出目录与根 /output/ 目录、可变本地素材目录）
    legacy_out_file = roots.UPLOAD_ROOT / "assets" / "output" / "legacy_ai_out.png"
    legacy_out_file.write_bytes(legacy_png)
    legacy_root_out = roots.UPLOAD_ROOT / "output" / "legacy_root.png"
    legacy_root_out.write_bytes(legacy_png)
    mutable_upload = roots.UPLOAD_ROOT / "assets" / "uploads" / "editable_brand.png"
    mutable_upload.write_bytes(legacy_png)

    # 2. 经 CAS 入库两张相同图片（逻辑 URL 不同，物理仅 1 份 .blobs）和一段视频（仅存于 .blobs/）
    ing_a = ingest_media_bytes(
        cas_png,
        logical_url="/assets/input/cas_photo_a.png",
        ext=".png",
        original_name="brand_origin.png",
        media_kind="image",
        mime_type="image/png",
        owner_user_id="u_a",
        source="test_b1",
        upload_root=roots.UPLOAD_ROOT,
    )
    ing_b = ingest_media_bytes(
        cas_png,
        logical_url="/assets/input/cas_photo_b.png",
        ext=".png",
        original_name="brand_copy.png",
        media_kind="image",
        mime_type="image/png",
        owner_user_id="u_b",
        source="test_b1",
        upload_root=roots.UPLOAD_ROOT,
    )
    ing_vid = ingest_media_bytes(
        cas_video_bytes,
        logical_url="/assets/input/cas_clip.mp4",
        ext=".mp4",
        original_name="clip.mp4",
        media_kind="video",
        mime_type="video/mp4",
        owner_user_id="u_a",
        source="test_b1",
        upload_root=roots.UPLOAD_ROOT,
    )

    assert ing_a.used_cas is True and ing_a.deduplicated is False
    assert ing_b.used_cas is True and ing_b.deduplicated is True
    assert ing_a.blob_sha256 == ing_b.blob_sha256
    assert ing_a.physical_path == ing_b.physical_path
    # CAS 文件严禁写入 assets/input/ 目录
    assert not (roots.UPLOAD_ROOT / "assets" / "input" / "cas_photo_a.png").exists()
    assert not (roots.UPLOAD_ROOT / "assets" / "input" / "cas_clip.mp4").exists()

    # R2 & R5：output_file_from_url、runninghub_local_asset_path、local_media_file_by_basename
    assert app_main.output_file_from_url("/assets/output/legacy_ai_out.png") == str(legacy_out_file.resolve())
    assert app_main.output_file_from_url("/output/legacy_root.png") == str(legacy_root_out.resolve())
    assert app_main.output_file_from_url("/assets/input/cas_photo_a.png") == str(ing_a.physical_path.resolve())
    assert app_main.output_file_from_url({"url": "/assets/input/cas_photo_a.png?v=2"}) == str(ing_a.physical_path.resolve())
    assert app_main.runninghub_local_asset_path("/input/cas_photo_a.png") == str(ing_a.physical_path.resolve())
    assert app_main.runninghub_local_asset_path("/assets/input/cas_photo_a.png") == str(ing_a.physical_path.resolve())
    assert app_main.local_media_file_by_basename("cas_photo_a.png") == str(ing_a.physical_path.resolve())
    assert app_main.local_media_file_by_basename("legacy_ai_out.png") == str(legacy_out_file.resolve())

    # R8：参考图编码 & convert_output_to_jpg 严禁写入 .blobs/ 或返回 /.blobs/ URL
    data_url = app_main.reference_to_data_url({"url": "/assets/input/cas_photo_a.png"})
    assert data_url and data_url.startswith("data:image/")
    jpg_url = app_main.convert_output_to_jpg("/assets/input/cas_photo_a.png")
    assert jpg_url.startswith("/assets/output/") and ".blobs" not in jpg_url
    assert not list((roots.UPLOAD_ROOT / "assets" / ".blobs").rglob("*.jpg"))

    # R9：视频参考探测解析器可解析仅存于 CAS 的视频文件
    from enterprise.video_reference_preparation import VideoReferencePreparation

    probed_paths = []
    prep = VideoReferencePreparation(
        resolve_file=lambda ref, kind: app_main.output_file_from_url(ref["url"]),
        probe=lambda path: (probed_paths.append(path), {"width": 640, "height": 360, "duration": 2.0, "has_audio": False})[1],
    )
    resolved_r9 = prep.resolve_file({"url": "/assets/input/cas_clip.mp4"}, "video")
    assert resolved_r9 == str(ing_vid.physical_path.resolve())

    # R1、R3、R4、R6、R7：真实 HTTP 路由双栈测试
    async def _http_checks():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_main.app), base_url="http://test") as client:
            # R1：静态挂载 GET / HEAD（CAS 图、旧图、/output 旧图）+ Range 206 视频 + /.blobs/ 硬拦截
            r_cas = await client.get("/assets/input/cas_photo_a.png")
            assert r_cas.status_code == 200 and r_cas.content == cas_png
            r_cas_head = await client.head("/assets/input/cas_photo_a.png")
            assert r_cas_head.status_code == 200 and int(r_cas_head.headers["content-length"]) == len(cas_png)

            r_leg = await client.get("/assets/output/legacy_ai_out.png")
            assert r_leg.status_code == 200 and r_leg.content == legacy_png
            r_out = await client.get("/output/legacy_root.png")
            assert r_out.status_code == 200 and r_out.content == legacy_png

            r_range = await client.get("/assets/input/cas_clip.mp4", headers={"Range": "bytes=0-15"})
            assert r_range.status_code == 206 and len(r_range.content) == 16
            assert r_range.content == cas_video_bytes[:16]

            for bad_blob in (
                f"/assets/.blobs/{ing_a.storage_key}",
                f"/assets/%2eblobs/{ing_a.storage_key}",
                f"/assets/%252eblobs/{ing_a.storage_key}",
            ):
                assert (await client.get(bad_blob)).status_code == 404
                assert (await client.head(bad_blob)).status_code == 404

            # R3：/api/media-preview 对 CAS 与旧图均返回 200，且同 Blob 跨逻辑 URL 共享缩略图缓存
            r_prev_a = await client.get("/api/media-preview", params={"url": "/assets/input/cas_photo_a.png", "w": 64})
            assert r_prev_a.status_code == 200 and len(r_prev_a.content) > 0
            cache_files_after_a = sorted(p.name for p in (roots.CACHE_ROOT / "media_previews").glob("*"))
            r_prev_b = await client.get("/api/media-preview", params={"url": "/assets/input/cas_photo_b.png", "w": 64})
            assert r_prev_b.status_code == 200 and r_prev_b.content == r_prev_a.content
            cache_files_after_b = sorted(p.name for p in (roots.CACHE_ROOT / "media_previews").glob("*"))
            assert cache_files_after_a == cache_files_after_b
            assert (await client.get("/api/media-preview", params={"url": "/assets/output/legacy_ai_out.png", "w": 64})).status_code == 200
            assert (await client.get("/api/media-preview", params={"url": f"/assets/.blobs/{ing_a.storage_key}", "w": 64})).status_code == 404

            # R4：/api/image-jpeg
            r_jpg = await client.get("/api/image-jpeg", params={"url": "/assets/input/cas_photo_a.png", "w": 64})
            assert r_jpg.status_code == 200 and r_jpg.headers["content-type"].startswith("image/jpeg")

            # R6：/api/view 与 /api/download-output
            r_view = await client.get("/api/view", params={"filename": "cas_photo_a.png", "type": "input"})
            assert r_view.status_code == 200 and r_view.content == cas_png
            assert (await client.get("/api/view", params={"filename": f".blobs/{ing_a.storage_key}", "type": "input"})).status_code == 404
            r_dl = await client.get("/api/download-output", params={"url": "/assets/input/cas_photo_a.png", "name": "export.png"})
            assert r_dl.status_code == 200 and r_dl.content == cas_png

            # R7：/api/canvas-assets/check 与 /api/canvas-assets/download
            r_chk = await client.post(
                "/api/canvas-assets/check",
                json={
                    "urls": [
                        "/assets/input/cas_photo_a.png",
                        "/assets/output/legacy_ai_out.png",
                        f"/assets/.blobs/{ing_a.storage_key}",
                        "/assets/input/missing_404.png",
                    ]
                },
            )
            assert r_chk.status_code == 200
            exists_map = r_chk.json()["exists"]
            assert exists_map["/assets/input/cas_photo_a.png"] is True
            assert exists_map["/assets/output/legacy_ai_out.png"] is True
            assert exists_map[f"/assets/.blobs/{ing_a.storage_key}"] is False
            assert exists_map["/assets/input/missing_404.png"] is False

            r_zip = await client.post(
                "/api/canvas-assets/download",
                json={"urls": ["/assets/input/cas_photo_a.png", "/assets/output/legacy_ai_out.png"]},
            )
            assert r_zip.status_code == 200
            with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
                assert len(zf.namelist()) == 2
                payloads = {zf.read(n) for n in zf.namelist()}
                assert payloads == {cas_png, legacy_png}

    asyncio.run(_http_checks())

    # B2：可变本地素材目录改名/修改不进入 media_blobs，不影响 CAS 不可变块
    renamed_upload = roots.UPLOAD_ROOT / "assets" / "uploads" / "editable_brand_v2.png"
    mutable_upload.rename(renamed_upload)
    renamed_upload.write_bytes(_make_png(16, 16, (1, 2, 3)))
    assert resolve_readable_file("/assets/uploads/editable_brand_v2.png", upload_root=roots.UPLOAD_ROOT) == str(renamed_upload.resolve())
    assert ing_a.physical_path.read_bytes() == cas_png


# ── C1–C3：上传/导入去重、多租户隔离、v5+v6 联合生命周期、NTFS 10 并发上传 ───

def test_c1_upload_and_workflow_import_dedup_multi_tenant_isolation_and_soft_delete(env_v6, tmp_path):
    """C1：W1 全部上传入口与工作流导入走 CAS 去重；多租户独立 logical_url 严格隔离；软删互不影响。"""
    roots = env_v6["roots"]
    db_path = env_v6["db_path"]
    u = env_v6["users"]
    app_main = env_v6["main"]

    same_png = _make_png(80, 60, (120, 40, 200))
    expected_sha = hashlib.sha256(same_png).hexdigest()
    local_src = tmp_path / "local_origin.png"
    local_src.write_bytes(same_png)

    # 构造携带同一张图片的工作流 ZIP 包（导入两次验证 0 新增物理块）
    wf_buf = io.BytesIO()
    with zipfile.ZipFile(wf_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("resources/pic.png", same_png)
        zf.writestr(
            "workflow.json",
            json.dumps(
                {
                    "format": "infinite-canvas-workflow",
                    "version": 1,
                    "nodes": [{"id": "n1", "type": "image", "url": "/assets/input/old.png"}],
                    "connections": [],
                    "resources": [{"archive": "resources/pic.png", "name": "pic.png", "url": "/assets/input/old.png"}],
                }
            ),
        )
    wf_zip_bytes = wf_buf.getvalue()

    async def _upload_flow():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_main.app), base_url="http://test") as client:
            # 1. 用户 A 通过 /api/ai/upload 上传
            r_a = await client.post(
                "/api/ai/upload",
                headers={"x-enterprise-user-id": "u_a"},
                files=[("files", ("hero_a.png", same_png, "image/png"))],
            )
            assert r_a.status_code == 200, r_a.text
            url_a = r_a.json()["files"][0]["url"]

            # 2. 用户 B 通过 /api/ai/upload 上传相同原图
            r_b = await client.post(
                "/api/ai/upload",
                headers={"x-enterprise-user-id": "u_b"},
                files=[("files", ("hero_b.png", same_png, "image/png"))],
            )
            assert r_b.status_code == 200, r_b.text
            url_b = r_b.json()["files"][0]["url"]
            assert url_a != url_b

            # 3. 用户 A 通过 /api/ai/upload-base64 上传相同原图
            r_b64 = await client.post(
                "/api/ai/upload-base64",
                headers={"x-enterprise-user-id": "u_a"},
                json={"data": "data:image/png;base64," + base64.b64encode(same_png).decode("ascii"), "name": "uxp.png"},
            )
            assert r_b64.status_code == 200, r_b64.text
            url_b64 = r_b64.json()["files"][0]["url"]

            # 4. 管理员通过 /api/ai/import-local-image 导入相同原图
            r_loc = await client.post(
                "/api/ai/import-local-image",
                headers={
                    "x-enterprise-user-id": "u_sys",
                    "x-enterprise-is-admin": "true",
                    "origin": "http://test",
                    "host": "test",
                },
                json={"path": str(local_src)},
            )
            assert r_loc.status_code == 200, r_loc.text
            url_loc = r_loc.json()["files"][0]["url"]

            # 5. 用户 A、B 分别通过 /api/canvas-workflows/import 导入含相同原图的 ZIP 工作流
            r_wf_a = await client.post(
                "/api/canvas-workflows/import",
                headers={"x-enterprise-user-id": "u_a"},
                files={"file": ("flow.zip", wf_zip_bytes, "application/zip")},
            )
            assert r_wf_a.status_code == 200, r_wf_a.text
            url_wf_a = r_wf_a.json()["nodes"][0]["url"]

            r_wf_b = await client.post(
                "/api/canvas-workflows/import",
                headers={"x-enterprise-user-id": "u_b"},
                files={"file": ("flow.zip", wf_zip_bytes, "application/zip")},
            )
            assert r_wf_b.status_code == 200, r_wf_b.text
            url_wf_b = r_wf_b.json()["nodes"][0]["url"]

            return url_a, url_b, url_b64, url_loc, url_wf_a, url_wf_b

    url_a, url_b, url_b64, url_loc, url_wf_a, url_wf_b = asyncio.run(_upload_flow())
    all_urls = {url_a, url_b, url_b64, url_loc, url_wf_a, url_wf_b}
    assert len(all_urls) == 6

    # 断言：6 次上传/导入在物理 .blobs/ 仅 1 份，media_blobs 仅 1 行，assets/input/ 下 0 重复落盘
    blobs_files = [p for p in (roots.UPLOAD_ROOT / "assets" / ".blobs").rglob("*") if p.is_file()]
    assert len(blobs_files) == 1
    assert blobs_files[0].read_bytes() == same_png
    assert not list((roots.UPLOAD_ROOT / "assets" / "input").rglob("*"))

    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT sha256 FROM media_blobs").fetchall() == [(expected_sha,)]
        assert conn.execute("SELECT count(*) FROM media_logical_refs WHERE blob_sha256 = ?", (expected_sha,)).fetchone()[0] == 6

    # 多租户隔离：A 不可访问 B 的 URL，B 不可访问 A 的 URL
    assert interceptors.can_access_resource(u["a"], url_a) is True
    assert interceptors.can_access_resource(u["a"], url_b) is False
    assert interceptors.can_access_resource(u["b"], url_b) is True
    assert interceptors.can_access_resource(u["b"], url_a) is False
    assert interceptors.can_access_resource(u["b"], url_wf_a) is False
    assert interceptors.can_access_resource(u["b"], url_wf_b) is True

    # B 软删除自己的 logical_url：B 的 URL 失效（鉴权拒绝 + 404），但 A 的 URL 与底层物理 Blob 100% 完好
    assert soft_delete_logical_ref(url_b) is True
    assert interceptors.can_access_resource(u["b"], url_b) is False
    assert resolve_readable_file(url_b, upload_root=roots.UPLOAD_ROOT) is None
    assert interceptors.can_access_resource(u["a"], url_a) is True
    assert resolve_readable_file(url_a, upload_root=roots.UPLOAD_ROOT) == str(blobs_files[0].resolve())
    assert blobs_files[0].is_file()

    # 恢复 B 的逻辑引用后立即重新可用
    assert restore_logical_ref(url_b) is True
    assert interceptors.can_access_resource(u["b"], url_b) is True
    assert resolve_readable_file(url_b, upload_root=roots.UPLOAD_ROOT) == str(blobs_files[0].resolve())


def test_c2_v5_v6_combined_lifecycle_and_gateway_blocks_blobs_for_all_roles(env_v6):
    """C2：v5+v6 联合生命周期（软删/公共撤下/个人副本互不误伤）+ 网关对 /.blobs/ 一律 403/404（含管理员）。"""
    roots = env_v6["roots"]
    u = env_v6["users"]
    chars = Characters(
        CharacterRepository(roots.DATA_ROOT),
        interceptors.normalize_resource_url,
        interceptors.can_access_resource,
    )

    img_bytes = _make_png(40, 40, (250, 180, 30))
    ing = ingest_media_bytes(
        img_bytes,
        logical_url="/assets/input/ai_ref_char_v6.png",
        ext=".png",
        original_name="char_v6.png",
        media_kind="image",
        mime_type="image/png",
        owner_user_id="u_a",
        source="test_c2",
        upload_root=roots.UPLOAD_ROOT,
    )
    url_a = ing.logical_url

    # 1. A 发布部门公共角色 -> B 做个人副本 -> A 撤下公共角色 -> A 软删除原逻辑引用
    pub = chars.save(
        u["a"],
        {
            "name": "CAS 公共角色",
            "images": [url_a],
            "cover_url": url_a,
            "scope": "department",
            "department_id": "dept_design",
        },
    )
    assert interceptors.can_access_resource(u["d"], url_a) is True
    assert interceptors.can_access_resource(u["c"], url_a) is False

    chars.promote(
        u["b"],
        pub["id"],
        source_scope="department",
        source_department_id="dept_design",
        target_scope="personal",
        new_name="B 的 CAS 个人副本",
    )
    chars.remove(u["a"], pub["id"], pub["revision"], scope="department", department_id="dept_design")
    assert soft_delete_logical_ref(url_a) is True

    # 验证：无副本成员 D 与跨部门成员 C 均失权；B 个人副本依然有访问权且物理 Blob 可正常读取
    assert interceptors.can_access_resource(u["d"], url_a) is False
    assert interceptors.can_access_resource(u["c"], url_a) is False
    assert interceptors.can_access_resource(u["b"], url_a) is True
    assert resolve_readable_file(url_a, upload_root=roots.UPLOAD_ROOT) == str(ing.physical_path.resolve())
    assert ing.physical_path.is_file()

    # 2. 网关前置拦截与鉴权对 /.blobs/ 一律阻断（含 super_admin、普通用户、查询串编码绕过）
    blob_rel = f"assets/.blobs/{ing.storage_key}"
    for actor_key in ("sys", "a", "b", "c"):
        assert interceptors.can_access_resource(u[actor_key], "/" + blob_rel) is False
        assert interceptors.can_access_resource(u[actor_key], f"/assets/%2eblobs/{ing.storage_key}") is False
        resp_direct = interceptors._pre_process_sync(blob_rel, "GET", u[actor_key])
        assert resp_direct is not None and resp_direct.status_code in {403, 404}
        resp_head = interceptors._pre_process_sync(blob_rel, "HEAD", u[actor_key])
        assert resp_head is not None and resp_head.status_code in {403, 404}
        resp_preview = interceptors._pre_process_sync(
            "api/media-preview",
            "GET",
            u[actor_key],
            query_params={"url": f"/assets/.blobs/{ing.storage_key}", "w": "256"},
        )
        assert resp_preview is not None and resp_preview.status_code in {403, 404}
    assert is_forbidden_blob_url(f"/api/download-output?url=%2Fassets%2F.blobs%2F{ing.storage_key}") is True
    assert is_path_inside_blobs(ing.physical_path, roots.UPLOAD_ROOT) is True


def test_c3_windows_ntfs_10_concurrent_uploads_same_large_file_no_permission_error(env_v6):
    """C3：Windows NTFS 10 并发上传同一大文件，0 PermissionError、0 .part 残留、media_blobs 精确 1 条。"""
    roots = env_v6["roots"]
    db_path = env_v6["db_path"]

    # 构造约 2 MiB 负载，并在 10 线程屏障对齐后同时触发并发写盘与数据库提交
    payload = (b"ICE-CAS-CONCURRENT-BLOCK-2026-" * 70000)
    expected_sha = hashlib.sha256(payload).hexdigest()
    barrier = threading.Barrier(10)

    def _worker(idx: int):
        barrier.wait()
        return ingest_media_bytes(
            payload,
            logical_url=f"/assets/input/concurrent_upload_{idx}.bin",
            ext=".bin",
            original_name=f"big_{idx}.bin",
            media_kind="file",
            mime_type="application/octet-stream",
            owner_user_id="u_a" if idx % 2 == 0 else "u_b",
            source="test_c3_concurrent",
            upload_root=roots.UPLOAD_ROOT,
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_worker, range(10)))

    assert len(results) == 10
    assert all(r.used_cas and r.blob_sha256 == expected_sha and r.size_bytes == len(payload) for r in results)
    assert sum(1 for r in results if not r.deduplicated) == 1
    assert sum(1 for r in results if r.deduplicated) == 9

    # 断言 .blobs/.tmp/ 下 0 .part 残留，物理块精确 1 份，media_blobs 精确 1 条，逻辑引用 10 条
    tmp_leftovers = list((roots.UPLOAD_ROOT / "assets" / ".blobs" / ".tmp").glob("*"))
    assert tmp_leftovers == []
    blob_files = [p for p in (roots.UPLOAD_ROOT / "assets" / ".blobs").rglob("*") if p.is_file()]
    assert len(blob_files) == 1
    assert blob_files[0].stat().st_size == len(payload)
    assert hashlib.sha256(blob_files[0].read_bytes()).hexdigest() == expected_sha

    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT count(*) FROM media_blobs WHERE sha256 = ?", (expected_sha,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM media_logical_refs WHERE blob_sha256 = ?", (expected_sha,)).fetchone()[0] == 10


def _windows_short_basename(path: Path) -> str:
    """在 Windows 启用 8.3 短文件名的卷上查询真实短名，未启用时返回空串。"""
    import os

    if os.name != "nt":
        return ""
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(4096)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf))
        if not length or length >= len(buf):
            return ""
        short_name = Path(buf.value).name
        if short_name and short_name != path.name:
            return short_name
    except Exception:
        pass
    return ""


def test_c4_windows_media_path_aliases_blocked_across_gateway_interceptors_and_resolver(env_v6):
    """C4：校验 Windows 路径与文件名别名（尾点、尾空格、NTFS ADS、多层编码、大小写前缀、8.3 短名）在网关、鉴权与双栈解析层全量阻断。"""
    import httpx
    from enterprise import gateway, route_policy
    from enterprise.media.paths import has_unsafe_media_path_segment

    roots = env_v6["roots"]
    app_main = env_v6["main"]
    u = env_v6["users"]

    # 1. 准备两类受保护素材：CAS 私有图片 + 存量旧目录私有长文件名图片 + 正常含中文与空格文件
    cas_bytes = _make_png(36, 36, (120, 60, 210))
    ing = ingest_media_bytes(
        cas_bytes,
        logical_url="/assets/input/cas_alias_owner_a.png",
        ext=".png",
        original_name="cas_alias_owner_a.png",
        media_kind="image",
        mime_type="image/png",
        owner_user_id="u_a",
        source="test_c4",
        upload_root=roots.UPLOAD_ROOT,
    )

    legacy_bytes = _make_png(32, 32, (40, 175, 110))
    legacy_long_name = "private_long_reference_asset_owner_a.png"
    legacy_path = roots.UPLOAD_ROOT / "assets" / "output" / legacy_long_name
    legacy_path.write_bytes(legacy_bytes)
    edb.record_resource_owner("u_a", f"/assets/output/{legacy_long_name}", "test_c4")

    spaced_name = "设计稿 参考 (1).png"
    spaced_path = roots.UPLOAD_ROOT / "assets" / "output" / spaced_name
    spaced_path.write_bytes(legacy_bytes)
    edb.record_resource_owner("u_a", f"/assets/output/{spaced_name}", "test_c4")

    # 2. 构造不可变 .blobs 目录与私有存量素材的 Windows 路径别名清单
    blob_key = ing.storage_key
    blob_alias_urls = [
        f"/assets/.blobs./{blob_key}",
        f"/assets/.blobs /{blob_key}",
        f"/assets/.blobs%20/{blob_key}",
        f"/assets/.blobs%2e/{blob_key}",
        f"/assets/.blobs::$DATA/{blob_key}",
        f"/assets/.BLOBS./{blob_key}",
        f"/assets/%25252eblobs/{blob_key}",
        f"/assets/.blobs/{blob_key}.",
    ]
    private_alias_urls = [
        f"/assets/output/{legacy_long_name}.",
        f"/assets/output/{legacy_long_name} ",
        f"/assets/output/{legacy_long_name}%20",
        f"/assets/output/{legacy_long_name}::$DATA",
        f"/assets/OUTPUT/{legacy_long_name}",
        f"/ASSETS/output/{legacy_long_name}",
        f"/assets/output/{legacy_long_name.upper()}",
        f"/assets/input/cas_alias_owner_a.png.",
        f"/assets/INPUT/cas_alias_owner_a.png",
    ]

    # 如当前卷开启 Windows 8.3 短文件名，附加真实短名别名核验
    blobs_short = _windows_short_basename(roots.UPLOAD_ROOT / "assets" / ".blobs")
    if blobs_short:
        blob_alias_urls.append(f"/assets/{blobs_short}/{blob_key}")
    legacy_short = _windows_short_basename(legacy_path)
    if legacy_short:
        private_alias_urls.append(f"/assets/output/{legacy_short}")

    # 3. 逐项验证路由白名单、鉴权、前置拦截、双栈文件解析
    for alias_url in blob_alias_urls + private_alias_urls:
        rel_path = alias_url.lstrip("/")
        assert route_policy.is_allowed_public_static_path(rel_path) is False, alias_url
        assert app_main.output_file_from_url(alias_url) is None, alias_url
        assert resolve_readable_file(alias_url, upload_root=roots.UPLOAD_ROOT) is None, alias_url
        # 非法别名与 .blobs 变体对普通用户和管理员均应拒绝（Fail-Closed）
        if alias_url in blob_alias_urls or alias_url != f"/assets/output/{legacy_long_name.upper()}":
            assert has_unsafe_media_path_segment(alias_url) or is_forbidden_blob_url(alias_url) or bool(blobs_short or legacy_short), alias_url
        assert interceptors.can_access_resource(u["b"], alias_url) is False, alias_url
        if alias_url in blob_alias_urls or has_unsafe_media_path_segment(alias_url):
            assert interceptors.can_access_resource(u["sys"], alias_url) is False, alias_url
            assert route_policy.is_allowed_protected_resource_path("GET", rel_path) is False, alias_url
            pre_resp = interceptors._pre_process_sync(rel_path, "GET", u["b"])
            assert pre_resp is not None and pre_resp.status_code == 404, alias_url

    # 4. 验证代理查询接口参数同样阻断别名
    proxy_cases = [
        ("api/media-preview", {"url": f"/assets/.blobs./{blob_key}", "w": "256"}),
        ("api/media-preview", {"url": f"/assets/output/{legacy_long_name}.", "w": "256"}),
        ("api/image-jpeg", {"url": f"/assets/OUTPUT/{legacy_long_name}", "w": "256"}),
        ("api/download-output", {"url": f"/assets/output/{legacy_long_name}::$DATA"}),
        ("api/view", {"filename": f"{legacy_long_name}.", "type": "output"}),
        ("api/view", {"filename": "x.png", "type": "input", "subfolder": "../.blobs."}),
    ]
    for endpoint, params in proxy_cases:
        resp_b = interceptors._pre_process_sync(endpoint, "GET", u["b"], query_params=params)
        assert resp_b is not None and resp_b.status_code == 404, (endpoint, params)
        resp_sys = interceptors._pre_process_sync(endpoint, "GET", u["sys"], query_params=params)
        assert resp_sys is not None and resp_sys.status_code == 404, (endpoint, params)

    # 5. 验证真实上游静态挂载、代理路由与网关 reverse_proxy 对所有别名均返回 404，合法路径保持 200
    async def _http_alias_checks():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_main.app), base_url="http://test") as client:
            for alias_url in blob_alias_urls + private_alias_urls:
                r = await client.get(alias_url)
                assert r.status_code == 404, (alias_url, r.status_code)
            r_view = await client.get("/api/view", params={"filename": f"{legacy_long_name}.", "type": "output"})
            assert r_view.status_code == 404
            r_preview = await client.get("/api/media-preview", params={"url": f"/assets/.blobs./{blob_key}"})
            assert r_preview.status_code == 404

            # 正向验证：规范合法路径及含中文/中间空格的合法文件名依然正常返回 200
            r_ok_cas = await client.get("/assets/input/cas_alias_owner_a.png")
            assert r_ok_cas.status_code == 200 and r_ok_cas.content == cas_bytes
            r_ok_legacy = await client.get(f"/assets/output/{legacy_long_name}")
            assert r_ok_legacy.status_code == 200 and r_ok_legacy.content == legacy_bytes
            r_ok_spaced = await client.get(f"/assets/output/{spaced_name}")
            assert r_ok_spaced.status_code == 200 and r_ok_spaced.content == legacy_bytes

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://test") as gw_client:
            for alias_url in (
                f"/assets/.blobs./{blob_key}",
                f"/assets/.blobs%20/{blob_key}",
                f"/assets/.blobs::$DATA/{blob_key}",
                f"/assets/output/{legacy_long_name}.",
                f"/assets/OUTPUT/{legacy_long_name}",
                f"/api/download-output?url=/assets/.blobs./{blob_key}",
                f"/api/media-preview?url=/assets/output/{legacy_long_name}.",
            ):
                r_gw = await gw_client.get(alias_url)
                assert r_gw.status_code == 404, (alias_url, r_gw.status_code)

    asyncio.run(_http_alias_checks())

    # 6. 验证外链公网带冒号修饰符的 URL 不会被误判为 Windows 本地 ADS 别名
    external_cdn_url = "https://cdn.example.com/media/photo.jpg:large"
    assert has_unsafe_media_path_segment(external_cdn_url) is False
    assert interceptors.can_access_resource(u["a"], external_cdn_url) is True


def test_c5_concurrent_same_content_different_extensions_produces_single_blob(env_v6):
    """C5：同内容字节以不同扩展名（.png/.jpg/.jpeg/.webp/.bin）并发上传时仅落地 1 个物理 Blob，零孤立文件。"""
    roots = env_v6["roots"]
    db_path = env_v6["db_path"]

    payload = b"ICE-SAME-CONTENT-MULTI-EXT-2026-" * 32768  # 1 MiB
    expected_sha = hashlib.sha256(payload).hexdigest()
    exts = [".png", ".jpg", ".jpeg", ".webp", ".bin"] * 2
    barrier = threading.Barrier(len(exts))

    def _worker(idx: int):
        ext = exts[idx]
        barrier.wait()
        return ingest_media_bytes(
            payload,
            logical_url=f"/assets/input/multi_ext_{idx}{ext}",
            ext=ext,
            original_name=f"same_bytes_{idx}{ext}",
            media_kind="image" if ext != ".bin" else "file",
            mime_type="application/octet-stream",
            owner_user_id="u_a" if idx % 2 == 0 else "u_b",
            source="test_c5_multi_ext",
            upload_root=roots.UPLOAD_ROOT,
        )

    with ThreadPoolExecutor(max_workers=len(exts)) as pool:
        results = list(pool.map(_worker, range(len(exts))))

    assert len(results) == 10
    assert all(r.used_cas and r.blob_sha256 == expected_sha and r.size_bytes == len(payload) for r in results)
    assert sum(1 for r in results if not r.deduplicated) == 1
    assert sum(1 for r in results if r.deduplicated) == 9

    # 核心断言：所有逻辑引用共用唯一 storage_key，.blobs/ 下精确 1 个物理文件且 0 .part 残留
    unique_keys = {r.storage_key for r in results}
    assert len(unique_keys) == 1
    winning_key = next(iter(unique_keys))

    tmp_leftovers = list((roots.UPLOAD_ROOT / "assets" / ".blobs" / ".tmp").glob("*"))
    assert tmp_leftovers == []
    blob_files = [p for p in (roots.UPLOAD_ROOT / "assets" / ".blobs").rglob("*") if p.is_file()]
    assert len(blob_files) == 1
    assert hashlib.sha256(blob_files[0].read_bytes()).hexdigest() == expected_sha

    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute("SELECT sha256, storage_key FROM media_blobs WHERE sha256 = ?", (expected_sha,)).fetchall()
        assert rows == [(expected_sha, winning_key)]
        assert conn.execute("SELECT count(*) FROM media_logical_refs WHERE blob_sha256 = ?", (expected_sha,)).fetchone()[0] == 10

    # 额外覆盖崩溃恢复场景：磁盘已有同哈希 .png 物理块但数据库尚无记录时，以 .jpg 再次入库直接复用原块
    orphan_payload = b"ICE-CRASH-RECOVERY-SAME-SHA-" * 2048
    orphan_sha = hashlib.sha256(orphan_payload).hexdigest()
    preexisting = roots.UPLOAD_ROOT / "assets" / ".blobs" / orphan_sha[:2] / orphan_sha[2:4] / f"{orphan_sha}.png"
    preexisting.parent.mkdir(parents=True, exist_ok=True)
    preexisting.write_bytes(orphan_payload)

    recovered = ingest_media_bytes(
        orphan_payload,
        logical_url="/assets/input/recovered_as_jpg.jpg",
        ext=".jpg",
        original_name="recovered.jpg",
        media_kind="image",
        mime_type="image/jpeg",
        owner_user_id="u_a",
        source="test_c5_crash_recover",
        upload_root=roots.UPLOAD_ROOT,
    )
    assert recovered.used_cas is True
    assert recovered.deduplicated is True
    assert recovered.storage_key.endswith(f"{orphan_sha}.png")
    orphan_bucket_files = list(preexisting.parent.glob(f"{orphan_sha}.*"))
    assert len(orphan_bucket_files) == 1 and orphan_bucket_files[0] == preexisting


def test_c6_lan_and_local_absolute_media_urls_resolve_for_cas_and_legacy(env_v6):
    """C6：验证内网私有 IP、本机主机名与协议相对地址在双栈解析器与鉴权层完整兼容，同时拒绝公网与非本机端口。"""
    import socket
    from enterprise.config import GATEWAY_PORT, UPSTREAM_PORT
    from enterprise.media.paths import normalize_media_logical_url

    roots = env_v6["roots"]
    app_main = env_v6["main"]
    u = env_v6["users"]

    cas_bytes = _make_png(28, 28, (90, 150, 240))
    ing = ingest_media_bytes(
        cas_bytes,
        logical_url="/assets/input/lan_cas_asset.png",
        ext=".png",
        original_name="lan_cas_asset.png",
        media_kind="image",
        mime_type="image/png",
        owner_user_id="u_a",
        source="test_c6",
        upload_root=roots.UPLOAD_ROOT,
    )
    legacy_bytes = _make_png(24, 24, (210, 130, 50))
    legacy_path = roots.UPLOAD_ROOT / "assets" / "output" / "lan_legacy_asset.png"
    legacy_path.write_bytes(legacy_bytes)
    edb.record_resource_owner("u_a", "/assets/output/lan_legacy_asset.png", "test_c6")

    hostname = socket.gethostname()
    valid_cas_urls = [
        f"http://192.168.140.80:{GATEWAY_PORT}/assets/input/lan_cas_asset.png",
        f"http://10.20.30.40:{UPSTREAM_PORT}/assets/input/lan_cas_asset.png",
        "https://172.16.8.9/assets/input/lan_cas_asset.png",
        f"http://169.254.10.20:{GATEWAY_PORT}/assets/input/lan_cas_asset.png",
        f"//192.168.140.80:{GATEWAY_PORT}/assets/input/lan_cas_asset.png",
        f"http://{hostname}:{GATEWAY_PORT}/assets/input/lan_cas_asset.png",
        f"http://192.168.140.80:{GATEWAY_PORT}/api/view?filename=lan_cas_asset.png&type=input",
        f"http://192.168.140.80:{GATEWAY_PORT}/api/media-preview?url=/assets/input/lan_cas_asset.png",
        f"http://192.168.140.80:{GATEWAY_PORT}/api/image-jpeg?url=/assets/input/lan_cas_asset.png",
    ]
    for url in valid_cas_urls:
        assert normalize_media_logical_url(url) == "/assets/input/lan_cas_asset.png", url
        assert interceptors.normalize_resource_url(url) == "/assets/input/lan_cas_asset.png", url
        assert app_main.output_file_from_url(url) == str(ing.physical_path.resolve()), url
        assert interceptors.can_access_resource(u["a"], url) is True, url
        assert interceptors.can_access_resource(u["b"], url) is False, url

    lan_legacy_url = f"http://192.168.140.80:{GATEWAY_PORT}/api/download-output?url=/assets/output/lan_legacy_asset.png"
    assert normalize_media_logical_url(lan_legacy_url) == "/assets/output/lan_legacy_asset.png"
    assert app_main.output_file_from_url(lan_legacy_url) == str(legacy_path.resolve())
    assert interceptors.can_access_resource(u["a"], lan_legacy_url) is True
    assert interceptors.can_access_resource(u["b"], lan_legacy_url) is False

    # 拒绝公网域名、公网 IP、非同服务端口、缺少规范目录前缀、非 HTTP(S) 协议及内网地址夹带别名
    rejected_urls = [
        "https://example.com/assets/input/lan_cas_asset.png",
        f"http://8.8.8.8:{GATEWAY_PORT}/assets/input/lan_cas_asset.png",
        "http://192.168.140.80:9999/assets/input/lan_cas_asset.png",
        "http://127.0.0.1/lan_cas_asset.png",
        "file:///assets/input/lan_cas_asset.png",
        f"http://192.168.140.80:{GATEWAY_PORT}/assets/.blobs./{ing.storage_key}",
        f"http://192.168.140.80:{GATEWAY_PORT}/assets/output/lan_legacy_asset.png.",
    ]
    for bad_url in rejected_urls:
        assert normalize_media_logical_url(bad_url) == "", bad_url
        assert interceptors.normalize_resource_url(bad_url) == "", bad_url
        assert app_main.output_file_from_url(bad_url) is None, bad_url
    assert interceptors.can_access_resource(u["a"], f"http://192.168.140.80:{GATEWAY_PORT}/assets/.blobs./{ing.storage_key}") is False
    assert interceptors.can_access_resource(u["a"], f"http://192.168.140.80:{GATEWAY_PORT}/assets/output/lan_legacy_asset.png.") is False
