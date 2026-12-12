from __future__ import annotations

import ctypes
import argparse
import json
import os
import threading
import time
import uuid
import zipfile
from pathlib import Path

import pytest

from enterprise.install_setup_bridge import (
    MAX_FRAME_BYTES,
    REQUEST_SCHEMA,
    RESULT_SCHEMA,
    SetupBridgeError,
    _blocked,
    _current_user_security_attributes,
    _decode_request,
    _encode_frame,
    _paths_overlap,
    _release_asset_directory,
    _serve_once,
    _validated_install_root,
)
from enterprise.ops.update.providers import DEFAULT_GITHUB_REPOSITORY, GitHubReleasesProvider
from tools.build_install_ux_1 import InstallerBuildError, _inspect_archive, _safe_archive_name


def test_setup_build_rejects_dirty_source_before_creating_output(monkeypatch, tmp_path):
    from tools import build_install_ux_1 as builder

    repo, assets, native, compiler = (tmp_path / name for name in ("repo", "assets", "native", "compiler"))
    for path in (repo, assets, native, compiler):
        path.mkdir()
    iscc, official = compiler / "ISCC.exe", tmp_path / "official.exe"
    iscc.write_bytes(b"toolchain fixture")
    official.write_bytes(b"toolchain fixture")
    output = tmp_path / "new-output"
    def reject(_repo):
        raise InstallerBuildError("INSTALL_UX_BUILD_WORKTREE_DIRTY")
    monkeypatch.setattr(builder, "_require_clean_repo", reject)
    with pytest.raises(InstallerBuildError, match="INSTALL_UX_BUILD_WORKTREE_DIRTY"):
        builder.build(argparse.Namespace(repo=repo, release_dir=assets, native_entry_dir=native,
                                        output_root=output, iscc=iscc, official_installer=official))
    assert not output.exists()


def _request(**changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "schema_version": REQUEST_SCHEMA,
        "username": "安装管理员",
        "password": "Fixture-only-Strong-Passphrase-2026!",
        "password_confirmation": "Fixture-only-Strong-Passphrase-2026!",
        "install_mode": "quick",
        "install_root": None,
    }
    value.update(changes)
    return value


def _request_bytes(**changes: object) -> bytes:
    return json.dumps(_request(**changes), ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def test_request_is_bounded_exact_utf8_schema() -> None:
    assert _decode_request(_request_bytes()) == _request()
    with pytest.raises(SetupBridgeError, match="INSTALL_SETUP_BRIDGE_REQUEST_INVALID"):
        _decode_request(b"not-json")
    with pytest.raises(SetupBridgeError, match="INSTALL_SETUP_BRIDGE_REQUEST_INVALID"):
        _decode_request(_request_bytes(extra=True))


@pytest.mark.parametrize("operation,confirmed", [("upgrade-retained", True), ("recover-upgrade", True),
    ("inspect-upgrade", False), ("finish-upgrade", False)])
def test_offline_upgrade_requests_are_exact_credential_free_and_no_source_path(operation, confirmed):
    from enterprise.install_setup_bridge import UPGRADE_REQUEST_SCHEMA
    value = _request(schema_version=UPGRADE_REQUEST_SCHEMA, operation=operation, username="", password="",
        password_confirmation="", confirm_no_active_tasks=confirmed, install_mode="custom", install_root=r"D:\owned-install")
    raw = lambda item: json.dumps(item).encode("utf-8")
    assert _decode_request(raw(value)) == value
    for changes in ({"confirm_no_active_tasks": int(confirmed)}, {"setup_executable": r"D:\arbitrary.exe"},
                    {"password": "must-not-reset"}, {"username": "must-not-create"}):
        with pytest.raises(SetupBridgeError):
            _decode_request(raw(value | changes))
    with pytest.raises(SetupBridgeError, match="INSTALL_SETUP_BRIDGE_REQUEST_TOO_LARGE"):
        _decode_request(b"x" * (MAX_FRAME_BYTES + 1))


@pytest.mark.parametrize("operation", ["upgrade-retained", "recover-upgrade", "inspect-upgrade", "finish-upgrade"])
def test_offline_upgrade_existing_data_directory_is_maintenance_not_greenfield(tmp_path, monkeypatch, operation):
    from enterprise import install_setup_bridge as bridge
    target = tmp_path / "existing"; target.mkdir()
    (target / "customer-data.db").write_bytes(b"must-not-initialize-or-delete")
    monkeypatch.setattr(bridge, "_drive_type", lambda _path: 3)
    request = _request(install_mode="custom", install_root=str(target), operation=operation)
    arguments = dict(raw_app_root=tmp_path / "raw", release_dir=tmp_path / "assets", known_folder=tmp_path / "local")
    assert _validated_install_root(request, **arguments) == target
    with pytest.raises(SetupBridgeError, match="NOT_GREENFIELD"):
        _validated_install_root(request | {"operation": "install"}, **arguments)
    assert (target / "customer-data.db").read_bytes() == b"must-not-initialize-or-delete"


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": "install-ux-2-request-v1"},
        {"username": 1},
        {"install_mode": "silent"},
        {"install_mode": "quick", "install_root": "C:\\unexpected"},
        {"install_mode": "custom", "install_root": None},
    ],
)
def test_request_rejects_unknown_or_inconsistent_fields(changes: dict[str, object]) -> None:
    with pytest.raises(SetupBridgeError, match="INSTALL_SETUP_BRIDGE_REQUEST_INVALID"):
        _decode_request(_request_bytes(**changes))


def test_entry_inspection_is_additive_credential_free_and_never_calls_repair(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from enterprise import install_setup_bridge as bridge, install_entry, install_entry_repair
    request = _request(schema_version=bridge.MAINTENANCE_REQUEST_SCHEMA, operation="inspect-entry",
                       username="", password="", password_confirmation="")
    assert _decode_request(json.dumps(request).encode()) == request
    for field in ("username", "password", "password_confirmation"):
        with pytest.raises(SetupBridgeError):
            _decode_request(json.dumps(request | {field: "must-not-be-used"}).encode())
    observed = []
    monkeypatch.setattr(install_entry, "verify_entry_bundle", lambda *a, **kw: "verified-entry")
    def inspect(**kw):
        observed.append(kw)
        return {"installation_id": None, "entry_state": "REGISTRATION_REQUIRED", "release_id": "source-release"}
    monkeypatch.setattr(install_entry_repair, "inspect_fixed_entry", inspect)
    monkeypatch.setattr(install_entry, "repair_fixed_entry", lambda **_: pytest.fail("inspection executed repair"))
    monkeypatch.setattr(install_entry, "recover_fixed_entry", lambda **_: pytest.fail("inspection executed recovery"))
    verified = SimpleNamespace(manifest=SimpleNamespace(section=lambda _: {"commit": "b" * 40, "tree": "c" * 40}))
    result = bridge._execute_install_request(request, assets=tmp_path / "assets", verified=verified,
        target=tmp_path / "source", known_folder=tmp_path / "local")
    assert result["status"] == "succeeded" and result["entry_state"] == "REGISTRATION_REQUIRED"
    assert result["installation_id"] is None
    assert observed == [{"install_root": tmp_path / "source", "entry": "verified-entry", "local_app_data_base": tmp_path / "local"}]


def test_setup_preflights_upgrade_and_refreshes_selected_maintenance_scope():
    source = (Path(__file__).resolve().parents[2] / "installer/windows/InfiniteCanvasEnterprise.iss").read_text(encoding="utf8")
    inspect = source[source.index("function InspectSelectedMaintenance("):source.index("procedure InitializeWizard;")]
    assert "0, 4: InspectingEntry := True" in inspect
    assert "6, 7, 8, 9: OperationPage.SelectedValueIndex := 9" in inspect
    assert "10, 11, 12: OperationPage.SelectedValueIndex := 12" in inspect
    assert "InspectingEntry := False" in inspect and "OperationPage.SelectedValueIndex := SelectedOperation" in inspect
    next_page = source[source.index("function NextButtonClick("):source.index("function PrepareToInstall(")]
    assert "(CurPageID = OperationPage.ID) and (MaintenanceOperation = 'upgrade-retained')" in next_page
    assert "Result := InspectSelectedMaintenance(False)" in next_page
    assert "本安装尚无身份登记" in source and "请先选择“只修复固定入口与快捷方式”" in source
    assert "Read-only inspection must not manufacture an installation ID" in source
    prepare = source[source.index("function PrepareToInstall("):source.index("procedure CurStepChanged(")]
    assert "MaintenanceFailureCaption" in prepare
    assert "关闭窗口不会停止后台服务" in source


def test_setup_finishes_upgrade_before_success_page_and_suppresses_launch_on_failure():
    source = (Path(__file__).resolve().parents[2] / "installer/windows/InfiniteCanvasEnterprise.iss").read_text(encoding="utf8")
    finalizer = source[source.index("procedure CurStepChanged("):source.index("procedure DeinitializeSetup;")]
    assert "CurStep = ssDone" not in finalizer
    assert "(CurStep = ssPostInstall) and RegisterLifecycle" in finalizer
    assert finalizer.index("SetIniString('Lifecycle', 'UninstallerSha256'") < finalizer.index("FinalizingUpgrade := True")
    assert "InstallProgress.Show" in finalizer and "UpgradeState = 'COMPLETE'" in finalizer
    assert "WizardForm.RunList.Checked[I] := False" in finalizer
    assert "maintenance_support_rebuild_required" in source and "无需单独修复" in source
    observer = source[source.index("procedure ObserveMaintenancePhase("):source.index("function UTF8Bytes(")]
    assert "\"phase\":\"UPGRADING\"" in observer and "ObservedPhase := 'UPGRADING'" in observer
    bridge = source[source.index("function RunBridgeOnce:"):source.index("function RegisterLifecycle:")]
    assert "if FinalizingUpgrade then begin\n    ObservedPhase := 'AWAITING_REGISTRATION';\n    PaintMaintenanceProgress;" in bridge
    pages = source[source.index("procedure CurPageChanged("):source.index("function UpdateReadyMemo(")]
    assert "CurPageID = wpFinished" in pages and "FinishedLabel.Caption := UpgradeCompletionCaption" in pages
    assert "UpgradeCompletionCaption := '目标版本运行检查已通过，但 Windows 登记尚未完成" in finalizer


def test_result_is_bounded_stable_and_contains_no_credentials() -> None:
    password = "Never-In-Result-2026!"
    payload = _blocked("INSTALL_PASSWORD_INVALID")
    frame = _encode_frame(payload)
    assert len(frame) < 1024
    assert frame[:8] == f"{len(frame) - 8:08x}".encode("ascii")
    assert password.encode() not in frame
    assert json.loads(frame[8:]) == {
        "schema_version": RESULT_SCHEMA,
        "status": "blocked",
        "code": "INSTALL_PASSWORD_INVALID",
    }


def test_custom_target_is_fixed_empty_nonoverlapping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    raw = tmp_path / "bundle" / "raw" / "app"
    assets = tmp_path / "bundle"
    known = tmp_path / "known"
    raw.mkdir(parents=True)
    monkeypatch.setattr("enterprise.install_setup_bridge._drive_type", lambda _path: 3)
    custom = tmp_path / "custom target"
    request = _request(install_mode="custom", install_root=str(custom))
    assert _validated_install_root(
        request, raw_app_root=raw, release_dir=assets, known_folder=known
    ) == custom.absolute()
    custom.mkdir()
    (custom / "user.txt").write_text("preserve", encoding="utf-8")
    with pytest.raises(SetupBridgeError, match="INSTALL_TARGET_NOT_GREENFIELD"):
        _validated_install_root(
            request, raw_app_root=raw, release_dir=assets, known_folder=known
        )
    assert (custom / "user.txt").read_text(encoding="utf-8") == "preserve"


def test_target_overlap_and_network_are_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    raw = tmp_path / "bundle" / "raw" / "app"
    raw.mkdir(parents=True)
    assets = tmp_path / "bundle"
    known = tmp_path / "known"
    monkeypatch.setattr("enterprise.install_setup_bridge._drive_type", lambda _path: 3)
    with pytest.raises(SetupBridgeError, match="INSTALL_TARGET_OVERLAP"):
        _validated_install_root(
            _request(install_mode="custom", install_root=str(raw / "installed")),
            raw_app_root=raw,
            release_dir=assets,
            known_folder=known,
        )
    with pytest.raises(SetupBridgeError, match="INSTALL_TARGET_UNSAFE"):
        _validated_install_root(
            _request(install_mode="custom", install_root=r"\\server\share\install"),
            raw_app_root=raw,
            release_dir=assets,
            known_folder=known,
        )
    assert _paths_overlap(raw, raw / "child") is True
    assert _paths_overlap(raw, tmp_path / "other") is False


def test_setup_asset_directory_is_derived_from_private_bundle_topology(tmp_path: Path) -> None:
    asset_root = tmp_path / "install-ux-bundle"
    raw_app_root = asset_root / "raw" / "release-id"
    raw_app_root.mkdir(parents=True)
    assert _release_asset_directory(raw_app_root) == asset_root

    invalid = tmp_path / "untrusted" / "raw" / "release-id"
    invalid.mkdir(parents=True)
    with pytest.raises(SetupBridgeError, match="INSTALL_RELEASE_ASSETS_REQUIRED"):
        _release_asset_directory(invalid)


@pytest.mark.skipif(os.name != "nt", reason="Windows named-pipe contract")
def test_pipe_security_descriptor_is_current_user_only() -> None:
    from enterprise import install_setup_bridge as bridge

    attributes, descriptor, sid = _current_user_security_attributes()
    try:
        assert attributes.bInheritHandle == 0
        assert sid.startswith("S-1-5-")
        assert descriptor != 0
    finally:
        bridge.kernel32.LocalFree(descriptor)


def _client_exchange(suffix: str, request: dict[str, object], on_progress=None) -> dict[str, object]:
    from enterprise import install_setup_bridge as bridge

    name = rf"\\.\pipe\{bridge.PIPE_PREFIX}{suffix}"
    deadline = time.monotonic() + 45
    while not bridge.kernel32.WaitNamedPipeW(name, 100):
        if time.monotonic() >= deadline:
            raise AssertionError("server pipe was not available")
        time.sleep(0.01)
    bridge.kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = bridge.kernel32.CreateFileW(name, 0xC0000000, 0, None, 3, 0, None)
    assert handle not in {None, ctypes.c_void_p(-1).value}
    try:
        raw = json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        frame = f"{len(raw):08x}".encode("ascii") + raw
        written = ctypes.c_ulong()
        assert bridge.kernel32.WriteFile(handle, frame, len(frame), ctypes.byref(written), None)
        assert written.value == len(frame)

        def read_exact(size: int) -> bytes:
            output = bytearray()
            while len(output) < size:
                chunk = ctypes.create_string_buffer(size - len(output))
                received = ctypes.c_ulong()
                assert bridge.kernel32.ReadFile(
                    handle, chunk, len(chunk), ctypes.byref(received), None
                )
                assert received.value > 0
                output.extend(chunk.raw[: received.value])
            return bytes(output)

        while True:
            size = int(read_exact(8).decode("ascii"), 16)
            assert 1 <= size <= MAX_FRAME_BYTES
            response = json.loads(read_exact(size).decode("utf-8"))
            if response.get("event") != "progress":
                return response
            if on_progress and on_progress(response) is False:
                return response  # Close only the view, never the server.
    finally:
        bridge.kernel32.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows named-pipe contract")
def test_real_current_user_pipe_round_trip_and_single_instance() -> None:
    from enterprise import install_setup_bridge as bridge

    suffix = uuid.uuid4().hex
    result: dict[str, object] = {}

    def serve() -> None:
        try:
            result["exit"] = _serve_once(
                suffix,
                lambda request: {
                    "schema_version": RESULT_SCHEMA,
                    "status": "succeeded",
                    "code": "INSTALL_SUCCEEDED",
                    "release_id": "fixture",
                    "username_seen": request["username"],
                },
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            result["error"] = repr(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    response = _client_exchange(suffix, _request())
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert result == {"exit": 0}
    assert response["status"] == "succeeded"
    assert response["username_seen"] == "安装管理员"
    pipe_name = rf"\\.\pipe\{bridge.PIPE_PREFIX}{suffix}"
    assert not bridge.kernel32.WaitNamedPipeW(pipe_name, 50)


@pytest.mark.skipif(os.name != "nt", reason="Windows named-pipe contract")
def test_pipe_timeout_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("enterprise.install_setup_bridge.CONNECT_TIMEOUT_SECONDS", 0.05)
    started = time.monotonic()
    with pytest.raises(SetupBridgeError, match="INSTALL_SETUP_BRIDGE_TIMEOUT"):
        _serve_once(uuid.uuid4().hex, lambda _request: pytest.fail("no client expected"))
    assert time.monotonic() - started < 1.0


@pytest.mark.skipif(os.name != "nt", reason="Windows named-pipe contract")
def test_wrong_client_identity_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def reject(_handle: int, _sid: str) -> None:
        raise SetupBridgeError("INSTALL_SETUP_BRIDGE_CLIENT_IDENTITY_MISMATCH")

    monkeypatch.setattr("enterprise.install_setup_bridge._validate_client_sid", reject)
    suffix = uuid.uuid4().hex
    observed: list[str] = []

    def serve() -> None:
        try:
            _serve_once(suffix, lambda _request: pytest.fail("identity must fail first"))
        except SetupBridgeError as exc:
            observed.append(exc.code)
        except BaseException as exc:  # pragma: no cover - diagnostic assertion below
            observed.append(type(exc).__name__ + ":" + str(exc))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    with pytest.raises(AssertionError):
        _client_exchange(suffix, _request())
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert observed == ["INSTALL_SETUP_BRIDGE_CLIENT_IDENTITY_MISMATCH"]


@pytest.mark.parametrize(
    "name",
    [
        "../escape.txt",
        "/absolute.txt",
        "C:/drive.txt",
        "root/file.txt:ads",
        "root/CON.txt",
        "root/trailing. ",
    ],
)
def test_archive_path_safety_rejects_unsafe_names(name: str) -> None:
    with pytest.raises(InstallerBuildError, match="INSTALL_UX_BUILD_ARCHIVE_PATH_INVALID"):
        _safe_archive_name(name)


def test_archive_inspection_rejects_casefold_collision(tmp_path: Path) -> None:
    archive = tmp_path / "payload.zip"
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr("root/File.txt", b"a")
        target.writestr("root/file.TXT", b"b")
    policy = {
        "archive_safety": {
            "maximum_entries": 10,
            "maximum_uncompressed_bytes": 1024,
        }
    }
    with pytest.raises(InstallerBuildError, match="INSTALL_UX_BUILD_ARCHIVE_PATH_COLLISION"):
        _inspect_archive(archive, policy)


def test_installer_source_is_single_user_gui_and_keeps_credentials_off_process_surfaces() -> None:
    root = Path(__file__).resolve().parents[2]
    source = (root / "installer" / "windows" / "InfiniteCanvasEnterprise.iss").read_text(
        encoding="utf-8"
    )
    lowered = source.casefold()
    assert "privilegesrequired=lowest" in lowered
    assert "setuparchitecture=x64" in lowered
    assert "uninstallable=registerlifecycle" in lowered
    assert "uninstallfilesdir={app}\\state\\windows-uninstaller" in lowered
    assert "[uninstalldelete]" not in lowered
    assert "createinputquerypage" in lowered
    assert "password\":\"" in source
    parameters_body = source[source.index("Parameters :=") : source.index("if not Exec(")]
    assert "CredentialPage" not in parameters_body
    assert "--password" not in source
    assert "setenvironmentvariable" not in lowered
    assert "shell=true" not in lowered
    assert "powershell" not in lowered
    assert "python.exe'" in lowered or "python.exe\"" in lowered
    assert "-I -B" in source
    assert "install_setup_bridge.py" in source
    assert "GetSHA256OfFile" in source
    assert "Utf8Encode(Value)" in source
    assert "Utf8Decode(Value)" in source
    assert "WideCharToMultiByte" not in source
    assert "MultiByteToWideChar" not in source
    assert "if Pos('INSTALL_', ExceptionCode) = 1 then" in source
    assert "LastStableCode := ExceptionCode" in source
    assert "ExtractTemporaryFile('{#ArchiveFilename}')" in source
    assert "ExtractTemporaryFile('install-ux-bundle\\" not in source
    assert "MoveExtractedAssetToBundle('{#ArchiveFilename}', StageRoot)" in source
    assert "WaitForPipeServer(PipeName)" in source
    assert "WaitNamedPipeW(PipeName, PipeWaitMilliseconds)" not in source
    assert "Deadline := GetTickCount64 + PipeWaitMilliseconds" in source
    assert "THandleStream.Create(Handle)" in source
    assert "WriteAll(Stream, Frame)" in source
    assert "ReadExact(Stream, 8, Header)" in source
    assert "PipeExchange(PipeSuffix, Request, Response)" in source
    assert "function PipeExchange(const PipeSuffix, Request: String; var Response: String): Boolean;" in source
    assert "LastStableCode := 'INSTALL_SETUP_BRIDGE_REQUEST_BUILD_FAILED';" in source
    assert "LastStableCode := 'INSTALL_SETUP_BRIDGE_PIPE_NAME_FAILED';" in source
    assert "IntToStr(GetTickCount64)" in source
    assert "GetDateTimeString('yyyymmddhhnnsszzz'" not in source
    assert "INSTALL_SETUP_BRIDGE_PIPE_NOT_READY" in source
    assert "INSTALL_SETUP_BRIDGE_PIPE_OPEN_FAILED" in source
    assert "INSTALL_SETUP_BRIDGE_WRITE_FAILED" in source
    assert "INSTALL_SETUP_BRIDGE_READ_FAILED" in source
    assert "WriteFile@kernel32.dll" not in source
    assert "ReadFile@kernel32.dll" not in source
    files_section = source[source.index("[Files]") : source.index("[Icons]")]
    assert 'DestDir: "install-ux-bundle"' not in files_section
    assert 'DestDir: "install-ux-metadata"' not in files_section
    assert "desktopicon" in source
    assert "InfiniteCanvas.exe" in source
    assert "启动企业版.bat" not in source
    assert "查看企业版状态.bat" not in source
    assert "native-entry-build-record.json" in source
    assert "enterprise-install-maintenance-request-v2" in source
    assert "ExistingEntryRepair" in source
    assert "InstallationId" in source
    request_body = source[source.index("function RequestJson:") : source.index("function WaitForPipeServer")]
    assert "Mode := 'custom'" in request_body
    assert "JsonEscape(SelectedInstallRoot)" in request_body
    assert "Mode := 'quick'" not in request_body
    assert "RegGetSubkeyNames(HKCU" in source


def test_setup_summary_distinguishes_entry_repair_from_new_install_before_confirmation():
    root = Path(__file__).resolve().parents[2]
    source = (root / "installer/windows/InfiniteCanvasEnterprise.iss").read_text(encoding="utf-8")
    assert "TargetPage.Add('安装根目录：')" in source
    page = source[source.index("procedure CurPageChanged(") : source.index("function UpdateReadyMemo(")]
    assert "CurPageID = wpReady" in page
    assert "StopConfirmation.Checked := False" in page
    next_page = source[source.index("function NextButtonClick("):source.index("function HasReparseAncestors(")]
    assert "Result := ValidateTarget(SelectedInstallRoot, Code)" in next_page
    assert next_page.index("ValidateTarget(SelectedInstallRoot, Code)") < next_page.index("RecommendMaintenance;")
    skip = source[source.index("function ShouldSkipPage("):source.index("procedure CurPageChanged(")]
    assert "ActionPage.SelectedValueIndex <> 2" in skip and "PageID = wpSelectTasks" in skip
    recommend = source[source.index("procedure RecommendMaintenance;"):source.index("function RequiresStoppedService:")]
    assert "InspectingEntry := True" in recommend and "Verified := RunBridge" in recommend
    assert "EntryState = 'REGISTRATION_REQUIRED'" in recommend
    assert "MatchingLifecycleRelease" in recommend
    assert "ModePage" not in source and "EnvironmentPage" not in source
    assert "TaskConfirmationPage" not in source
    assert "(Operation = 'upgrade-retained') and StopConfirmation.Checked" in source
    assert "LastStableCode = 'INSTALL_UPGRADE_TASK_CONFIRMATION_REQUIRED'" in source
    # Visible common paths must preflight upgrades just like the advanced path.
    assert "(ActionPage.SelectedValueIndex = 0) and (MaintenanceOperation = 'upgrade-retained')" in next_page
    assert "Result := InspectSelectedMaintenance(False)" in next_page
    prepare = source[source.index("function PrepareToInstall("):source.index("procedure CurStepChanged(")]
    assert prepare.index("RequiresStoppedService and not StopConfirmation.Checked") < prepare.index("PrepareBundle;")
    memo = source[source.index("function UpdateReadyMemo(") : source.index("function NextButtonClick(")]
    assert "只修复固定入口（不是业务升级）" in memo
    assert "首次安装" in memo and "SelectedInstallRoot" in memo
    assert "保留原账号、数据库、画布、素材、配置及当前版本" in memo
    assert "CredentialPage.Values" not in memo


def test_bridge_bootstraps_before_product_install_import_and_has_no_credential_cli() -> None:
    root = Path(__file__).resolve().parents[2]
    source = (root / "enterprise" / "install_setup_bridge.py").read_text(encoding="utf-8")
    main = source[source.index("def main(") :]
    assert main.index("_python_isolation_ready()") < main.index("_prebootstrap_app_root")
    assert main.index("_prebootstrap_app_root") < main.index("_bootstrap_fixed_install_entry")
    assert "parser.add_argument(\"--pipe-name\"" in source
    assert "--password" not in source
    assert "GITHUB_TOKEN" not in source
    assert "subprocess" not in source
    assert "shell" not in source.casefold()
    assert "install_greenfield(" in source


def test_toolchain_and_build_policies_are_pinned_and_nonsecret() -> None:
    root = Path(__file__).resolve().parents[2]
    script = (root / "installer/windows/InfiniteCanvasEnterprise.iss").read_text(encoding="utf-8")
    tool = json.loads(
        (root / "installer" / "windows" / "inno-setup-toolchain-policy.json").read_text(
            encoding="utf-8"
        )
    )
    build = json.loads(
        (root / "installer" / "windows" / "install-ux-1-build-policy.json").read_text(
            encoding="utf-8"
        )
    )
    assert tool["version"] == "7.1.0"
    assert len(tool["official_installer_sha256"]) == 64
    assert set(tool["compiler_closure"]) == {"ISCC.exe", "ISCmplr.dll", "Setup.e64"}
    assert all(len(value) == 64 for value in tool["compiler_closure"].values())
    assert build["core_asset_count"] == 3
    assert build["security_authority"] == "enterprise.fresh_install.install_greenfield"
    assert build["credential_channel"]["request_schema"] == "enterprise-install-maintenance-request-v2"
    assert build["maintenance_operations"] == ["install", "repair-entry", "inspect-entry", "repair-program", "recover-program", "inspect-program", "recover-entry", "inspect-cache", "clean-cache", "inspect-lifecycle", "uninstall-retain", "recover-uninstall", "reinstall-retained"]
    assert build["entry_maintenance"] == {
        "journal_protocol": "enterprise-entry-maintenance-plan-v2",
        "recovery_requires_runner_lease": True,
        "unknown_and_legacy_lock_adoption": False,
        "runtime_must_be_stopped": True,
    }
    assert "PersistentBundle := MaintenanceOperation <> 'install';" in script
    assert build["credential_channel"]["graphical_maintenance_request_schema"] == "enterprise-install-maintenance-request-v4"
    assert build["program_maintenance"]["progress_is_authority"] is False
    assert build["native_entry"]["same_commit_and_tree_as_release"] is True
    assert build["native_entry"]["repair_mutates_business_data"] is False
    assert build["full_lifecycle_complete"] is False
    assert build["uninstaller_created"] is True
    assert build["retained_lifecycle"]["reinstall_initializes_database"] is False
    combined = json.dumps({"tool": tool, "build": build}).casefold()
    assert "private_key" not in combined
    assert "password" not in combined
    assert "token" not in combined


def test_github_provider_ignores_installer_exe_and_keeps_three_core_asset_selection() -> None:
    def asset(name: str, asset_id: int) -> dict[str, object]:
        return {
            "id": asset_id,
            "name": name,
            "state": "uploaded",
            "size": asset_id,
            "url": f"https://api.github.com/repos/{DEFAULT_GITHUB_REPOSITORY}/releases/assets/{asset_id}",
        }

    release = {
        "id": 101,
        "tag_name": "v2026.08.5",
        "draft": False,
        "prerelease": False,
        "published_at": "2026-08-24T00:00:00Z",
        "body": "fixture",
        "assets": [
            asset("ops-release-manifest-v2.json", 1),
            asset("release-payload-inventory.json", 2),
            asset("Infinite-Canvas-Enterprise-ice-2026.08.5-aabbccddeeff-win-x64.zip", 3),
            asset("Infinite-Canvas-Enterprise-Setup-2026.08.5-x64.exe", 4),
        ],
    }

    class Client:
        def read_json(self, *_args, **_kwargs):
            return [release]

        def read_json_response(self, *_args, **_kwargs):
            from enterprise.ops.update.http_client import JsonHttpResponse
            return JsonHttpResponse(self.read_json())

    candidates = GitHubReleasesProvider(http_client=Client()).list_release_v2_candidates()
    assert len(candidates) == 1
    assert candidates[0].manifest_url.endswith("/1")
    assert candidates[0].inventory_url.endswith("/2")
    assert candidates[0].archive_url.endswith("/3")
    assert not candidates[0].archive_url.endswith("/4")

@pytest.mark.parametrize(("cache_code", "handler_entered", "expected_code"), [
    ("INSTALL_CACHE_UNPROVEN", False, "INSTALL_UPGRADE_RESTAGE_REQUIRED"),
    ("INSTALL_CACHE_CHANGED", False, "INSTALL_UPGRADE_RESTAGE_REQUIRED"),
    ("INSTALL_CACHE_CONTENT_UNPROVEN", False, "INSTALL_UPGRADE_RESTAGE_REQUIRED"),
    ("INSTALL_CACHE_BUSY", False, "INSTALL_CACHE_BUSY"),
    ("INSTALL_CACHE_CHANGED", True, "INSTALL_CACHE_CHANGED"),
])
def test_upgrade_restages_only_before_dispatch(monkeypatch, tmp_path, cache_code, handler_entered, expected_code):
    from contextlib import contextmanager
    from enterprise import fresh_install, install_cache, install_setup_bridge as bridge
    from enterprise.runtime import portable

    monkeypatch.setattr(portable, "windows_local_app_data_known_folder", lambda: tmp_path / "local")
    monkeypatch.setattr(bridge, "_release_asset_directory", lambda _: tmp_path / "assets")
    monkeypatch.setattr(bridge, "_validated_install_root", lambda *_a, **_kw: tmp_path / "install")
    monkeypatch.setattr(fresh_install, "verify_release_assets", lambda _: "verified")
    called = []

    @contextmanager
    def staging(**options):
        assert options["verified"] == "verified"
        if not handler_entered:
            raise install_cache.CacheError(cache_code)
        yield None

    def handler(*args, **kwargs):
        called.append("handler")
        raise install_cache.CacheError(cache_code)

    monkeypatch.setattr(install_cache, "setup_cache_session", staging)
    monkeypatch.setattr(bridge, "_execute_install_request", handler)
    with pytest.raises((bridge.SetupBridgeError, install_cache.CacheError), match=expected_code) as error:
        bridge._run_install_request({
            "schema_version": bridge.UPGRADE_REQUEST_SCHEMA, "operation": "upgrade-retained",
        }, raw_app_root=tmp_path)
    assert error.value.code == expected_code
    assert called == (["handler"] if handler_entered else [])


def test_setup_retry_reprepares_once_and_publishes_only_complete_stage():
    source = (Path(__file__).resolve().parents[2] / "installer/windows/InfiniteCanvasEnterprise.iss").read_text(encoding="utf8")
    retry = source[source.index("function RunBridge: Boolean;"):source.index("function TakePart(")]
    assert retry.count("RunBridgeOnce") == 2
    assert "INSTALL_UPGRADE_RESTAGE_REQUIRED" in retry and "PersistentBundle" in retry
    assert retry.index("BundleRoot := ''") < retry.index("PrepareBundle;") < retry.rindex("RunBridgeOnce")
    bundle = source[source.index("procedure PrepareBundle;\nvar"):source.index("function PrepareToInstall(")]
    assert bundle.index("ExtractArchive(") < bundle.index("BundleRoot := StageRoot")
