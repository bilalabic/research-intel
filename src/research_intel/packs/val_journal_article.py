"""Journal Article (IMRaD + APA7 / IEEE / Vancouver) declarative Domain Pack validator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from research_intel.core.io_utils import read_text_utf8
from research_intel.core.text import parse_markdown_sections
from research_intel.core.workspace import Workspace
from research_intel.packs.generic_validators import (
    _check_citations_and_references,
    _check_keywords_line,
    _check_placeholders,
    _check_relative_links,
    _check_required_sections,
    _finalize_result,
    _get_nested,
    _has_disclosure_statement,
    _load_pack_rules_safe,
    _locate_document,
)


def validate_imrad_article(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative IMRaD journal article validator supporting apa7, ieee, and vancouver."""
    rules = _load_pack_rules_safe(ws, "journal-article", packs_dir=packs_dir)
    cfg = ws.load_config()
    norm_stage = (stage or "").strip().lower().replace("_", "-") or None

    errors: list[str] = []
    warnings: list[str] = []
    results: list[dict[str, Any]] = []
    checks: dict[str, Any] = {"stage": norm_stage}

    # 1. Style profile validation (apa7 | ieee | vancouver)
    allowed_profiles = list(rules.get("allowed_style_profiles") or ["apa7", "ieee", "vancouver"])
    default_profile = str(rules.get("default_style_profile") or "ieee")
    raw_profile = (
        cfg.pack_config.get("style_profile")
        or cfg.pack_config.get("citation_style")
        or default_profile
    )
    style_profile = str(raw_profile).strip().lower()
    checks["style_profile"] = style_profile
    if style_profile not in allowed_profiles:
        errors.append(
            f"Unsupported journal style_profile {style_profile!r}; "
            f"must be one of {allowed_profiles}"
        )
        profile_cfg: dict[str, Any] = (
            rules.get("style_profiles", {}).get(default_profile, {})
        )
    else:
        profile_cfg = rules.get("style_profiles", {}).get(style_profile, {})

    # 2. Optional revise-and-resubmit response letter check
    if norm_stage == "revise-and-resubmit":
        resp_cands = tuple(
            _get_nested(rules, "document_candidates.response_to_reviewers", [])
            or (
                "outputs/drafts/response-to-reviewers.md",
                "outputs/response-to-reviewers.md",
            )
        )
        resp_path = _locate_document(ws, ("response_to_reviewers", "response"), resp_cands)
        if resp_path is None:
            errors.append(
                "Response-to-reviewers document (outputs/drafts/response-to-reviewers.md) missing "
                "for revise-and-resubmit stage"
            )
            checks["response_to_reviewers"] = {"found": False}
        else:
            resp_text = read_text_utf8(resp_path)
            resp_placeholders = _check_placeholders(resp_text, rules, errors)
            checks["response_to_reviewers"] = {
                "found": True,
                "file": str(resp_path),
                "placeholders": resp_placeholders,
            }

    # 3. Locate IMRaD manuscript
    ms_cands = tuple(
        _get_nested(rules, "document_candidates.manuscript", [])
        or (
            "outputs/drafts/imrad-manuscript.md",
            "outputs/drafts/manuscript.md",
            "outputs/manuscript.md",
        )
    )
    doc_path = _locate_document(ws, ("manuscript", "imrad_manuscript", "article"), ms_cands)
    if doc_path is None:
        msg = "IMRaD manuscript (outputs/drafts/imrad-manuscript.md) not found"
        if norm_stage in {"draft", "audit", "submit", "revise-and-resubmit"} or strict:
            errors.append(msg)
        else:
            warnings.append(msg)
        checks["document_found"] = False
        return _finalize_result(errors, warnings, checks, strict=strict)

    md_text = read_text_utf8(doc_path)
    secs = parse_markdown_sections(md_text, max_level=3)
    checks["document_found"] = True
    checks["file"] = str(doc_path)

    # 4. Required IMRaD sections + style-profile abstract word bounds
    sec_specs: list[dict[str, Any]] = []
    for raw_spec in rules.get("required_sections", []):
        spec = dict(raw_spec)
        if spec.get("id") == "abstract":
            if "abstract_min_words" in profile_cfg:
                spec["min_words"] = int(profile_cfg["abstract_min_words"])
            if "abstract_max_words" in profile_cfg:
                spec["max_words"] = int(profile_cfg["abstract_max_words"])
        sec_specs.append(spec)
    _check_required_sections(
        secs, sec_specs, md_text=md_text, stage=norm_stage, errors=errors, results=results
    )

    # 5. Keywords check (warn when omitted; error when out of range)
    _check_keywords_line(
        secs,
        md_text,
        min_kw=profile_cfg.get("keywords_min"),
        max_kw=profile_cfg.get("keywords_max"),
        errors=errors,
        warnings=warnings,
        missing_severity="warning",
        label="journal keywords",
        results=results,
    )

    # 6. Mandatory ethics & data-availability disclosures (optional AI warning)
    disclosure_status: dict[str, bool] = {}
    for disc in rules.get("required_disclosures", []):
        did = str(disc["id"])
        aliases = list(disc.get("aliases") or [did])
        present = _has_disclosure_statement(secs, md_text, aliases)
        disclosure_status[did] = present
        if not present:
            if disc.get("severity", "error") == "warning":
                warnings.append(f"Recommended journal disclosure missing: {did}")
            else:
                errors.append(
                    f"Required journal disclosure missing: {did} "
                    f"(include a heading or labeled statement such as {aliases[:3]})"
                )
    checks["disclosures"] = disclosure_status

    # 7. Citations matching active style profile, placeholders, relative links
    citation_mode = str(profile_cfg.get("citation_style") or "numeric-bracket")
    if style_profile == "apa7":
        citation_mode = "apa7"
    checks["citations"] = _check_citations_and_references(
        secs, rules, ws, citation_mode=citation_mode, errors=errors, warnings=warnings
    )
    checks["placeholders"] = _check_placeholders(md_text, rules, errors)
    checks["relative_links"] = _check_relative_links(md_text, errors)
    checks["sections"] = results
    return _finalize_result(errors, warnings, checks, strict=strict)


__all__ = ["validate_imrad_article"]
