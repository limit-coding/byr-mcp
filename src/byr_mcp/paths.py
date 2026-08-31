import os
import sys
from pathlib import Path


def data_dir() -> Path:
    """Return the private local data directory, overridable for tests and servers."""
    override = os.getenv("BYR_MCP_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "byr-mcp"
    xdg = os.getenv("XDG_DATA_HOME")
    if xdg:
        return Path(xdg).expanduser() / "byr-mcp"
    return Path.home() / ".local" / "share" / "byr-mcp"


def database_path() -> Path:
    return data_dir() / "forum.sqlite3"
