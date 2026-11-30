"""Pinyin-aware fuzzy matching for Chinese repository/account names."""
from __future__ import annotations

from functools import lru_cache

try:
    from pypinyin import Style, lazy_pinyin
except Exception:  # pragma: no cover - vendored dependency should exist
    lazy_pinyin = None
    Style = None


@lru_cache(maxsize=8192)
def _forms(text: str) -> tuple[str, str]:
    if not lazy_pinyin or not text:
        return "", ""
    full = "".join(lazy_pinyin(text)).lower()
    initials = "".join(lazy_pinyin(text, style=Style.FIRST_LETTER)).lower()
    return full, initials


def matches(query: str, text: str) -> bool:
    """True when query is a substring of text, its pinyin, or pinyin initials.

    Example: 示例客户轨道锯 matches both ``langshi`` and ``guidaoju`` and ``lsgdj``.
    """
    q = "".join(str(query or "").lower().split())
    if not q:
        return True
    raw = str(text or "").lower()
    if q in raw:
        return True
    full, initials = _forms(str(text or ""))
    return q in full or q in initials


def score(query: str, text: str, base: int = 150) -> int:
    return base if matches(query, text) else 0
