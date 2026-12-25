"""One-way derived Excel literature matrix export from ``catalog.json`` + ``evidence.jsonl``."""

from __future__ import annotations

import os
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from research_intel.core.io_utils import atomic_replace
from research_intel.core.security import PathEscapeError, is_windows_reserved_name
from research_intel.core.workspace import Workspace
from research_intel.export.bib_csl import extract_year, sort_key
from research_intel.knowledge.store import load_claims, load_evidence
from research_intel.schemas.catalog import SourceCatalog, SourceRecord
from research_intel.schemas.claims import ClaimRecord
from research_intel.schemas.common import EvidenceTier, utc_now_iso
from research_intel.schemas.evidence import EvidenceUnit

_HEADER_FILL = PatternFill("solid", fgColor="1F4E79")
_HEADER_FONT = Font(bold=True, color="FFFFFF", name="Arial", size=10)
_BODY_FONT = Font(name="Arial", size=9)
_META_KEY_FONT = Font(bold=True, name="Arial", size=10)
_WARN_FILL = PatternFill("solid", fgColor="FFF2CC")
_BLOCKED_FILL = PatternFill("solid", fgColor="F8CBAD")
_HEADER_ALIGNMENT = Alignment(wrap_text=True, vertical="center")
_BODY_ALIGNMENT = Alignment(wrap_text=True, vertical="top")

MAX_EXCEL_CELL_CHARS: int = 32_767
_MATRIX_JOIN_CAP: int = 32_000
_CELL_TRUNCATION_SUFFIX: str = "\n[TRUNCATED — exceeds Excel 32,767-char cell limit]"
_MATRIX_TRUNCATION_SUFFIX: str = "\n[TRUNCATED — see Evidence Units sheet]"

_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r", "\x0b", "\x0c")
_FORMULA_TRIGGER_CHARS: tuple[str, ...] = ("=", "+", "-", "@")


def _safe_excel_cell(value: Any) -> Any:
    """Neutralize CWE-1236 formula injection and enforce Excel's 32,767-char OOXML cell cap."""
    if not isinstance(value, str) or not value:
        return value
    out = value
    if out[0] in _FORMULA_PREFIXES or out.lstrip().startswith(_FORMULA_TRIGGER_CHARS):
        out = "'" + out
    if len(out) > MAX_EXCEL_CELL_CHARS:
        keep = max(0, MAX_EXCEL_CELL_CHARS - len(_CELL_TRUNCATION_SUFFIX))
        out = out[:keep] + _CELL_TRUNCATION_SUFFIX
    return out


def _validate_target_filename(target: Path) -> None:
    raw_str = str(target)
    if "\x00" in raw_str:
        raise PathEscapeError("Output path contains null byte")
    name = target.name
    if ":" in name:
        raise PathEscapeError("Output filename contains forbidden NTFS stream character ':'")
    if name != name.rstrip(". \t\r\n"):
        raise PathEscapeError("Output filename ends with forbidden trailing dot or whitespace")
    if is_windows_reserved_name(name):
        raise PathEscapeError("Output filename uses forbidden Windows reserved device name")


def _write_safe_row(ws: Any, row_idx: int, values: list[Any]) -> None:
    for col_idx, raw_val in enumerate(values, start=1):
        safe_val = _safe_excel_cell(raw_val)
        cell = ws.cell(row=row_idx, column=col_idx, value=safe_val)
        if isinstance(safe_val, str):
            cell.data_type = "s"


_MATRIX_COLUMNS: list[tuple[str, int]] = [
    ("Source ID", 18),
    ("Citekey", 16),
    ("Authors", 26),
    ("Year", 8),
    ("Title", 42),
    ("Venue", 28),
    ("DOI", 28),
    ("Evidence Tier", 20),
    ("Verification Status", 18),
    ("Retraction Status", 16),
    ("Evidence Units", 14),
    ("Verified Anchors", 15),
    ("Methods / Sample", 38),
    ("Key Findings / Quotes", 48),
    ("Limitations", 38),
    ("Linked Claims", 22),
]

_EVIDENCE_COLUMNS: list[tuple[str, int]] = [
    ("Evidence ID", 20),
    ("Source ID", 18),
    ("Evidence Tier", 20),
    ("Kind", 18),
    ("Verbatim Quote", 55),
    ("Page", 8),
    ("Char Span", 14),
    ("XPath", 28),
    ("Anchor Status", 18),
    ("Anchor Verified", 14),
    ("Data Origin", 20),
    ("Created At", 22),
]


def _authors_label(rec: SourceRecord) -> str:
    if not rec.csl.author:
        return rec.citekey
    parts: list[str] = []
    for author in rec.csl.author:
        if author.literal:
            parts.append(author.literal)
        elif author.family and author.given:
            parts.append(f"{author.family}, {author.given}")
        elif author.family or author.given:
            parts.append(author.family or author.given or "")
    return "; ".join(p for p in parts if p)


def _join_quotes(units: list[EvidenceUnit], kinds: set[str], fallback: str = "") -> str:
    selected = [
        u.verbatim_quote.strip()
        for u in units
        if u.kind in kinds and u.verbatim_quote.strip()
    ]
    if selected:
        joined = "\n---\n".join(selected)
        if len(joined) > _MATRIX_JOIN_CAP:
            keep = max(0, _MATRIX_JOIN_CAP - len(_MATRIX_TRUNCATION_SUFFIX))
            return joined[:keep] + _MATRIX_TRUNCATION_SUFFIX
        return joined
    return fallback


def _style_header(ws: Any, columns: list[tuple[str, int]]) -> None:
    ws.append([name for name, _ in columns])
    for col_idx, (_, width) in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = _HEADER_ALIGNMENT
        ws.column_dimensions[cell.column_letter].width = width
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = f"A1:{ws.cell(row=1, column=len(columns)).column_letter}1"


def export_matrix_xlsx(
    out_path: Path | str,
    *,
    catalog: SourceCatalog,
    evidence: list[EvidenceUnit],
    claims: list[ClaimRecord] | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Generate a one-way derived Excel literature matrix workbook (non-canonical view)."""
    target = Path(out_path)
    _validate_target_filename(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    claims_list = list(claims or [])

    ev_by_source: dict[str, list[EvidenceUnit]] = defaultdict(list)
    for unit in evidence:
        ev_by_source[unit.source_id].append(unit)

    ev_id_to_source: dict[str, str] = {u.evidence_id: u.source_id for u in evidence}
    claims_by_source: dict[str, set[str]] = defaultdict(set)
    for clm in claims_list:
        for link in clm.evidence_links:
            sid = ev_id_to_source.get(link.evidence_id)
            if sid:
                claims_by_source[sid].add(clm.claim_id)

    wb = Workbook()

    # Sheet 1: Literature Matrix (per source)
    ws_matrix = wb.active
    ws_matrix.title = "Literature Matrix"
    _style_header(ws_matrix, _MATRIX_COLUMNS)

    sorted_sources = sorted(catalog.sources, key=sort_key)
    for row_idx, rec in enumerate(sorted_sources, start=2):
        units = ev_by_source.get(rec.source_id, [])
        verified_anchors = sum(1 for u in units if u.anchor_verified)

        if rec.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY:
            tier_notice = "[ABSTRACT ONLY - FULL TEXT NOT READ]"
        elif rec.evidence_tier == EvidenceTier.L3_METADATA_CITED:
            tier_notice = "[METADATA ONLY - FULL TEXT NOT READ]"
        elif rec.evidence_tier in {EvidenceTier.RETRACTED_BLOCKED, EvidenceTier.UNVERIFIED_BLOCKED}:
            tier_notice = f"[{rec.evidence_tier.value}]"
        else:
            tier_notice = ""

        methods = _join_quotes(units, {"method_detail", "sample_info"}, fallback=tier_notice)
        findings = _join_quotes(
            units,
            {"finding", "quote", "metric", "table_cell", "abstract_summary"},
            fallback=tier_notice,
        )
        limitations = _join_quotes(
            units, {"limitation", "conflict_of_interest"}, fallback=tier_notice
        )
        linked_claims = ", ".join(sorted(claims_by_source.get(rec.source_id, set())))

        row_values = [
            rec.source_id,
            rec.citekey,
            _authors_label(rec),
            extract_year(rec),
            rec.csl.title,
            rec.csl.container_title or "",
            rec.identifiers.doi or rec.csl.DOI or "",
            rec.evidence_tier.value,
            rec.verification.status.value,
            rec.verification.retraction_status,
            len(units),
            verified_anchors,
            methods,
            findings,
            limitations,
            linked_claims,
        ]
        _write_safe_row(ws_matrix, row_idx, row_values)

        row_fill = None
        if rec.evidence_tier in {EvidenceTier.RETRACTED_BLOCKED, EvidenceTier.UNVERIFIED_BLOCKED}:
            row_fill = _BLOCKED_FILL
        elif rec.evidence_tier in {EvidenceTier.L2_ABSTRACT_ONLY, EvidenceTier.L3_METADATA_CITED}:
            row_fill = _WARN_FILL

        for col_idx in range(1, len(_MATRIX_COLUMNS) + 1):
            cell = ws_matrix.cell(row=row_idx, column=col_idx)
            cell.font = _BODY_FONT
            cell.alignment = _BODY_ALIGNMENT
            if row_fill is not None and col_idx in {8, 9, 10}:
                cell.fill = row_fill

    # Sheet 2: Evidence Units (granular audit trail)
    ws_ev = wb.create_sheet("Evidence Units")
    _style_header(ws_ev, _EVIDENCE_COLUMNS)
    for row_idx, unit in enumerate(evidence, start=2):
        span_str = (
            f"{unit.anchor.char_start}:{unit.anchor.char_end}" if unit.anchor.charspan else ""
        )
        _write_safe_row(
            ws_ev,
            row_idx,
            [
                unit.evidence_id,
                unit.source_id,
                unit.evidence_tier.value,
                unit.kind,
                unit.verbatim_quote,
                unit.anchor.page_no if unit.anchor.page_no is not None else "",
                span_str,
                unit.anchor.xpath or "",
                unit.anchor.anchor_status,
                bool(unit.anchor_verified),
                unit.data_origin,
                unit.created_at,
            ],
        )
        for col_idx in range(1, len(_EVIDENCE_COLUMNS) + 1):
            cell = ws_ev.cell(row=row_idx, column=col_idx)
            cell.font = _BODY_FONT
            cell.alignment = _BODY_ALIGNMENT

    # Sheet 3: Metadata / One-way notice
    ws_meta = wb.create_sheet("Metadata")
    meta_rows = [
        (
            "Notice",
            "ONE-WAY DERIVED EXPORT — Canonical stores are sources/catalog.json and "
            "knowledge/evidence.jsonl.",
        ),
        (
            "Warning",
            "Do NOT edit this spreadsheet as a canonical database; re-run "
            "`ri export table --format xlsx`.",
        ),
        ("Workspace ID", workspace_id or ""),
        ("Generated At (UTC)", utc_now_iso()),
        ("Sources Exported", len(sorted_sources)),
        ("Evidence Units Exported", len(evidence)),
        ("Claims Linked", len(claims_list)),
    ]
    for r_i, (k, v) in enumerate(meta_rows, start=1):
        safe_k = _safe_excel_cell(k)
        safe_v = _safe_excel_cell(v)
        c1 = ws_meta.cell(row=r_i, column=1, value=safe_k)
        c2 = ws_meta.cell(row=r_i, column=2, value=safe_v)
        if isinstance(safe_k, str):
            c1.data_type = "s"
        if isinstance(safe_v, str):
            c2.data_type = "s"
        c1.font = _META_KEY_FONT
        c2.font = _BODY_FONT
    ws_meta.column_dimensions["A"].width = 24
    ws_meta.column_dimensions["B"].width = 92

    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".xlsx", dir=str(target.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        wb.save(str(tmp_path))
        atomic_replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    finally:
        wb.close()

    return {
        "output_path": str(target.resolve()),
        "sources_count": len(sorted_sources),
        "evidence_count": len(evidence),
        "claims_count": len(claims_list),
        "sheets": ["Literature Matrix", "Evidence Units", "Metadata"],
        "one_way_derived": True,
    }


def export_workspace_matrix_xlsx(
    ws: Workspace, out_path: Path | str | None = None
) -> dict[str, Any]:
    """Export a workspace's catalog + evidence + claims to a one-way Excel matrix."""
    target = Path(out_path) if out_path is not None else (ws.outputs_dir / "literature-matrix.xlsx")
    config = ws.load_config()
    return export_matrix_xlsx(
        target,
        catalog=ws.load_catalog(),
        evidence=load_evidence(ws),
        claims=load_claims(ws),
        workspace_id=config.workspace_id,
    )
