"""Filesystem locations inside the Brokerrights home folder."""

from __future__ import annotations

import os
from pathlib import Path

DB_NAME = "brokerrights.db"
KILL_NAME = "KILL"
LOCK_NAME = "run.lock"
CONFIG_NAME = "config.toml"
SAFETY_NAME = "safety.toml"

# Subfolders created by init (PLAN.md section 2.3).
SUBFOLDERS = (
    "receipts",
    "outbox",
    "pages",
    "reports",
    "complaints",
    "backups",
    "upstream",
    "inbox-drop",
)


def home() -> Path:
    """Return the home folder: ``$BR_HOME`` or ``~/.brokerrights``."""
    configured = os.environ.get("BR_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".brokerrights"


def _chmod_private(path: Path) -> None:
    """Best-effort 0700; Windows has no POSIX mode bits, so ignore errors."""
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def ensure_home() -> Path:
    """Create the home folder and its subfolders, returning the home path."""
    root = home()
    root.mkdir(parents=True, exist_ok=True)
    _chmod_private(root)
    for name in SUBFOLDERS:
        folder = root / name
        folder.mkdir(parents=True, exist_ok=True)
        _chmod_private(folder)
    return root
