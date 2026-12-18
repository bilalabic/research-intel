"""Declarative Domain Pack discovery, manifest validation, and safe asset resolution."""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from research_intel.core.io_utils import read_json, sha256_file
from research_intel.core.security import resolve_safe_path
from research_intel.schemas.pack import PackManifest

ALLOWED_VALIDATOR_ENTRY_POINTS: frozenset[str] = frozenset(
    {
        "research_intel.packs.tubitak_2209a:validate_workspace_tybs",
        "research_intel.packs.tubitak_2209a:validate_workspace_t07",
        "research_intel.packs.generic_validators:validate_grant_proposal",
        "research_intel.packs.generic_validators:validate_imrad_article",
        "research_intel.packs.generic_validators:validate_prisma_review",
        "research_intel.packs.generic_validators:validate_thesis_workspace",
    }
)


def default_packs_dir() -> Path:
    """Locate the installed Domain Packs directory (``packs/`` containing ``*/pack.json``)."""
    env_dir = (os.environ.get("RESEARCH_INTEL_PACKS_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).resolve()

    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "packs"
        if (
            candidate.is_dir()
            and not (candidate / "__init__.py").exists()
            and any(candidate.glob("*/pack.json"))
        ):
            return candidate

    cwd_candidate = (Path.cwd() / "packs").resolve()
    if (
        cwd_candidate.is_dir()
        and not (cwd_candidate / "__init__.py").exists()
        and any(cwd_candidate.glob("*/pack.json"))
    ):
        return cwd_candidate

    bundled_candidate = here.parents[1] / "_bundled" / "packs"
    if bundled_candidate.is_dir() and any(bundled_candidate.glob("*/pack.json")):
        return bundled_candidate

    if cwd_candidate.is_dir() and not (cwd_candidate / "__init__.py").exists():
        return cwd_candidate

    for parent in here.parents:
        candidate = parent / "packs"
        if candidate.is_dir() and not (candidate / "__init__.py").exists():
            return candidate

    return cwd_candidate


def pack_root(pack_id: str, *, packs_dir: Path | str | None = None) -> Path:
    """Resolve and verify the root directory of an installed Domain Pack."""
    base = Path(packs_dir).resolve() if packs_dir is not None else default_packs_dir()
    if not pack_id or "/" in pack_id or "\\" in pack_id or pack_id in {".", ".."}:
        raise ValueError(f"Invalid pack_id: {pack_id!r}")
    root = resolve_safe_path(base, pack_id)
    manifest_path = root / "pack.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Pack {pack_id!r} not found (missing {manifest_path})")
    return root


def get_pack(pack_id: str, *, packs_dir: Path | str | None = None) -> PackManifest:
    """Load and validate ``packs/<pack_id>/pack.json`` via ``PackManifest``."""
    root = pack_root(pack_id, packs_dir=packs_dir)
    raw = read_json(root / "pack.json")
    manifest = PackManifest.model_validate(raw)
    if manifest.pack_id != pack_id:
        raise ValueError(
            f"Pack directory {pack_id!r} does not match manifest pack_id {manifest.pack_id!r}"
        )
    return manifest


def list_packs(*, packs_dir: Path | str | None = None) -> list[PackManifest]:
    """Discover and validate all installed Domain Packs under ``packs/*/pack.json``."""
    base = Path(packs_dir).resolve() if packs_dir is not None else default_packs_dir()
    if not base.is_dir():
        return []

    manifests: list[PackManifest] = []
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        manifest_path = entry / "pack.json"
        if not manifest_path.is_file():
            continue
        manifests.append(get_pack(entry.name, packs_dir=base))
    return manifests


def load_pack_rules(
    pack_id: str,
    rules_rel: str | None = None,
    *,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Load a pack's default or named JSON rules file safely inside ``pack_root``."""
    manifest = get_pack(pack_id, packs_dir=packs_dir)
    root = pack_root(pack_id, packs_dir=packs_dir)
    rel = rules_rel or manifest.default_rules
    rules_path = resolve_safe_path(root, rel)
    if not rules_path.is_file():
        raise FileNotFoundError(f"Pack rules file not found: {rules_path}")
    data = read_json(rules_path)
    if not isinstance(data, dict):
        raise ValueError(f"Pack rules file must be a JSON object: {rules_path}")
    return data


def resolve_entry_point(entry_point: str) -> Callable[..., Any]:
    """Import and return a built-in allowlisted ``module.path:callable_name`` validator."""
    cleaned = entry_point.strip() if isinstance(entry_point, str) else ""
    if ":" not in cleaned:
        raise ValueError(f"Invalid entry_point format (expected module:callable): {entry_point!r}")
    mod_name, attr_name = cleaned.split(":", 1)
    if (
        not mod_name.startswith("research_intel.packs.")
        or not attr_name
        or attr_name.startswith("_")
        or cleaned not in ALLOWED_VALIDATOR_ENTRY_POINTS
    ):
        raise ValueError(
            f"Validator entry point {entry_point!r} is not in the built-in allowlist "
            "(fail-closed security policy)."
        )
    module = importlib.import_module(mod_name)
    target = getattr(module, attr_name, None)
    if not callable(target):
        raise TypeError(f"Entry point {entry_point!r} is not callable")
    return target


def validate_pack_manifest(
    pack_id: str,
    *,
    packs_dir: Path | str | None = None,
    require_skills: bool = False,
) -> dict[str, Any]:
    """Validate a Domain Pack's manifest, bundled asset hashes, and validator entry points."""
    errors: list[str] = []
    warnings: list[str] = []
    checks: dict[str, Any] = {}

    try:
        root = pack_root(pack_id, packs_dir=packs_dir)
    except (FileNotFoundError, ValueError) as exc:
        return {
            "ok": False,
            "pack_id": pack_id,
            "errors": [str(exc)],
            "warnings": [],
            "checks": {"manifest": {"ok": False, "error": str(exc)}},
        }

    try:
        manifest = get_pack(pack_id, packs_dir=packs_dir)
        checks["manifest"] = {"ok": True, "version": manifest.version}
    except (ValidationError, ValueError, FileNotFoundError) as exc:
        errors.append(f"Invalid pack.json manifest: {exc}")
        return {
            "ok": False,
            "pack_id": pack_id,
            "errors": errors,
            "warnings": warnings,
            "checks": {"manifest": {"ok": False, "error": str(exc)}},
        }

    # 1. Default rules file
    try:
        default_rules_path = resolve_safe_path(root, manifest.default_rules)
        if not default_rules_path.is_file():
            errors.append(f"Default rules file missing: {manifest.default_rules}")
            checks["default_rules"] = {"ok": False, "path": manifest.default_rules}
        else:
            parsed = read_json(default_rules_path)
            ok_obj = isinstance(parsed, dict)
            if not ok_obj:
                errors.append(f"Default rules file is not a JSON object: {manifest.default_rules}")
            checks["default_rules"] = {
                "ok": ok_obj,
                "path": manifest.default_rules,
                "sha256": sha256_file(default_rules_path),
            }
    except (ValueError, OSError) as exc:
        errors.append(f"Default rules file unreadable: {exc}")
        checks["default_rules"] = {"ok": False, "error": str(exc)}

    # 2. Rules catalog SHA-256 verification
    rules_status: dict[str, Any] = {}
    for entry in manifest.rules_catalog:
        try:
            rpath = resolve_safe_path(root, entry.path)
            if not rpath.is_file():
                errors.append(f"Rules catalog file missing: {entry.path}")
                rules_status[entry.id] = {"ok": False, "reason": "missing"}
                continue
            read_json(rpath)
            actual = sha256_file(rpath)
            if actual != entry.sha256:
                errors.append(
                    f"Rules SHA-256 mismatch for {entry.id} ({entry.path}): "
                    f"expected {entry.sha256[:16]}, got {actual[:16]}"
                )
                rules_status[entry.id] = {
                    "ok": False,
                    "expected": entry.sha256,
                    "actual": actual,
                }
            else:
                rules_status[entry.id] = {"ok": True, "sha256": actual}
        except (ValueError, OSError) as exc:
            errors.append(f"Rules catalog entry {entry.id!r} invalid: {exc}")
            rules_status[entry.id] = {"ok": False, "error": str(exc)}
    checks["rules_catalog"] = rules_status

    # 3. Templates existence + SHA-256 verification
    tpl_status: dict[str, Any] = {}
    for tpl in manifest.templates:
        try:
            tpath = resolve_safe_path(root, tpl.path)
            if not tpath.is_file():
                errors.append(f"Template file missing: {tpl.path}")
                tpl_status[tpl.id] = {"ok": False, "reason": "missing"}
                continue
            actual = sha256_file(tpath)
            if tpl.sha256 and actual != tpl.sha256:
                errors.append(
                    f"Template SHA-256 mismatch for {tpl.id} ({tpl.path}): "
                    f"expected {tpl.sha256[:16]}, got {actual[:16]}"
                )
                tpl_status[tpl.id] = {
                    "ok": False,
                    "expected": tpl.sha256,
                    "actual": actual,
                }
            else:
                tpl_status[tpl.id] = {"ok": True, "sha256": actual}
        except (ValueError, OSError) as exc:
            errors.append(f"Template {tpl.id!r} unreadable: {exc}")
            tpl_status[tpl.id] = {"ok": False, "error": str(exc)}
    checks["templates"] = tpl_status

    # 4. Rubrics / checklists existence
    rubric_status: dict[str, Any] = {}
    for rub in manifest.rubrics:
        try:
            rub_path = resolve_safe_path(root, rub.path)
            exists = rub_path.is_file()
            if not exists:
                errors.append(f"Rubric/checklist file missing: {rub.path}")
            rubric_status[rub.id] = {"ok": exists, "path": rub.path}
        except ValueError as exc:
            errors.append(f"Invalid rubric path {rub.path!r}: {exc}")
            rubric_status[rub.id] = {"ok": False, "error": str(exc)}
    checks["rubrics"] = rubric_status

    # 5. Validator entry points
    val_status: dict[str, Any] = {}
    for val in manifest.validators:
        try:
            resolve_entry_point(val.entry_point)
            val_status[val.id] = {"ok": True, "entry_point": val.entry_point}
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Validator {val.id!r} entry point failed ({val.entry_point}): {exc}")
            val_status[val.id] = {"ok": False, "error": str(exc)}
    checks["validators"] = val_status

    # 6. Declared skills presence (warning unless require_skills=True)
    skill_status: dict[str, Any] = {}
    for sk in manifest.skills:
        try:
            sk_path = resolve_safe_path(root, sk.source_path)
            exists = sk_path.is_file()
            missing_refs: list[str] = []
            if exists:
                for ref_rel in sk.references:
                    ref_path = resolve_safe_path(sk_path.parent, ref_rel)
                    if not ref_path.is_file():
                        missing_refs.append(ref_rel)
            if not exists:
                msg = f"Pack skill file not present: {sk.source_path}"
                (errors if require_skills else warnings).append(msg)
            elif missing_refs:
                msg = f"Pack skill {sk.materialized_name} missing references: {missing_refs}"
                (errors if require_skills else warnings).append(msg)
            skill_status[sk.materialized_name] = {
                "ok": exists and not missing_refs,
                "exists": exists,
                "missing_references": missing_refs,
            }
        except ValueError as exc:
            errors.append(f"Invalid skill path {sk.source_path!r}: {exc}")
            skill_status[sk.materialized_name] = {"ok": False, "error": str(exc)}
    checks["skills"] = skill_status

    return {
        "ok": len(errors) == 0,
        "pack_id": manifest.pack_id,
        "version": manifest.version,
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
    }
