"""Recovery index tests use real files, SQLite and the single Upstream writer."""
import json
import os
from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from enterprise.canvas_task_journal import CanvasTaskJournal
from enterprise.runtime.supervisor import receipt_scan_progress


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


def test_progress_is_bounded_and_generation_specific(tmp_path):
    instance = "a" * 32
    log = tmp_path / "upstream.stderr.log"
    log.write_text(f"receipt_progress instance={instance} scanned=200 tick=95\n")
    assert receipt_scan_progress(tmp_path, instance, 1, 100)
    assert not receipt_scan_progress(tmp_path, "b" * 32, 1, 100)
    assert not receipt_scan_progress(tmp_path, instance, 1, 126)
    assert not receipt_scan_progress(tmp_path, instance, 96, 100)
    log.write_text(f"receipt_progress instance={instance} scanned=201 tick=1800\n")
    assert not receipt_scan_progress(tmp_path, instance, 1, 1801)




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
