"""Backward-compatible facade for :mod:`research_intel.core.pack_registry`."""

from __future__ import annotations

from pathlib import Path

from research_intel.core.pack_registry import (
    ALLOWED_VALIDATOR_ENTRY_POINTS,
    _assert_no_symlinks_under_root,
    _detect_cwd_workspace_root,
    _resolve_pack_path_no_symlinks,
    get_pack,
    list_packs,
    load_pack_rules,
    pack_root,
    pack_search_dirs,
    resolve_entry_point,
    user_packs_dir,
    validate_pack_manifest,
    workspace_packs_dir,
)
from research_intel.core.pack_registry import (
    default_packs_dir as _core_default_packs_dir,
)


def default_packs_dir() -> Path:
    """Locate the installed Domain Packs directory (``packs/`` containing ``*/pack.json``)."""
    return _core_default_packs_dir(_anchor_file=__file__)


_REEXPORTED_INTERNAL = (
    _assert_no_symlinks_under_root,
    _detect_cwd_workspace_root,
    _resolve_pack_path_no_symlinks,
)

__all__ = [
    "ALLOWED_VALIDATOR_ENTRY_POINTS",
    "default_packs_dir",
    "get_pack",
    "list_packs",
    "load_pack_rules",
    "pack_root",
    "pack_search_dirs",
    "resolve_entry_point",
    "user_packs_dir",
    "validate_pack_manifest",
    "workspace_packs_dir",
]
