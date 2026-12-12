"""Close only the Windows launcher mapped from the selected installation."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import time
from pathlib import Path

from enterprise.runtime.ownership import process_identity, same_process


class LauncherWindowBusy(RuntimeError):
    pass


def close_launcher_windows(executable: Path, *, wait_seconds: float = 12) -> None:
    if os.name != "nt":
        raise LauncherWindowBusy()

    user = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = (callback_type, wintypes.LPARAM)
    user.EnumWindows.restype = wintypes.BOOL
    user.IsWindowVisible.argtypes = (wintypes.HWND,)
    user.IsWindowVisible.restype = wintypes.BOOL
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user.GetWindowThreadProcessId.restype = wintypes.DWORD
    user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user.PostMessageW.restype = wintypes.BOOL

    expected_path = os.path.normcase(str(executable))
    windows = []

    def window_pid(window):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        return pid.value

    @callback_type
    def observe(window, _):
        if user.IsWindowVisible(window):
            try:
                owner = process_identity(window_pid(window))
            except OSError:
                return True
            if owner is not None and os.path.normcase(owner.executable) == expected_path:
                windows.append((window, owner))
        return True

    if not user.EnumWindows(observe, 0):
        raise LauncherWindowBusy()
    for window, owner in windows:
        if (window_pid(window) == owner.pid
                and same_process(owner, process_identity(owner.pid))
                and not user.PostMessageW(window, 0x0010, 0, 0)):  # WM_CLOSE
            raise LauncherWindowBusy()

    deadline = time.monotonic() + wait_seconds
    owners = {owner for _, owner in windows}
    while any(same_process(owner, process_identity(owner.pid)) for owner in owners):
        if time.monotonic() >= deadline:
            raise LauncherWindowBusy()
        time.sleep(0.2)
