"""Minimal fail-closed online update orchestration for one portable Release hop.

The module deliberately builds on the existing Manifest v2, PathRoots and
Runtime lifecycle contracts.  It is not a generic package manager and it
never accepts an operator supplied command, URL, install root or executable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from enterprise.migrations.versioned import (
    MIGRATION_ID_RE,
    SHA256_RE,
    STATE_MISSING,
    STATE_READY,
    DataMigrationError,
    MigrationResult,
    MigrationStep,
    apply_legacy_versioned_migrations,
    apply_versioned_migrations,
    finalize_release_database_validation,
    inspect_schema_metadata,
    schema_objects,
    migration_registry_sha256,
    plan_migrations,
    preview_legacy_schema_enrollment,
    schema_snapshot_sha256,
    validate_registry,
    verify_database_backup,
)
from enterprise.migrations.sqlite_existing import open_existing_sqlite
from enterprise.migrations.media_cas_v6 import release_registry
from enterprise.paths import PathRoots, validate_release_component
from enterprise.path_safety import PathSafetyError, assert_no_reparse_ancestors, assert_path_within_root
from enterprise.release.current_release import (
    SCHEMA_VERSION as CURRENT_RELEASE_SCHEMA,
    CurrentRelease,
    CurrentReleaseError,
    atomic_write_current_release,
    read_current_release_result_from_state_root,
)
from enterprise.release.release_manifest_v2 import (
    INVENTORY_MAX_BYTES,
    MANIFEST_MAX_BYTES,
    ReleaseManifestV2,
    ReleaseManifestV2Error,
    materialize_release_fixture,
    read_release_manifest_v2,
    sha256_file,
    verify_materialized_release,
    verify_release_manifest_v2,
)
from enterprise.runtime.logging import redact_value, utc_now
from enterprise.runtime.error_contract import public_lifecycle_code, public_lifecycle_details
from enterprise.ops.update.versions import compare_versions
from enterprise.ops.update.updater import prepared_updater_binding, sealed_updater_binding


RELEASE_MIGRATIONS = release_registry()
JOB_SCHEMA = "enterprise-update-mvp-job-v1"
PLAN_SCHEMA = "enterprise-update-mvp-plan-v1"
EVENT_SCHEMA = "enterprise-update-mvp-event-v1"
LOCK_SCHEMA = "enterprise-update-mvp-lock-v1"
DATABASE_RESULT_SCHEMA = "enterprise-update-database-result-v1"
RECOVERY_CLEARANCE_SCHEMA = "enterprise-update-recovery-clearance-v1"
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
CLEARANCE_FILE_RE = re.compile(r"^recovery-clearance-[0-9a-f]{32}\.json$")
STATES = frozenset(
    {
        "PREPARING",
        "READY",
        "UPDATING",
        "MIGRATING",
        "RESTARTING",
        "VERIFYING",
        "SUCCEEDED",
        "ROLLING_BACK",
        "ROLLED_BACK",
        "FAILED",
        "RECOVERY_REQUIRED",
        "RECOVERY_CLEARED",
    }
)
TERMINAL_STATES = frozenset({"SUCCEEDED", "ROLLED_BACK", "FAILED", "RECOVERY_REQUIRED", "RECOVERY_CLEARED"})
MAX_STATUS_BYTES = 64 * 1024
MAX_PLAN_BYTES = 128 * 1024
MAX_EVENT_BYTES = 64 * 1024
MAX_DATABASE_RESULT_BYTES = 64 * 1024
MAX_RECOVERY_CLEARANCE_BYTES = 64 * 1024
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024


class UpdateMvpError(RuntimeError):
    def __init__(self, code: str, *, status_code: int = 400) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(code)


def _canonical(payload: object) -> bytes:
    return (json.dumps(redact_value(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _bounded_json(path: Path, maximum: int, *, missing: str, invalid: str) -> dict[str, Any]:
    data = bytearray()
    try:
        with path.open("rb") as handle:
            while len(data) < maximum + 1:
                chunk = handle.read(min(64 * 1024, maximum + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
    except FileNotFoundError as exc:
        raise UpdateMvpError(missing, status_code=404) from exc
    except OSError as exc:
        raise UpdateMvpError(invalid) from exc
    if not data or len(data) > maximum or data.startswith(b"\xef\xbb\xbf"):
        raise UpdateMvpError(invalid)
    try:
        payload = json.loads(bytes(data).decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise UpdateMvpError(invalid) from exc
    if type(payload) is not dict:
        raise UpdateMvpError(invalid)
    return payload


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    encoded = _canonical(payload)
    temporary = path.with_name(f".{path.name}-{uuid.uuid4().hex}.tmp")
    published = False
    try:
        with temporary.open("xb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        published = True
    except OSError as exc:
        raise UpdateMvpError("SYSTEM_UPDATE_STATE_WRITE_FAILED", status_code=500) from exc
    finally:
        if not published:
            try:
                temporary.unlink()
            except OSError:
                pass  # Best-effort cleanup must not mask the publication error.


def _copy_bounded(source: Path, destination: Path, maximum: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    received = 0
    with source.open("rb") as reader, destination.open("xb") as writer:
        while True:
            chunk = reader.read(1024 * 1024)
            if not chunk:
                break
            received += len(chunk)
            if received > maximum:
                raise UpdateMvpError("SYSTEM_UPDATE_ARTIFACT_SIZE_INVALID")
            digest.update(chunk)
            writer.write(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    return digest.hexdigest(), received


def _remove_owned_tree(path: Path, identity: tuple[int, int] | None) -> None:
    if identity is None:
        return
    try:
        current = path.stat(follow_symlinks=False)
    except OSError:
        return
    if path.is_symlink() or (current.st_dev, current.st_ino) != identity:
        return
    shutil.rmtree(path, ignore_errors=True)


class UpdateJobStore:
    """Durable, bounded, non-secret job records under the existing STAGING_ROOT."""

    def __init__(self, roots: PathRoots) -> None:
        self.roots = roots
        self.root = roots.STAGING_ROOT / "update-mvp"
        self.jobs_root = self.root / "jobs"
        self.lock_path = roots.STATE_ROOT / "system-update-active.lock"

    def initialize(self) -> None:
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.roots.STATE_ROOT.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def validate_job_id(job_id: object) -> str:
        if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
            raise UpdateMvpError("SYSTEM_UPDATE_JOB_ID_INVALID")
        return job_id

    def job_root(self, job_id: str) -> Path:
        return self.jobs_root / self.validate_job_id(job_id)

    def create(self, actor_user_id: str) -> tuple[str, Path]:
        self.initialize()
        job_id = uuid.uuid4().hex
        root = self.job_root(job_id)
        try:
            root.mkdir(exist_ok=False)
        except FileExistsError as exc:
            raise UpdateMvpError("SYSTEM_UPDATE_JOB_COLLISION", status_code=409) from exc
        now = utc_now()
        self.write_status(job_id, "PREPARING", actor_user_id=actor_user_id, result_code="SYSTEM_UPDATE_PREPARING", created_at=now)
        self.append_event(job_id, "PREPARING", "SYSTEM_UPDATE_PREPARING")
        return job_id, root

    def write_plan(self, job_id: str, payload: dict[str, Any]) -> str:
        path = self.job_root(job_id) / "plan.json"
        encoded = _canonical({"schema_version": PLAN_SCHEMA, **payload})
        if len(encoded) > MAX_PLAN_BYTES:
            raise UpdateMvpError("SYSTEM_UPDATE_PLAN_INVALID")
        try:
            with path.open("xb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError as exc:
            raise UpdateMvpError("SYSTEM_UPDATE_PLAN_ALREADY_EXISTS", status_code=409) from exc
        except OSError as exc:
            raise UpdateMvpError("SYSTEM_UPDATE_PLAN_WRITE_FAILED", status_code=500) from exc
        return hashlib.sha256(encoded).hexdigest()

    def read_plan(self, job_id: str) -> dict[str, Any]:
        plan = _bounded_json(self.job_root(job_id) / "plan.json", MAX_PLAN_BYTES, missing="SYSTEM_UPDATE_PLAN_MISSING", invalid="SYSTEM_UPDATE_PLAN_INVALID")
        if plan.get("schema_version") != PLAN_SCHEMA or plan.get("job_id") != job_id:
            raise UpdateMvpError("SYSTEM_UPDATE_PLAN_INVALID")
        return plan

    def write_database_result(self, job_id: str, payload: dict[str, Any]) -> str:
        path = self.job_root(job_id) / "database-result.json"
        encoded = _canonical({"schema_version": DATABASE_RESULT_SCHEMA, "job_id": job_id, **payload})
        if len(encoded) > MAX_DATABASE_RESULT_BYTES:
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_RESULT_INVALID")
        try:
            with path.open("xb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError as exc:
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_RESULT_ALREADY_EXISTS", status_code=409) from exc
        except OSError as exc:
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_RESULT_WRITE_FAILED", status_code=500) from exc
        return hashlib.sha256(encoded).hexdigest()

    def read_database_result(self, job_id: str) -> dict[str, Any]:
        payload = _bounded_json(
            self.job_root(job_id) / "database-result.json",
            MAX_DATABASE_RESULT_BYTES,
            missing="SYSTEM_UPDATE_DATABASE_RESULT_MISSING",
            invalid="SYSTEM_UPDATE_DATABASE_RESULT_INVALID",
        )
        if payload.get("schema_version") != DATABASE_RESULT_SCHEMA or payload.get("job_id") != job_id:
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_RESULT_INVALID")
        return payload

    def write_status(self, job_id: str, state: str, *, actor_user_id: str, result_code: str, created_at: str | None = None, **fields: Any) -> dict[str, Any]:
        if state not in STATES or not isinstance(result_code, str) or not result_code:
            raise UpdateMvpError("SYSTEM_UPDATE_STATE_INVALID")
        path = self.job_root(job_id) / "status.json"
        existing: dict[str, Any] = {}
        try:
            existing = _bounded_json(path, MAX_STATUS_BYTES, missing="SYSTEM_UPDATE_JOB_NOT_FOUND", invalid="SYSTEM_UPDATE_STATE_INVALID")
        except UpdateMvpError as exc:
            if exc.code != "SYSTEM_UPDATE_JOB_NOT_FOUND":
                raise
        payload = {
            "schema_version": JOB_SCHEMA,
            "job_id": job_id,
            "actor_user_id": actor_user_id,
            "state": state,
            "created_at": created_at or existing.get("created_at") or utc_now(),
            "updated_at": utc_now(),
            "result_code": result_code,
            **{key: existing[key] for key in (
                "runtime_phases", "failure_code", "handoff_committed", "plan_sha256", "updater_execution"
            ) if key in existing},
            **fields,
        }
        _atomic_json(path, payload)
        return payload

    def read_status(self, job_id: str) -> dict[str, Any]:
        payload = _bounded_json(self.job_root(job_id) / "status.json", MAX_STATUS_BYTES, missing="SYSTEM_UPDATE_JOB_NOT_FOUND", invalid="SYSTEM_UPDATE_STATE_INVALID")
        if payload.get("schema_version") != JOB_SCHEMA or payload.get("job_id") != job_id or payload.get("state") not in STATES:
            raise UpdateMvpError("SYSTEM_UPDATE_STATE_INVALID")
        return payload

    def failed_target_start(self, release_id: str, manifest_sha256: str) -> tuple[str, str] | None:
        """Identify the failed start recorded by the active rollback job."""
        try:
            assert_no_reparse_ancestors(self.lock_path)
            fence = _bounded_json(self.lock_path, 16 * 1024, missing="SYSTEM_UPDATE_LOCK_MISSING", invalid="SYSTEM_UPDATE_LOCK_INVALID")
            if fence.get("schema_version") != LOCK_SCHEMA:
                return None
            job_id = self.validate_job_id(fence.get("job_id"))
            assert_no_reparse_ancestors(self.job_root(job_id) / "status.json")
            assert_no_reparse_ancestors(self.job_root(job_id) / "plan.json")
            status, plan = self.read_status(job_id), self.read_plan(job_id)
        except (OSError, PathSafetyError, UpdateMvpError):
            return None
        if (
            status["state"] not in {"ROLLING_BACK", "RECOVERY_REQUIRED"}
            or status.get("target_release_id") != release_id
            or plan.get("target_release_id") != release_id
            or plan.get("target_manifest_sha256") != manifest_sha256
            or status.get("actor_user_id") != plan.get("actor_user_id")
        ):
            return None
        phases = status.get("runtime_phases")
        attempt = phases.get("target_start") if isinstance(phases, dict) else None
        if not isinstance(attempt, dict) or attempt.get("command") != "start" or attempt.get("release_id") != release_id:
            return None
        instance_id = attempt.get("startup_instance_id")
        if (
            type(attempt.get("launcher_exit_code")) is int and attempt["launcher_exit_code"] != 0
            and isinstance(instance_id, str) and JOB_ID_RE.fullmatch(instance_id)
        ):
            return job_id, instance_id
        return None

    def active_handoff_reservation(self, job_id: str, source_release_id: str) -> tuple[int, int]:
        """Read the API reservation without adopting, creating or unlocking it.

        A late worker readiness result must not authorize stopping a source
        after the API recorded a terminal/recovery state or lost this lock.
        """
        plan, status = self.read_plan(job_id), self.read_status(job_id)
        sealed_updater_binding(plan, status)
        if (status.get("state") != "UPDATING"
                or status.get("actor_user_id") != plan.get("actor_user_id")
                or plan.get("source_release_id") != source_release_id
                or status.get("source_release_id") != source_release_id):
            raise UpdateMvpError("SYSTEM_UPDATE_JOB_NOT_EXECUTABLE", status_code=409)
        assert_no_reparse_ancestors(self.lock_path)
        with self.lock_path.open("rb") as handle:
            raw = handle.read(16 * 1024 + 1)
            if len(raw) > 16 * 1024:
                raise UpdateMvpError("SYSTEM_UPDATE_LOCK_INVALID", status_code=409)
            try:
                payload = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise UpdateMvpError("SYSTEM_UPDATE_LOCK_INVALID", status_code=409) from exc
            owned = os.fstat(handle.fileno())
            current = os.stat(self.lock_path, follow_symlinks=False)
            identity = (owned.st_dev, owned.st_ino)
            if (type(payload) is not dict or payload.get("schema_version") != LOCK_SCHEMA
                    or payload.get("job_id") != job_id
                    or identity != (current.st_dev, current.st_ino)):
                raise UpdateMvpError("SYSTEM_UPDATE_LOCK_INVALID", status_code=409)
        return identity

    def commit_handoff(self, job_id: str, source_release_id: str, reservation: tuple[int, int]) -> None:
        """Persist acceptance inside the caller's cross-process handoff gate."""
        if self.active_handoff_reservation(job_id, source_release_id) != reservation:
            raise UpdateMvpError("SYSTEM_UPDATE_LOCK_INVALID", status_code=409)
        status = self.read_status(job_id)
        fields = {key: value for key, value in status.items() if key not in {
            "schema_version", "job_id", "state", "actor_user_id", "result_code", "created_at", "updated_at",
            "handoff_committed"}}
        self.write_status(job_id, "UPDATING", actor_user_id=status["actor_user_id"],
                          result_code=status["result_code"], created_at=status["created_at"],
                          handoff_committed=True, **fields)

    def append_event(self, job_id: str, state: str, code: str, **fields: Any) -> None:
        if state not in STATES:
            raise UpdateMvpError("SYSTEM_UPDATE_STATE_INVALID")
        event = _canonical({"schema_version": EVENT_SCHEMA, "job_id": job_id, "ts": utc_now(), "state": state, "code": code, **fields})
        if len(event) > MAX_EVENT_BYTES:
            raise UpdateMvpError("SYSTEM_UPDATE_EVENT_INVALID")
        try:
            with (self.job_root(job_id) / "events.jsonl").open("ab") as handle:
                handle.write(event)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise UpdateMvpError("SYSTEM_UPDATE_EVENT_WRITE_FAILED", status_code=500) from exc

    def record_runtime_phase(self, job_id: str, phase: str, release_id: str,
                             command: str, exit_code: int, payload: object) -> None:
        """Persist a bounded, attributed result without retaining launcher output."""
        commands = {"target_start": "start", "target_health": "health", "target_stop": "stop",
                    "source_start": "start", "source_health": "health"}
        if not isinstance(phase, str) or commands.get(phase) != command:
            raise UpdateMvpError("SYSTEM_UPDATE_RUNTIME_PHASE_INVALID")
        document = payload if type(payload) is dict else {}
        result = {
            "release_id": validate_release_component(release_id),
            "command": command,
            "launcher_exit_code": exit_code if type(exit_code) is int and -(2**31) <= exit_code <= 2**32 - 1 else 2,
            "code": public_lifecycle_code(document.get("code"), fallback=(
                "SYSTEM_UPDATE_RUNTIME_PHASE_OK" if exit_code == 0 else "SYSTEM_UPDATE_FORMAL_ENTRY_FAILED")),
            **public_lifecycle_details(document),
        }
        status = self.read_status(job_id)
        self.append_event(job_id, status["state"], "SYSTEM_UPDATE_RUNTIME_PHASE_RESULT", phase=phase,
                          result_code=result["code"], **{key: value for key, value in result.items() if key != "code"})
        phases = {**status.get("runtime_phases", {}), phase: {"recorded_at": utc_now(), **result}}
        fields = {key: value for key, value in status.items() if key not in {
            "schema_version", "job_id", "state", "actor_user_id", "result_code", "created_at", "updated_at", "runtime_phases"}}
        self.write_status(job_id, status["state"], actor_user_id=status["actor_user_id"],
                          result_code=status["result_code"], created_at=status["created_at"],
                          runtime_phases=phases, **fields)

    def pending_recovery_jobs(self, *, initialize: bool = True) -> list[str]:
        """Return unresolved jobs, rejecting unverifiable historical job state."""
        if initialize:
            self.initialize()
        else:
            # Installation inspection/entry repair must not create staging
            # directories or follow an unverified path merely to check state.
            try:
                assert_no_reparse_ancestors(self.jobs_root, allow_missing=True)
                if not self.jobs_root.exists():
                    return []
                if not self.jobs_root.is_dir():
                    raise OSError()
            except (OSError, PathSafetyError) as exc:
                raise UpdateMvpError("SYSTEM_UPDATE_RECOVERY_STATE_UNVERIFIED", status_code=409) from exc
        pending: list[str] = []
        try:
            for root in self.jobs_root.iterdir():
                if not JOB_ID_RE.fullmatch(root.name):
                    continue
                assert_no_reparse_ancestors(root)
                if not root.is_dir():
                    raise UpdateMvpError("SYSTEM_UPDATE_RECOVERY_STATE_UNVERIFIED", status_code=409)
                try:
                    status = self.read_status(root.name)
                except UpdateMvpError as exc:
                    raise UpdateMvpError("SYSTEM_UPDATE_RECOVERY_STATE_UNVERIFIED", status_code=409) from exc
                if status["state"] == "RECOVERY_REQUIRED":
                    pending.append(root.name)
                elif status["state"] == "RECOVERY_CLEARED":
                    name = status.get("recovery_clearance_file")
                    digest = status.get("recovery_clearance_sha256")
                    if not isinstance(name, str) or not CLEARANCE_FILE_RE.fullmatch(name) or not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                        raise UpdateMvpError("SYSTEM_UPDATE_RECOVERY_STATE_UNVERIFIED", status_code=409)
                    clearance_path = root / name
                    assert_no_reparse_ancestors(clearance_path)
                    try:
                        clearance = _bounded_json(
                            clearance_path, MAX_RECOVERY_CLEARANCE_BYTES,
                            missing="SYSTEM_UPDATE_RECOVERY_STATE_UNVERIFIED",
                            invalid="SYSTEM_UPDATE_RECOVERY_STATE_UNVERIFIED",
                        )
                    except UpdateMvpError as exc:
                        raise UpdateMvpError("SYSTEM_UPDATE_RECOVERY_STATE_UNVERIFIED", status_code=409) from exc
                    if (
                        hashlib.sha256(_canonical(clearance)).hexdigest() != digest
                        or clearance.get("schema_version") != RECOVERY_CLEARANCE_SCHEMA
                        or clearance.get("job_id") != root.name
                        or clearance.get("actor_user_id") != status.get("actor_user_id")
                        or not isinstance(clearance.get("assessment"), dict)
                        or clearance["assessment"].get("current_release_id") != status.get("current_release_id")
                        or clearance["assessment"].get("assessment_sha256") != hashlib.sha256(
                            _canonical({key: value for key, value in clearance["assessment"].items() if key != "assessment_sha256"})
                        ).hexdigest()
                    ):
                        raise UpdateMvpError("SYSTEM_UPDATE_RECOVERY_STATE_UNVERIFIED", status_code=409)
        except (OSError, PathSafetyError) as exc:
            raise UpdateMvpError("SYSTEM_UPDATE_RECOVERY_STATE_UNVERIFIED", status_code=409) from exc
        return sorted(pending)

    def assert_no_unresolved_recovery(self) -> None:
        """A terminal recovery warning outlives the active-job lock."""
        if self.pending_recovery_jobs():
            raise UpdateMvpError("SYSTEM_UPDATE_RECOVERY_REQUIRED", status_code=409)

    def reserve_execution(self, job_id: str) -> None:
        """Create the sole API-side reservation; an existing lock always wins.

        The one-shot worker may later adopt this exact reservation through
        ``acquire_execution_lock``. API callers must not be allowed to adopt
        it, otherwise concurrent confirmations for one job could both enqueue
        a handoff.
        """
        self.initialize()
        self.assert_no_unresolved_recovery()
        try:
            handle = self.lock_path.open("x+b")
        except FileExistsError as exc:
            raise UpdateMvpError("SYSTEM_UPDATE_ALREADY_ACTIVE", status_code=409) from exc
        try:
            data = _canonical(
                {
                    "schema_version": LOCK_SCHEMA,
                    "job_id": self.validate_job_id(job_id),
                    "created_at": utc_now(),
                }
            )
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        except Exception:
            handle.close()
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass
            raise
        finally:
            if not handle.closed:
                handle.close()

    def acquire_execution_lock(self, job_id: str):
        self.initialize()
        try:
            handle = self.lock_path.open("x+b")
        except FileExistsError as exc:
            payload = _bounded_json(self.lock_path, 16 * 1024, missing="SYSTEM_UPDATE_LOCK_MISSING", invalid="SYSTEM_UPDATE_LOCK_INVALID")
            if payload.get("schema_version") != LOCK_SCHEMA or payload.get("job_id") != job_id:
                raise UpdateMvpError("SYSTEM_UPDATE_ALREADY_ACTIVE", status_code=409) from exc
            try:
                handle = self.lock_path.open("r+b")
                if (os.fstat(handle.fileno()).st_dev, os.fstat(handle.fileno()).st_ino) != (
                    os.stat(self.lock_path, follow_symlinks=False).st_dev,
                    os.stat(self.lock_path, follow_symlinks=False).st_ino,
                ):
                    handle.close()
                    raise UpdateMvpError("SYSTEM_UPDATE_LOCK_INVALID", status_code=409)
                return handle
            except OSError as open_exc:
                raise UpdateMvpError("SYSTEM_UPDATE_LOCK_INVALID", status_code=409) from open_exc
        try:
            data = _canonical({"schema_version": LOCK_SCHEMA, "job_id": job_id, "created_at": utc_now()})
            handle.write(data); handle.flush(); os.fsync(handle.fileno())
            return handle
        except Exception:
            handle.close()
            try: self.lock_path.unlink()
            except FileNotFoundError: pass
            raise

    def release_execution_lock(self, handle: Any, job_id: str) -> None:
        identity = None
        try:
            stat_result = os.fstat(handle.fileno())
            identity = (stat_result.st_dev, stat_result.st_ino)
            handle.close()
        finally:
            try:
                payload = _bounded_json(self.lock_path, 16 * 1024, missing="SYSTEM_UPDATE_LOCK_MISSING", invalid="SYSTEM_UPDATE_LOCK_INVALID")
                current = os.stat(self.lock_path, follow_symlinks=False)
                if payload.get("job_id") == job_id and identity == (current.st_dev, current.st_ino):
                    self.lock_path.unlink()
            except (UpdateMvpError, OSError):
                pass


def _database_contract_mode(source: ReleaseManifestV2, target: ReleaseManifestV2) -> str | None:
    left = source.section("database_contract")
    right = target.section("database_contract")
    common = bool(
        right.get("ops3b_activation_eligible") is True
        and left.get("schema_id") == right.get("schema_id")
        and left.get("migration_ids") == right.get("migration_ids")
    )
    if not common:
        return None
    if (
        right.get("migration_compatibility") == "same-schema-no-migration"
        and right.get("rollback_classification") == "code-release-pointer"
    ):
        return "same-schema-no-migration"
    if (
        right.get("migration_compatibility") == "versioned-forward-migration"
        and right.get("rollback_classification") == "database-backup-restore"
    ):
        # An activation package can also maintain an already activated source.
        # The existing same-schema planner still verifies the live database and
        # both complete registry/evidence documents before authorizing execution.
        if left.get("schema_snapshot_sha256") == right.get("schema_snapshot_sha256"):
            return "same-schema-no-migration"
        return "versioned-forward-migration"
    return None


def _database_contract_compatible(source: ReleaseManifestV2, target: ReleaseManifestV2) -> bool:
    return _database_contract_mode(source, target) is not None


def _database_evidence(app_root: Path, manifest: ReleaseManifestV2) -> dict[str, Any]:
    relative = str(manifest.section("database_contract")["schema_snapshot_path"])
    path = Path(app_root) / Path(*relative.split("/"))
    try:
        assert_path_within_root(path, Path(app_root))
    except PathSafetyError as exc:
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_EVIDENCE_INVALID") from exc
    payload = _bounded_json(
        path,
        MAX_PLAN_BYTES,
        missing="SYSTEM_UPDATE_DATABASE_EVIDENCE_MISSING",
        invalid="SYSTEM_UPDATE_DATABASE_EVIDENCE_INVALID",
    )
    required = {
        "schema_version",
        "schema_objects_sha256",
        "migration_registry_sha256",
        "versioned_migration_ids",
    }
    if not required.intersection(payload):
        objects = payload.get("objects")
        if (
            set(payload) != {"schema_id", "migration_ids", "objects"}
            or payload.get("schema_id") != manifest.section("database_contract").get("schema_id")
            or payload.get("migration_ids") != manifest.section("database_contract").get("migration_ids")
            or type(objects) is not list
            or any(
                type(item) is not dict
                or set(item) != {"name", "sql", "table", "type"}
                or any(not isinstance(value, str) for value in item.values())
                for item in objects
            )
        ):
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_EVIDENCE_INVALID")
        return payload
    versioned_ids = payload.get("versioned_migration_ids")
    if (
        not required.issubset(payload)
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] < 1
        or not SHA256_RE.fullmatch(str(payload.get("schema_objects_sha256")))
        or not SHA256_RE.fullmatch(str(payload.get("migration_registry_sha256")))
        or type(versioned_ids) is not list
        or len(versioned_ids) > 128
        or len(versioned_ids) != len(set(versioned_ids))
        or any(not isinstance(item, str) or not MIGRATION_ID_RE.fullmatch(item) for item in versioned_ids)
    ):
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_EVIDENCE_INVALID")
    return payload


def _database_update_plan(
    *,
    source_root: Path,
    target_root: Path,
    source_manifest: ReleaseManifestV2,
    target_manifest: ReleaseManifestV2,
    database_path: Path,
    registry: tuple[MigrationStep, ...],
    operation_id: str,
    database_inspector: Callable[[Path], dict[str, Any]] | None = None,
    allow_direct_registry_prefix: bool = False,
) -> dict[str, Any]:
    inspect_database = database_inspector or inspect_schema_metadata
    mode = _database_contract_mode(source_manifest, target_manifest)
    if mode not in {"same-schema-no-migration", "versioned-forward-migration"}:
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_CONTRACT_UNSUPPORTED")

    steps = validate_registry(registry)
    source_evidence = _database_evidence(source_root, source_manifest)
    target_evidence = _database_evidence(target_root, target_manifest)
    # A newer controller must still maintain an older published registry. Only
    # exact known prefixes are usable; a forward migration still requires both
    # releases to declare the same pre-staged registry below.
    target_ids = target_evidence.get("versioned_migration_ids")
    if type(target_ids) is list:
        prefix = steps[:len(target_ids)]
        if ([step.migration_id for step in prefix] == target_ids
                and migration_registry_sha256(prefix) == target_evidence.get("migration_registry_sha256")):
            steps = prefix
    if "schema_version" not in source_evidence:
        try:
            with open_existing_sqlite(database_path, mode="ro", error_type=sqlite3.OperationalError) as conn:
                if (
                    schema_objects(conn) != source_evidence["objects"]
                    or conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                    or conn.execute("PRAGMA foreign_key_check").fetchone() is not None
                ):
                    raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_SOURCE_IDENTITY_MISMATCH")
                legacy_schema_sha = schema_snapshot_sha256(conn)
        except sqlite3.Error as exc:
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_SOURCE_IDENTITY_MISMATCH") from exc
        if inspect_database(database_path).get("current_state") != STATE_MISSING:
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_SOURCE_IDENTITY_MISMATCH")
        if mode == "same-schema-no-migration":
            if (
                "schema_version" in target_evidence
                or source_evidence != target_evidence
                or source_manifest.section("database_contract").get("schema_snapshot_sha256")
                != target_manifest.section("database_contract").get("schema_snapshot_sha256")
            ):
                raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_CONTRACT_UNSUPPORTED")
            return {"mode": mode, "source_schema_format": "legacy-exact"}
        if (
            target_evidence.get("legacy_source_schema_sha256") != legacy_schema_sha
            or not SHA256_RE.fullmatch(str(target_evidence.get("legacy_enrolled_schema_sha256")))
        ):
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_CONTRACT_UNSUPPORTED")
        registry_sha = migration_registry_sha256(steps)
        registry_ids = [step.migration_id for step in steps]
        target_version = target_evidence.get("schema_version")
        if (
            target_evidence.get("migration_registry_sha256") != registry_sha
            or target_evidence.get("versioned_migration_ids") != registry_ids
            or type(target_version) is not int
            or target_version <= 1
            or target_evidence.get("schema_objects_sha256") == legacy_schema_sha
        ):
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_PLAN_INVALID")
        migration_steps = [step for step in steps if step.from_version < target_version]
        if not migration_steps or migration_steps[-1].to_version != target_version:
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_PLAN_INVALID")
        try:
            enrolled_sha = preview_legacy_schema_enrollment(
                database_path, expected_legacy_schema_sha256=legacy_schema_sha,
            )
        except DataMigrationError as exc:
            raise UpdateMvpError(exc.code) from exc
        if enrolled_sha != target_evidence["legacy_enrolled_schema_sha256"]:
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_SOURCE_IDENTITY_MISMATCH")
        return {
            "mode": mode,
            "source_schema_format": "legacy-exact",
            "operation_id": operation_id,
            "source_schema_version": 0,
            "target_schema_version": target_version,
            "source_schema_sha256": legacy_schema_sha,
            "enrolled_schema_sha256": enrolled_sha,
            "target_schema_sha256": target_evidence["schema_objects_sha256"],
            "migration_registry_sha256": registry_sha,
            "migration_ids": [step.migration_id for step in migration_steps],
        }
    inspection = inspect_database(database_path)
    registry_sha = migration_registry_sha256(steps)
    registry_ids = [step.migration_id for step in steps]
    source_steps = steps
    if mode == "same-schema-no-migration" or allow_direct_registry_prefix:
        source_ids = source_evidence.get("versioned_migration_ids")
        if type(source_ids) is list:
            prefix = steps[:len(source_ids)]
            if [step.migration_id for step in prefix] == source_ids:
                source_steps = prefix
    if (
        inspection.get("current_state") != STATE_READY
        or inspection.get("schema_version") != source_evidence.get("schema_version")
        or inspection.get("schema_sha256") != source_evidence.get("schema_objects_sha256")
        or source_evidence.get("migration_registry_sha256") != migration_registry_sha256(source_steps)
        or source_evidence.get("versioned_migration_ids") != [step.migration_id for step in source_steps]
    ):
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_SOURCE_IDENTITY_MISMATCH")
    if mode == "same-schema-no-migration":
        target_registry_ids = target_evidence["versioned_migration_ids"]
        source_registry_ids = [step.migration_id for step in source_steps]
        if (
            target_evidence["schema_version"] != source_evidence["schema_version"]
            or target_evidence["schema_objects_sha256"] != source_evidence["schema_objects_sha256"]
            or target_registry_ids[: len(source_registry_ids)] != source_registry_ids
        ):
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_CONTRACT_UNSUPPORTED")
        return {
            "mode": mode,
            "registry_staged": target_registry_ids != source_registry_ids,
            "target_migration_registry_sha256": target_evidence["migration_registry_sha256"],
            "target_versioned_migration_ids": target_registry_ids,
        }
    if (
        target_evidence.get("migration_registry_sha256") != registry_sha
        or target_evidence.get("versioned_migration_ids") != registry_ids
    ):
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_PLAN_INVALID")
    target_version = target_evidence.get("schema_version")
    target_schema_sha = target_evidence.get("schema_objects_sha256")
    if (
        type(target_version) is not int
        or target_version <= source_evidence["schema_version"]
        or not SHA256_RE.fullmatch(str(target_schema_sha))
        or target_schema_sha == source_evidence["schema_objects_sha256"]
    ):
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_EVIDENCE_INVALID")
    try:
        migration_plan = plan_migrations(
            database_path,
            target_version=target_version,
            registry=steps,
            database_inspector=database_inspector,
        )
    except DataMigrationError as exc:
        raise UpdateMvpError(exc.code) from exc
    migration_ids = [step.migration_id for step in migration_plan.steps]
    if not migration_ids or migration_plan.registry_sha256 != registry_sha:
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_PLAN_INVALID")
    return {
        "mode": mode,
        "operation_id": operation_id,
        "source_schema_version": migration_plan.current_version,
        "target_schema_version": migration_plan.target_version,
        "source_schema_sha256": migration_plan.source_schema_sha256,
        "target_schema_sha256": target_schema_sha,
        "migration_registry_sha256": migration_plan.registry_sha256,
        "migration_ids": migration_ids,
    }


@dataclass(frozen=True)
class PreparedUpdate:
    job_id: str
    source_release_id: str
    target_release_id: str
    target_manifest_sha256: str
    target_payload_tree_sha256: str
    database_update_mode: str
    updater_execution: dict[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "source_release_id": self.source_release_id,
            "target_release_id": self.target_release_id,
            "target_manifest_sha256": self.target_manifest_sha256,
            "target_payload_tree_sha256": self.target_payload_tree_sha256,
            "database_update_mode": self.database_update_mode,
            **({"updater_execution": self.updater_execution} if self.updater_execution is not None else {}),
        }


def stage_verified_release(roots: PathRoots, *, manifest_path: Path, archive_path: Path, inventory_path: Path):
    """Materialize a future hop/controller without authorizing its database work."""
    verification = verify_release_manifest_v2(manifest_path, archive_path, inventory_path)
    manifest = read_release_manifest_v2(manifest_path)
    target = roots.RELEASE_ROOT / validate_release_component(manifest.release_id)
    partial = roots.RELEASE_ROOT / ("." + uuid.uuid4().hex + ".partial")
    identity = None
    try:
        assert_no_reparse_ancestors(target, allow_missing=True)
        assert_no_reparse_ancestors(partial, allow_missing=True)
        materialize_release_fixture(manifest_path, archive_path, inventory_path, partial)
        token = partial.stat(follow_symlinks=False)
        identity = (token.st_dev, token.st_ino)
        if target.exists():
            existing = verify_materialized_release(target, inventory_path=target / manifest.section("release_payload")["inventory_path"])
            if existing.manifest_sha256 != manifest.raw_sha256 or existing.payload_tree_sha256 != verification.payload_tree_sha256:
                raise UpdateMvpError("SYSTEM_UPDATE_TARGET_RELEASE_COLLISION")
            _remove_owned_tree(partial, identity)
            identity = None
        else:
            os.replace(partial, target)
            identity = None
        return target, verification
    finally:
        if identity is not None:
            _remove_owned_tree(partial, identity)


class UpdateMvpService:
    def __init__(
        self,
        roots: PathRoots,
        *,
        database_path: Path | None = None,
        migration_registry: tuple[MigrationStep, ...] = RELEASE_MIGRATIONS,
        database_inspector: Callable[[Path], dict[str, Any]] | None = None,
    ) -> None:
        self.roots = roots
        self.store = UpdateJobStore(roots)
        self.database_path = Path(database_path) if database_path is not None else roots.DATA_ROOT / "enterprise.db"
        self.migration_registry = validate_registry(migration_registry)
        self.database_inspector = database_inspector

    def prepare_from_artifacts(
        self,
        *,
        actor_user_id: str,
        manifest_path: Path,
        archive_path: Path,
        inventory_path: Path,
        execution_context: dict | None = None,
        allow_direct_registry_prefix: bool = False,
    ) -> PreparedUpdate:
        job_id, job_root = self.store.create(actor_user_id)
        partial: Path | None = None
        partial_identity: tuple[int, int] | None = None
        try:
            manifest_copy = job_root / "ops-release-manifest-v2.json"
            inventory_copy = job_root / "release-payload-inventory.json"
            archive_copy = job_root / "release.zip"
            _copy_bounded(Path(manifest_path), manifest_copy, MANIFEST_MAX_BYTES)
            _copy_bounded(Path(inventory_path), inventory_copy, INVENTORY_MAX_BYTES)
            _copy_bounded(Path(archive_path), archive_copy, MAX_ARCHIVE_BYTES)
            verification = verify_release_manifest_v2(manifest_copy, archive_copy, inventory_copy)
            target_manifest = read_release_manifest_v2(manifest_copy)
            source_pointer = read_current_release_result_from_state_root(self.roots.STATE_ROOT)
            source_manifest = read_release_manifest_v2(self.roots.APP_ROOT / "release-manifest.json")
            if source_manifest.release_id != source_pointer.release.release_id:
                raise UpdateMvpError("SYSTEM_UPDATE_SOURCE_IDENTITY_MISMATCH")
            source_version = str(source_manifest.section("identity")["release_version"])
            target_version = str(target_manifest.section("identity")["release_version"])
            if compare_versions(source_version, target_version) != "newer":
                raise UpdateMvpError("SYSTEM_UPDATE_TARGET_NOT_NEWER")
            target_root = self.roots.RELEASE_ROOT / validate_release_component(target_manifest.release_id)
            try:
                assert_no_reparse_ancestors(target_root, allow_missing=True)
            except PathSafetyError as exc:
                raise UpdateMvpError("SYSTEM_UPDATE_TARGET_PATH_UNSAFE") from exc
            # Publication must be a same-volume rename. Artifacts and job
            # evidence remain in STAGING_ROOT, while the owned partial Release
            # is a hidden sibling of the final target under RELEASE_ROOT.
            # Target identity is already bound in the job. Repeating it here
            # needlessly pushes otherwise supported Windows install roots past
            # the directory-length limit while materializing the same payload.
            partial = self.roots.RELEASE_ROOT / f".{job_id}.partial"
            assert_no_reparse_ancestors(partial, allow_missing=True)
            materialize_release_fixture(manifest_copy, archive_copy, inventory_copy, partial)
            partial_stat = partial.stat(follow_symlinks=False)
            partial_identity = (partial_stat.st_dev, partial_stat.st_ino)
            if target_root.exists():
                verify_materialized_release(
                    target_root,
                    manifest_path=target_root / "release-manifest.json",
                    inventory_path=target_root / str(target_manifest.section("release_payload")["inventory_path"]),
                )
                existing = read_release_manifest_v2(target_root / "release-manifest.json")
                if existing.raw_sha256 != target_manifest.raw_sha256:
                    raise UpdateMvpError("SYSTEM_UPDATE_TARGET_RELEASE_COLLISION", status_code=409)
                _remove_owned_tree(partial, partial_identity)
                partial_identity = None
            else:
                os.replace(partial, target_root)
                partial_identity = None
            database_update = _database_update_plan(
                source_root=self.roots.APP_ROOT,
                target_root=target_root,
                source_manifest=source_manifest,
                target_manifest=target_manifest,
                database_path=self.database_path,
                registry=self.migration_registry,
                operation_id=job_id,
                database_inspector=self.database_inspector,
                allow_direct_registry_prefix=allow_direct_registry_prefix,
            )
            context = execution_context or {}
            controller = context.get("sequence_controller")
            worker_root = target_root if controller is None else self.roots.RELEASE_ROOT / validate_release_component(controller["release_id"])
            updater_execution = prepared_updater_binding(worker_root,
                target_manifest.raw_sha256 if controller is None else controller["manifest_sha256"],
                verification.payload_tree_sha256 if controller is None else controller["payload_tree_sha256"])
            plan = {
                "job_id": job_id,
                "actor_user_id": actor_user_id,
                "source_release_id": source_manifest.release_id,
                "source_pointer_sha256": source_pointer.raw_sha256,
                "source_manifest_sha256": source_manifest.raw_sha256,
                "target_release_id": target_manifest.release_id,
                "target_manifest_sha256": target_manifest.raw_sha256,
                "target_inventory_sha256": verification.inventory_sha256,
                "target_payload_tree_sha256": verification.payload_tree_sha256,
                "database_update": database_update,
                "created_at": utc_now(),
                **({"updater_execution": updater_execution} if updater_execution is not None else {}),
                **context,
            }
            plan_sha = self.store.write_plan(job_id, plan)
            self.store.write_status(
                job_id,
                "READY",
                actor_user_id=actor_user_id,
                result_code="SYSTEM_UPDATE_READY",
                source_release_id=source_manifest.release_id,
                target_release_id=target_manifest.release_id,
                plan_sha256=plan_sha,
                database_update_mode=database_update["mode"],
                **({"updater_execution": updater_execution} if updater_execution is not None else {}),
            )
            self.store.append_event(job_id, "READY", "SYSTEM_UPDATE_READY", source_release_id=source_manifest.release_id, target_release_id=target_manifest.release_id)
            return PreparedUpdate(job_id, source_manifest.release_id, target_manifest.release_id,
                                  target_manifest.raw_sha256, verification.payload_tree_sha256,
                                  database_update["mode"], updater_execution)
        except Exception as exc:
            if partial is not None:
                _remove_owned_tree(partial, partial_identity)
            code = getattr(exc, "code", "SYSTEM_UPDATE_PREPARE_FAILED")
            self.store.write_status(job_id, "FAILED", actor_user_id=actor_user_id, result_code=str(code))
            self.store.append_event(job_id, "FAILED", str(code))
            raise


def _pointer_for(target: ReleaseManifestV2, previous_release_id: str | None) -> CurrentRelease:
    return CurrentRelease(
        schema_version=CURRENT_RELEASE_SCHEMA,
        release_id=target.release_id,
        app_root_relative=f"releases/{target.release_id}",
        manifest_sha256=target.raw_sha256,
        activated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        previous_release_id=previous_release_id,
    )


def _run_launcher(app_root: Path, command: str, *, timeout: int | None = None,
                  rollback_controller: Path | None = None) -> tuple[int, dict[str, Any]]:
    python = app_root / "python" / "python.exe"
    launcher = (rollback_controller or app_root) / "enterprise" / "runtime" / "launcher.py"
    if timeout is None:
        # The inner launcher still enforces readiness and progress. Allow its
        # bounded first-index build to finish before the worker kills it.
        from enterprise.runtime.supervisor import RECEIPT_REBUILD_LIMIT
        timeout = 120 + (RECEIPT_REBUILD_LIMIT if command == "start" else 0)
    if rollback_controller is not None:
        command = "rollback-start"
        timeout = 240
    if not python.is_file() or not launcher.is_file():
        return 2, {"code": "SYSTEM_UPDATE_FORMAL_ENTRY_MISSING"}
    environment = dict(os.environ)
    for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONINSPECT"):
        environment.pop(name, None)
    environment["PYTHONNOUSERSITE"] = "1"; environment["PYTHONDONTWRITEBYTECODE"] = "1"
    from enterprise.runtime.windows import current_job_diagnostics
    worker_details = public_lifecycle_details({"worker_creation_flags": 0,
        **{"worker_" + key: value for key, value in current_job_diagnostics().items()}})
    try:
        completed = subprocess.run(
            [str(python), "-I", "-B", str(launcher), "portable", command],
            cwd=str(app_root), env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
        )
    except OSError as exc:
        return 2, {"code": "SYSTEM_UPDATE_FORMAL_ENTRY_FAILED", **worker_details, **public_lifecycle_details({
            "failure_stage": "launcher_create", "errno": exc.errno, "winerror": getattr(exc, "winerror", None)})}
    except subprocess.TimeoutExpired:
        return 2, {"code": "SYSTEM_UPDATE_FORMAL_ENTRY_FAILED", "failure_stage": "launcher_wait", **worker_details}
    lines = completed.stdout.decode("utf-8", errors="replace").splitlines()
    payload: dict[str, Any] = {}
    for line in reversed(lines):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if type(value) is dict:
            payload = value; break
    if not payload:
        payload = {"code": "SYSTEM_UPDATE_FORMAL_ENTRY_OUTPUT_INVALID", "failure_stage": "launcher_output", **worker_details}
        return 2, payload
    return int(completed.returncode), {**payload, **worker_details}


def _database_result_record(roots: PathRoots, result: MigrationResult) -> dict[str, Any]:
    try:
        manifest_relative = result.backup.manifest_path.relative_to(roots.BACKUP_ROOT).as_posix()
    except ValueError as exc:
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_BACKUP_PATH_INVALID") from exc
    return {
        "operation_id": result.operation_id,
        "source_schema_version": result.source_version,
        "target_schema_version": result.target_version,
        "migration_ids": list(result.migration_ids),
        "source_schema_sha256": result.source_schema_sha256,
        "target_schema_sha256": result.target_schema_sha256,
        "post_migration_database_sha256": result.post_migration_database_sha256,
        "backup_manifest_relative_path": manifest_relative,
        "backup_manifest_sha256": result.backup.manifest_sha256,
        "backup_database_sha256": result.backup.backup_sha256,
    }


def restore_source_pointer(roots: PathRoots, source_manifest: ReleaseManifestV2,
                           target_release_id: str, *, expected_current_raw_sha256: str):
    """CAS publication for a caller that has proven target stop/source identity.

    Offline interrupted recovery retains its own lease/object checks, while
    pointer publication remains inside the shared update-engine boundary.
    """
    return atomic_write_current_release(
        roots, _pointer_for(source_manifest, validate_release_component(target_release_id)),
        expected_manifest_sha256=source_manifest.raw_sha256,
        expected_existing_raw_sha256=expected_current_raw_sha256,
    )


def verified_job_database_backup(roots: PathRoots, job_id: str):
    """Read an interrupted worker's result against its plan and verified backup.

    The caller owns the execution fence and proves Runtime stop. Restoring still
    uses restore_database_backup's exact post-migration identity check, so data
    written after target startup cannot be silently overwritten.
    """
    store = UpdateJobStore(roots)
    plan = store.read_plan(job_id)
    update = plan.get("database_update", {})
    result = store.read_database_result(job_id)
    relative = f"system-update/{job_id}/database-backup-manifest.json"
    if (update.get("mode") != "versioned-forward-migration"
            or result.get("operation_id") != job_id
            or result.get("backup_manifest_relative_path") != relative
            or any(result.get(key) != update.get(key) for key in (
                "source_schema_version", "target_schema_version", "source_schema_sha256",
                "target_schema_sha256", "migration_ids"))
            or not SHA256_RE.fullmatch(str(result.get("post_migration_database_sha256")))):
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_RESULT_MISMATCH")
    manifest = roots.BACKUP_ROOT / relative
    assert_no_reparse_ancestors(manifest)
    backup = verify_database_backup(manifest)
    if (backup.manifest_sha256 != result.get("backup_manifest_sha256")
            or backup.backup_sha256 != result.get("backup_database_sha256")
            or backup.source_schema_version != update.get("source_schema_version")
            or backup.source_schema_sha256 != update.get("source_schema_sha256")):
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_RESULT_MISMATCH")
    return result, backup


def execute_update_job(
    roots: PathRoots,
    job_id: str,
    *,
    launcher: Callable[[Path, str], tuple[int, dict[str, Any]]] = _run_launcher,
    database_path: Path | None = None,
    migration_registry: tuple[MigrationStep, ...] = RELEASE_MIGRATIONS,
    database_inspector: Callable[[Path], dict[str, Any]] | None = None,
    allow_direct_registry_prefix: bool = False,
) -> int:
    """Execute one READY job after the source supervisor has handed off."""
    store = UpdateJobStore(roots)
    plan = store.read_plan(job_id)
    status = store.read_status(job_id)
    sealed_updater_binding(plan, status)
    actor = str(plan.get("actor_user_id") or "")
    if status.get("state") != "UPDATING" or status.get("actor_user_id") != actor:
        raise UpdateMvpError("SYSTEM_UPDATE_JOB_NOT_EXECUTABLE", status_code=409)
    source_id = validate_release_component(plan.get("source_release_id"))
    target_id = validate_release_component(plan.get("target_release_id"))
    source_root = roots.RELEASE_ROOT / source_id
    target_root = roots.RELEASE_ROOT / target_id
    def run_phase(phase: str, app_root: Path, command: str) -> tuple[int, dict[str, Any]]:
        store.append_event(job_id, store.read_status(job_id)["state"],
                           "SYSTEM_UPDATE_RUNTIME_PHASE_STARTED", phase=phase,
                           release_id=app_root.name, command=command)
        try:
            exit_code, payload = launcher(app_root, command)
        except Exception as exc:
            details = public_lifecycle_details(getattr(exc, "public_details", None))
            if isinstance(exc, OSError):
                details.update(public_lifecycle_details({"errno": exc.errno, "winerror": getattr(exc, "winerror", None)}))
            store.record_runtime_phase(job_id, phase, app_root.name, command, 2, {
                "code": public_lifecycle_code(getattr(exc, "code", None), fallback="SYSTEM_UPDATE_FORMAL_ENTRY_FAILED"),
                **details,
            })
            raise
        if type(exit_code) is not int or not -(2**31) <= exit_code <= 2**32 - 1 or type(payload) is not dict or not payload:
            exit_code, payload = 2, {"code": "SYSTEM_UPDATE_FORMAL_ENTRY_OUTPUT_INVALID", "failure_stage": "launcher_output"}
        store.record_runtime_phase(job_id, phase, app_root.name, command, exit_code, payload)
        return exit_code, payload

    pointer_switched = False
    migration_result: MigrationResult | None = None
    database_result_sha: str | None = None
    database_path = Path(database_path) if database_path is not None else roots.DATA_ROOT / "enterprise.db"
    registry = validate_registry(migration_registry)
    inspect_database = database_inspector or inspect_schema_metadata
    database_update = plan.get("database_update") or {"mode": "same-schema-no-migration"}
    if type(database_update) is not dict:
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_PLAN_INVALID")
    database_mode = database_update.get("mode")
    if database_mode not in {"same-schema-no-migration", "versioned-forward-migration"}:
        raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_PLAN_INVALID")
    if database_mode == "versioned-forward-migration":
        # Re-executing an older valid plan uses its exact known registry, not
        # the additional future steps shipped by this controller.
        for length in range(len(registry) + 1):
            prefix = registry[:length]
            if migration_registry_sha256(prefix) == database_update.get("migration_registry_sha256"):
                registry = prefix
                break
    lock = store.acquire_execution_lock(job_id)
    validation_failure = "start_failed"
    try:
        source_manifest = read_release_manifest_v2(source_root / "release-manifest.json")
        if source_manifest.raw_sha256 != plan.get("source_manifest_sha256"):
            raise UpdateMvpError("SYSTEM_UPDATE_SOURCE_IDENTITY_MISMATCH")
        verify_materialized_release(
            source_root,
            inventory_path=source_root / str(source_manifest.section("release_payload")["inventory_path"]),
        )
        target_manifest = read_release_manifest_v2(target_root / "release-manifest.json")
        if target_manifest.raw_sha256 != plan.get("target_manifest_sha256"):
            raise UpdateMvpError("SYSTEM_UPDATE_TARGET_IDENTITY_MISMATCH")
        target_verification = verify_materialized_release(
            target_root,
            inventory_path=target_root / str(target_manifest.section("release_payload")["inventory_path"]),
        )
        if target_verification.payload_tree_sha256 != plan.get("target_payload_tree_sha256"):
            raise UpdateMvpError("SYSTEM_UPDATE_TARGET_IDENTITY_MISMATCH")
        if not _database_contract_compatible(source_manifest, target_manifest):
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_CONTRACT_UNSUPPORTED")
        expected_database_update = _database_update_plan(
            source_root=source_root,
            target_root=target_root,
            source_manifest=source_manifest,
            target_manifest=target_manifest,
            database_path=database_path,
            registry=registry,
            operation_id=job_id,
            database_inspector=database_inspector,
            allow_direct_registry_prefix=allow_direct_registry_prefix,
        )
        if database_update != expected_database_update:
            raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_PLAN_INVALID")
        current = read_current_release_result_from_state_root(roots.STATE_ROOT)
        if current.release.release_id != source_id or current.raw_sha256 != plan.get("source_pointer_sha256"):
            raise UpdateMvpError("SYSTEM_UPDATE_EXPECTED_CURRENT_MISMATCH", status_code=409)
        if database_mode == "versioned-forward-migration":
            expected_registry_sha = migration_registry_sha256(registry)
            if database_update.get("source_schema_format") == "legacy-exact":
                expected_migration_ids = [
                    step.migration_id for step in registry
                    if step.from_version < int(database_update.get("target_schema_version"))
                ]
            else:
                expected_migration_ids = [step.migration_id for step in plan_migrations(
                    database_path,
                    target_version=int(database_update.get("target_schema_version")),
                    registry=registry,
                    database_inspector=database_inspector,
                ).steps]
            if (
                database_update.get("operation_id") != job_id
                or database_update.get("migration_registry_sha256") != expected_registry_sha
                or database_update.get("migration_ids") != expected_migration_ids
            ):
                raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_PLAN_INVALID")
            store.write_status(
                job_id,
                "MIGRATING",
                actor_user_id=actor,
                result_code="SYSTEM_UPDATE_DATABASE_MIGRATING",
                source_release_id=source_id,
                target_release_id=target_id,
                database_update_mode=database_mode,
            )
            store.append_event(job_id, "MIGRATING", "SYSTEM_UPDATE_DATABASE_MIGRATING")
            if database_update.get("source_schema_format") == "legacy-exact":
                migration_result = apply_legacy_versioned_migrations(
                    database_path,
                    roots.BACKUP_ROOT / "system-update",
                    operation_id=job_id,
                    expected_legacy_schema_sha256=str(database_update["source_schema_sha256"]),
                    expected_enrolled_schema_sha256=str(database_update["enrolled_schema_sha256"]),
                    target_version=int(database_update["target_schema_version"]),
                    expected_target_schema_sha256=str(database_update["target_schema_sha256"]),
                    registry=registry,
                    runtime_wal=True,
                )
            else:
                migration_result = apply_versioned_migrations(
                    database_path,
                    roots.BACKUP_ROOT / "system-update",
                    operation_id=job_id,
                    target_version=int(database_update["target_schema_version"]),
                    expected_target_schema_sha256=str(database_update["target_schema_sha256"]),
                    registry=registry,
                    runtime_wal=True,
                )
            if (
                migration_result.source_version != database_update.get("source_schema_version")
                or migration_result.target_version != database_update.get("target_schema_version")
                or list(migration_result.migration_ids) != database_update.get("migration_ids")
                or migration_result.source_schema_sha256 != database_update.get("source_schema_sha256")
                or migration_result.target_schema_sha256 != database_update.get("target_schema_sha256")
            ):
                raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_MIGRATION_RESULT_MISMATCH")
            database_result_sha = store.write_database_result(
                job_id,
                _database_result_record(roots, migration_result),
            )
            store.append_event(
                job_id,
                "MIGRATING",
                "SYSTEM_UPDATE_DATABASE_MIGRATED",
                database_result_sha256=database_result_sha,
            )
        store.write_status(job_id, "RESTARTING", actor_user_id=actor, result_code="SYSTEM_UPDATE_SWITCHING", source_release_id=source_id, target_release_id=target_id)
        atomic_write_current_release(
            roots,
            _pointer_for(target_manifest, source_id),
            expected_manifest_sha256=target_manifest.raw_sha256,
            expected_existing_raw_sha256=current.raw_sha256,
        )
        pointer_switched = True
        start_exit, start_payload = run_phase("target_start", target_root, "start")
        if start_exit != 0:
            raise UpdateMvpError(public_lifecycle_code(start_payload.get("code"), fallback="SYSTEM_UPDATE_TARGET_START_FAILED"))
        validation_failure = "health_failed"
        store.write_status(job_id, "VERIFYING", actor_user_id=actor, result_code="SYSTEM_UPDATE_VERIFYING", source_release_id=source_id, target_release_id=target_id)
        health_exit, health_payload = run_phase("target_health", target_root, "health")
        if health_exit != 0:
            raise UpdateMvpError(public_lifecycle_code(health_payload.get("code"), fallback="SYSTEM_UPDATE_TARGET_HEALTH_FAILED"))
        if migration_result is not None:
            finalize_release_database_validation(
                database_path,
                migration_result,
                validation_result="healthy",
            )
        success_fields: dict[str, Any] = {}
        if database_result_sha is not None:
            success_fields = {
                "database_update_mode": database_mode,
                "database_result_sha256": database_result_sha,
            }
        store.write_status(
            job_id,
            "SUCCEEDED",
            actor_user_id=actor,
            result_code="SYSTEM_UPDATE_SUCCEEDED",
            source_release_id=source_id,
            target_release_id=target_id,
            **success_fields,
        )
        store.append_event(job_id, "SUCCEEDED", "SYSTEM_UPDATE_SUCCEEDED", source_release_id=source_id, target_release_id=target_id)
        return 0
    except Exception as exc:
        failure_code = public_lifecycle_code(getattr(exc, "code", None), fallback="SYSTEM_UPDATE_EXECUTION_FAILED")
        current_status = store.read_status(job_id)
        store.write_status(job_id, current_status["state"], actor_user_id=actor,
                           result_code=failure_code, failure_code=failure_code,
                           source_release_id=source_id, target_release_id=target_id)
        database_may_have_changed = bool(getattr(exc, "database_may_have_changed", False))
        if not pointer_switched:
            try:
                pointer_switched = read_current_release_result_from_state_root(roots.STATE_ROOT).release.release_id == target_id
            except Exception:
                pointer_switched = False
        if database_mode == "versioned-forward-migration" and migration_result is None:
            # No MigrationResult does not prove that the transaction never
            # committed: post-commit hashing/inspection can still raise. Do
            # not boot the old release until both persisted identities prove
            # that its database contract is still intact.
            source_state_intact = False
            if not database_may_have_changed:
                try:
                    current_pointer = read_current_release_result_from_state_root(roots.STATE_ROOT)
                    schema = inspect_database(database_path)
                    pointer_intact = (
                        current_pointer.release.release_id == source_id
                        and current_pointer.raw_sha256 == plan.get("source_pointer_sha256")
                    )
                    if database_update.get("source_schema_format") == "legacy-exact":
                        with open_existing_sqlite(database_path, mode="ro", error_type=sqlite3.OperationalError) as conn:
                            actual_source_sha = schema_snapshot_sha256(conn)
                        source_state_intact = (
                            pointer_intact
                            and schema.get("current_state") == STATE_MISSING
                            and actual_source_sha == database_update.get("source_schema_sha256")
                        )
                    else:
                        source_state_intact = (
                            pointer_intact
                            and schema.get("current_state") == STATE_READY
                            and schema.get("schema_version") == database_update.get("source_schema_version")
                            and schema.get("schema_sha256") == database_update.get("source_schema_sha256")
                        )
                except Exception:
                    source_state_intact = False
            if not source_state_intact:
                store.write_status(
                    job_id,
                    "RECOVERY_REQUIRED",
                    actor_user_id=actor,
                    result_code=failure_code,
                    source_release_id=source_id,
                    target_release_id=target_id,
                    recovery_required=True,
                    database_update_mode=database_mode,
                )
                store.append_event(job_id, "RECOVERY_REQUIRED", failure_code)
                return 2
            try:
                source_start, _ = run_phase("source_start", source_root, "start")
                source_health, _ = run_phase("source_health", source_root, "health") if source_start == 0 else (2, {})
            except Exception:
                source_start, source_health = 2, 2
            if source_start != 0 or source_health != 0:
                recovery_code = "SYSTEM_UPDATE_SOURCE_RECOVERY_FAILED"
                store.write_status(
                    job_id,
                    "RECOVERY_REQUIRED",
                    actor_user_id=actor,
                    result_code=recovery_code,
                    source_release_id=source_id,
                    target_release_id=target_id,
                    recovery_required=True,
                    database_update_mode=database_mode,
                )
                store.append_event(job_id, "RECOVERY_REQUIRED", recovery_code)
                return 2
            store.write_status(
                job_id,
                "FAILED",
                actor_user_id=actor,
                result_code=failure_code,
                source_release_id=source_id,
                target_release_id=target_id,
                database_update_mode=database_mode,
            )
            store.append_event(job_id, "FAILED", failure_code)
            return 2
        if migration_result is not None:
            try:
                if pointer_switched:
                    stop_exit, _ = run_phase("target_stop", target_root, "stop")
                    if stop_exit != 0:
                        raise UpdateMvpError("SYSTEM_UPDATE_TARGET_STOP_UNCONFIRMED")
                finalization = finalize_release_database_validation(
                    database_path,
                    migration_result,
                    validation_result=validation_failure,
                )
                if finalization.database_restored is not True:
                    raise UpdateMvpError("SYSTEM_UPDATE_DATABASE_RESTORE_INCOMPLETE")
                current = read_current_release_result_from_state_root(roots.STATE_ROOT)
                if current.release.release_id == target_id:
                    atomic_write_current_release(
                        roots,
                        _pointer_for(source_manifest, target_id),
                        expected_manifest_sha256=source_manifest.raw_sha256,
                        expected_existing_raw_sha256=current.raw_sha256,
                    )
                elif current.release.release_id != source_id:
                    raise UpdateMvpError("SYSTEM_UPDATE_ROLLBACK_POINTER_MISMATCH")
                source_start, _ = run_phase("source_start", source_root, "start")
                source_health, _ = run_phase("source_health", source_root, "health") if source_start == 0 else (2, {})
                if source_start != 0 or source_health != 0:
                    raise UpdateMvpError("SYSTEM_UPDATE_ROLLBACK_HEALTH_FAILED")
                store.write_status(
                    job_id,
                    "ROLLED_BACK",
                    actor_user_id=actor,
                    result_code=failure_code,
                    source_release_id=source_id,
                    target_release_id=target_id,
                    database_restored=True,
                    database_update_mode=database_mode,
                    database_result_sha256=database_result_sha,
                )
                store.append_event(job_id, "ROLLED_BACK", failure_code, database_restored=True)
                return 2
            except Exception as restore_exc:
                recovery_code = public_lifecycle_code(getattr(restore_exc, "code", None), fallback="SYSTEM_UPDATE_DATABASE_RESTORE_FAILED")
                store.write_status(
                    job_id,
                    "RECOVERY_REQUIRED",
                    actor_user_id=actor,
                    result_code=recovery_code,
                    source_release_id=source_id,
                    target_release_id=target_id,
                    recovery_required=True,
                    database_update_mode=database_mode,
                    database_result_sha256=database_result_sha,
                )
                store.append_event(job_id, "RECOVERY_REQUIRED", recovery_code)
                return 2
        if not pointer_switched:
            store.write_status(job_id, "FAILED", actor_user_id=actor, result_code=failure_code, source_release_id=source_id, target_release_id=target_id)
            store.append_event(job_id, "FAILED", failure_code)
            return 2
        store.write_status(job_id, "ROLLING_BACK", actor_user_id=actor, result_code=failure_code, source_release_id=source_id, target_release_id=target_id)
        store.append_event(job_id, "ROLLING_BACK", failure_code)
        try:
            stop_exit, _ = run_phase("target_stop", target_root, "stop")
            if stop_exit != 0:
                raise UpdateMvpError("SYSTEM_UPDATE_TARGET_STOP_UNCONFIRMED")
            current = read_current_release_result_from_state_root(roots.STATE_ROOT)
            if current.release.release_id != target_id:
                raise UpdateMvpError("SYSTEM_UPDATE_ROLLBACK_POINTER_MISMATCH")
            atomic_write_current_release(
                roots,
                _pointer_for(source_manifest, target_id),
                expected_manifest_sha256=source_manifest.raw_sha256,
                expected_existing_raw_sha256=current.raw_sha256,
            )
            source_start, _ = run_phase("source_start", source_root, "start")
            source_health, _ = run_phase("source_health", source_root, "health") if source_start == 0 else (2, {})
            if source_start != 0 or source_health != 0:
                raise UpdateMvpError("SYSTEM_UPDATE_ROLLBACK_HEALTH_FAILED")
            store.write_status(job_id, "ROLLED_BACK", actor_user_id=actor, result_code=failure_code, source_release_id=source_id, target_release_id=target_id)
            store.append_event(job_id, "ROLLED_BACK", failure_code)
            return 2
        except Exception as rollback_exc:
            rollback_code = public_lifecycle_code(getattr(rollback_exc, "code", None), fallback="SYSTEM_UPDATE_ROLLBACK_FAILED")
            store.write_status(job_id, "RECOVERY_REQUIRED", actor_user_id=actor, result_code=rollback_code,
                               source_release_id=source_id, target_release_id=target_id, recovery_required=True)
            store.append_event(job_id, "RECOVERY_REQUIRED", rollback_code)
            return 2
    finally:
        store.release_execution_lock(lock, job_id)
