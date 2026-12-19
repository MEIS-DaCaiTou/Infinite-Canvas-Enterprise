"""Exercise the opt-in store only on disposable copies."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from enterprise import history_records as h, history_sqlite as db
from enterprise.collection_query import QuerySnapshots
from enterprise.ops.runner import copy_backup_items, load_history_records


def test_import_append_delete_export_and_backup(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    p = data / 'history.json'
    original = [dict(timestamp=3, name='中文'), dict(timestamp=3, name='other')]
    p.write_text(json.dumps(original))
    before = p.read_bytes()
    cache = QuerySnapshots()
    assert cache.read(p, 'history')[0] == original
    assert db.migrate(p) and not db.migrate(p)
    writer = h.HistoryWriter(p)
    with ThreadPoolExecutor(12) as pool:
        list(pool.map(writer.append, [dict(timestamp=i) for i in range(10, 110)]))
    rows = cache.read(p, 'history')[0]
    assert rows[-2:] == original and sorted(x['timestamp'] for x in rows[:-2]) == list(range(10,110))
    with pytest.raises(h.HistoryDeleteDenied):
        h.delete_matching(p, 3, lambda matches: False)
    assert h.delete_matching(p, 3, lambda matches: matches == original) == original
    assert cache.read(p, 'history')[0] == rows[:-2]
    assert p.read_bytes() == before
    dest = tmp_path / 'export.json'
    db.export_json(p, dest)
    assert h.read_records(dest) == rows[:-2]
    copy_backup_items({'data':data}, tmp_path/'backup', data/'enterprise.db')
    assert load_history_records(tmp_path/'backup/app/data/history.json') == (rows[:-2], None)


def test_recover_idempotent_after_sqlite_commit(tmp_path, monkeypatch):
    p = tmp_path / 'history.json'
    p.write_text('[]')
    db.migrate(p)
    row = dict(timestamp=3)
    with monkeypatch.context() as m:
        unlink = Path.unlink
        def fail(path, **kw):
            if path.name.endswith('.pending'):
                raise OSError()
            return unlink(path, **kw)
        m.setattr(Path, 'unlink', fail)
        with pytest.raises(h.HistoryUnavailable):
            h.append_record(p, row)
    h.recover_pending(p)
    assert h.read_records(p) == [row]
    assert not h._pending_file(p).exists()
    db.database(p).write_bytes(b'bad file')
    with pytest.raises(h.HistoryUnavailable):
        h.read_records(p)
    with pytest.raises(h.HistoryUnavailable):
        h.append_record(p, dict(timestamp=4))
    assert h.read_records(h._pending_file(p)) == [dict(timestamp=4)]


def test_invalid_or_pending_import_does_not_publish(tmp_path):
    p = tmp_path / 'history.json'
    p.write_text('{')
    with pytest.raises(h.HistoryUnavailable):
        db.migrate(p)
    h._pending_file(p).write_text('[]')
    with pytest.raises(ValueError):
        db.migrate(p)
    assert not db.enabled(p)
