"""Safe, non-executing OPS-3A online release preparation services."""

import os
from pathlib import Path


def _io_path(path: Path) -> Path:
    """Use the extended namespace for I/O only, never for persisted identities."""
    if os.name != "nt":
        return path
    from enterprise.runtime.process import windows_extended_process_path
    return Path(windows_extended_process_path(path))
