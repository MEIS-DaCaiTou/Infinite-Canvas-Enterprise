"""Small owned fixtures: real verifiers, SQLite and Windows object moves.

Only Runtime process launch is substituted. MZ unit entries/Setups do not prove
native compilation, full installed-copy execution, or GUI acceptance.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3

import pytest

from enterprise import install_upgrade as upgrade, install_lifecycle as lifecycle, install_cache as files
from enterprise.install_entry import publish_fixed_entry
from enterprise.migrations.versioned import DEFAULT_MIGRATIONS, initialize_schema_metadata_in_transaction, migration_registry_sha256, schema_snapshot_sha256, schema_objects
from enterprise.paths import PortableRootInputs, derive_portable_path_roots
from enterprise.release.release_manifest_v2 import canonical_json, materialize_release_fixture
from enterprise.tests.test_install_entry import bundle, qualified_program_fixture
from enterprise.tests.test_ops_release_manifest_v2 import _rebind_fixture

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows native-object adapter")


class Interrupted(BaseException):
    pass


@pytest.fixture
def installed(tmp_path, monkeypatch):
    root, manifest, archive, inventory, doc = qualified_program_fixture(tmp_path / "source")
    db = root / "data/enterprise.db"
    db.unlink()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE business(id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO business VALUES(1,'retained-business')")
        initialize_schema_metadata_in_transaction(conn)
        conn.commit()
        schema_sha = schema_snapshot_sha256(conn)
        objects = schema_objects(conn)
    evidence = {"schema_id": "enterprise-database-contract-v1", "migration_ids": doc["database_contract"]["migration_ids"],
        "objects": objects, "schema_version": 1, "schema_objects_sha256": schema_sha,
        "migration_registry_sha256": migration_registry_sha256(DEFAULT_MIGRATIONS),
        "versioned_migration_ids": [step.migration_id for step in DEFAULT_MIGRATIONS]}
    payload = manifest.parent / "payload"
    (payload / "release-evidence/database-schema.json").write_bytes(canonical_json(evidence))
    doc["database_contract"].update(migration_compatibility="same-schema-no-migration",
        rollback_classification="code-release-pointer", ops3b_activation_eligible=True)
    _rebind_fixture(manifest, archive, inventory, doc)
    # Replace only this newly owned fixture's pre-seeded program, before any
    # installation identity or maintenance transaction has been published.
    app = root / "releases" / doc["identity"]["release_id"]
    shutil.rmtree(app)
    materialize_release_fixture(manifest, archive, inventory, app)
    pointer = json.loads((root / "state/current-release.json").read_bytes())
    pointer["manifest_sha256"] = hashlib.sha256(manifest.read_bytes()).hexdigest()
    (root / "state/current-release.json").write_bytes(canonical_json(pointer))
    local = tmp_path / "local"
    roots = derive_portable_path_roots(PortableRootInputs(root, local), app.name)
    entry = bundle(tmp_path / "old-entry", b"old", doc["enterprise_source"]["commit"], doc["enterprise_source"]["tree"])
    publication = publish_fixed_entry(roots, entry); publication.complete()
    (root / "data/canvas.json").write_bytes(b'{"customer":"retained"}')
    (root / "data/media.bin").write_bytes(b"retained-media")
    assets = tmp_path / "source-assets"; assets.mkdir()
    for source in (manifest, archive, inventory):
        shutil.copyfile(source, assets / ("ops-release-manifest-v2.json" if source == manifest else source.name))
    target_area = tmp_path / "target-area"; target_area.mkdir()
    target_payload = target_area / "payload"; shutil.copytree(payload, target_payload)
    target_doc = json.loads(json.dumps(doc))
    target_id = "ice-2026.07.7-" + "d" * 12
    target_doc["identity"].update(release_id=target_id, release_version="2026.07.7")
    target_doc["enterprise_source"].update(commit="d" * 40, version="2026.07.7")
    target_doc["archive"].update(filename=f"Infinite-Canvas-Enterprise-{target_id}-win-x64.zip", root_prefix="Infinite-Canvas-Enterprise-" + target_id)
    target_manifest = target_area / "ops-release-manifest-v2.json"
    target_inventory = target_area / "release-payload-inventory.json"
    target_archive = target_area / target_doc["archive"]["filename"]
    _rebind_fixture(target_manifest, target_archive, target_inventory, target_doc)
    target_assets = tmp_path / "target-assets"; target_assets.mkdir()
    for path in (target_manifest, target_archive, target_inventory):
        shutil.copyfile(path, target_assets / path.name)
    new_entry = bundle(tmp_path / "new-entry", b"new", "d" * 40, target_doc["enterprise_source"]["tree"])
    setup = tmp_path / "synthetic-setup.exe"; setup.write_bytes(b"MZ-unit-setup-not-executable")
    monkeypatch.setattr(lifecycle, "_runtime_quiescent", lambda _roots: None)
    calls = []
    def launch(app_root, command, **_):
        calls.append((app_root.name, command))
        return 0, {"result": "healthy" if command == "health" else "stopped" if command == "stop" else "started"}
    monkeypatch.setattr(upgrade.mvp, "_run_launcher", launch)
    return dict(roots=roots, source_assets=assets, target_assets=target_assets, local=local,
        old_entry=entry, new_entry=new_entry, setup=setup, calls=calls)


def arguments(fixture):
    return dict(install_root=fixture["roots"].INSTALL_ROOT, release_dir=fixture["target_assets"],
        native_entry_dir=fixture["new_entry_dir"] if "new_entry_dir" in fixture else fixture["setup"].parent / "new-entry",
        setup_executable=fixture["setup"], local_app_data_base=fixture["local"], confirm_no_active_tasks=True)


def protected(fixture):
    root = fixture["roots"].INSTALL_ROOT
    return {p.relative_to(root).as_posix(): p.read_bytes() for area in (root / "data", root / "config")
            for p in area.rglob("*") if p.is_file()}


def finish(fixture):
    return upgrade.finish_upgrade(install_root=fixture["roots"].INSTALL_ROOT, release_dir=fixture["target_assets"],
        local_app_data_base=fixture["local"], verify_registration=lambda *_: None)


def test_running_source_preflight_defers_database_read_and_never_stops_service(installed, monkeypatch):
    root = installed["roots"].INSTALL_ROOT
    before = protected(installed)
    monkeypatch.setattr(upgrade, "_source_runtime_stopped", lambda _: False)
    monkeypatch.setattr(upgrade, "_eligible", lambda *_: pytest.fail("inspected a live database"))
    monkeypatch.setattr(upgrade, "_stop_source_runtime", lambda *_: pytest.fail("stopped an unconfirmed install"))

    result = upgrade.inspect_upgrade(
        install_root=root, release_dir=installed["target_assets"], local_app_data_base=installed["local"],
    )

    assert result["upgrade_state"] == "ELIGIBLE" and result["shutdown_required"] is True
    assert not (root / "state" / upgrade.ACTIVE_NAME).exists()
    assert protected(installed) == before


def test_stopped_preflight_does_not_authorize_stopping_new_tasks(installed, monkeypatch):
    import json
    from enterprise import install_setup_bridge as bridge

    root = installed["roots"].INSTALL_ROOT
    payload = dict(schema_version=bridge.UPGRADE_REQUEST_SCHEMA, operation="upgrade-retained",
                   install_mode="custom", install_root=str(root), username="", password="",
                   password_confirmation="", confirm_no_active_tasks=False)
    request = bridge._decode_request(json.dumps(payload).encode())
    options = arguments(installed) | {"automatic_shutdown": True, "resume_interrupted": True,
                                      "confirm_no_active_tasks": request["confirm_no_active_tasks"]}
    before = protected(installed)
    monkeypatch.setattr(upgrade, "_stop_source_runtime", lambda *_: pytest.fail("stopped without consent"))
    monkeypatch.setattr(upgrade, "_source_runtime_stopped", lambda _: False)
    closed = []
    monkeypatch.setattr(upgrade, "_close_source_launcher", lambda *_: closed.append(True))
    with pytest.raises(upgrade.InstallUpgradeError, match="INSTALL_UPGRADE_TASK_CONFIRMATION_REQUIRED"):
        upgrade.upgrade_retained(**options)
    assert not closed and not (root / "state" / upgrade.ACTIVE_NAME).exists()
    assert protected(installed) == before
    monkeypatch.setattr(upgrade, "_source_runtime_stopped", lambda _: True)
    assert upgrade.upgrade_retained(**options)["upgrade_state"] == "AWAITING_REGISTRATION"
    assert closed == [True]


def test_busy_launcher_preflight_leaves_no_upgrade_fence_and_same_setup_can_retry(installed, monkeypatch):
    root = installed["roots"].INSTALL_ROOT
    before = protected(installed)
    phases = []

    def stop(roots, local, relocated):
        assert roots.INSTALL_ROOT == root and local == installed["local"] and not relocated
        phases.append("stop")

    def close(path, token):
        assert path == root / "InfiniteCanvas.exe"
        assert token["sha256"] == installed["old_entry"].sha256
        assert phases[-1] == "stop"
        phases.append("close")
        if phases.count("close") == 1:
            raise upgrade.InstallUpgradeError("INSTALL_UPGRADE_SOURCE_LAUNCHER_BUSY")

    monkeypatch.setattr(upgrade, "_stop_source_runtime", stop)
    monkeypatch.setattr(upgrade, "_close_source_launcher", close)
    options = arguments(installed) | {"automatic_shutdown": True, "resume_interrupted": True}
    with pytest.raises(upgrade.InstallUpgradeError, match="INSTALL_UPGRADE_SOURCE_LAUNCHER_BUSY"):
        upgrade.upgrade_retained(**options)
    assert protected(installed) == before
    assert not (root / "state" / upgrade.ACTIVE_NAME).exists()
    assert not (root / "state/system-update-active.lock").exists()

    result = upgrade.upgrade_retained(**options)
    assert result["upgrade_state"] == "AWAITING_REGISTRATION"
    assert phases == ["stop", "close", "stop", "close"]
    assert finish(installed)["upgrade_state"] == "COMPLETE"
    assert protected(installed) == before


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("valid", [True, False])
def test_adopted_lock_uses_supervisor_not_reserving_launcher(installed, monkeypatch, legacy, valid):
    from enterprise.runtime import ownership, state

    roots = installed["roots"]
    local = installed["local"]
    exe = str(roots.APP_ROOT / "python/python.exe")
    lock = {
        "lock_phase": "adopted", "owner_pid": 17, "owner_process_created_at": 100,
        "owner_executable": exe, "supervisor_pid": 23, "supervisor_process_created_at": 200,
        "supervisor_executable": exe,
    }
    monkeypatch.setattr(state.RuntimeStateStore, "read_lock", lambda _: lock)
    monkeypatch.setattr(upgrade, "_legacy_runtime_roots", lambda *_: roots if legacy else None)
    calls = []
    monkeypatch.setattr(upgrade, "_source_runtime_stopped", lambda _: bool(calls))
    monkeypatch.setattr(ownership, "process_identity", lambda pid: (
        ownership.ProcessIdentity(23, 200 if valid else 201, exe) if pid == 23 else None
    ))

    def launch(path, command):
        calls.append((path, command))
        return 0, {"result": "stopped"}

    monkeypatch.setattr(upgrade.mvp, "_run_launcher", launch)
    monkeypatch.setattr(upgrade, "_prepare_legacy_runtime_for_rollback", lambda *_: None)
    if valid:
        upgrade._stop_source_runtime(roots, local)
        assert calls == [(roots.APP_ROOT, "stop")]
    else:
        with pytest.raises(upgrade.InstallUpgradeError, match="INSTALL_UPGRADE_SOURCE_RUNTIME_UNPROVEN"):
            upgrade._stop_source_runtime(roots, local)
        assert not calls


def test_only_owned_legacy_service_is_stopped_and_rechecked(installed, monkeypatch):
    from enterprise.runtime import ownership, state

    roots = installed["roots"]
    local = installed["local"]
    legacy = derive_portable_path_roots(
        PortableRootInputs(roots.INSTALL_ROOT, local, use_legacy_shared_runtime=True), roots.APP_ROOT.name,
    )
    owner = ownership.ProcessIdentity(17, 12345, str(roots.APP_ROOT / "python/python.exe"))
    calls = []

    def read_lock(store):
        assert store.root == legacy.RUNTIME_ROOT
        return {
            "owner_pid": owner.pid,
            "owner_process_created_at": owner.created_at,
            "owner_executable": owner.executable,
        }

    def stopped(runtime_roots):
        assert runtime_roots.RUNTIME_ROOT == legacy.RUNTIME_ROOT
        calls.append("verify")
        return len(calls) > 1

    def launch(path, command):
        assert path == roots.APP_ROOT and command == "stop"
        calls.append("stop")
        return 0, {"result": "stopped"}

    monkeypatch.setattr(upgrade, "_legacy_runtime_roots", lambda *_: legacy)
    monkeypatch.setattr(upgrade, "_source_runtime_stopped", stopped)
    monkeypatch.setattr(state.RuntimeStateStore, "read_lock", read_lock)
    monkeypatch.setattr(ownership, "process_identity", lambda _: owner)
    monkeypatch.setattr(upgrade.mvp, "_run_launcher", launch)
    upgrade._stop_source_runtime(roots, local)
    assert calls == ["verify", "stop", "verify"]


@pytest.mark.parametrize("legacy", [False, True])
def test_foreign_runtime_is_never_stopped_by_setup(installed, monkeypatch, tmp_path, legacy):
    from enterprise.runtime import state

    roots = installed["roots"]
    local = installed["local"]
    monkeypatch.setattr(upgrade, "_legacy_runtime_roots", lambda *_: roots if legacy else None)
    monkeypatch.setattr(upgrade, "_source_runtime_stopped", lambda _: False)
    monkeypatch.setattr(state.RuntimeStateStore, "read_lock", lambda _: {
        "owner_pid": 17, "owner_process_created_at": 12345,
        "owner_executable": str(tmp_path / "another-install/python/python.exe"),
    })

    def reject_live_shared_owner(*_):
        raise upgrade.InstallUpgradeError("INSTALL_PROGRAM_RUNTIME_BUSY")

    monkeypatch.setattr(upgrade, "_prepare_legacy_runtime_for_rollback", reject_live_shared_owner)
    monkeypatch.setattr(upgrade.mvp, "_run_launcher", lambda *_: pytest.fail("stopped a foreign service"))
    with pytest.raises(upgrade.InstallUpgradeError, match="INSTALL_UPGRADE_SOURCE_RUNTIME_UNPROVEN"):
        upgrade._stop_source_runtime(roots, local)


@pytest.mark.parametrize(("keep_original", "fail_health"), [(True, False), (False, False), (True, True), (False, True)])
def test_upgrade_adapts_a_moved_or_copied_installation(installed, tmp_path, monkeypatch, keep_original, fail_health):
    from enterprise.release.release_manifest_v2 import read_release_manifest_v2

    root = installed["roots"].INSTALL_ROOT
    manifest = read_release_manifest_v2(installed["roots"].APP_ROOT / "release-manifest.json")
    lifecycle.refresh_installed_proof(installed["roots"], manifest)
    original_record = (root / "state/installation.json").read_bytes()
    original_id = json.loads(original_record)["installation_id"]
    original_pointer = (root / "state/current-release.json").read_bytes()
    original_data = protected(installed)
    selected = tmp_path / "changed-location"
    if keep_original:
        shutil.copytree(root, selected)
    else:
        assert root.resolve().is_relative_to(tmp_path.resolve()) and selected.parent.resolve() == tmp_path.resolve()
        root.rename(selected)
    moved = dict(installed, roots=derive_portable_path_roots(
        PortableRootInputs(selected, installed["local"]), installed["roots"].APP_ROOT.name,
    ))
    preview = upgrade.inspect_upgrade(
        install_root=selected, release_dir=moved["target_assets"], local_app_data_base=moved["local"],
    )
    assert preview["upgrade_state"] == "ELIGIBLE" and preview["relocated_source"]
    assert (selected / "state/installation.json").read_bytes() == original_record
    assert not (selected / "state" / upgrade.ACTIVE_NAME).exists()

    if fail_health:
        run_launcher = upgrade.mvp._run_launcher

        def failing_health(app_root, command, **kwargs):
            if command == "health" and app_root.name.startswith("ice-2026.07.7-"):
                return 2, {"code": "SYSTEM_UPDATE_TARGET_HEALTH_FAILED"}
            return run_launcher(app_root, command, **kwargs)

        monkeypatch.setattr(upgrade.mvp, "_run_launcher", failing_health)

    result = upgrade.upgrade_retained(**arguments(moved))
    assert result["relocated_source"]
    if fail_health:
        assert result["upgrade_state"] == "ROLLED_BACK"
        assert (selected / "state/installation.json").read_bytes() == original_record
        assert not (selected / "state" / upgrade.ACTIVE_NAME).exists()
        assert upgrade.inspect_upgrade(
            install_root=selected, release_dir=moved["target_assets"], local_app_data_base=moved["local"],
        )["upgrade_state"] == "ELIGIBLE"
    else:
        assert result["upgrade_state"] == "AWAITING_REGISTRATION"
        assert finish(moved)["upgrade_state"] == "COMPLETE"
        record = json.loads((selected / "state/installation.json").read_bytes())
        assert Path(record["install_root"]) == selected
        assert record["installation_id"] == result["installation_id"]
        assert (record["installation_id"] != original_id) is keep_original
        assert result["installation_id"] in (selected / "state/windows-maintenance/support.ini").read_text()

    assert protected(moved) == original_data
    if keep_original:
        assert (root / "state/installation.json").read_bytes() == original_record
        assert (root / "state/current-release.json").read_bytes() == original_pointer
        assert protected(installed) == original_data


def test_relocated_directory_requires_its_complete_source_launcher(installed, tmp_path):
    from enterprise.install_entry import InstallEntryError

    root = installed["roots"].INSTALL_ROOT
    duplicate = tmp_path / "incomplete-copy"
    shutil.copytree(root, duplicate)
    record = duplicate / "state/installation.json"
    before = record.read_bytes()
    with pytest.raises(InstallEntryError, match="INSTALL_IDENTITY_PATH_MISMATCH"):
        upgrade.validate_installation_record(duplicate, upgrade._snapshot(record))
    (duplicate / "InfiniteCanvas.exe").write_bytes(b"MZ foreign")
    with pytest.raises(upgrade.InstallUpgradeError, match="INSTALL_UPGRADE_SOURCE_ENTRY_UNPROVEN"):
        upgrade.inspect_upgrade(
            install_root=duplicate, release_dir=installed["target_assets"], local_app_data_base=installed["local"],
        )

    assert record.read_bytes() == before
    assert (root / "state/installation.json").read_bytes() == before
    assert not (duplicate / "state" / upgrade.ACTIVE_NAME).exists()


def test_offline_registry_prestaging_preserves_database_and_native_recovery(installed,tmp_path):
    from enterprise.migrations.canvas_workspace import release_registry
    f=installed;area=tmp_path/'target-area'
    path=area/'payload/release-evidence/database-schema.json'
    evidence=json.loads(path.read_bytes());registry=release_registry()
    evidence.update(migration_registry_sha256=migration_registry_sha256(registry),
                    versioned_migration_ids=[step.migration_id for step in registry])
    path.write_bytes(canonical_json(evidence))
    manifest=area/'ops-release-manifest-v2.json';doc=json.loads(manifest.read_bytes())
    archive=area/doc['archive']['filename'];inventory=area/'release-payload-inventory.json'
    _rebind_fixture(manifest,archive,inventory,doc)
    for source in (manifest,archive,inventory):shutil.copyfile(source,f['target_assets']/source.name)
    before=protected(f)
    assert upgrade.inspect_upgrade(install_root=f['roots'].INSTALL_ROOT,release_dir=f['target_assets'],
        local_app_data_base=f['local'])['upgrade_state']=='ELIGIBLE'
    assert upgrade.upgrade_retained(**arguments(f))['upgrade_state']=='AWAITING_REGISTRATION'
    assert finish(f)['upgrade_state']=='COMPLETE'
    assert protected(f)==before


@pytest.mark.parametrize("target_failure", [False, True])
def test_page_upgraded_source_without_registration_uses_existing_entry_repair(installed, monkeypatch, target_failure):
    from enterprise import install_entry_repair
    from enterprise.install_entry import repair_fixed_entry
    f = installed; roots = f["roots"]
    (roots.STATE_ROOT / "installation.json").unlink()
    (roots.STATE_ROOT / "native-entry.json").write_bytes(canonical_json({
        "schema_version": "enterprise-native-entry-v1", "launcher_sha256": f["old_entry"].sha256}))
    before = protected(f)
    pointer_before = (roots.STATE_ROOT / "current-release.json").read_bytes()
    args = dict(install_root=roots.INSTALL_ROOT, release_dir=f["target_assets"], local_app_data_base=f["local"])
    with pytest.raises(lifecycle.LifecycleError, match="INSTALL_LIFECYCLE_IDENTITY_REQUIRED"):
        upgrade.inspect_upgrade(**args)
    entry_args = dict(install_root=roots.INSTALL_ROOT, entry=f["new_entry"], local_app_data_base=f["local"])
    assert install_entry_repair.inspect_fixed_entry(**entry_args)["entry_state"] == "REGISTRATION_REQUIRED"
    assert not (roots.STATE_ROOT / "installation.json").exists()
    monkeypatch.setattr(install_entry_repair, "_runtime_quiescent", lambda _: None)
    assert repair_fixed_entry(**entry_args)["repair_state"] == "SUCCEEDED"
    assert (roots.STATE_ROOT / "current-release.json").read_bytes() == pointer_before
    assert protected(f) == before
    assert upgrade.inspect_upgrade(**args)["upgrade_state"] == "ELIGIBLE"
    installation = (roots.STATE_ROOT / "installation.json").read_bytes()
    if target_failure:
        monkeypatch.setattr(upgrade.mvp, "_run_launcher", lambda app, command, **_:
            (2, {"code": "SYSTEM_UPDATE_TARGET_HEALTH_FAILED"})
            if command == "health" and app.name.startswith("ice-2026.07.7-")
            else (0, {"result": "stopped"}))
    result = upgrade.upgrade_retained(**arguments(f))
    if target_failure:
        assert result["upgrade_state"] == "ROLLED_BACK"
        # Rollback reactivates the original source with a new activation time.
        current = json.loads((roots.STATE_ROOT / "current-release.json").read_bytes())
        source = json.loads(pointer_before)
        assert {key: current[key] for key in ("release_id", "manifest_sha256", "app_root_relative", "schema_version")} == {
            key: source[key] for key in ("release_id", "manifest_sha256", "app_root_relative", "schema_version")}
        assert current["previous_release_id"] == result["target_release_id"]
        assert (roots.STATE_ROOT / "installation.json").read_bytes() == installation
    else:
        assert result["upgrade_state"] == "AWAITING_REGISTRATION"
        assert finish(f)["upgrade_state"] == "COMPLETE"
    assert protected(f) == before


@pytest.mark.parametrize("retained", [False, True])
def test_shared_upgrade_changes_program_and_native_tools_preserves_business_and_identity(installed, retained):
    f = installed; root = f["roots"].INSTALL_ROOT
    before = protected(f)
    identity = json.loads((root / "state/installation.json").read_bytes())["installation_id"]
    if retained:
        lifecycle.uninstall_retaining_data(install_root=root, release_dir=f["source_assets"], local_app_data_base=f["local"], confirm_no_active_tasks=True)
    result = upgrade.upgrade_retained(**arguments(f))
    assert result["upgrade_state"] == "AWAITING_REGISTRATION"
    assert result["installation_id"] == identity and (root / upgrade.ACTIVE_NAME).exists() is False
    assert (root / "state" / upgrade.ACTIVE_NAME).exists()
    assert protected(f) == before
    assert (root / "InfiniteCanvas.exe").read_bytes() == f["new_entry"].data
    assert (root / "state/windows-maintenance/maintenance-setup.exe").read_bytes() == f["setup"].read_bytes()
    assert f["calls"] == [(result["target_release_id"], "start"), (result["target_release_id"], "health")]
    assert finish(f)["upgrade_state"] == "COMPLETE"
    assert not (root / "state" / upgrade.ACTIVE_NAME).exists()
    assert lifecycle.inspect_lifecycle(install_root=root, release_dir=f["target_assets"], local_app_data_base=f["local"])["lifecycle_state"] == "INSTALLED"
    assert protected(f) == before


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize("target_failure", [False, True])
def test_stopped_wal_mode_source_does_not_gain_sidecars_from_shared_reads(installed, monkeypatch, retained, target_failure):
    f = installed; root = f["roots"].INSTALL_ROOT
    database = root / "data/enterprise.db"
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    before = protected(f)
    if target_failure:
        def launch(app_root, command, **_):
            return (2, {"code": "SYSTEM_UPDATE_TARGET_HEALTH_FAILED"}) if command == "health" and app_root.name.startswith("ice-2026.07.7-") else (0, {"result": "stopped"})
        monkeypatch.setattr(upgrade.mvp, "_run_launcher", launch)
    if retained:
        lifecycle.uninstall_retaining_data(install_root=root, release_dir=f["source_assets"], local_app_data_base=f["local"], confirm_no_active_tasks=True)
    result = upgrade.upgrade_retained(**arguments(f))
    assert result["upgrade_state"] == ("ROLLED_BACK" if target_failure else "AWAITING_REGISTRATION")
    assert protected(f) == before
    assert all(not database.with_name(database.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))


@pytest.mark.parametrize("field", list(upgrade.SLOTS))
def test_interrupted_native_field_publication_recovers_original_objects_without_db_restore(installed, monkeypatch, field):
    f = installed; root = f["roots"].INSTALL_ROOT
    before = protected(f)
    original = files._file(root / "InfiniteCanvas.exe")
    def die(stage):
        if stage == field + "_published":
            raise Interrupted()
    monkeypatch.setattr(upgrade, "_checkpoint", die)
    with pytest.raises(Interrupted):
        upgrade.upgrade_retained(**arguments(f))
    monkeypatch.setattr(upgrade, "_checkpoint", lambda _stage: None)
    result = upgrade.recover_upgrade(install_root=root, release_dir=f["target_assets"], local_app_data_base=f["local"], confirm_no_active_tasks=True)
    assert result["upgrade_state"] == "ROLLED_BACK"
    assert files._file(root / "InfiniteCanvas.exe") == original
    assert protected(f) == before
    assert not (root / "state/system-update-active.lock").exists()
    assert not (root / "state" / upgrade.ACTIVE_NAME).exists()


def test_target_health_failure_restores_native_objects_before_source_start(installed, monkeypatch):
    f = installed; root = f["roots"].INSTALL_ROOT
    before = files._file(root / "InfiniteCanvas.exe")
    def launch(app_root, command, *, rollback_controller=None):
        if app_root.name != f["roots"].APP_ROOT.name and command == "health":
            return 2, {"code": "RUNTIME_HEALTH_FAILED"}
        if app_root.name == f["roots"].APP_ROOT.name and command == "start":
            assert files._file(root / "InfiniteCanvas.exe") == before
            assert rollback_controller.parent == f["roots"].RELEASE_ROOT
            assert rollback_controller.name.startswith("ice-2026.07.7-")
        else:
            assert rollback_controller is None
        return 0, {"result": "ok"}
    monkeypatch.setattr(upgrade.mvp, "_run_launcher", launch)
    result = upgrade.upgrade_retained(**arguments(f))
    assert result["upgrade_state"] == "ROLLED_BACK" and files._file(root / "InfiniteCanvas.exe") == before


def test_resume_rollback_with_source_pointer_already_restored(installed, monkeypatch):
    f = installed
    roots = f["roots"]

    def launch(app_root, command, **_):
        if command == "start":
            return 2, {"code": "RUNTIME_CONTROL_ERROR", "failure_stage": "service_host_readiness_wait"}
        return 0, {"result": "stopped"}

    monkeypatch.setattr(upgrade.mvp, "_run_launcher", launch)
    with pytest.raises(upgrade.InstallUpgradeError, match="INSTALL_UPGRADE_RECOVERY_REQUIRED"):
        upgrade.upgrade_retained(**arguments(f))
    assert upgrade.read_current_release_result_from_state_root(roots.STATE_ROOT).release.release_id == roots.APP_ROOT.name

    def no_runtime_command(*args, **kwargs):
        pytest.fail("Recovery must inspect quiescence without stopping the inactive candidate")

    monkeypatch.setattr(upgrade.mvp, "_run_launcher", no_runtime_command)
    assert upgrade.recover_upgrade(install_root=roots.INSTALL_ROOT, release_dir=f["target_assets"],
        local_app_data_base=f["local"], confirm_no_active_tasks=True)["upgrade_state"] == "ROLLED_BACK"
    assert not (roots.STATE_ROOT / upgrade.ACTIVE_NAME).exists()


def source_support(fixture, damage="none"):
    root = fixture["roots"].INSTALL_ROOT
    directory = root / "state/windows-maintenance"; directory.mkdir()
    setup = directory / "maintenance-setup.exe"
    original = b"MZ-original-maintenance-cache"
    setup.write_bytes(original)
    identity = json.loads((root / "state/installation.json").read_bytes())["installation_id"]
    info = directory / "support.ini"
    info.write_text("[Lifecycle]\nProduct=MEIS-DaCaiTou/Infinite-Canvas-Enterprise\n"
        f"InstallationId={identity}\nSetupSha256={hashlib.sha256(original).hexdigest()}\n"
        f"SetupSize={len(original)}\n", encoding="utf8")
    if damage == "checksum":
        setup.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    elif damage == "setup-missing":
        setup.unlink()
    elif damage == "info-missing":
        info.unlink()
    elif damage == "metadata":
        info.write_bytes(b"[Lifecycle]\nbroken")
    return {name: path.read_bytes() if path.exists() else None for name, path in (("setup", setup), ("support", info))}


@pytest.mark.parametrize("damage", ["none", "checksum", "setup-missing", "info-missing", "metadata"])
def test_source_cache_is_read_only_preflight_then_retained_and_replaced_in_same_upgrade(installed, damage):
    f = installed; root = f["roots"].INSTALL_ROOT
    original = source_support(f, damage)
    business = protected(f)
    state = {p.relative_to(root): p.read_bytes() for p in (root / "state").rglob("*") if p.is_file()}
    preflight = upgrade.inspect_upgrade(install_root=root, release_dir=f["target_assets"], local_app_data_base=f["local"])
    assert preflight["maintenance_support_rebuild_required"] is (damage != "none")
    assert state == {p.relative_to(root): p.read_bytes() for p in (root / "state").rglob("*") if p.is_file()}
    result = upgrade.upgrade_retained(**arguments(f))
    directory = root / "state/install-upgrades" / result["operation_id"]
    for key, expected in original.items():
        saved = directory / ("original-" + key)
        assert (saved.read_bytes() if saved.exists() else None) == expected
    assert (root / upgrade.SLOTS["setup"]).read_bytes() == f["setup"].read_bytes()
    upgrade._support(root, result["installation_id"])
    assert finish(f)["upgrade_state"] == "COMPLETE" and protected(f) == business


@pytest.mark.parametrize("field,value", [("InstallationId", "f" * 32), ("Product", "another-product")])
def test_conflicting_source_support_identity_is_not_silently_adopted(installed, field, value):
    f = installed; root = f["roots"].INSTALL_ROOT; source_support(f)
    info = root / upgrade.SLOTS["support"]
    from configparser import ConfigParser
    parser = ConfigParser(); parser.read(info, encoding="utf8"); parser["Lifecycle"][field] = value
    with info.open("w", encoding="utf8") as stream: parser.write(stream)
    with pytest.raises(upgrade.InstallUpgradeError, match="SUPPORT_IDENTITY_CONFLICT"):
        upgrade.upgrade_retained(**arguments(f))
    assert not (root / "state/install-upgrades").exists()


def test_damaged_old_cache_never_weakens_target_validation(installed):
    f = installed; root = f["roots"].INSTALL_ROOT; original = source_support(f, "checksum")
    f["setup"].write_bytes(b"damaged-target")
    with pytest.raises(upgrade.InstallUpgradeError, match="SETUP_UNPROVEN"):
        upgrade.upgrade_retained(**arguments(f))
    assert not (root / "state/install-upgrades").exists()
    assert (root / upgrade.SLOTS["setup"]).read_bytes() == original["setup"]


def test_cache_changed_while_observing_is_not_classified_as_repairable(installed, monkeypatch):
    from enterprise import install_upgrade_support as support
    f = installed; root = f["roots"].INSTALL_ROOT; source_support(f)
    original = support._token
    calls = []
    def token(path, limit):
        result = original(path, limit)
        calls.append(path)
        if len(calls) == 2:
            with (root / upgrade.SLOTS["support"]).open("ab") as stream:
                stream.write(b"; concurrently changed\n")
        return result
    monkeypatch.setattr(support, "_token", token)
    with pytest.raises(upgrade.InstallUpgradeError, match="SUPPORT_CHANGED"):
        upgrade.inspect_upgrade(install_root=root, release_dir=f["target_assets"], local_app_data_base=f["local"])
    assert not (root / "state/install-upgrades").exists()


def test_rebuilt_target_cache_tampering_still_blocks_final_registration(installed):
    f = installed; root = f["roots"].INSTALL_ROOT; source_support(f, "checksum")
    result = upgrade.upgrade_retained(**arguments(f))
    setup = root / upgrade.SLOTS["setup"]
    with setup.open("ab") as stream:
        stream.write(b"changed-after-publication")
    with pytest.raises(upgrade.InstallUpgradeError, match="SUPPORT_UNPROVEN"):
        finish(f)
    assert (root / "state" / upgrade.ACTIVE_NAME).exists()
    state = json.loads((root / "state/install-upgrades" / result["operation_id"] / "state.json").read_bytes())
    assert state["state"] != "COMPLETE"


def test_occupied_old_cache_keeps_fence_until_explicit_recovery(installed, monkeypatch):
    import ctypes
    f = installed; root = f["roots"].INSTALL_ROOT; original = source_support(f, "checksum")
    business = protected(f); entry = files._file(root / "InfiniteCanvas.exe")
    interrupted_at(f, monkeypatch, "upgrade_ready")
    tx, _state = upgrade._load(root, f["local"], upgrade.verify_release_assets(f["target_assets"]))
    handle = files._kernel.CreateFileW(str(files._io(root / upgrade.SLOTS["setup"])),
        0x80000000, 1, None, 3, 0, None)  # Share reads, deny deletion/move.
    assert handle != ctypes.c_void_p(-1).value
    try:
        with pytest.raises(files.CacheError, match="FILE_BUSY"):
            tx.publish()
        assert (root / "state" / upgrade.ACTIVE_NAME).exists()
        assert (root / "state/system-update-active.lock").exists()
        assert protected(f) == business
    finally:
        files._kernel.CloseHandle(handle)
    result = upgrade.recover_upgrade(install_root=root, release_dir=f["target_assets"],
        local_app_data_base=f["local"], confirm_no_active_tasks=True)
    assert result["upgrade_state"] == "ROLLED_BACK"
    assert files._file(root / "InfiniteCanvas.exe") == entry and protected(f) == business
    assert (root / upgrade.SLOTS["setup"]).read_bytes() == original["setup"]
    assert not (root / "state" / upgrade.ACTIVE_NAME).exists()


@pytest.mark.parametrize("failure", ["health", "setup_published", "support_published"])
def test_damaged_cache_upgrade_failure_restores_original_program_and_cache(installed, monkeypatch, failure):
    f = installed; root = f["roots"].INSTALL_ROOT; original = source_support(f, "checksum")
    business = protected(f); entry = files._file(root / "InfiniteCanvas.exe")
    if failure == "health":
        monkeypatch.setattr(upgrade.mvp, "_run_launcher", lambda app, command, **_:
            (2, {"code": "RUNTIME_HEALTH_FAILED"}) if app != f["roots"].APP_ROOT and command == "health"
            else (0, {"result": "ok"}))
        result = upgrade.upgrade_retained(**arguments(f))
    else:
        interrupted_at(f, monkeypatch, failure)
        monkeypatch.setattr(upgrade, "_checkpoint", lambda _stage: None)
        result = upgrade.recover_upgrade(install_root=root, release_dir=f["target_assets"], local_app_data_base=f["local"], confirm_no_active_tasks=True)
    assert result["upgrade_state"] == "ROLLED_BACK"
    assert files._file(root / "InfiniteCanvas.exe") == entry and protected(f) == business
    assert (root / upgrade.SLOTS["setup"]).read_bytes() == original["setup"]
    assert (root / upgrade.SLOTS["support"]).read_bytes() == original["support"]
    assert not (root / "state" / upgrade.ACTIVE_NAME).exists()


@pytest.mark.parametrize("value", [False, 1, "true", None])
def test_task_confirmation_is_typed_and_required_before_any_upgrade_writes(installed, value):
    f = installed
    with pytest.raises(upgrade.InstallUpgradeError, match="TASK_CONFIRMATION_REQUIRED"):
        upgrade.upgrade_retained(**(arguments(f) | {"confirm_no_active_tasks": value}))
    assert not (f["roots"].STATE_ROOT / "install-upgrades").exists()


def test_untrusted_setup_and_native_bundle_refuse_before_source_restoration(installed):
    f = installed; root = f["roots"].INSTALL_ROOT
    f["setup"].write_bytes(b"not-an-executable")
    with pytest.raises(upgrade.InstallUpgradeError, match="SETUP_UNPROVEN"):
        upgrade.upgrade_retained(**arguments(f))
    assert not (root / "state/install-upgrades").exists()


@pytest.mark.parametrize("stage", ["active_published", "fence_published", "source_fenced", "job_bound", "upgrade_ready"])
@pytest.mark.parametrize("retained", [False, True])
def test_pre_execution_interruption_never_loses_startup_fence_or_original_data(installed, monkeypatch, stage, retained):
    f = installed; root = f["roots"].INSTALL_ROOT
    before = protected(f)
    if retained:
        lifecycle.uninstall_retaining_data(install_root=root, release_dir=f["source_assets"], local_app_data_base=f["local"], confirm_no_active_tasks=True)
    def die(value):
        if value == stage:
            raise Interrupted()
    monkeypatch.setattr(upgrade, "_checkpoint", die)
    with pytest.raises(Interrupted):
        upgrade.upgrade_retained(**arguments(f))
    monkeypatch.setattr(upgrade, "_checkpoint", lambda _stage: None)
    result = upgrade.recover_upgrade(install_root=root, release_dir=f["target_assets"], local_app_data_base=f["local"], confirm_no_active_tasks=True)
    assert result["upgrade_state"] == "ROLLED_BACK"
    assert protected(f) == before and (root / "InfiniteCanvas.exe").read_bytes() == f["old_entry"].data
    assert not (root / "state/system-update-active.lock").exists()


def interrupted_at(fixture, monkeypatch, phase):
    def die(value):
        if value == phase:
            raise Interrupted()
    monkeypatch.setattr(upgrade, "_checkpoint", die)
    with pytest.raises(Interrupted):
        upgrade.upgrade_retained(**arguments(fixture))
    monkeypatch.setattr(upgrade, "_checkpoint", lambda _stage: None)


@pytest.mark.parametrize("stage", ["source_fenced", "awaiting_registration"])
def test_confirmed_same_setup_resumes_interrupted_attempt(installed, monkeypatch, stage):
    root = installed["roots"].INSTALL_ROOT
    before = protected(installed)
    interrupted_at(installed, monkeypatch, stage)
    old = json.loads((root / "state" / upgrade.ACTIVE_NAME).read_bytes())["operation_id"]

    result = upgrade.upgrade_retained(**arguments(installed), resume_interrupted=True)

    assert result["upgrade_state"] == "AWAITING_REGISTRATION"
    if stage == "source_fenced":
        assert result["operation_id"] != old
        state = json.loads((root / "state/install-upgrades" / old / "state.json").read_bytes())
        assert state["state"] == "ROLLED_BACK"
    else:
        assert result["operation_id"] == old
        target = result["target_release_id"]
        assert installed["calls"].count((target, "start")) == 1
    assert finish(installed)["upgrade_state"] == "COMPLETE"
    assert protected(installed) == before


def test_successful_upgrade_cannot_be_rolled_back_when_registration_is_interrupted(installed, monkeypatch):
    f = installed; root = f["roots"].INSTALL_ROOT
    interrupted_at(f, monkeypatch, "awaiting_registration")
    calls = list(f["calls"])
    # Inno appends the proven uninstaller receipt to the same support object.
    with (root / "state/windows-maintenance/support.ini").open("ab") as stream:
        stream.write(b"Uninstaller=unins000.exe\nUninstallerSha256=" + b"a" * 64 + b"\n")
    recovered = upgrade.recover_upgrade(install_root=root, release_dir=f["target_assets"], local_app_data_base=f["local"], confirm_no_active_tasks=True)
    assert recovered["upgrade_state"] == "AWAITING_REGISTRATION" and f["calls"] == calls
    assert (root / "InfiniteCanvas.exe").read_bytes() == f["new_entry"].data
    assert finish(f)["upgrade_state"] == "COMPLETE"


def test_copied_candidate_same_bytes_has_no_original_object_authority(installed, monkeypatch):
    f = installed; root = f["roots"].INSTALL_ROOT
    interrupted_at(f, monkeypatch, "entry_published")
    entry = root / "InfiniteCanvas.exe"
    # Keep the original object at an unexpected location, replace only this
    # owned test candidate with a distinct file holding identical bytes.
    displaced = root / "displaced-entry"; entry.rename(displaced); shutil.copyfile(displaced, entry)
    copied = files._file(entry)
    with pytest.raises(upgrade.InstallUpgradeError, match="TOOL_CHANGED"):
        upgrade.recover_upgrade(install_root=root, release_dir=f["target_assets"], local_app_data_base=f["local"], confirm_no_active_tasks=True)
    assert files._file(entry) == copied and displaced.exists()
    assert (root / "state" / upgrade.ACTIVE_NAME).exists()


def test_identical_foreign_fence_is_not_adopted_or_deleted(installed, monkeypatch):
    f = installed; root = f["roots"].INSTALL_ROOT
    interrupted_at(f, monkeypatch, "fence_published")
    lock = root / "state/system-update-active.lock"
    owned = root / "state/displaced-fence"; lock.rename(owned); shutil.copyfile(owned, lock)
    foreign = files._file(lock)
    with pytest.raises(upgrade.InstallUpgradeError, match="FENCE_CHANGED"):
        upgrade.recover_upgrade(install_root=root, release_dir=f["target_assets"], local_app_data_base=f["local"], confirm_no_active_tasks=True)
    assert files._file(lock) == foreign and owned.exists()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_sqlite_sidecar_refuses_before_any_upgrade_publication(installed, suffix):
    f = installed; root = f["roots"].INSTALL_ROOT
    (root / ("data/enterprise.db" + suffix)).write_bytes(b"do-not-recover-implicitly")
    with pytest.raises(lifecycle.LifecycleError):
        upgrade.upgrade_retained(**arguments(f))
    assert not (root / "state/install-upgrades").exists()


def test_unowned_source_entry_refuses_before_any_upgrade_publication(installed):
    f = installed; root = f["roots"].INSTALL_ROOT
    (root / "InfiniteCanvas.exe").write_bytes(b"MZ-unowned")
    with pytest.raises(upgrade.InstallUpgradeError, match="SOURCE_ENTRY_UNPROVEN"):
        upgrade.upgrade_retained(**arguments(f))
    assert not (root / "state/install-upgrades").exists()

def test_setup_inspection_reuses_its_verified_release_assets(installed, monkeypatch):
    from enterprise import fresh_install, install_setup_bridge as bridge
    from enterprise.runtime import portable

    fixture = installed
    assets = fixture["target_assets"]
    root = fixture["roots"].INSTALL_ROOT
    verified_by = []
    original = fresh_install.verify_release_assets

    def verify(directory):
        verified_by.append(directory)
        return original(directory)

    monkeypatch.setattr(portable, "windows_local_app_data_known_folder", lambda: fixture["local"])
    monkeypatch.setattr(bridge, "_release_asset_directory", lambda _: assets)
    monkeypatch.setattr(bridge, "_validated_install_root", lambda *_a, **_kw: root)
    monkeypatch.setattr(fresh_install, "verify_release_assets", verify)
    monkeypatch.setattr(upgrade, "verify_release_assets", verify)
    before = protected(fixture)
    result = bridge._run_install_request({
        "schema_version": bridge.UPGRADE_REQUEST_SCHEMA, "operation": "inspect-upgrade",
    }, raw_app_root=assets)
    assert result["upgrade_state"] == "ELIGIBLE"
    assert verified_by == [assets]
    assert protected(fixture) == before
