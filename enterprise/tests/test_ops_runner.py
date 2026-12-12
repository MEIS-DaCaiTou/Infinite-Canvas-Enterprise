"""
Focused checks for the OPS-2A runner.

The tests build temporary app roots and never touch production data.  They cover
report generation, secret redaction, read-only data checks, release validation,
dry-run upgrade planning, and explicit backup copying into a temp directory.

Run from the repository root:

    python .\\enterprise\\tests\\test_ops_runner.py
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
import contextlib
import io
import stat
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import enterprise.ops.runner as runner_module
from enterprise.ops.runner import history_id_for_record, sha256_file
from enterprise.paths import PortableRootInputs, derive_portable_path_roots


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def run_ops(app_root: Path, *args: str, expect: int = 0, defaults: bool = False) -> tuple[subprocess.CompletedProcess[str], dict]:
    cmd = [
        sys.executable,
        str(ROOT / "enterprise" / "ops" / "runner.py"),
        *args,
        "--app-root",
        str(app_root),
    ]
    if not defaults:
        cmd.extend(["--output-dir", str(app_root / "ops_artifacts"),
                    "--log-file", str(app_root / "logs" / "ops" / "jobs.jsonl")])
    result = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, env=os.environ.copy())
    assert result.returncode == expect, result.stderr + result.stdout
    report_path = Path(result.stdout.strip().split(": ", 1)[1])
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["_report_path"] = str(report_path)
    return result, report


def run_ops_in_process(app_root: Path, roots, *args: str, expect: int = 0) -> tuple[str, dict | None]:
    old_roots = runner_module.PATH_ROOTS
    runner_module.PATH_ROOTS = roots
    stdout = io.StringIO()
    try:
        with contextlib.redirect_stdout(stdout):
            code = runner_module.main([*args, "--app-root", str(app_root)])
    finally:
        runner_module.PATH_ROOTS = old_roots
    output = stdout.getvalue()
    assert code == expect, output
    if expect != 0:
        return output, None
    report_path = Path(output.strip().split(": ", 1)[1])
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["_report_path"] = str(report_path)
    return output, report


def create_sample_app(app_root: Path) -> dict[str, str]:
    write_text(app_root / "VERSION", "2026.07.test\n")
    write_text(app_root / "main.py", "# sample app\n")
    write_text(app_root / "enterprise" / "__init__.py", "")
    write_text(app_root / "enterprise-static" / "login.html", "<html></html>\n")
    write_text(app_root / "static" / "index.html", "<html></html>\n")
    write_text(app_root / "workflows" / "sample.json", "{}\n")
    write_text(app_root / "API" / "sample.py", "# sample api\n")
    write_text(app_root / "enterprise.env", "JWT_SECRET=super-secret-value\nADMIN_USERNAME=admin\n")
    write_text(app_root / "API" / ".env", "API_PROVIDER_CUSTOM_API_KEY=secret-key-value\n")
    write_text(app_root / "data" / "canvases" / "canvas-a.json", "{}\n")
    write_text(app_root / "data" / "canvases" / "canvas-b.json", "{}\n")
    write_text(app_root / "data" / "conversations" / "conversation-a.json", "{}\n")
    write_text(app_root / "assets" / "output" / "a.png", "image\n")
    write_text(app_root / "output" / "legacy.txt", "legacy\n")

    owned_history = {
        "type": "online",
        "timestamp": 1,
        "outputs": ["/assets/output/a.png"],
        "prompt": "owned",
        "model": "test",
    }
    missing_owner_history = {
        "type": "online",
        "timestamp": 2,
        "outputs": ["/assets/output/missing-owner.png"],
        "prompt": "missing",
        "model": "test",
    }
    write_json(app_root / "history.json", [owned_history, missing_owner_history])

    db_path = app_root / "data" / "enterprise.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE user_history_map (
                history_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL
            );
            CREATE TABLE user_canvas_map (
                user_id TEXT NOT NULL,
                canvas_id TEXT PRIMARY KEY
            );
            CREATE TABLE user_conversation_map (
                user_id TEXT NOT NULL,
                conversation_id TEXT PRIMARY KEY
            );
            CREATE TABLE user_resource_map (
                user_id TEXT NOT NULL,
                resource_url TEXT PRIMARY KEY
            );
            """
        )
        conn.execute(
            "INSERT INTO user_history_map (history_id, user_id) VALUES (?, ?)",
            (history_id_for_record(owned_history), "user-a"),
        )
        conn.execute(
            "INSERT INTO user_history_map (history_id, user_id) VALUES (?, ?)",
            ("hist_stale_owner", "user-a"),
        )
        conn.execute("INSERT INTO user_canvas_map (user_id, canvas_id) VALUES (?, ?)", ("user-a", "canvas-a"))
        conn.execute("INSERT INTO user_canvas_map (user_id, canvas_id) VALUES (?, ?)", ("user-a", "canvas-stale"))
        conn.execute(
            "INSERT INTO user_conversation_map (user_id, conversation_id) VALUES (?, ?)",
            ("user-a", "conversation-a"),
        )
        conn.execute(
            "INSERT INTO user_resource_map (user_id, resource_url) VALUES (?, ?)",
            ("user-a", "/assets/output/a.png"),
        )
        conn.execute(
            "INSERT INTO user_resource_map (user_id, resource_url) VALUES (?, ?)",
            ("user-a", "/assets/output/missing.png"),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "owned_history_id": history_id_for_record(owned_history),
        "missing_owner_history_id": history_id_for_record(missing_owner_history),
    }


def test_portable_operation_targets() -> None:
    with tempfile.TemporaryDirectory(prefix="ice-ops-portable-targets-") as raw_tmp:
        root = Path(raw_tmp)
        roots = derive_portable_path_roots(PortableRootInputs(root / "install", root / "local"), "release-A")
        # Immutable release and mutable installation have different roots.
        create_sample_app(roots.APP_ROOT)
        create_sample_app(roots.INSTALL_ROOT)
        write_text(roots.CONFIG_ROOT / "enterprise.env", "EXAMPLE=private-value")
        write_text(roots.CONFIG_ROOT / "API/.env", "EXAMPLE=private-api-value")
        write_json(roots.DATA_ROOT / "history.json", [{"timestamp": 123}])
        write_json(roots.DATA_ROOT / "history.json.pending", [{"timestamp": 124}])
        write_json(roots.DATA_ROOT / "canvas-tasks/test.json", {"id": "test"})
        write_text(roots.UPLOAD_ROOT / "assets/.blobs/fixture", "fixture-media")
        write_text(roots.UPLOAD_ROOT / "output/example.txt", "result")
        write_json(roots.STATE_ROOT / "current-release.json", {
            "schema_version": "env-1b1b-current-release-v1", "release_id": "release-A",
            "app_root_relative": "releases/release-A", "manifest_sha256": "a" * 64,
            "activated_at": "2026-12-12T00:00:00Z", "previous_release_id": None,
        })
        with contextlib.closing(sqlite3.connect(roots.DATA_ROOT / "enterprise.db")) as db, db:
            db.execute("CREATE TABLE only_in_active_data(id INTEGER)")
            db.execute("INSERT INTO only_in_active_data VALUES(42)")

        _, inventory = run_ops_in_process(
            roots.APP_ROOT,
            roots,
            "inventory",
            "--output-dir",
            "inventory-output",
            "--log-file",
            "portable/jobs.jsonl",
            "--job-id",
            "portable-inventory",
        )
        assert inventory is not None
        assert Path(inventory["_report_path"]).is_relative_to(roots.STAGING_ROOT / "reports")
        assert (roots.LOG_ROOT / "ops" / "portable" / "jobs.jsonl").is_file()
        assert not (roots.APP_ROOT / "ops_artifacts").exists()
        assert not (roots.APP_ROOT / "logs").exists()

        _, backup = run_ops_in_process(
            roots.APP_ROOT,
            roots,
            "backup",
            "--output-dir",
            "backup-output",
            "--log-file",
            "backup/jobs.jsonl",
            "--backup-root",
            "snapshots",
            "--backup-id",
            "backup-id",
            "--execute",
        )
        assert backup is not None
        assert Path(backup["backup_dir"]).is_relative_to(roots.BACKUP_ROOT / "snapshots")
        assert (Path(backup["backup_dir"]) / "backup-manifest.json").is_file()
        assert not (roots.APP_ROOT / "ops_backups").exists()
        # Exercise the standalone command used by the Windows wrapper too.
        _, external_backup = run_ops(roots.APP_ROOT, "backup", "--execute", defaults=True)
        assert Path(external_backup["backup_dir"]).resolve().is_relative_to(roots.BACKUP_ROOT.resolve())
        assert (roots.LOG_ROOT / "ops/jobs.jsonl").is_file()
        assert not (roots.APP_ROOT / "logs").exists()
        run_ops_in_process(roots.APP_ROOT, runner_module.PATH_ROOTS, "inventory",
                           "--log-file", str(roots.APP_ROOT / "logs/jobs.jsonl"), expect=1)
        assert not (roots.APP_ROOT / "logs").exists()
        assert external_backup["layout"] == "portable"
        assert external_backup["sqlite_quick_check"] == "ok"
        assert (Path(external_backup["backup_dir"]) / "app/config/API/.env").is_file()
        assert backup["status"] == "pass" and backup["sqlite_quick_check"] == "ok"
        assert "private-value" not in json.dumps(backup)
        restored = Path(backup["backup_dir"]) / "app"
        assert (restored / "config/enterprise.env").read_text() == "EXAMPLE=private-value"
        assert (restored / "data/uploads/assets/.blobs/fixture").read_text() == "fixture-media"
        assert (restored / "data/canvas-tasks/test.json").is_file()
        assert not (restored / "history.json").exists()
        with contextlib.closing(sqlite3.connect(restored / "data/enterprise.db")) as check:
            assert check.execute("SELECT id FROM only_in_active_data").fetchone() == (42,)
        from enterprise.history_records import read_records, recover_pending
        restored_history = root / "restore-drill/history.json"
        restored_history.parent.mkdir()
        for name in ("history.json", "history.json.pending"):
            (restored_history.parent / name).write_bytes((restored / "data" / name).read_bytes())
        assert recover_pending(restored_history) == 1
        assert read_records(restored_history) == [{"timestamp": 124}, {"timestamp": 123}]

        external_report = root / "external reports"
        _, external = run_ops_in_process(
            roots.APP_ROOT,
            roots,
            "inventory",
            "--output-dir",
            str(external_report),
            "--log-file",
            str(root / "external logs" / "jobs.jsonl"),
            "--job-id",
            "portable-external",
        )
        assert external is not None
        assert Path(external["_report_path"]).is_relative_to(external_report)

        # --app-root is expanded by the CLI even when TEMP uses an 8.3 name.
        # A different release under the same installation must still fail.
        other = roots.RELEASE_ROOT / "release-B"
        other.mkdir()
        run_ops_in_process(other, roots, "inventory", "--output-dir", "reports", expect=1)
        for bad_target in (roots.APP_ROOT, roots.APP_ROOT / "ops_artifacts", other, roots.INSTALL_ROOT,
                           roots.INSTALL_ROOT.resolve()):
            run_ops_in_process(
                roots.APP_ROOT,
                roots,
                "inventory",
                "--output-dir",
                str(bad_target),
                "--log-file",
                "reject/jobs.jsonl",
                "--job-id",
                "reject-app-root",
                expect=1,
            )

        import enterprise.paths as paths_module

        marked = roots.STAGING_ROOT / "reports" / "marked"
        marked.mkdir(parents=True)
        original_lstat = paths_module.os.lstat

        def marked_lstat(path):
            if Path(path) == marked:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            return original_lstat(path)

        paths_module.os.lstat = marked_lstat
        try:
            run_ops_in_process(
                roots.APP_ROOT,
                roots,
                "inventory",
                "--output-dir",
                str(marked),
                "--log-file",
                "reject-reparse/jobs.jsonl",
                "--job-id",
                "reject-reparse",
                expect=1,
            )
        finally:
            paths_module.os.lstat = original_lstat


def create_release(release_root: Path, forbidden: bool = False) -> None:
    write_text(release_root / "app" / "VERSION", "2026.07.test\n")
    write_text(release_root / "app" / "main.py", "# release\n")
    write_text(release_root / "app" / "enterprise" / "__init__.py", "")
    write_json(release_root / "manifest" / "release-manifest.json", {"source_commit": "abc123"})
    if forbidden:
        write_text(release_root / "app" / "assets" / "output" / "leak.png", "runtime\n")


def run_all() -> None:
    with tempfile.TemporaryDirectory(prefix="ice-ops-runner-") as raw_tmp:
        app_root = Path(raw_tmp)
        ids = create_sample_app(app_root)

        _, inventory = run_ops(app_root, "inventory")
        assert inventory["status"] == "pass"
        assert inventory["inventory"]["env_keys"]["enterprise.env"] == ["ADMIN_USERNAME", "JWT_SECRET"]
        assert "super-secret-value" not in json.dumps(inventory, ensure_ascii=False)
        assert "secret-key-value" not in json.dumps(inventory, ensure_ascii=False)

        _, data_check = run_ops(app_root, "check-data")
        assert data_check["status"] == "warn"
        assert data_check["checks"]["history"]["missing_owner_count"] == 1
        assert data_check["checks"]["history"]["owner_without_record_count"] == 1
        assert ids["missing_owner_history_id"] in data_check["checks"]["history"]["missing_owner_samples"]
        assert data_check["checks"]["canvases"]["files_without_owner_count"] == 1
        assert data_check["checks"]["canvases"]["owners_without_file_count"] == 1
        assert data_check["checks"]["resources"]["missing_file_count"] == 1

        _, dry_backup = run_ops(
            app_root,
            "backup",
            "--backup-root",
            str(app_root.parent / "backups"),
        )
        assert dry_backup["dry_run"] is True
        assert not Path(dry_backup["backup_dir"]).exists()
        assert "super-secret-value" not in json.dumps(dry_backup, ensure_ascii=False)

        api_env_path = app_root / "API" / ".env"
        api_env_path.unlink()
        _, missing_api_env_backup = run_ops(
            app_root,
            "backup",
            "--backup-root",
            str(app_root.parent / "backups"),
        )
        assert missing_api_env_backup["status"] == "warn"
        assert "API/.env missing" in missing_api_env_backup["warnings"]
        sensitive_files = {item["path"]: item for item in missing_api_env_backup["sensitive_files"]}
        assert sensitive_files["API/.env"]["exists"] is False
        assert sensitive_files["API/.env"]["env_keys"] == []
        write_text(api_env_path, "API_PROVIDER_CUSTOM_API_KEY=secret-key-value\n")

        live_conn = sqlite3.connect(app_root / "data" / "enterprise.db")
        try:
            live_conn.execute("PRAGMA journal_mode=WAL")
            live_conn.execute(
                "CREATE TABLE IF NOT EXISTS ops_backup_probe (id INTEGER PRIMARY KEY, value TEXT)"
            )
            live_conn.execute("INSERT INTO ops_backup_probe (value) VALUES (?)", ("wal-backed-commit",))
            live_conn.commit()
            source_db = app_root / "data" / "enterprise.db"
            source_size_before_backup = source_db.stat().st_size
            source_sha256_before_backup = sha256_file(source_db)

            _, executed_backup = run_ops(
                app_root,
                "backup",
                "--backup-root",
                str(app_root.parent / "backups"),
                "--execute",
            )
        finally:
            live_conn.close()
        assert executed_backup["dry_run"] is False
        assert executed_backup["status"] == "pass"
        assert executed_backup["sqlite_backup_method"] == "sqlite3.Connection.backup"
        assert executed_backup["sqlite_backup_status"] == "success"
        assert executed_backup["source_database_relative_path"] == "data/enterprise.db"
        assert executed_backup["source_database_size_bytes"] == source_size_before_backup
        assert executed_backup["source_database_sha256"] == source_sha256_before_backup
        assert executed_backup["source_database_journal_mode"] == "wal"
        backup_dir = Path(executed_backup["backup_dir"])
        backup_db = backup_dir / "app" / "data" / "enterprise.db"
        assert (backup_dir / "app" / "history.json").exists()
        assert (backup_dir / "app" / "API" / ".env").exists()
        assert backup_db.exists()
        assert not (backup_dir / "app" / "data" / "enterprise.db-wal").exists()
        assert not (backup_dir / "app" / "data" / "enterprise.db-shm").exists()
        assert (backup_dir / "backup-manifest.json").exists()
        with contextlib.closing(sqlite3.connect(backup_db)) as backup_conn:
            row = backup_conn.execute(
                "SELECT value FROM ops_backup_probe ORDER BY id DESC LIMIT 1"
            ).fetchone()
        assert row and row[0] == "wal-backed-commit"

        bad_sqlite_root = app_root.parent / "bad-sqlite-app"
        write_text(bad_sqlite_root / "enterprise.env", "JWT_SECRET=bad\n")
        write_text(bad_sqlite_root / "API" / ".env", "API_PROVIDER_CUSTOM_API_KEY=bad\n")
        write_text(bad_sqlite_root / "data" / "enterprise.db", "not a sqlite database\n")
        _, failed_sqlite_backup = run_ops(
            bad_sqlite_root,
            "backup",
            "--backup-root",
            str(app_root.parent / "bad-sqlite-backups"),
            "--execute",
            expect=2,
        )
        assert failed_sqlite_backup["status"] == "fail"
        assert failed_sqlite_backup["sqlite_backup_method"] == "sqlite3.Connection.backup"
        assert failed_sqlite_backup["sqlite_backup_status"] == "failed"
        assert Path(failed_sqlite_backup["_report_path"]).exists()

        bad_release = app_root.parent / "bad-release"
        create_release(bad_release, forbidden=True)
        _, release_report = run_ops(app_root, "validate-release", "--release", str(bad_release), expect=2)
        assert release_report["status"] == "fail"
        assert release_report["forbidden_path_count"] == 1

        wrapped_release = app_root.parent / "wrapped-release"
        write_text(wrapped_release / "Infinite-Canvas-Enterprise" / "data" / "enterprise.db", "db")
        write_text(wrapped_release / "Infinite-Canvas-Enterprise" / "assets" / "output" / "a.png", "image")
        write_text(wrapped_release / "release-root" / "app" / "history.json", "[]")
        write_text(wrapped_release / "some-wrapper" / "API" / ".env", "SECRET=value\n")
        _, wrapped_report = run_ops(app_root, "validate-release", "--release", str(wrapped_release), expect=2)
        assert wrapped_report["status"] == "fail"
        assert wrapped_report["forbidden_path_count"] == 4

        unsafe_zip = app_root.parent / "unsafe-release.zip"
        with zipfile.ZipFile(unsafe_zip, "w") as archive:
            archive.writestr("../data/enterprise.db", "unsafe")
        _, unsafe_report = run_ops(app_root, "validate-release", "--release", str(unsafe_zip), expect=2)
        assert unsafe_report["status"] == "fail"
        assert unsafe_report["forbidden_path_count"] == 1

        windows_unsafe_zip = app_root.parent / "windows-unsafe-release.zip"
        with zipfile.ZipFile(windows_unsafe_zip, "w") as archive:
            archive.writestr("C:/release/main.py", "unsafe")
            archive.writestr("D:\\release\\main.py", "unsafe")
            archive.writestr("\\\\server\\share\\main-backslash.py", "unsafe")
            archive.writestr("//server/share/main-slash.py", "unsafe")
        _, windows_unsafe_report = run_ops(
            app_root,
            "validate-release",
            "--release",
            str(windows_unsafe_zip),
            expect=2,
        )
        assert windows_unsafe_report["status"] == "fail"
        assert windows_unsafe_report["forbidden_path_count"] == 4

        good_release = app_root.parent / "good-release"
        create_release(good_release, forbidden=False)
        _, upgrade_plan = run_ops(
            app_root,
            "prepare-upgrade",
            "--release",
            str(good_release),
            "--backup-manifest",
            dry_backup["_report_path"],
            "--data-check-report",
            data_check["_report_path"],
            "--target-commit",
            "target-commit",
            "--maintenance-window",
            "03:00-05:00",
            expect=2,
        )
        assert upgrade_plan["status"] == "blocked"
        assert any("dry-run" in blocker for blocker in upgrade_plan["blockers"])
        assert any(step["phase"] == "rollback-decision" for step in upgrade_plan["steps"])
        assert all("No " in item for item in upgrade_plan["not_executed"])

        log_path = app_root / "logs" / "ops" / "jobs.jsonl"
        assert log_path.exists()
        logs = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        assert any(item["event"] == "started" and item["command"] == "inventory" for item in logs)
        assert any(item["event"] == "finished" and item["command"] == "prepare-upgrade" for item in logs)
    test_portable_operation_targets()


if __name__ == "__main__":
    run_all()
    print("ops runner checks passed")
