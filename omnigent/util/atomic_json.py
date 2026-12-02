"""Atomic replacement of small local JSON state files."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

_WIN_REPLACE_RETRIES = 3
_WIN_REPLACE_RETRY_DELAY_S = 0.015


def atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    """Replace a JSON file without following a symlinked destination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError(f"Refusing symlinked JSON destination: {path}")
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, allow_nan=False)
        if path.is_symlink():
            raise OSError(f"Refusing symlinked JSON destination: {path}")
        for attempt in range(_WIN_REPLACE_RETRIES + 1):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if sys.platform != "win32" or attempt >= _WIN_REPLACE_RETRIES:
                    raise
                time.sleep(_WIN_REPLACE_RETRY_DELAY_S)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
