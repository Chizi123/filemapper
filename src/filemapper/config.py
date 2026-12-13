"""Configuration and path defaults for FileMapper."""

from __future__ import annotations

import os
from pathlib import Path


def get_default_db_path() -> Path:
    """Return the default SQLite database path, respecting FILEMAPPER_DB."""
    env_path = os.environ.get("FILEMAPPER_DB")
    if env_path:
        return Path(env_path).expanduser().resolve()
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local" / "share"
    return (base / "filemapper" / "filemapper.db").resolve()
