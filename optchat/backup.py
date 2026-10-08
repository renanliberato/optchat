"""Stop the daemon and zip the complete memory directory."""

from __future__ import annotations

import os
import tempfile
import time
import zipfile
from pathlib import Path

from .daemon import Client, socket_path


def quiesce(home: Path, timeout: float = 600) -> None:
    home = Path(home).expanduser().resolve()
    if not socket_path(home).exists():
        return
    Client(home, autostart=False).call("shutdown")
    deadline = time.monotonic() + timeout
    while socket_path(home).exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    if socket_path(home).exists():
        raise RuntimeError("Daemon did not stop; refusing an inconsistent backup")


def backup(home: Path, destination: Path) -> Path:
    home = Path(home).expanduser().resolve()
    if not home.is_dir():
        raise ValueError(f"Memory directory does not exist: {home}")
    destination = Path(destination).expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=destination.name + ".", dir=destination.parent)
    os.close(descriptor)
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(home.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    archive.write(path, path.relative_to(home))
        os.replace(temporary, destination)
    except BaseException:
        os.unlink(temporary)
        raise
    return destination
