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

def test_restart_at_committed_byte_offset_and_old_reader(tmp_path, monkeypatch):
    p = tmp_path / 'history.json'
    rows = [dict(timestamp=i, prompt='秋冬🧵' * (30000 if i == 1 else 3)) for i in range(9)]
    p.write_bytes(json.dumps(rows, ensure_ascii=False, indent=2).replace('\n','\r\n').encode())
    original = p.read_bytes()
    checkpoint = db._checkpoint
    def interrupt(*a):
        checkpoint(*a)
        raise InterruptedError()
    with monkeypatch.context() as m:
        m.setattr(db, '_checkpoint', interrupt)
        with pytest.raises(InterruptedError):
            db.migrate(p, batch_size=3)
    assert h.read_records(p) == rows
    offsets = []
    source = db._rows
    def track(src, offset):
        offsets.append(offset)
        return source(src, offset)
    monkeypatch.setattr(db, '_rows', track)
    assert db.migrate(p, batch_size=3)
    assert offsets[0] > 65536
    assert h.read_records(p) == rows
    h.append_record(p, dict(timestamp=100))
    export = tmp_path/'legacy.json'
    db.export_json(p, export)
    assert json.loads(export.read_bytes()) == [dict(timestamp=100)] + rows
    assert p.read_bytes() == original


def test_missing_or_corrupt_database_never_rewinds(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    p = data / 'history.json'
    p.write_text('[]')
    db.migrate(p)
    h.append_record(p, dict(timestamp=1))
    copy_backup_items({'data':data}, tmp_path/'backup', data/'enterprise.db')
    snapshot = tmp_path/'backup/app/data/history.json.sqlite3'
    digest = db._digest(snapshot)
    db.database(p).write_bytes(b'corrupt')
    with pytest.raises(h.HistoryUnavailable):
        h.read_records(p)
    with pytest.raises(FileExistsError):
        db.restore_missing(p, snapshot, digest)
    db.database(p).rename(data/'damaged')
    with pytest.raises(h.HistoryUnavailable):
        h.read_records(p)
    with pytest.raises(h.HistoryUnavailable):
        h.append_record(p, dict(timestamp=2))
    with pytest.raises(h.HistoryUnavailable):
        db.migrate(p)
    with pytest.raises(ValueError):
        db.restore_missing(p, snapshot, 'wrong')
    other = tmp_path/'history.json'
    other.write_text('[]')
    db.migrate(other)
    with pytest.raises(ValueError):
        db.restore_missing(p, db.database(other), db._digest(db.database(other)))
    db.restore_missing(p, snapshot, digest)
    h.recover_pending(p)
    assert h.read_records(p) == [dict(timestamp=2),dict(timestamp=1)]


def test_checkpoint_rejects_changed_input(tmp_path, monkeypatch):
    p = tmp_path/'history.json'
    p.write_text('[{"id":1},{"id":2}]')
    checkpoint = db._checkpoint
    def interrupt(*a):
        checkpoint(*a)
        raise InterruptedError()
    with monkeypatch.context() as m:
        m.setattr(db, '_checkpoint', interrupt)
        with pytest.raises(InterruptedError):
            db.migrate(p, batch_size=1)
    p.write_text('[{"id":3}]')
    with pytest.raises(h.HistoryUnavailable):
        db.migrate(p)
    assert h.read_records(p) == [{"id":3}]


def test_existing_database_adoption_and_interrupted_publication(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3
    p = tmp_path / 'history.json'
    p.write_text('[]')
    with closing(sqlite3.connect(db.database(p))) as conn, conn:
        conn.execute('CREATE TABLE records(seq INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
        conn.execute("INSERT INTO records(payload) VALUES (?)", (json.dumps({'new': True}),))
    assert not db.migrate(p)
    assert db._marker(p).exists() and db.read(p) == [{'new': True}]

    other = tmp_path / 'copy' / 'history.json'
    other.parent.mkdir()
    other.write_text('[{"id":1}]')
    replace = db.os.replace
    def fail(src, dest):
        if Path(dest) == db.database(other):
            raise PermissionError('database in use')
        return replace(src, dest)
    with monkeypatch.context() as m:
        m.setattr(db.os, 'replace', fail)
        with pytest.raises(PermissionError):
            db.migrate(other)
    assert db.migrate(other) and db.read(other) == [{'id': 1}]
