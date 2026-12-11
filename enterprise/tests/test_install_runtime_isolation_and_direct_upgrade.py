"""按安装目录隔离运行锁、统一死亡锁自愈与单安装包 11.3(v4) -> v6 直升回归测试。"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import time

import pytest

from enterprise import install_repair as repair, install_upgrade as upgrade
from enterprise.migrations.canvas_workspace import release_registry as v4_registry
from enterprise.migrations.media_cas_v6 import is_media_cas_schema_ready
from enterprise.migrations.versioned import (
    LEDGER_TABLE,
    apply_versioned_migrations,
    inspect_schema_metadata,
    migration_registry_sha256,
)
from enterprise.migrations.workspace_scope_v5 import is_workspace_scope_schema_ready
from enterprise.ops.update.mvp import RELEASE_MIGRATIONS, UpdateMvpError, _database_update_plan
from enterprise.paths import (
    PortableRootInputs,
    derive_portable_path_roots,
    portable_runtime_instance_key,
    portable_runtime_root,
)
from enterprise.release.release_builder_v2 import _versioned_database_snapshot
from enterprise.release.release_manifest_v2 import canonical_json, materialize_release_fixture
from enterprise.runtime.control import RuntimeController, inspect_runtime
from enterprise.runtime.launch_context import (
    LAUNCH_CONTEXT_FILENAME,
    build_launch_context,
    publish_launch_context,
)
from enterprise.runtime.portable import (
    _app_uses_legacy_shared_runtime,
    build_portable_preflight,
    execute_portable_command,
)
from enterprise.runtime.state import CONTROL_TTL_SECONDS, RuntimeStateStore, initial_state
from enterprise.runtime.supervisor import (
    ProcessIdentity,
    SupervisorConfig,
    portable_supervisor_command_identity,
)
from enterprise.tests.test_department_governance import baseline
from enterprise.tests.test_env_1b1c_b2_portable import _fixture as _portable_fixture
from enterprise.tests.test_install_upgrade import arguments, finish, installed
from enterprise.tests.test_ops_release_manifest_v2 import _rebind_fixture

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows 安装与运行时隔离契约仅在 Windows 验证")

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(("child_created", "replacement_created", "quiescent"), [
    (49, None, True),
    (49, 90, True),
    (50, None, False),
    (60, None, False),
    (60, 90, False),
    (100, 90, True),
    (None, None, False),
])
def test_stale_parent_pid_only_blocks_possible_descendants(monkeypatch, child_created, replacement_created, quiescent):
    from enterprise.runtime import control

    saved = ProcessIdentity(301, 50, "python.exe")
    processes = {}
    if child_created is not None:
        processes[302] = ProcessIdentity(302, child_created, "setup.exe")
    if replacement_created is not None:
        processes[301] = ProcessIdentity(301, replacement_created, "other.exe")
    monkeypatch.setattr(control, "process_identity", processes.get)
    parents = {302: 301}
    if replacement_created is not None:
        parents[301] = 100

    assert control._saved_process_is_quiescent(saved, parents) is quiescent


def _free_port_pair() -> tuple[int, int]:
    sockets = []
    ports = []
    try:
        for _ in range(2):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sockets.append(sock)
            ports.append(sock.getsockname()[1])
        return ports[0], ports[1]
    finally:
        for sock in sockets:
            sock.close()


def _seed_dead_portable_lock(
    *,
    app_root: Path,
    local_base: Path,
    probe: dict,
    upstream_port: int,
    gateway_port: int,
    lock_phase: str = "adopted",
    age_seconds: int = 3600,
    release_id_override: str | None = None,
    use_legacy_shared_runtime: bool = False,
) -> tuple[RuntimeStateStore, object]:
    """在指定安装目录的隔离运行目录中构造一份已退出进程的合法运行锁与状态。"""
    evidence = build_portable_preflight(
        app_root,
        local_app_data_resolver=lambda: local_base,
        executable=app_root / "python" / "python.exe",
        python_probe=probe,
        use_legacy_shared_runtime=use_legacy_shared_runtime,
    )
    runtime_root = evidence.roots.RUNTIME_ROOT
    store = RuntimeStateStore(runtime_root)
    store.initialize()
    instance_id = "dead1130dead1130dead1130dead1130"
    context = build_launch_context(evidence.result, instance_id=instance_id)
    if release_id_override is not None:
        raw_ctx = dict(context.as_dict())
        raw_ctx["release_id"] = release_id_override
        raw_ctx["app_root_relative"] = f"releases/{release_id_override}"
        ctx_bytes = json.dumps(raw_ctx, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
        (runtime_root / LAUNCH_CONTEXT_FILENAME).write_bytes(ctx_bytes)
        ctx_identity = hashlib.sha256(ctx_bytes).hexdigest()
        effective_release_id = release_id_override
        effective_app_root = app_root.parent / release_id_override
    else:
        ctx_bytes = context.canonical_json()
        (runtime_root / LAUNCH_CONTEXT_FILENAME).write_bytes(ctx_bytes)
        ctx_identity = context.identity
        effective_release_id = context.release_id
        effective_app_root = app_root

    dead_python = str((effective_app_root / "python" / "python.exe").resolve())
    dead_owner = ProcessIdentity(pid=999991, created_at=133000000000000000, executable=dead_python)
    dead_supervisor = ProcessIdentity(pid=999992, created_at=133000000000000001, executable=dead_python)
    command_id = portable_supervisor_command_identity(
        app_root=effective_app_root,
        runtime_root=runtime_root,
        instance_id=instance_id,
        launch_context_identity=ctx_identity,
        python_executable=dead_python,
        upstream_port=upstream_port,
        gateway_port=gateway_port,
    )
    runtime_identity = {
        "portable_identity_schema": "env-1b1c-portable-runtime-identity-v2",
        "runtime_mode": "portable-release",
        "release_id": effective_release_id,
        "release_manifest_sha256": context.release_manifest_sha256,
        "release_payload_tree_sha256": context.release_payload_tree_sha256,
        "enterprise_commit": context.enterprise_commit,
        "enterprise_tree": context.enterprise_tree,
        "runtime_manifest_sha256": context.runtime_manifest_sha256,
        "startup_preflight_sha256": context.startup_preflight_sha256,
        "launch_context_identity": ctx_identity,
    }
    created_epoch = time.time() - age_seconds
    lock_doc = {
        "schema_version": "runtime-supervisor-state-v1",
        "lock_phase": lock_phase,
        "runtime_mode": "portable-release",
        "supervisor_instance_id": instance_id,
        "owner_pid": dead_owner.pid,
        "owner_process_created_at": dead_owner.created_at,
        "owner_executable": dead_owner.executable,
        "created_at": "2026-11-20T00:00:00Z",
        "created_epoch": created_epoch,
        "supervisor_command_identity": command_id,
        **runtime_identity,
    }
    if lock_phase == "adopted":
        lock_doc.update(
            {
                "supervisor_pid": dead_supervisor.pid,
                "supervisor_process_created_at": dead_supervisor.created_at,
                "supervisor_executable": dead_supervisor.executable,
            }
        )
    store.lock_path.write_text(json.dumps(lock_doc, sort_keys=True), encoding="utf-8")
    if lock_phase == "adopted":
        state_doc = initial_state(
            instance_id=instance_id,
            supervisor=dead_supervisor,
            mode="service-host",
            runtime_mode="portable-release",
            runtime_identity=runtime_identity,
            supervisor_command_identity=command_id,
        )
        state_doc["state"] = "running"
        state_doc["upstream"] = {
            "pid": 999993,
            "process_created_at": 133000000000000002,
            "executable": dead_python,
            "healthy": True,
        }
        state_doc["gateway"] = {
            "pid": 999994,
            "process_created_at": 133000000000000003,
            "executable": dead_python,
            "healthy": True,
        }
        store.write_state(state_doc)
    return store, evidence


@pytest.mark.parametrize("directory", ["测试安装备份", "İ-ΟΣ"])
def test_runtime_root_isolation_and_powershell_parity_with_chinese_paths(tmp_path: Path, directory: str) -> None:
    """同一 Windows 账户下不同安装目录（含中文路径）推导互不冲突的运行锁目录，且与 PowerShell 推导逐字节一致。"""
    local = tmp_path / "local"
    install_a = tmp_path / directory / "2026.12.09测试新安装包" / "11.3升级到12.1"
    install_b = tmp_path / "测试安装备份" / "2026.11.19版本升级测试" / "11.2到11.3"
    key_a = portable_runtime_instance_key(install_a)
    key_b = portable_runtime_instance_key(install_b)
    assert len(key_a) == 16 and len(key_b) == 16 and key_a != key_b
    # 大小写与尾部斜杠规范化保持同一实例键
    assert portable_runtime_instance_key(str(install_a).upper() + "\\") == key_a
    assert portable_runtime_instance_key(str(install_a).replace("\\", "/")) == key_a

    root_a = portable_runtime_root(install_a, local)
    root_b = portable_runtime_root(install_b, local)
    assert root_a != root_b
    assert root_a == local / "InfiniteCanvasEnterprise" / "instances" / key_a / "runtime"
    assert portable_runtime_root(install_a, local, use_legacy_shared_runtime=True) == (
        local / "InfiniteCanvasEnterprise" / "runtime"
    )

    # 校验 PowerShell fixed_python_preflight.ps1 的 Get-PortableRuntimeRoots 与 Python 推导完全一致
    app_a = install_a / "releases" / "ice-2026.12.2-aaaaaaaaaaaa"
    script_path = REPO_ROOT / "enterprise" / "runtime" / "fixed_python_preflight.ps1"
    ps_code = (
        "$ErrorActionPreference='Stop';"
        f"$content = Get-Content -Raw -Encoding UTF8 -LiteralPath '{script_path}';"
        "$fn = [regex]::Match($content, 'function Get-PortableRuntimeRoots[\\s\\S]*?\\r?\\n\\}').Value;"
        "Invoke-Expression $fn;"
        f"$roots = Get-PortableRuntimeRoots '{app_a}';"
        "$roots | ConvertTo-Json -Compress"
    )
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=20,
    )
    ps_roots = json.loads(completed.stdout.strip())
    expected_local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    assert Path(ps_roots[0]) == portable_runtime_root(install_a, expected_local)
    assert Path(ps_roots[1]) == expected_local / "InfiniteCanvasEnterprise" / "runtime"


def test_legacy_shared_dead_lock_never_blocks_new_isolated_install_and_purge_sweeps_child_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧共享目录残留 19 天死亡锁不阻塞新安装实例；同时 purge_control 自动清理过期 child-stop 文件。"""
    import enterprise.runtime.portable as portable_mod
    from enterprise import config as enterprise_config

    app, local, probe = _portable_fixture(tmp_path)
    legacy_runtime = local / "InfiniteCanvasEnterprise" / "runtime"
    legacy_runtime.mkdir(parents=True, exist_ok=True)
    # 模拟 19 天前残留的旧共享锁与已损坏状态
    (legacy_runtime / "runtime-supervisor.lock").write_text('{"corrupt":true}', encoding="utf-8")
    (legacy_runtime / "runtime-state.json").write_text("not-json", encoding="utf-8")

    # 新安装实例推导隔离目录，完全不受旧共享目录残留锁影响
    evidence = build_portable_preflight(
        app,
        local_app_data_resolver=lambda: local,
        executable=app / "python" / "python.exe",
        python_probe=probe,
    )
    assert evidence.roots.RUNTIME_ROOT != legacy_runtime
    upstream_port, gateway_port = _free_port_pair()
    monkeypatch.setattr(portable_mod, "build_portable_preflight", lambda _app, **_kw: evidence)
    monkeypatch.setattr(portable_mod, "install_path_roots_for_process", lambda roots: roots)
    monkeypatch.setattr(enterprise_config, "UPSTREAM_PORT", upstream_port)
    monkeypatch.setattr(enterprise_config, "GATEWAY_PORT", gateway_port)
    payload, exit_code = execute_portable_command(app_root=app, command="stop")
    assert exit_code == 0
    assert payload["state"] == "stopped"
    assert payload["result"] == "already_stopped"

    # 验证 purge_control 清理过期 child-stop-*.request / complete 且保留新鲜控制文件
    store = RuntimeStateStore(evidence.roots.RUNTIME_ROOT)
    store.initialize()
    stale_req = store.control_root / "child-stop-old1.request"
    stale_done = store.control_root / "child-stop-old1.complete"
    fresh_req = store.control_root / "child-stop-new1.request"
    for path in (stale_req, stale_done, fresh_req):
        path.write_text("{}", encoding="utf-8")
    old_mtime = time.time() - (CONTROL_TTL_SECONDS + 120)
    os.utime(stale_req, (old_mtime, old_mtime))
    os.utime(stale_done, (old_mtime, old_mtime))
    store.purge_control()
    assert not stale_req.exists()
    assert not stale_done.exists()
    assert fresh_req.exists()


def test_dead_lock_unified_self_healing_across_stop_repair_and_fail_closed_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证死亡锁在 stop 与 install_repair._runtime_quiescent 间统一自愈；损坏锁、新鲜预占锁与端口占用保持强阻断。"""
    import enterprise.runtime.portable as portable_mod
    from enterprise import config as enterprise_config

    app, local, probe = _portable_fixture(tmp_path)
    upstream_port, gateway_port = _free_port_pair()
    (app.parents[1] / "config").mkdir(parents=True, exist_ok=True)
    (app.parents[1] / "config" / "enterprise.env").write_text(
        f"UPSTREAM_PORT={upstream_port}\nGATEWAY_PORT={gateway_port}\n",
        encoding="utf-8",
    )

    # 场景 1：同一安装目录下旧版本异常退出遗留的死亡锁（非当前 release_id）
    store, evidence = _seed_dead_portable_lock(
        app_root=app,
        local_base=local,
        probe=probe,
        upstream_port=upstream_port,
        gateway_port=gateway_port,
        lock_phase="adopted",
        release_id_override="ice-2026.11.3-111111111111",
    )
    # install_repair._runtime_quiescent 只读放行，不误报 INSTALL_PROGRAM_RUNTIME_BUSY
    repair._runtime_quiescent(evidence.roots)
    assert store.lock_path.exists()

    # portable stop 自动核实并收尾同一安装目录下的死亡锁，返回 already_stopped
    monkeypatch.setattr(portable_mod, "build_portable_preflight", lambda _app, **_kw: evidence)
    monkeypatch.setattr(portable_mod, "install_path_roots_for_process", lambda roots: roots)
    monkeypatch.setattr(enterprise_config, "UPSTREAM_PORT", upstream_port)
    monkeypatch.setattr(enterprise_config, "GATEWAY_PORT", gateway_port)
    payload, exit_code = execute_portable_command(app_root=app, command="stop")
    assert exit_code == 0
    assert payload["state"] == "stopped"
    assert payload["result"] == "already_stopped"
    assert not store.lock_path.exists()
    assert store.read_state()["state"] == "stopped"

    # 场景 2：刚写入 < 15s 的 reserved 锁必须保持强阻断，绝不抢占并发启动
    _seed_dead_portable_lock(
        app_root=app,
        local_base=local,
        probe=probe,
        upstream_port=upstream_port,
        gateway_port=gateway_port,
        lock_phase="reserved",
        age_seconds=1,
    )
    with pytest.raises(repair.ProgramRepairError, match="INSTALL_PROGRAM_RUNTIME_BUSY"):
        repair._runtime_quiescent(evidence.roots)

    # 场景 3：损坏锁必须保持强阻断
    store.lock_path.write_text("{corrupt-lock", encoding="utf-8")
    with pytest.raises(repair.ProgramRepairError, match="INSTALL_PROGRAM_RUNTIME_BUSY"):
        repair._runtime_quiescent(evidence.roots)
    _, code = execute_portable_command(app_root=app, command="stop")
    assert code == 2
    assert store.lock_path.exists()
    store.lock_path.unlink()

    # 场景 4：端口被外部进程占用时，start 返回安全可诊断的 start_disposition，且不包含本地路径
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", gateway_port))
    sock.listen(1)
    try:
        with pytest.raises(repair.ProgramRepairError, match="INSTALL_PROGRAM_RUNTIME_BUSY"):
            repair._runtime_quiescent(evidence.roots)
        start_payload, code = execute_portable_command(app_root=app, command="start")
        assert code == 2
        assert start_payload["code"] == "PORTABLE_RUNTIME_OWNERSHIP_UNTRUSTED"
        assert start_payload["start_disposition"] in {"gateway_only", "foreign_port_occupant"}
        assert str(tmp_path) not in json.dumps(start_payload, ensure_ascii=False)
    finally:
        sock.close()


def test_legacy_rollback_runtime_detection(tmp_path: Path) -> None:
    """回滚到无隔离代码的旧版本（如 11.3/12.1/12.2）时自动兼容旧共享运行目录，新版本保持隔离。"""
    legacy_app = tmp_path / "legacy-release"
    (legacy_app / "enterprise").mkdir(parents=True)
    (legacy_app / "enterprise" / "paths.py").write_text(
        "def derive_portable_root_layout(inputs):\n    return None\n",
        encoding="utf-8",
    )
    assert _app_uses_legacy_shared_runtime(legacy_app) is True
    assert _app_uses_legacy_shared_runtime(REPO_ROOT) is False

    app, local, probe = _portable_fixture(tmp_path / "portable")
    legacy_evidence = build_portable_preflight(
        app,
        local_app_data_resolver=lambda: local,
        executable=app / "python" / "python.exe",
        python_probe=probe,
        use_legacy_shared_runtime=True,
    )
    assert legacy_evidence.roots.RUNTIME_ROOT == local / "InfiniteCanvasEnterprise" / "runtime"


def test_offline_upgrade_reclaims_verified_legacy_lock_for_rollback(tmp_path: Path, monkeypatch) -> None:
    import enterprise.runtime.control as control_mod

    old_app, local, probe = _portable_fixture(tmp_path / "historical")
    source_app, _, _ = _portable_fixture(tmp_path / "source")
    (source_app / "enterprise").mkdir(parents=True, exist_ok=True)
    (source_app / "enterprise" / "paths.py").write_text("# Legacy release", encoding="utf-8")
    ports = _free_port_pair()
    config = old_app.parents[1] / "config"
    config.mkdir(exist_ok=True)
    (config / "enterprise.env").write_text(f"UPSTREAM_PORT={ports[0]}\nGATEWAY_PORT={ports[1]}\n", encoding="utf-8")
    store, _ = _seed_dead_portable_lock(
        app_root=old_app, local_base=local, probe=probe, upstream_port=ports[0], gateway_port=ports[1],
        use_legacy_shared_runtime=True,
    )
    source = derive_portable_path_roots(PortableRootInputs(source_app.parents[1], local), source_app.name)
    owner_pid = store.read_lock()["owner_pid"]
    monkeypatch.setattr(control_mod, "windows_process_parents", lambda: {999990: owner_pid})
    with pytest.raises(upgrade.InstallUpgradeError, match="INSTALL_PROGRAM_RUNTIME_BUSY"):
        upgrade._prepare_legacy_runtime_for_rollback(source, local)
    assert store.lock_path.exists()

    monkeypatch.setattr(control_mod, "windows_process_parents", dict)
    upgrade._prepare_legacy_runtime_for_rollback(source, local)
    assert not store.lock_path.exists()
    assert store.read_state()["state"] == "stopped"


@pytest.fixture(scope="module")
def v4_and_v6_snapshots(tmp_path_factory):
    root = tmp_path_factory.mktemp("direct-v4-to-v6-snapshots")
    return {
        v: json.loads(_versioned_database_snapshot(REPO_ROOT, root / f"v{v}.json", schema_version=v))
        for v in (4, 6)
    }


@pytest.fixture
def install_11_3_to_v6_fixture(installed, tmp_path, v4_and_v6_snapshots):
    """构造真实 11.3（Schema v4，仅含 v1..v4 注册表、未经 12.1 预置）与 Schema v6 目标安装包。"""
    f = installed
    database = f["roots"].DATA_ROOT / "enterprise.db"
    database.unlink()
    baseline(database)
    apply_versioned_migrations(
        database,
        tmp_path / "seed-v4-backups",
        operation_id="seed-11-3-direct",
        target_version=4,
        expected_target_schema_sha256=v4_and_v6_snapshots[4]["schema_objects_sha256"],
        registry=v4_registry(),
    )
    with closing(sqlite3.connect(database)) as conn:
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) "
            "VALUES ('u_113_direct','tester_113','hash_113','测试设计师',0,'user',1,1,1000)"
        )
        conn.execute("INSERT INTO user_project_map(user_id,project_id,created_at) VALUES ('u_113_direct','proj_113',1000)")
        conn.execute("INSERT INTO user_canvas_map(user_id,canvas_id,created_at) VALUES ('u_113_direct','canvas_113',1000)")
        conn.execute(
            "INSERT INTO user_resource_map(user_id,resource_url,source,created_at) "
            "VALUES ('u_113_direct','/assets/output/direct_113.png','generation',1000)"
        )
        conn.commit()

    # 关键：源版本 11.3 的数据库证据仅含 v1..v4 注册表，不含 v5/v6（未经过 12.1 预置包）
    source_v4_evidence = {
        **v4_and_v6_snapshots[4],
        "migration_registry_sha256": migration_registry_sha256(v4_registry()),
        "versioned_migration_ids": [step.migration_id for step in v4_registry()],
    }
    target_v6_evidence = v4_and_v6_snapshots[6]

    for area, evidence, is_target, destination in (
        (tmp_path / "source/assets", source_v4_evidence, False, f["source_assets"]),
        (tmp_path / "target-area", target_v6_evidence, True, f["target_assets"]),
    ):
        manifest = area / "ops-release-manifest-v2.json"
        if not manifest.exists():
            manifest = next(area.glob("*manifest*.json"))
        doc = json.loads(manifest.read_bytes())
        (area / "payload/release-evidence/database-schema.json").write_bytes(canonical_json(evidence))
        doc["database_contract"].update(
            migration_ids=evidence["migration_ids"],
            migration_compatibility="versioned-forward-migration" if is_target else "same-schema-no-migration",
            rollback_classification="database-backup-restore" if is_target else "code-release-pointer",
        )
        archive = area / doc["archive"]["filename"]
        inventory = area / "release-payload-inventory.json"
        _rebind_fixture(manifest, archive, inventory, doc)
        for source in (manifest, archive, inventory):
            shutil.copyfile(
                source,
                destination / ("ops-release-manifest-v2.json" if source == manifest else source.name),
            )
        if not is_target:
            app = f["roots"].APP_ROOT
            shutil.rmtree(app)
            materialize_release_fixture(manifest, archive, inventory, app)
            pointer_path = f["roots"].STATE_ROOT / "current-release.json"
            pointer = json.loads(pointer_path.read_bytes())
            pointer["manifest_sha256"] = hashlib.sha256(manifest.read_bytes()).hexdigest()
            pointer_path.write_bytes(canonical_json(pointer))

    f["source_v4_evidence"] = source_v4_evidence
    f["target_v6_evidence"] = target_v6_evidence
    return f


@pytest.mark.parametrize("target_failure", [False, True])
def test_single_installer_direct_upgrade_11_3_v4_to_v6_and_rollback(
    install_11_3_to_v6_fixture, monkeypatch, target_failure
) -> None:
    """验证单安装包直接将 11.3(Schema v4) 升级至 Schema v6（免 12.1 预置跳板），并在健康检查失败时字节级回滚。"""
    f = install_11_3_to_v6_fixture
    database = f["roots"].DATA_ROOT / "enterprise.db"
    before_sha = hashlib.sha256(database.read_bytes()).hexdigest()
    with closing(sqlite3.connect(database)) as conn:
        v1_to_v4_before = conn.execute(
            f"SELECT migration_id, checksum_sha256 FROM {LEDGER_TABLE} ORDER BY to_version"
        ).fetchall()

    # 1. inspect_upgrade 不再报 INSTALL_UPGRADE_REGISTRY_STAGING_REQUIRED，直接判定 ELIGIBLE
    inspection = upgrade.inspect_upgrade(
        install_root=f["roots"].INSTALL_ROOT,
        release_dir=f["target_assets"],
        local_app_data_base=f["local"],
    )
    assert inspection["upgrade_state"] == "ELIGIBLE"
    assert inspection["database_update_mode"] == "versioned-forward-migration"

    original_launch = upgrade.mvp._run_launcher
    if target_failure:
        monkeypatch.setattr(
            upgrade.mvp,
            "_run_launcher",
            lambda app, command, **kwargs: (2, {"code": "SYSTEM_UPDATE_TARGET_HEALTH_FAILED"})
            if command == "health" and app.name.startswith("ice-2026.07.7-")
            else original_launch(app, command, **kwargs),
        )

    result = upgrade.upgrade_retained(**arguments(f))
    if target_failure:
        assert result["upgrade_state"] == "ROLLED_BACK"
        assert inspect_schema_metadata(database)["schema_version"] == 4
        assert (f["roots"].INSTALL_ROOT / "InfiniteCanvas.exe").read_bytes() == f["old_entry"].data
        with closing(sqlite3.connect(database)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert is_workspace_scope_schema_ready(conn) is False
            assert is_media_cas_schema_ready(conn) is False
            v1_to_v4_after = conn.execute(
                f"SELECT migration_id, checksum_sha256 FROM {LEDGER_TABLE} ORDER BY to_version"
            ).fetchall()
            assert v1_to_v4_after == v1_to_v4_before
            assert conn.execute("SELECT username FROM users WHERE id = 'u_113_direct'").fetchone()[0] == "tester_113"
            assert conn.execute("SELECT canvas_id FROM user_canvas_map WHERE user_id = 'u_113_direct'").fetchone()[0] == "canvas_113"
    else:
        assert result["upgrade_state"] == "AWAITING_REGISTRATION"
        assert finish(f)["upgrade_state"] == "COMPLETE"
        assert inspect_schema_metadata(database)["schema_version"] == 6
        assert (f["roots"].INSTALL_ROOT / "InfiniteCanvas.exe").read_bytes() == f["new_entry"].data
        with closing(sqlite3.connect(database)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert is_workspace_scope_schema_ready(conn) is True
            assert is_media_cas_schema_ready(conn) is True
            v1_to_v4_after = conn.execute(
                f"SELECT migration_id, checksum_sha256 FROM {LEDGER_TABLE} WHERE to_version <= 4 ORDER BY to_version"
            ).fetchall()
            assert v1_to_v4_after == v1_to_v4_before
            assert conn.execute("SELECT username FROM users WHERE id = 'u_113_direct'").fetchone()[0] == "tester_113"
            assert conn.execute(
                "SELECT scope, owner_user_id FROM workspace_canvas_scopes WHERE canvas_id = 'canvas_113'"
            ).fetchone() == ("personal", "u_113_direct")


def test_direct_upgrade_keeps_online_update_strict_and_rejects_tampered_prefix(
    install_11_3_to_v6_fixture, tmp_path
) -> None:
    """验证默认在线更新仍拒绝未预置跨跳；且单包离线直升对被篡改的源注册表摘要保持强拒。"""
    f = install_11_3_to_v6_fixture
    database = f["roots"].DATA_ROOT / "enterprise.db"
    source_ev = f["source_v4_evidence"]
    target_ev = f["target_v6_evidence"]

    class _Stub:
        def __init__(self, ev, forward):
            self._ev = ev
            self._forward = forward

        def section(self, name):
            raw = json.dumps(self._ev).encode("utf-8")
            return {
                "schema_id": self._ev["schema_id"],
                "migration_ids": self._ev["migration_ids"],
                "ops3b_activation_eligible": True,
                "migration_compatibility": "versioned-forward-migration" if self._forward else "same-schema-no-migration",
                "rollback_classification": "database-backup-restore" if self._forward else "code-release-pointer",
                "schema_snapshot_path": "release-evidence/database-schema.json",
                "schema_snapshot_sha256": hashlib.sha256(raw).hexdigest(),
            }

    for side, ev in (("source", source_ev), ("target", target_ev)):
        p = tmp_path / "strict-check" / side / "release-evidence/database-schema.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(ev), encoding="utf-8")

    # 在线更新默认 allow_direct_registry_prefix=False 仍严格阻断
    with pytest.raises(UpdateMvpError, match="SYSTEM_UPDATE_DATABASE_SOURCE_IDENTITY_MISMATCH"):
        _database_update_plan(
            source_root=tmp_path / "strict-check/source",
            target_root=tmp_path / "strict-check/target",
            source_manifest=_Stub(source_ev, False),
            target_manifest=_Stub(target_ev, True),
            database_path=database,
            registry=RELEASE_MIGRATIONS,
            operation_id="strict-online-test",
        )

    # 被篡改的源注册表摘要即使开启 allow_direct_registry_prefix=True 也必须失败
    tampered_source = {**source_ev, "migration_registry_sha256": "0" * 64}
    (tmp_path / "strict-check/source/release-evidence/database-schema.json").write_text(
        json.dumps(tampered_source), encoding="utf-8"
    )
    with pytest.raises(UpdateMvpError, match="SYSTEM_UPDATE_DATABASE_SOURCE_IDENTITY_MISMATCH"):
        _database_update_plan(
            source_root=tmp_path / "strict-check/source",
            target_root=tmp_path / "strict-check/target",
            source_manifest=_Stub(tampered_source, False),
            target_manifest=_Stub(target_ev, True),
            database_path=database,
            registry=RELEASE_MIGRATIONS,
            operation_id="tampered-prefix-test",
            allow_direct_registry_prefix=True,
        )
