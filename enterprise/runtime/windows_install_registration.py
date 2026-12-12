"""Current-user registration attestation and bounded installation-version update."""
from __future__ import annotations

from configparser import ConfigParser
import os
from pathlib import Path
import re
import uuid

from enterprise import install_cache as files


UNINSTALL_PREFIX = "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\InfiniteCanvasEnterprise-"
LOCATOR_PREFIX = "Software\\Infinite-Canvas-Enterprise\\Installations\\"


def relocated_installation_id(root: Path, previous_root: Path, installation_id: str) -> str:
    """Follow a moved instance's registration or give a separate copy its own."""
    import winreg

    # Check only a local path. A copied record must never make Setup look up
    # a network share or traverse a different installation through a link.
    if not re.fullmatch(r"[A-Za-z]:", previous_root.drive):
        return uuid.uuid4().hex
    try:
        files._io(files._safe(previous_root, missing=True)).lstat()
    except FileNotFoundError:
        pass
    except (OSError, files.CacheError):
        return uuid.uuid4().hex
    else:
        return uuid.uuid4().hex

    locations = {os.path.normcase(os.path.normpath(path)) for path in (root, previous_root)}
    for key in (LOCATOR_PREFIX + installation_id, UNINSTALL_PREFIX + installation_id + "_is1"):
        try:
            handle = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_QUERY_VALUE)
        except FileNotFoundError:
            continue
        except OSError:
            return uuid.uuid4().hex
        try:
            with handle:
                location, kind = winreg.QueryValueEx(handle, "InstallLocation")
        except OSError:
            return uuid.uuid4().hex
        if kind != winreg.REG_SZ or not isinstance(location, str) or os.path.normcase(os.path.normpath(location)) not in locations:
            return uuid.uuid4().hex
    return installation_id


def verify_registration(root: Path, installation_id: str, *, expected_version: str):
    if os.name != "nt":
        raise files.CacheError("INSTALL_WINDOWS_REQUIRED")
    import winreg
    root = files._safe(root)
    parser = ConfigParser(interpolation=None, strict=True)
    raw = files._io(root / "state/windows-maintenance/support.ini").read_bytes()
    parser.read_string(raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"))
    section = parser["Lifecycle"]
    name, digest = section.get("uninstaller", ""), section.get("uninstallersha256", "")
    if not re.fullmatch(r"unins[0-9]{3}\.exe", name) or not files.SHA.fullmatch(digest):
        raise files.CacheError("INSTALL_UPGRADE_REGISTRATION_UNPROVEN")
    uninstaller = root / "state/windows-uninstaller" / name
    if files._file(uninstaller)["sha256"] != digest:
        raise files.CacheError("INSTALL_UPGRADE_REGISTRATION_UNPROVEN")
    def query(key, field):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_READ) as handle:
                value, kind = winreg.QueryValueEx(handle, field)
                if kind != winreg.REG_SZ or not isinstance(value, str):
                    raise ValueError()
                return value
        except (OSError, ValueError) as exc:
            raise files.CacheError("INSTALL_UPGRADE_REGISTRATION_UNPROVEN") from exc
    def same(left, right):
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))
    key = UNINSTALL_PREFIX + installation_id + "_is1"
    if query(key, "DisplayVersion") != expected_version or query(key, "Publisher") != "MEIS-DaCaiTou":
        raise files.CacheError("INSTALL_UPGRADE_REGISTRATION_UNPROVEN")
    command = query(key, "UninstallString")
    if not command.startswith('"') or '"' not in command[1:]:
        raise files.CacheError("INSTALL_UPGRADE_REGISTRATION_UNPROVEN")
    executable, remainder = command[1:].split('"', 1)
    if remainder.strip() or not same(executable, uninstaller) or not same(query(key, "InstallLocation"), root):
        raise files.CacheError("INSTALL_UPGRADE_REGISTRATION_UNPROVEN")
    locator = LOCATOR_PREFIX + installation_id
    if not same(query(locator, "InstallLocation"), root) or not same(query(locator, "Launcher"), root / "InfiniteCanvas.exe"):
        raise files.CacheError("INSTALL_UPGRADE_REGISTRATION_UNPROVEN")


def update_registration_version(root, installation_id, *, source_version, target_version):
    """Change only the version of this existing, attested current-user install.

    The stable uninstaller continues to call the verified retained Setup.
    Neither shortcuts, another installation nor machine-level registration is changed.
    """
    import winreg
    try:
        verify_registration(root, installation_id, expected_version=target_version)
        return  # Registration succeeded before a result/checkpoint was lost.
    except files.CacheError:
        verify_registration(root, installation_id, expected_version=source_version)
    key = UNINSTALL_PREFIX + installation_id + "_is1"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as handle:
        current, kind = winreg.QueryValueEx(handle, "DisplayVersion")
        if kind != winreg.REG_SZ or current != source_version:
            raise files.CacheError("INSTALL_UPGRADE_REGISTRATION_UNPROVEN")
        winreg.SetValueEx(handle, "DisplayVersion", 0, winreg.REG_SZ, target_version)
    verify_registration(root, installation_id, expected_version=target_version)
