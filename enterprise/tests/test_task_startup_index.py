"""Recovery index tests use real files, SQLite and the single Upstream writer."""
import json
import os
from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from enterprise.canvas_task_journal import CanvasTaskJournal
from threading import Event


def task(key):
    return dict(id=key, status="queued", type="online-image", dispatch_version=1,
                enterprise_user_id=f"user-{key.split('_')[0]}")


def test_concurrent_users_startup_reads_only_live_records(tmp_path, monkeypatch):
    journal = CanvasTaskJournal(tmp_path)
    journal.recover_for_startup()

    def submit(i):
        key = f"{i % 16}_{i}"
        journal.create(task(key))
        if i >= 16:
            assert journal.mark_running(key)
            journal.finish(key, {"status": "succeeded", "result": {"image": f"/images/{key}.png"}})

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(submit, range(128)))
    restarted = CanvasTaskJournal(tmp_path)
    monkeypatch.setattr(Path, "iterdir", lambda _: (_ for _ in ()).throw(AssertionError("full scan")))
    counts, accepted, pending = restarted.recover_for_startup()
    assert counts["valid_receipts"] == len(pending) == 16
    assert not accepted
    assert {r["enterprise_user_id"] for r in pending} == {f"user-{i}" for i in range(16)}
    for i in range(16, 128):
        key = f"{i % 16}_{i}"
        record = restarted.get(key)
        assert record["enterprise_user_id"] == f"user-{i % 16}"
        assert record["result"]["image"] == f"/images/{key}.png"


def test_legacy_append_and_corrupt_index_rebuild(tmp_path):
    j = CanvasTaskJournal(tmp_path)
    j.recover_for_startup()
    legacy = {**task("old"), "journal_version": 1}
    receipt = tmp_path / "old.json"
    receipt.write_text(json.dumps(legacy))
    assert CanvasTaskJournal(tmp_path).recover_for_startup()[2] == [legacy]
    j._index_path().write_bytes(b"broken")
    assert CanvasTaskJournal(tmp_path).recover_for_startup()[2] == [legacy]
    assert j._load_active() == ["old"]
    assert json.loads(receipt.read_bytes()) == legacy


def test_abrupt_exit_between_json_and_index_commit(tmp_path):
    code = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from enterprise.canvas_task_journal import CanvasTaskJournal
j = CanvasTaskJournal(Path(sys.argv[2]))
j.recover_for_startup()
j.create(dict(id='claimed', type='online-image', status='queued', dispatch_version=1))
assert j.mark_running('claimed')
j._update_active = lambda *args: os._exit(71)
j.create(dict(id='waiting', type='online-image', status='queued', dispatch_version=1))
"""
    proc = subprocess.run([sys.executable, "-B", "-c", code, str(Path(__file__).resolve().parents[2]), str(tmp_path)])
    assert proc.returncode == 71
    for expected in (1, 0):
        journal = CanvasTaskJournal(tmp_path)
        counts, accepted, pending = journal.recover_for_startup()
        assert counts["interrupted"] == expected
        assert not accepted and [r["id"] for r in pending] == ["waiting"]
        assert journal.get("claimed")["recovery_required"]


def test_legacy_build_is_interruptible_and_excludes_live_claims(tmp_path):
    for i in range(150):
        (tmp_path / f"{i}.json").write_text(json.dumps(dict(task(str(i)), journal_version=1, status="succeeded")))
    j = CanvasTaskJournal(tmp_path)
    j.create(task("old"))
    j.create(task("unknown"))
    assert j.mark_running("unknown")
    assert j.prepare_startup() is None
    stop = Event()
    stop.set()
    assert j.build_index(stop) is None and j._load_active() is None
    j = CanvasTaskJournal(tmp_path)
    assert j.prepare_startup() is None
    j.create(task("live"))
    assert j.mark_running("live")
    j.create(task("fresh"))
    counts, accepted, pending = j.build_index(Event())
    assert not accepted and [row["id"] for row in pending] == ["old"]
    assert counts["interrupted"] == 1 and j.get("unknown")["recovery_required"]
    assert j.get("live")["status"] == "running"
    assert j._load_active() == ["fresh", "live", "old"]
    assert not j.building_index


def test_failed_index_update_preserves_result_and_rebuilds(tmp_path, monkeypatch):
    journal = CanvasTaskJournal(tmp_path)
    journal.recover_for_startup()
    journal.create(task("one"))
    assert journal.mark_running("one")

    def fail(*args):
        raise OSError("simulated lost index write")

    monkeypatch.setattr(journal, "_update_active", fail)
    journal.finish("one", {"status": "succeeded", "result": {"image": "abc"}})
    new = CanvasTaskJournal(tmp_path)
    assert new.recover_for_startup()[1:] == ([], [])
    assert new.get("one")["result"] == {"image": "abc"}
    assert new._load_active() == []


def test_restart_retains_accepted_work_and_limits_fairness_history(tmp_path):
    journal = CanvasTaskJournal(tmp_path)
    journal.recover_for_startup()
    for i in range(6):
        key = f"one_{i}"
        journal.create({**task(key), "type": "comfy", "comfy_queue": {"backend": "local", "dispatched_at": i + 1}})
        assert journal.mark_running(key)
        journal.finish(key, {"status": "succeeded"})
    journal.create({**task("remote"), "status": "failed", "recovery_required": True,
                    "provider_receipts": [{"state": "accepted", "upstream_task_id": "external"}]})
    new = CanvasTaskJournal(tmp_path)
    assert new._load_active() == ["one_5", "remote"]
    _, accepted, pending = new.recover_for_startup()
    assert not pending and [item["id"] for item in accepted] == ["remote"]
    assert [item["id"] for item in new.comfy_queue_records()] == ["one_5"]
    assert new.get("one_0")["status"] == "succeeded"


def test_damaged_receipt_is_rechecked_without_rescanning_completed_tasks(tmp_path):
    for i in range(150):
        (tmp_path / f"{i}.json").write_text(json.dumps(dict(task(str(i)), journal_version=1, status="succeeded")))
    bad = tmp_path / "broken.json"
    bad.write_text("{")
    journal = CanvasTaskJournal(tmp_path)
    assert journal.prepare_startup() is None
    counts, accepted, pending = journal.build_index(Event())
    assert counts["legacy_scanned"] == 150 and counts["corrupt"] == 1
    assert not accepted and not pending and bad.read_text() == "{"
    assert journal._load_active() == ["broken"]
    assert CanvasTaskJournal(tmp_path).prepare_startup()[0]["corrupt"] == 1
    bad.write_text(json.dumps(dict(task("broken"), journal_version=1)))
    assert [t["id"] for t in CanvasTaskJournal(tmp_path).prepare_startup()[2]] == ["broken"]
