"""Bundled deterministic rule packs for Research Intelligence Kit."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from research_intel.core.io_utils import read_json

SUPPORTED_WRITING_LOCALES: frozenset[str] = frozenset({"tr", "en"})
_RULES_DIR = Path(__file__).resolve().parent


def writing_rules_path(locale: str = "tr") -> Path:
    """Return the path to the bundled writing lint rule file for ``locale`` (``tr`` | ``en``)."""
    normalized = locale.strip().lower()
    if normalized not in SUPPORTED_WRITING_LOCALES:
        raise ValueError(
            f"Unsupported writing-lint locale {locale!r}; expected one of "
            f"{sorted(SUPPORTED_WRITING_LOCALES)}."
        )
    return _RULES_DIR / f"writing-{normalized}.json"


def load_writing_rules(locale: str = "tr") -> dict[str, Any]:
    """Load and return the writing lint rule dictionary for ``locale`` (``tr`` | ``en``)."""
    path = writing_rules_path(locale)
    if not path.is_file():
        raise FileNotFoundError(f"Bundled writing rules file not found: {path}")
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"Writing rules file must contain a JSON object: {path}")
    return data


__all__ = [
    "SUPPORTED_WRITING_LOCALES",
    "load_writing_rules",
    "writing_rules_path",
]
