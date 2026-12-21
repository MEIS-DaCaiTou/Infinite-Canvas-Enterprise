"""Tracked-file drift gate for the ENV-1B1A APP_ROOT write audit.

The scanner is deliberately a conservative maintenance control, not a proof
that static analysis can discover every possible write. It combines Python AST
inspection, focused script inspection, stable call fingerprints, frozen
operation counts, and active flow anchors.
"""

from __future__ import annotations

import ast
import hashlib
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence


# W25 was a tracked copy of a generated batch file. Keep its ID retired.
# The generator and its writes remain covered by W24 (schedule_self_restart).
_FLOW_IDS = frozenset(f"W{number:02d}" for number in range(1, 51) if number != 25)
_SCANNED_SUFFIXES = frozenset({".bat", ".cmd", ".js", ".ps1", ".py"})
_EXCLUDED_PREFIXES = ("enterprise/tests/", "enterprise-static/", "static/")
_PATH_METHODS = frozenset(
    {"mkdir", "rename", "replace", "rmdir", "touch", "unlink", "write_bytes", "write_text"}
)
_OS_WRITES = frozenset(
    {"link", "makedirs", "mkdir", "remove", "removedirs", "rename", "replace", "rmdir", "unlink"}
)
_SHUTIL_WRITES = frozenset({"copy", "copy2", "copyfile", "copytree", "move", "rmtree"})
_TEMP_WRITES = frozenset({"NamedTemporaryFile", "TemporaryDirectory", "mkdtemp", "mkstemp"})
_SCRIPT_WRITE_PATTERN = re.compile(
    r"(?i)(?:Out-File|Set-Content|Add-Content|New-Item|Copy-Item|Move-Item|Remove-Item|"
    r"Start-Transcript|Invoke-WebRequest[^\r\n]*-OutFile|localStorage\.setItem|>>\s*(?!nul\b|\$null\b))"
)


@dataclass(frozen=True, order=True)
class WriteSite:
    file: str
    symbol: str
    operation: str
    fingerprint: str
    line: int

    @property
    def operation_key(self) -> tuple[str, str, str]:
        return self.file, self.symbol, self.operation


@dataclass(frozen=True, order=True)
class ParseFailure:
    file: str
    code: str


@dataclass(frozen=True)
class AuditScan:
    scanned_files: tuple[str, ...]
    excluded_files: tuple[str, ...]
    parse_failures: tuple[ParseFailure, ...]
    sites: tuple[WriteSite, ...]


@dataclass(frozen=True, order=True)
class AuditMapping:
    file: str
    symbol: str
    operation: str
    expected_count: int
    flow_id: str

    @property
    def operation_key(self) -> tuple[str, str, str]:
        return self.file, self.symbol, self.operation


@dataclass(frozen=True, order=True)
class FlowAnchor:
    flow_id: str
    file: str
    symbol: str | None = None


@dataclass(frozen=True)
class AuditResult:
    scan: AuditScan
    mapped_sites: int
    site_manifest_digest: str
    uncovered_sites: tuple[WriteSite, ...]
    stale_mappings: tuple[str, ...]
    missing_flow_anchors: tuple[str, ...]
    invalid_flow_ids: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not (
            self.scan.parse_failures
            or self.uncovered_sites
            or self.stale_mappings
            or self.missing_flow_anchors
            or self.invalid_flow_ids
        )

    @property
    def statistics(self) -> dict[str, int]:
        return {
            "scanned_files": len(self.scan.scanned_files),
            "excluded_files": len(self.scan.excluded_files),
            "parse_failures": len(self.scan.parse_failures),
            "detected_sites": len(self.scan.sites),
            "mapped_sites": self.mapped_sites,
            "uncovered_sites": len(self.uncovered_sites),
            "stale_audit_mappings": len(self.stale_mappings),
        }


def _call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _write_open(call: ast.Call, full_name: str) -> bool:
    if full_name == "open":
        mode_index = 1
    elif full_name.endswith(".open"):
        mode_index = 0
    else:
        return False
    mode: str | None = "r"
    if len(call.args) > mode_index:
        value = call.args[mode_index]
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            mode = value.value
        elif full_name == "open":
            mode = None
    for keyword in call.keywords:
        if keyword.arg == "mode":
            mode = str(keyword.value.value) if isinstance(keyword.value, ast.Constant) else None
    return mode is None or any(character in mode for character in "wax+")


def _operation(call: ast.Call) -> str:
    full_name = _call_name(call.func)
    attribute = call.func.attr if isinstance(call.func, ast.Attribute) else full_name
    if _write_open(call, full_name):
        return "open-write"
    if attribute in _PATH_METHODS:
        if attribute != "replace":
            return attribute
        if full_name == "os.replace" or re.search(
            r"(?:path|source|destination|temporary)\.replace$", full_name
        ):
            return "replace"
    if full_name.startswith("os.") and attribute in _OS_WRITES:
        return full_name
    if full_name.startswith("shutil.") and attribute in _SHUTIL_WRITES:
        return full_name
    if full_name.startswith("tempfile.") and attribute in _TEMP_WRITES:
        return full_name
    if full_name in {
        "json.dump",
        "logging.FileHandler",
        "sqlite3.connect",
        "urllib.request.urlretrieve",
    }:
        return full_name
    if attribute in {"extract", "extractall"} and "zip" in full_name.lower():
        return "zip-extract"
    if attribute == "save":
        return "save"
    return ""


def _fingerprint(operation: str, normalized_call: str) -> str:
    material = f"{operation}\0{normalized_call}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


class _WriteVisitor(ast.NodeVisitor):
    def __init__(self, relative_file: str) -> None:
        self.relative_file = relative_file
        self.stack: list[str] = []
        self.sites: list[WriteSite] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:
        operation = _operation(node)
        if operation:
            normalized_call = ast.dump(node, annotate_fields=True, include_attributes=False)
            self.sites.append(
                WriteSite(
                    file=self.relative_file,
                    symbol=".".join(self.stack) or "<module>",
                    operation=operation,
                    fingerprint=_fingerprint(operation, normalized_call),
                    line=node.lineno,
                )
            )
        self.generic_visit(node)


def git_tracked_files(repo_root: Path) -> tuple[str, ...]:
    completed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError("git-tracked-files-unavailable")
    try:
        decoded = completed.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError("git-tracked-files-not-utf8") from exc
    return tuple(sorted(item for item in decoded.split("\0") if item))


def _normalize_tracked_file(relative_file: str) -> str:
    normalized = relative_file.replace("\\", "/")
    candidate = Path(normalized)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("tracked-file-outside-repository")
    return candidate.as_posix()


def scan_tracked_files(repo_root: Path, tracked_files: Iterable[str]) -> AuditScan:
    sites: list[WriteSite] = []
    scanned_files: list[str] = []
    excluded_files: list[str] = []
    failures: list[ParseFailure] = []

    for relative in sorted({_normalize_tracked_file(item) for item in tracked_files}):
        path = repo_root / Path(relative)
        if path.suffix.lower() not in _SCANNED_SUFFIXES or relative.startswith(_EXCLUDED_PREFIXES):
            excluded_files.append(relative)
            continue
        scanned_files.append(relative)
        if not path.is_file():
            failures.append(ParseFailure(relative, "tracked-file-missing"))
            continue
        if path.suffix.lower() == ".py":
            try:
                source = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                failures.append(ParseFailure(relative, "python-unicode-decode-error"))
                continue
            except OSError:
                failures.append(ParseFailure(relative, "python-read-error"))
                continue
            try:
                tree = ast.parse(source, filename=relative)
            except SyntaxError:
                failures.append(ParseFailure(relative, "python-syntax-error"))
                continue
            visitor = _WriteVisitor(relative)
            visitor.visit(tree)
            sites.extend(visitor.sites)
            continue

        try:
            text = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            failures.append(ParseFailure(relative, "script-unicode-decode-error"))
            continue
        except OSError:
            failures.append(ParseFailure(relative, "script-read-error"))
            continue
        for line_number, line in enumerate(text.splitlines(), start=1):
            match = _SCRIPT_WRITE_PATTERN.search(line)
            if match is None:
                continue
            normalized = " ".join(line.strip().split())
            sites.append(
                WriteSite(
                    relative,
                    "<script>",
                    "script-write",
                    _fingerprint("script-write", normalized),
                    line_number,
                )
            )

    return AuditScan(
        scanned_files=tuple(scanned_files),
        excluded_files=tuple(excluded_files),
        parse_failures=tuple(sorted(failures)),
        sites=tuple(sorted(sites)),
    )


def _defined_symbols(path: Path, relative_file: str) -> tuple[set[str], str | None]:
    try:
        source = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return set(), "anchor-unicode-decode-error"
    except OSError:
        return set(), "anchor-read-error"
    try:
        tree = ast.parse(source, filename=relative_file)
    except SyntaxError:
        return set(), "anchor-syntax-error"
    defined = {"<module>"}
    stack: list[str] = []

    class DefinitionVisitor(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            stack.append(node.name)
            defined.add(".".join(stack))
            self.generic_visit(node)
            stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

    DefinitionVisitor().visit(tree)
    return defined, None


def validate_flow_anchors(repo_root: Path, anchors: Sequence[FlowAnchor]) -> tuple[str, ...]:
    missing: list[str] = []
    symbol_cache: dict[str, tuple[set[str], str | None]] = {}
    for anchor in anchors:
        path = repo_root / Path(anchor.file)
        if not path.is_file():
            missing.append(f"{anchor.flow_id}:missing-file:{anchor.file}")
            continue
        if anchor.symbol is None:
            continue
        if path.suffix.lower() != ".py":
            missing.append(f"{anchor.flow_id}:symbol-on-non-python:{anchor.file}")
            continue
        if anchor.file not in symbol_cache:
            symbol_cache[anchor.file] = _defined_symbols(path, anchor.file)
        defined, failure = symbol_cache[anchor.file]
        if failure:
            missing.append(f"{anchor.flow_id}:{failure}:{anchor.file}")
        elif anchor.symbol not in defined:
            missing.append(f"{anchor.flow_id}:missing-symbol:{anchor.file}:{anchor.symbol}")
    return tuple(sorted(missing))


def evaluate_scan(
    scan: AuditScan,
    mappings: Sequence[AuditMapping],
    anchors: Sequence[FlowAnchor],
    *,
    required_flow_ids: frozenset[str] = _FLOW_IDS,
    missing_flow_anchors: Sequence[str] = (),
) -> AuditResult:
    expected: dict[tuple[str, str, str], AuditMapping] = {}
    invalid_flow_ids = sorted(
        {
            item.flow_id
            for item in (*mappings, *anchors)
            if item.flow_id not in required_flow_ids
        }
    )
    for mapping in mappings:
        if mapping.operation_key in expected:
            raise ValueError("duplicate-audit-mapping")
        if mapping.expected_count < 1:
            raise ValueError("invalid-audit-expected-count")
        expected[mapping.operation_key] = mapping

    actual = Counter(site.operation_key for site in scan.sites)
    uncovered: list[WriteSite] = []
    mapped_count = 0
    sites_by_key: dict[tuple[str, str, str], list[WriteSite]] = {}
    for site in scan.sites:
        sites_by_key.setdefault(site.operation_key, []).append(site)
    for key, sites in sites_by_key.items():
        mapping = expected.get(key)
        allowed = mapping.expected_count if mapping is not None else 0
        mapped_count += min(len(sites), allowed)
        uncovered.extend(sorted(sites)[allowed:])

    stale: list[str] = []
    for key, mapping in sorted(expected.items()):
        count = actual.get(key, 0)
        if count != mapping.expected_count:
            stale.append(
                f"{mapping.flow_id}:{mapping.file}:{mapping.symbol}:{mapping.operation}:"
                f"expected={mapping.expected_count}:actual={count}"
            )

    anchored_flows = {anchor.flow_id for anchor in anchors}
    for flow_id in sorted(required_flow_ids - anchored_flows):
        stale.append(f"{flow_id}:missing-flow-anchor-declaration")

    return AuditResult(
        scan=scan,
        mapped_sites=mapped_count,
        site_manifest_digest="",
        uncovered_sites=tuple(sorted(uncovered)),
        stale_mappings=tuple(stale),
        missing_flow_anchors=tuple(sorted(missing_flow_anchors)),
        invalid_flow_ids=tuple(invalid_flow_ids),
    )


_MAIN_SYMBOLS = frozenset(
    {
        "<module>", "_local_upload_item", "_write_local_upload_classification",
        "apimart_upload_file_payload", "apimart_upload_payload_from_bytes",
        "batch_crop_asset_library_items", "caption_local_assets", "cleanup_expired_canvas_trash",
        "codex_chat_text", "codex_postprocess_image_to_requested_size", "codex_prepare_local_media",
        "codex_reference_paths", "compress_data_url_image", "convert_output_to_jpg",
        "create_asset_library_category", "create_local_asset_folder", "delete_asset_library_category",
        "delete_conversation", "delete_history", "delete_local_assets", "delete_project",
        "delete_workflow", "download_comfy_output", "download_github_update_files", "download_image",
        "download_modelscope_update_files", "ensure_runtime_config_files", "export_smart_canvas_group",
        "gemini_cli_chat_text", "generate_angle_cloud", "generate_cloud", "generate_codex_provider_image",
        "generate_gemini_cli_provider_image", "generate_jimeng_provider_image", "generate_jimeng_video",
        "generate_video_preview_image", "image_jpeg._build", "image_output_meta",
        "image_path_to_data_url", "image_size_from_reference", "import_canvas_workflow",
        "import_local_assets_from_urls", "import_local_image_file", "jimeng_local_output_url",
        "jimeng_prepare_local_media", "make_asset_library_item", "make_workflow_library_item_from_bytes",
        "media_preview._build_preview", "migrate_asset_library_into_dirs",
        "migrate_double_extension_uploads", "migrate_mislabeled_image_extensions", "move_local_assets",
        "ms_generate", "poll_angle_cloud", "purge_canvas", "reference_to_data_url",
        "remove_asset_library_file", "rename_local_asset_folder", "rename_local_asset_item",
        "rollback_update", "run_codex_cli", "runninghub_store_remote_output", "save_ai_image_to_output",
        "save_api_providers", "save_asset_library", "save_canvas", "save_comfy_text_output",
        "save_conversation", "save_local_asset_caption", "save_projects", "save_prompt_libraries",
        "save_remote_video_to_output", "save_runninghub_workflow_store", "save_to_history",
        "save_workflow_config", "schedule_self_restart", "shared_folders_save",
        "smart_group_export_folder", "update_canvas_meta", "update_env_values", "update_from_github",
        "upload_ai_base64", "upload_ai_reference", "upload_local_assets", "upload_workflow", "user_dir",
        "video_reference_to_frame_data_urls", "xlsx_embedded_image_data_urls",
    }
)

_MAIN_FLOW_BY_SYMBOL = {symbol: "W17" for symbol in _MAIN_SYMBOLS}
_MAIN_FLOW_BY_SYMBOL.update(
    {
        "<module>": "W02",
        "ensure_runtime_config_files": "W05",
        "update_env_values": "W06",
        "save_to_history": "W07", "delete_history": "W07",
        "save_conversation": "W08", "delete_conversation": "W08",
        "save_canvas": "W09", "save_projects": "W09", "update_canvas_meta": "W09",
        "delete_project": "W09", "purge_canvas": "W09",
        "_read_canvas_for_listing": "W09",
        "_save_character_voice": "W15",
        "save_asset_library": "W10", "save_prompt_libraries": "W10",
        "shared_folders_save": "W10", "save_runninghub_workflow_store": "W10",
        "save_api_providers": "W11",
        "upload_workflow": "W12", "save_workflow_config": "W12", "delete_workflow": "W12",
        "_copy_shipped_workflow_to_user": "W12",
        "make_workflow_library_item_from_bytes": "W12", "import_canvas_workflow": "W12",
        "_local_upload_item": "W13", "_write_local_upload_classification": "W13",
        "apimart_upload_file_payload": "W13", "apimart_upload_payload_from_bytes": "W13",
        "import_local_assets_from_urls": "W13", "import_local_image_file": "W13",
        "upload_ai_base64": "W13", "upload_ai_reference": "W13", "upload_local_assets": "W13",
        "batch_crop_asset_library_items": "W14", "caption_local_assets": "W14",
        "create_asset_library_category": "W14", "create_local_asset_folder": "W14",
        "delete_asset_library_category": "W14", "delete_local_assets": "W14",
        "make_asset_library_item": "W14", "move_local_assets": "W14",
        "remove_asset_library_file": "W14", "rename_local_asset_folder": "W14",
        "rename_local_asset_item": "W14", "save_local_asset_caption": "W14",
        "download_comfy_output": "W15", "download_image": "W15", "generate_angle_cloud": "W15",
        "generate_cloud": "W15", "generate_codex_provider_image": "W15",
        "generate_gemini_cli_provider_image": "W15", "generate_jimeng_provider_image": "W15",
        "generate_jimeng_video": "W15", "generate_video_preview_image": "W15",
        "poll_angle_cloud": "W15", "runninghub_store_remote_output": "W15",
        "publish_receipted_image": "W15", "save_ai_image_to_output.save": "W15",
        "save_ai_image_to_output": "W15", "save_comfy_text_output": "W15",
        "save_remote_video_to_output": "W15",
        "image_jpeg._build": "W16", "media_preview._build_preview": "W16",
        "migrate_asset_library_into_dirs": "W20", "migrate_double_extension_uploads": "W21",
        "migrate_mislabeled_image_extensions": "W21",
        "download_github_update_files": "W22", "download_modelscope_update_files": "W22",
        "update_from_github": "W23", "rollback_update": "W23",
        "schedule_self_restart": "W24",
    }
)

_OTHER_FLOW_BY_SYMBOL: dict[tuple[str, str], str] = {
    # Optional upload preparation encodes to BytesIO only; no APP_ROOT or source
    # asset is written. Keep this explicit save call in the existing upload flow.
    ("enterprise/comfy_input_images.py", "prepare_image"): "W13",
    # Reference normalization and foreground masks encode into BytesIO only.
    ("enterprise/image_reference_preparation.py", "ImageReferencePreparation._one"): "W13",
    ("enterprise/image_segmentation.py", "segment_data_url"): "W13",
    # CAS uploads stage and publish only beneath UPLOAD_ROOT/assets/.blobs;
    # cleanup unlinks this invocation's .part file, never a published blob.
    # The legacy fallback retains its UPLOAD_ROOT/assets destination boundary.
    ("enterprise/media/drivers.py", "LocalCasDriver.stage_stream"): "W13",
    ("enterprise/media/drivers.py", "LocalCasDriver.publish_staged"): "W13",
    ("enterprise/media/ingest.py", "_legacy_fallback_write"): "W13",
    ("enterprise/media/ingest.py", "ingest_media_stream"): "W13",
    # Explicit connections are gated on the existing instance database and
    # matching upload root; opening them neither adopts nor migrates a schema.
    ("enterprise/media/ingest.py", "_open_existing_db_if_v6_ready"): "W18",
    ("enterprise/media/resolver.py", "_open_readonly_db_if_exists"): "W18",
    # The conservative scanner sees raw_path.replace as a path operation;
    # this normalization call changes only a string, with no filesystem write.
    ("enterprise/media/paths.py", "_split_clean_segments"): "W13",
    # Chunked archive imports stage only beneath CACHE_ROOT/archive_imports/<sid>,
    # write finalized canvas JSON atomically under DATA_ROOT/canvases, and connect
    # exclusively to an existing Schema v6 enterprise database without migrating.
    ("enterprise/media/archive_stream.py", "init_import_session"): "W13",
    ("enterprise/media/archive_stream.py", "write_import_chunk"): "W13",
    ("enterprise/media/archive_stream.py", "_safe_cleanup_staging"): "W13",
    ("enterprise/media/archive_stream.py", "_run_commit_worker"): "W09",
    ("enterprise/media/archive_stream.py", "_open_v6_db"): "W18",
    ("enterprise/media/archive_stream.py", "recover_archive_import_sessions_on_startup"): "W18",
    # Video probing owns a NamedTemporaryFile outside APP_ROOT and unlinks it
    # in finally. Original media and application files remain read-only.
    ("enterprise/video_reference_preparation.py", "VideoReferencePreparation._one"): "W13",
    # Shared atomic primitive; W07/W08/W09 callers retain their own locks/roots.
    ("enterprise/local_json.py", "atomic_write_json"): "W09",
    ("enterprise/local_json.py", "atomic_write_json.publish"): "W09",
    ("enterprise/history_sqlite.py", "_new_file"): "W07",
    ("enterprise/history_sqlite.py", "restore_missing"): "W07",
    ("enterprise/history_sqlite.py", "export_json"): "W07",
    ("enterprise/history_sqlite.py", "_open"): "W07",
    ("enterprise/history_sqlite.py", "migrate"): "W07",
    ("enterprise/history_records.py", "_prepend_records"): "W07",
    ("enterprise/local_json.py", "document_lock"): "W09",
    # Disposable history read projection beside the original DATA_ROOT JSON.
    # Rebuild publishes a complete temporary SQLite file; JSON stays authoritative.
    ("enterprise/history_query_index.py", "HistoryQueryIndex.rebuild"): "W07",
    ("enterprise/history_query_index.py", "_open_existing"): "W07",
    ("enterprise/history_query_index.py", "_open_readonly"): "W07",
    ("tools/check_history_query_index.py", "ownership_snapshot"): "W31",
    # Explicit private media copies use the existing W15 output storage flow.
    # Only this invocation's newly created files are removed after failure.
    ("enterprise/project_results.py", "ProjectResults.reuse"): "W15",
    ("enterprise/shared_canvases.py", "SharedCanvases.reuse"): "W15",
    # Personal UI preferences live under DATA_ROOT, never APP_ROOT. Replacement
    # is atomic within the account directory; cleanup unlinks only its own temp.
    ("enterprise/user_model_preferences.py", "save_preferences"): "W50",
    ("enterprise/db.py", "get_db"): "W18",
    # Explicit developer bootstrap builds a new schema-current database beside
    # its destination and publishes it create-only. Existing instances are checked read-only.
    ("tools/check_development_runtime.py", "initialize_instance"): "W18",
    ("enterprise/db.py", "set_canvas_project"): "W09",
    ("enterprise/interceptors.py", "_write_history_records"): "W07",
    ("enterprise/interceptors.py", "normalize_resource_url"): "W13",
    # Capability-scoped root preparation replaces import-time APP_ROOT mkdirs;
    # it is audited as W02 until the per-flow runtime split is expanded.
    ("enterprise/paths.py", "_create_and_check"): "W02",
    # current-release is an independent STATE_ROOT persistence primitive.
    # W24 remains exclusively the legacy self-restart lifecycle flow.
    ("enterprise/release/current_release.py", "atomic_write_current_release"): "W41",
    ("enterprise/migrations/sec_1b1_role_auth.py", "_open_connection"): "W19",
    ("enterprise/migrations/sqlite_existing.py", "open_existing_sqlite"): "W19",
    ("enterprise/ops/runner.py", "append_jsonl"): "W30",
    ("enterprise/ops/runner.py", "backup_sqlite_database"): "W31",
    ("enterprise/ops/runner.py", "copy_backup_items"): "W31",
    ("enterprise/ops/runner.py", "sqlite_connect_readonly"): "W31",
    ("enterprise/ops/runner.py", "write_json"): "W29",
    ("enterprise/ops/update/download.py", "atomic_download"): "W32",
    ("enterprise/ops/update/http_client.py", "SafeHttpClient.stream"): "W32",
    ("enterprise/ops/update/jobs.py", "UpdateJob.append_log"): "W30",
    ("enterprise/ops/update/jobs.py", "_atomic_json_create"): "W32",
    ("enterprise/ops/update/staging.py", "stage_release_archive"): "W33",
    ("enterprise/release/runtime_provenance.py", "_atomic_write_report"): "W40",
    ("enterprise/release/static_build.py", "_atomic_write_report"): "W40",
    ("enterprise/release/static_build.py", "_copy_tree"): "W40",
    ("enterprise/release/static_build.py", "build_static_tree"): "W40",
    ("enterprise/runtime/launch_context.py", "publish_launch_context"): "W26",
    ("enterprise/runtime/child.py", "_serve"): "W28",
    ("enterprise/runtime/control.py", "_discard_bootstrap_failure"): "W28",
    ("enterprise/runtime/control.py", "_prepare_bootstrap_failure_path"): "W28",
    ("enterprise/runtime/host.py", "_write_bootstrap_failure"): "W28",
    ("enterprise/runtime/logging.py", "RotatingTextLog.__init__"): "W27",
    ("enterprise/runtime/logging.py", "RotatingTextLog._rotate_locked"): "W27",
    ("enterprise/runtime/logging.py", "RotatingTextLog.write"): "W27",
    ("enterprise/runtime/logging.py", "RuntimeLogs.__init__"): "W27",
    ("enterprise/runtime/process.py", "graceful_stop"): "W28",
    ("enterprise/runtime/process.py", "start_process"): "W26",
    ("enterprise/runtime/portable.py", "_prepare_writable_probe_roots"): "W42",
    ("enterprise/runtime/state.py", "RuntimeStateStore.acquire_foreground_lock"): "W26",
    ("enterprise/runtime/state.py", "RuntimeStateStore.clear_stale_lock"): "W26",
    ("enterprise/runtime/state.py", "RuntimeStateStore.consume_commands"): "W26",
    ("enterprise/runtime/state.py", "RuntimeStateStore.initialize"): "W26",
    ("enterprise/runtime/state.py", "RuntimeStateStore.purge_control"): "W26",
    ("enterprise/runtime/state.py", "RuntimeStateStore.release_lock"): "W26",
    ("enterprise/runtime/state.py", "RuntimeStateStore.remove_ack"): "W26",
    ("enterprise/runtime/state.py", "RuntimeStateStore.reconcile_reboot_stale_state"): "W26",
    ("enterprise/runtime/state.py", "RuntimeStateStore._reconcile_stale_state"): "W26",
    ("enterprise/runtime/state.py", "RuntimeStateStore.reserve_lock"): "W26",
    ("enterprise/runtime/state.py", "RuntimeStateStore._reservation_survives_reconcile"): "W26",
    ("enterprise/runtime/state.py", "_atomic_json_replace"): "W26",
    ("enterprise/runtime/writable_probe.py", "probe_writable_root"): "W42",
    ("get-pip.py", "main"): "W35",
    ("get-pip.py", "monkeypatch_for_cert"): "W35",
    ("tools/sec_1b2_local_runner.py", "_write_final_json"): "W19",
    ("tools/sec_1b2_local_runner.py", "_write_new_json"): "W19",
}

_SCRIPT_FLOW_BY_FILE = {
    "tools/chrome-local-asset-importer/popup.js": "W38",
    "tools/jimeng_cli_install.ps1": "W36",
    "tools/jimeng_cli_login.ps1": "W36",
    "tools/ops/windows/run-ops2a-backup-execute.ps1": "W37",
    "tools/ops/windows/run-ops2a-prod-dryrun.ps1": "W37",
    "tools/photoshop-asset-connector/js/agent.js": "W38",
    "tools/photoshop-asset-connector/js/app.js": "W38",
    "tools/photoshop-asset-connector/js/net.js": "W38",
    "安装依赖.bat": "W35",
}


def _flow_for_operation(file: str, symbol: str) -> str:
    if file == "enterprise/canvas_task_journal.py" and symbol in {
        "CanvasTaskJournal._write", "CanvasTaskJournal._restore",
        "CanvasTaskJournal._load_active", "CanvasTaskJournal._publish_active",
        "CanvasTaskJournal._update_active",
    }:
        # SQLite snapshot and its temporary files stay in canvas-tasks/.startup.
        # Atomic task receipts/results live under DATA_ROOT/canvas-tasks;
        # neither an immutable Release nor a provider configuration is written.
        return "W48"
    if file == "enterprise/canvas_task_dispatch.py" and symbol == "CanvasTaskDispatch._remove_input":
        # Private queued input artifacts share the existing DATA_ROOT task
        # boundary; cleanup never deletes referenced media or public results.
        return "W48"
    if file == "enterprise/migrations/versioned.py" and symbol in {
        "_write_new_file", "create_database_backup", "restore_database_backup",
        "preview_legacy_schema_enrollment",
    }:
        # The legacy enrollment preview backs up into an in-memory SQLite
        # connection; it never writes an installed database or APP_ROOT.
        # Keep its explicit connection under the reviewed DATA-MVP-1 flow.
        return "W49"
    if file == "main.py":
        return _MAIN_FLOW_BY_SYMBOL[symbol]
    if file == "enterprise/release/windows_runtime_build.py":
        # ENV-1B2A writes exclusively beneath caller-owned external artifact
        # roots; keep the build pipeline distinct from APP_ROOT release-state
        # and static-staging primitives.
        return "W43"
    if file in {
        "enterprise/release/release_builder_v2.py",
        "enterprise/release/release_manifest_v2.py",
        "tools/build_upgrade_routes.py",
        "tools/build_install_ux_1.py",
        "tools/build_native_entry.py",
        "tools/build_maintenance_assets.py",
    }:
        # OPS Release Manifest v2 and upgrade-route sidecars write only into
        # caller-owned new build or fixture-materialization roots. INSTALL-UX-1
        # likewise copies verified Release assets and compiler output only into
        # caller-owned new artifact roots. The fixed native entry builder has
        # no customer target and also writes only a new external artifact root.
        # None writes the running APP_ROOT.
        return "W44"
    if file in {
        "enterprise/ops/update/mvp.py",
        "enterprise/ops/update/recovery.py",
        "enterprise/update_api.py",
        "enterprise/ops/update/online_prepare.py",
        "enterprise/ops/update/maintenance_assets.py",
        "enterprise/ops/update/sequence.py",
    }:
        # UPDATE-MVP-1 writes bounded job/clearance evidence only beneath
        # STAGING_ROOT, with active locks in STATE_ROOT and newly materialized
        # immutable Releases in RELEASE_ROOT. It never writes the running
        # APP_ROOT in place.
        return "W46"
    if file == "enterprise/fresh_install.py":
        # INSTALL-MVP-1 writes only to a caller-selected new install root. It
        # verifies and materializes an immutable Release, builds a temporary
        # Greenfield database, and publishes the pointer last; APP_ROOT is
        # never treated as mutable application state.
        return "W47"
    if file == "enterprise/install_entry.py" and symbol in {
        "_write_new", "_atomic_publish", "_restore", "EntryPublication.complete", "publish_fixed_entry",
    }:
        # DELIVERY-1 publishes only INSTALL_ROOT/InfiniteCanvas.exe and
        # STATE_ROOT installation identity, lock and owned entry backups.
        # Create-only link or compare-before-replace + exact ownership tokens
        # constrain rollback. Existing business data and APP_ROOT are not
        # writable repair targets; unknown files and recovery locks block.
        return "W47"
    if file == "enterprise/install_repair.py" and symbol in {
        "_runner_lease", "_release_marker", "_rollback", "repair_program", "recover_program",
    }:
        # DELIVERY-1 stopped, same-Release maintenance is an explicit exception
        # to runtime APP_ROOT immutability. A verified external bundle stages a
        # full directory before a fenced, identity-bound rename; retain the old
        # tree and immutable plan/result. Only this operation's locks and trees
        # can be recovered. No database, config, pointer or entry writes.
        return "W47"
    if file == "enterprise/install_entry_repair.py" and symbol in {
        "_runner_lease", "_fill_prepared_marker", "_link_marker", "_publish",
        "_rollback", "_cleanup", "repair_entry_transaction",
    }:
        # Same-Release entry-only maintenance: prepared, identity-bound files
        # in STAGING/STATE and retained Runtime markers on their own volume.
        # Publish/restore only the root EXE and installation record; shared
        # fences and kernel lease prevent concurrent Runtime/maintenance use.
        # Unknown evidence blocks; DATA/CONFIG/APP_ROOT/pointer are read-only.
        return "W47"
    if file == "enterprise/install_repair_status.py" and symbol in {"RepairProgress.__init__", "RepairProgress.emit"}:
        # Bounded display records in STATE/STAGING only; never recovery authority.
        return "W47"
    if file == "enterprise/install_cache.py" and symbol in {
        "_new_json", "_state", "_lease", "setup_cache_session", "clean_cache",
    }:
        # Explicit selected Setup preparation bundles only. The outside ledger
        # binds closed Release files, directory identities and a kernel lease.
        # Unknown/active/recovery-dependent bundles are retained. Quarantine is
        # same-volume; native handle-bound rename/deletion is manually reviewed
        # (not discovered by this AST scanner). No install/business/backup writes.
        return "W47"
    if file == "enterprise/install_lifecycle.py" and symbol in {"_immutable_database_inspection_at", "uninstall_retaining_data", "refresh_installed_proof"}:
        # Offline readonly SQLite (default: sidecars rejected; the upgrade
        # qualifier separately proves empty WAL residue) and immutable lifecycle
        # plans/fences only in STATE_ROOT. Windows object-bound program moves
        # and release_fence are manually reviewed, not discovered by this AST.
        # No database initialization, business overwrite or recursive delete.
        return "W47"
    if file == "enterprise/install_database_preparation.py" and symbol == "_checkpointed_copy":
        # SQLite WAL replay during preflight writes only the private temporary
        # copy of the proven database and WAL. Live replay uses the existing
        # stopped SQLite checkpoint under the offline maintenance fence.
        return "W49"
    if file == "enterprise/install_upgrade.py" and symbol in {"_blob", "_transfer_lock", "upgrade_retained", "recover_upgrade"}:
        # Offline same-schema upgrade delegates app activation to the existing
        # MVP engine. Own STATE journal/lease/fences and exact original/candidate
        # native objects only; Windows owned renames are reviewed separately.
        # Recovery may create-only relink this exact plan's startup fence before
        # WAL preparation; no unknown file overwrite.
        return "W47"
    if file.startswith("tools/validation/windows/env_1b3/"):
        # ENV-1B3 writes only to explicit test-host roots, isolated tamper
        # copies, or development-owned candidate/evidence roots. It never
        # treats the source checkout or a production APP_ROOT as writable.
        return "W45"
    if symbol == "<script>":
        return _SCRIPT_FLOW_BY_FILE[file]
    return _OTHER_FLOW_BY_SYMBOL[(file, symbol)]


# Frozen after reviewing the Git-tracked production scan. The manifest hashes
# every mapped site as (file, symbol, operation, normalized-call fingerprint,
# Wxx flow). Line numbers are deliberately excluded, while duplicate identical
# calls remain duplicate records. Any added/removed/changed call drifts it.
# W15 replaces the generic URL fallback with removal of this invocation's generated partial output.
# W26 covers the shared runtime reconciliation guard and owned-state cleanup.
# W09/W13/W18 include the reviewed CAS upload, chunked archive import, and existing-database boundaries.
# W49 also covers SQLite preflight replay on a private copy of a stopped database and WAL.
EXPECTED_SITE_MANIFEST_DIGEST = "415ef1b6d8677b52a6f817f3d487cec7fb4dfd8e86af31ada17151a62e68b646"

FLOW_ANCHORS: tuple[FlowAnchor, ...] = (
    FlowAnchor("W01", "main.py", "startup_event"),
    FlowAnchor("W02", "main.py", "<module>"),
    FlowAnchor("W03", "main.py", "<module>"),
    FlowAnchor("W04", "main.py", "<module>"),
    FlowAnchor("W05", "main.py", "ensure_runtime_config_files"),
    FlowAnchor("W06", "main.py", "update_env_values"),
    FlowAnchor("W07", "main.py", "save_to_history"),
    FlowAnchor("W08", "main.py", "save_conversation"),
    FlowAnchor("W09", "main.py", "save_canvas"),
    FlowAnchor("W10", "main.py", "save_asset_library"),
    FlowAnchor("W11", "main.py", "save_api_providers"),
    FlowAnchor("W12", "main.py", "upload_workflow"),
    FlowAnchor("W13", "main.py", "upload_local_assets"),
    FlowAnchor("W14", "main.py", "move_local_assets"),
    FlowAnchor("W15", "main.py", "save_ai_image_to_output"),
    FlowAnchor("W16", "main.py", "media_preview._build_preview"),
    FlowAnchor("W17", "main.py", "codex_prepare_local_media"),
    FlowAnchor("W18", "enterprise/db.py", "get_db"),
    FlowAnchor("W19", "enterprise/migrations/sqlite_existing.py", "open_existing_sqlite"),
    FlowAnchor("W20", "main.py", "migrate_asset_library_into_dirs"),
    FlowAnchor("W21", "main.py", "migrate_double_extension_uploads"),
    FlowAnchor("W22", "main.py", "download_github_update_files"),
    FlowAnchor("W23", "main.py", "update_from_github"),
    FlowAnchor("W24", "main.py", "schedule_self_restart"),
    FlowAnchor("W26", "enterprise/runtime/state.py", "RuntimeStateStore.initialize"),
    FlowAnchor("W27", "enterprise/runtime/logging.py", "RuntimeLogs.__init__"),
    FlowAnchor("W28", "enterprise/runtime/host.py", "_write_bootstrap_failure"),
    FlowAnchor("W29", "enterprise/ops/runner.py", "write_json"),
    FlowAnchor("W30", "enterprise/ops/runner.py", "append_jsonl"),
    FlowAnchor("W31", "enterprise/ops/runner.py", "backup_sqlite_database"),
    FlowAnchor("W32", "enterprise/ops/update/download.py", "atomic_download"),
    FlowAnchor("W33", "enterprise/ops/update/staging.py", "stage_release_archive"),
    FlowAnchor("W34", "enterprise/tests/test_env_1b1a_static_build.py"),
    FlowAnchor("W35", "get-pip.py", "main"),
    FlowAnchor("W36", "tools/jimeng_cli_install.ps1"),
    FlowAnchor("W37", "tools/ops/windows/run-ops2a-backup-execute.ps1"),
    FlowAnchor("W38", "tools/chrome-local-asset-importer/popup.js"),
    FlowAnchor("W39", "enterprise/runtime/child.py", "_serve"),
    FlowAnchor("W40", "enterprise/release/static_build.py", "build_static_tree"),
    FlowAnchor("W41", "enterprise/release/current_release.py", "atomic_write_current_release"),
    FlowAnchor("W42", "enterprise/runtime/writable_probe.py", "probe_writable_root"),
    FlowAnchor("W43", "enterprise/release/windows_runtime_build.py", "build_runtime"),
    FlowAnchor("W44", "enterprise/release/release_builder_v2.py", "build_release_v2"),
    FlowAnchor("W45", "tools/validation/windows/env_1b3/Invoke-ENV1B3Validation.ps1"),
    FlowAnchor("W46", "enterprise/ops/update/mvp.py", "UpdateMvpService.prepare_from_artifacts"),
    FlowAnchor("W47", "enterprise/fresh_install.py", "install_greenfield"),
    FlowAnchor("W48", "enterprise/canvas_task_journal.py", "CanvasTaskJournal._write"),
    FlowAnchor("W49", "enterprise/migrations/versioned.py", "create_database_backup"),
    FlowAnchor("W50", "enterprise/user_model_preferences.py", "save_preferences"),
)


def audit_repository(
    repo_root: Path, tracked_files: Iterable[str] | None = None
) -> AuditResult:
    tracked = git_tracked_files(repo_root) if tracked_files is None else tuple(tracked_files)
    scan = scan_tracked_files(repo_root, tracked)
    missing = validate_flow_anchors(repo_root, FLOW_ANCHORS)
    # Pin startup index operations independently of the main write manifest.
    startup_records: list[str] = []
    mapped_records: list[str] = []
    uncovered: list[WriteSite] = []
    invalid_flow_ids: set[str] = set()
    for site in scan.sites:
        try:
            flow_id = _flow_for_operation(site.file, site.symbol)
        except KeyError:
            uncovered.append(site)
            continue
        if flow_id not in _FLOW_IDS:
            invalid_flow_ids.add(flow_id)
            continue
        startup = site.file == "enterprise/canvas_task_journal.py" and site.symbol != "CanvasTaskJournal._write"
        records = startup_records if startup else mapped_records
        records.append(
            "\0".join(
                (site.file, site.symbol, site.operation, site.fingerprint, flow_id)
            )
        )
    startup_digest = hashlib.sha256("\n".join(sorted(startup_records)).encode("utf-8")).hexdigest()
    encoded_manifest = "\n".join(sorted(mapped_records)).encode("utf-8")
    manifest_digest = hashlib.sha256(encoded_manifest).hexdigest()
    stale: list[str] = []
    if startup_digest != "5798289f82497c2482f615b5e39e8b43e3e3b184254937e0bf6a83c269439812":
        stale.append(f"startup-site-manifest-digest-mismatch:actual={startup_digest}")
    if manifest_digest != EXPECTED_SITE_MANIFEST_DIGEST:
        stale.append(
            "site-manifest-digest-mismatch:"
            f"expected={EXPECTED_SITE_MANIFEST_DIGEST}:actual={manifest_digest}"
        )
    anchored_flows = {anchor.flow_id for anchor in FLOW_ANCHORS}
    for flow_id in sorted(_FLOW_IDS - anchored_flows):
        stale.append(f"{flow_id}:missing-flow-anchor-declaration")
    return AuditResult(
        scan=scan,
        mapped_sites=len(mapped_records) + len(startup_records),
        site_manifest_digest=manifest_digest,
        uncovered_sites=tuple(sorted(uncovered)),
        stale_mappings=tuple(stale),
        missing_flow_anchors=missing,
        invalid_flow_ids=tuple(sorted(invalid_flow_ids)),
    )


def uncovered_write_sites(repo_root: Path) -> list[WriteSite]:
    """Compatibility wrapper returning uncovered sites from the strict gate."""

    return list(audit_repository(repo_root).uncovered_sites)


def missing_audit_anchors(repo_root: Path) -> list[str]:
    """Compatibility wrapper returning all non-site gate failures."""

    result = audit_repository(repo_root)
    return sorted(
        [f"parse-failure:{item.file}:{item.code}" for item in result.scan.parse_failures]
        + list(result.stale_mappings)
        + list(result.missing_flow_anchors)
        + list(result.invalid_flow_ids)
    )
