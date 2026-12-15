"""Role-isolated, locally controlled supervision for the enterprise runtime."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .health import HealthResult, gateway_health, tcp_check, upstream_health
from .logging import RuntimeLogs, utc_now
from .ownership import (
    ProcessIdentity,
    inspect_port_listeners,
    portable_supervisor_command_identity,
    process_identity,
    same_process,
)
from .process import (
    CommandSpec,
    ManagedProcess,
    ProcessControlError,
    default_commands,
    exit_code_snapshot,
    force_stop,
    graceful_stop,
    start_process,
)
from .state import STARTUP_LOCK_GRACE_SECONDS, RuntimeStateError, RuntimeStateStore, initial_state
from .windows import JobObjectError, ProcessJob, current_job_diagnostics, process_in_any_job
from .handoff_lifecycle import HANDOFF_REQUEST_SECONDS, read_worker_ready, worker_creation_flags
from .handoff_commit import HandoffCommitGate
from .error_contract import public_lifecycle_details


ROLES = ("upstream", "gateway")
DEFAULT_BACKOFF_SECONDS = (1, 2, 5, 10, 30)


class RuntimeSupervisorError(RuntimeError):
    code = "RUNTIME_SUPERVISOR_ERROR"


class RuntimeStartBlocked(RuntimeSupervisorError):
    code = "RUNTIME_START_BLOCKED"


def _failure_category(error: Exception) -> str:
    """Return a stable, non-sensitive supervisor failure category."""
    if isinstance(error, RuntimeStateError):
        return "state_publication_failed"
    if isinstance(error, JobObjectError):
        return "job_object_failed"
    if isinstance(error, ProcessControlError):
        return "child_process_failed"
    if isinstance(error, RuntimeStartBlocked):
        return "startup_blocked"
    if isinstance(error, OSError):
        return "os_error"
    return "internal"


@dataclass(frozen=True)
class SupervisorConfig:
    app_root: Path
    runtime_root: Path
    mode: str
    # ENV-1B1B keeps control state under RUNTIME_ROOT while allowing durable
    # logs to live under the distinct LOG_ROOT.  None retains legacy test
    # fixtures and does not alter interpreter/entrypoint selection.
    log_root: Path | None = None
    upstream_port: int = 3001
    gateway_port: int = 8000
    startup_timeout_seconds: int = 60
    health_interval_seconds: int = 5
    health_failure_threshold: int = 3
    crash_window_seconds: int = 5 * 60
    max_abnormal_restarts: int = 5
    backoff_seconds: tuple[int, ...] = DEFAULT_BACKOFF_SECONDS
    log_max_bytes: int = 10 * 1024 * 1024
    log_backups: int = 5
    command_specs: dict[str, CommandSpec] | None = None
    secret_values: tuple[str, ...] = field(default=(), repr=False, compare=False)
    fixture_child_wrapper: bool = False
    runtime_mode: str = "development"
    release_id: str | None = None
    release_manifest_sha256: str | None = None
    release_payload_tree_sha256: str | None = None
    enterprise_commit: str | None = None
    enterprise_tree: str | None = None
    runtime_manifest_sha256: str | None = None
    startup_preflight_sha256: str | None = None
    launch_context_identity: str | None = None
    python_executable: str | None = None
    supervisor_command_identity: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in {"foreground", "service-host"}:
            raise ValueError("runtime mode is invalid")
        if self.runtime_mode not in {"development", "portable-release", "server"}:
            raise ValueError("runtime mode is invalid")
        portable_values = (
            self.release_id,
            self.release_manifest_sha256,
            self.release_payload_tree_sha256,
            self.enterprise_commit,
            self.enterprise_tree,
            self.runtime_manifest_sha256,
            self.startup_preflight_sha256,
            self.python_executable,
        )
        if self.runtime_mode == "portable-release" and any(not isinstance(value, str) or not value for value in portable_values):
            raise ValueError("portable runtime identity is incomplete")
        if self.supervisor_command_identity is not None and (
            not isinstance(self.supervisor_command_identity, str)
            or len(self.supervisor_command_identity) != 64
        ):
            raise ValueError("portable supervisor command identity is invalid")
        if self.runtime_mode != "portable-release" and any(
            value is not None for value in (*portable_values, self.launch_context_identity, self.supervisor_command_identity)
        ):
            raise ValueError("development runtime cannot carry portable identity")
        for name, value, minimum, maximum in (
            ("startup timeout", self.startup_timeout_seconds, 5, 300),
            ("health interval", self.health_interval_seconds, 1, 60),
            ("health failure threshold", self.health_failure_threshold, 1, 10),
            ("crash window", self.crash_window_seconds, 60, 3600),
            ("max restarts", self.max_abnormal_restarts, 1, 10),
        ):
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"{name} is outside its safe range")
        if not self.backoff_seconds or len(self.backoff_seconds) > 5 or any(
            type(value) is not int or not 1 <= value <= 30 for value in self.backoff_seconds
        ):
            raise ValueError("restart backoff is invalid")
        if self.command_specs is not None and set(self.command_specs) != set(ROLES):
            raise ValueError("runtime command roles are invalid")
        if any(not isinstance(value, str) or not value for value in self.secret_values):
            raise ValueError("runtime secret values are invalid")

    @property
    def host_style(self) -> str:
        return self.mode

    @property
    def runtime_identity(self) -> dict[str, str] | None:
        if self.runtime_mode != "portable-release":
            return None
        if not self.launch_context_identity:
            return None
        return {
            "portable_identity_schema": "env-1b1c-portable-runtime-identity-v2",
            "runtime_mode": self.runtime_mode,
            "release_id": str(self.release_id),
            "release_manifest_sha256": str(self.release_manifest_sha256),
            "release_payload_tree_sha256": str(self.release_payload_tree_sha256),
            "enterprise_commit": str(self.enterprise_commit),
            "enterprise_tree": str(self.enterprise_tree),
            "runtime_manifest_sha256": str(self.runtime_manifest_sha256),
            "startup_preflight_sha256": str(self.startup_preflight_sha256),
            "launch_context_identity": str(self.launch_context_identity),
        }


@dataclass
class RoleRuntime:
    role: str
    process: ManagedProcess | None = None
    state: str = "stopped"
    health: str = "unknown"
    health_failures: int = 0
    next_health_at: float = 0.0
    restart_count: int = 0
    restart_events: deque[float] = field(default_factory=deque)
    restart_at: float | None = None
    started_at_monotonic: float | None = None
    last_exit_code: int | None = None
    last_exit_at: str | None = None


RECEIPT_REBUILD_LIMIT = 30 * 60


def receipt_scan_progress(log_root, instance_id, started, now):
    """Allow slow recovery only while this generation is making progress."""
    if now - started >= RECEIPT_REBUILD_LIMIT or not re.fullmatch(r"[0-9a-f]{32}", instance_id):
        return False
    try:
        with (log_root / "upstream.stderr.log").open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 8192))
            tail = stream.read(8192).decode("utf8", "replace")
    except OSError:
        return False
    ticks = re.findall(rf"receipt_progress instance={instance_id} scanned=[1-9][0-9]* tick=([0-9]{{1,12}})\b", tail)
    return bool(ticks and started <= int(ticks[-1]) <= now and now - int(ticks[-1]) < 30)


class RuntimeSupervisor:
    """Own and supervise exactly two fixed child roles in one Windows Job."""

    def __init__(self, config: SupervisorConfig, *, instance_id: str | None = None) -> None:
        self.instance_id = instance_id or uuid.uuid4().hex
        if config.runtime_mode == "portable-release" and config.supervisor_command_identity is None:
            config = replace(
                config,
                supervisor_command_identity=portable_supervisor_command_identity(
                    app_root=config.app_root,
                    runtime_root=config.runtime_root,
                    instance_id=self.instance_id,
                    launch_context_identity=str(config.launch_context_identity),
                    python_executable=str(config.python_executable),
                    upstream_port=config.upstream_port,
                    gateway_port=config.gateway_port,
                ),
            )
        self.config = config
        self.store = RuntimeStateStore(config.runtime_root)
        if config.runtime_mode == "portable-release":
            from .portable import validate_portable_process_binding

            validate_portable_process_binding(
                app_root=config.app_root,
                runtime_root=config.runtime_root,
                instance_id=self.instance_id,
                expected_context_identity=str(config.launch_context_identity),
            )
        self.logs = RuntimeLogs(
            config.log_root or config.runtime_root,
            max_bytes=config.log_max_bytes,
            backups=config.log_backups,
            foreground=config.mode == "foreground",
            secret_values=config.secret_values,
        )
        self.commands = config.command_specs or default_commands(
            config.app_root,
            upstream_port=config.upstream_port,
            gateway_port=config.gateway_port,
            python_executable=config.python_executable,
            runtime_mode=config.runtime_mode,
            runtime_root=config.runtime_root,
            instance_id=self.instance_id,
            launch_context_identity=config.launch_context_identity,
            fixture_child_wrapper=config.fixture_child_wrapper,
        )
        identity = process_identity(os.getpid())
        if identity is None:
            raise RuntimeSupervisorError("supervisor identity is unavailable")
        if config.runtime_mode == "portable-release" and os.path.normcase(os.path.abspath(identity.executable)) != os.path.normcase(
            os.path.abspath(str(config.python_executable))
        ):
            raise RuntimeSupervisorError("portable supervisor executable identity mismatch")
        self.supervisor_identity = identity
        self.roles = {role: RoleRuntime(role=role) for role in ROLES}
        self.state = initial_state(
            instance_id=self.instance_id,
            supervisor=identity,
            mode=config.mode,
            runtime_mode=config.runtime_mode,
            runtime_identity=config.runtime_identity,
            supervisor_command_identity=config.supervisor_command_identity,
        )
        self._job: ProcessJob | None = None
        self._acquired = False
        self._stopping = False
        self._stop_request: dict[str, Any] | None = None
        self._restart_request: dict[str, Any] | None = None
        self._restart_in_progress: dict[str, Any] | None = None
        self._restart_before: dict[str, ProcessIdentity | None] = {}
        self._update_handoff_request: dict[str, Any] | None = None
        self._last_state_fingerprint: str | None = None
        self._wake = threading.Event()

    @staticmethod
    def _identity_from_state(value: object) -> ProcessIdentity | None:
        if type(value) is not dict:
            return None
        pid = value.get("pid")
        created = value.get("process_created_at")
        executable = value.get("executable")
        if type(pid) is not int or type(created) is not int or not isinstance(executable, str) or not executable:
            return None
        return ProcessIdentity(pid=pid, created_at=created, executable=executable)

    def _refresh_role_state(self, role: str) -> None:
        runtime = self.roles[role]
        payload = self.state[role]
        payload["state"] = runtime.state
        payload["health"] = runtime.health
        payload["restart_count"] = runtime.restart_count
        decimal, hexadecimal = exit_code_snapshot(runtime.last_exit_code)
        payload["last_exit_code_decimal"] = decimal
        payload["last_exit_code_hex"] = hexadecimal
        payload["last_exit_at"] = runtime.last_exit_at
        if runtime.process is None:
            payload["pid"] = None
            payload["process_created_at"] = None
            payload["executable"] = None
            return
        payload["pid"] = runtime.process.identity.pid
        payload["parent_pid"] = runtime.process.parent_pid
        payload["process_created_at"] = runtime.process.identity.created_at
        payload["executable"] = runtime.process.identity.executable

    def _overall_state(self) -> str:
        states = {runtime.state for runtime in self.roles.values()}
        if self._stopping:
            return "stopping"
        if "crash_loop" in states:
            return "crash_loop"
        if all(runtime.state == "healthy" for runtime in self.roles.values()):
            return "healthy"
        if "restarting" in states or self._restart_in_progress is not None:
            return "restarting"
        if "starting" in states:
            return "starting"
        if states == {"stopped"}:
            return "stopped"
        return "degraded"

    def _persist_state(self) -> None:
        for role in ROLES:
            self._refresh_role_state(role)
        self.state["state"] = self._overall_state()
        material_state = {key: value for key, value in self.state.items() if key not in {"state_generation", "updated_at"}}
        fingerprint = json.dumps(material_state, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        generation = self.state.get("state_generation")
        if self._last_state_fingerprint != fingerprint:
            self.state["state_generation"] = generation + 1 if type(generation) is int and generation >= 0 else 1
            self._last_state_fingerprint = fingerprint
        self.store.write_state(self.state)

    def _log(self, event: str, **fields: object) -> None:
        self.logs.write(
            "supervisor.log",
            event,
            supervisor_instance_id=self.instance_id,
            supervisor_pid=self.supervisor_identity.pid,
            state=self._overall_state(),
            **fields,
        )

    def _inspect_start_gate(self) -> str:
        """Classify state/ports without terminating any process."""
        existing = self.store.read_state()
        upstream_snapshot = inspect_port_listeners(self.config.upstream_port)
        gateway_snapshot = inspect_port_listeners(self.config.gateway_port)
        if upstream_snapshot.inspection_failed or gateway_snapshot.inspection_failed:
            return "port_inspection_failed"
        if upstream_snapshot.unresolved_listener_pids or gateway_snapshot.unresolved_listener_pids:
            return "unresolved_port_occupant"
        upstream = upstream_snapshot.resolved_identities
        gateway = gateway_snapshot.resolved_identities
        if not upstream_snapshot.has_listeners and not gateway_snapshot.has_listeners:
            if existing:
                if existing.get("state") == "stopped":
                    return "stale_runtime_state"
                state_upstream = self._identity_from_state(existing.get("upstream"))
                state_gateway = self._identity_from_state(existing.get("gateway"))
                supervisor = self._supervisor_identity_from_state(existing)
                if any(identity and same_process(identity, process_identity(identity.pid)) for identity in (state_upstream, state_gateway)):
                    return "owned_orphan_process"
                if supervisor and same_process(supervisor, process_identity(supervisor.pid)):
                    return "startup_in_progress"
                return "stale_runtime_state"
            return "stopped"
        if upstream_snapshot.has_listeners != gateway_snapshot.has_listeners:
            return "upstream_only" if upstream_snapshot.has_listeners else "gateway_only"
        if existing:
            state_upstream = self._identity_from_state(existing.get("upstream"))
            state_gateway = self._identity_from_state(existing.get("gateway"))
            supervisor = self._supervisor_identity_from_state(existing)
            if (
                state_upstream
                and state_gateway
                and supervisor
                and any(same_process(state_upstream, identity) for identity in upstream)
                and any(same_process(state_gateway, identity) for identity in gateway)
                and same_process(supervisor, process_identity(supervisor.pid))
            ):
                upstream_ok = upstream_health("127.0.0.1", self.config.upstream_port).ok
                gateway_result = gateway_health("127.0.0.1", self.config.gateway_port)
                return "complete_healthy_instance" if upstream_ok and gateway_result.ok else "complete_unhealthy_instance"
        return "foreign_port_occupant"

    @staticmethod
    def _supervisor_identity_from_state(state: object) -> ProcessIdentity | None:
        if type(state) is not dict:
            return None
        pid = state.get("supervisor_pid")
        created = state.get("supervisor_process_created_at")
        executable = state.get("supervisor_executable")
        if type(pid) is not int or type(created) is not int or not isinstance(executable, str) or not executable:
            return None
        return ProcessIdentity(pid=pid, created_at=created, executable=executable)

    def prepare_start(self) -> str:
        return self._inspect_start_gate()

    def _acquire(self) -> None:
        disposition = self.prepare_start()
        if disposition == "complete_healthy_instance":
            raise RuntimeStartBlocked("runtime service is already running")
        if disposition not in {"stopped", "stale_runtime_state"}:
            raise RuntimeStartBlocked(f"runtime start blocked: {disposition}")
        if self.config.mode == "service-host":
            lock = self.store.read_lock()
            owner = self.store.lock_owner_identity(lock)
            if owner is None or not self.store.adopt_lock(
                instance_id=self.instance_id,
                owner=owner,
                supervisor=self.supervisor_identity,
                expected_runtime_identity=self.config.runtime_identity,
                expected_supervisor_command_identity=self.config.supervisor_command_identity,
                grace_seconds=STARTUP_LOCK_GRACE_SECONDS,
            ):
                raise RuntimeStartBlocked("runtime startup reservation could not be adopted")
        elif not self.store.acquire_foreground_lock(instance_id=self.instance_id, supervisor=self.supervisor_identity):
            raise RuntimeStartBlocked("runtime startup is already in progress")
        try:
            self._job = ProcessJob()
            self._acquired = True
        except JobObjectError as exc:
            self.store.release_lock(self.instance_id)
            raise RuntimeSupervisorError("runtime process ownership is unavailable") from exc
        context = current_job_diagnostics()
        member_query = getattr(self._job, "contains_current_process", None)
        try:
            if callable(member_query):
                context["process_in_owned_runtime_job"] = member_query()
        except JobObjectError:
            context["owned_runtime_job_query_ok"] = False
        try:
            self._log("supervisor_job_context", **context)
        except OSError:
            pass

    def _control_path(self, prefix: str, role: str, suffix: str) -> Path:
        return self.config.runtime_root / "control" / f"{prefix}-{self.instance_id[:12]}-{role}.{suffix}"

    def _reconcile_owned_role_process(
        self,
        role: str,
        managed: ManagedProcess,
        *,
        force: bool,
        reason: str,
    ) -> dict[str, object]:
        """Retire one exact child generation and prove its role port is free."""

        forced_result: str | None = None
        ownership_verified = same_process(managed.identity, process_identity(managed.identity.pid))
        if managed.poll() is None:
            if not ownership_verified:
                return {
                    "replacement_safe": False,
                    "owned_process_released": False,
                    "port_release": "not_checked",
                    "forced_result": None,
                    "failure_category": "process_ownership_mismatch",
                }
            if not force:
                return {
                    "replacement_safe": False,
                    "owned_process_released": False,
                    "port_release": "not_checked",
                    "forced_result": None,
                    "failure_category": "owned_process_still_running",
                }
            try:
                forced_result = force_stop(managed)
            except ProcessControlError:
                return {
                    "replacement_safe": False,
                    "owned_process_released": False,
                    "port_release": "not_checked",
                    "forced_result": "ownership_or_stop_failed",
                    "failure_category": "owned_process_stop_failed",
                }
        else:
            managed.close_pumps()

        owned_process_released = not same_process(managed.identity, process_identity(managed.identity.pid))
        port_release, _foreign = self._wait_for_port_release(managed.spec.port, managed.identity)
        replacement_safe = owned_process_released and port_release == "released"
        failure_category = None if replacement_safe else (
            "owned_process_remaining" if not owned_process_released else port_release
        )
        self._log(
            "role_generation_reconciled",
            role=role,
            pid=managed.identity.pid,
            reason=reason,
            forced_result=forced_result,
            owned_process_released=owned_process_released,
            port_release=port_release,
            replacement_safe=replacement_safe,
            failure_category=failure_category,
        )
        return {
            "replacement_safe": replacement_safe,
            "owned_process_released": owned_process_released,
            "port_release": port_release,
            "forced_result": forced_result,
            "failure_category": failure_category,
        }

    def _start_role(self, role: str) -> None:
        runtime = self.roles[role]
        if self._stopping or runtime.state == "crash_loop" or runtime.process is not None:
            return
        # Every launch path must respect the scheduled backoff, including the
        # gateway bootstrap path in _tick (not just its deadline loop).
        if runtime.restart_at is not None and time.monotonic() < runtime.restart_at:
            return
        process: ManagedProcess | None = None
        try:
            process = start_process(
                self.commands[role],
                app_root=self.config.app_root,
                logs=self.logs,
                foreground=self.config.mode == "foreground",
                shutdown_file=self._control_path("child-stop", role, "request"),
                shutdown_marker=self._control_path("child-stop", role, "complete"),
            )
            if self.config.runtime_mode == "portable-release":
                expected = os.path.normcase(os.path.abspath(str(self.config.python_executable)))
                actual = os.path.normcase(os.path.abspath(process.identity.executable))
                if actual != expected:
                    raise ProcessControlError("portable child executable identity mismatch")
            if self._job is not None:
                self._job.add(process.process)
        except (ProcessControlError, JobObjectError) as exc:
            cleanup: dict[str, object] | None = None
            if process is not None:
                cleanup = self._reconcile_owned_role_process(
                    role,
                    process,
                    force=True,
                    reason="post_spawn_start_failure",
                )
            if cleanup is not None and cleanup.get("replacement_safe") is not True:
                if same_process(process.identity, process_identity(process.identity.pid)):
                    runtime.process = process
                runtime.state = "crash_loop"
                runtime.health = "failed"
                runtime.restart_at = None
                self._log(
                    "role_start_cleanup_failed",
                    role=role,
                    failure_category=cleanup.get("failure_category") or "start_cleanup_unproven",
                )
                return
            self._schedule_restart(role, reason="start_failure", exit_code=None)
            self._log("role_start_failed", role=role, failure_category=_failure_category(exc))
            return
        runtime.process = process
        runtime.state = "starting"
        runtime.health = "unknown"
        runtime.health_failures = 0
        runtime.restart_at = None
        runtime.started_at_monotonic = time.monotonic()
        runtime.next_health_at = runtime.started_at_monotonic
        self._log(
            "role_started",
            role=role,
            pid=process.identity.pid,
            parent_pid=process.parent_pid,
            process_created_at=process.identity.created_at,
            executable=process.identity.executable,
        )

    def _stop_role(self, role: str, *, reason: str) -> dict[str, object]:
        runtime = self.roles[role]
        managed = runtime.process
        runtime.restart_at = None
        if managed is None:
            runtime.state = "stopped"
            return {
                "role": role,
                "result": "already_stopped",
                "graceful_timeout": False,
                "pid": None,
                "replacement_safe": True,
                "owned_process_released": True,
                "port_release": "released",
            }
        try:
            result = graceful_stop(managed)
            timed_out = result == "graceful_timeout"
            marker_present = bool(managed.shutdown_marker and managed.shutdown_marker.is_file())
            reconciliation = self._reconcile_owned_role_process(
                role,
                managed,
                force=timed_out,
                reason=reason,
            )
            if reconciliation["owned_process_released"] is True:
                runtime.last_exit_code = managed.poll()
                runtime.last_exit_at = utc_now()
                runtime.process = None
                runtime.state = "stopped" if reconciliation["replacement_safe"] is True else "degraded"
                runtime.health = "unknown"
            else:
                runtime.state = "degraded"
                runtime.health = "failed"
            self._log(
                "role_stop_requested",
                role=role,
                pid=managed.identity.pid,
                stop_result=result,
                graceful_marker_present=marker_present,
                reason=reason,
            )
            return {
                "role": role,
                "result": result,
                "graceful_timeout": timed_out,
                "graceful_marker_present": marker_present,
                "pid": managed.identity.pid,
                **reconciliation,
            }
        except ProcessControlError:
            runtime.state = "degraded"
            self._log("role_stop_ownership_failed", role=role, failure_category="ownership")
            return {
                "role": role,
                "result": "ownership_failed",
                "graceful_timeout": False,
                "pid": managed.identity.pid,
                "replacement_safe": False,
                "owned_process_released": False,
                "port_release": "not_checked",
            }

    def _stop_children(self, *, reason: str) -> tuple[list[dict[str, object]], bool]:
        self._stopping = True
        self._persist_state()
        results = [self._stop_role(role, reason=reason) for role in ("gateway", "upstream")]
        job_termination_required = any(item.get("graceful_timeout") is True for item in results)
        if job_termination_required and self._job is not None:
            self._job.terminate()
            self._log("forced_job_termination", reason=reason, failure_category="graceful_timeout")
            # Some nested Windows Job configurations can report a successful
            # job termination while a direct child remains alive.  The saved
            # process identity lets us close that precise project child without
            # ever targeting a listener or an arbitrary PID.
            result_by_role = {str(item["role"]): item for item in results}
            for role in ROLES:
                runtime = self.roles[role]
                managed = runtime.process
                if managed is None:
                    continue
                reconciliation = self._reconcile_owned_role_process(
                    role,
                    managed,
                    force=True,
                    reason=f"{reason}_after_job_termination",
                )
                result_by_role[role].update(reconciliation)
                if reconciliation["owned_process_released"] is True:
                    runtime.last_exit_code = managed.poll()
                    runtime.last_exit_at = utc_now()
                    runtime.process = None
                    runtime.state = "stopped" if reconciliation["replacement_safe"] is True else "degraded"
                    runtime.health = "unknown"
        return results, job_termination_required

    def _schedule_restart(self, role: str, *, reason: str, exit_code: int | None) -> None:
        runtime = self.roles[role]
        if self._stopping:
            runtime.state = "stopped"
            return
        now = time.monotonic()
        runtime.restart_events.append(now)
        while runtime.restart_events and now - runtime.restart_events[0] > self.config.crash_window_seconds:
            runtime.restart_events.popleft()
        runtime.last_exit_code = exit_code
        runtime.last_exit_at = utc_now()
        runtime.restart_count += 1
        if len(runtime.restart_events) >= self.config.max_abnormal_restarts:
            runtime.state = "crash_loop"
            runtime.restart_at = None
            runtime.health = "failed"
            self.logs.crash_event(
                supervisor_instance_id=self.instance_id,
                role=role,
                crash_event_type="crash_loop",
                state="crash_loop",
                restart_count=runtime.restart_count,
                crash_window_seconds=self.config.crash_window_seconds,
                last_exit_code_decimal=exit_code_snapshot(exit_code)[0],
                last_exit_code_uint32_hex=exit_code_snapshot(exit_code)[1],
                failure_category=reason,
            )
            self._log("role_crash_loop", role=role, restart_count=runtime.restart_count, failure_category=reason)
            return
        delay = self.config.backoff_seconds[min(runtime.restart_count - 1, len(self.config.backoff_seconds) - 1)]
        runtime.restart_at = now + delay
        runtime.state = "restarting"
        runtime.health = "failed"
        self.logs.crash_event(
            supervisor_instance_id=self.instance_id,
            role=role,
            crash_event_type="restart_scheduled",
            state="restarting",
            restart_count=runtime.restart_count,
            backoff_seconds=delay,
            last_exit_code_decimal=exit_code_snapshot(exit_code)[0],
            last_exit_code_uint32_hex=exit_code_snapshot(exit_code)[1],
            failure_category=reason,
        )
        self._log("role_restart_scheduled", role=role, restart_count=runtime.restart_count, backoff_seconds=delay, failure_category=reason)

    def _record_exit(self, role: str, code: int) -> None:
        runtime = self.roles[role]
        managed = runtime.process
        if managed is not None:
            managed.close_pumps()
            runtime.process = None
        runtime.last_exit_code = code
        runtime.last_exit_at = utc_now()
        if self._stopping or (managed is not None and managed.graceful_stop_requested):
            runtime.state = "stopped"
            runtime.health = "unknown"
            return
        self._schedule_restart(role, reason="unexpected_exit", exit_code=code)

    def _health_for(self, role: str) -> HealthResult:
        runtime = self.roles[role]
        managed = runtime.process
        if managed is None:
            return HealthResult(False, "managed_process_missing")
        if managed.poll() is not None:
            return HealthResult(False, "managed_process_exited")
        actual = process_identity(managed.identity.pid)
        if not same_process(managed.identity, actual):
            return HealthResult(False, "managed_process_identity_mismatch")
        spec = self.commands[role]
        listeners = inspect_port_listeners(spec.port)
        if listeners.inspection_failed:
            application = (
                upstream_health(spec.host, spec.port)
                if role == "upstream"
                else gateway_health(spec.host, spec.port)
            )
            return HealthResult(
                False,
                "ownership_unverified" if application.ok else "ownership_unverified_http_unhealthy",
                application.status_code,
            )
        if listeners.unresolved_listener_pids:
            return HealthResult(False, "listener_identity_unresolved")
        if not listeners.has_listeners:
            return HealthResult(False, "listener_missing")
        if not any(same_process(managed.identity, item) for item in listeners.resolved_identities):
            return HealthResult(False, "listener_identity_mismatch")
        if any(not same_process(managed.identity, item) for item in listeners.resolved_identities):
            return HealthResult(False, "foreign_co_listener")
        return upstream_health(spec.host, spec.port) if role == "upstream" else gateway_health(spec.host, spec.port)

    def _check_role_health(self, role: str) -> None:
        runtime = self.roles[role]
        if runtime.process is None or runtime.state in {"crash_loop", "stopped", "restarting"}:
            return
        probe_started = time.monotonic()
        result = self._health_for(role)
        runtime.next_health_at = probe_started + self.config.health_interval_seconds
        self.logs.write(
            "health.log",
            "health_check",
            supervisor_instance_id=self.instance_id,
            role=role,
            pid=runtime.process.identity.pid,
            health_category=result.category,
            status_code=result.status_code,
            elapsed_ms=round((time.monotonic() - probe_started) * 1000, 1),
        )
        if result.ok:
            runtime.state = "healthy"
            runtime.health = "ok"
            runtime.health_failures = 0
            return
        if result.category == "ownership_unverified":
            # HTTP proves service availability, but without a listener identity
            # proof it is unsafe to stop or replace any process. Keep the exact
            # managed generation and recover automatically when inspection is
            # available again.
            runtime.state = "starting" if runtime.state == "starting" else "degraded"
            runtime.health = "ownership_unverified"
            runtime.health_failures = 0
            runtime.restart_at = None
            return
        if role == "gateway" and result.category in {"upstream_unavailable", "readiness_timeout"}:
            runtime.state = "starting" if runtime.state == "starting" else "degraded"
            runtime.health = result.category
            runtime.health_failures = 0
            return
        # Confirm actual listener loss sooner, retaining the configured
        # failure threshold and the gateway's independent probe schedule.
        if role == "upstream" and runtime.state != "starting" and result.category == "listener_missing":
            runtime.next_health_at = time.monotonic() + 1
        runtime.health = result.category
        runtime.health_failures += 1
        startup_expired = (
            runtime.state == "starting"
            and runtime.started_at_monotonic is not None
            and time.monotonic() - runtime.started_at_monotonic >= self.config.startup_timeout_seconds
        )
        if startup_expired and role == "upstream" and receipt_scan_progress(
            self.logs.root, self.instance_id, runtime.started_at_monotonic, time.monotonic()
        ):
            startup_expired = False
        # Startup has its own deadline. A role which has never become ready
        # must not consume the steady-state failure budget before that deadline.
        steady_state_failed = (
            runtime.state != "starting"
            and runtime.health_failures >= self.config.health_failure_threshold
        )
        if startup_expired or steady_state_failed:
            stop_result = self._stop_role(role, reason="health_failure")
            if stop_result.get("replacement_safe", True):
                self._schedule_restart(role, reason="startup_timeout" if startup_expired else "health_failure", exit_code=None)
            else:
                runtime.state = "degraded"
                runtime.health = "recovery_blocked"
                runtime.restart_at = None
                self._log(
                    "role_replacement_blocked",
                    role=role,
                    failure_category=stop_result.get("failure_category") or stop_result.get("port_release") or "cleanup_unproven",
                )

    def _ack(self, command: dict[str, Any], *, result: str, before: dict[str, Any], after: dict[str, Any]) -> None:
        self.store.write_ack(
            {
                "request_id": command["request_id"],
                "command": command["command"],
                "supervisor_instance_id": self.instance_id,
                "accepted_at": command["accepted_at"],
                "completed_at": utc_now(),
                "result": result,
                "before_generation": before["generation"],
                "after_generation": after["generation"],
                "upstream_before_pid": before["upstream_pid"],
                "upstream_after_pid": after["upstream_pid"],
                "gateway_before_pid": before["gateway_pid"],
                "gateway_after_pid": after["gateway_pid"],
                "upstream_before_process_created_at": before["upstream_process_created_at"],
                "upstream_after_process_created_at": after["upstream_process_created_at"],
                "gateway_before_process_created_at": before["gateway_process_created_at"],
                "gateway_after_process_created_at": after["gateway_process_created_at"],
                **(
                    {"launch_context_identity": self.config.launch_context_identity}
                    if self.config.runtime_mode == "portable-release"
                    else {}
                ),
                **after.get("stop_report", {}),
            }
        )

    def _command_snapshot(self) -> dict[str, Any]:
        return {
            "generation": self.state.get("state_generation", 0),
            "upstream_pid": self.roles["upstream"].process.identity.pid if self.roles["upstream"].process else None,
            "gateway_pid": self.roles["gateway"].process.identity.pid if self.roles["gateway"].process else None,
            "upstream_process_created_at": (
                self.roles["upstream"].process.identity.created_at if self.roles["upstream"].process else None
            ),
            "gateway_process_created_at": (
                self.roles["gateway"].process.identity.created_at if self.roles["gateway"].process else None
            ),
        }

    def _handle_commands(self) -> None:
        current_generation = self.state.get("state_generation", 0)
        for command in self.store.consume_commands(
            self.instance_id,
            expected_launch_context_identity=self.config.launch_context_identity
            if self.config.runtime_mode == "portable-release"
            else None,
        ):
            command["accepted_at"] = utc_now()
            expected = command.get("expected_state_generation")
            if type(expected) is not int or expected != current_generation:
                before = self._command_snapshot()
                self._ack(command, result="rejected_stale_generation", before=before, after=before)
                continue
            value = command["command"]
            self._log("control_command_accepted", command=value, request_id=command["request_id"])
            if value == "stop":
                if self._stop_request is None:
                    self._stop_request = command
                    self._stopping = True
                    self.state["active_control_request"] = command["request_id"]
                    self.state["active_control_command"] = "stop"
                    self.state["active_control_request_id"] = command["request_id"]
                    self.state["stop_phase"] = "requested"
                    self._persist_state()
            elif value == "restart" and self._restart_request is None and self._restart_in_progress is None:
                self._restart_request = command
            elif (
                value == "update-handoff"
                and self._update_handoff_request is None
                and self._restart_request is None
                and self._restart_in_progress is None
                and self._stop_request is None
            ):
                self._update_handoff_request = command
            else:
                before = self._command_snapshot()
                self._ack(command, result="rejected_busy", before=before, after=before)

    def _perform_update_handoff(self) -> None:
        request = self._update_handoff_request
        self._update_handoff_request = None
        if request is None:
            return
        before = self._command_snapshot()
        job_id = request.get("update_job_id")
        worker = self.config.app_root / "enterprise" / "ops" / "update" / "handoff.py"
        python = Path(str(self.config.python_executable or ""))
        if (
            self.config.runtime_mode != "portable-release"
            or not isinstance(job_id, str)
            or not worker.is_file()
            or not python.is_file()
        ):
            self._safe_handoff_ack(request, result="update_handoff_rejected", before=before, after=before)
            return
        reservation = self._handoff_reservation(job_id, request)
        if reservation is None:
            self._safe_handoff_ack(request, result="update_handoff_rejected", before=before, after=before)
            return
        try:
            updater = self._select_handoff_updater(job_id)
        except Exception:
            self._safe_handoff_ack(request, result="update_handoff_updater_rejected", before=before, after=before)
            return
        updater_binding = updater.readiness_binding if updater is not None else None
        worker_root = self.config.app_root
        extra_arguments = []
        if updater is not None:
            python, worker, worker_root = updater.python, updater.worker, updater.app_root
            extra_arguments = ["--source-release-id", self.config.app_root.name]
        source_identity = self.supervisor_identity
        try:
            source_valid = same_process(source_identity, process_identity(source_identity.pid))
        except OSError:
            source_valid = False
        if not source_valid:
            self._safe_handoff_ack(request, result="update_handoff_rejected", before=before, after=before)
            return
        environment = dict(os.environ)
        for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONINSPECT"):
            environment.pop(name, None)
        environment["PYTHONNOUSERSITE"] = "1"
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        creation_context = current_job_diagnostics()
        if os.name == "nt" and creation_context.get("job_query_ok") is not True:
            self._safe_handoff_ack(request, result="update_handoff_job_blocked", before=before, after=before)
            return
        creationflags = worker_creation_flags(creation_context)
        try:
            try:
                self._log("update_handoff_create_context", creation_flags=creationflags, **creation_context)
            except OSError:
                pass
            process = subprocess.Popen(
                [str(python), "-I", "-B", str(worker), "--job-id", job_id,
                 "--source-pid", str(source_identity.pid),
                 "--source-created-at", str(source_identity.created_at),
                 "--source-executable", str(source_identity.executable), *extra_arguments],
                cwd=str(worker_root),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=creationflags,
                shell=False,
            )
        except OSError as exc:
            try:
                self._log("update_handoff_create_failed", **public_lifecycle_details({
                    "creation_flags": creationflags, **creation_context,
                    "errno": exc.errno, "winerror": getattr(exc, "winerror", None)}))
            except OSError:
                pass
            restrictive_job = (creation_context.get("process_in_job") is True
                               and creation_context.get("job_query_ok") is True
                               and type(creation_context.get("job_limit_flags")) is int
                               and not creation_context["job_limit_flags"] & (0x0800 | 0x1000))
            result = ("update_handoff_job_blocked" if restrictive_job and getattr(exc, "winerror", None) == 5
                      else "update_handoff_failed")
            self._safe_handoff_ack(request, result=result, before=before, after=before)
            return
        try:
            identity = process_identity(process.pid)
            identity_valid = (process.poll() is None and identity is not None
                              and os.path.normcase(identity.executable) == os.path.normcase(str(python)))
        except OSError:
            identity_valid = False
        if not identity_valid:
            self._reject_update_worker(request, process, before, "update_handoff_failed")
            return
        try:
            worker_in_job = process_in_any_job(process)
            independent = self._job is not None and self._job.contains_process(process) is False
        except (OSError, JobObjectError):
            independent = None
        if independent is not True:
            # The worker waits for this supervisor's lock to disappear, so it
            # cannot migrate before this proof. Use only its original handle.
            try:
                self._log("update_handoff_job_blocked", job_query_ok=independent is not None,
                          **({"worker_process_in_job": worker_in_job} if independent is not None else {}))
            except OSError:
                pass
            self._reject_update_worker(request, process, before, "update_handoff_job_blocked")
            return
        if not read_worker_ready(process, job_id, source_identity, identity,
                                 updater_binding=updater_binding):
            failure = getattr(process, "handoff_ready_failure", None)
            if type(failure) is dict:
                try:
                    # read_worker_ready exposes only its fixed diagnostic
                    # whitelist, never exception text, paths or environment.
                    self._log("update_handoff_readiness_rejected", **failure)
                except OSError:
                    pass
            self._reject_update_worker(request, process, before, "update_handoff_job_blocked")
            return
        # Readiness is bound to the original pipe/identities, and is not a
        # durable permission to stop a source after cancellation or timeout.
        try:
            still_valid = (process.poll() is None and same_process(identity, process_identity(process.pid))
                           and self._handoff_reservation(job_id, request) == reservation
                           and self._handoff_binding_matches(job_id, updater_binding))
        except OSError:
            still_valid = False
        if not still_valid:
            self._reject_update_worker(request, process, before, "update_handoff_rejected",
                                       probe_cleanup_confirmed=True)
            return
        try:
            self._log("update_handoff_independence_verified", worker_process_in_job=worker_in_job,
                      worker_not_in_source_job=True, host_creation_verified=True, host_cleanup_confirmed=True)
            if updater_binding is not None:
                self._log("update_handoff_updater_verified", update_job_id=job_id,
                          updater_execution=updater_binding)
        except OSError:
            self._reject_update_worker(request, process, before, "update_handoff_failed",
                                       probe_cleanup_confirmed=True)
            return
        commit_arguments = {"updater_binding": updater_binding} if updater_binding is not None else {}
        if not self._commit_update_handoff(job_id, request, reservation, process, identity, **commit_arguments):
            self._reject_update_worker(request, process, before, "update_handoff_cleanup_unconfirmed",
                                       probe_cleanup_confirmed=True)
            return
        # Durable acceptance is the point of no return. Lost ACK/log I/O may
        # not undo it or kill the worker; API timeout reads the same commit.
        try:
            after = self._command_snapshot()
            after["update_worker_pid"] = process.pid
            self._ack(request, result="update_handoff_started", before=before, after=after)
            self._log("update_handoff_started", request_id=request["request_id"], update_job_id=job_id)
        except Exception:
            pass

    def _commit_update_handoff(self, job_id, request, reservation, process, identity, *, updater_binding=None):
        try:
            with HandoffCommitGate(job_id):
                if (process.poll() is not None or not same_process(identity, process_identity(process.pid))
                        or self._handoff_reservation(job_id, request) != reservation
                        or not self._handoff_binding_matches(job_id, updater_binding)):
                    return False
                self._handoff_store().commit_handoff(job_id, self.config.app_root.name, reservation)
                self._stopping = True
            return True
        except Exception:
            # Releasing a mutex must not revoke a successfully committed stop.
            return self._stopping is True

    def _select_handoff_updater(self, job_id):
        from enterprise.ops.update.updater import select_verified_updater
        store = self._handoff_store()
        return select_verified_updater(store.roots, store.read_plan(job_id), store.read_status(job_id))

    def _handoff_binding_matches(self, job_id, expected):
        if expected is None:
            return True  # Preserve the immutable legacy single-hop contract.
        from enterprise.ops.update.updater import sealed_updater_binding
        try:
            store = self._handoff_store()
            actual = sealed_updater_binding(store.read_plan(job_id), store.read_status(job_id))
            return actual == expected
        except Exception:
            return False

    def _handoff_store(self):
        from enterprise.paths import PortableRootInputs, derive_portable_path_roots
        from enterprise.runtime.portable import windows_local_app_data_known_folder
        from enterprise.ops.update.mvp import UpdateJobStore
        roots = derive_portable_path_roots(
            PortableRootInputs(self.config.app_root.parent.parent, windows_local_app_data_known_folder()),
            self.config.app_root.name,
        )
        return UpdateJobStore(roots)

    def _safe_handoff_ack(self, request, **fields):
        try:
            self._ack(request, **fields)
            return True
        except Exception:
            return False  # Uncommitted ACK errors may never tear down the source.

    def _handoff_reservation(self, job_id, request):
        """Reject late control work before it can stop a healthy source."""
        try:
            issued = datetime.fromisoformat(request["issued_at"].replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - issued).total_seconds()
            # Leave margin before the controller deadline for the ack;
            # this is an operation safety deadline, not an investigation limit.
            if issued.tzinfo is None or not 0 <= age < HANDOFF_REQUEST_SECONDS:
                return None
            return self._handoff_store().active_handoff_reservation(job_id, self.config.app_root.name)
        except Exception:
            return None

    def _reject_update_worker(self, request, process, before, result, *, probe_cleanup_confirmed=False) -> None:
        """Reap only the original Popen handle; uncertain cleanup blocks updates.

        The API persists RECOVERY_REQUIRED and retains the reservation when
        absence cannot be confirmed. The worker must respect that terminal
        state even if the source is subsequently stopped by the operator.
        """
        stopped = False
        try:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
            stopped = process.poll() is not None
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            self._log("update_handoff_worker_cleanup", worker_stop_confirmed=stopped)
        except OSError:
            pass
        if not stopped or probe_cleanup_confirmed is not True:
            result = "update_handoff_cleanup_unconfirmed"
        try:
            self._ack(request, result=result, before=before, after=before)
        except Exception:
            pass  # ACK I/O failure is not permission to stop the source.

    def _perform_restart(self) -> None:
        request = self._restart_request
        self._restart_request = None
        if request is None:
            return
        before = self._command_snapshot()
        self._restart_in_progress = request
        self._restart_before = {
            role: self.roles[role].process.identity if self.roles[role].process else None for role in ROLES
        }
        self._stopping = True
        child_results, _job_termination_required = self._stop_children(reason="explicit_restart")
        self._stopping = False
        if any(item.get("replacement_safe") is not True for item in child_results):
            after = self._command_snapshot()
            self._ack(request, result="restart_incomplete", before=before, after=after)
            self._restart_in_progress = None
            self._restart_before = {}
            self._log("explicit_restart_blocked", request_id=request["request_id"], failure_category="cleanup_unproven")
            return
        for runtime in self.roles.values():
            runtime.restart_events.clear()
            runtime.restart_count = 0
            runtime.restart_at = None
            runtime.state = "stopped"
            runtime.health = "unknown"
            runtime.process = None
        self._start_role("upstream")
        self._log("explicit_restart_started", request_id=request["request_id"])

    def _complete_restart_if_ready(self) -> None:
        command = self._restart_in_progress
        if command is None or self._overall_state() != "healthy":
            return
        current = {role: self.roles[role].process.identity if self.roles[role].process else None for role in ROLES}
        if any(current[role] is None or same_process(current[role], self._restart_before.get(role)) for role in ROLES):
            return
        before = {
            "generation": command.get("expected_state_generation", 0),
            "upstream_pid": self._restart_before["upstream"].pid if self._restart_before.get("upstream") else None,
            "gateway_pid": self._restart_before["gateway"].pid if self._restart_before.get("gateway") else None,
            "upstream_process_created_at": (
                self._restart_before["upstream"].created_at if self._restart_before.get("upstream") else None
            ),
            "gateway_process_created_at": (
                self._restart_before["gateway"].created_at if self._restart_before.get("gateway") else None
            ),
        }
        after = self._command_snapshot()
        self._ack(command, result="restarted", before=before, after=after)
        self._restart_in_progress = None
        self._restart_before = {}
        self._log("explicit_restart_completed", request_id=command["request_id"])

    def _tick(self) -> None:
        self._handle_commands()
        if self._stop_request is not None:
            self._persist_state()
            return
        if self._restart_request is not None and not self._stopping:
            self._perform_restart()
        if self._update_handoff_request is not None and not self._stopping:
            self._perform_update_handoff()
        for role in ROLES:
            runtime = self.roles[role]
            if runtime.process is not None:
                code = runtime.process.poll()
                if code is not None:
                    self._record_exit(role, code)
        now = time.monotonic()
        for role in ROLES:
            runtime = self.roles[role]
            if runtime.restart_at is not None and now >= runtime.restart_at:
                self._start_role(role)
        upstream = self.roles["upstream"]
        gateway = self.roles["gateway"]
        if (
            gateway.process is None
            and gateway.state == "stopped"
            and gateway.restart_at is None
            and upstream.state == "healthy"
        ):
            self._start_role("gateway")
        for role in ROLES:
            if now >= self.roles[role].next_health_at:
                self._check_role_health(role)
        self._persist_state()
        self._complete_restart_if_ready()

    def _wait_for_port_release(self, port: int, expected: ProcessIdentity | None) -> tuple[str, bool]:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            listeners = inspect_port_listeners(port)
            if listeners.inspection_failed:
                return "port_inspection_failed", True
            if listeners.unresolved_listener_pids:
                return "unresolved_port_occupant", True
            if not listeners.has_listeners:
                return "released", False
            if expected is None or all(not same_process(expected, item) for item in listeners.resolved_identities):
                return "foreign_port_occupant", True
            time.sleep(0.1)
        listeners = inspect_port_listeners(port)
        if listeners.inspection_failed:
            return "port_inspection_failed", True
        if listeners.unresolved_listener_pids:
            return "unresolved_port_occupant", True
        if not listeners.has_listeners:
            return "released", False
        if expected is None or all(not same_process(expected, item) for item in listeners.resolved_identities):
            return "foreign_port_occupant", True
        return "owned_listener_remaining", False

    def _finalize_stop(self, *, request: dict[str, Any] | None, reason: str) -> dict[str, Any]:
        before = self._command_snapshot()
        # Preserve the identities that were actually owned before requesting
        # shutdown.  Successful graceful shutdown clears ``runtime.process``;
        # using the post-stop state would turn a reused listener into a false
        # "released" result instead of the required foreign-listener result.
        expected = {
            role: self.roles[role].process.identity if self.roles[role].process is not None else None for role in ROLES
        }
        self._stopping = True
        self.state["stop_phase"] = "stopping_children"
        self._persist_state()
        child_results, job_termination_required = self._stop_children(reason=reason)
        self.state["stop_phase"] = "closing_job"
        self._persist_state()
        if self._job is not None:
            self._job.close()
            self._job = None
        self.state["stop_phase"] = "verifying_pids"
        self._persist_state()
        for role in ROLES:
            runtime = self.roles[role]
            if runtime.process is not None:
                runtime.last_exit_code = runtime.process.poll()
                runtime.last_exit_at = utc_now()
                runtime.process.close_pumps()
                runtime.process = None
            runtime.state = "stopped"
            runtime.health = "unknown"
            runtime.restart_at = None
        self.state["stop_phase"] = "verifying_ports"
        self._persist_state()
        upstream_release, upstream_foreign = self._wait_for_port_release(self.config.upstream_port, expected["upstream"])
        gateway_release, gateway_foreign = self._wait_for_port_release(self.config.gateway_port, expected["gateway"])
        owned_pid_release_complete = all(
            identity is None or not same_process(identity, process_identity(identity.pid)) for identity in expected.values()
        )
        report = {
            "child_stop_results": child_results,
            "job_termination_required": job_termination_required,
            "owned_pid_release_complete": owned_pid_release_complete,
            "supervisor_exit_confirmed": False,
            "upstream_port_release": upstream_release,
            "gateway_port_release": gateway_release,
            "foreign_listener_detected": upstream_foreign or gateway_foreign,
        }
        result = "foreign_port_occupant" if report["foreign_listener_detected"] else "stopped"
        if "unresolved_port_occupant" in {upstream_release, gateway_release}:
            result = "unresolved_port_occupant"
        elif "port_inspection_failed" in {upstream_release, gateway_release}:
            result = "stop_incomplete"
        if not owned_pid_release_complete or "owned_listener_remaining" in {upstream_release, gateway_release}:
            result = "stop_incomplete"
        self.state["stop_phase"] = "publishing_ack"
        self._persist_state()
        if request is not None:
            after = {**self._command_snapshot(), "stop_report": report}
            self._ack(request, result=result, before=before, after=after)
        self.state["stop_phase"] = "exiting_supervisor"
        self._persist_state()
        self._log("supervisor_stop_completed", reason=reason, result=result, **report)
        return report

    def _best_effort_failure_cleanup(self, reason: str) -> None:
        try:
            self._stopping = True
            self._finalize_stop(request=None, reason=reason)
        except Exception:
            try:
                if self._job is not None:
                    self._job.terminate()
                    self._job.close()
                    self._job = None
            except Exception:
                pass

    def run(self) -> int:
        return_code = 2
        try:
            self._acquire()
            self.logs.write("launcher.log", "service_host_started", supervisor_instance_id=self.instance_id, mode=self.config.mode)
            if self.config.runtime_mode == "portable-release":
                self._persist_state()
            self._start_role("upstream")
            if self.roles["upstream"].process is None:
                raise RuntimeSupervisorError("initial upstream child could not be started")
            while self._stop_request is None and not self._stopping:
                self._tick()
                self._wake.wait(timeout=0.2)
                self._wake.clear()
            self._finalize_stop(request=self._stop_request, reason="manual_stop")
            return_code = 0
        except KeyboardInterrupt:
            if self._acquired:
                self._best_effort_failure_cleanup("foreground_interrupt")
            return_code = 0
        except Exception as exc:
            try:
                self._log("supervisor_unhandled_failure", failure_category=_failure_category(exc))
            except Exception:
                pass
            if self._acquired:
                self._best_effort_failure_cleanup("supervisor_failure")
            return_code = 2
        finally:
            if self._job is not None:
                try:
                    self._job.close()
                except Exception:
                    pass
                self._job = None
            # The stop acknowledgement has already been durably published.
            # Leave a final stopped state without an active request while this
            # process is still alive; controllers still require the full
            # supervisor identity to disappear before reporting completion.
            self._stopping = False
            self.state["active_control_request"] = None
            self.state["active_control_command"] = None
            self.state["active_control_request_id"] = None
            self.state["stop_phase"] = None
            if self._acquired:
                try:
                    self._persist_state()
                except Exception:
                    pass
                self.store.release_lock(self.instance_id)
            try:
                self.logs.write("launcher.log", "service_host_stopped", supervisor_instance_id=self.instance_id, mode=self.config.mode)
            except Exception:
                pass
        return return_code

    def status_snapshot(self) -> dict[str, object]:
        state = self.store.read_state()
        disposition = self._inspect_start_gate()
        return {
            "schema_version": "runtime-supervisor-status-v1",
            "state": state.get("state") if state else "stopped",
            "start_disposition": disposition,
            "runtime_state": state,
            "upstream_tcp": tcp_check("127.0.0.1", self.config.upstream_port).snapshot(),
            "gateway_tcp": tcp_check("127.0.0.1", self.config.gateway_port).snapshot(),
            "upstream_health": upstream_health("127.0.0.1", self.config.upstream_port).snapshot(),
            "gateway_health": gateway_health("127.0.0.1", self.config.gateway_port).snapshot(),
        }
