"""Regression checks for retained staging, live target writes and disk leases."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import threading
from collections import namedtuple
from contextlib import closing, contextmanager

import pytest

from enterprise import db as edb
from enterprise.media import archive_stream as archive
from enterprise.policies import workspace_scope as ws_scope
from enterprise.tests.test_media_cas_v6_phase2 import env_v6_p2


def _update_session(env, session_id, *, status=None, expires_at=None):
    with closing(sqlite3.connect(env["db_path"])) as conn:
        if status is not None:
            conn.execute("UPDATE archive_import_sessions SET status = ? WHERE session_id = ?", (status, session_id))
        if expires_at is not None:
            conn.execute("UPDATE archive_import_sessions SET expires_at = ? WHERE session_id = ?", (expires_at, session_id))
        conn.commit()


def _upload(env, user, payload, filename="canvas.json"):
    session = archive.init_import_session(user, filename=filename, total_size=len(payload))
    for index in range(session["total_chunks"]):
        chunk = payload[index * session["chunk_size"]:(index + 1) * session["chunk_size"]]
        archive.write_import_chunk(user, session_id=session["session_id"], chunk_index=index,
                                   chunk_bytes=chunk, chunk_sha256=hashlib.sha256(chunk).hexdigest())
    return session


@pytest.mark.parametrize("status,expired", [("interrupted", False), ("committing", True)])
def test_retained_sessions_keep_concurrency_reservation(env_v6_p2, status, expired):
    env = env_v6_p2
    user = env["users"]["a"]
    session = archive.init_import_session(user, filename="a.zip", total_size=4096)
    _update_session(env, session["session_id"], status=status, expires_at=0 if expired else None)
    with pytest.raises(archive.ArchiveImportError) as caught:
        archive.init_import_session(user, filename="b.zip", total_size=4096)
    assert caught.value.code == "ARCHIVE_IMPORT_USER_CONCURRENCY_LIMIT"


def test_interrupted_sessions_keep_global_staging_bytes(env_v6_p2, monkeypatch):
    env = env_v6_p2
    monkeypatch.setenv("ICE_MIN_DISK_RESERVE_BYTES", "0")
    monkeypatch.setenv("ICE_MAX_CONCURRENT_IMPORTS_PER_USER", "3")
    usage = namedtuple("Usage", "total used free")(128 * 1024**2, 96 * 1024**2, 32 * 1024**2)
    session = archive.init_import_session(env["users"]["a"], filename="a.zip", total_size=5 * 1024**2,
                                          disk_usage_fn=lambda path: usage)
    _update_session(env, session["session_id"], status="interrupted")
    with pytest.raises(archive.ArchiveImportError) as caught:
        archive.init_import_session(env["users"]["a"], filename="b.zip", total_size=4 * 1024**2,
                                    disk_usage_fn=lambda path: usage)
    assert caught.value.code == "ARCHIVE_IMPORT_STAGING_QUOTA_EXCEEDED"


@pytest.mark.parametrize("cleanup_succeeds", [True, False])
def test_expired_staging_releases_quota_only_after_cleanup(env_v6_p2, monkeypatch, cleanup_succeeds):
    env = env_v6_p2
    user = env["users"]["a"]
    session = _upload(env, user, b"x" * 4096)
    sid = session["session_id"]
    staged = env["roots"].CACHE_ROOT / "archive_imports" / sid / "archive.zip"
    _update_session(env, sid, expires_at=0)
    if not cleanup_succeeds:
        monkeypatch.setattr(archive, "_safe_cleanup_staging", lambda *args: None)
        with pytest.raises(archive.ArchiveImportError) as caught:
            archive.init_import_session(user, filename="next.zip", total_size=4096)
        assert caught.value.code == "ARCHIVE_IMPORT_USER_CONCURRENCY_LIMIT"
        assert staged.is_file()
    else:
        new = archive.init_import_session(user, filename="next.zip", total_size=4096)
        assert new["status"] == "uploading"
        old = archive.get_import_session(user, session_id=sid)
        assert old["status"] == "aborted" and old["error_code"] == "ARCHIVE_IMPORT_EXPIRED"
        assert not staged.exists()


def test_cancel_keeps_intent_until_staging_cleanup_finishes(env_v6_p2, monkeypatch):
    env = env_v6_p2
    user = env["users"]["a"]
    session = _upload(env, user, b"fixture")
    sid = session["session_id"]
    staged = env["roots"].CACHE_ROOT / "archive_imports" / sid / "archive.zip"
    with monkeypatch.context() as lock:
        lock.setattr(archive, "_safe_cleanup_staging", lambda *args: None)
        code, state = archive.cancel_import_session(user, session_id=sid)
        assert code == 202 and state["status"] == "cancelling" and state["cancel_requested_at"]
        assert staged.is_file()
        assert archive.recover_archive_import_sessions_on_startup()["aborted_from_cancelling"] == 0
    assert archive.recover_archive_import_sessions_on_startup()["aborted_from_cancelling"] == 1
    state = archive.get_import_session(user, session_id=sid)
    assert state["status"] == "aborted" and state["cancel_requested_at"]
    assert not staged.exists()


def test_same_scope_readonly_project_cannot_receive_import(env_v6_p2):
    env = env_v6_p2
    with closing(sqlite3.connect(env["db_path"])) as conn:
        conn.execute("UPDATE department_members SET manager=1 WHERE user_id='u_a'")
        conn.commit()
    edb.record_project_owner("u_b", "private_b")
    ws_scope.set_project_scope("private_b", scope="personal", owner_user_id="u_b")
    user = env["users"]["a"]
    meta = ws_scope.get_project_scope("private_b")
    actor = ws_scope.resolve_actor_context(user)
    assert ws_scope.can_read(actor, meta)
    assert not ws_scope.can_write(actor, meta, action="append_archive")
    with pytest.raises(archive.ArchiveImportError) as caught:
        archive.init_import_session(user, filename="a.zip", total_size=4096, target_project_id="private_b")
    assert caught.value.code == "ARCHIVE_IMPORT_PROJECT_DENIED"


def test_idempotency_cannot_silently_reuse_another_target(env_v6_p2):
    env = env_v6_p2
    user = env["users"]["a"]
    for project in ("p1", "p2"):
        edb.record_project_owner("u_a", project)
        ws_scope.set_project_scope(project, scope="personal", owner_user_id="u_a")
    archive.init_import_session(user, filename="a.zip", total_size=4096, target_project_id="p1", idempotency_key="same")
    with pytest.raises(archive.ArchiveImportError) as caught:
        archive.init_import_session(user, filename="a.zip", total_size=4096, target_project_id="p2", idempotency_key="same")
    assert caught.value.code == "ARCHIVE_IMPORT_IDEMPOTENCY_CONFLICT"


def test_default_16mib_chunks_enforce_length_hash_and_duplicate_idempotency(env_v6_p2, monkeypatch):
    env = env_v6_p2
    user = env["users"]["a"]
    monkeypatch.delenv("ICE_ARCHIVE_CHUNK_BYTES", raising=False)
    session = archive.init_import_session(user, filename="large.zip", total_size=20 * 1024**2)
    sid = session["session_id"]
    assert session["chunk_size"] == 16 * 1024**2 and session["total_chunks"] == 2
    first, last = b"a" * (16 * 1024**2), b"b" * (4 * 1024**2)
    with pytest.raises(archive.ArchiveImportError) as caught:
        archive.write_import_chunk(user, session_id=sid, chunk_index=0, chunk_bytes=last,
                                   chunk_sha256=hashlib.sha256(last).hexdigest())
    assert caught.value.code == "ARCHIVE_CHUNK_SIZE_MISMATCH"
    with pytest.raises(archive.ArchiveImportError) as caught:
        archive.write_import_chunk(user, session_id=sid, chunk_index=0, chunk_bytes=first, chunk_sha256="0" * 64)
    assert caught.value.code == "ARCHIVE_CHUNK_CHECKSUM_MISMATCH"
    one = archive.write_import_chunk(user, session_id=sid, chunk_index=0, chunk_bytes=first,
                                     chunk_sha256=hashlib.sha256(first).hexdigest())
    usage = namedtuple("Usage", "total used free")(128 * 1024**3, 128 * 1024**3, 0)
    with monkeypatch.context() as low_disk:
        low_disk.setattr(archive, "_disk_usage", lambda path: usage)
        duplicate = archive.write_import_chunk(user, session_id=sid, chunk_index=0, chunk_bytes=first,
                                               chunk_sha256=hashlib.sha256(first).hexdigest())
    assert duplicate["received_chunks"] == one["received_chunks"] == [0]
    finished = archive.write_import_chunk(user, session_id=sid, chunk_index=1, chunk_bytes=last,
                                          chunk_sha256=hashlib.sha256(last).hexdigest())
    assert finished["received_chunks"] == [0, 1]
    staged = env["roots"].CACHE_ROOT / "archive_imports" / sid / "archive.zip"
    assert staged.stat().st_size == 20 * 1024**2


def test_commit_waits_for_inflight_chunk_replacement(env_v6_p2, monkeypatch):
    env = env_v6_p2
    user = env["users"]["a"]
    old = json.dumps({"title": "old", "nodes": [], "connections": []}).encode()
    new = old.replace(b"old", b"new")
    session = _upload(env, user, old)
    sid = session["session_id"]
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    original_budget = archive._archive_storage_write_budget
    failures = []

    @contextmanager
    def gated_budget(*args, **kwargs):
        with original_budget(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            yield

    monkeypatch.setattr(archive, "_archive_storage_write_budget", gated_budget)

    def replace_chunk():
        try:
            archive.write_import_chunk(user, session_id=sid, chunk_index=0,
                                       chunk_bytes=new, chunk_sha256=hashlib.sha256(new).hexdigest())
        except BaseException as exc:
            failures.append(exc)

    def commit():
        try:
            archive.commit_import_session(user, session_id=sid)
        except BaseException as exc:
            failures.append(exc)
        finally:
            returned.set()

    writer = threading.Thread(target=replace_chunk)
    committer = threading.Thread(target=commit)
    writer.start()
    assert entered.wait(5)
    committer.start()
    try:
        assert not returned.wait(0.15)
    finally:
        release.set()
        writer.join(5)
        committer.join(5)
    assert not failures
    with archive._WORKERS_LOCK:
        worker = archive._ACTIVE_COMMIT_WORKERS.get(sid)
    if worker is not None:
        assert worker.done_event.wait(5)
    result = archive.get_import_session(user, session_id=sid)
    assert result["status"] == "completed"
    path = env["roots"].DATA_ROOT / "canvases" / (result["result_canvas_id"] + ".json")
    assert json.loads(path.read_text(encoding="utf-8"))["title"] == "new"


@pytest.mark.parametrize("same_partition", [True, False])
def test_parallel_unpack_preserves_reserve(env_v6_p2, monkeypatch, same_partition):
    import zipfile

    env = env_v6_p2
    roots = env["roots"]
    reserve = 4 * 1024**2
    monkeypatch.setenv("ICE_MIN_DISK_RESERVE_BYTES", str(reserve))
    free = [10 * 1024**2]
    usage = namedtuple("Usage", "total used free")

    def disk_usage(path):
        available = free[0] if same_partition or path == roots.UPLOAD_ROOT.resolve() else 100 * 1024**2
        return usage(128 * 1024**2, 128 * 1024**2 - available, available)

    monkeypatch.setattr(archive, "_disk_usage", disk_usage)
    original_ingest = archive.ingest_media_stream

    def consuming_ingest(*args, **kwargs):
        result = original_ingest(*args, **kwargs)
        free[0] -= result.size_bytes
        return result

    monkeypatch.setattr(archive, "ingest_media_stream", consuming_ingest)
    barrier = threading.Barrier(2)
    sessions = []
    for key in ("a", "b"):
        raw = b"".join(b"x" * 960 + os.urandom(64) for _ in range(4608))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("canvas.json", '{"title":"synthetic","nodes":[],"connections":[]}')
            zf.writestr("resource.bin", raw)
        sessions.append((env["users"][key], _upload(env, env["users"][key], buf.getvalue(), "archive.zip")))
    for user, session in sessions:
        archive.commit_import_session(user, session_id=session["session_id"],
                                      test_hooks={"on_before_blob_entry": lambda *args: barrier.wait(timeout=5)})
    states = []
    for user, session in sessions:
        sid = session["session_id"]
        with archive._WORKERS_LOCK:
            worker = archive._ACTIVE_COMMIT_WORKERS.get(sid)
        if worker is not None:
            assert worker.done_event.wait(10)
        states.append(archive.get_import_session(user, session_id=sid))
    assert sorted(state["status"] for state in states) == ["completed", "failed"]
    assert next(state for state in states if state["status"] == "failed")["error_code"] == "ARCHIVE_IMPORT_INSUFFICIENT_STORAGE"
    assert free[0] >= reserve
