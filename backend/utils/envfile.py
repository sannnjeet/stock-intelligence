"""Read a value from ``.env`` now, not only at start-up.

Keys that change while the system runs - the Gemini key, the Telegram bot,
a broker's access token that expires every day - are read through this, so
editing ``.env`` takes effect without a restart. The environment is the
fallback, for settings passed in by a service or a test.
"""

from __future__ import annotations

import os

from backend.config import paths


def env_value(name: str) -> str | None:
    """``name`` from ``.env`` (read now) or the environment; None when unset."""
    value = ""
    env_file = paths.PROJECT_ROOT / ".env"
    if env_file.exists():
        from dotenv import dotenv_values

        value = dotenv_values(env_file).get(name) or ""
    value = (value or os.environ.get(name) or "").strip().strip('"').strip("'")
    return value or None


__all__ = ["env_value"]
