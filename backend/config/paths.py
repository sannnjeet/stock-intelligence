"""Project path resolution.

Every relative path in the YAML config resolves against the project root, so
the system behaves identically no matter which directory it is launched from.
"""

from __future__ import annotations

import os
from pathlib import Path

#: backend/config/paths.py -> backend/config -> backend -> project root
PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: Override with STOCK_INTEL_ROOT for unusual layouts (e.g. packaged runs).
if os.environ.get("STOCK_INTEL_ROOT"):
    PROJECT_ROOT = Path(os.environ["STOCK_INTEL_ROOT"]).resolve()

CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
FRONTEND_DIR = PROJECT_ROOT / "frontend"
STATIC_DIR = FRONTEND_DIR / "static"

CONFIG_FILE = CONFIG_DIR / "config.yaml"
SOURCES_FILE = CONFIG_DIR / "sources.yaml"
HOLIDAYS_FILE = CONFIG_DIR / "holidays.yaml"
ENV_FILE = PROJECT_ROOT / ".env"


def resolve(path: str | Path) -> Path:
    """Resolve a config path against the project root if it is relative."""
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    return (PROJECT_ROOT / candidate).resolve()


def ensure_dir(path: str | Path) -> Path:
    """Resolve a directory path and create it if missing."""
    target = resolve(path)
    target.mkdir(parents=True, exist_ok=True)
    return target


def ensure_parent(path: str | Path) -> Path:
    """Resolve a file path and create its parent directory if missing."""
    target = resolve(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


__all__ = [
    "PROJECT_ROOT",
    "CONFIG_DIR",
    "DATA_DIR",
    "FRONTEND_DIR",
    "STATIC_DIR",
    "CONFIG_FILE",
    "SOURCES_FILE",
    "HOLIDAYS_FILE",
    "ENV_FILE",
    "resolve",
    "ensure_dir",
    "ensure_parent",
]
