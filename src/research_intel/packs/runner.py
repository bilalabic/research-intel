"""Declarative Domain Pack validation runner (CG5 contract for ``team-gates-audit``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from research_intel.core.workspace import Workspace
from research_intel.packs.registry import (
    ALLOWED_VALIDATOR_ENTRY_POINTS,
    get_pack,
    resolve_entry_point,
    validate_pack_manifest,
)

_STAGE_ALIASES: dict[str, str] = {
    "proposal": "proposal",
    "tybs": "tybs-check",
    "tybs_check": "tybs-check",
    "tybs-check": "tybs-check",
    "advisor_review": "advisor-review",
    "advisor-review": "advisor-review",
    "final_report": "final-report",
    "final-report": "final-report",
    "scoping": "scoping",
    "discovery": "discovery",
    "execution": "execution",
}


def normalize_stage(stage: str | None) -> str | None:
    """Normalize stage name aliases (supporting both hyphen and underscore forms)."""
    if stage is None:
        return None
    cleaned = stage.strip().lower()
    if not cleaned:
        return None
    return _STAGE_ALIASES.get(cleaned, cleaned.replace("_", "-"))


def validate_active_pack(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate the workspace's active Domain Pack and execute its declared validators.

    Contract required by ``audit/capability_gates.py`` (``CG5_PACK_VALIDATED``)::

        {
            "ok": bool,
            "pack_id": str,
            "errors": list[str],
            "warnings": list[str],
            "checks": dict[str, Any],
        }
    """
    config = ws.load_config()
    pack_id = config.active_pack.pack_id
    errors: list[str] = []
    warnings: list[str] = []
    checks: dict[str, Any] = {}

    manifest_report = validate_pack_manifest(
        pack_id,
        packs_dir=packs_dir,
        workspace_root=ws.root,
    )
    checks["manifest"] = manifest_report["checks"]
    errors.extend(manifest_report["errors"])
    warnings.extend(manifest_report["warnings"])

    if not manifest_report["ok"]:
        return {
            "ok": False,
            "pack_id": pack_id,
            "errors": errors,
            "warnings": warnings,
            "checks": checks,
        }

    manifest = get_pack(pack_id, packs_dir=packs_dir, workspace_root=ws.root)

    # 1. Locale compatibility check
    locale_ok = config.locale in manifest.supported_locales
    checks["locale"] = {
        "ok": locale_ok,
        "workspace_locale": config.locale,
        "supported_locales": list(manifest.supported_locales),
    }
    if not locale_ok:
        errors.append(
            f"Workspace locale {config.locale!r} is not supported by pack {pack_id!r} "
            f"(supported: {manifest.supported_locales})"
        )

    # 2. Stage validation against pack workflow_stages (if specified) — fail fast on invalid stage
    norm_stage = normalize_stage(stage)
    if norm_stage is not None and manifest.workflow_stages is not None:
        valid_stage_ids = {s.id for s in manifest.workflow_stages.stages}
        if norm_stage not in valid_stage_ids:
            errors.append(
                f"Unknown stage {stage!r} for pack {pack_id!r}; "
                f"valid stages: {sorted(valid_stage_ids)}"
            )
            checks["stage"] = {"ok": False, "requested": stage, "valid": sorted(valid_stage_ids)}
            checks["validators"] = {}
            return {
                "ok": False,
                "pack_id": pack_id,
                "errors": errors,
                "warnings": warnings,
                "checks": checks,
            }
        checks["stage"] = {"ok": True, "stage": norm_stage}

    # 3. Execute declarative validators from pack.json
    validator_checks: dict[str, Any] = {}
    for spec in manifest.validators:
        try:
            if spec.entry_point not in ALLOWED_VALIDATOR_ENTRY_POINTS:
                raise ValueError(
                    f"Validator entry point {spec.entry_point!r} is not in the built-in allowlist."
                )
            fn = resolve_entry_point(spec.entry_point)
            res = fn(ws, stage=norm_stage, strict=strict, packs_dir=packs_dir)
        except Exception as exc:  # noqa: BLE001
            msg = f"Validator {spec.id!r} crashed: {exc}"
            errors.append(msg)
            validator_checks[spec.id] = {"ok": False, "error": str(exc)}
            continue

        val_errors = list(res.get("errors") or [])
        val_warnings = list(res.get("warnings") or [])
        validator_checks[spec.id] = {
            "ok": bool(res.get("ok", len(val_errors) == 0)),
            "fail_closed": spec.fail_closed,
            "errors": val_errors,
            "warnings": val_warnings,
            "checks": res.get("checks") or {},
        }
        if spec.fail_closed:
            errors.extend(val_errors)
        else:
            warnings.extend(val_errors)
        warnings.extend(val_warnings)

    checks["validators"] = validator_checks

    return {
        "ok": len(errors) == 0,
        "pack_id": pack_id,
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
    }
