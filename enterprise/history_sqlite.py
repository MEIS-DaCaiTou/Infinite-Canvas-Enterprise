"""Opt-in history store. Import only on an isolated, stopped copy.

history.json remains an untouched rollback snapshot. Once imported, all
metadata writes use SQLite. Media, task receipts and ownership IDs are unchanged.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import uuid

from enterprise.local_json import document_lock, atomic_write_json


def database(path):
    return Path(str(path) + '.sqlite3')


def enabled(path):
    if Path(path).name != "history.json":
        return False
    target = database(path)
    try:
        stat = target.lstat()
    except FileNotFoundError:
        return False
    if target.is_symlink() or getattr(stat, 'st_file_attributes', 0) & 0x400 or not target.is_file():
        raise OSError('Invalid history database path')
    return True


def _open(path, mode):
    return closing(sqlite3.connect(database(path).absolute().as_uri() + '?mode=' + mode,
                                   uri=True, timeout=5))


def _insert(conn, newest):
    conn.executemany('INSERT INTO records(payload) VALUES (?)', (
        (json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(',', ':')),)
        for row in reversed(newest)
    ))


def migrate(path):
    """Publish only after a complete import. Interrupted imports leave JSON authoritative."""
    from enterprise.history_records import read_records
    path = Path(path)
    if path.name != "history.json":
        raise ValueError("Expected history.json")
    with document_lock(path):
        if enabled(path):
            return False
        if not path.is_file() or Path(str(path) + '.pending').exists():
            raise ValueError('Require an initialized, reconciled history')
        rows = read_records(path)
        temp = path.with_name('.history-' + uuid.uuid4().hex + '.tmp')
        try:
            with closing(sqlite3.connect(temp)) as conn:
                with conn:
                    conn.execute('CREATE TABLE records(seq INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
                    _insert(conn, rows)
                if conn.execute('PRAGMA quick_check').fetchall() != [('ok',)] or conn.execute(
                        'SELECT count(*) FROM records').fetchone()[0] != len(rows):
                    raise ValueError('History migration verification failed')
            os.replace(temp, database(path))
        finally:
            temp.unlink(missing_ok=True)
        return True


def read(path, limit=-1):
    with _open(path, 'ro') as conn:
        return [json.loads(row[0]) for row in conn.execute(
            'SELECT payload FROM records ORDER BY seq DESC LIMIT ?', (limit,))]


def prepend(path, rows):
    with _open(path, 'rw') as conn, conn:
        _insert(conn, rows)


def remove(path, timestamp, can_delete):
    from enterprise.history_records import timestamp_matches, HistoryDeleteDenied
    with _open(path, 'rw') as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        selected = []
        for seq, payload in conn.execute('SELECT seq,payload FROM records ORDER BY seq DESC'):
            row = json.loads(payload)
            if timestamp_matches(row.get('timestamp', 0), timestamp):
                selected.append((seq, row))
        rows = [row for _, row in selected]
        if rows and can_delete is not None and not can_delete(rows):
            raise HistoryDeleteDenied('历史记录不存在或无权限访问')
        conn.executemany('DELETE FROM records WHERE seq=?', ((seq,) for seq, _ in selected))
        return rows


def export_json(path, destination):
    """Offline export to a new file for compatibility with older readers."""
    with document_lock(path):
        if Path(destination).exists() or Path(str(path) + '.pending').exists():
            raise ValueError('Require a new destination and reconciled history')
        atomic_write_json(destination, read(path), indent=None)
