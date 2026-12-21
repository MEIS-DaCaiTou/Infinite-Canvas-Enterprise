"""History metadata only; authorization stays in Gateway, media is never deleted here."""
from concurrent.futures import Future
import sqlite3
import hashlib
from enterprise import history_sqlite as store
import json
from typing import Any, Mapping
import logging
from pathlib import Path
from threading import Condition
import time

from enterprise.local_json import atomic_write_json, document_lock, read_json
from enterprise.runtime import performance


PROTECTED_LOCAL_RESOURCE_PREFIXES = (
    "/assets/input/",
    "/assets/output/",
    "/assets/uploads/",
    "/assets/library/",
    "/output/",
)


def _history_timestamp_key(value: Any) -> str:
    if isinstance(value, (int, float)):
        return f"{float(value):.6f}"
    text = str(value or "").strip()
    try:
        return f"{float(text):.6f}"
    except ValueError:
        return text


def history_resource_urls(record: Any, found: list[str] | None = None) -> list[str]:
    found = found if found is not None else []
    if isinstance(record, str):
        from enterprise.media.paths import normalize_media_logical_url
        resource_url = normalize_media_logical_url(record, allow_input_shorthand=False)
        if resource_url.lower().startswith(PROTECTED_LOCAL_RESOURCE_PREFIXES) and resource_url not in found:
            found.append(resource_url)
    elif isinstance(record, dict):
        for child in record.values():
            history_resource_urls(child, found)
    elif isinstance(record, list):
        for child in record:
            history_resource_urls(child, found)
    return found


def history_id_for_record(record: Mapping[str, Any]) -> str:
    """Return a stable enterprise history identifier without rewriting history.json."""
    urls = history_resource_urls(record)
    identity = {
        "type": str(record.get("type") or "zimage"),
        "timestamp": _history_timestamp_key(record.get("timestamp")),
        "resource_url": urls[0] if urls else "",
        "task_id": str(record.get("task_id") or ""),
        "request_id": str(record.get("request_id") or ""),
        "prompt_id": str(record.get("prompt_id") or ""),
        "prompt": str(record.get("prompt") or ""),
        "model": str(record.get("model") or ""),
    }
    raw = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "hist_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class HistoryUnavailable(RuntimeError):
    pass


class HistoryDeleteDenied(RuntimeError):
    pass


def read_records(path):
    try:
        records = store.read(path) if store.enabled(path) else read_json(path)
    except FileNotFoundError:
        return []
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        raise HistoryUnavailable('历史记录暂不可读，原文件已保留；请检查权限或恢复有效备份。') from exc
    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise HistoryUnavailable('历史记录格式异常，原文件已保留；请检查或恢复有效备份。')
    return records


def append_record(path, record):
    """No implicit age/count eviction. Explicit retention policy is separate."""
    record.setdefault('timestamp', time.time())
    _prepend_records(path, [record])


def _pending_file(path):
    return Path(str(path) + '.pending')


def generation_candidates(path, load_committed):
    # The gateway can bind a completed task's owner even during a failed
    # replacement. Never expose pending rows in normal history queries.
    try:
        yield from read_records(_pending_file(path))
    except HistoryUnavailable:
        logging.warning("history_pending_unreadable")
    yield from load_committed()


def _history_failure(stage, exc, count):
    cause = exc.__cause__ or exc
    logging.warning("history_append_failed stage=%s error=%s code=%s batch=%d",
                    stage, type(cause).__name__, getattr(cause, "winerror", None) or
                    getattr(cause, "errno", None), count)


@performance.timed('history.commit')
def _prepend_records(path, records):
    """One durable, newest-first batch under the same lease as deletion.

    Only a history prepend can publish staged rows. An exact prefix means
    the previous process replaced the file but died before clearing the batch.
    """
    pending = _pending_file(path)
    stage = "lock"
    try:
        with document_lock(path):
            stage = "read_pending"
            staged = read_records(pending)
            if records:
                # Persist even when the main JSON is temporarily unreadable.
                staged = [*reversed(records), *staged]
                stage = "stage"
                atomic_write_json(pending, staged, indent=None)
            if staged:
                stage = "read_history"
                incremental = store.enabled(path)
                if incremental:
                    # Only an unacknowledged suffix can already be published.
                    size = len(staged) - len(records)
                    previous = store.read(path, size) if size else []
                else:
                    previous = read_records(path)
                # New arrivals may precede a batch published before a crash.
                # Compare whole rows, never just a timestamp or task id.
                if previous:
                    for index in range(len(records), len(staged)):
                        if staged[index] == previous[0] and staged[index:] == previous[:len(staged)-index]:
                            staged = staged[:index]
                            break
                if staged:
                    stage = "publish"
                    if incremental:
                        store.prepend(path, staged)
                    else:
                        atomic_write_json(path, [*staged, *previous], indent=None)
            stage = "ack"
            pending.unlink(missing_ok=True)
            return len(staged)
    except (sqlite3.Error, OSError, ValueError, TypeError, HistoryUnavailable) as exc:
        _history_failure(stage, exc, len(records))
        raise HistoryUnavailable('结果已生成，历史登记待核对，请保留结果，勿重复提交。') from exc


def recover_pending(path):
    """Retry local metadata only. A broken history must not prevent startup."""
    if not _pending_file(path).exists():
        return 0
    try:
        return _prepend_records(path, [])
    except HistoryUnavailable:
        return 0


class HistoryWriter:
    """Share a commit among writers already waiting on the same upstream file."""

    def __init__(self, path):
        self.path = path
        self._condition = Condition()
        self._writing = False
        self._pending = []

    def append(self, record):
        record.setdefault('timestamp', time.time())
        try:
            # Validate each record before it can affect any other completion.
            json.dumps(record, ensure_ascii=False, allow_nan=False).encode('utf-8')
        except (ValueError, TypeError) as exc:
            _history_failure("validate", exc, 1)
            raise HistoryUnavailable('历史记录格式异常，本条未写入；生成结果保留。') from exc

        result = Future()
        with self._condition:
            self._pending.append((record, result))
            with performance.measure("history.queue_wait"):
                self._condition.wait_for(lambda: result.done() or not self._writing)
            if result.done():
                return result.result()
            self._writing = True
            batch, self._pending = self._pending, []

        try:
            _prepend_records(self.path, [item for item, _ in batch])
        except BaseException as exc:
            for _, receipt in batch:
                receipt.set_exception(exc)
        else:
            for _, receipt in batch:
                receipt.set_result(None)
        finally:
            with self._condition:
                self._writing = False
                self._condition.notify_all()
        return result.result()


def timestamp_matches(value, requested):
    try:
        return abs(float(value) - float(requested)) < 0.001
    except (ValueError, TypeError):
        return str(value) == str(requested)


def delete_matching(path, timestamp, can_delete=None):
    """Select and recheck ownership inside the same lease used by appends."""
    try:
        with document_lock(path):
            # Reconcile before selection so a completed deletion cannot be replayed.
            if _pending_file(path).exists():
                _prepend_records(path, [])
            if store.enabled(path):
                return store.remove(path, timestamp, can_delete)
            records = read_records(path)
            matches = [r for r in records if timestamp_matches(r.get('timestamp', 0), timestamp)]
            if not matches:
                return []
            if can_delete is not None and not can_delete(matches):
                raise HistoryDeleteDenied('历史记录不存在或无权限访问')
            remaining = [r for r in records if not timestamp_matches(r.get('timestamp', 0), timestamp)]
            atomic_write_json(path, remaining, indent=None)
            return matches
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise HistoryUnavailable('历史记录删除未完成，原文件和素材保留；请检查磁盘和权限。') from exc
