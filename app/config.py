"""Settings from the environment, with a project-root `.env` loaded first (real environment variables win)."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)


def get(name: str, default: str = "") -> str:
    """An environment value; empty or unset gives the default (so `KEY=` in .env means 'not set')."""
    return os.environ.get(name, "").strip() or default


def get_float(name: str, default: float) -> float:
    try:
        return float(get(name, str(default)))
    except ValueError:
        return default
