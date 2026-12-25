"""Deterministic PRISMA 2020 dual-branch flow diagram export (HTML-free Mermaid + pure SVG).

Counts are aggregated deterministically from ``sources/search_log.jsonl`` (identification),
``sources/screening.jsonl`` (dual-screener ledger) and ``sources/catalog.json``:

- ``database_register`` branch: saved database/register searches and local database exports.
- ``other_methods`` branch: citation searching (snowballing) plus any catalog source with no
  search-log attribution (manual additions).

Fail-closed invariants (per branch)::

    records_identified - duplicates_removed - other_removed_before_screening
        - records_awaiting_screening == records_screened
    records_screened - records_excluded_title_abstract == reports_sought
    reports_sought - reports_not_retrieved - reports_awaiting_assessment == reports_assessed
    reports_assessed - reports_excluded_fulltext == reports_included
    sum(exclusion_reasons) == reports_excluded_fulltext

plus ``studies_included <= reports_of_included_studies == sum(branch reports_included)`` and
zero pending full-text conflicts. Any NaN/Inf, negative, non-integer or mismatching count
fails closed and nothing is rendered.

Outputs use zero third-party dependencies: Mermaid ``flowchart TD`` with zero HTML tags, and a
standalone SVG composed with :func:`html.escape` (Okabe-Ito colorblind-safe palette, embedded
``<desc>`` carrying the counts SHA-256) verified well-formed via ``xml.etree.ElementTree``.
"""

from __future__ import annotations

import html
import json
import math
import re
import textwrap
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Mapping
from typing import Any

from research_intel.core.io_utils import sha256_bytes
from research_intel.schemas.common import SCHEMA_VERSION, utc_now_iso

BRANCHES: tuple[str, str] = ("database_register", "other_methods")

BRANCH_INT_FIELDS: tuple[str, ...] = (
    "records_identified",
    "duplicates_removed",
    "other_removed_before_screening",
    "records_awaiting_screening",
    "records_screened",
    "records_excluded_title_abstract",
    "reports_sought",
    "reports_not_retrieved",
    "reports_awaiting_assessment",
    "reports_assessed",
    "reports_excluded_fulltext",
    "reports_included",
)

#: Okabe & Ito (2008) colorblind-safe palette.
OKABE_ITO: dict[str, str] = {
    "black": "#000000",
    "orange": "#E69F00",
    "sky_blue": "#56B4E9",
    "bluish_green": "#009E73",
    "yellow": "#F0E442",
    "blue": "#0072B2",
    "vermillion": "#D55E00",
    "reddish_purple": "#CC79A7",
}

VALID_FORMATS: tuple[str, ...] = ("mermaid", "svg", "both", "json")
VALID_LOCALES: tuple[str, ...] = ("auto", "tr", "en")

_BLOCKED_LIFECYCLES = frozenset({"blocked_retracted", "blocked_unverified"})
_BLOCKED_TIERS = frozenset({"RETRACTED_BLOCKED", "UNVERIFIED_BLOCKED"})
_XML_INVALID_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_MERMAID_UNSAFE_RE = re.compile(r"[^A-Za-z0-9ÇĞİÖŞÜçğıöşüÂÎÛâîû _.,:()=/+\-]")
_STUDY_TAG_PREFIX = "study:"


class PrismaFlowError(ValueError):
    """Raised when PRISMA counts cannot be aggregated from the workspace."""


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def _empty_branch() -> dict[str, Any]:
    branch: dict[str, Any] = dict.fromkeys(BRANCH_INT_FIELDS, 0)
    branch["exclusion_reasons"] = {}
    branch["per_provider_identified"] = {}
    return branch


def compute_prisma_counts(ws: Any, *, auto_advance_uncertain: bool | None = None) -> dict[str, Any]:
    """Aggregate dual-branch PRISMA 2020 counts from the workspace ledgers."""
    from research_intel.audit.screening import (
        STATUS_CONFLICT_PENDING,
        _auto_advance_enabled,
        load_screening_records,
        load_search_log,
        screening_states,
    )

    try:
        entries = load_search_log(ws)
        records = load_screening_records(ws)
        catalog = ws.load_catalog()
    except ValueError as exc:
        raise PrismaFlowError(f"Cannot aggregate PRISMA counts: {exc}") from exc

    auto_adv = _auto_advance_enabled(ws, auto_advance_uncertain)
    states = screening_states(records)
    catalog_ids = {rec.source_id for rec in catalog.sources}

    branches = {name: _empty_branch() for name in BRANCHES}
    truncated_by_branch: Counter[str] = Counter()
    branch_of: dict[str, str] = {}
    for entry in entries:
        if not entry.saved:
            continue
        b = branches[entry.branch]
        b["records_identified"] += entry.raw_count
        trunc = getattr(entry, "limit_truncated_count", 0) or 0
        if isinstance(trunc, int) and not isinstance(trunc, bool) and trunc > 0:
            truncated_by_branch[entry.branch] += trunc
        for prov, n in sorted(entry.per_provider_counts.items()):
            b["per_provider_identified"][prov] = b["per_provider_identified"].get(prov, 0) + n
        for sid in entry.source_ids:
            if sid not in catalog_ids:
                continue
            if entry.branch == "database_register" or sid not in branch_of:
                branch_of[sid] = entry.branch

    for sid in sorted(catalog_ids):
        if sid not in branch_of:
            # Manually added / unattributed sources count as identified via other methods.
            branch_of[sid] = "other_methods"
            branches["other_methods"]["records_identified"] += 1
            prov_map = branches["other_methods"]["per_provider_identified"]
            prov_map["manual_or_unlogged"] = prov_map.get("manual_or_unlogged", 0) + 1

    lifecycle = {rec.source_id: rec.lifecycle_status for rec in catalog.sources}
    evidence_tiers = {rec.source_id: rec.evidence_tier.value for rec in catalog.sources}

    def _is_blocked(sid: str, *, pre_screening: bool = False) -> bool:
        lc = lifecycle.get(sid)
        tier = evidence_tiers.get(sid)
        if lc in _BLOCKED_LIFECYCLES or tier == "RETRACTED_BLOCKED":
            return True
        if tier in _BLOCKED_TIERS:
            return not (pre_screening and lc == "candidate")
        return False

    study_key: dict[str, str] = {}
    for rec in catalog.sources:
        key = rec.source_id
        for tag in rec.tags:
            if tag.startswith(_STUDY_TAG_PREFIX) and len(tag) > len(_STUDY_TAG_PREFIX):
                key = tag
                break
        study_key[rec.source_id] = key

    unique: Counter[str] = Counter(branch_of.values())
    included_studies: set[str] = set()
    blocked_ft_included: list[str] = []
    conflicts = {"title_abstract": 0, "full_text": 0}
    for (stage, sid), st in states.items():
        if st.status != STATUS_CONFLICT_PENDING:
            continue
        if _is_blocked(sid, pre_screening=(stage == "title_abstract")):
            continue
        if stage == "title_abstract" and auto_adv:
            ft_st = states.get(("full_text", sid))
            if ft_st is not None and ft_st.final_decision is not None:
                # Auto-advanced to full-text and finalized there; TA conflict is superseded.
                continue
        conflicts[stage] += 1

    for sid, bname in sorted(branch_of.items()):
        b = branches[bname]
        ta = states.get(("title_abstract", sid))
        ta_final = ta.final_decision if ta is not None else None
        advanced = bool(ta is not None and auto_adv and ta.status == STATUS_CONFLICT_PENDING)
        if ta_final is None and not advanced:
            if _is_blocked(sid, pre_screening=True):
                b["other_removed_before_screening"] += 1
            else:
                b["records_awaiting_screening"] += 1
            continue
        b["records_screened"] += 1
        if ta_final == "exclude":
            b["records_excluded_title_abstract"] += 1
            continue
        b["reports_sought"] += 1
        ft = states.get(("full_text", sid))
        ft_final = ft.final_decision if ft is not None else None
        if _is_blocked(sid, pre_screening=False):
            if ft_final == "exclude":
                reason = (ft.final_reason if ft is not None else None) or "retracted_or_corrupted"
                if reason == "full_text_not_retrieved":
                    b["reports_not_retrieved"] += 1
                    continue
                b["reports_assessed"] += 1
                b["reports_excluded_fulltext"] += 1
                b["exclusion_reasons"][reason] = b["exclusion_reasons"].get(reason, 0) + 1
                continue
            # Never admit retracted/unverified sources into reports_included or awaiting FT.
            b["reports_assessed"] += 1
            b["reports_excluded_fulltext"] += 1
            b["exclusion_reasons"]["retracted_or_corrupted"] = (
                b["exclusion_reasons"].get("retracted_or_corrupted", 0) + 1
            )
            if ft_final == "include":
                blocked_ft_included.append(sid)
            continue
        if ft_final is None:
            b["reports_awaiting_assessment"] += 1
            continue
        if ft_final == "exclude":
            reason = (ft.final_reason if ft is not None else None) or "other_specified"
            if reason == "full_text_not_retrieved":
                b["reports_not_retrieved"] += 1
                continue
            b["reports_assessed"] += 1
            b["reports_excluded_fulltext"] += 1
            b["exclusion_reasons"][reason] = b["exclusion_reasons"].get(reason, 0) + 1
            continue
        b["reports_assessed"] += 1
        b["reports_included"] += 1
        included_studies.add(study_key.get(sid, sid))

    for bname, b in branches.items():
        # Unique sources can exceed raw identified counts only for corrupted logs; surface it.
        if b["records_identified"] < unique.get(bname, 0):
            b["records_identified"] = unique.get(bname, 0)
        pre_catalog_removed = max(0, b["records_identified"] - unique.get(bname, 0))
        limit_truncated = min(truncated_by_branch.get(bname, 0), pre_catalog_removed)
        if limit_truncated > 0:
            b["other_removed_before_screening"] += limit_truncated
        b["duplicates_removed"] = max(0, pre_catalog_removed - limit_truncated)
        b["exclusion_reasons"] = dict(sorted(b["exclusion_reasons"].items()))
        b["per_provider_identified"] = dict(sorted(b["per_provider_identified"].items()))

    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "database_register": branches["database_register"],
        "other_methods": branches["other_methods"],
        "studies_included": len(included_studies),
        "reports_of_included_studies": sum(branches[b]["reports_included"] for b in BRANCHES),
        "conflicts_pending": conflicts,
        "auto_advance_uncertain": auto_adv,
    }
    if blocked_ft_included:
        out["blocked_included_source_ids"] = sorted(blocked_ft_included)
    return out


# ---------------------------------------------------------------------------
# Validation (fail-closed)
# ---------------------------------------------------------------------------


def _as_count(value: Any, label: str, errors: list[str]) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.append(f"PRISMA count {label} must be a non-negative integer, got {value!r}.")
        return None
    if isinstance(value, float) and (not math.isfinite(value) or value != int(value)):
        errors.append(f"PRISMA count {label} must be a finite integer, got {value!r}.")
        return None
    ival = int(value)
    if ival < 0:
        errors.append(f"PRISMA count {label} cannot be negative ({ival}).")
        return None
    return ival


def validate_prisma_flow_counts(
    counts: Any,
    *,
    strict: bool = False,
) -> tuple[list[str], list[str]]:
    """Return ``(errors, warnings)`` for dual-branch counts; never raises on bad input."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(counts, Mapping):
        return ["PRISMA counts must be a JSON object."], warnings

    total_reports = 0
    for bname in BRANCHES:
        raw = counts.get(bname)
        if not isinstance(raw, Mapping):
            errors.append(f"PRISMA branch {bname!r} is missing or not an object.")
            continue
        vals: dict[str, int] = {}
        for fname in BRANCH_INT_FIELDS:
            parsed = _as_count(raw.get(fname, 0), f"{bname}.{fname}", errors)
            if parsed is not None:
                vals[fname] = parsed
        reasons = raw.get("exclusion_reasons", {})
        reason_sum: int | None = 0
        if not isinstance(reasons, Mapping):
            errors.append(f"PRISMA {bname}.exclusion_reasons must be an object.")
            reason_sum = None
        else:
            for rname, rcount in reasons.items():
                parsed = _as_count(rcount, f"{bname}.exclusion_reasons[{rname!r}]", errors)
                if parsed is None:
                    reason_sum = None
                elif reason_sum is not None:
                    reason_sum += parsed
        if len(vals) != len(BRANCH_INT_FIELDS):
            continue
        lhs = (
            vals["records_identified"]
            - vals["duplicates_removed"]
            - vals["other_removed_before_screening"]
            - vals["records_awaiting_screening"]
        )
        if lhs != vals["records_screened"]:
            errors.append(
                f"PRISMA {bname} identification mismatch: identified - duplicates - other - "
                f"awaiting = {lhs}, but records_screened = {vals['records_screened']}."
            )
        sought = vals["records_screened"] - vals["records_excluded_title_abstract"]
        if sought != vals["reports_sought"]:
            errors.append(
                f"PRISMA {bname} screening mismatch: screened - excluded = {sought}, "
                f"but reports_sought = {vals['reports_sought']}."
            )
        assessed = (
            vals["reports_sought"]
            - vals["reports_not_retrieved"]
            - vals["reports_awaiting_assessment"]
        )
        if assessed != vals["reports_assessed"]:
            errors.append(
                f"PRISMA {bname} retrieval mismatch: sought - not_retrieved - awaiting = "
                f"{assessed}, but reports_assessed = {vals['reports_assessed']}."
            )
        included = vals["reports_assessed"] - vals["reports_excluded_fulltext"]
        if included != vals["reports_included"]:
            errors.append(
                f"PRISMA {bname} eligibility mismatch: assessed - excluded = {included}, "
                f"but reports_included = {vals['reports_included']}."
            )
        if reason_sum is not None and reason_sum != vals["reports_excluded_fulltext"]:
            errors.append(
                f"PRISMA {bname} exclusion reasons sum ({reason_sum}) != "
                f"reports_excluded_fulltext ({vals['reports_excluded_fulltext']})."
            )
        if vals["records_awaiting_screening"]:
            warnings.append(
                f"PRISMA {bname}: {vals['records_awaiting_screening']} record(s) still await "
                "title/abstract screening."
            )
        if vals["reports_awaiting_assessment"]:
            warnings.append(
                f"PRISMA {bname}: {vals['reports_awaiting_assessment']} report(s) still await "
                "full-text assessment."
            )
        total_reports += vals["reports_included"]

    studies = _as_count(counts.get("studies_included", 0), "studies_included", errors)
    reports = _as_count(
        counts.get("reports_of_included_studies", 0), "reports_of_included_studies", errors
    )
    if studies is not None and reports is not None:
        if studies > reports:
            errors.append(
                f"PRISMA studies_included ({studies}) cannot exceed "
                f"reports_of_included_studies ({reports})."
            )
        if not errors and reports != total_reports:
            errors.append(
                f"PRISMA reports_of_included_studies ({reports}) != sum of branch "
                f"reports_included ({total_reports})."
            )

    conflicts = counts.get("conflicts_pending", {})
    if isinstance(conflicts, Mapping):
        ft = _as_count(conflicts.get("full_text", 0), "conflicts_pending.full_text", errors)
        ta = _as_count(
            conflicts.get("title_abstract", 0), "conflicts_pending.title_abstract", errors
        )
        if ft:
            errors.append(
                f"PRISMA flow blocked: {ft} unresolved full-text screening conflict(s) require a "
                "human tie-break ('ri screen resolve')."
            )
        if ta:
            warnings.append(f"PRISMA: {ta} unresolved title/abstract screening conflict(s).")
    else:
        errors.append("PRISMA conflicts_pending must be an object.")

    blocked_included = counts.get("blocked_included_source_ids")
    if isinstance(blocked_included, list) and blocked_included:
        ids_txt = ", ".join(str(x) for x in blocked_included)
        errors.append(
            f"PRISMA flow blocked: {len(blocked_included)} full-text included source(s) are "
            f"retracted or unverified in catalog ({ids_txt}). Reconcile screening ledger before "
            "exporting."
        )

    if strict and warnings:
        errors.extend(f"[strict] {w}" for w in warnings)
    return errors, warnings


def compute_counts_sha256(counts: Mapping[str, Any]) -> str:
    """Canonical SHA-256 of the counts object (sorted keys, compact separators)."""
    raw = json.dumps(counts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256_bytes(raw.encode("utf-8"))


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def _resolve_locale(locale: str, source: Any = None) -> str:
    loc = (locale or "auto").strip().lower()
    if loc not in VALID_LOCALES:
        raise ValueError(f"Unsupported PRISMA flow locale {locale!r}; expected {VALID_LOCALES}.")
    if loc in ("tr", "en"):
        return loc
    if source is not None and not isinstance(source, Mapping) and hasattr(source, "load_config"):
        try:
            cfg = source.load_config()
            if getattr(cfg, "locale", None) == "tr":
                return "tr"
        except Exception:  # noqa: BLE001
            pass
    return "en"


def _branch_titles(locale: str = "en") -> dict[str, str]:
    if locale == "tr":
        return {
            "database_register": (
                "Veri tabanları ve kayıt dizinleri yoluyla çalışmaların belirlenmesi"
            ),
            "other_methods": "Diğer yöntemlerle çalışmaların belirlenmesi",
        }
    return {
        "database_register": "Identification of studies via databases and registers",
        "other_methods": "Identification of studies via other methods",
    }


def _reason_label(code: str) -> str:
    return _MERMAID_UNSAFE_RE.sub("_", str(code))[:80] or "unspecified"


def _box_texts(counts: Mapping[str, Any], bname: str, *, locale: str = "en") -> dict[str, str]:
    b = counts[bname]
    is_db = bname == "database_register"
    reasons = b.get("exclusion_reasons") or {}
    if locale == "tr":
        source_txt = (
            "veri tabanları ve kayıt dizinlerinden"
            if is_db
            else "diğer yöntemlerle (atıf taraması vb.)"
        )
        removed = (
            "Tarama öncesi çıkarılan kayıtlar: "
            f"yinelenen kayıtlar (n = {b['duplicates_removed']}), "
            f"diğer nedenler (n = {b['other_removed_before_screening']})"
        )
        if b["records_awaiting_screening"]:
            removed += f", tarama bekleyen (n = {b['records_awaiting_screening']})"
        not_retrieved = f"Erişilemeyen raporlar (n = {b['reports_not_retrieved']})"
        if b["reports_awaiting_assessment"]:
            not_retrieved += f", değerlendirme bekleyen (n = {b['reports_awaiting_assessment']})"
        excluded = f"Dışlanan raporlar (n = {b['reports_excluded_fulltext']})"
        if reasons:
            excluded += ": " + ", ".join(
                f"{_reason_label(k)} (n = {int(v)})" for k, v in sorted(reasons.items())
            )
        return {
            "identified": f"Belirlenen kayıtlar ({source_txt}) (n = {b['records_identified']})",
            "removed": removed,
            "screened": f"Taranan kayıtlar (n = {b['records_screened']})",
            "excluded_ta": f"Dışlanan kayıtlar (n = {b['records_excluded_title_abstract']})",
            "sought": f"Tam metni aranan raporlar (n = {b['reports_sought']})",
            "not_retrieved": not_retrieved,
            "assessed": f"Uygunluk için değerlendirilen raporlar (n = {b['reports_assessed']})",
            "excluded_ft": excluded,
        }

    source_txt = "databases and registers" if is_db else "other methods (citation searching etc.)"
    removed = (
        f"Records removed before screening: duplicates (n = {b['duplicates_removed']}), "
        f"other reasons (n = {b['other_removed_before_screening']})"
    )
    if b["records_awaiting_screening"]:
        removed += f", awaiting screening (n = {b['records_awaiting_screening']})"
    not_retrieved = f"Reports not retrieved (n = {b['reports_not_retrieved']})"
    if b["reports_awaiting_assessment"]:
        not_retrieved += f", awaiting assessment (n = {b['reports_awaiting_assessment']})"
    excluded = f"Reports excluded (n = {b['reports_excluded_fulltext']})"
    if reasons:
        excluded += ": " + ", ".join(
            f"{_reason_label(k)} (n = {int(v)})" for k, v in sorted(reasons.items())
        )
    return {
        "identified": f"Records identified from {source_txt} (n = {b['records_identified']})",
        "removed": removed,
        "screened": f"Records screened (n = {b['records_screened']})",
        "excluded_ta": f"Records excluded (n = {b['records_excluded_title_abstract']})",
        "sought": f"Reports sought for retrieval (n = {b['reports_sought']})",
        "not_retrieved": not_retrieved,
        "assessed": f"Reports assessed for eligibility (n = {b['reports_assessed']})",
        "excluded_ft": excluded,
    }


def _included_text(counts: Mapping[str, Any], *, locale: str = "en") -> str:
    if locale == "tr":
        studies_n = int(counts["studies_included"])
        reports_n = int(counts["reports_of_included_studies"])
        return (
            f"Derlemeye dahil edilen çalışmalar (n = {studies_n}), "
            f"dahil edilen çalışmaların raporları (n = {reports_n})"
        )
    return (
        f"Studies included in review (n = {int(counts['studies_included'])}), "
        f"reports of included studies (n = {int(counts['reports_of_included_studies'])})"
    )


def _mermaid_label(text: str) -> str:
    return _MERMAID_UNSAFE_RE.sub(" ", text.replace('"', "'")).strip()


def render_mermaid(
    counts: Mapping[str, Any],
    *,
    counts_sha256: str | None = None,
    locale: str = "en",
) -> str:
    """Render HTML-free Mermaid ``flowchart TD`` (zero ``<`` characters, quoted labels)."""
    loc = _resolve_locale(locale)
    digest = counts_sha256 or compute_counts_sha256(counts)
    lines = [
        "flowchart TD",
        f"  %% PRISMA 2020 flow diagram, counts_sha256 {digest}",
    ]
    titles = _branch_titles(loc)
    for bname, prefix in (("database_register", "db"), ("other_methods", "om")):
        t = _box_texts(counts, bname, locale=loc)
        lines.append(f'  subgraph {prefix}_branch["{_mermaid_label(titles[bname])}"]')
        lines.append("    direction TB")
        for key in (
            "identified",
            "removed",
            "screened",
            "excluded_ta",
            "sought",
            "not_retrieved",
            "assessed",
            "excluded_ft",
        ):
            lines.append(f'    {prefix}_{key}["{_mermaid_label(t[key])}"]')
        lines.append("  end")
    lines.append(f'  included["{_mermaid_label(_included_text(counts, locale=loc))}"]')
    for prefix in ("db", "om"):
        lines.extend(
            [
                f"  {prefix}_identified --> {prefix}_removed",
                f"  {prefix}_identified --> {prefix}_screened",
                f"  {prefix}_screened --> {prefix}_excluded_ta",
                f"  {prefix}_screened --> {prefix}_sought",
                f"  {prefix}_sought --> {prefix}_not_retrieved",
                f"  {prefix}_sought --> {prefix}_assessed",
                f"  {prefix}_assessed --> {prefix}_excluded_ft",
                f"  {prefix}_assessed --> included",
            ]
        )
    lines.extend(
        [
            f"  classDef main fill:#FFFFFF,stroke:{OKABE_ITO['blue']},stroke-width:2px,"
            f"color:{OKABE_ITO['black']}",
            f"  classDef excluded fill:#FFFFFF,stroke:{OKABE_ITO['vermillion']},stroke-width:2px,"
            f"color:{OKABE_ITO['black']}",
            f"  classDef included fill:#FFFFFF,stroke:{OKABE_ITO['bluish_green']},"
            f"stroke-width:3px,color:{OKABE_ITO['black']}",
            "  class db_identified,db_screened,db_sought,db_assessed,"
            "om_identified,om_screened,om_sought,om_assessed main",
            "  class db_removed,db_excluded_ta,db_not_retrieved,db_excluded_ft,"
            "om_removed,om_excluded_ta,om_not_retrieved,om_excluded_ft excluded",
            "  class included included",
        ]
    )
    return "\n".join(lines) + "\n"


def _xml_text(text: Any) -> str:
    return html.escape(_XML_INVALID_RE.sub("", str(text)), quote=True)


_BOX_W = 290
_LINE_H = 15
_WRAP = 42
_COLS = {"db_main": 20, "db_side": 330, "om_main": 700, "om_side": 1010}
_SVG_W = 1320


def _wrap(text: str) -> list[str]:
    return textwrap.wrap(text, width=_WRAP, break_long_words=True) or [""]


def _svg_box(x: int, y: int, h: int, lines: list[str], stroke: str, sw: int = 2) -> list[str]:
    out = [
        f'<rect x="{x}" y="{y}" width="{_BOX_W}" height="{h}" rx="6" ry="6" '
        f'fill="#FFFFFF" stroke="{stroke}" stroke-width="{sw}"/>'
    ]
    ty = y + 8 + _LINE_H - 3
    for line in lines:
        out.append(
            f'<text x="{x + _BOX_W // 2}" y="{ty}" text-anchor="middle">{_xml_text(line)}</text>'
        )
        ty += _LINE_H
    return out


def render_svg(
    counts: Mapping[str, Any],
    *,
    counts_sha256: str | None = None,
    generated_at: str | None = None,
    locale: str = "en",
) -> str:
    """Render a standalone well-formed PRISMA 2020 SVG (stdlib only, Okabe-Ito palette)."""
    loc = _resolve_locale(locale)
    digest = counts_sha256 or compute_counts_sha256(counts)
    stamp = generated_at or utc_now_iso()
    texts = {b: _box_texts(counts, b, locale=loc) for b in BRANCHES}
    titles = _branch_titles(loc)
    rows = [
        ("identified", "removed"),
        ("screened", "excluded_ta"),
        ("sought", "not_retrieved"),
        ("assessed", "excluded_ft"),
    ]
    body: list[str] = []
    y = 80
    row_boxes: list[dict[str, tuple[int, int]]] = []
    for main_key, side_key in rows:
        wrapped = {
            (b, k): _wrap(texts[b][k]) for b in BRANCHES for k in (main_key, side_key)
        }
        h = 16 + _LINE_H * max(len(v) for v in wrapped.values())
        boxes: dict[str, tuple[int, int]] = {}
        for b, prefix in (("database_register", "db"), ("other_methods", "om")):
            mx, sx = _COLS[f"{prefix}_main"], _COLS[f"{prefix}_side"]
            body.extend(_svg_box(mx, y, h, wrapped[(b, main_key)], OKABE_ITO["blue"]))
            body.extend(_svg_box(sx, y, h, wrapped[(b, side_key)], OKABE_ITO["vermillion"]))
            mid = y + h // 2
            body.append(
                f'<line x1="{mx + _BOX_W}" y1="{mid}" x2="{sx - 4}" y2="{mid}" '
                f'stroke="{OKABE_ITO["black"]}" stroke-width="1.5" marker-end="url(#arrow)"/>'
            )
            boxes[prefix] = (y, h)
        row_boxes.append(boxes)
        y += h + 34

    for idx in range(len(row_boxes) - 1):
        for prefix in ("db", "om"):
            top, h = row_boxes[idx][prefix]
            nxt, _ = row_boxes[idx + 1][prefix]
            cx = _COLS[f"{prefix}_main"] + _BOX_W // 2
            body.append(
                f'<line x1="{cx}" y1="{top + h}" x2="{cx}" y2="{nxt - 4}" '
                f'stroke="{OKABE_ITO["black"]}" stroke-width="1.5" marker-end="url(#arrow)"/>'
            )

    inc_lines = textwrap.wrap(_included_text(counts, locale=loc), width=_WRAP * 2) or [""]
    inc_h = 16 + _LINE_H * len(inc_lines)
    inc_x, inc_w = 355, 610
    inc_mid = y + inc_h // 2
    body.append(
        f'<rect x="{inc_x}" y="{y}" width="{inc_w}" height="{inc_h}" rx="6" ry="6" '
        f'fill="#FFFFFF" stroke="{OKABE_ITO["bluish_green"]}" stroke-width="3"/>'
    )
    ty = y + 8 + _LINE_H - 3
    for line in inc_lines:
        body.append(
            f'<text x="{inc_x + inc_w // 2}" y="{ty}" text-anchor="middle">{_xml_text(line)}</text>'
        )
        ty += _LINE_H
    for prefix, end_x in (("db", inc_x - 4), ("om", inc_x + inc_w + 4)):
        top, h = row_boxes[-1][prefix]
        cx = _COLS[f"{prefix}_main"] + _BOX_W // 2
        body.append(
            f'<polyline points="{cx},{top + h} {cx},{inc_mid} {end_x},{inc_mid}" fill="none" '
            f'stroke="{OKABE_ITO["black"]}" stroke-width="1.5" marker-end="url(#arrow)"/>'
        )
    height = y + inc_h + 30

    svg_title = "PRISMA 2020 akış diyagramı" if loc == "tr" else "PRISMA 2020 flow diagram"
    desc_payload = json.dumps(counts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    header = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" version="1.1" width="{_SVG_W}" '
        f'height="{height}" viewBox="0 0 {_SVG_W} {height}" role="img" '
        'aria-labelledby="prisma-title prisma-desc" font-family="Arial, Helvetica, sans-serif" '
        'font-size="12">',
        f'<title id="prisma-title">{_xml_text(svg_title)}</title>',
        f'<desc id="prisma-desc">PRISMA 2020 dual-branch flow diagram generated by research-intel. '
        f"counts_sha256={_xml_text(digest)}; generated_at={_xml_text(stamp)}; "
        f"counts={_xml_text(desc_payload)}</desc>",
        "<defs>",
        '<marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
        'markerHeight="7" orient="auto-start-reverse">',
        f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{OKABE_ITO["black"]}"/>',
        "</marker>",
        "</defs>",
        f'<rect x="0" y="0" width="{_SVG_W}" height="{height}" fill="#FFFFFF"/>',
        f'<rect x="20" y="20" width="600" height="40" rx="6" ry="6" '
        f'fill="{OKABE_ITO["sky_blue"]}"/>',
        '<text x="320" y="45" text-anchor="middle" font-weight="bold">'
        f"{_xml_text(titles['database_register'])}</text>",
        f'<rect x="700" y="20" width="600" height="40" rx="6" ry="6" '
        f'fill="{OKABE_ITO["orange"]}"/>',
        '<text x="1000" y="45" text-anchor="middle" font-weight="bold">'
        f"{_xml_text(titles['other_methods'])}</text>",
    ]
    svg = "\n".join([*header, *body, "</svg>"]) + "\n"
    # Self-check: strict XML well-formedness via stdlib ElementTree (raises ParseError).
    ET.fromstring(svg.encode("utf-8"))
    return svg


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def export_prisma_flow(
    source: Any,
    *,
    fmt: str = "both",
    locale: str = "auto",
    strict: bool = False,
    generated_at: str | None = None,
    auto_advance_uncertain: bool | None = None,
) -> dict[str, Any]:
    """Aggregate (or accept) dual-branch counts, validate fail-closed, and render outputs.

    ``source`` is either a :class:`~research_intel.core.workspace.Workspace` or a counts
    mapping shaped like :func:`compute_prisma_counts` output. Nothing is rendered when any
    validation error is present.
    """
    if fmt not in VALID_FORMATS:
        raise ValueError(f"Unsupported PRISMA flow format {fmt!r}; expected {VALID_FORMATS}.")
    resolved_locale = _resolve_locale(locale, source)
    if isinstance(source, Mapping):
        counts: Any = json.loads(json.dumps(source, default=str))
        if not isinstance(counts, dict):
            counts = {}
    else:
        counts = compute_prisma_counts(source, auto_advance_uncertain=auto_advance_uncertain)

    errors, warnings = validate_prisma_flow_counts(counts, strict=strict)
    stamp = generated_at or utc_now_iso()
    result: dict[str, Any] = {
        "ok": not errors,
        "format": fmt,
        "locale": resolved_locale,
        "counts": counts,
        "counts_sha256": None,
        "generated_at": stamp,
        "errors": errors,
        "warnings": warnings,
        "mermaid": None,
        "svg": None,
        "json": None,
    }
    if errors:
        return result
    digest = compute_counts_sha256(counts)
    result["counts_sha256"] = digest
    if fmt in ("mermaid", "both"):
        result["mermaid"] = render_mermaid(counts, counts_sha256=digest, locale=resolved_locale)
    if fmt in ("svg", "both"):
        result["svg"] = render_svg(
            counts,
            counts_sha256=digest,
            generated_at=stamp,
            locale=resolved_locale,
        )
    result["json"] = (
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "locale": resolved_locale,
                "counts": counts,
                "counts_sha256": digest,
                "generated_at": stamp,
                "warnings": warnings,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return result


__all__ = [
    "BRANCHES",
    "BRANCH_INT_FIELDS",
    "OKABE_ITO",
    "VALID_FORMATS",
    "VALID_LOCALES",
    "PrismaFlowError",
    "compute_counts_sha256",
    "compute_prisma_counts",
    "export_prisma_flow",
    "render_mermaid",
    "render_svg",
    "validate_prisma_flow_counts",
]
