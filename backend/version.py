"""Single version source: the VERSION file shipped at the package/repo root."""
from __future__ import annotations

from pathlib import Path


def _read() -> str:
    here = Path(__file__).resolve()
    for candidate in (here.parent.parent / "VERSION", here.parent / "VERSION"):
        try:
            value = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    return "0.0.0"


VERSION = _read()
