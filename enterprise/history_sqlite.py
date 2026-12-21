"""Opt-in history store. Import only on an isolated, stopped copy.

history.json remains an untouched rollback snapshot. Once imported, all
metadata writes use SQLite. Media, task receipts and ownership IDs are unchanged.
"""
from contextlib import closing, contextmanager
import hashlib
import shutil
import json
import os
from pathlib import Path
import sqlite3
import uuid

from enterprise.local_json import document_lock, atomic_write_json, read_json


def database(path):
    return Path(str(path) + '.sqlite3')


def enabled(path):
    if Path(path).name != "history.json":
        return False
    target = database(path)
    try:
        stat = target.lstat()
    except FileNotFoundError:
        if _marker(path).exists():
            raise OSError('Active history database missing; restore a verified snapshot')
        return False
    if target.is_symlink() or getattr(stat, 'st_file_attributes', 0) & 0x400 or not target.is_file():
        raise OSError('Invalid history database path')
    return True


def _open(path, mode):
    conn = sqlite3.connect(database(path).absolute().as_uri() + '?mode=' + mode, uri=True, timeout=5)
    try:
        if _marker(path).exists() and conn.execute('SELECT identity FROM migration').fetchone() != (read_json(_marker(path)),):
            raise sqlite3.DatabaseError('History identity mismatch')
        return closing(conn)
    except Exception:
        conn.close()
        raise


def _insert(conn, newest):
    conn.executemany('INSERT INTO records(payload) VALUES (?)', (
        (json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(',', ':')),)
        for row in reversed(newest)
    ))


def _marker(path):
    return Path(str(path) + '.incremental')


def _digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _rows(path, offset):
    """Resume immediately after the last object, before its comma or closing ]."""
    decoder = json.JSONDecoder()
    with path.open('r', encoding='utf-8', newline='') as stream:
        stream.seek(offset)
        buf = ''
        def token():
            nonlocal buf, offset
            while True:
                if not buf:
                    buf = stream.read(65536)
                    if not buf:
                        return ''
                stripped = buf.lstrip(' \t\r\n')
                offset += len(buf) - len(stripped)
                buf = stripped
                if buf:
                    return buf[0]

        first = offset == 0
        if first:
            if token() != '[':
                raise ValueError('Expected history array')
            buf = buf[1:]
            offset += 1
        while token() != ']':
            if not first:
                if token() != ',':
                    raise ValueError('Missing history separator')
                buf = buf[1:]
                offset += 1
            if token() != '{':
                raise ValueError('Invalid history row')
            while True:
                try:
                    row, end = decoder.raw_decode(buf)
                    break
                except json.JSONDecodeError:
                    extra = stream.read(max(65536, len(buf)))
                    if not extra:
                        raise
                    buf += extra
            offset += len(buf[:end].encode('utf-8'))
            buf = buf[end:]
            first = False
            yield row, offset
        buf = buf[1:]
        if token():
            raise ValueError('Trailing history data')


def _checkpoint(conn, batch, offset, count):
    # Negative sequence numbers preserve newest-first order without reversing
    # or loading the entire input. SQLite assigns increasing IDs to new writes.
    with conn:
        conn.executemany('INSERT INTO records(seq,payload) VALUES (?,?)', batch)
        conn.execute('UPDATE migration SET position=?,total=?', (offset, count))


def migrate(path, *, batch_size=512):
    """Offline, restartable import. The source must not change between attempts."""
    from enterprise.history_records import HistoryUnavailable
    path = Path(path)
    if path.name != 'history.json' or batch_size < 1:
        raise ValueError('Invalid import parameters')
    with document_lock(path):
        temp = path.with_suffix('.json.migrating')
        marker = _marker(path)
        if database(path).exists():
            enabled(path)
            with _open(path, 'rw') as conn:
                _verify(conn)
                if not marker.exists():
                    # Adopt early SQLite copies without replaying stale JSON.
                    with conn:
                        conn.execute('CREATE TABLE IF NOT EXISTS migration(source TEXT, position INTEGER, total INTEGER, identity TEXT)')
                        state = conn.execute('SELECT identity FROM migration').fetchone()
                        if state is None:
                            state = (uuid.uuid4().hex,)
                            conn.execute('INSERT INTO migration(identity) VALUES (?)', state)
                    atomic_write_json(marker, state[0])
            return False
        if marker.exists() and not temp.exists():
            raise HistoryUnavailable('Missing active history database; restore a verified snapshot')
        if not path.is_file() or Path(str(path) + '.pending').exists():
            raise ValueError('Require an initialized, reconciled history')
        if temp.is_symlink() or temp.is_junction():
            raise ValueError('Invalid staging path')
        digest = _digest(path)
        with closing(sqlite3.connect(temp)) as conn:
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                conn.execute('CREATE TABLE IF NOT EXISTS records(seq INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
                conn.execute('CREATE TABLE IF NOT EXISTS migration(source TEXT, position INTEGER, total INTEGER, identity TEXT)')
                state = conn.execute('SELECT * FROM migration').fetchone()
                if state is None:
                    state = (digest, 0, 0, uuid.uuid4().hex)
                    conn.execute('INSERT INTO migration VALUES (?,?,?,?)', state)
            source, offset, count, identity = state
            if source != digest or (marker.exists() and read_json(marker) != identity):
                raise HistoryUnavailable('History source changed; preserve staging for review')
            batch = []
            try:
                for row, offset in _rows(path, offset):
                    batch.append((-count, json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(',', ':'))))
                    count += 1
                    if len(batch) == batch_size:
                        _checkpoint(conn, batch, offset, count)
                        batch.clear()
                if batch:
                    _checkpoint(conn, batch, offset, count)
            except (ValueError, TypeError) as exc:
                raise HistoryUnavailable('Invalid history input; original retained') from exc
            _verify(conn)
            if _digest(path) != digest or conn.execute('SELECT count(*) FROM records').fetchone()[0] != count:
                raise HistoryUnavailable('History verification failed')
        atomic_write_json(marker, identity)
        os.replace(temp, database(path))
        return True


def _verify(conn):
    if conn.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
        raise sqlite3.DatabaseError('Invalid history database')
    for payload, in conn.execute('SELECT payload FROM records'):
        if not isinstance(json.loads(payload), dict):
            raise ValueError('Invalid history payload')


@contextmanager
def _new_file(target):
    temp = target.with_name(uuid.uuid4().hex + '.partial')
    try:
        yield temp
        os.link(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def restore_missing(path, snapshot, expected_sha256):
    """Restore a verified same-instance snapshot only into a missing database slot.
    Quarantine damaged files first. Never silently rewind or overwrite a database.
    """
    path, snapshot = Path(path), Path(snapshot)
    with document_lock(path):
        identity = read_json(_marker(path))
        target = database(path)
        if target.exists() or target.is_symlink() or any(Path(str(target) + ext).exists()
                for ext in ('-journal', '-wal', '-shm')):
            raise FileExistsError('Preserve existing database and journals first')
        with _new_file(target) as temp:
            with snapshot.open('rb') as src, temp.open('xb') as dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
            if _digest(temp) != expected_sha256:
                raise ValueError('Backup checksum mismatch')
            with closing(sqlite3.connect(temp.absolute().as_uri() + '?mode=ro', uri=True)) as conn:
                _verify(conn)
                if conn.execute('SELECT identity FROM migration').fetchone() != (identity,):
                    raise ValueError('Wrong history instance')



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
        destination = Path(destination)
        with _new_file(destination) as temp:
            with _open(path, 'ro') as conn, temp.open('x', encoding='utf-8') as out:
                _verify(conn)
                out.write('[')
                for i, (payload,) in enumerate(conn.execute('SELECT payload FROM records ORDER BY seq DESC')):
                    if i:
                        out.write(',')
                    out.write(payload)
                out.write(']')
                out.flush()
                os.fsync(out.fileno())
