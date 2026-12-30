"""Literature Review (PRISMA 2020) declarative Domain Pack validator."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from research_intel.core.io_utils import read_text_utf8
from research_intel.core.text import fold_tr, parse_markdown_sections, parse_pipe_tables
from research_intel.core.workspace import Workspace
from research_intel.packs.generic_validators import (
    _check_citations_and_references,
    _check_placeholders,
    _check_relative_links,
    _check_required_sections,
    _finalize_result,
    _get_nested,
    _load_pack_rules_safe,
    _locate_document,
    _parse_number,
    _strip_comments,
)

_PRISMA_LABEL_MAP: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = tuple(
    (key, tuple(re.compile(pat) for pat in patterns))
    for key, patterns in (
        (
            "other_removed_before_screening",
            (
                r"other reason",
                r"diger neden",
                r"automation tools",
                r"otomasyon\w*.*(?:cikarilan|elenen|dislanan)",
            ),
        ),
        (
            "duplicates_removed",
            (r"duplicate", r"mukerrer", r"tekrar\w*", r"yinele\w*"),
        ),
        (
            "records_identified",
            (
                r"records identified",
                r"identified",
                r"tanimlanan kayit",
                r"belirlenen kayit",
                r"saptanan kayit",
            ),
        ),
        (
            "reports_excluded_fulltext",
            (
                r"reports excluded",
                r"full-text excluded",
                r"full text excluded",
                r"tam met(?:in|n)\w*.*(?:dislanan|cikarilan)",
            ),
        ),
        (
            "records_excluded_title_abstract",
            (
                r"records excluded",
                r"title/abstract excluded",
                r"title and abstract excluded",
                r"taramada dislanan",
                r"baslik\w*\s*(?:ve|/)\s*ozet\w*.*(?:dislanan|elenen)",
            ),
        ),
        ("records_screened", (r"records screened", r"screened", r"taranan kayit")),
        ("reports_not_retrieved", (r"not retrieved", r"erisilemeyen", r"ulasilamayan")),
        (
            "reports_sought",
            (
                r"reports sought",
                r"sought for retrieval",
                r"tam met(?:in|n)\w*.*(?:aranan|istenen)",
                r"erisim\w*.*aranan",
            ),
        ),
        (
            "reports_assessed",
            (
                r"reports assessed",
                r"assessed for eligibility",
                r"uygunlu\w*(?:\s+\w+)?\s+degerlendirilen",
                r"tam met(?:in|n)\w*.*degerlendirilen",
            ),
        ),
        (
            "studies_included",
            (r"studies included", r"included in review", r"dahil edilen calisma", r"dahil edilen"),
        ),
    )
)


def _extract_prisma_counts_from_md(
    md_text: str,
    *,
    locale: str | None = None,
) -> dict[str, int] | None:
    cleaned = _strip_comments(md_text)
    tables = parse_pipe_tables(cleaned)
    counts: dict[str, int] = {}
    label_re = re.compile(r"(?<!\w)(?:stages?|steps?|prisma|items?|asama\w*|adim\w*)(?!\w)")
    count_re = re.compile(r"(?<!\w)(?:counts?|n|records?|sayi\w*|adet\w*|adedi)(?!\w)")

    for rows in tables:
        if not rows:
            continue
        headers = list(rows[0].keys())
        label_col: str | None = None
        count_candidates: list[str] = []
        for h in headers:
            fh = fold_tr(h, ascii_fold=True)
            if label_col is None and label_re.search(fh):
                label_col = h
                continue
            if count_re.search(fh):
                count_candidates.append(h)

        if label_col is None or not count_candidates:
            continue

        # Prefer the candidate column whose cells actually parse as numbers (tie-break rightmost).
        count_col = max(
            count_candidates,
            key=lambda col: (
                sum(
                    1
                    for row in rows
                    if _parse_number(row.get(col, ""), locale=locale) is not None
                ),
                headers.index(col),
            ),
        )

        matched_in_table: dict[str, int] = {}
        for row in rows:
            lbl = fold_tr(row.get(label_col, ""), ascii_fold=True)
            num = _parse_number(row.get(count_col, ""), locale=locale)
            if num is None or not math.isfinite(num):
                continue
            for key, patterns in _PRISMA_LABEL_MAP:
                if any(pat.search(lbl) for pat in patterns):
                    matched_in_table[key] = int(round(num))
                    break
        if len(matched_in_table) >= 3:
            counts.update(matched_in_table)
            break
    return counts or None


def _flatten_dual_branch_prisma_counts(dual: dict[str, Any]) -> dict[str, int]:
    """Sum ``database_register`` and ``other_methods`` branches into comparable totals."""
    sum_keys = (
        "records_identified",
        "duplicates_removed",
        "other_removed_before_screening",
        "records_screened",
        "records_excluded_title_abstract",
        "reports_sought",
        "reports_not_retrieved",
        "reports_assessed",
        "reports_excluded_fulltext",
    )
    branches = [
        b
        for bname in ("database_register", "other_methods")
        if isinstance((b := dual.get(bname)), dict)
    ]
    if not branches:
        return {}

    totals: dict[str, int] = {}
    for key in sum_keys:
        vals: list[int] = []
        valid = True
        for b in branches:
            if key not in b or b[key] is None:
                continue
            raw_v = b[key]
            if (
                isinstance(raw_v, bool)
                or not isinstance(raw_v, (int, float))
                or not math.isfinite(raw_v)
                or int(raw_v) != raw_v
            ):
                valid = False
                break
            vals.append(int(raw_v))
        if valid and vals:
            totals[key] = sum(vals)

    raw_studies = dual.get("studies_included")
    if (
        raw_studies is not None
        and not isinstance(raw_studies, bool)
        and isinstance(raw_studies, (int, float))
        and math.isfinite(raw_studies)
        and int(raw_studies) == raw_studies
    ):
        totals["studies_included"] = int(raw_studies)
    else:
        inc_vals = [
            int(b["reports_included"])
            for b in branches
            if isinstance(b.get("reports_included"), int)
            and not isinstance(b.get("reports_included"), bool)
        ]
        if inc_vals:
            totals["studies_included"] = sum(inc_vals)
    return totals


def _validate_prisma_counts(
    counts: dict[str, Any],
    errors: list[str],
    *,
    source_label: str,
) -> dict[str, Any]:
    parsed: dict[str, int] = {}
    int_keys = (
        "records_identified",
        "duplicates_removed",
        "other_removed_before_screening",
        "records_screened",
        "records_excluded_title_abstract",
        "reports_sought",
        "reports_not_retrieved",
        "reports_assessed",
        "reports_excluded_fulltext",
        "studies_included",
    )
    for k in int_keys:
        if k in counts and counts[k] is not None:
            val = counts[k]
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(val)
                or int(val) != val
            ):
                errors.append(
                    f"PRISMA ({source_label}) field {k!r} must be an integer, got {val!r}"
                )
                continue
            ival = int(val)
            if ival < 0:
                errors.append(f"PRISMA ({source_label}) field {k!r} cannot be negative ({ival})")
            parsed[k] = ival

    # Equation 1: identified - duplicates - other == screened
    if "records_identified" in parsed and "records_screened" in parsed:
        dups = parsed.get("duplicates_removed", 0)
        other = parsed.get("other_removed_before_screening", 0)
        expected = parsed["records_identified"] - dups - other
        if expected != parsed["records_screened"]:
            errors.append(
                f"PRISMA ({source_label}) screening mismatch: "
                f"records_identified ({parsed['records_identified']}) - duplicates ({dups})"
                f"{f' - other ({other})' if other else ''} = {expected}, "
                f"but records_screened = {parsed['records_screened']}"
            )

    # Equation 2: screened - excluded_title_abstract == reports_sought (or assessed)
    if "records_screened" in parsed and "records_excluded_title_abstract" in parsed:
        excl_ta = parsed["records_excluded_title_abstract"]
        after_screen = parsed["records_screened"] - excl_ta
        if "reports_sought" in parsed:
            if after_screen != parsed["reports_sought"]:
                errors.append(
                    f"PRISMA ({source_label}) retrieval mismatch: "
                    f"records_screened ({parsed['records_screened']}) - "
                    f"records_excluded_title_abstract ({excl_ta}) "
                    f"= {after_screen}, but reports_sought = {parsed['reports_sought']}"
                )
        elif "reports_assessed" in parsed:
            not_ret = parsed.get("reports_not_retrieved", 0)
            if after_screen - not_ret != parsed["reports_assessed"]:
                errors.append(
                    f"PRISMA ({source_label}) full-text assessment mismatch: "
                    f"expected {after_screen - not_ret}, "
                    f"got reports_assessed = {parsed['reports_assessed']}"
                )

    # Equation 3: reports_sought - reports_not_retrieved == reports_assessed
    if "reports_sought" in parsed and "reports_assessed" in parsed:
        not_ret = parsed.get("reports_not_retrieved", 0)
        expected_assessed = parsed["reports_sought"] - not_ret
        if expected_assessed != parsed["reports_assessed"]:
            errors.append(
                f"PRISMA ({source_label}) assessment mismatch: "
                f"reports_sought ({parsed['reports_sought']}) - "
                f"reports_not_retrieved ({not_ret}) = {expected_assessed}, "
                f"but reports_assessed = {parsed['reports_assessed']}"
            )

    # Equation 4: reports_assessed - reports_excluded_fulltext == studies_included
    if (
        "reports_assessed" in parsed
        and "reports_excluded_fulltext" in parsed
        and "studies_included" in parsed
    ):
        expected_inc = parsed["reports_assessed"] - parsed["reports_excluded_fulltext"]
        if expected_inc != parsed["studies_included"]:
            errors.append(
                f"PRISMA ({source_label}) inclusion mismatch: "
                f"reports_assessed ({parsed['reports_assessed']}) - "
                f"reports_excluded_fulltext ({parsed['reports_excluded_fulltext']}) "
                f"= {expected_inc}, but studies_included = {parsed['studies_included']}"
            )

    # Sanity bound: studies_included <= records_identified
    if "studies_included" in parsed and "records_identified" in parsed:
        if parsed["studies_included"] > parsed["records_identified"]:
            errors.append(
                f"PRISMA ({source_label}) impossible count: "
                f"studies_included ({parsed['studies_included']}) > "
                f"records_identified ({parsed['records_identified']})"
            )

    # Optional exclusion_reasons sum check
    reasons = counts.get("exclusion_reasons")
    if isinstance(reasons, dict) and "reports_excluded_fulltext" in parsed:
        reason_sum = 0
        for rname, rcount in reasons.items():
            if (
                isinstance(rcount, bool)
                or not isinstance(rcount, (int, float))
                or not math.isfinite(rcount)
                or int(rcount) != rcount
                or rcount < 0
            ):
                errors.append(
                    f"PRISMA ({source_label}) invalid exclusion reason count "
                    f"for {rname!r}: {rcount!r}"
                )
            else:
                reason_sum += int(rcount)
        if reason_sum != parsed["reports_excluded_fulltext"]:
            errors.append(
                f"PRISMA ({source_label}) full-text exclusion reasons sum ({reason_sum}) "
                f"!= reports_excluded_fulltext ({parsed['reports_excluded_fulltext']})"
            )

    return parsed


def validate_prisma_review(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative PRISMA 2020 systematic literature review validator."""
    rules = _load_pack_rules_safe(ws, "literature-review", packs_dir=packs_dir)
    cfg = ws.load_config()
    norm_stage = (stage or "").strip().lower().replace("_", "-") or None

    errors: list[str] = []
    warnings: list[str] = []
    results: list[dict[str, Any]] = []
    checks: dict[str, Any] = {"stage": norm_stage}

    # 1. Always validate structured pack_config["prisma"] if present
    prisma_cfg = cfg.pack_config.get("prisma")
    cfg_counts: dict[str, int] | None = None
    dual_cfg_totals: dict[str, int] | None = None
    dual_cfg_ok = False
    if isinstance(prisma_cfg, dict):
        if "database_register" in prisma_cfg or "other_methods" in prisma_cfg:
            from research_intel.export.prisma_flow import validate_prisma_flow_counts

            db_errs, db_warns = validate_prisma_flow_counts(prisma_cfg, strict=False)
            errors.extend(db_errs)
            warnings.extend(db_warns)
            checks["prisma_dual_branch_config"] = prisma_cfg
            dual_cfg_totals = _flatten_dual_branch_prisma_counts(prisma_cfg)
            dual_cfg_ok = len(db_errs) == 0 and bool(dual_cfg_totals)
        else:
            cfg_counts = _validate_prisma_counts(prisma_cfg, errors, source_label="pack_config")
            checks["prisma_config"] = cfg_counts

    # 1b. Dual-screener ledger (sources/screening.jsonl): CG5 fail-closed on unresolved FT conflicts
    screening_path = ws.sources_dir / "screening.jsonl"
    ledger_totals: dict[str, int] | None = None
    ledger_has_counts = False
    ledger_ok = False
    if screening_path.is_file():
        from research_intel.audit.screening import summarize_screening
        from research_intel.export.prisma_flow import (
            compute_prisma_counts,
            validate_prisma_flow_counts,
        )

        scr_summary = summarize_screening(ws)
        checks["screening_ledger"] = scr_summary
        ft_info = scr_summary["stages"]["full_text"]
        if ft_info["conflicts_pending"] > 0:
            errors.append(
                f"PRISMA CG5 blocked: {ft_info['conflicts_pending']} unresolved full-text "
                f"screening conflict(s) ({ft_info['conflicts_pending_ids']}); resolve via "
                "'ri screen resolve'."
            )
        ta_info = scr_summary["stages"]["title_abstract"]
        if ta_info["conflicts_pending"] > 0 and not scr_summary["auto_advance_uncertain"]:
            warnings.append(
                f"PRISMA screening: {ta_info['conflicts_pending']} unresolved title/abstract "
                f"conflict(s) ({ta_info['conflicts_pending_ids']})."
            )
        ledger_counts = compute_prisma_counts(ws)
        l_errs, l_warns = validate_prisma_flow_counts(ledger_counts, strict=False)
        for le in l_errs:
            if le not in errors:
                errors.append(le)
        for lw in l_warns:
            if lw not in warnings:
                warnings.append(lw)
        checks["prisma_dual_branch"] = ledger_counts
        ledger_totals = _flatten_dual_branch_prisma_counts(ledger_counts)
        has_nonempty_ledger = screening_path.stat().st_size > 0
        ledger_has_counts = has_nonempty_ledger and (
            ledger_totals.get("records_identified", 0) > 0
            or ledger_totals.get("records_screened", 0) > 0
        )
        ledger_ok = len(l_errs) == 0 and ledger_has_counts

    has_structured_counts = bool(cfg_counts) or bool(dual_cfg_totals) or ledger_has_counts

    # 2. Locate protocol or systematic review deliverable
    is_protocol = norm_stage == "protocol"
    protocol_cands = tuple(
        _get_nested(rules, "document_candidates.protocol", [])
        or ("outputs/drafts/review-protocol.md", "outputs/review-protocol.md")
    )
    review_cands = tuple(
        _get_nested(rules, "document_candidates.review", [])
        or (
            "outputs/drafts/systematic-review.md",
            "outputs/systematic-review.md",
            "outputs/drafts/review.md",
        )
    )

    if is_protocol:
        doc_path = _locate_document(ws, ("review_protocol", "protocol"), protocol_cands)
    else:
        doc_path = _locate_document(ws, ("systematic_review", "review"), review_cands)
        if doc_path is None and norm_stage is None:
            doc_path = _locate_document(ws, ("review_protocol", "protocol"), protocol_cands)
            if doc_path is not None:
                is_protocol = True

    if doc_path is None:
        msg = (
            "PRISMA review protocol (outputs/drafts/review-protocol.md) not found"
            if is_protocol
            else "Systematic review manuscript (outputs/drafts/systematic-review.md) not found"
        )
        if norm_stage in {"protocol", "screen", "extract", "synthesize", "audit"} or strict:
            errors.append(msg)
        else:
            warnings.append(msg)
        checks["document_found"] = False
        return _finalize_result(errors, warnings, checks, strict=strict)

    md_text = read_text_utf8(doc_path)
    secs = parse_markdown_sections(md_text, max_level=3)
    checks["document_found"] = True
    checks["file"] = str(doc_path)
    checks["document_kind"] = "protocol" if is_protocol else "systematic_review"

    # 3. Required sections
    sec_specs = (
        rules.get("protocol_required_sections", [])
        if is_protocol
        else rules.get("review_required_sections", [])
    )
    _check_required_sections(
        secs, sec_specs, md_text=md_text, stage=norm_stage, errors=errors, results=results
    )

    # 4. Inclusion/exclusion criteria, search databases & risk-of-bias elements
    folded_body = fold_tr(_strip_comments(md_text), ascii_fold=True)
    for elem in rules.get("methods_required_elements", []):
        elem_id = str(elem["id"])
        req_in_protocol = bool(elem.get("required_in_protocol", True))
        if is_protocol and not req_in_protocol:
            continue
        keywords = [fold_tr(str(k), ascii_fold=True) for k in elem.get("keywords", [])]
        if keywords and not any(k in folded_body for k in keywords):
            errors.append(
                f"PRISMA 2020 required methodological element missing: {elem_id} "
                f"(expected keywords such as {elem.get('keywords', [])[:4]})"
            )

    # 5. PRISMA flow counts in Markdown + cross-check with pack_config / dual-branch / ledger
    md_counts = _extract_prisma_counts_from_md(md_text, locale=cfg.locale)
    if md_counts is not None:
        parsed_md = _validate_prisma_counts(md_counts, errors, source_label="markdown_table")
        checks["prisma_table"] = parsed_md
        if cfg_counts is not None:
            for k in sorted(set(cfg_counts) & set(parsed_md)):
                if cfg_counts[k] != parsed_md[k]:
                    errors.append(
                        f"PRISMA count mismatch between pack_config and Markdown table for {k!r}: "
                        f"config={cfg_counts[k]} vs markdown={parsed_md[k]}"
                    )
        elif dual_cfg_ok and dual_cfg_totals:
            for k in sorted(set(dual_cfg_totals) & set(parsed_md)):
                if dual_cfg_totals[k] != parsed_md[k]:
                    errors.append(
                        f"PRISMA count mismatch between dual-branch pack_config and Markdown "
                        f"table for {k!r}: config={dual_cfg_totals[k]} vs markdown={parsed_md[k]}"
                    )
        elif ledger_ok and ledger_totals:
            for k in sorted(set(ledger_totals) & set(parsed_md)):
                if ledger_totals[k] != parsed_md[k]:
                    errors.append(
                        f"PRISMA count mismatch between screening.jsonl and Markdown table for "
                        f"{k!r}: ledger={ledger_totals[k]} vs markdown={parsed_md[k]}"
                    )
    elif not is_protocol and not has_structured_counts:
        errors.append(
            "PRISMA 2020 flow counts missing: provide a PRISMA flow summary table in the review, "
            "pack_config['prisma'] counts, or a populated sources/screening.jsonl ledger"
        )

    # 6. Placeholders, relative links, citations & catalog DOIs
    checks["placeholders"] = _check_placeholders(md_text, rules, errors)
    checks["relative_links"] = _check_relative_links(md_text, errors)
    if not is_protocol:
        checks["citations"] = _check_citations_and_references(
            secs, rules, ws, citation_mode="author-year", errors=errors, warnings=warnings
        )
    checks["sections"] = results
    return _finalize_result(errors, warnings, checks, strict=strict)


__all__ = [
    "_PRISMA_LABEL_MAP",
    "_extract_prisma_counts_from_md",
    "_flatten_dual_branch_prisma_counts",
    "_validate_prisma_counts",
    "validate_prisma_review",
]
