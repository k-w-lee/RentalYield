#!/usr/bin/env python3
"""Minimal optional .env loader (no third-party dependency)."""

from __future__ import annotations

import os
from pathlib import Path


def load_dotenv(path: Path | str | None, *, override: bool = False) -> list[str]:
    """Load simple KEY=VALUE pairs if the file exists.

    Existing environment variables win unless ``override`` is true. Values may
    be quoted; inline comments are not stripped. No key is ever printed.
    """
    if path is None:
        return []
    path = Path(path)
    if not path.is_file():
        return []
    loaded: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key:
            continue
        if override or key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded
