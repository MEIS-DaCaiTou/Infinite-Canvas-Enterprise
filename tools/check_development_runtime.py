"""Check the running interpreter against the existing release dependency policy."""
from __future__ import annotations

import importlib.metadata
import argparse
import json
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def check_runtime(root=ROOT, version=None, package_version=importlib.metadata.version):
    policy = json.loads((root / "runtime/windows/build-policy.json").read_text(encoding="utf-8"))
    expected = policy["active_python_version"]
    actual = version or ".".join(map(str, sys.version_info[:3]))
    errors = []
    if actual != expected:
        errors.append(f"Python: expected {expected}, found {actual}")
    for line in (root / "runtime/windows/requirements.lock").read_text(encoding="utf-8").splitlines():
        match = re.match(r"([\w.-]+)==([^\s]+)", line)
        if not match:
            continue
        name, wanted = match.groups()
        try:
            installed = package_version(name)
        except importlib.metadata.PackageNotFoundError:
            installed = "missing"
        if installed != wanted:
            errors.append(f"{name}: expected {wanted}, found {installed}")
    return errors


def instance_database(root=ROOT):
    from dotenv import dotenv_values
    from enterprise.paths import derive_development_path_roots, resolve_database_path

    environment = root / "enterprise.env"
    if not environment.is_file():
        raise ValueError("Development instance: create enterprise.env from the example first")
    settings = dotenv_values(environment)
    roots = derive_development_path_roots(root)
    return settings, resolve_database_path(roots, settings.get("DB_PATH"))


def check_instance(root=ROOT):
    from enterprise.migrations.workspace_scope_v5 import release_registry
    from enterprise.migrations.versioned import inspect_schema_metadata, STATE_READY
    from enterprise.fresh_install import require_gateway_database_ready
    from enterprise.paths import derive_development_path_roots

    try:
        _settings, database = instance_database(root)
        require_gateway_database_ready(derive_development_path_roots(root), database)
        state = inspect_schema_metadata(database)
        expected = release_registry()[-1].to_version
        if state.get("current_state") != STATE_READY or state.get("schema_version") != expected:
            return [f"Development database: expected schema {expected}; back up and explicitly migrate the existing database"]
    except (ValueError, RuntimeError, OSError) as error:
        return [f"Development instance: {error}"]
    return []


def initialize_instance(root=ROOT):
    """Create a complete development database; existing databases are never adopted."""
    import os
    import sqlite3
    import tempfile
    import time
    import uuid
    from contextlib import closing
    from enterprise import db
    from enterprise.fresh_install import _normalized_username, validate_first_password
    from enterprise.migrations.workspace_scope_v5 import release_registry
    from enterprise.migrations.versioned import initialize_current_schema_in_transaction

    settings, database = instance_database(root)
    if database.exists():
        raise ValueError("Development database already exists; use --instance to check it before an explicit backed-up migration")
    username = _normalized_username(settings.get("ADMIN_USERNAME", "admin"))
    password = settings.get("ADMIN_PASSWORD")
    validate_first_password(password, password)
    database.parent.mkdir(parents=True, exist_ok=True)
    descriptor, filename = tempfile.mkstemp(prefix=".development-", suffix=".db", dir=database.parent)
    os.close(descriptor)
    temporary = Path(filename)
    try:
        with closing(sqlite3.connect(temporary)) as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            db.ensure_db_schema_in_connection(connection)
            connection.execute("BEGIN IMMEDIATE")
            initialize_current_schema_in_transaction(connection, registry=release_registry())
            connection.execute(
                "INSERT INTO users (id,username,password_hash,display_name,is_admin,role,auth_version,created_at) "
                "VALUES (?,?,?,?,1,'super_admin',1,?)",
                (uuid.uuid4().hex, username, db._hash_password(password), username, int(time.time() * 1000)),
            )
            connection.commit()
        # Same-volume create-only publication cannot replace an existing database.
        os.link(temporary, database)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--instance", action="store_true", help="also check the development instance database without modifying it")
    actions.add_argument("--initialize-instance", action="store_true", help="explicitly create a new development instance from enterprise.env")
    arguments = parser.parse_args()
    failures = check_runtime()
    if not failures and arguments.initialize_instance:
        try:
            initialize_instance()
        except (ValueError, RuntimeError, OSError) as error:
            failures.append(str(error))
    if not failures and (arguments.instance or arguments.initialize_instance):
        failures.extend(check_instance())
    print("\n".join(failures) if failures else "Release-aligned development runtime: OK")
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
