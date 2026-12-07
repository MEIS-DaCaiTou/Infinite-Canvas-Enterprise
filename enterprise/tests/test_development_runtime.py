import importlib.metadata
import re

from tools.check_development_runtime import ROOT, check_runtime, check_instance, initialize_instance


def release_packages():
    return dict(re.findall(r"^([\w.-]+)==([^\s]+)", (ROOT / "runtime/windows/requirements.lock").read_text(), re.M))


def test_release_runtime_policy_matches_installed_environment():
    assert check_runtime() == []


def test_wrong_interpreter_and_dependency_drift_are_reported():
    packages = release_packages()
    packages["pyjwt"] = "2.8.0"
    errors = check_runtime(version="3.11.0", package_version=packages.__getitem__)
    assert any("Python:" in error for error in errors)
    assert any("pyjwt:" in error for error in errors)


def test_missing_application_package_is_reported():
    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)
    assert all("found missing" in error for error in check_runtime(version="3.14.6", package_version=missing))


def test_instance_initialization_creates_current_schema_and_retains_existing_credentials(tmp_path):
    import hashlib
    import sqlite3
    import pytest
    from enterprise.db import verify_password
    from enterprise.migrations.versioned import inspect_schema_metadata

    (tmp_path / "enterprise.env").write_text("ADMIN_USERNAME=developer\nADMIN_PASSWORD=fixture-local-development-password\n", encoding="utf8")
    assert check_instance(tmp_path)
    assert not (tmp_path / "data/enterprise.db").exists()
    initialize_instance(tmp_path)
    assert check_instance(tmp_path) == []
    database = tmp_path / "data/enterprise.db"
    assert inspect_schema_metadata(database)["schema_version"] == 5
    connection = sqlite3.connect(database)
    user = connection.execute("SELECT username,password_hash,role FROM users").fetchone()
    connection.close()
    assert user[0] == "developer" and user[2] == "super_admin"
    assert verify_password("fixture-local-development-password", user[1])
    before = hashlib.sha256(database.read_bytes()).digest()
    with pytest.raises(ValueError, match="already exists"):
        initialize_instance(tmp_path)
    assert hashlib.sha256(database.read_bytes()).digest() == before


def test_instance_check_reports_legacy_schema_without_changing_it(tmp_path):
    import sqlite3
    from enterprise import db

    (tmp_path / "enterprise.env").write_text("ADMIN_PASSWORD=fixture-local-development-password\n", encoding="utf8")
    (tmp_path / "data").mkdir()
    database = tmp_path / "data/enterprise.db"
    connection = sqlite3.connect(database)
    db.ensure_db_schema_in_connection(connection)
    connection.execute("INSERT INTO users (id,username,password_hash,is_admin,created_at) VALUES ('existing','existing','existing',1,1)")
    connection.commit()
    connection.close()
    before = database.read_bytes()
    assert any("schema 5" in message for message in check_instance(tmp_path))
    assert database.read_bytes() == before
