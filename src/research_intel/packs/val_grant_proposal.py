"""Generic Grant Proposal (Work Packages + Budget Sum + Risks) declarative Domain Pack validator."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from research_intel.core.io_utils import read_text_utf8
from research_intel.core.text import fold_tr, parse_markdown_sections, parse_pipe_tables
from research_intel.core.workspace import Workspace
from research_intel.packs.generic_validators import (
    _ISO_YM_RE,
    _SUMMARY_ROW_TOKENS,
    _YEAR_4DIGIT_RE,
    _check_citations_and_references,
    _check_placeholders,
    _check_relative_links,
    _check_required_sections,
    _finalize_result,
    _find_section,
    _get_nested,
    _load_pack_rules_safe,
    _locate_document,
    _parse_number,
    _strip_comments,
)


def _check_grant_work_plan(
    secs: dict[str, str],
    rules: dict[str, Any],
    pack_config: dict[str, Any],
    errors: list[str],
    warnings: list[str],
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    wp_rules = rules.get("work_plan") or {}
    aliases = list(
        wp_rules.get("section_aliases")
        or ["work plan", "work packages", "timeline", "calisma takvimi", "is paketleri"]
    )
    wp_sec = _find_section(secs, aliases)
    if wp_sec is None:
        return {"found": False}

    tables = parse_pipe_tables(_strip_comments(wp_sec[1]))
    if not tables or not tables[0]:
        errors.append("Grant Work Plan section must contain a non-empty work-package table")
        return {"found": True, "table_found": False}

    rows = tables[0]
    headers = list(rows[0].keys())

    def _pick_col_re(*patterns: str, exclude: set[str] | None = None) -> str | None:
        skip = exclude or set()
        for h in headers:
            if h in skip:
                continue
            fh = fold_tr(h, ascii_fold=True)
            if any(re.search(pat, fh) for pat in patterns):
                return h
        return None

    col_wp = _pick_col_re(
        r"(?<!\w)(?:wp|work\s+package\w*|package\w*|tasks?|is\s+paket\w*|faaliyet\w*)(?!\w)"
    )
    used_cols: set[str] = {col_wp} if col_wp else set()
    col_month = _pick_col_re(
        r"(?<!\w)(?:months?|duration\w*|timeline\w*|ay|aylar\w*|sure\w*)(?!\w)",
        exclude=used_cols,
    )
    if col_month:
        used_cols.add(col_month)
    col_pct = _pick_col_re(
        r"(?<!\w)(?:weights?|contributions?|shares?|katki\w*)(?!\w)",
        r"%",
        exclude=used_cols,
    )

    max_months = int(
        pack_config.get("max_months")
        or pack_config.get("duration_months")
        or wp_rules.get("default_max_months", 36)
    )
    min_wps = int(wp_rules.get("min_work_packages", 2))
    target_pct = int(wp_rules.get("contribution_total", 100))

    wp_count = 0
    total_pct = 0.0
    has_pct_values = False
    observed_max_month = 0
    iso_ym_points: list[tuple[int, int]] = []

    for row in rows:
        first_cell = fold_tr(next(iter(row.values()), ""), ascii_fold=True).strip()
        wp_cell = fold_tr(row.get(col_wp, ""), ascii_fold=True).strip() if col_wp else first_cell
        if first_cell in _SUMMARY_ROW_TOKENS or wp_cell in _SUMMARY_ROW_TOKENS:
            continue

        wp_count += 1
        if col_pct is not None:
            cell = row.get(col_pct, "")
            pct_matches = re.findall(r"%\s*(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*%", cell)
            if pct_matches:
                has_pct_values = True
                raw_val = pct_matches[-1][0] or pct_matches[-1][1]
                parsed = _parse_number(raw_val, locale=locale)
                if parsed is not None:
                    total_pct += parsed
            else:
                parsed = _parse_number(cell, locale=locale)
                if parsed is not None:
                    has_pct_values = True
                    total_pct += parsed

        if col_month is not None:
            month_cell = row.get(col_month, "")
            ym_hits = _ISO_YM_RE.findall(month_cell)
            if ym_hits:
                for y_str, m_str in ym_hits:
                    iso_ym_points.append((int(y_str), int(m_str)))
            else:
                cleaned_m = _YEAR_4DIGIT_RE.sub(" ", month_cell)
                months = [int(x) for x in re.findall(r"\d+", cleaned_m)]
                if months:
                    observed_max_month = max(observed_max_month, max(months))

    if iso_ym_points:
        min_y, min_m = min(iso_ym_points)
        max_y, max_m = max(iso_ym_points)
        span_months = (max_y - min_y) * 12 + (max_m - min_m) + 1
        observed_max_month = max(observed_max_month, span_months)

    if wp_count < min_wps:
        errors.append(
            f"Grant work plan must include at least {min_wps} work packages (found {wp_count})"
        )

    if col_pct is not None and has_pct_values:
        if not math.isclose(total_pct, float(target_pct), abs_tol=0.01):
            errors.append(
                f"Work-package contribution weights must sum to {target_pct}% "
                f"(got {total_pct:g}%)"
            )
    elif col_pct is None:
        warnings.append("Work-package table has no contribution/weight (%) column")

    if col_month is not None:
        if observed_max_month <= 0:
            errors.append("Work-package timeline contains no valid month numbers")
        elif observed_max_month > max_months:
            errors.append(
                f"Work-package duration ({observed_max_month} months) "
                f"exceeds limit ({max_months} months)"
            )

    return {
        "found": True,
        "table_found": True,
        "work_package_count": wp_count,
        "contribution_sum": total_pct if has_pct_values else None,
        "max_month": observed_max_month,
        "max_months_limit": max_months,
    }


def _check_grant_budget(
    secs: dict[str, str] | None,
    rules: dict[str, Any],
    pack_config: dict[str, Any],
    errors: list[str],
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    budget_rules = rules.get("budget") or {}
    cfg_budget = pack_config.get("budget")
    max_amount: float | None = None
    if isinstance(cfg_budget, dict) and isinstance(cfg_budget.get("max_amount"), (int, float)):
        max_amount = float(cfg_budget["max_amount"])
    elif isinstance(budget_rules.get("default_max_budget"), (int, float)):
        max_amount = float(budget_rules["default_max_budget"])

    excluded_raw = list(budget_rules.get("excluded_items") or [])
    if isinstance(cfg_budget, dict) and isinstance(cfg_budget.get("excluded_items"), list):
        excluded_raw.extend(cfg_budget["excluded_items"])
    excluded_norm = [fold_tr(str(x), ascii_fold=True).split("(")[0].strip() for x in excluded_raw]

    info: dict[str, Any] = {"max_amount": max_amount}
    cfg_total: float | None = None

    # 1. Validate pack_config["budget"] if present
    if isinstance(cfg_budget, dict):
        items = cfg_budget.get("items")
        declared = cfg_budget.get("total")
        if isinstance(items, dict):
            item_sum = 0.0
            for cat, amt in items.items():
                if isinstance(amt, bool) or not isinstance(amt, (int, float)):
                    errors.append(f"Budget config item {cat!r} has non-numeric amount: {amt!r}")
                    continue
                if amt < 0:
                    errors.append(f"Budget config item {cat!r} cannot be negative ({amt})")
                item_sum += float(amt)
                fcat = fold_tr(str(cat), ascii_fold=True)
                for ex in excluded_norm:
                    if ex and ex in fcat and amt > 0:
                        errors.append(
                            f"Excluded budget category used in pack_config: {cat} ({amt})"
                        )
            info["config_items_sum"] = round(item_sum, 2)
            if isinstance(declared, (int, float)):
                cfg_total = float(declared)
                if not math.isclose(item_sum, cfg_total, abs_tol=0.01):
                    errors.append(
                        f"Budget config items sum ({item_sum:g}) does not match declared total "
                        f"({cfg_total:g})"
                    )
            else:
                cfg_total = item_sum
        elif isinstance(declared, (int, float)):
            cfg_total = float(declared)

        if cfg_total is not None:
            info["config_total"] = round(cfg_total, 2)
            if cfg_total < 0:
                errors.append(f"Budget total cannot be negative ({cfg_total:g})")
            if max_amount is not None and cfg_total > max_amount:
                errors.append(
                    f"Budget total ({cfg_total:g}) exceeds maximum allowed cap ({max_amount:g})"
                )

    # 2. Validate Markdown Budget table if document sections are available
    if secs is not None:
        aliases = list(
            budget_rules.get("section_aliases")
            or ["budget", "budget justification", "butce", "butce gerekcesi"]
        )
        b_sec = _find_section(secs, aliases)
        if b_sec is not None:
            tables = parse_pipe_tables(_strip_comments(b_sec[1]))
            if not tables or not tables[0]:
                errors.append("Grant Budget section must contain a structured budget table")
                info["table_found"] = False
                return info

            rows = tables[0]
            headers = list(rows[0].keys())
            cat_re = re.compile(
                r"(?<!\w)(?:categor\w*|items?|lines?|kalem\w*|gider\w*|tur|turu|turler\w*)(?!\w)"
            )
            strong_amt_re = re.compile(
                r"(?<!\w)(?:amounts?|costs?|tutar\w*|maliyet\w*|total|toplam)(?!\w)"
            )
            weak_amt_re = re.compile(r"(?<!\w)(?:budget\w*|butce\w*)(?!\w)")

            # Pick category column first so "Budget Category" never collides with col_amount.
            col_cat: str | None = None
            for h in headers:
                if cat_re.search(fold_tr(h, ascii_fold=True)):
                    col_cat = h
                    break

            amt_candidates = [
                (2, h)
                for h in headers
                if h != col_cat and strong_amt_re.search(fold_tr(h, ascii_fold=True))
            ]
            amt_candidates.extend(
                (1, h)
                for h in headers
                if h != col_cat
                and not strong_amt_re.search(fold_tr(h, ascii_fold=True))
                and weak_amt_re.search(fold_tr(h, ascii_fold=True))
            )
            col_amount: str | None = None
            if amt_candidates:
                _, col_amount = max(
                    amt_candidates,
                    key=lambda item: (
                        sum(
                            1
                            for row in rows
                            if _parse_number(row.get(item[1], ""), locale=locale) is not None
                        ),
                        item[0],
                        headers.index(item[1]),
                    ),
                )

            if col_amount is None:
                errors.append("Grant Budget table is missing an Amount/Cost/Tutar column")
                info["table_found"] = True
                return info

            line_sum = 0.0
            declared_row_total: float | None = None
            line_count = 0
            for row in rows:
                first_cell = fold_tr(next(iter(row.values()), ""), ascii_fold=True).strip()
                cat_cell = (
                    fold_tr(row.get(col_cat, ""), ascii_fold=True).strip()
                    if col_cat
                    else first_cell
                )
                amt = _parse_number(row.get(col_amount, ""), locale=locale)
                is_total = (
                    first_cell in _SUMMARY_ROW_TOKENS
                    or cat_cell in _SUMMARY_ROW_TOKENS
                    or first_cell.startswith("total")
                    or first_cell.startswith("toplam")
                )
                if is_total:
                    if amt is not None:
                        declared_row_total = amt
                    continue
                if amt is None:
                    errors.append(
                        f"Budget table row has unparseable amount in column {col_amount!r}: "
                        f"{row.get(col_amount, '')!r}"
                    )
                    continue
                if amt < 0:
                    errors.append(f"Budget table row has negative amount: {amt:g}")
                line_sum += amt
                line_count += 1
                for ex in excluded_norm:
                    if ex and ex in cat_cell and amt > 0:
                        errors.append(f"Excluded budget category in table: {cat_cell} ({amt:g})")

            info["table_found"] = True
            info["table_line_count"] = line_count
            info["table_items_sum"] = round(line_sum, 2)
            info["table_declared_total"] = (
                round(declared_row_total, 2) if declared_row_total is not None else None
            )

            if line_count == 0:
                errors.append("Grant Budget table must contain at least one budget line item")
            if declared_row_total is not None and not math.isclose(
                line_sum, declared_row_total, abs_tol=0.01
            ):
                errors.append(
                    f"Grant Budget table items sum ({line_sum:g}) does not match Total row "
                    f"({declared_row_total:g})"
                )
            effective_table_total = (
                declared_row_total if declared_row_total is not None else line_sum
            )
            if max_amount is not None and effective_table_total > max_amount:
                errors.append(
                    f"Grant Budget table total ({effective_table_total:g}) exceeds maximum cap "
                    f"({max_amount:g})"
                )
            if cfg_total is not None and not math.isclose(
                effective_table_total, cfg_total, abs_tol=0.01
            ):
                errors.append(
                    f"Budget mismatch between pack_config ({cfg_total:g}) and Markdown table "
                    f"({effective_table_total:g})"
                )

    return info


def validate_grant_proposal(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative generic grant proposal validator (sections, work packages, budget sum, risks)."""
    rules = _load_pack_rules_safe(ws, "grant-proposal", packs_dir=packs_dir)
    cfg = ws.load_config()
    norm_stage = (stage or "").strip().lower().replace("_", "-") or None

    errors: list[str] = []
    warnings: list[str] = []
    results: list[dict[str, Any]] = []
    checks: dict[str, Any] = {"stage": norm_stage}

    cands = tuple(
        _get_nested(rules, "document_candidates", [])
        or (
            "outputs/drafts/grant-proposal.md",
            "outputs/grant-proposal.md",
            "outputs/drafts/proposal.md",
        )
    )
    doc_path = _locate_document(ws, ("grant_proposal", "proposal"), cands)

    if doc_path is None:
        # Still validate workspace budget config even before the Markdown draft is written
        checks["budget"] = _check_grant_budget(
            None, rules, cfg.pack_config, errors, locale=cfg.locale
        )
        msg = "Grant proposal document (outputs/drafts/grant-proposal.md) not found"
        if norm_stage in {"budget-timeline", "review", "submission-ready"} or strict:
            errors.append(msg)
        else:
            warnings.append(msg)
        checks["document_found"] = False
        return _finalize_result(errors, warnings, checks, strict=strict)

    md_text = read_text_utf8(doc_path)
    secs = parse_markdown_sections(md_text, max_level=3)
    checks["document_found"] = True
    checks["file"] = str(doc_path)

    # 1. Required sections (stage-aware)
    _check_required_sections(
        secs,
        rules.get("required_sections", []),
        md_text=md_text,
        stage=norm_stage,
        errors=errors,
        results=results,
    )

    # 2. Work packages & budget validation (when applicable to stage)
    if norm_stage in {None, "budget-timeline", "review", "submission-ready"}:
        checks["work_plan"] = _check_grant_work_plan(
            secs, rules, cfg.pack_config, errors, warnings, locale=cfg.locale
        )
        checks["budget"] = _check_grant_budget(
            secs, rules, cfg.pack_config, errors, locale=cfg.locale
        )
    else:
        checks["budget"] = _check_grant_budget(
            None, rules, cfg.pack_config, errors, locale=cfg.locale
        )

    # 3. Citations, placeholders, relative links
    if norm_stage not in {"concept"}:
        checks["citations"] = _check_citations_and_references(
            secs, rules, ws, citation_mode="author-year", errors=errors, warnings=warnings
        )
    checks["placeholders"] = _check_placeholders(md_text, rules, errors)
    checks["relative_links"] = _check_relative_links(md_text, errors)
    checks["sections"] = results
    return _finalize_result(errors, warnings, checks, strict=strict)


__all__ = [
    "_check_grant_budget",
    "_check_grant_work_plan",
    "validate_grant_proposal",
]
