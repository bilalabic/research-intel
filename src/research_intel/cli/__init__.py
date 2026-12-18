"""Pluggable CLI router and subcommands for Research Intelligence Kit (`ri`).

Uses PEP 562 lazy attribute loading so ``python -m research_intel.cli.app``
never emits a ``runpy`` RuntimeWarning from eager submodule pre-import.
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = ["GLOBAL_PARENT_PARSER", "build_parser", "main"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        mod = importlib.import_module("research_intel.cli.app")
        value = getattr(mod, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)
