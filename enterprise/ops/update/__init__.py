"""Safe, non-executing OPS-3A online release preparation services."""

import os
from pathlib import Path


def _io_path(path: Path, *, with_children: bool = False) -> Path:
    """Use the extended namespace for I/O only, never for persisted identities."""
    # File paths count UTF-16 units. Directory roots also carry nested payloads.
    if os.name != "nt" or (not with_children and path.is_absolute()
                           and len(str(path).encode("utf-16-le", "surrogatepass")) < 260 * 2):
        return path
    from enterprise.runtime.process import windows_extended_process_path
    return Path(windows_extended_process_path(path))
