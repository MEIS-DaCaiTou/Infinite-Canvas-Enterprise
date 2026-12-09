"""Qualify stopped SQLite WAL for the owned offline upgrade transaction."""
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager

from enterprise import install_cache as files, install_lifecycle as lifecycle
from enterprise.migrations.versioned import DataMigrationError, _checkpoint_quiescent_database


def _residue(database, *, allow_committed=False):
    journal = database.with_name(database.name + "-journal")
    files._safe(journal, missing=True)
    if files._exists(journal):
        lifecycle._fail("INSTALL_LIFECYCLE_DATABASE_RECOVERY_REQUIRED")
    result = {}
    for suffix, size in (("-wal", 0), ("-shm", 32768)):
        path = database.with_name(database.name + suffix)
        files._safe(path, missing=True)
        token = files._file(path) if files._exists(path) else None
        if (token is not None and token["size_bytes"] != size
                and not (allow_committed and suffix == "-wal" and token["size_bytes"] > 32)):
            lifecycle._fail("INSTALL_LIFECYCLE_DATABASE_RECOVERY_REQUIRED")
        result[suffix] = token
    return result if any(result.values()) else None


def _proof(roots, *, allow_committed=False):
    database = roots.DATA_ROOT / "enterprise.db"
    residue = _residue(database, allow_committed=allow_committed)
    if residue is None:
        return None
    if not all(residue.values()):
        lifecycle._fail("INSTALL_LIFECYCLE_DATABASE_RECOVERY_REQUIRED")
    token = files._file(database)
    with files._io(database).open("rb") as stream:
        header = stream.read(100)
    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x02\x02":
        lifecycle._fail("INSTALL_LIFECYCLE_DATABASE_RECOVERY_REQUIRED")
    return {"database": token, "sidecars": residue}


def inspect(roots):
    """Read-only preflight on the installation; replay WAL only on private copies."""
    try:
        return _inspect(roots)
    except OSError as exc:
        raise lifecycle.LifecycleError("INSTALL_LIFECYCLE_DATABASE_UNPROVEN") from exc


def _inspect(roots):
    proof = _proof(roots, allow_committed=True)
    if proof is None:
        return lifecycle._database_inspection(roots), None
    if not hasattr(sqlite3.Connection, "setconfig") or not hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
        lifecycle._fail("INSTALL_UPGRADE_DATABASE_PREPARATION_UNSUPPORTED")
    if proof["sidecars"]["-wal"]["size_bytes"]:
        metadata, checkpointed = _checkpointed_copy(roots.DATA_ROOT / "enterprise.db", proof)
        result = {**proof, "checkpointed_sha256": checkpointed}
    else:
        metadata, result = lifecycle._immutable_database_inspection(roots), proof
    if _proof(roots, allow_committed=True) != proof:
        lifecycle._fail("INSTALL_LIFECYCLE_CHANGED")
    return metadata, result


def _checkpointed_copy(database, proof):
    """Let SQLite interpret the WAL against private copies, without touching its live SHM."""
    with tempfile.TemporaryDirectory(prefix="canvas-upgrade-db-") as scratch:
        copy = files._safe(Path(scratch) / database.name, missing=True)
        for suffix, expected in (("", proof["database"]), ("-wal", proof["sidecars"]["-wal"])):
            source = database.with_name(database.name + suffix)
            target = copy.with_name(copy.name + suffix)
            shutil.copyfile(files._io(source), target)
            if files._file(target)["sha256"] != expected["sha256"]:
                lifecycle._fail("INSTALL_LIFECYCLE_CHANGED")
        try:
            # PASSIVE reports the committed frames SQLite recognized. A torn
            # tail may follow valid commits after power loss.
            with closing(sqlite3.connect(copy)) as conn:
                busy, available, written = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                if busy or not (available > 0 and available == written):
                    lifecycle._fail("INSTALL_LIFECYCLE_DATABASE_RECOVERY_REQUIRED")
                if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() != (0, 0, 0):
                    lifecycle._fail("INSTALL_LIFECYCLE_DATABASE_RECOVERY_REQUIRED")
        except sqlite3.Error as exc:
            raise lifecycle.LifecycleError("INSTALL_LIFECYCLE_DATABASE_RECOVERY_REQUIRED") from exc
        metadata = lifecycle._immutable_database_inspection_at(copy)
        return metadata, files._file(copy)["sha256"]


def prepare(roots, proof, contract):
    """Called only under the durable offline upgrade's stopped-owner fence.

    The proof binds the source files and, for a committed WAL, the exact main
    database that SQLite can obtain from them. Unknown states stay fenced.
    """
    try:
        _prepare(roots, proof, contract)
    except (OSError, DataMigrationError) as exc:
        raise lifecycle.LifecycleError("INSTALL_UPGRADE_DATABASE_PREPARATION_REQUIRED") from exc


def _prepare(roots, proof, contract):
    if not hasattr(sqlite3.Connection, "setconfig") or not hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
        lifecycle._fail("INSTALL_UPGRADE_DATABASE_PREPARATION_UNSUPPORTED")
    database = roots.DATA_ROOT / "enterprise.db"
    if "checkpointed_sha256" in proof:
        _prepare_committed_wal(roots, database, proof, contract)
        return
    if files._file(database) != proof["database"]:
        lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")
    observed = _proof(roots)
    if observed is not None:
        if (observed["database"] != proof["database"] or any(
                observed["sidecars"][suffix][key] != proof["sidecars"][suffix][key]
                for suffix in ("-wal", "-shm") for key in ("identity", "size_bytes"))):
            lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")
        _checkpoint_quiescent_database(database, checkpoint_guard=lambda conn: _sqlite_guard(conn, roots, proof))
    if (files._file(database) != proof["database"]
            or lifecycle._database_contract(roots) != contract):
        lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")


def _prepare_committed_wal(roots, database, proof, contract):
    expected = proof["checkpointed_sha256"]
    current = files._file(database)
    if current["identity"] != proof["database"]["identity"]:
        lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")
    observed = _proof(roots, allow_committed=True)
    if observed is not None:
        if observed["database"] != current:
            lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")
        sidecars = observed["sidecars"]
        if sidecars["-wal"]["size_bytes"]:
            if (sidecars["-wal"] != proof["sidecars"]["-wal"]
                    or sidecars["-shm"]["identity"] != proof["sidecars"]["-shm"]["identity"]):
                lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")
            # An interrupted checkpoint can have written only part of the main
            # file. Retry only if replaying the unchanged WAL yields the same DB.
            if current != proof["database"] and _checkpointed_copy(database, observed)[1] != expected:
                lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")
        elif (current["sha256"] != expected or any(
                sidecars[suffix]["identity"] != proof["sidecars"][suffix]["identity"]
                for suffix in ("-wal", "-shm"))):
            lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")
        _checkpoint_quiescent_database(database, checkpoint_guard=lambda conn: _sqlite_guard(
            conn, roots, observed, checkpointed_sha256=expected))
    after = files._file(database)
    if (after["identity"] != current["identity"] or after["sha256"] != expected
            or lifecycle._database_contract(roots) != contract):
        lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")


def _checkpoint(stage):
    """Owned-copy tests only; no deployment fault-injection setting."""


@contextmanager
def _sqlite_guard(conn, roots, proof, *, checkpointed_sha256=None):
    # A failed guard must not checkpoint implicitly when this connection closes.
    # The fixed CP314 Runtime supplies this control; older tooling fails closed.
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    conn.execute("PRAGMA wal_autocheckpoint=0")
    # Open normal WAL/SHM before exclusive mode; otherwise SQLite uses heap SHM
    # and would leave the original on-disk SHM behind when it closes.
    conn.execute("PRAGMA schema_version").fetchone()
    conn.execute("PRAGMA locking_mode=EXCLUSIVE")
    conn.execute("BEGIN EXCLUSIVE")
    conn.rollback()  # Exclusive locking mode retains the lock until close.
    database = roots.DATA_ROOT / "enterprise.db"
    for suffix in ("-wal", "-shm"):
        path = database.with_name(database.name + suffix)
        files._safe(path)
        # SHM lock bytes cannot be read through a second Windows handle while
        # SQLite owns them. Bind its file object and length, not mutable locks.
        with files._io(path).open("rb") as stream:
            info = os.fstat(stream.fileno())
            expected = proof["sidecars"][suffix]
            if (not files.stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or files._fd_identity(stream) != expected["identity"]
                    or info.st_size != expected["size_bytes"]):
                lifecycle._fail("INSTALL_LIFECYCLE_DATABASE_RECOVERY_REQUIRED")
    journal = database.with_name(database.name + "-journal")
    files._safe(journal, missing=True)
    if files._exists(journal) or files._file(database) != proof["database"]:
        lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")
    if (checkpointed_sha256 is not None
            and files._file(database.with_name(database.name + "-wal")) != proof["sidecars"]["-wal"]):
        lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")
    _checkpoint("database_locked")
    yield
    after = files._file(database)
    if (after["identity"] != proof["database"]["identity"]
            or after["sha256"] != (checkpointed_sha256 or proof["database"]["sha256"])):
        lifecycle._fail("INSTALL_UPGRADE_DATABASE_CHANGED")
    # Enable SQLite's close cleanup only after the exclusively held checkpoint.
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, False)
