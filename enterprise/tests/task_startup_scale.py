"""Opt-in scale drill. Requires an unused path on a local test volume."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from enterprise.canvas_task_journal import CanvasTaskJournal


def crash_worker(root):
    journal = CanvasTaskJournal(root)
    assert len(journal._load_active()) == 1000
    journal.recover_for_startup()

    def claim(i):
        key = f"a{i}"
        claimed = journal.mark_running(key)
        assert claimed and journal.get(key)["enterprise_user_id"] == f"u{i % 100}"
        if i % 2 == 0:
            journal.finish(key, {"status": "succeeded", "result": {"image": f"local-test-{i}"}})

    with ThreadPoolExecutor(max_workers=32) as pool:
        list(pool.map(claim, range(200)))
    os._exit(73)


def measure(root, expected, interrupted=0, *, cold=False):
    journal = CanvasTaskJournal(root)
    started = time.perf_counter()
    result = journal.prepare_startup()
    ready = time.perf_counter() - started
    assert (result is None) == cold
    counts, accepted, pending = result or journal.build_index(Event())
    elapsed = time.perf_counter() - started
    print(json.dumps(dict(startup_seconds=ready, seconds=elapsed, counts=counts, pending=len(pending))), flush=True)
    assert not accepted and len(pending) == expected
    assert counts["interrupted"] == interrupted
    assert counts["valid_receipts"] == expected + interrupted
    assert journal._load_active() is not None
    return pending


def run(root):
    root.mkdir()
    for i in range(1_000_000):
        key = f"t{i:07}"
        with (root / (key + ".json")).open("x", encoding="utf8") as stream:
            stream.write(json.dumps(dict(id=key, journal_version=1, status="succeeded",
                                         type="online-image", enterprise_user_id=f"u{i % 100}")))
    measure(root, 0, cold=True)
    measure(root, 0)
    journal = CanvasTaskJournal(root)
    journal.recover_for_startup()
    for i in range(1000):
        journal.create(dict(id=f"a{i}", type="online-image", status="queued", dispatch_version=1,
                            enterprise_user_id=f"u{i % 100}"))
        if i in (99, 999):
            measure(root, i + 1)
    worker = subprocess.run([sys.executable, "-B", "-c",
                             "import sys;sys.path.insert(0, sys.argv[1]);"
                             "from task_startup_scale import crash_worker,Path;crash_worker(Path(sys.argv[2]))",
                             str(Path(__file__).resolve().parent), str(root)],
                            cwd=Path(__file__).resolve().parent)
    assert worker.returncode == 73
    for interrupted in (100, 0):
        pending = measure(root, 800, interrupted)
        assert {r["id"] for r in pending} == {f"a{i}" for i in range(200, 1000)}
    for i in range(200):
        record = journal.get(f"a{i}")
        assert record["enterprise_user_id"] == f"u{i % 100}"
        if i % 2 == 0:
            assert record["result"]["image"] == f"local-test-{i}"
        else:
            assert record["status"] == "failed" and record["recovery_required"]
    for i in (0, 10000, 999999):
        assert journal.get(f"t{i:07}")["status"] == "succeeded"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("new_directory", type=Path)
    run(parser.parse_args().new_directory.absolute())
