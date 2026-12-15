"""Fixed local lifecycle control with full supervisor identity checks."""

from __future__ import annotations

import os
import re
import subprocess
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from enterprise.path_safety import PathSafetyError, assert_no_reparse_ancestors

from .health import gateway_health, tcp_check, upstream_health
from .install_maintenance import maintenance_active
from .error_contract import public_lifecycle_details
from .windows import current_job_diagnostics
from .handoff_lifecycle import HANDOFF_CONTROL_SECONDS, host_creation_flags
from .logging import RuntimeLogs
from .ownership import (
    ProcessIdentity,
    PortListenerSnapshot,
    inspect_port_listeners,
    portable_supervisor_command_identity,
    process_identity,
    same_process,
    windows_process_parents,
)
from .process import bundled_python, windows_extended_process_path
from .launch_context import (
    LAUNCH_CONTEXT_FILENAME,
    RuntimeLaunchContext,
    build_launch_context,
    publish_launch_context,
    read_launch_context,
)
from .preflight import StartupPreflightResult
from .readiness import classify_portable_readiness
from .state import PORTABLE_IDENTITY_FIELDS, STARTUP_LOCK_GRACE_SECONDS, RuntimeStateStore, initial_state
from .supervisor import RuntimeStartBlocked, SupervisorConfig, receipt_scan_progress


class RuntimeControlError(RuntimeError):
    code = "RUNTIME_CONTROL_ERROR"

    def __init__(self, message: str, *, public_details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.public_details = dict(public_details or {})


class RuntimeServiceHostStartupError(RuntimeControlError):
    """A detached host exited before the controller observed healthy state."""

    code = "RUNTIME_SERVICE_HOST_EARLY_EXIT"

    def __init__(self, *, exit_code: int, failure_category: str,
                 failure_stage: str = "service_host_readiness_wait",
                 diagnostics: dict[str, object] | None = None) -> None:
        super().__init__(
            "runtime service host did not become healthy",
            public_details={
                "failure_stage": failure_stage,
                "host_exit_code": exit_code,
                "bootstrap_failure_category": failure_category,
                **(diagnostics or {}),
            },
        )


_BOOTSTRAP_FAILURE_NAME = "service-host-bootstrap.failure"
_BOOTSTRAP_FAILURE_CATEGORIES = frozenset(
    {
        "host_entry_unavailable",
        "host_import_failed",
        "host_entry_failed",
        "portable_host_identity_failed",
        "service_host_nonzero_exit",
        "module_not_found",
    }
)


def default_runtime_root() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return base / "InfiniteCanvasEnterprise" / "runtime"


def _inside(candidate: Path, parent: Path) -> bool:
    try:
        candidate.relative_to(parent)
        return True
    except ValueError:
        return False


def validate_runtime_root(app_root: Path, runtime_root: Path, *, preserve_lexical_roots: bool = False) -> Path:
    if preserve_lexical_roots:
        # Windows package virtualization can resolve a Known Folder into its
        # package cache. Portable identity uses the validated lexical roots;
        # never rebind them through GetFinalPathNameByHandle here.
        app, root = app_root.absolute(), runtime_root.absolute()
        try:
            assert_no_reparse_ancestors(app)
            assert_no_reparse_ancestors(root, allow_missing=True)
        except (OSError, PathSafetyError) as exc:
            raise RuntimeControlError("portable runtime path is untrusted") from exc
    else:
        app, root = app_root.resolve(), runtime_root.resolve()
    forbidden = (app, app / "data", app / "assets", app / "output", app / "python", app / "logs")
    if any(_inside(root, item) for item in forbidden):
        raise RuntimeControlError("runtime root must be outside application and runtime-data directories")
    return root


def _bootstrap_failure_path(runtime_root: Path) -> Path:
    return runtime_root / _BOOTSTRAP_FAILURE_NAME


def _prepare_bootstrap_failure_path(runtime_root: Path) -> Path:
    """Reserve a single-use safe failure marker without opening an inherited handle."""
    path = _bootstrap_failure_path(runtime_root)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        details = {"failure_stage": "bootstrap_marker_prepare", "errno": exc.errno,
                   "winerror": getattr(exc, "winerror", None)}
        raise RuntimeControlError("runtime service host bootstrap capture could not be prepared",
                                  public_details=public_lifecycle_details(details)) from exc
    return path


def _bootstrap_failure_category(path: Path) -> str:
    """Read a host-authored fixed category without retaining raw stderr."""
    try:
        category = path.read_text(encoding="ascii", errors="strict").strip()
    except (OSError, UnicodeError):
        return "bootstrap_output_empty"
    return category if category in _BOOTSTRAP_FAILURE_CATEGORIES else "bootstrap_output_unclassified"


def _discard_bootstrap_failure(path: Path, *, logs: RuntimeLogs | None = None) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        # The marker is only an optional, bounded diagnostic.  A later startup
        # removes it after the old host has exited.
        if logs is not None:
            try:
                logs.write(
                    "launcher.log",
                    "service_host_bootstrap_cleanup_failed",
                    failure_category="bootstrap_marker_cleanup_failed",
                )
            except OSError:
                pass


def _identity_from_mapping(value: object, *, pid_key: str, created_key: str, executable_key: str) -> ProcessIdentity | None:
    if type(value) is not dict:
        return None
    pid = value.get(pid_key)
    created = value.get(created_key)
    executable = value.get(executable_key)
    if type(pid) is not int or type(created) is not int or not isinstance(executable, str) or not executable:
        return None
    return ProcessIdentity(pid=pid, created_at=created, executable=executable)


def _identity_from_role(value: object) -> ProcessIdentity | None:
    return _identity_from_mapping(value, pid_key="pid", created_key="process_created_at", executable_key="executable")


def _supervisor_identity_from_state(state: object) -> ProcessIdentity | None:
    return _identity_from_mapping(
        state,
        pid_key="supervisor_pid",
        created_key="supervisor_process_created_at",
        executable_key="supervisor_executable",
    )


def _current(identity: ProcessIdentity | None) -> bool:
    return identity is not None and same_process(identity, process_identity(identity.pid))


def _saved_process_is_quiescent(saved: ProcessIdentity, parents: dict[int, int]) -> bool:
    replacement = process_identity(saved.pid) if saved.pid in parents else None
    if saved.pid in parents and (replacement is None or replacement.created_at <= saved.created_at):
        return False
    # Windows retains the numeric parent PID after exit. A process created
    # before the recorded parent belongs to an earlier use of that PID.
    for pid, parent in parents.items():
        if parent != saved.pid:
            continue
        child = process_identity(pid)
        if child is None:
            return False
        if child.created_at < saved.created_at:
            continue
        if replacement is None or child.created_at <= replacement.created_at:
            return False
    return True


def _role_owned_by_state(state: dict[str, Any] | None, role: str, identities: tuple[ProcessIdentity, ...]) -> bool:
    expected = _identity_from_role(state.get(role)) if state else None
    return expected is not None and any(same_process(expected, identity) for identity in identities)


def _state_has_owned_child(state: dict[str, Any] | None) -> bool:
    return bool(state) and any(_current(_identity_from_role(state.get(role))) for role in ("upstream", "gateway"))


def _port_snapshots(config: SupervisorConfig) -> tuple[PortListenerSnapshot, PortListenerSnapshot]:
    return inspect_port_listeners(config.upstream_port), inspect_port_listeners(config.gateway_port)


def _ports_are_confirmed_clear(upstream: PortListenerSnapshot, gateway: PortListenerSnapshot) -> bool:
    return upstream.is_empty and gateway.is_empty


def _port_failure_result(upstream: PortListenerSnapshot, gateway: PortListenerSnapshot) -> str | None:
    if upstream.inspection_failed or gateway.inspection_failed:
        return "port_inspection_failed"
    if upstream.unresolved_listener_pids or gateway.unresolved_listener_pids:
        return "unresolved_port_occupant"
    if upstream.has_listeners or gateway.has_listeners:
        return "foreign_port_occupant"
    return None


def _startup_failure_details(log_root: Path, instance_id: str, snapshot: dict[str, Any],
                             *, state_settled: bool) -> dict[str, object]:
    details = {"startup_instance_id": instance_id, "startup_state_settled": state_settled}
    for role in ("upstream", "gateway"):
        listener = snapshot.get(f"{role}_listener")
        details[f"{role}_port_status"] = ("unknown" if not listener or listener["inspection_failed"] else
                                          "listening" if listener["listener_pids"] else "empty")
        try:
            with (log_root / f"{role}.stderr.log").open("rb") as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 32768))
                tail = stream.read(32768).decode("utf-8", errors="replace")
        except OSError:
            continue
        pattern = rf"(?:^|[ \t])startup_phase instance={instance_id} name=([a-z_]+) outcome=([a-z]+)\b"
        phase_key, outcome_key = f"{role}_last_startup_phase", f"{role}_last_startup_outcome"
        for phase, outcome in reversed(re.findall(pattern, tail, re.MULTILINE)):
            candidate = public_lifecycle_details({phase_key: phase, outcome_key: outcome})
            if len(candidate) == 2:
                details.update(candidate)
                break
    return details


def _startup_observation(snapshot: dict[str, Any], instance_id: str) -> dict[str, Any]:
    state, lock = snapshot.get("runtime_state") or {}, snapshot.get("lock") or {}
    result = {
        "start_disposition": snapshot.get("start_disposition"),
        "supervisor_current": snapshot.get("supervisor_identity_current"),
        "owned_child_current": snapshot.get("owned_child_current"),
    }
    if state.get("supervisor_instance_id") == instance_id:
        result.update({key: state.get(key) for key in (
            "state", "release_id", "supervisor_pid", "supervisor_process_created_at",
        )})
        for role in ("upstream", "gateway"):
            child = state.get(role) or {}
            result[f"{role}_pid"] = child.get("pid")
            result[f"{role}_process_created_at"] = child.get("process_created_at")
    if lock.get("supervisor_instance_id") == instance_id:
        result.update({key: lock.get(key) for key in ("lock_phase", "owner_pid", "owner_process_created_at")})
    return result


def inspect_runtime(config: SupervisorConfig) -> dict[str, Any]:
    """Read-only state, lock, listener ownership, and bounded HTTP health snapshot."""
    store = RuntimeStateStore(config.runtime_root)
    state = store.read_state()
    lock = store.read_lock()
    lock_age = store.lock_age_seconds(lock)
    supervisor = _supervisor_identity_from_state(state)
    supervisor_current = _current(supervisor)
    owned_child_current = _state_has_owned_child(state)
    upstream_listener, gateway_listener = _port_snapshots(config)
    upstream_listeners = upstream_listener.resolved_identities
    gateway_listeners = gateway_listener.resolved_identities
    port_failure = _port_failure_result(upstream_listener, gateway_listener)
    if port_failure in {"port_inspection_failed", "unresolved_port_occupant"}:
        disposition = port_failure
    elif not upstream_listener.has_listeners and not gateway_listener.has_listeners:
        if state and (supervisor_current or owned_child_current):
            disposition = "startup_in_progress" if state.get("state") in {"starting", "stopped"} else "owned_orphan_process"
        elif lock and lock.get("lock_phase") in {"reserved", "adopted"}:
            disposition = "startup_in_progress"
        elif state:
            disposition = "stale_runtime_state"
        else:
            disposition = "stopped"
    elif upstream_listener.has_listeners != gateway_listener.has_listeners:
        disposition = "upstream_only" if upstream_listener.has_listeners else "gateway_only"
    elif (
        state
        and supervisor_current
        and _role_owned_by_state(state, "upstream", upstream_listeners)
        and _role_owned_by_state(state, "gateway", gateway_listeners)
    ):
        upstream_result = upstream_health("127.0.0.1", config.upstream_port)
        gateway_result = gateway_health("127.0.0.1", config.gateway_port)
        disposition = "complete_healthy_instance" if upstream_result.ok and gateway_result.ok else "complete_unhealthy_instance"
    else:
        disposition = "foreign_port_occupant"
    upstream_tcp = tcp_check("127.0.0.1", config.upstream_port).snapshot()
    gateway_tcp = tcp_check("127.0.0.1", config.gateway_port).snapshot()
    upstream_result = upstream_health("127.0.0.1", config.upstream_port).snapshot()
    gateway_result = gateway_health("127.0.0.1", config.gateway_port).snapshot()
    snapshot = {
        "schema_version": "runtime-supervisor-status-v1",
        "state": state.get("state") if state else "stopped",
        "start_disposition": disposition,
        "runtime_state": state,
        "lock": lock,
        "lock_age_seconds": lock_age,
        "supervisor_identity_current": supervisor_current,
        "owned_child_current": owned_child_current,
        "upstream_listener": upstream_listener.snapshot(),
        "gateway_listener": gateway_listener.snapshot(),
        "upstream_tcp": upstream_tcp,
        "gateway_tcp": gateway_tcp,
        "upstream_health": upstream_result,
        "gateway_health": gateway_result,
    }
    if config.runtime_mode == "portable-release":
        snapshot.update(_portable_identity_snapshot(config, snapshot, upstream_listener, gateway_listener))
    return snapshot


def _portable_identity_snapshot(
    config: SupervisorConfig,
    snapshot: dict[str, Any],
    upstream_listener: PortListenerSnapshot,
    gateway_listener: PortListenerSnapshot,
) -> dict[str, Any]:
    state = snapshot.get("runtime_state")
    lock = snapshot.get("lock")
    context: RuntimeLaunchContext | None = None
    try:
        context = read_launch_context(config.runtime_root / LAUNCH_CONTEXT_FILENAME)
    except Exception:
        context = None
    instance_present = bool(
        snapshot.get("supervisor_identity_current")
        or snapshot.get("owned_child_current")
        or type(lock) is dict and lock.get("lock_phase") in {"reserved", "adopted"}
        or type(state) is dict and state.get("state") not in {None, "stopped"}
    )
    running_release = context.release_id if context is not None and instance_present else None
    instance_id = context.instance_id if context is not None else None
    state_supervisor = _supervisor_identity_from_state(state)
    lock_supervisor = _supervisor_identity_from_state(lock)
    supervisor_lock_binding = bool(
        state_supervisor is not None
        and lock_supervisor is not None
        and same_process(state_supervisor, lock_supervisor)
        and same_process(state_supervisor, process_identity(state_supervisor.pid))
        and snapshot.get("supervisor_identity_current") is True
    )
    identity_fields_match = bool(
        context is not None
        and type(state) is dict
        and type(lock) is dict
        and supervisor_lock_binding
        and state.get("runtime_mode") == "portable-release"
        and lock.get("runtime_mode") == "portable-release"
        and state.get("portable_identity_schema") == "env-1b1c-portable-runtime-identity-v2" == lock.get("portable_identity_schema")
        and state.get("supervisor_instance_id") == instance_id
        and lock.get("supervisor_instance_id") == instance_id
        and state.get("release_id") == context.release_id == lock.get("release_id")
        and state.get("release_manifest_sha256") == context.release_manifest_sha256 == lock.get("release_manifest_sha256")
        and state.get("release_payload_tree_sha256") == context.release_payload_tree_sha256 == lock.get("release_payload_tree_sha256")
        and state.get("enterprise_commit") == context.enterprise_commit == lock.get("enterprise_commit")
        and state.get("enterprise_tree") == context.enterprise_tree == lock.get("enterprise_tree")
        and state.get("runtime_manifest_sha256") == context.runtime_manifest_sha256 == lock.get("runtime_manifest_sha256")
        and state.get("startup_preflight_sha256") == context.startup_preflight_sha256 == lock.get("startup_preflight_sha256")
        and state.get("launch_context_identity") == context.identity == lock.get("launch_context_identity")
        and lock.get("lock_phase") == "adopted"
    )
    command_identity_match = False
    if context is not None and type(state) is dict and type(lock) is dict and isinstance(instance_id, str):
        expected_command_identity = portable_supervisor_command_identity(
            app_root=config.app_root,
            runtime_root=config.runtime_root,
            instance_id=instance_id,
            launch_context_identity=context.identity,
            python_executable=str(config.python_executable),
            upstream_port=config.upstream_port,
            gateway_port=config.gateway_port,
        )
        command_identity_match = (
            state.get("supervisor_command_identity")
            == expected_command_identity
            == lock.get("supervisor_command_identity")
        )
    identity_fields_match = identity_fields_match and command_identity_match
    role_ownership = bool(
        type(state) is dict
        and supervisor_lock_binding
        and snapshot.get("owned_child_current") is True
        and _role_owned_by_state(state, "upstream", upstream_listener.resolved_identities)
        and _role_owned_by_state(state, "gateway", gateway_listener.resolved_identities)
    )
    executable_match = False
    if context is not None and type(state) is dict:
        expected = config.app_root.parent / context.release_id / "python" / "python.exe"
        expected_key = os.path.normcase(os.path.abspath(os.fspath(expected)))
        identities = [_supervisor_identity_from_state(state), _identity_from_role(state.get("upstream")), _identity_from_role(state.get("gateway"))]
        executable_match = all(
            identity is not None and os.path.normcase(os.path.abspath(identity.executable)) == expected_key
            for identity in identities
        )
    ownership_valid = identity_fields_match and role_ownership and executable_match
    role_health = bool(snapshot.get("upstream_health", {}).get("ok") and snapshot.get("gateway_health", {}).get("ok"))
    release_match = running_release is not None and running_release == config.release_id
    trust_match = bool(
        ownership_valid
        and context is not None
        and context.runtime_manifest_sha256 == config.runtime_manifest_sha256
        and context.release_manifest_sha256 == config.release_manifest_sha256
        and context.release_payload_tree_sha256 == config.release_payload_tree_sha256
        and context.enterprise_commit == config.enterprise_commit
        and context.enterprise_tree == config.enterprise_tree
        and context.startup_preflight_sha256 == config.startup_preflight_sha256
    )
    readiness = classify_portable_readiness(
        process_alive=role_ownership,
        role_health=role_health,
        instance_health=role_ownership and role_health,
        startup_ready=identity_fields_match and role_ownership and role_health,
        release_match=release_match,
        runtime_trust_ready=trust_match,
    )
    return {
        "running_release_id": running_release,
        "running_release_mismatch": running_release is not None and not release_match,
        "portable_ownership_valid": ownership_valid,
        "launch_context_identity": context.identity if context is not None else None,
        "readiness": readiness.snapshot(),
    }


class RuntimeController:
    def __init__(self, config: SupervisorConfig) -> None:
        self.config = config
        self.store = RuntimeStateStore(config.runtime_root)

    def _clear_stale_if_safe(self, snapshot: dict[str, Any]) -> bool:
        lock = snapshot.get("lock")
        if not lock:
            return True
        owner = self.store.lock_owner_identity(lock)
        supervisor = self.store.lock_supervisor_identity(lock)
        owner_current = _current(owner)
        supervisor_current = _current(supervisor)
        upstream_listener, gateway_listener = _port_snapshots(self.config)
        no_project_ports = _ports_are_confirmed_clear(upstream_listener, gateway_listener)
        no_owned_child = not bool(snapshot.get("owned_child_current"))
        age = snapshot.get("lock_age_seconds")
        state = snapshot.get("runtime_state")
        explicitly_failed = type(state) is dict and state.get("state") in {"blocked", "stopped"}
        stale_enough = isinstance(age, (int, float)) and age >= STARTUP_LOCK_GRACE_SECONDS
        if (
            not owner_current
            and not supervisor_current
            and no_owned_child
            and no_project_ports
            and (stale_enough or explicitly_failed)
        ):
            return self.store.clear_stale_lock(expected_instance_id=lock.get("supervisor_instance_id"))
        return False

    def reconcile_reboot_stale_runtime(
        self, snapshot: dict[str, Any], *, failed_instance_id: str | None = None,
        rollback_matches: Callable[[], bool] | None = None,
    ) -> bool:
        """Settle an owned instance whose host and children have exited."""

        if self.config.runtime_mode != "portable-release":
            return False
        state = snapshot.get("runtime_state")
        lock = snapshot.get("lock")
        if state is not None and type(state) is not dict:
            return False
        if lock is None:
            if type(state) is not dict:
                return False
            if failed_instance_id is None and state.get("state") != "starting" and not (
                state.get("state") == "stopped" and os.path.lexists(self.store.reconcile_path)
            ):
                return False
        elif type(lock) is not dict or lock.get("lock_phase") != "adopted":
            return False
        try:
            context = read_launch_context(self.config.runtime_root / LAUNCH_CONTEXT_FILENAME)
        except Exception:
            return False
        instance_id = context.instance_id
        authority = lock if lock is not None else state
        supervisor = _supervisor_identity_from_state(authority)
        owner = self.store.lock_owner_identity(lock)
        state_is_current = type(state) is dict and state.get("supervisor_instance_id") == instance_id
        if (
            authority.get("supervisor_instance_id") != instance_id
            or failed_instance_id is not None and instance_id != failed_instance_id
            or supervisor is None or supervisor.pid <= 0 or supervisor.created_at <= 0
            or state_is_current and not same_process(supervisor, _supervisor_identity_from_state(state))
        ):
            return False
        if lock is not None and (owner is None or owner.pid <= 0 or not 0 < owner.created_at <= supervisor.created_at):
            return False
        role_identity_fields = ("pid", "process_created_at", "executable")
        identities = [supervisor]
        previous_supervisor = None
        if state is not None:
            if not state_is_current:
                previous_supervisor = _supervisor_identity_from_state(state)
                if (state.get("state") != "stopped" or previous_supervisor is None
                        or previous_supervisor.pid <= 0
                        or not 0 < previous_supervisor.created_at <= supervisor.created_at
                        or any(state.get(key) is not None for key in (
                            "active_control_request", "active_control_command", "active_control_request_id", "stop_phase",
                        ))):
                    return False
            for role in ("upstream", "gateway"):
                role_state = state.get(role)
                if type(role_state) is not dict or not all(field in role_state for field in role_identity_fields):
                    return False
                if all(role_state[field] is None for field in role_identity_fields):
                    continue
                identity = _identity_from_role(role_state)
                if not state_is_current or identity is None or identity.pid <= 0 or identity.created_at < supervisor.created_at:
                    return False
                identities.append(identity)
        expected_executable = os.path.normcase(os.path.abspath(str(self.config.python_executable)))
        if any(os.path.normcase(os.path.abspath(item.executable)) != expected_executable for item in identities):
            return False
        expected_command = portable_supervisor_command_identity(
            app_root=self.config.app_root,
            runtime_root=self.config.runtime_root,
            instance_id=instance_id,
            launch_context_identity=context.identity,
            python_executable=str(self.config.python_executable),
            upstream_port=self.config.upstream_port,
            gateway_port=self.config.gateway_port,
        )
        expected = {
            "supervisor_instance_id": instance_id,
            "supervisor_command_identity": expected_command,
            "portable_identity_schema": "env-1b1c-portable-runtime-identity-v2",
            "runtime_mode": "portable-release",
            "launch_context_identity": context.identity,
        }
        for field in ("release_id", "release_manifest_sha256", "release_payload_tree_sha256", "runtime_manifest_sha256",
                      "enterprise_commit", "enterprise_tree", "startup_preflight_sha256"):
            value = getattr(context, field)
            if value != getattr(self.config, field):
                return False
            expected[field] = value
        if any(record.get(key) != value for record in (state if state_is_current else None, lock) if record is not None
               for key, value in expected.items()):
            return False

        def still_quiescent() -> bool:
            state_root = self.config.app_root.parent.parent / "state"
            owns_failed_start = failed_instance_id is not None and same_process(owner, process_identity(os.getpid()))
            if maintenance_active(state_root) or os.path.lexists(state_root / "system-update-active.lock"):
                # Update and rollback use the same launcher. A failed attempt can
                # be retired by its launcher or by the job that recorded it.
                if not owns_failed_start and (
                    failed_instance_id is None or rollback_matches is None or not rollback_matches()
                ):
                    return False
            elif rollback_matches is not None:
                return False
            try:
                if read_launch_context(self.config.runtime_root / LAUNCH_CONTEXT_FILENAME).identity != context.identity:
                    return False
            except (RuntimeError, OSError):
                return False
            saved_processes = tuple(item for item in (*identities, previous_supervisor) if item is not None)
            if any(_current(item) for item in saved_processes):
                return False
            parents = windows_process_parents()
            if parents is None:
                return False
            if not owns_failed_start and owner is not None and owner.pid in parents:
                launcher = process_identity(owner.pid)
                if launcher is None or launcher.created_at <= owner.created_at:
                    return False
            if not all(_saved_process_is_quiescent(item, parents) for item in saved_processes):
                return False
            return _ports_are_confirmed_clear(*_port_snapshots(self.config))

        adopted_state = None
        if not state_is_current:
            # The host adopted the lock before it could publish its runtime state.
            adopted_state = initial_state(
                instance_id=instance_id, supervisor=supervisor, mode="service-host",
                runtime_mode=self.config.runtime_mode,
                runtime_identity={key: expected[key] for key in PORTABLE_IDENTITY_FIELDS},
                supervisor_command_identity=expected_command,
            )
        return self.store.reconcile_reboot_stale_state(
            expected_lock=lock,
            expected_state=state,
            still_quiescent=still_quiescent,
            **({"adopted_state": adopted_state} if adopted_state is not None else {}),
        )

    def _validate_dead_install_runtime(
        self,
        snapshot: dict[str, Any],
        *,
        allow_during_maintenance: bool = False,
        allow_other_release_in_same_install: bool = False,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, Callable[[], bool]] | None:
        """统一校验当前安装实例内的残留运行锁是否已完全死亡且端口空闲（纯只读判定）。

        仅当同时满足以下全部条件时返回可安全收尾上下文，绝不误判运行中进程或外部端口占用：
        1. `launch-context.json`、`runtime-supervisor.lock` 与 `runtime-state.json`（若存在）结构合法且互相绑定；
        2. 记录的 `supervisor`／`upstream`／`gateway` 可执行文件均位于本 `INSTALL_ROOT/releases/<release_id>/python/python.exe`；
        3. 若锁阶段为 `reserved`，须超过 `STARTUP_LOCK_GRACE_SECONDS` 宽限期，绝不抢占刚启动中的并发进程；
        4. `owner`、`supervisor`、`upstream`、`gateway` 全部进程与子进程树均确认退出，且双端口完全空闲。
        """
        if not allow_other_release_in_same_install and self.config.runtime_mode != "portable-release":
            return None
        state = snapshot.get("runtime_state")
        lock = snapshot.get("lock")
        if state is not None and type(state) is not dict:
            return None
        if lock is None or type(lock) is not dict:
            return None
        lock_phase = lock.get("lock_phase")
        if lock_phase == "reserved":
            age = snapshot.get("lock_age_seconds")
            if not isinstance(age, (int, float)) or age < STARTUP_LOCK_GRACE_SECONDS:
                return None
        elif lock_phase != "adopted":
            return None
        try:
            context = read_launch_context(self.config.runtime_root / LAUNCH_CONTEXT_FILENAME)
        except Exception:
            return None
        instance_id = context.instance_id
        if lock.get("supervisor_instance_id") != instance_id:
            return None
        if not allow_other_release_in_same_install and context.release_id != self.config.release_id:
            return None
        release_root = self.config.app_root.parent
        lock_app_root = release_root / context.release_id
        expected_python = lock_app_root / "python" / "python.exe"
        expected_executable = os.path.normcase(os.path.abspath(str(expected_python)))

        owner = self.store.lock_owner_identity(lock)
        if owner is None or owner.pid <= 0 or owner.created_at <= 0:
            return None
        supervisor = _supervisor_identity_from_state(lock)
        if lock_phase == "adopted":
            if supervisor is None or supervisor.pid <= 0 or supervisor.created_at <= 0 or owner.created_at > supervisor.created_at:
                return None
        state_is_current = type(state) is dict and state.get("supervisor_instance_id") == instance_id
        if lock_phase == "adopted" and state_is_current and not same_process(supervisor, _supervisor_identity_from_state(state)):
            return None

        identities: list[ProcessIdentity] = [owner]
        if supervisor is not None:
            identities.append(supervisor)
        previous_supervisor = None
        role_identity_fields = ("pid", "process_created_at", "executable")
        if state is not None:
            if not state_is_current:
                previous_supervisor = _supervisor_identity_from_state(state)
                if (
                    state.get("state") != "stopped"
                    or previous_supervisor is None
                    or previous_supervisor.pid <= 0
                    or not 0 < previous_supervisor.created_at <= (supervisor or owner).created_at
                    or any(state.get(key) is not None for key in (
                        "active_control_request", "active_control_command", "active_control_request_id", "stop_phase",
                    ))
                    or any(
                        type(state.get(role)) is not dict
                        or any(state[role].get(field) is not None for field in role_identity_fields)
                        for role in ("upstream", "gateway")
                    )
                ):
                    return None
            else:
                for role in ("upstream", "gateway"):
                    role_state = state.get(role)
                    if type(role_state) is not dict or not all(field in role_state for field in role_identity_fields):
                        return None
                    if all(role_state[field] is None for field in role_identity_fields):
                        continue
                    identity = _identity_from_role(role_state)
                    if identity is None or identity.pid <= 0 or identity.created_at < (supervisor or owner).created_at:
                        return None
                    identities.append(identity)

        if any(os.path.normcase(os.path.abspath(item.executable)) != expected_executable for item in identities):
            return None
        expected_command = portable_supervisor_command_identity(
            app_root=lock_app_root,
            runtime_root=self.config.runtime_root,
            instance_id=instance_id,
            launch_context_identity=context.identity,
            python_executable=str(expected_python),
            upstream_port=self.config.upstream_port,
            gateway_port=self.config.gateway_port,
        )
        expected = {
            "supervisor_instance_id": instance_id,
            "supervisor_command_identity": expected_command,
            "portable_identity_schema": "env-1b1c-portable-runtime-identity-v2",
            "runtime_mode": "portable-release",
            "launch_context_identity": context.identity,
            "release_id": context.release_id,
            "release_manifest_sha256": context.release_manifest_sha256,
            "release_payload_tree_sha256": context.release_payload_tree_sha256,
            "runtime_manifest_sha256": context.runtime_manifest_sha256,
            "enterprise_commit": context.enterprise_commit,
            "enterprise_tree": context.enterprise_tree,
            "startup_preflight_sha256": context.startup_preflight_sha256,
        }
        records_to_check = [lock] + ([state] if state_is_current else [])
        if any(record.get(key) != value for record in records_to_check for key, value in expected.items()):
            return None

        def still_quiescent() -> bool:
            state_root = self.config.app_root.parent.parent / "state"
            if not allow_during_maintenance and (
                maintenance_active(state_root) or os.path.lexists(state_root / "system-update-active.lock")
            ):
                return False
            try:
                if read_launch_context(self.config.runtime_root / LAUNCH_CONTEXT_FILENAME).identity != context.identity:
                    return False
            except (RuntimeError, OSError):
                return False
            saved_processes = tuple(item for item in (*identities, previous_supervisor) if item is not None)
            if any(_current(item) for item in saved_processes):
                return False
            parents = windows_process_parents()
            if parents is None:
                return False
            if not all(_saved_process_is_quiescent(item, parents) for item in saved_processes):
                return False
            return _ports_are_confirmed_clear(*_port_snapshots(self.config))

        if not still_quiescent():
            return None

        adopted_state = None
        if not state_is_current:
            ref_proc = supervisor or owner
            adopted_state = initial_state(
                instance_id=instance_id,
                supervisor=ref_proc,
                mode="service-host",
                runtime_mode="portable-release",
                runtime_identity={key: expected[key] for key in PORTABLE_IDENTITY_FIELDS},
                supervisor_command_identity=expected_command,
            )
        return lock, state, adopted_state, still_quiescent

    def can_reconcile_dead_runtime(
        self,
        snapshot: dict[str, Any],
        *,
        allow_during_maintenance: bool = False,
        allow_other_release_in_same_install: bool = True,
    ) -> bool:
        """只读判定当前实例目录中残留的运行锁是否已完全退出且可安全自愈（不写磁盘）。"""
        return (
            self._validate_dead_install_runtime(
                snapshot,
                allow_during_maintenance=allow_during_maintenance,
                allow_other_release_in_same_install=allow_other_release_in_same_install,
            )
            is not None
        )

    def reconcile_superseded_dead_release_runtime(self, snapshot: dict[str, Any]) -> bool:
        """安全收尾同一安装目录下旧版本异常退出遗留的死亡运行锁（绝不触碰存活进程或外部目录）。"""
        validated = self._validate_dead_install_runtime(
            snapshot,
            allow_during_maintenance=False,
            allow_other_release_in_same_install=True,
        )
        if validated is None:
            return False
        lock, state, adopted_state, still_quiescent = validated
        return self.store.reconcile_reboot_stale_state(
            expected_lock=lock,
            expected_state=state,
            still_quiescent=still_quiescent,
            **({"adopted_state": adopted_state} if adopted_state is not None else {}),
        )

    def _finish_failed_start(self, instance_id: str, *, timed_out: bool) -> bool:
        lock = self.store.read_lock()
        if self.config.runtime_mode == "portable-release":
            state = self.store.read_state()
            if (state and state.get("supervisor_instance_id") == instance_id) or (
                lock and lock.get("supervisor_instance_id") == instance_id and lock.get("lock_phase") == "adopted"
            ):
                if state and state.get("state") == "stopped" and not os.path.lexists(self.store.lock_path):
                    return True
                return self.reconcile_reboot_stale_runtime(
                    {"runtime_state": state, "lock": lock}, failed_instance_id=instance_id,
                )
            if state is None and os.path.lexists(self.store.state_path):
                return False
        if lock and lock.get("supervisor_instance_id") == instance_id and (
            lock.get("lock_phase") == "reserved" or timed_out and self.config.runtime_mode != "portable-release"
        ):
            self.store.release_lock(instance_id)
        return not os.path.lexists(self.store.lock_path)

    @staticmethod
    def _stop_owned_start_host(host: subprocess.Popen[bytes]) -> bool:
        """End only the host this launcher just created after startup failure."""
        identity = process_identity(host.pid)
        if identity is None or not same_process(identity, process_identity(host.pid)):
            return False
        try:
            host.terminate()
            host.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            return False
        return not _current(identity)

    def start(
        self,
        *,
        wait_seconds: int = 60,
        preflight: StartupPreflightResult | None = None,
    ) -> dict[str, Any]:
        # Portable callers complete preflight before entering this method.  A
        # single lifecycle identity exists before stale/ownership inspection,
        # and that same identity is reserved in the existing STAB-1 lock.
        instance_id = uuid.uuid4().hex
        snapshot = inspect_runtime(self.config)
        disposition = snapshot["start_disposition"]
        if disposition == "complete_healthy_instance":
            if self.config.runtime_mode == "portable-release" and not (
                snapshot.get("portable_ownership_valid") is True
                and snapshot.get("running_release_mismatch") is False
                and type(snapshot.get("readiness")) is dict
                and snapshot["readiness"].get("ready") is True
            ):
                raise RuntimeStartBlocked("portable runtime ownership or readiness is untrusted")
            return {"result": "already_running", "status": snapshot}
        if self.config.runtime_mode == "portable-release" and (
            snapshot.get("runtime_state") is None and os.path.lexists(self.store.state_path)
            or snapshot.get("lock") is None and os.path.lexists(self.store.lock_path)
        ):
            raise RuntimeStartBlocked("portable runtime state or lock could not be verified")
        if disposition in {"stale_runtime_state", "startup_in_progress"}:
            state = snapshot.get("runtime_state")
            if self.config.runtime_mode == "portable-release" and (
                state and state.get("state") != "stopped"
                or (snapshot.get("lock") or {}).get("lock_phase") == "adopted"
            ):
                raise RuntimeStartBlocked("portable runtime state requires recovery")
            if not self._clear_stale_if_safe(snapshot):
                raise RuntimeStartBlocked("runtime startup is already in progress")
        elif disposition != "stopped":
            raise RuntimeStartBlocked(f"runtime start blocked: {disposition}")
        owner = process_identity(os.getpid())
        if owner is None:
            raise RuntimeControlError("runtime launcher identity is unavailable")
        context: RuntimeLaunchContext | None = None
        expected_existing_context: str | None = None
        if self.config.runtime_mode == "portable-release":
            if not isinstance(preflight, StartupPreflightResult):
                raise RuntimeControlError("portable startup preflight is required")
            if (
                preflight.release_id != self.config.release_id
                or preflight.release_manifest_sha256 != self.config.release_manifest_sha256
                or preflight.release_payload_tree_sha256 != self.config.release_payload_tree_sha256
                or preflight.enterprise_commit != self.config.enterprise_commit
                or preflight.enterprise_tree != self.config.enterprise_tree
                or preflight.runtime_manifest_sha256 != self.config.runtime_manifest_sha256
                or preflight.identity != self.config.startup_preflight_sha256
            ):
                raise RuntimeControlError("portable startup preflight identity mismatch")
            context = build_launch_context(preflight, instance_id=instance_id)
            try:
                os.lstat(self.config.runtime_root / LAUNCH_CONTEXT_FILENAME)
            except FileNotFoundError:
                expected_existing_context = None
            except OSError as exc:
                raise RuntimeControlError("portable launch context could not be inspected") from exc
            else:
                expected_existing_context = read_launch_context(
                    self.config.runtime_root / LAUNCH_CONTEXT_FILENAME
                ).identity
            command_identity = portable_supervisor_command_identity(
                app_root=self.config.app_root,
                runtime_root=self.config.runtime_root,
                instance_id=instance_id,
                launch_context_identity=context.identity,
                python_executable=str(self.config.python_executable),
                upstream_port=self.config.upstream_port,
                gateway_port=self.config.gateway_port,
            )
            self.config = replace(
                self.config,
                launch_context_identity=context.identity,
                supervisor_command_identity=command_identity,
            )
        self.store.initialize()
        if not self.store.reserve_lock(
            instance_id=instance_id,
            owner=owner,
            runtime_identity=self.config.runtime_identity,
            supervisor_command_identity=self.config.supervisor_command_identity,
        ):
            raise RuntimeStartBlocked("runtime startup is already in progress")
        if context is not None:
            try:
                publish_launch_context(
                    self.config.runtime_root / LAUNCH_CONTEXT_FILENAME,
                    context,
                    expected_existing_identity=expected_existing_context,
                )
            except Exception as exc:
                if getattr(exc, "code", None) == "LAUNCH_CONTEXT_DIRECTORY_SYNC_FAILED":
                    # replace() has already made the target authoritative.  The
                    # B1 contract requires a reread, but never rollback/delete;
                    # retain the original stable uncertain-state error either
                    # way so the public caller knows another read is required.
                    try:
                        read_launch_context(self.config.runtime_root / LAUNCH_CONTEXT_FILENAME)
                    except Exception:
                        pass
                self.store.release_lock(instance_id)
                raise
        host: subprocess.Popen[bytes] | None = None
        bootstrap_path: Path | None = None
        logs: RuntimeLogs | None = None
        failure_stage = "service_host_log"
        creation_details: dict[str, object] = {}
        try:
            logs = RuntimeLogs(self.config.log_root or self.config.runtime_root, secret_values=self.config.secret_values)
            logs.write(
                "launcher.log", "background_start_requested", supervisor_instance_id=instance_id, mode="service-host"
            )
            failure_stage = "bootstrap_marker_prepare"
            bootstrap_path = _prepare_bootstrap_failure_path(self.config.runtime_root)
            failure_stage = "host_entry_check"
            host_entry = self.config.app_root / "enterprise" / "runtime" / "host.py"
            if not host_entry.is_file():
                self.store.release_lock(instance_id)
                _discard_bootstrap_failure(bootstrap_path, logs=logs)
                raise RuntimeServiceHostStartupError(exit_code=2, failure_category="host_entry_unavailable",
                                                     failure_stage="host_entry_check")
            executable = self.config.python_executable or bundled_python(self.config.app_root)
            arguments = [
                executable,
            ]
            if self.config.runtime_mode == "portable-release":
                arguments.extend(["-I", "-B"])
            arguments.extend([
                str(host_entry),
                "service-host",
                "--app-root",
                str(self.config.app_root),
                "--runtime-root",
                str(self.config.runtime_root),
                "--instance-id",
                instance_id,
                "--upstream-port",
                str(self.config.upstream_port),
                "--gateway-port",
                str(self.config.gateway_port),
                "--bootstrap-failure-path",
                str(bootstrap_path),
            ])
            if self.config.runtime_mode == "portable-release":
                arguments.extend(
                    [
                        "--runtime-mode",
                        "portable-release",
                        "--launch-context-identity",
                        str(self.config.launch_context_identity),
                    ]
                )
            if self.config.fixture_child_wrapper:
                arguments.append("--fixture-child-wrapper")
            # The pre-stop handoff capability check uses this same contract.
            # Select once; no retry can hide a Windows creation denial.
            creation_context = current_job_diagnostics()
            flags = host_creation_flags(creation_context)
            failure_stage = "service_host_create"
            creation_details = public_lifecycle_details({"creation_flags": flags, **creation_context})
            try:
                logs.write("launcher.log", "service_host_create_context", supervisor_instance_id=instance_id,
                           **creation_details)
            except OSError:
                pass
            host = subprocess.Popen(
                arguments,
                executable=windows_extended_process_path(str(executable)),
                cwd=windows_extended_process_path(self.config.app_root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                close_fds=True,
                shell=False,
            )
        except RuntimeServiceHostStartupError as exc:
            try:
                logs.write("launcher.log", "service_host_start_failed", code=exc.code,
                           supervisor_instance_id=instance_id,
                           **public_lifecycle_details({"failure_stage": failure_stage, **exc.public_details}))
            except OSError:
                pass
            raise
        except (OSError, RuntimeError) as exc:
            self.store.release_lock(instance_id)
            if bootstrap_path is not None:
                _discard_bootstrap_failure(bootstrap_path, logs=logs)
            details: dict[str, object] = {"failure_stage": failure_stage, **creation_details}
            details.update(public_lifecycle_details(getattr(exc, "public_details", None)))
            if isinstance(exc, OSError):
                if type(exc.errno) is int:
                    details["errno"] = exc.errno
                if type(getattr(exc, "winerror", None)) is int:
                    details["winerror"] = exc.winerror
            details = public_lifecycle_details(details)
            try:
                if logs is not None:
                    logs.write("launcher.log", "service_host_start_failed", code="RUNTIME_CONTROL_ERROR",
                               supervisor_instance_id=instance_id, **details)
            except OSError:
                pass
            raise RuntimeControlError("runtime service host could not be started", public_details=details) from exc
        deadline = time.monotonic() + wait_seconds
        current = snapshot
        started = deadline - wait_seconds
        while time.monotonic() < deadline or receipt_scan_progress(
            logs.root, instance_id, started, time.monotonic()
        ):
            current = inspect_runtime(self.config)
            state = current.get("runtime_state")
            if (
                current["state"] == "healthy"
                and type(state) is dict
                and state.get("supervisor_instance_id") == instance_id
                and current.get("supervisor_identity_current") is True
                and (
                    self.config.runtime_mode != "portable-release"
                    or type(current.get("readiness")) is dict
                    and current["readiness"].get("ready") is True
                )
            ):
                if bootstrap_path is not None:
                    _discard_bootstrap_failure(bootstrap_path, logs=logs)
                return {"result": "started", "status": current}
            host_exit_code = host.poll()
            if host_exit_code is not None:
                state_settled = self._finish_failed_start(instance_id, timed_out=False)
                diagnostics = _startup_failure_details(logs.root, instance_id, current, state_settled=state_settled)
                failure_category = (
                    _bootstrap_failure_category(bootstrap_path)
                    if bootstrap_path is not None
                    else "bootstrap_capture_unavailable"
                )
                if bootstrap_path is not None:
                    _discard_bootstrap_failure(bootstrap_path, logs=logs)
                try:
                    logs.write(
                        "launcher.log",
                        "service_host_bootstrap_failure",
                        failure_stage="service_host_readiness_wait",
                        supervisor_instance_id=instance_id,
                        host_exit_code=host_exit_code,
                        bootstrap_failure_category=failure_category,
                        startup_observation=_startup_observation(current, instance_id),
                        **diagnostics,
                    )
                except OSError:
                    pass
                raise RuntimeServiceHostStartupError(
                    exit_code=host_exit_code,
                    failure_category=failure_category,
                    diagnostics=diagnostics,
                )
            time.sleep(0.25)
        if host.poll() is None:
            self._stop_owned_start_host(host)
        state_settled = host.poll() is not None and self._finish_failed_start(instance_id, timed_out=True)
        if bootstrap_path is not None:
            _discard_bootstrap_failure(bootstrap_path, logs=logs)
        details = {"failure_stage": "service_host_readiness_wait",
                   **_startup_failure_details(logs.root, instance_id, current, state_settled=state_settled)}
        try:
            logs.write("launcher.log", "service_host_start_failed", code="RUNTIME_CONTROL_ERROR",
                       supervisor_instance_id=instance_id, startup_observation=_startup_observation(current, instance_id),
                       **details)
        except OSError:
            pass
        raise RuntimeControlError("runtime service host startup timed out", public_details=details)

    def _stop_is_fully_quiescent(self, snapshot: dict[str, Any]) -> bool:
        state = snapshot.get("runtime_state")
        lock = snapshot.get("lock")
        if self.config.runtime_mode == "portable-release" and (
            (state is None and os.path.lexists(self.store.state_path))
            or (lock is None and os.path.lexists(self.store.lock_path))
        ):
            return False
        if type(state) is dict and state.get("state") not in {"stopped", None}:
            return False
        upstream_listener, gateway_listener = _port_snapshots(self.config)
        if not _ports_are_confirmed_clear(upstream_listener, gateway_listener):
            return False
        if snapshot.get("supervisor_identity_current") or snapshot.get("owned_child_current"):
            return False
        if type(lock) is dict and lock.get("lock_phase") in {"reserved", "adopted"}:
            return False
        instance_id = state.get("supervisor_instance_id") if type(state) is dict else None
        if isinstance(instance_id, str) and instance_id and self.store.has_pending_control(
            instance_id, command="stop", pending_only=True
        ):
            return False
        if type(state) is dict and (
            state.get("active_control_command") == "stop"
            or state.get("stop_phase") not in {None, ""}
        ):
            return False
        return True

    def _wait_for_existing_stop(self, *, instance_id: str | None, wait_seconds: int) -> dict[str, Any]:
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            current = inspect_runtime(self.config)
            if self._stop_is_fully_quiescent(current):
                return {"result": "stopped", "joined_existing_stop": True, "status": current}
            disposition = current.get("start_disposition")
            if disposition in {"unresolved_port_occupant", "port_inspection_failed", "foreign_port_occupant"}:
                return {"result": disposition, "status": current}
            if isinstance(instance_id, str) and instance_id:
                state = current.get("runtime_state")
                active_id = state.get("active_control_request_id") if type(state) is dict else None
                if isinstance(active_id, str) and active_id:
                    ack = self.store.read_ack(active_id, instance_id=instance_id)
                    if ack is not None and ack.get("result") in {"foreign_port_occupant", "stop_incomplete"}:
                        return {"result": ack["result"], "ack": ack, "status": current}
            time.sleep(0.2)
        return {"result": "stop_in_progress", "status": inspect_runtime(self.config)}

    def send_command(self, command: str, *, wait_seconds: int = 60) -> dict[str, Any]:
        if command not in {"stop", "restart"}:
            raise RuntimeControlError("runtime command is invalid")
        snapshot = inspect_runtime(self.config)
        state = snapshot.get("runtime_state")
        disposition = snapshot.get("start_disposition")
        if command == "stop":
            if self._stop_is_fully_quiescent(snapshot):
                return {"result": "already_stopped", "status": snapshot}
            if type(state) is not dict:
                return {"result": str(disposition or "unresolved_port_occupant"), "status": snapshot}
            instance_id = state.get("supervisor_instance_id")
            if snapshot.get("state") == "stopped" or state.get("active_control_command") == "stop":
                return self._wait_for_existing_stop(
                    instance_id=instance_id if isinstance(instance_id, str) else None,
                    wait_seconds=wait_seconds,
                )
        elif not state or snapshot["state"] == "stopped":
            return {"result": "not_running", "status": snapshot}

        if self.config.runtime_mode == "portable-release":
            # Re-inspect immediately before publishing a command.  A valid
            # first snapshot cannot authorize a command after context/lock/
            # process ownership changes underneath the caller.
            verified = inspect_runtime(self.config)
            verified_state = verified.get("runtime_state")
            if verified.get("portable_ownership_valid") is not True:
                return {"result": "ownership_unavailable", "status": verified}
            if command == "restart" and verified.get("running_release_mismatch") is True:
                return {"result": "release_mismatch", "status": verified}
            if (
                type(state) is not dict
                or type(verified_state) is not dict
                or state.get("supervisor_instance_id") != verified_state.get("supervisor_instance_id")
                or state.get("state_generation") != verified_state.get("state_generation")
                or snapshot.get("launch_context_identity") != verified.get("launch_context_identity")
            ):
                return {"result": "ownership_unavailable", "status": verified}
            snapshot = verified
            state = verified_state

        instance_id = state.get("supervisor_instance_id") if type(state) is dict else None
        generation = state.get("state_generation") if type(state) is dict else None
        if (
            not isinstance(instance_id, str)
            or not instance_id
            or type(generation) is not int
            or generation < 0
            or not snapshot.get("supervisor_identity_current")
        ):
            return {"result": "ownership_unavailable", "status": snapshot}
        request_id = self.store.submit_command(
            command=command,
            supervisor_instance_id=instance_id,
            expected_state_generation=generation,
            launch_context_identity=snapshot.get("launch_context_identity")
            if self.config.runtime_mode == "portable-release"
            else None,
        )
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            ack = self.store.read_ack(request_id, instance_id=instance_id)
            if (
                ack is not None
                and self.config.runtime_mode == "portable-release"
                and ack.get("launch_context_identity") != snapshot.get("launch_context_identity")
            ):
                return {"result": "ownership_unavailable", "status": inspect_runtime(self.config)}
            if ack is not None:
                result = ack.get("result")
                if command == "restart" and result == "restarted":
                    current = inspect_runtime(self.config)
                    portable_ready = self.config.runtime_mode != "portable-release" or (
                        current.get("portable_ownership_valid") is True
                        and current.get("running_release_mismatch") is False
                        and type(current.get("readiness")) is dict
                        and current["readiness"].get("ready") is True
                    )
                    if (
                        current["state"] == "healthy"
                        and current.get("supervisor_identity_current")
                        and portable_ready
                    ):
                        self.store.remove_ack(request_id, instance_id=instance_id)
                        return {"result": "restarted", "ack": ack, "status": current}
                    if self.config.runtime_mode == "portable-release":
                        return {"result": "ownership_unavailable", "ack": ack, "status": current}
                if command == "stop" and result in {"stopped", "foreign_port_occupant", "unresolved_port_occupant", "stop_incomplete"}:
                    current = inspect_runtime(self.config)
                    if not current.get("supervisor_identity_current"):
                        final_ack = dict(ack)
                        final_ack["supervisor_exit_confirmed"] = True
                        self.store.remove_ack(request_id, instance_id=instance_id)
                        return {"result": result, "ack": final_ack, "status": current}
                if isinstance(result, str) and result.startswith("rejected_"):
                    self.store.remove_ack(request_id, instance_id=instance_id)
                    return {"result": result, "ack": ack, "status": inspect_runtime(self.config)}
            time.sleep(0.2)
        return {"result": "control_timeout", "status": inspect_runtime(self.config)}

    def send_update_handoff(self, job_id: str, *, wait_seconds: int = HANDOFF_CONTROL_SECONDS) -> dict[str, Any]:
        """Ask the owned supervisor to launch one fixed update worker."""
        if not isinstance(job_id, str) or len(job_id) != 32 or any(ch not in "0123456789abcdef" for ch in job_id):
            raise RuntimeControlError("runtime update job identifier is invalid")
        snapshot = inspect_runtime(self.config)
        state = snapshot.get("runtime_state")
        if (
            snapshot.get("portable_ownership_valid") is not True
            or snapshot.get("running_release_mismatch") is True
            or type(snapshot.get("readiness")) is not dict
            or snapshot["readiness"].get("ready") is not True
            or type(state) is not dict
        ):
            return {"result": "ownership_unavailable", "status": snapshot}
        instance_id = state.get("supervisor_instance_id")
        generation = state.get("state_generation")
        if not isinstance(instance_id, str) or type(generation) is not int:
            return {"result": "ownership_unavailable", "status": snapshot}
        verified = inspect_runtime(self.config)
        verified_state = verified.get("runtime_state")
        if (
            verified.get("portable_ownership_valid") is not True
            or verified.get("running_release_mismatch") is True
            or type(verified.get("readiness")) is not dict
            or verified["readiness"].get("ready") is not True
            or type(verified_state) is not dict
            or verified_state.get("supervisor_instance_id") != instance_id
            or verified_state.get("state_generation") != generation
            or verified.get("launch_context_identity") != snapshot.get("launch_context_identity")
        ):
            return {"result": "ownership_unavailable", "status": verified}
        request_id = self.store.submit_command(
            command="update-handoff",
            supervisor_instance_id=instance_id,
            expected_state_generation=generation,
            launch_context_identity=snapshot.get("launch_context_identity"),
            update_job_id=job_id,
        )
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            ack = self.store.read_ack(request_id, instance_id=instance_id)
            if ack is not None:
                result = ack.get("result")
                self.store.remove_ack(request_id, instance_id=instance_id)
                return {"result": result, "ack": ack, "status": inspect_runtime(self.config)}
            time.sleep(0.1)
        return {"result": "control_timeout", "status": inspect_runtime(self.config)}
