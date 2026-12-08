"""Schema v5 正式安装、11.3（v4）副本升级、迁移失败恢复与启动/健康检查失败恢复验收测试。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from enterprise import db as edb
from enterprise.migrations.canvas_workspace import release_registry as v4_registry
from enterprise.migrations.versioned import (
    LEDGER_TABLE,
    apply_versioned_migrations,
    inspect_schema_metadata,
    migration_registry_sha256,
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
from enterprise.release.release_builder_v2 import _versioned_database_snapshot
from enterprise.tests.test_department_governance import baseline
from enterprise.tests.test_update_mvp_1 import _execution_fixture


@pytest.fixture(scope="module")
def v5_snapshots(tmp_path_factory):
    root = tmp_path_factory.mktemp("v5-release-snapshots")
    repo = Path(__file__).resolve().parents[2]
    return {
        v: json.loads(_versioned_database_snapshot(repo, root / f"v{v}.json", schema_version=v))
        for v in (2, 4, 5)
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


def _plan_v5(root: Path, database: Path, source: dict, target: dict, *, forward: bool = False, registry=None):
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
        operation_id="v5-release-upgrade",
    )


def _seed_11_3_v4_copy(tmp_path: Path, snap_v4: dict) -> Path:
    """构造一份带真实业务归属数据的 11.3（Schema v4）脱敏副本。"""
    db_path = baseline(tmp_path / "enterprise-11.3-copy.db")
    apply_versioned_migrations(
        db_path,
        tmp_path / "backups-to-v4",
        operation_id="seed-11-3-v4",
        target_version=4,
        expected_target_schema_sha256=snap_v4["schema_objects_sha256"],
        registry=v4_registry(),
    )
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) "
            "VALUES ('u_113_a','designer_113','hash_a','设计师A',0,'user',1,1,1000)"
        )
        conn.execute("INSERT INTO departments(id,name,active) VALUES ('dept_brand','品牌视觉部',1)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_113_a','dept_brand',0)")
        conn.execute("INSERT INTO user_project_map(user_id,project_id,created_at) VALUES ('u_113_a','proj_113_1',1000)")
        conn.execute("INSERT INTO user_canvas_map(user_id,canvas_id,created_at) VALUES ('u_113_a','canvas_113_1',1000)")
        conn.execute(
            "INSERT INTO user_asset_object_map(object_type,object_id,user_id,created_at,updated_at) "
            "VALUES ('item','asset_113_1','u_113_a',1000,1000)"
        )
        conn.execute(
            "INSERT INTO user_resource_map(user_id,resource_url,source,created_at) "
            "VALUES ('u_113_a','/assets/output/legacy_113.png','generation',1000)"
        )
        conn.commit()
    return db_path


def test_v5_fresh_install_creates_verified_v5_database_without_implicit_adoption(tmp_path, monkeypatch, v5_snapshots):
    """验证全新安装可直接落地 Schema v5，且不会报 INSTALL_DATABASE_CONTRACT_UNSUPPORTED。"""
    from enterprise.tests import test_install_mvp_1 as fixture

    monkeypatch.setattr(fixture._Manifest, "schema_version", 5)
    monkeypatch.setattr(fixture, "_fixture_schema_bytes", lambda: json.dumps(v5_snapshots[5]).encode("utf-8"))
    original_section = fixture._Manifest.section

    def section(self, name):
        result = original_section(self, name)
        if name == "database_contract":
            result["migration_ids"] = v5_snapshots[5]["migration_ids"]
        return result

    monkeypatch.setattr(fixture._Manifest, "section", section)
    result, roots = fixture._install(monkeypatch, tmp_path)
    database = roots.DATA_ROOT / "enterprise.db"

    meta = inspect_schema_metadata(database)
    assert meta["schema_version"] == 5
    assert meta["migration_ids"] == [step.migration_id for step in v5_registry()]
    assert result.pointer_published and result.active_super_admin_count == 1
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 1
        assert is_workspace_scope_schema_ready(conn) is True
        assert conn.execute("SELECT count(*) FROM workspace_canvas_scopes").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM resource_scope_grants").fetchone()[0] == 0


def test_11_3_v4_copy_prestaging_and_forward_upgrade_to_v5_preserves_data(tmp_path, monkeypatch, v5_snapshots):
    """验证 11.3（v4）副本先预置 v5 注册表再升级至 v5，存量用户/业务数据完整保留并自动回填 personal 空间。"""
    database = _seed_11_3_v4_copy(tmp_path, v5_snapshots[4])
    original_bytes = database.read_bytes()

    with closing(sqlite3.connect(database)) as conn:
        v1_to_v4_checksums_before = conn.execute(
            f"SELECT migration_id, checksum_sha256 FROM {LEDGER_TABLE} ORDER BY to_version"
        ).fetchall()

    # 1. 11.3 原始 v4 证据（仅含 v4 注册表）升级到预置 v5 注册表的 v4 维护版：不改库，registry_staged=True
    legacy_113_v4_evidence = {
        **v5_snapshots[4],
        "migration_registry_sha256": migration_registry_sha256(v4_registry()),
        "versioned_migration_ids": [step.migration_id for step in v4_registry()],
    }
    staged_plan = _plan_v5(tmp_path / "stage", database, legacy_113_v4_evidence, v5_snapshots[4], forward=False)
    assert staged_plan["mode"] == "same-schema-no-migration"
    assert staged_plan["registry_staged"] is True
    assert database.read_bytes() == original_bytes

    # 未预置 v5 注册表的 11.3 直接跨步升 v5 必须被拒绝（不改库）
    with pytest.raises(UpdateMvpError, match="SYSTEM_UPDATE_DATABASE_SOURCE_IDENTITY_MISMATCH"):
        _plan_v5(tmp_path / "unstaged", database, legacy_113_v4_evidence, v5_snapshots[5], forward=True)
    assert database.read_bytes() == original_bytes

    # 2. 预置 v5 注册表的 v4 -> v5 正式前向迁移
    ready = _plan_v5(tmp_path / "upgrade", database, v5_snapshots[4], v5_snapshots[5], forward=True)
    assert ready["mode"] == "versioned-forward-migration"
    assert ready["source_schema_version"] == 4
    assert ready["target_schema_version"] == 5
    assert ready["migration_ids"] == ["ice_workspace_scope_v5"]
    assert database.read_bytes() == original_bytes

    roots, store, job, pointer, calls, launcher = _execution_fixture(
        tmp_path / "exec-ok",
        monkeypatch,
        target_health_exit=0,
        database_update=ready,
        migration_target=True,
    )
    assert execute_update_job(roots, job, database_path=database, launcher=launcher) == 0
    assert store.read_status(job)["state"] == "SUCCEEDED"
    assert pointer.release.release_id == "release-B"
    assert inspect_schema_metadata(database)["schema_version"] == 5

    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert is_workspace_scope_schema_ready(conn) is True
        # 已执行迁移 v1..v4 校验和严禁变动
        v1_to_v4_checksums_after = conn.execute(
            f"SELECT migration_id, checksum_sha256 FROM {LEDGER_TABLE} WHERE to_version <= 4 ORDER BY to_version"
        ).fetchall()
        assert v1_to_v4_checksums_after == v1_to_v4_checksums_before
        # 存量 11.3 数据与个人空间回填完整
        assert conn.execute("SELECT username FROM users WHERE id = 'u_113_a'").fetchone()[0] == "designer_113"
        assert conn.execute("SELECT scope, owner_user_id FROM workspace_project_scopes WHERE project_id = 'proj_113_1'").fetchone() == ("personal", "u_113_a")
        assert conn.execute("SELECT scope, owner_user_id FROM workspace_canvas_scopes WHERE canvas_id = 'canvas_113_1'").fetchone() == ("personal", "u_113_a")
        assert conn.execute("SELECT scope, owner_user_id FROM workspace_asset_scopes WHERE object_type = 'item' AND object_id = 'asset_113_1'").fetchone() == ("personal", "u_113_a")

    # 3. 升级到 v5 后，v5 -> v5 维护版更新走 same-schema-no-migration 且不修改库文件
    v5_bytes = database.read_bytes()
    maint = _plan_v5(tmp_path / "maint-v5", database, v5_snapshots[5], v5_snapshots[5], forward=False)
    assert maint["mode"] == "same-schema-no-migration"
    assert maint["registry_staged"] is False
    assert database.read_bytes() == v5_bytes


def test_v4_to_v5_migration_failure_restores_exact_v4_database_and_restarts_source(tmp_path, monkeypatch, v5_snapshots):
    """验证 v4 -> v5 迁移校验失败时自动还原 v4 备份并拉起原版本。"""
    import enterprise.ops.update.mvp as mvp_mod

    database = _seed_11_3_v4_copy(tmp_path, v5_snapshots[4])
    before_sha = hashlib.sha256(database.read_bytes()).hexdigest()
    ready = _plan_v5(tmp_path / "mig-fail", database, v5_snapshots[4], v5_snapshots[5], forward=True)
    roots, store, job, pointer, calls, launcher = _execution_fixture(
        tmp_path / "exec-mig-fail",
        monkeypatch,
        target_health_exit=0,
        database_update=ready,
        migration_target=True,
    )

    real_apply = mvp_mod.apply_versioned_migrations

    def _fail_post_schema_check(*args, **kwargs):
        # 故意注入不匹配的目标 schema sha，触发真实迁移后校验失败与事务回滚
        kwargs["expected_target_schema_sha256"] = "0" * 64
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(mvp_mod, "apply_versioned_migrations", _fail_post_schema_check)
    exit_code = execute_update_job(roots, job, database_path=database, launcher=launcher)
    assert exit_code != 0
    assert pointer.release.release_id == "release-A"
    status = store.read_status(job)
    assert status["state"] == "FAILED"
    assert inspect_schema_metadata(database)["schema_version"] == 4
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before_sha
    assert calls[-2:] == [("release-A", "start"), ("release-A", "health")]


@pytest.mark.parametrize("failure_kind", ["target_start", "target_health"])
def test_v4_to_v5_target_startup_or_health_failure_restores_v4_before_source_restart(
    tmp_path, monkeypatch, v5_snapshots, failure_kind
):
    """验证 v4 -> v5 迁移已完成后，若新版本启动或健康检查失败，可基于备份恢复至 v4 并重启原版本。"""
    database = _seed_11_3_v4_copy(tmp_path, v5_snapshots[4])
    with closing(sqlite3.connect(database)) as conn:
        users_before = conn.execute("SELECT * FROM users ORDER BY id").fetchall()

    ready = _plan_v5(tmp_path / f"fail-{failure_kind}", database, v5_snapshots[4], v5_snapshots[5], forward=True)
    roots, store, job, pointer, calls, launcher = _execution_fixture(
        tmp_path / f"exec-{failure_kind}",
        monkeypatch,
        target_start_exit=2 if failure_kind == "target_start" else 0,
        target_health_exit=2 if failure_kind == "target_health" else 0,
        database_update=ready,
        migration_target=True,
    )

    exit_code = execute_update_job(roots, job, database_path=database, launcher=launcher)
    assert exit_code == 2
    status = store.read_status(job)
    assert status["state"] == "ROLLED_BACK"
    assert status["database_restored"] is True
    assert pointer.release.release_id == "release-A"
    assert inspect_schema_metadata(database)["schema_version"] == 4
    assert calls[-2:] == [("release-A", "start"), ("release-A", "health")]
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert is_workspace_scope_schema_ready(conn) is False
        assert conn.execute("SELECT * FROM users ORDER BY id").fetchall() == users_before


def test_normal_startup_never_silently_mutates_v4_database_and_cli_supports_v5(tmp_path, monkeypatch, v5_snapshots):
    """验证普通启动不静默建 v5 表、开发预检对齐 v5、发布构建 CLI 接受 schema v5。"""
    import importlib.util
    from tools.check_development_runtime import check_instance, initialize_instance

    # 1. 普通启动 db.init_db() 绝不在存量 v4 数据库上静默改表（schema_objects 与 schema_sha256 保持不变）
    v4_db = _seed_11_3_v4_copy(tmp_path, v5_snapshots[4])
    meta_before = inspect_schema_metadata(v4_db)
    from enterprise.paths import derive_development_path_roots

    monkeypatch.setattr(edb, "PATH_ROOTS", derive_development_path_roots(tmp_path))
    monkeypatch.setattr(edb, "DB_PATH", str(v4_db))
    edb.init_db()
    meta_after = inspect_schema_metadata(v4_db)
    assert meta_after["schema_version"] == 4
    assert meta_after["schema_sha256"] == meta_before["schema_sha256"]
    with closing(sqlite3.connect(v4_db)) as conn:
        assert is_workspace_scope_schema_ready(conn) is False

    # 2. 开发预检/初始化工具目标版本统一为 v5，检查存量 v4 时只报错不改库
    dev_v4_root = tmp_path / "dev-v4-root"
    (dev_v4_root / "data").mkdir(parents=True)
    (dev_v4_root / "enterprise.env").write_text(
        "ADMIN_USERNAME=devadmin\nADMIN_PASSWORD=fixture-local-dev-password-123\n",
        encoding="utf-8",
    )
    dev_v4_db = dev_v4_root / "data" / "enterprise.db"
    copy_src = tmp_path / "copy-src"
    copy_src.mkdir(parents=True, exist_ok=True)
    dev_v4_db.write_bytes(_seed_11_3_v4_copy(copy_src, v5_snapshots[4]).read_bytes())
    v4_bytes_before_check = dev_v4_db.read_bytes()
    v4_check_errors = check_instance(dev_v4_root)
    expected_current_schema = RELEASE_MIGRATIONS[-1].to_version
    assert any(f"schema {expected_current_schema}" in err for err in v4_check_errors)
    assert dev_v4_db.read_bytes() == v4_bytes_before_check

    dev_root = tmp_path / "dev-root"
    dev_root.mkdir()
    (dev_root / "enterprise.env").write_text(
        "ADMIN_USERNAME=devadmin\nADMIN_PASSWORD=fixture-local-dev-password-123\n",
        encoding="utf-8",
    )
    initialize_instance(dev_root)
    assert check_instance(dev_root) == []
    assert inspect_schema_metadata(dev_root / "data" / "enterprise.db")["schema_version"] == expected_current_schema

    # 3. 发布构建 CLI 支持 --database-schema-version 5
    cli_path = Path(__file__).resolve().parents[2] / "tools" / "build_release_manifest_v2.py"
    spec = importlib.util.spec_from_file_location("ice_build_release_v2_cli", cli_path)
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)
    parsed = cli_mod._parser().parse_args([
        "build",
        "--repo", str(tmp_path),
        "--output-root", str(tmp_path / "out"),
        "--runtime-root", str(tmp_path / "rt"),
        "--runtime-evidence-root", str(tmp_path / "ev"),
        "--database-schema-version", "5",
        "--database-contract-mode", "versioned-forward-migration",
    ])
    assert parsed.database_schema_version == 5
