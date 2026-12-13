"""Owned offline upgrade/reinstall through the shared update engine.

Application, native entry, retained Setup, and Windows registration have separate
checkpoints. Original native objects stay in the installation's recovery journal.
Database migrations and exact backup recovery reuse the shared update engine.
"""
from __future__ import annotations

from configparser import ConfigParser
import hashlib
import io
import json
import os
from pathlib import Path
import uuid

from enterprise import install_cache as files, install_lifecycle as lifecycle
from enterprise import install_database_preparation as database_preparation
from enterprise import install_upgrade_support as support_cache
from enterprise.fresh_install import VerifiedReleaseAssets, verify_release_assets
from enterprise.install_entry import (
    ENTRY_NAME, _record, _snapshot, installation_root_matches, validate_installation_record, verify_entry_bundle,
)
from enterprise.install_repair import ProgramRepairError
from enterprise.ops.update import mvp
from enterprise.migrations.versioned import restore_database_backup
from enterprise.ops.update.versions import compare_versions
from enterprise.paths import PortableRootInputs, derive_portable_path_roots, validate_path_roots_for_use
from enterprise.release.current_release import (
    read_current_release_result_from_state_root, sync_state_root_directory,
)
from enterprise.release.release_manifest_v2 import canonical_json, read_release_manifest_v2, verify_materialized_release
from enterprise.runtime.windows_install_registration import relocated_installation_id
from enterprise.runtime.windows_owned_move import check_move_available, rename_owned, release_fence

PLAN_SCHEMA = "enterprise-offline-upgrade-plan-v1"
STATE_SCHEMA = "enterprise-offline-upgrade-state-v1"
ACTIVE_SCHEMA = "enterprise-offline-upgrade-active-v1"
ACTIVE_NAME = "install-upgrade-active.json"
DATABASE_MODES = {"same-schema-no-migration", "versioned-forward-migration"}
SUPPORTED_SCHEMA_VERSIONS = frozenset({1, *(step.to_version for step in mvp.RELEASE_MIGRATIONS)})
SLOTS = {"entry": ENTRY_NAME, "record": "state/installation.json",
         "setup": "state/windows-maintenance/maintenance-setup.exe",
         "support": "state/windows-maintenance/support.ini"}
STATES = {"PREPARED", "SOURCE_RESTORED", "PREPARING_DATABASE", "READY", "EXECUTING", "AWAITING_REGISTRATION",
          "COMPLETE", "ROLLING_BACK", "ROLLED_BACK", "RECOVERY_REQUIRED"}
PLAN_KEYS = {"schema_version", "operation_id", "installation_id", "install_root", "root_identity",
             "local_app_data_base", "retained_source", "data_identity", "config_identity", "config",
             "source_release_id", "source_manifest_sha256", "source_pointer", "target_release_id",
             "target_manifest_sha256", "slots", "system_fence", "database_identity", "database_contract", "lease"}


class InstallUpgradeError(RuntimeError):
    def __init__(self, code="INSTALL_UPGRADE_RECOVERY_REQUIRED"):
        self.code = code
        super().__init__(code)


def _fail(code="INSTALL_UPGRADE_RECOVERY_REQUIRED"):
    raise InstallUpgradeError(code)


def _checkpoint(stage):
    """Owned tests may terminate their runner; no runtime injection setting."""


def _read(path):
    if files._io(files._safe(path)).stat().st_nlink == 2:
        value = lifecycle._read_fence(path)
        return value, hashlib.sha256(canonical_json(value)).hexdigest()
    value, digest = files._read(path)
    return value, digest


def _blob(path, data):
    files._safe(path, missing=True)
    with files._io(path).open("xb") as stream:
        stream.write(data); stream.flush(); os.fsync(stream.fileno())
    return files._file(path)


def _file_or_none(path):
    files._safe(path, missing=True)
    return files._file(path) if files._exists(path) else None


def _support(root, installation_id):
    try:
        support_cache.validate_published_support(root, installation_id)
    except support_cache.SupportError as exc:
        raise InstallUpgradeError(exc.code) from exc


def _source_support(root, installation_id):
    try:
        return support_cache.inspect_source_support(root, installation_id)
    except support_cache.SupportError as exc:
        raise InstallUpgradeError(exc.code) from exc


def _runtime_identity(store, lock):
    # After handoff the reserving launcher exits. Only the supervisor owns the service.
    if lock and lock.get("lock_phase") == "adopted":
        return store.lock_supervisor_identity(lock)
    return store.lock_owner_identity(lock)


def _legacy_runtime_roots(roots, local_app_data_base, relocated=False):
    from enterprise.runtime.portable import _app_uses_legacy_shared_runtime

    if not _app_uses_legacy_shared_runtime(roots.APP_ROOT):
        return None
    legacy = derive_portable_path_roots(
        PortableRootInputs(roots.INSTALL_ROOT, Path(local_app_data_base), use_legacy_shared_runtime=True),
        roots.APP_ROOT.name,
    )
    if relocated:
        from enterprise.runtime.state import RuntimeStateStore

        store = RuntimeStateStore(legacy.RUNTIME_ROOT)
        files._safe(store.lock_path, missing=True)
        owner = _runtime_identity(store, store.read_lock())
        source_python = roots.APP_ROOT / "python" / "python.exe"
        if owner is None or os.path.normcase(owner.executable) != os.path.normcase(str(source_python)):
            return None
    return legacy


def _prepare_legacy_runtime_for_rollback(roots, local_app_data_base, relocated=False):
    """Prove the shared slot is free before changing an old installation."""
    from enterprise.install_repair import _ports
    from enterprise.runtime.control import RuntimeController, inspect_runtime
    from enterprise.runtime.state import RuntimeStateStore
    from enterprise.runtime.supervisor import SupervisorConfig

    legacy = _legacy_runtime_roots(roots, local_app_data_base, relocated)
    if legacy is None:
        return
    runtime = legacy.RUNTIME_ROOT
    store = RuntimeStateStore(runtime)
    for path in (store.lock_path, store.state_path, store.reconcile_path, runtime / "launch-context.json"):
        files._safe(path, missing=True)
    if not files._exists(store.lock_path):
        state = store.read_state()
        if files._exists(store.reconcile_path) or (
            files._exists(store.state_path) and (state is None or state.get("state") != "stopped")
        ):
            _fail("INSTALL_PROGRAM_RUNTIME_BUSY")
        if state is not None:
            ports = _ports(roots)
            status = inspect_runtime(SupervisorConfig(
                app_root=roots.APP_ROOT, runtime_root=runtime, mode="service-host",
                upstream_port=ports["UPSTREAM_PORT"], gateway_port=ports["GATEWAY_PORT"],
            ))
            if status["start_disposition"] not in {"stopped", "stale_runtime_state"}:
                _fail("INSTALL_PROGRAM_RUNTIME_BUSY")
        return
    lock = store.read_lock()
    owner = _runtime_identity(store, lock)
    if owner is None:
        _fail("INSTALL_PROGRAM_RUNTIME_BUSY")
    recorded_python = Path(owner.executable)
    recorded_app = recorded_python.parent.parent
    recorded_install = recorded_app.parent.parent
    release_id = lock.get("release_id")
    if (
        not recorded_python.is_absolute()
        or recorded_python.name.casefold() != "python.exe"
        or recorded_python.parent.name.casefold() != "python"
        or recorded_app.parent.name.casefold() != "releases"
        or recorded_app.name != release_id
    ):
        _fail("INSTALL_PROGRAM_RUNTIME_BUSY")
    files._safe(recorded_python, missing=True)
    recorded = derive_portable_path_roots(
        PortableRootInputs(recorded_install, Path(local_app_data_base), use_legacy_shared_runtime=True),
        release_id,
    )
    ports = _ports(recorded)
    config = SupervisorConfig(
        app_root=recorded.APP_ROOT,
        runtime_root=runtime,
        mode="service-host",
        upstream_port=ports["UPSTREAM_PORT"],
        gateway_port=ports["GATEWAY_PORT"],
    )
    controller = RuntimeController(config)
    if not controller.reconcile_superseded_dead_release_runtime(inspect_runtime(config)):
        _fail("INSTALL_PROGRAM_RUNTIME_BUSY")


def _database_update_mode(source, target):
    if compare_versions(str(source.section("identity")["release_version"]),
                        str(target.section("identity")["release_version"])) != "newer":
        _fail("INSTALL_UPGRADE_TARGET_NOT_NEWER")
    # Registry pre-staging changes the evidence bytes while leaving the actual
    # schema unchanged. The shared preparer verifies both schema shapes before
    # execution; an evidence-file digest is not a schema identity.
    mode = mvp._database_contract_mode(source, target)
    if mode not in DATABASE_MODES:
        _fail("INSTALL_UPGRADE_DATABASE_CONTRACT_UNSUPPORTED")
    return mode


def _eligible(roots, source, target):
    mode = _database_update_mode(source, target)
    metadata, preparation = database_preparation.inspect(roots)
    if metadata["schema_version"] not in SUPPORTED_SCHEMA_VERSIONS:
        _fail("INSTALL_UPGRADE_DATABASE_CONTRACT_UNSUPPORTED")
    program = roots.APP_ROOT
    if not files._exists(program):
        directory, plan, _state = lifecycle._active(roots)
        program, _entry = lifecycle._placements(roots, directory, plan)
    evidence = mvp._database_evidence(program, source)
    if (evidence.get("schema_version") != metadata["schema_version"]
            or metadata["schema_sha256"] != evidence.get("schema_objects_sha256")):
        _fail("INSTALL_UPGRADE_DATABASE_CONTRACT_UNSUPPORTED")
    if mode == "versioned-forward-migration":
        # 离线安装包自带目标版本完整迁移注册表：只要源版本已登记的迁移清单是目标注册表的精确前缀
        # （且当前数据库对象摘要与源证据一致），即可单包一步完成备份、顺序迁移与失败回滚，
        # 不再强迫用户先装过渡预置包再装正式包。
        source_ids = evidence.get("versioned_migration_ids")
        target_steps = mvp.RELEASE_MIGRATIONS
        if not isinstance(source_ids, list) or len(source_ids) > len(target_steps):
            _fail("INSTALL_UPGRADE_DATABASE_CONTRACT_UNSUPPORTED")
        prefix = target_steps[:len(source_ids)]
        if (
            [step.migration_id for step in prefix] != source_ids
            or evidence.get("migration_registry_sha256") != mvp.migration_registry_sha256(prefix)
        ):
            _fail("INSTALL_UPGRADE_DATABASE_CONTRACT_UNSUPPORTED")
    return metadata, preparation


def _upgrade_assets(release_dir, verified_assets: VerifiedReleaseAssets | None) -> VerifiedReleaseAssets:
    if verified_assets is None:
        return verify_release_assets(Path(release_dir))
    if verified_assets.manifest_path.parent != Path(release_dir):
        _fail("INSTALL_UPGRADE_ASSET_DIRECTORY_MISMATCH")
    return verified_assets


def _source_runtime_stopped(runtime_roots):
    try:
        lifecycle._runtime_quiescent(runtime_roots)
    except ProgramRepairError as exc:
        if exc.code != "INSTALL_PROGRAM_RUNTIME_BUSY":
            raise
        return False
    return True


def _stop_source_runtime(roots, local_app_data_base, relocated=False):
    from enterprise.runtime.ownership import process_identity, same_process
    from enterprise.runtime.state import RuntimeStateStore

    legacy = _legacy_runtime_roots(roots, local_app_data_base, relocated)
    runtime_roots = legacy or roots
    if _source_runtime_stopped(runtime_roots):
        return

    store = RuntimeStateStore(runtime_roots.RUNTIME_ROOT)
    owner = _runtime_identity(store, store.read_lock())
    source_python = roots.APP_ROOT / "python" / "python.exe"
    if (owner is None or os.path.normcase(owner.executable) != os.path.normcase(str(source_python))
            or not same_process(owner, process_identity(owner.pid))):
        if legacy is not None:
            try:
                _prepare_legacy_runtime_for_rollback(roots, local_app_data_base, relocated)
            except InstallUpgradeError as exc:
                if exc.code != "INSTALL_PROGRAM_RUNTIME_BUSY":
                    raise
                raise InstallUpgradeError("INSTALL_UPGRADE_SOURCE_RUNTIME_UNPROVEN") from exc
        if _source_runtime_stopped(runtime_roots):
            return
        _fail("INSTALL_UPGRADE_SOURCE_RUNTIME_UNPROVEN")

    code, result = mvp._run_launcher(roots.APP_ROOT, "stop")
    if code != 0 or result.get("result") not in {"stopped", "already_stopped"}:
        _fail("INSTALL_UPGRADE_SOURCE_STOP_UNCONFIRMED")
    if not _source_runtime_stopped(runtime_roots):
        _fail("INSTALL_UPGRADE_SOURCE_STOP_UNCONFIRMED")


def _close_source_launcher(entry_source, source_entry_token):
    from enterprise.runtime.windows_launcher_window import LauncherWindowBusy, close_launcher_windows

    try:
        close_launcher_windows(entry_source)
        check_move_available(entry_source, source_entry_token)
    except LauncherWindowBusy as exc:
        raise InstallUpgradeError("INSTALL_UPGRADE_SOURCE_LAUNCHER_BUSY") from exc
    except files.CacheError as exc:
        if exc.code != "INSTALL_LIFECYCLE_FILE_BUSY":
            raise
        raise InstallUpgradeError("INSTALL_UPGRADE_SOURCE_LAUNCHER_BUSY") from exc


def inspect_upgrade(*, install_root, release_dir, local_app_data_base, verified_assets=None):
    assets = _upgrade_assets(release_dir, verified_assets)
    if files._exists(Path(install_root) / "state" / ACTIVE_NAME):
        tx, state = _load(install_root, local_app_data_base, assets)
        # Read-only state is not proof that execution or registration completed.
        return tx.public("AWAITING_REGISTRATION" if state["state"] in {"AWAITING_REGISTRATION", "COMPLETE"}
                         else "RECOVERY_REQUIRED")
    roots, record, source = lifecycle.current_source(
        install_root=install_root, local_app_data_base=local_app_data_base,
        require_stopped=False, allow_relocation=True,
    )
    relocated = not installation_root_matches(roots.INSTALL_ROOT, record)
    if relocated and files._file(roots.INSTALL_ROOT / ENTRY_NAME)["sha256"] != record["native_entry"]["sha256"]:
        _fail("INSTALL_UPGRADE_SOURCE_ENTRY_UNPROVEN")
    mode = _database_update_mode(source, assets.manifest)
    stopped = _source_runtime_stopped(_legacy_runtime_roots(roots, local_app_data_base, relocated) or roots)
    preparation = None
    if stopped:
        _metadata, preparation = _eligible(roots, source, assets.manifest)
    support = _source_support(roots.INSTALL_ROOT, record["installation_id"])
    return {"installation_id": record["installation_id"], "source_release_id": source.release_id,
            "target_release_id": assets.manifest.release_id, "upgrade_state": "ELIGIBLE",
            "database_update_mode": mode,
            "database_preparation_required": preparation is not None,
            "shutdown_required": not stopped,
            "relocated_source": relocated,
            "maintenance_support_rebuild_required": support.rebuild_required,
            "maintenance_support_reason": support.reason}


class _Transaction:
    def __init__(self, roots, directory, plan):
        self.roots, self.directory, self.plan = roots, directory, plan

    def state(self, name, **fields):
        if name not in STATES:
            _fail()
        files._state(self.directory / "state.json", {"schema_version": STATE_SCHEMA,
            "operation_id": self.plan["operation_id"], "state": name, **fields})

    def basics(self):
        p, r = self.plan, self.roots
        if (files._identity(r.INSTALL_ROOT) != p["root_identity"]
                or files._identity(r.DATA_ROOT) != p["data_identity"]
                or files._identity(r.CONFIG_ROOT) != p["config_identity"]
                or files._file(r.CONFIG_ROOT / "enterprise.env") != p["config"]):
            _fail("INSTALL_UPGRADE_SOURCE_CHANGED")
        active, digest = _read(r.STATE_ROOT / ACTIVE_NAME)
        if (active != {"schema_version": ACTIVE_SCHEMA, "operation_id": p["operation_id"],
                       "installation_id": p["installation_id"], "plan_sha256": hashlib.sha256(canonical_json(p)).hexdigest()}
                or lifecycle._marker(r.STATE_ROOT / ACTIVE_NAME) != lifecycle._marker(self.directory / "active.json")):
            _fail()
        common = r.STATE_ROOT / "system-update-active.lock"
        if files._exists(common):
            marker = lifecycle._marker(common)
            if marker["identity"] != p["system_fence"]["identity"]:
                recovery = self.directory / "recovery-fence.json"
                if not files._exists(recovery) or marker != lifecycle._marker(recovery):
                    _fail("INSTALL_UPGRADE_FENCE_CHANGED")
            if marker != p["system_fence"]:
                status, _ = _read(self.directory / "state.json")
                payload, _ = _read(common)
                if (payload.get("schema_version") != mvp.LOCK_SCHEMA
                        or "job_id" not in status or payload.get("job_id") != status["job_id"]):
                    _fail("INSTALL_UPGRADE_FENCE_CHANGED")
        self.database_identity()

    def database_identity(self, *, remember=False):
        """A shared-engine restore replaces the SQLite file, but not its owner.

        Only exact verified backup bytes can establish the replacement identity.
        Remember it before restarting the source, whose normal writes may then
        change bytes. Old same-schema plans retain their original object check.
        """
        current = lifecycle._plain_file_identity(self.roots.DATA_ROOT / "enterprise.db")
        receipt_path = self.directory / "database-restored.json"
        if files._exists(receipt_path):
            receipt, _ = _read(receipt_path)
            if receipt != {"operation_id": self.plan["operation_id"], "database_identity": current}:
                _fail("INSTALL_UPGRADE_DATABASE_CHANGED")
            return
        if current == self.plan["database_identity"]:
            return
        if self.plan.get("database_update_mode") != "versioned-forward-migration":
            _fail("INSTALL_UPGRADE_DATABASE_CHANGED")
        binding, _ = _read(self.directory / "job.json")
        store = mvp.UpdateJobStore(self.roots)
        job_plan = store.read_plan(binding["job_id"])
        if (binding.get("plan_sha256") != hashlib.sha256(canonical_json(self.plan)).hexdigest()
                or binding.get("job_plan_sha256") != hashlib.sha256(canonical_json(job_plan)).hexdigest()):
            _fail("INSTALL_UPGRADE_JOB_CHANGED")
        _result, backup = mvp.verified_job_database_backup(self.roots, binding["job_id"])
        if (files._file(self.roots.DATA_ROOT / "enterprise.db")["sha256"] != backup.backup_sha256
                or lifecycle._database_contract(self.roots) != self.plan["database_contract"]):
            _fail("INSTALL_UPGRADE_DATABASE_CHANGED")
        if remember:
            files._new_json(receipt_path, {"operation_id": self.plan["operation_id"], "database_identity": current})

    def slots(self):
        self.basics()
        result = {}
        for key, relative in SLOTS.items():
            spec = self.plan["slots"][key]
            if key == "support" and files._exists(self.directory / "registration.json"):
                registration, _ = _read(self.directory / "registration.json")
                if (set(registration) != {"schema_version", "operation_id", "support"}
                        or registration["schema_version"] != "enterprise-offline-registration-v1"
                        or registration["operation_id"] != self.plan["operation_id"]
                        or not _valid_file(registration["support"])
                        or registration["support"]["identity"] != spec["candidate"]["identity"]):
                    _fail()
                spec = {**spec, "candidate": registration["support"]}
            current = _file_or_none(self.roots.INSTALL_ROOT / relative)
            old = _file_or_none(self.directory / ("original-" + key))
            candidate = _file_or_none(self.directory / ("candidate-" + key))
            if (old not in (None, spec["before"]) or candidate not in (None, spec["candidate"])
                    or current not in (None, spec["before"], spec["candidate"])
                    or sum(value == spec["candidate"] for value in (current, candidate)) != 1
                    or (spec["before"] is not None and sum(value == spec["before"] for value in (current, old)) != 1)
                    or (spec["before"] is None and old is not None)):
                _fail("INSTALL_UPGRADE_TOOL_CHANGED")
            result[key] = (current, old, candidate)
        return result

    def publish(self):
        for key, relative in SLOTS.items():
            current, old, candidate = self.slots()[key]
            spec = self.plan["slots"][key]
            if current == spec["candidate"]:
                continue
            target = self.roots.INSTALL_ROOT / relative
            if spec["before"] is not None and current == spec["before"]:
                rename_owned(target, self.directory / ("original-" + key), spec["before"])
                sync_state_root_directory(target.parent)
                _checkpoint(key + "_retained")
            rename_owned(self.directory / ("candidate-" + key), target, spec["candidate"])
            sync_state_root_directory(target.parent)
            sync_state_root_directory(self.directory)
            _checkpoint(key + "_published")
        self.slots()

    def restore(self):
        for key, relative in reversed(tuple(SLOTS.items())):
            current, old, candidate = self.slots()[key]
            spec = self.plan["slots"][key]
            target = self.roots.INSTALL_ROOT / relative
            if current == spec["candidate"]:
                rename_owned(target, self.directory / ("candidate-" + key), spec["candidate"])
                _checkpoint(key + "_withdrawn")
            if spec["before"] is not None and old == spec["before"]:
                rename_owned(self.directory / ("original-" + key), target, spec["before"])
                _checkpoint(key + "_restored")
            sync_state_root_directory(target.parent)
        self.slots()

    def refresh(self, release_id):
        roots = derive_portable_path_roots(PortableRootInputs(self.roots.INSTALL_ROOT, Path(self.plan["local_app_data_base"])), release_id)
        manifest = read_release_manifest_v2(roots.APP_ROOT / "release-manifest.json")
        expected = self.plan["target_manifest_sha256"] if release_id == self.plan["target_release_id"] else self.plan["source_manifest_sha256"]
        if manifest.raw_sha256 != expected or manifest.release_id != release_id:
            _fail()
        lifecycle.refresh_installed_proof(
            roots, manifest,
            allow_relocation=release_id == self.plan["source_release_id"] and self.plan.get("relocated_source", False),
        )

    def inspect_database(self, database):
        """Supply shared-engine reads only from this proven stopped SQLite.

        Ordinary mode=ro opens of a stopped WAL-mode database can create empty
        WAL/SHM files. Keep the existing offline immutable inspection and its
        sidecar rejection; never delete or adopt such files after the fact.
        """
        if Path(database) != self.roots.DATA_ROOT / "enterprise.db":
            _fail("INSTALL_UPGRADE_DATABASE_CHANGED")
        self.basics()
        lifecycle._runtime_quiescent(self.roots)
        metadata = lifecycle._database_inspection(self.roots)
        if {key: metadata[key] for key in ("schema_version", "schema_sha256", "ledger_sha256")} != self.plan["database_contract"]:
            _fail("INSTALL_UPGRADE_DATABASE_CHANGED")
        return metadata

    def prepare_database(self):
        proof = self.plan.get("database_preparation")
        if proof is None:
            return
        self.basics()
        common = self.roots.STATE_ROOT / "system-update-active.lock"
        if not files._exists(common) or lifecycle._marker(common) != self.plan["system_fence"]:
            _fail("INSTALL_UPGRADE_FENCE_CHANGED")
        pointer = read_current_release_result_from_state_root(self.roots.STATE_ROOT)
        source = read_release_manifest_v2(self.roots.APP_ROOT / "release-manifest.json")
        if (pointer.raw_sha256 != self.plan["source_pointer"]
                or source.raw_sha256 != self.plan["source_manifest_sha256"]
                or files._file(self.roots.STATE_ROOT / "installation.json") != self.plan["slots"]["record"]["before"]
                or files._exists(self.roots.RUNTIME_ROOT / "runtime-reconcile.lock")):
            _fail("INSTALL_UPGRADE_SOURCE_CHANGED")
        lifecycle._runtime_quiescent(self.roots)
        self.state("PREPARING_DATABASE")
        _checkpoint("database_preparing")
        database_preparation.prepare(self.roots, proof, self.plan["database_contract"])
        _checkpoint("database_prepared")
        self.state("SOURCE_RESTORED")

    def published_tools(self):
        """Only Inno's proven support-object registration fields may change."""
        self.basics()
        _support(self.roots.INSTALL_ROOT, self.plan["installation_id"])
        for key, relative in SLOTS.items():
            spec = self.plan["slots"][key]
            current = files._file(self.roots.INSTALL_ROOT / relative)
            if (current["identity"] != spec["candidate"]["identity"]
                    or (key != "support" and current != spec["candidate"])
                    or _file_or_none(self.directory / ("candidate-" + key)) is not None
                    or _file_or_none(self.directory / ("original-" + key)) != spec["before"]):
                _fail("INSTALL_UPGRADE_TOOL_CHANGED")

    def launcher(self, app_root, command):
        rollback_controller = None
        if command == "start":
            if app_root.name == self.plan["target_release_id"]:
                self.publish()
            elif app_root.name == self.plan["source_release_id"]:
                self.database_identity(remember=True)
                self.restore()
                # The update engine has verified the installed controller. Its
                # rollback entry uses the original Python and starts original
                # service code under the restored pointer.
                rollback_controller = self.roots.RELEASE_ROOT / self.plan["target_release_id"]
            else:
                _fail()
            self.refresh(app_root.name)
        if command == "health" and app_root.name == self.plan["target_release_id"]:
            _checkpoint("target_health")
        return mvp._run_launcher(app_root, command, rollback_controller=rollback_controller)

    def release_active(self):
        self.basics()
        path = self.roots.STATE_ROOT / ACTIVE_NAME
        release_fence(path, lifecycle._marker(self.directory / "active.json"))
        sync_state_root_directory(self.roots.STATE_ROOT)

    def public(self, name):
        return {"operation_id": self.plan["operation_id"], "installation_id": self.plan["installation_id"],
                "source_release_id": self.plan["source_release_id"], "target_release_id": self.plan["target_release_id"],
                "upgrade_state": name, "database_update_mode": self.plan.get("database_update_mode", "same-schema-no-migration"),
                "relocated_source": self.plan.get("relocated_source", False)}


def _transfer_lock(roots, token, job_id):
    """Rewrite the owned fence in place: there is never an unlocked startup gap."""
    path = roots.STATE_ROOT / "system-update-active.lock"
    if lifecycle._marker(path) != token:
        _fail()
    with files._io(path).open("r+b") as stream:
        if files._fd_identity(stream) != token["identity"]:
            _fail()
        raw = stream.read(16384)
        if hashlib.sha256(raw).hexdigest() != token["sha256"]:
            _fail()
        data = canonical_json({"schema_version": mvp.LOCK_SCHEMA, "job_id": job_id, "created_at": mvp.utc_now()})
        stream.seek(0); stream.write(data); stream.truncate(); stream.flush(); os.fsync(stream.fileno())
        if files._fd_identity(stream) != token["identity"]:
            _fail()
    sync_state_root_directory(roots.STATE_ROOT)


def upgrade_retained(*, install_root, release_dir, native_entry_dir, setup_executable,
                     local_app_data_base, confirm_no_active_tasks=False, notify_progress=None, verified_assets=None,
                     automatic_shutdown=False, resume_interrupted=False):
    if confirm_no_active_tasks is not True and not automatic_shutdown:
        _fail("INSTALL_UPGRADE_TASK_CONFIRMATION_REQUIRED")
    root = files._safe(Path(install_root))
    assets = _upgrade_assets(release_dir, verified_assets)
    active = root / "state" / ACTIVE_NAME
    if files._exists(active):
        if confirm_no_active_tasks is not True:
            _fail("INSTALL_UPGRADE_TASK_CONFIRMATION_REQUIRED")
        if not resume_interrupted:
            _fail("INSTALL_UPGRADE_EXPLICIT_RECOVERY_REQUIRED")
        if notify_progress is not None:
            notify_progress("recovering", "")
        resumed = recover_upgrade(install_root=root, release_dir=release_dir,
            local_app_data_base=local_app_data_base, confirm_no_active_tasks=True, verified_assets=assets)
        if resumed["upgrade_state"] != "ROLLED_BACK":
            return resumed
        if files._exists(active):
            _fail("INSTALL_UPGRADE_EXPLICIT_RECOVERY_REQUIRED")
    roots, record, source = lifecycle.current_source(
        install_root=root, local_app_data_base=local_app_data_base,
        require_stopped=not automatic_shutdown, allow_relocation=True,
    )
    relocated = not installation_root_matches(root, record)
    source_record = _snapshot(root / SLOTS["record"])
    if source_record is None or validate_installation_record(root, source_record, allow_relocation=True) != record:
        _fail("INSTALL_UPGRADE_SOURCE_CHANGED")
    source_pointer = read_current_release_result_from_state_root(roots.STATE_ROOT)
    if source_pointer.release.release_id != source.release_id or source_pointer.release.manifest_sha256 != source.raw_sha256:
        _fail("INSTALL_UPGRADE_SOURCE_CHANGED")
    _database_update_mode(source, assets.manifest)
    support = _source_support(root, record["installation_id"])
    identity = assets.manifest.section("enterprise_source")
    entry = verify_entry_bundle(Path(native_entry_dir), commit=identity["commit"], tree=identity["tree"])
    setup = files._safe(Path(setup_executable))
    setup_token = files._file(setup)
    if not 1 <= setup_token["size_bytes"] <= 512 * 1024 * 1024:
        _fail("INSTALL_UPGRADE_SETUP_UNPROVEN")
    setup_bytes = files._io(setup).read_bytes()
    if (not setup_bytes.startswith(b"MZ") or hashlib.sha256(setup_bytes).hexdigest() != setup_token["sha256"]
            or files._file(setup) != setup_token):
        _fail("INSTALL_UPGRADE_SETUP_UNPROVEN")
    # Source restoration retains its existing startup fence for the parent
    # transaction; installed sources acquire a create-only equivalent fence.
    lock = roots.STATE_ROOT / "system-update-active.lock"
    retained_source = files._exists(lock)
    if relocated and retained_source:
        _fail("INSTALL_LIFECYCLE_UPGRADE_RECOVERY_REQUIRED")
    entry_source = root / ENTRY_NAME
    if retained_source:
        old_directory, previous, state = lifecycle._active(roots)
        _program, entry_source = lifecycle._placements(roots, old_directory, previous)
        fence = lifecycle._marker(lock)
    else:
        fence = None
    source_entry_token = files._file(entry_source)
    if source_entry_token["sha256"] != record["native_entry"]["sha256"]:
        _fail("INSTALL_UPGRADE_SOURCE_ENTRY_UNPROVEN")
    if automatic_shutdown and not retained_source:
        if notify_progress is not None:
            notify_progress("STOPPING_SOURCE", "")
        if confirm_no_active_tasks is True:
            _stop_source_runtime(roots, local_app_data_base, relocated)
        elif not _source_runtime_stopped(_legacy_runtime_roots(roots, local_app_data_base, relocated) or roots):
            _fail("INSTALL_UPGRADE_TASK_CONFIRMATION_REQUIRED")
        _close_source_launcher(entry_source, source_entry_token)
    metadata, preparation = _eligible(roots, source, assets.manifest)
    _prepare_legacy_runtime_for_rollback(roots, local_app_data_base, relocated)
    if (read_current_release_result_from_state_root(roots.STATE_ROOT).raw_sha256 != source_pointer.raw_sha256
            or _snapshot(root / SLOTS["record"]) != source_record):
        _fail("INSTALL_UPGRADE_SOURCE_CHANGED")
    installation_id = record["installation_id"]
    if relocated:
        installation_id = relocated_installation_id(root, Path(record["install_root"]), installation_id)
    operation = uuid.uuid4().hex
    directory = roots.STATE_ROOT / "install-upgrades" / operation
    files._safe(directory, missing=True)
    files._io(directory).mkdir(parents=True, exist_ok=False)
    with files._io(directory / "runner.lock").open("xb") as stream:
        stream.write(b"C"); stream.flush(); os.fsync(stream.fileno())
    support_directory = roots.STATE_ROOT / "windows-maintenance"
    files._safe(support_directory, missing=True)
    files._io(support_directory).mkdir(exist_ok=True)
    parser = ConfigParser(interpolation=None)
    parser.optionxform = str
    parser["Lifecycle"] = {"Product": "MEIS-DaCaiTou/Infinite-Canvas-Enterprise", "InstallationId": installation_id,
        "SetupSha256": setup_token["sha256"], "SetupSize": str(setup_token["size_bytes"])}
    text = io.StringIO(); parser.write(text)
    candidate_record = _record(root, entry, source_record, allow_relocation=relocated, installation_id=installation_id)
    payloads = {"entry": entry.data, "record": canonical_json(candidate_record),
                "setup": setup_bytes, "support": text.getvalue().encode("ascii")}
    slots = {key: {"before": support.before[key] if key in support.before else _file_or_none(entry_source if key == "entry" else root / relative),
                   "candidate": _blob(directory / ("candidate-" + key), payloads[key])}
             for key, relative in SLOTS.items()}
    if slots["entry"]["before"] != source_entry_token:
        _fail("INSTALL_UPGRADE_SOURCE_ENTRY_UNPROVEN")
    if fence is None:
        files._new_json(directory / "system-fence.json", {"schema_version": ACTIVE_SCHEMA,
            "operation_id": operation, "installation_id": installation_id})
        fence = lifecycle._marker(directory / "system-fence.json")
    plan = {"schema_version": PLAN_SCHEMA, "operation_id": operation, "installation_id": installation_id,
        "install_root": str(root), "root_identity": files._identity(root),
        "local_app_data_base": str(Path(local_app_data_base)), "retained_source": retained_source,
        "data_identity": files._identity(roots.DATA_ROOT), "config_identity": files._identity(roots.CONFIG_ROOT),
        "config": files._file(roots.CONFIG_ROOT / "enterprise.env"), "source_release_id": source.release_id,
        "source_manifest_sha256": source.raw_sha256, "source_pointer": source_pointer.raw_sha256,
        "target_release_id": assets.manifest.release_id, "target_manifest_sha256": assets.manifest.raw_sha256,
        "slots": slots, "system_fence": fence,
        "database_identity": lifecycle._plain_file_identity(roots.DATA_ROOT / "enterprise.db"),
        "database_contract": {key: metadata[key] for key in ("schema_version", "schema_sha256", "ledger_sha256")},
        "database_update_mode": mvp._database_contract_mode(source, assets.manifest),
        "lease": files._file(directory / "runner.lock")["identity"]}
    if preparation is not None:
        plan["database_preparation"] = preparation
    if relocated:
        plan["relocated_source"] = True
    files._new_json(directory / "plan.json", plan)
    files._new_json(directory / "active.json", {"schema_version": ACTIVE_SCHEMA, "operation_id": operation,
        "installation_id": installation_id, "plan_sha256": hashlib.sha256(canonical_json(plan)).hexdigest()})
    tx = _Transaction(roots, directory, plan)
    with files._lease(directory / "runner.lock", plan["lease"]):
        # State and immutable proof are durable before publishing ownership.
        tx.state("PREPARED")
        sync_state_root_directory(directory)
        os.link(files._io(directory / "active.json"), files._io(roots.STATE_ROOT / ACTIVE_NAME))
        sync_state_root_directory(roots.STATE_ROOT)
        _checkpoint("active_published")
        if not retained_source:
            os.link(files._io(directory / "system-fence.json"), files._io(lock))
        sync_state_root_directory(roots.STATE_ROOT)
        _checkpoint("fence_published")
        if retained_source:
            lifecycle._reinstall(roots, record, keep_fence=True)
        tx.state("SOURCE_RESTORED")
        lifecycle._runtime_quiescent(roots)
        tx.prepare_database()
        _checkpoint("source_fenced")
        prepared = mvp.UpdateMvpService(roots, database_inspector=tx.inspect_database).prepare_from_artifacts(
            actor_user_id="local-installation-owner:" + installation_id,
            manifest_path=assets.manifest_path,
            archive_path=assets.archive_path,
            inventory_path=assets.inventory_path,
            allow_direct_registry_prefix=True,
        )
        store = mvp.UpdateJobStore(roots)
        if prepared.database_update_mode != plan["database_update_mode"]:
            _fail("INSTALL_UPGRADE_DATABASE_CONTRACT_UNSUPPORTED")
        files._new_json(directory / "job.json", {"schema_version": "enterprise-offline-upgrade-job-v1",
            "operation_id": operation, "plan_sha256": hashlib.sha256(canonical_json(plan)).hexdigest(),
            "job_id": prepared.job_id, "job_plan_sha256": hashlib.sha256(canonical_json(store.read_plan(prepared.job_id))).hexdigest()})
        _checkpoint("job_bound")
        tx.state("READY", job_id=prepared.job_id)
        _checkpoint("upgrade_ready")
        status = store.read_status(prepared.job_id)
        store.write_status(prepared.job_id, "UPDATING", actor_user_id=status["actor_user_id"], result_code="SYSTEM_UPDATE_STARTED",
            source_release_id=source.release_id, target_release_id=assets.manifest.release_id)
        _transfer_lock(roots, fence, prepared.job_id)
        tx.state("EXECUTING", job_id=prepared.job_id)
        if notify_progress is not None:
            notify_progress("UPGRADING", operation)
        mvp.execute_update_job(
            roots,
            prepared.job_id,
            launcher=tx.launcher,
            database_inspector=tx.inspect_database,
            allow_direct_registry_prefix=True,
        )
        result = store.read_status(prepared.job_id)
        if result["state"] == "SUCCEEDED":
            tx.state("AWAITING_REGISTRATION", job_id=prepared.job_id)
            _checkpoint("awaiting_registration")
            return tx.public("AWAITING_REGISTRATION")
        if result["state"] in {"FAILED", "ROLLED_BACK"}:
            tx.restore()
            tx.state("ROLLED_BACK", job_id=prepared.job_id)
            tx.release_active()
            return tx.public("ROLLED_BACK")
        tx.state("RECOVERY_REQUIRED", job_id=prepared.job_id)
        _fail()


def _valid_file(value):
    return (type(value) is dict and set(value) == {"identity", "size_bytes", "sha256"}
            and files._valid_identity(value["identity"]) and type(value["size_bytes"]) is int
            and 0 <= value["size_bytes"] <= files.MAX_FILE_BYTES
            and type(value["sha256"]) is str and files.SHA.fullmatch(value["sha256"]))


def _valid_database_preparation(proof, identity):
    if (type(proof) is not dict or set(proof) - {"checkpointed_sha256"} != {"database", "sidecars"}
            or not _valid_file(proof["database"]) or proof["database"]["identity"] != identity):
        return False
    sidecars = proof["sidecars"]
    if (type(sidecars) is not dict or set(sidecars) != {"-wal", "-shm"}
            or not all(_valid_file(token) for token in sidecars.values())
            or sidecars["-shm"]["size_bytes"] != 32768):
        return False
    if "checkpointed_sha256" not in proof:
        return sidecars["-wal"]["size_bytes"] == 0
    digest = proof["checkpointed_sha256"]
    return sidecars["-wal"]["size_bytes"] > 32 and isinstance(digest, str) and bool(files.SHA.fullmatch(digest))


def _load(install_root, local_app_data_base, assets):
    root = files._safe(Path(install_root))
    active, _ = _read(root / "state" / ACTIVE_NAME)
    if (set(active) != {"schema_version", "operation_id", "installation_id", "plan_sha256"}
            or active["schema_version"] != ACTIVE_SCHEMA
            or type(active["operation_id"]) is not str or not files.ID.fullmatch(active["operation_id"])):
        _fail()
    directory = root / "state/install-upgrades" / active["operation_id"]
    plan, digest = _read(directory / "plan.json")
    if (set(plan) - {"database_preparation", "database_update_mode", "relocated_source"} != PLAN_KEYS
            or plan["schema_version"] != PLAN_SCHEMA
            or ("relocated_source" in plan and (plan["relocated_source"] is not True or plan["retained_source"]))
            or plan.get("database_update_mode", "same-schema-no-migration") not in DATABASE_MODES
            or plan["operation_id"] != active["operation_id"] or plan["installation_id"] != active["installation_id"]
            or digest != active["plan_sha256"] or not isinstance(plan["install_root"], str)
            or not isinstance(plan["local_app_data_base"], str)
            or os.path.normcase(plan["local_app_data_base"]) != os.path.normcase(str(Path(local_app_data_base)))
            or type(plan["retained_source"]) is not bool or not files.ID.fullmatch(str(plan["installation_id"]))
            or not all(files._valid_identity(plan[name]) for name in ("root_identity", "lease", "data_identity", "config_identity", "database_identity"))
            or not _valid_file(plan["config"]) or not _valid_file(plan["system_fence"])
            or type(plan["slots"]) is not dict or set(plan["slots"]) != set(SLOTS)
            or any(type(plan[name]) is not str or not files.SHA.fullmatch(plan[name])
                   for name in ("source_manifest_sha256", "source_pointer", "target_manifest_sha256"))
            or type(plan["database_contract"]) is not dict
            or set(plan["database_contract"]) != {"schema_version", "schema_sha256", "ledger_sha256"}
            or type(plan["database_contract"]["schema_version"]) is not int
            or plan["database_contract"]["schema_version"] not in SUPPORTED_SCHEMA_VERSIONS
            or any(type(plan["database_contract"][name]) is not str or not files.SHA.fullmatch(plan["database_contract"][name])
                   for name in ("schema_sha256", "ledger_sha256"))):
        _fail()
    if os.path.normcase(plan["install_root"]) != os.path.normcase(str(root)):
        _fail("INSTALL_IDENTITY_PATH_MISMATCH")
    if plan["target_release_id"] != assets.manifest.release_id or plan["target_manifest_sha256"] != assets.manifest.raw_sha256:
        _fail("INSTALL_UPGRADE_RECOVERY_PACKAGE_MISMATCH")
    if "database_preparation" in plan:
        proof = plan["database_preparation"]
        if plan["retained_source"] or not _valid_database_preparation(proof, plan["database_identity"]):
            _fail()
    for spec in plan["slots"].values():
        if (type(spec) is not dict or set(spec) != {"before", "candidate"}
                or not _valid_file(spec["candidate"]) or (spec["before"] is not None and not _valid_file(spec["before"]))):
            _fail()
    roots = derive_portable_path_roots(PortableRootInputs(root, Path(local_app_data_base)), plan["source_release_id"])
    validate_path_roots_for_use(roots)
    tx = _Transaction(roots, directory, plan)
    tx.basics()
    state, _ = _read(directory / "state.json")
    if (state.get("schema_version") != STATE_SCHEMA or state.get("operation_id") != plan["operation_id"]
            or state.get("state") not in STATES or set(state) - {"schema_version", "operation_id", "state", "job_id"}):
        _fail()
    if "job_id" in state:
        mvp.UpdateJobStore.validate_job_id(state["job_id"])
    bound = directory / "job.json"
    if files._exists(bound):
        receipt, _ = _read(bound)
        if (set(receipt) != {"schema_version", "operation_id", "plan_sha256", "job_id", "job_plan_sha256"}
                or receipt["schema_version"] != "enterprise-offline-upgrade-job-v1"
                or receipt["operation_id"] != plan["operation_id"] or receipt["plan_sha256"] != digest
                or ("job_id" in state and state["job_id"] != receipt["job_id"])):
            _fail("INSTALL_UPGRADE_JOB_CHANGED")
        mvp.UpdateJobStore.validate_job_id(receipt["job_id"])
        job_plan = mvp.UpdateJobStore(roots).read_plan(receipt["job_id"])
        if hashlib.sha256(canonical_json(job_plan)).hexdigest() != receipt["job_plan_sha256"]:
            _fail("INSTALL_UPGRADE_JOB_CHANGED")
        state = {**state, "job_id": receipt["job_id"]}
    elif "job_id" in state:
        _fail("INSTALL_UPGRADE_JOB_CHANGED")
    return tx, state


def recover_upgrade(*, install_root, release_dir, local_app_data_base, confirm_no_active_tasks=False, verified_assets=None):
    """Explicit interrupted-operation recovery; shared backups prove DB restore.

    Stop a proven target before reverting its pointer/tools. A successful engine
    result is only finalized, never downgraded after it may have served data.
    """
    if confirm_no_active_tasks is not True:
        _fail("INSTALL_UPGRADE_TASK_CONFIRMATION_REQUIRED")
    assets = _upgrade_assets(release_dir, verified_assets)
    tx, state = _load(install_root, local_app_data_base, assets)
    with files._lease(tx.directory / "runner.lock", tx.plan["lease"]):
        job_id = state.get("job_id")
        if job_id is None:
            # The parent has not delegated its fence to the update engine.
            # Complete an interrupted old-source object restoration only.
            if tx.plan["retained_source"]:
                record = validate_installation_record(tx.roots.INSTALL_ROOT, _snapshot(tx.roots.STATE_ROOT / "installation.json"))
                lifecycle._reinstall(tx.roots, record, keep_fence=True)
            lifecycle._runtime_quiescent(tx.roots)
            if "database_preparation" in tx.plan:
                lock = tx.roots.STATE_ROOT / "system-update-active.lock"
                if not files._exists(lock):
                    # Explicit recovery of death between active and fence
                    # publication; create-only linking never adopts a foreign lock.
                    os.link(files._io(tx.directory / "system-fence.json"), files._io(lock))
                    sync_state_root_directory(tx.roots.STATE_ROOT)
                tx.prepare_database()
            tx.restore()
            pointer = read_current_release_result_from_state_root(tx.roots.STATE_ROOT)
            source = read_release_manifest_v2(tx.roots.APP_ROOT / "release-manifest.json")
            verify_materialized_release(tx.roots.APP_ROOT, inventory_path=tx.roots.APP_ROOT / "release-payload-inventory.json")
            if (pointer.raw_sha256 != tx.plan["source_pointer"] or source.raw_sha256 != tx.plan["source_manifest_sha256"]
                    or lifecycle._database_contract(tx.roots) != tx.plan["database_contract"]):
                _fail()
            lock = tx.roots.STATE_ROOT / "system-update-active.lock"
            if files._exists(lock):
                if lifecycle._marker(lock) != tx.plan["system_fence"]:
                    _fail()
                release_fence(lock, tx.plan["system_fence"])
            elif tx.plan["retained_source"] or lifecycle._marker(tx.directory / "system-fence.json") != tx.plan["system_fence"]:
                _fail()
            tx.state("ROLLED_BACK")
            tx.release_active()
            return tx.public("ROLLED_BACK")
        store = mvp.UpdateJobStore(tx.roots)
        job = store.read_status(job_id)
        plan = store.read_plan(job_id)
        if (plan.get("source_release_id") != tx.plan["source_release_id"]
                or plan.get("source_manifest_sha256") != tx.plan["source_manifest_sha256"]
                or plan.get("target_release_id") != tx.plan["target_release_id"]
                or plan.get("target_manifest_sha256") != tx.plan["target_manifest_sha256"]
                or job.get("actor_user_id") != plan.get("actor_user_id")
                or plan.get("database_update", {}).get("mode") != tx.plan.get("database_update_mode", "same-schema-no-migration")):
            _fail()
        if job["state"] == "SUCCEEDED":
            tx.published_tools()
            pointer = read_current_release_result_from_state_root(tx.roots.STATE_ROOT)
            if pointer.release.manifest_sha256 != tx.plan["target_manifest_sha256"]:
                _fail()
            tx.state("AWAITING_REGISTRATION", job_id=job_id)
            return tx.public("AWAITING_REGISTRATION")
        lock = store.lock_path
        if files._exists(lock):
            marker = lifecycle._marker(lock)
            payload, _ = _read(lock)
            if marker == tx.plan["system_fence"] and state["state"] in {"SOURCE_RESTORED", "READY"}:
                _transfer_lock(tx.roots, marker, job_id)
                marker = lifecycle._marker(lock)
            elif (marker["identity"] != tx.plan["system_fence"]["identity"] or payload.get("job_id") != job_id
                  or payload.get("schema_version") != mvp.LOCK_SCHEMA):
                if (not files._exists(tx.directory / "recovery-fence.json")
                        or marker != lifecycle._marker(tx.directory / "recovery-fence.json")
                        or payload.get("job_id") != job_id or payload.get("schema_version") != mvp.LOCK_SCHEMA):
                    _fail()
        else:
            # Exception unwind can release the MVP handle before its terminal
            # status is written. The separate active marker and kernel runner
            # lease still prove this exact offline operation; never use age/PID.
            if job["state"] not in {"READY", "UPDATING", "MIGRATING", "RESTARTING", "VERIFYING", "ROLLING_BACK", "FAILED", "ROLLED_BACK", "RECOVERY_REQUIRED"}:
                _fail()
            recovery = tx.directory / "recovery-fence.json"
            if files._exists(recovery):
                payload, _ = _read(recovery)
                if set(payload) != {"schema_version", "job_id", "created_at"} or payload.get("schema_version") != mvp.LOCK_SCHEMA or payload.get("job_id") != job_id:
                    _fail()
            else:
                files._new_json(recovery, {"schema_version": mvp.LOCK_SCHEMA,
                    "job_id": job_id, "created_at": mvp.utc_now()})
            os.link(files._io(tx.directory / "recovery-fence.json"), files._io(lock))
            marker = lifecycle._marker(lock)
        tx.state("ROLLING_BACK", job_id=job_id)
        pointer = read_current_release_result_from_state_root(tx.roots.STATE_ROOT)
        target = tx.roots.RELEASE_ROOT / tx.plan["target_release_id"]
        if pointer.release.release_id == tx.plan["target_release_id"]:
            manifest = read_release_manifest_v2(target / "release-manifest.json")
            if manifest.raw_sha256 != pointer.release.manifest_sha256 or manifest.raw_sha256 != tx.plan["target_manifest_sha256"]:
                _fail()
            verify_materialized_release(target, inventory_path=target / "release-payload-inventory.json")
            code, details = mvp._run_launcher(target, "stop")
            if code != 0 or not details:
                _fail("INSTALL_UPGRADE_TARGET_STOP_UNCONFIRMED")
        elif pointer.release.manifest_sha256 != tx.plan["source_manifest_sha256"]:
            _fail()
        lifecycle._runtime_quiescent(tx.roots)
        if lifecycle._database_contract(tx.roots) != tx.plan["database_contract"]:
            if plan["database_update"]["mode"] != "versioned-forward-migration":
                _fail("INSTALL_UPGRADE_DATABASE_CHANGED")
            result, backup = mvp.verified_job_database_backup(tx.roots, job_id)
            restore_database_backup(tx.roots.DATA_ROOT / "enterprise.db", backup.manifest_path,
                expected_current_database_sha256=result["post_migration_database_sha256"],
                expected_backup_manifest_sha256=backup.manifest_sha256)
            _checkpoint("database_restored")
            if lifecycle._database_contract(tx.roots) != tx.plan["database_contract"]:
                _fail("INSTALL_UPGRADE_DATABASE_CHANGED")
        tx.database_identity(remember=True)
        source = read_release_manifest_v2(tx.roots.APP_ROOT / "release-manifest.json")
        if source.raw_sha256 != tx.plan["source_manifest_sha256"]:
            _fail()
        verify_materialized_release(tx.roots.APP_ROOT, inventory_path=tx.roots.APP_ROOT / "release-payload-inventory.json")
        pointer = read_current_release_result_from_state_root(tx.roots.STATE_ROOT)
        if pointer.release.release_id == tx.plan["target_release_id"]:
            mvp.restore_source_pointer(tx.roots, source, tx.plan["target_release_id"],
                expected_current_raw_sha256=pointer.raw_sha256)
        elif pointer.release.manifest_sha256 != tx.plan["source_manifest_sha256"]:
            _fail()
        tx.restore()
        tx.refresh(source.release_id)
        store.write_status(job_id, "ROLLED_BACK", actor_user_id=job["actor_user_id"], result_code="SYSTEM_UPDATE_ROLLED_BACK",
            source_release_id=source.release_id, target_release_id=tx.plan["target_release_id"])
        release_fence(lock, marker)
        tx.state("ROLLED_BACK", job_id=job_id)
        tx.release_active()
        return tx.public("ROLLED_BACK")


def finish_upgrade(*, install_root, release_dir, local_app_data_base, verify_registration, verified_assets=None):
    """Finalize only after the target Setup/uninstaller registration is proven."""
    assets = _upgrade_assets(release_dir, verified_assets)
    tx, state = _load(install_root, local_app_data_base, assets)
    with files._lease(tx.directory / "runner.lock", tx.plan["lease"]):
        if state["state"] not in {"AWAITING_REGISTRATION", "COMPLETE"} or "job_id" not in state:
            _fail()
        job = mvp.UpdateJobStore(tx.roots).read_status(state["job_id"])
        pointer = read_current_release_result_from_state_root(tx.roots.STATE_ROOT)
        if job["state"] != "SUCCEEDED" or pointer.release.manifest_sha256 != tx.plan["target_manifest_sha256"]:
            _fail()
        tx.published_tools()
        target = tx.roots.RELEASE_ROOT / tx.plan["target_release_id"]
        verify_materialized_release(target, inventory_path=target / "release-payload-inventory.json")
        _support(tx.roots.INSTALL_ROOT, tx.plan["installation_id"])
        verify_registration(tx.roots.INSTALL_ROOT, tx.plan["installation_id"])
        support = files._file(tx.roots.INSTALL_ROOT / SLOTS["support"])
        if support["identity"] != tx.plan["slots"]["support"]["candidate"]["identity"]:
            _fail("INSTALL_UPGRADE_SUPPORT_CHANGED")
        registration_path = tx.directory / "registration.json"
        registration = {"schema_version": "enterprise-offline-registration-v1", "operation_id": tx.plan["operation_id"], "support": support}
        if files._exists(registration_path):
            if _read(registration_path)[0] != registration:
                _fail()
        else:
            files._new_json(registration_path, registration)
        current_slots = tx.slots()
        if any(current != tx.plan["slots"][key]["candidate"] for key, (current, _old, _candidate) in current_slots.items() if key != "support"):
            _fail()
        tx.state("COMPLETE", job_id=state["job_id"])
        tx.release_active()
        return tx.public("COMPLETE")
