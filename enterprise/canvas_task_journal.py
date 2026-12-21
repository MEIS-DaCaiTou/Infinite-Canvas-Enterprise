"""Durable canvas task receipts and results for the single Upstream writer.

Each acknowledged task is atomically persisted before scheduling. We never
re-submit work on recovery: a provider may have accepted it before the local
process died. Incomplete records remain queryable with recovery_required=True.
Only task state/results are stored, not request payloads or provider settings.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from contextlib import closing
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

from enterprise.runtime import performance
from enterprise.paths import PathRootsError, _assert_no_reparse, _check_path_component


class TaskAlreadyExists(ValueError):
    pass


def _queue_active(record):
    return record.get("type") == "comfy" and not record.get("queue_release") and (
        record.get("status") in {"queued", "running"} or record.get("recovery_required")
    )


def _needs_recovery(record):
    from enterprise.accepted_task_recovery import recovery_candidate
    return record.get("status") in {"queued", "running"} or _queue_active(record) or recovery_candidate(record)


class CanvasTaskJournal:
    def __init__(self, root: Path):
        self.root = Path(root)
        if not self.root.is_absolute():
            raise ValueError("Canvas task root must be absolute")
        self._lock = threading.RLock()
        self._comfy_queue_index = None
        self._indexed = False
        self._grants = {}
        self._live = None
        self._image_tracking_warnings: dict[str, None] = {}

    def note_image_tracking_write_failure(self, task_id: str) -> None:
        """Keep a bounded, process-local notice when even the final write fails."""
        with self._lock:
            self._image_tracking_warnings[task_id] = None
            if len(self._image_tracking_warnings) > 256:
                self._image_tracking_warnings.pop(next(iter(self._image_tracking_warnings)))

    def with_tracking_warning(self, record: dict) -> dict:
        if record.get("type") != "online-image" or record.get("status") != "running":
            return record
        with self._lock:
            if record["id"] not in self._image_tracking_warnings:
                return record
        return {**record, "status": "failed", "recovery_required": True, "tracking_write_failed": True,
                "error_code": "PROVIDER_SUBMISSION_UNKNOWN",
                "error": "供应商已受理，但本地回执暂不可保存。请核对原任务及账单，不要直接重新提交。"}

    def _path(self, task_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", task_id):
            raise ValueError("Invalid canvas task identifier")
        path = self.root / (task_id + ".json")
        try:
            _assert_no_reparse(path, "CANVAS_TASK_RECORD")
        except PathRootsError as exc:
            if exc.code != "PATH_LSTAT_FAILED":
                raise
            raise OSError("Canvas task storage is temporarily inaccessible") from exc
        return path

    def _index_path(self):
        # Keep SQLite side files outside the directory whose generation we track.
        path = self.root / ".startup" / "active-v1.sqlite"
        _assert_no_reparse(path, "CANVAS_TASK_RECORD")
        return path

    def _generation(self):
        st = self.root.stat()
        return f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}"

    def _load_active(self):
        try:
            path = self._index_path()
            if not path.is_file():
                return None
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    return None
                if db.execute("SELECT generation FROM snapshot").fetchall() != [(self._generation(),)]:
                    return None
                ids = [row[0] for row in db.execute("SELECT id FROM active ORDER BY id")]
                if all(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,160}", key) for key in ids):
                    return ids
        except (OSError, sqlite3.Error, PathRootsError):
            logging.getLogger(__name__).warning("Rebuilding unavailable task startup index")
        return None

    def _publish_active(self, ids):
        path = self._index_path()
        path.parent.mkdir(exist_ok=True)
        temporary = path.with_name(uuid.uuid4().hex + ".tmp")
        try:
            with closing(sqlite3.connect(temporary)) as db, db:
                db.execute("CREATE TABLE active(id TEXT PRIMARY KEY)")
                db.execute("CREATE TABLE snapshot(generation TEXT NOT NULL)")
                db.executemany("INSERT INTO active VALUES (?)", ((key,) for key in ids))
                db.execute("INSERT INTO snapshot VALUES (?)", (self._generation(),))
            os.replace(temporary, path)
            self._indexed = True
        finally:
            temporary.unlink(missing_ok=True)

    def _update_active(self, record, previous, retired):
        # The JSON rename is authoritative. A crash before COMMIT leaves a
        # generation mismatch, so the next start takes the legacy scan.
        with closing(sqlite3.connect(self._index_path(), timeout=1)) as db, db:
            if db.execute("UPDATE snapshot SET generation=? WHERE generation=?",
                          (self._generation(), previous)).rowcount != 1:
                self._indexed = False
                return
            if retired:
                db.execute("DELETE FROM active WHERE id=?", (retired,))
            if _needs_recovery(record) or self._last_grant(record):
                db.execute("INSERT OR IGNORE INTO active VALUES (?)", (record["id"],))
            else:
                db.execute("DELETE FROM active WHERE id=?", (record["id"],))

    def _last_grant(self, record):
        queue = record.get("comfy_queue") or {}
        key = (queue.get("backend"), record.get("enterprise_user_id"))
        return self._grants.get(key, (0, None))[1] == record["id"]

    def _remember_grant(self, record, rows):
        # Fair scheduling needs only the latest completed grant per user/backend.
        queue = record.get("comfy_queue") or {}
        when = queue.get("dispatched_at")
        if not when or _queue_active(record):
            return None
        key = (queue.get("backend"), record.get("enterprise_user_id"))
        stamp, old = self._grants.get(key, (0, None))
        if when <= stamp:
            return None
        self._grants[key] = (when, record["id"])
        rows.pop(old, None)
        return old

    def _write(self, record: dict) -> None:
        path = self._path(record["id"])
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path(record["id"])
        previous = self._generation() if self._indexed else None
        temporary = self.root / f".{record['id']}.{uuid.uuid4().hex}.tmp"
        try:
            # Exclusive temp creation + atomic replacement means readers and
            # file-level backups see a complete old or new JSON record.
            with temporary.open("x", encoding="utf-8") as stream:
                json.dump(record, stream, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            self._path(record["id"])
            os.replace(temporary, path)
            if self._live is not None:
                self._live.add(record["id"])
            retired = None
            if self._comfy_queue_index is not None and record.get('type') == 'comfy':
                retired = self._remember_grant(record, self._comfy_queue_index)
                if _queue_active(record) or self._last_grant(record):
                    self._comfy_queue_index[record["id"]] = self._queue_projection(record)
                else:
                    self._comfy_queue_index.pop(record["id"], None)
            if self._indexed:
                try:
                    self._update_active(record, previous, retired)
                except (OSError, sqlite3.Error, PathRootsError):
                    self._indexed = False
                    logging.getLogger(__name__).warning("Task index stale, rebuild on next start")
        finally:
            temporary.unlink(missing_ok=True)

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            return self._read_record(self._path(task_id), task_id)

    @staticmethod
    def _read_record(path, task_id):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(data, dict) or data.get("id") != task_id or data.get("journal_version") != 1:
            raise ValueError("Invalid canvas task record")
        for field in ("result", "comfy_receipt", "comfy_queue", "reconciliation", "auto_recovery"):
            if data.get(field) is not None and not isinstance(data[field], dict):
                raise ValueError(f"Invalid canvas task field: {field}")
        receipts = data.get("provider_receipts")
        if receipts is not None and (not isinstance(receipts, list) or any(
            not isinstance(item, dict)
            or item.get("state") is not None and not isinstance(item["state"], str)
            or item.get("result") is not None and not isinstance(item["result"], dict)
            for item in receipts
        )):
            raise ValueError("Invalid canvas task provider receipts")
        if data.get("status") is not None and not isinstance(data["status"], str):
            raise ValueError("Invalid canvas task status")
        return data

    def _scan_records(self, counts: dict | None = None, *, ids=None, entries=None, review=None):
        _assert_no_reparse(self.root, "CANVAS_TASK_ROOT")
        # An absent directory is a new journal. An existing directory we
        # cannot enumerate must fail the startup check, including on 3.14.
        try:
            paths = ((Path(e.path) for e in entries) if entries is not None else
                     self.root.iterdir() if ids is None else (self._path(key) for key in ids))
        except FileNotFoundError:
            return
        def read_child(path):
            try:
                # The scan already checked every ancestor. Still reject linked
                # entries individually, and validate identity before dispatch.
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", path.stem):
                    raise ValueError("Invalid canvas task identifier")
                if not _check_path_component(path, "CANVAS_TASK_RECORD"):
                    raise FileNotFoundError
                record = self._read_record(path, path.stem)
                return record, None if record is not None else "unreadable"
            except (OSError, ValueError, PathRootsError) as exc:
                inaccessible = isinstance(exc, OSError) or getattr(exc, "code", "") == "PATH_LSTAT_FAILED"
                return None, "unreadable" if inaccessible else "corrupt"

        files = (path for path in paths if path.match("*.json"))
        # Only reads overlap. The background pass does not hold the writer lock.
        # Bound outstanding results even for a large directory of terminal jobs.
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = pool.map(lambda path: (path, read_child(path)), files, buffersize=16)
            for path, (record, reason) in results:
                if counts is not None:
                    performance.observe("startup.receipts_seen", 0)
                    if reason:
                        if reason == "corrupt" and review is not None and re.fullmatch(r"[A-Za-z0-9_-]{1,160}", path.stem):
                            try:
                                if self._path(path.stem) == path:
                                    review.add(path.stem)
                            except (PathRootsError, OSError):
                                pass
                        counts[reason] = counts.get(reason, 0) + 1
                        if counts[reason] <= 5:
                            logging.getLogger(__name__).warning(
                                "Canvas task record requires review: %r (%s)", path.name, reason,
                            )
                if record is not None:
                    yield record

    def get_for_display(self, task_id: str) -> dict | None:
        record = self.get(task_id)
        return self.with_tracking_warning(record) if record is not None else None

    @staticmethod
    def _queue_projection(record):
        return deepcopy({key: record[key] for key in ('id', 'type', 'status', 'created_at', 'enterprise_user_id',
            'workflow_json', 'comfy_queue', 'comfy_receipt', 'recovery_required', 'dispatch_version',
            'dispatch_started_at', 'provider_receipts', 'queue_release') if key in record})

    def comfy_queue_records(self):
        """Rebuild once; normal queue ticks do not scan history or copy result bodies."""
        with self._lock:
            if self._comfy_queue_index is None:
                self._comfy_queue_index = {
                    record['id']: self._queue_projection(record)
                    for record in self._scan_records() if record.get('type') == 'comfy'
                }
            return deepcopy(list(self._comfy_queue_index.values()))

    def record_image_preparation(self, task_id, summary):
        with self._lock:
            record = self.get(task_id)
            if record and record.get('status') == 'running':
                self._write({**record, 'image_preparation': summary, 'updated_at': time.time()})

    def claim_comfy_dispatch(self, task_id):
        with self._lock:
            record = self.get(task_id)
            if not record or not pending_dispatch(record) or not record.get('comfy_queue'):
                return None
            record['comfy_queue']['dispatched_at'] = time.time()
            self._write(record)
            return record

    def attach_comfy_queue(self, task_id, backend):
        with self._lock:
            record = self.get(task_id)
            if record and record.get('type') == 'comfy' and pending_dispatch(record):
                self._write({**record, 'comfy_queue': {'backend': backend}})

    def create(self, record: dict) -> None:
        with self._lock:
            if self.get(record["id"]) is not None:
                raise TaskAlreadyExists("Canvas task already exists")
            self._write({**record, "journal_version": 1})

    def mark_running(self, task_id: str) -> bool:
        with self._lock:
            record = self.get(task_id)
            if record is None or record.get("status") != "queued":
                return False
            now = time.time()
            claimed = {**record, "status": "running", "updated_at": now}
            if record.get("dispatch_version") == 1:
                claimed["dispatch_started_at"] = now
            self._write(claimed)
            return True

    def release_comfy_slot(self, task_id: str, actor: str) -> dict:
        """Administrative quota decision; preserve the original failure/receipt."""
        with self._lock:
            record = self.get(task_id)
            if not record or record.get('type') != 'comfy':
                raise LookupError('任务不存在')
            if record.get('queue_release'):
                return record
            if record.get('status') != 'failed' or not record.get('recovery_required'):
                raise ValueError('只能释放已失败且仍待核对的旧任务；运行或排队任务请使用取消')
            record = {**record, 'queue_release': {'released_by': actor, 'released_at': time.time()}}
            self._write(record)
            return record

    def enable_dispatch(self, task_id: str) -> None:
        """Publish readiness only after private input and ownership are durable."""
        with self._lock:
            record = self.get(task_id)
            if not record or record.get("status") != "queued":
                raise ValueError("Canvas task is not queued")
            candidate = {**record, "dispatch_version": 1}
            if not pending_dispatch(candidate):
                raise ValueError("Canvas task has already started")
            self._write(candidate)

    def pending_dispatches(self) -> list[dict]:
        with self._lock:
            records = [record for record in self._scan_records() if pending_dispatch(record)]
            return sorted(records, key=lambda item: (item.get("created_at", 0), item["id"]))

    def reject_dispatch(self, task_id: str) -> None:
        with self._lock:
            record = self.get(task_id)
            if record and pending_dispatch(record):
                self._write({**record, "status": "failed", "recovery_required": False,
                    "error_code": "QUEUED_TASK_NOT_DISPATCHED",
                    "error": "待执行任务的输入、权限或原调用配置已变化/不可用，已停止执行；未重新生成，请核对后再发起新任务。",
                    "updated_at": time.time()})

    def finish(self, task_id: str, changes: dict, *, unwritten_image_receipts=None) -> None:
        with self._lock:
            record = self.get(task_id)
            if record and record.get("type") == "comfy" and record.get("status") == "cancelled":
                return
            if record is None or record.get("status") != "running":
                raise ValueError("Canvas task is not running")
            if unwritten_image_receipts:
                receipts = list(record["provider_receipts"])
                upstream_id = record.get("upstream_task_id")
                for index, receipt in unwritten_image_receipts.items():
                    previous = receipts[index]
                    if previous.get("state") in {"succeeded", "failed"}:
                        continue
                    if previous.get("upstream_task_id", receipt["upstream_task_id"]) != receipt["upstream_task_id"]:
                        raise ValueError("Provider task identity cannot change")
                    receipts[index] = {**previous, **receipt, "index": index}
                    upstream_id = upstream_id or receipt["upstream_task_id"]
                changes = {**changes, "provider_receipts": receipts, "upstream_task_id": upstream_id}
            self._write({**record, **changes, "id": task_id, "updated_at": time.time()})

    def record_comfy_cancellation(self, task_id: str, acknowledged: bool):
        with self._lock:
            record = self.get(task_id)
            if not record or record.get("type") != "comfy":
                raise ValueError("ComfyUI task unavailable")
            self._write({**record, "cancellation": {"acknowledged": acknowledged, "requested_at": time.time()},
                         "updated_at": time.time()})

    def confirm_comfy_cancelled(self, task_id: str):
        """Caller has verified an interruption receipt for this exact prompt ID."""
        with self._lock:
            record = self.get(task_id)
            if not record or record.get("type") != "comfy" or record.get("status") == "succeeded":
                return
            self._write({**record, "status": "cancelled", "error": "", "error_code": "COMFY_CANCELLED",
                         "recovery_required": False, "comfy_receipt": {**record.get("comfy_receipt", {}), "phase": "cancelled"},
                         "auto_recovery": {**record.get("auto_recovery", {}), "status": "complete", "next_query_at": None},
                         "updated_at": time.time()})

    def record_comfy(self, task_id: str, changes: dict) -> None:
        """Additive v1 receipt; immutable backend/prompt identity, no credentials or prompt text."""
        with self._lock:
            record = self.get(task_id)
            if not record or record.get("type") != "comfy" or record.get("status") != "running":
                raise ValueError("ComfyUI receipt is not writable")
            receipt = record.get("comfy_receipt") or {}
            for key in ("backend", "prompt_id"):
                if receipt.get(key) and changes.get(key, receipt[key]) != receipt[key]:
                    raise ValueError("ComfyUI task identity cannot change")
            self._write({**record, "comfy_receipt": {**receipt, **changes}, "updated_at": time.time()})

    def claim_comfy_query(self, task_id: str) -> dict | None:
        """Only resume accepted work; never turn a lost acceptance into a new POST."""
        with self._lock:
            record = self.get(task_id)
            if not record or record.get("type") != "comfy" or record.get("status") != "failed" or not record.get("recovery_required"):
                return None
            receipt = record.get("comfy_receipt") or {}
            if not receipt.get("prompt_id"):
                return None
            now = time.time()
            self._write({**record, "status": "running", "error": "", "error_code": "", "updated_at": now,
                         "reconciliation": {"count": (record.get("reconciliation") or {}).get("count", 0) + 1,
                                            "status": "querying", "started_at": now}})
            return receipt

    def record_reconciliation(self, task_id: str, status: str, error="") -> None:
        """Latest reconciliation fact and count; not a new generation attempt."""
        from enterprise.runtime.logging import redact_text
        with self._lock:
            record = self.get(task_id)
            if record is None:
                raise ValueError("Canvas task unavailable")
            previous = record.get("reconciliation") or {}
            query = {**previous, "status": status, "error": redact_text(error)[:1200]}
            if status == "querying":
                query = {"count": previous.get("count", 0) + 1, "status": status, "started_at": time.time()}
            else:
                query["finished_at"] = time.time()
            self._write({**record, "reconciliation": query, "updated_at": time.time()})

    def record_auto_recovery(self, task_id: str, changes: dict) -> None:
        """Additive scheduling facts; never alter accepted identity or task status."""
        from enterprise.runtime.logging import redact_text
        with self._lock:
            record = self.get(task_id)
            if record is None:
                raise ValueError("Canvas task unavailable")
            changes = {**changes, "updated_at": time.time()}
            if "reason" in changes:
                changes["reason"] = redact_text(changes["reason"])[:1200]
            self._write({**record, "auto_recovery": {**(record.get("auto_recovery") or {}), **changes}})

    def recovery_candidates(self) -> list[dict]:
        """Startup-only index rebuild; normal queries do not rescan the directory."""
        from enterprise.accepted_task_recovery import recovery_candidate
        with self._lock:
            return [record for record in self._scan_records() if recovery_candidate(record)]

    def record_image_request(self, task_id: str, index: int, changes: dict, *, recovering=False) -> None:
        return self.record_provider_request(task_id, index, changes, recovering=recovering)

    def record_provider_request(self, task_id: str, index: int, changes: dict, *, recovering=False) -> None:
        """Additive v1 receipt fields; no payloads or credentials are recorded."""
        with self._lock:
            record = self.get(task_id)
            required = "failed" if recovering else "running"
            if not record or record.get("type") not in {"online-image", "video", "llm"} or record.get("status") != required:
                raise ValueError("Canvas image receipt is not writable")
            receipts = list(record.get("provider_receipts") or [])
            if type(index) is not int or not 0 <= index < len(receipts):
                raise ValueError("Invalid image request index")
            previous = receipts[index]
            if previous.get("state") in {"succeeded", "failed"}:
                raise ValueError("Provider result is already terminal")
            for key in ("upstream_task_id", "query_endpoint"):
                if previous.get(key) and changes.get(key, previous[key]) != previous[key]:
                    raise ValueError("Provider task identity cannot change")
            receipts[index] = {**previous, **changes, "index": index}
            updates = {"provider_receipts": receipts}
            if changes.get("upstream_task_id") and not record.get("upstream_task_id"):
                updates["upstream_task_id"] = changes["upstream_task_id"]
            self._write({**record, **updates, "updated_at": time.time()})
            if record.get('billing_context'):
                from enterprise.task_credentials import project_record_costs
                project_record_costs({**record, **updates})

    def reopen_image_archives(self, task_id: str, indexes: list[int]) -> None:
        """Correct completed receipts whose bytes were never archived; never queue work."""
        with self._lock:
            record = self.get(task_id)
            if not record or record.get("type") != "online-image" or record.get("status") not in {"failed", "succeeded"}:
                raise ValueError("Canvas image archive is not recoverable")
            receipts = list(record.get("provider_receipts") or [])
            for index in indexes:
                if type(index) is not int or not 0 <= index < len(receipts) or receipts[index].get("state") != "succeeded":
                    raise ValueError("Invalid incomplete archive receipt")
                receipts[index] = {**receipts[index], "state": "unknown", "result": None}
            self._write({**record, "provider_receipts": receipts, "status": "failed", "result": None,
                         "recovery_required": True, "updated_at": time.time()})

    def finish_image_recovery(self, task_id: str, result: dict) -> None:
        return self.finish_provider_recovery(task_id, result)

    def finish_provider_recovery(self, task_id: str, result: dict) -> None:
        with self._lock:
            record = self.get(task_id)
            if not record or record.get("type") not in {"online-image", "video", "llm"} or record.get("status") != "failed":
                raise ValueError("Canvas provider task is not recoverable")
            succeeded = result["status"] == "succeeded"
            self._write({**record, "status": "succeeded" if succeeded else "failed",
                         "result": result, "error": "" if succeeded else result.get("message", ""),
                         "recovery_required": not succeeded, "updated_at": time.time()})

    def record_llm_result(self, task_id, value):
        """Received output only; preserve text if the following file archive is interrupted."""
        with self._lock:
            record = self.get(task_id)
            if not record or record.get("type") != "llm" or record.get("status") != "running":
                raise ValueError("Canvas text task is not running")
            self._write({**record, "llm_result":value, "updated_at":time.time()})

    @property
    def building_index(self):
        return self._live is not None

    def prepare_startup(self):
        """Bound the cold path. A missing index never means an empty queue."""
        with self._lock:
            ids = self._load_active()
            if ids is None:
                _assert_no_reparse(self.root, "CANVAS_TASK_ROOT")
                try:
                    with os.scandir(self.root) as entries:
                        for i, _ in enumerate(entries):
                            if i >= 128:
                                self._live = set()
                                self._indexed = False
                                self._comfy_queue_index = {}
                                return None
                except FileNotFoundError:
                    pass
            return self._restore(ids)

    def build_index(self, stop):
        # One Upstream writer. Stream old files without the writer lock. Only
        # keep candidates, then re-read their current values under the lock.
        candidates, errors, review = set(), {}, set()
        snapshot = CanvasTaskJournal(self.root)
        _assert_no_reparse(self.root, "CANVAS_TASK_ROOT")
        with os.scandir(self.root) as entries:
            def remaining():
                for entry in entries:
                    if stop.is_set():
                        break
                    yield entry

            n = 0
            for n, record in enumerate(self._scan_records(errors, entries=remaining(), review=review), 1):
                if n % 50000 == 0:
                    logging.getLogger(__name__).info("Legacy task indexing: %d receipts", n)
                if stop.is_set():
                    return None
                if _needs_recovery(record):
                    candidates.add(record["id"])
                if record.get("type") == "comfy":
                    snapshot._remember_grant(record, {})
        candidates.update(key for _, key in snapshot._grants.values())
        with self._lock:
            if stop.is_set():
                return None
            errors["legacy_scanned"] = n
            # Re-read malformed candidates under the lock. A concurrent repair
            # may already have made one valid, or it may now be a live task.
            errors["corrupt"] = errors.get("corrupt", 0) - len(review)
            candidates.update(review)
            candidates.update(self._live)
            result = self._restore(sorted(candidates), errors)
            self._live = None
            return result

    def recover_for_startup(self):
        with self._lock:
            return self._restore(self._load_active())

    def _restore(self, ids, errors=None):
        from enterprise.accepted_task_recovery import recovery_candidate

        accepted, pending, comfy = [], [], {}
        active = []
        valid_receipts = 0

        def collect(record):
            nonlocal valid_receipts
            valid_receipts += 1
            if _needs_recovery(record):
                active.append(record["id"])
            if live and record["id"] in live:
                return
            if recovery_candidate(record):
                accepted.append(record)
            if pending_dispatch(record):
                pending.append(record)
            if record.get("type") == "comfy":
                self._remember_grant(record, comfy)
                if _queue_active(record) or self._last_grant(record):
                    comfy[record["id"]] = self._queue_projection(record)

        with self._lock:
            self._indexed = False
            self._grants.clear()
            live = set(self._live or ())
            review = set()
            counts = self.recover(observe_record=collect, ids=ids, live=live, review=review)
            for key, value in (errors or {}).items():
                counts[key] = counts.get(key, 0) + value
            active = sorted(set(active).union(comfy, review))
            if not counts.get("unreadable") and counts["corrupt"] == len(review):
                try:
                    if errors is None and ids is not None and ids == active and not counts["interrupted"]:
                        self._indexed = True
                    else:
                        self.root.mkdir(parents=True, exist_ok=True)
                        self._publish_active(active)
                except (OSError, sqlite3.Error, PathRootsError):
                    logging.getLogger(__name__).warning("Task startup index unavailable")
            logging.getLogger(__name__).info("Task recovery source=%s scanned=%d active=%d",
                                             "background" if errors is not None else "legacy" if ids is None else "index", valid_receipts, len(active))
            self._comfy_queue_index = comfy
        counts["valid_receipts"] = valid_receipts
        return counts, accepted, sorted(pending, key=lambda record: (record.get("created_at", 0), record["id"]))

    @performance.timed("startup.receipt_scan")
    def recover(self, *, observe_record=None, ids=None, live=None, review=None) -> dict:
        """Recover old receipts only. Never claim work created by this process."""
        counts = {"interrupted": 0, "corrupt": 0}
        with self._lock:
            for record in self._scan_records(counts, ids=ids, review=review):
                if live and record["id"] in live:
                    observe_record(record)
                    continue
                if record.get("status") in {"queued", "running"}:
                    if pending_dispatch(record):
                        counts["queued"] = counts.get("queued", 0) + 1
                    else:
                        record = {
                            **record, "status": "failed", "recovery_required": True,
                            "interrupted_status": record["status"],
                            "error_code": "runtime_interrupted",
                            "error": "服务重启中断了本地任务跟踪；请核对供应商结果后再决定是否重新提交。",
                            "updated_at": time.time(),
                        }
                        self._write(record)
                        counts["interrupted"] += 1
                if observe_record is not None:
                    observe_record(record)
        return counts


def pending_dispatch(record):
    """A durable claim fence, not an inference from missing upstream identity."""
    return bool(record and record.get("status") == "queued" and record.get("dispatch_version") == 1
        and not record.get("dispatch_started_at") and not record.get("comfy_receipt")
        and not record.get("upstream_task_id") and all(
            receipt.get("state") == "started" and not receipt.get("upstream_task_id")
            for receipt in record.get("provider_receipts") or []))


def create_task_receipt(journal: CanvasTaskJournal, record: dict, enterprise_user_id=None) -> None:
    """Commit owner mapping before dispatch, even if the gateway loses the reply.

The Upstream listener remains loopback-only. This identity is overwritten by
the authenticated gateway, not accepted from the public client unmodified.
No provider work may start if either the receipt or owner commit fails.
"""
    user_id = enterprise_user_id if isinstance(enterprise_user_id, str) else ""
    from enterprise.task_canvas_context import accepted_source
    record = {**record}
    source = accepted_source(record.pop('source', None), user_id, journal.root.parent / 'canvases')
    if source:
        record['source'] = source
    if user_id:
        from enterprise import db
        if db.get_user_by_id(user_id) is None:
            raise ValueError("Canvas task owner unavailable")
        journal.create({**record, "enterprise_user_id": user_id})
        db.record_canvas_image_task_owner(user_id, record["id"])
        db.record_task_owner(
            user_id, {"online-image": "canvas_image", "comfy": "canvas_comfy", "video": "canvas_video", "llm": "canvas_llm", "audio": "canvas_audio"}[record["type"]],
            record["id"], source="durable_canvas_task_receipt", status="queued",
        )
        if db.get_canvas_image_task_owner(record["id"]) != user_id:
            raise ValueError("Canvas task ownership conflict")
    else:
        journal.create(record)
