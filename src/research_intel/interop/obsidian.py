"""Obsidian Markdown Vault exporter for canonical Research Intelligence workspaces.

Exports ``sources/catalog.json``, ``knowledge/evidence.jsonl``, ``knowledge/claims.jsonl``,
and ``knowledge/synthesis/`` into Obsidian-ready Markdown notes with:
- Structured YAML frontmatter (``citekey``, ``doi``, ``year``, ``evidence_tier``,
  ``retraction_status``, ``tags``).
- ``[[citekey]]``, ``[[evidence_id]]``, and ``[[claim_id]]`` wikilinks across sources,
  evidence units, claims, and synthesis notes.
- Visible Obsidian ``> [!quote]`` and ``> [!warning]`` callouts flagging
  ``L2_ABSTRACT_ONLY``, ``L3_METADATA_CITED``, ``UNVERIFIED_BLOCKED``,
  ``RETRACTED_BLOCKED``, and ``synthetic_demo`` data.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from research_intel.core.io_utils import read_text_utf8, write_text_utf8
from research_intel.core.provenance import record_event
from research_intel.core.security import (
    PathEscapeError,
    is_windows_reserved_name,
    redact_secrets,
    resolve_safe_path,
)
from research_intel.core.text import normalize_doi
from research_intel.core.workspace import Workspace
from research_intel.export.bib_csl import extract_year, sort_key
from research_intel.knowledge.store import load_claims, load_evidence
from research_intel.schemas.catalog import SourceRecord
from research_intel.schemas.claims import ClaimRecord, EntailmentStatus
from research_intel.schemas.common import CliMessage, EvidenceTier, utc_now_iso
from research_intel.schemas.evidence import EvidenceUnit

_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_ZOTERO_ITEM_KEY_RE = re.compile(r"^[A-Za-z0-9]{4,32}$")
_MAX_NOTE_STEM_LEN = 120
_PANDOC_CITEKEY_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_:-]{2,64})")
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")
_FRONTMATTER_RE = re.compile(r"^---\n.*?\n---\n", re.DOTALL)

# JSON Canvas 1.0 Okabe-Ito relation hex colors (zero dependencies).
_CANVAS_RELATION_COLORS: dict[str, str] = {
    "SUPPORTS": "#009E73",
    "CONTRADICTS": "#D55E00",
    "QUALIFIES": "#E69F00",
    "EXTENDS": "#0072B2",
}
_CANVAS_NODE_COLORS: dict[str, str] = {
    "evidence": "#009E73",
    "claim": "#0072B2",
    "gap": "#CC79A7",
}

_BLOCKING_ENTAILMENT: frozenset[EntailmentStatus] = frozenset(
    {
        EntailmentStatus.OVERREACH,
        EntailmentStatus.UNSUPPORTED_NEI,
        EntailmentStatus.CONTRADICTED,
    }
)


@dataclass
class ObsidianExportResult:
    """Structured result of ``export_obsidian_vault``."""

    out_dir: Path
    sources_exported: int = 0
    evidence_exported: int = 0
    claims_exported: int = 0
    synthesis_exported: int = 0
    flagged_warnings_count: int = 0
    files_written: list[str] = field(default_factory=list)
    warnings: list[CliMessage] = field(default_factory=list)
    provenance_event_id: str | None = None
    canvas_path: str | None = None
    base_path: str | None = None


def _safe_note_stem(raw: str, *, max_len: int = _MAX_NOTE_STEM_LEN) -> str:
    """Sanitize an identifier/citekey into a cross-platform (Windows NTFS-safe) filename stem."""
    cleaned = _UNSAFE_FILENAME_RE.sub("_", raw.strip()).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        return "note"
    if is_windows_reserved_name(cleaned):
        cleaned = f"note_{cleaned}"
    if len(cleaned) > max_len:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        cleaned = f"{cleaned[: max(1, max_len - 9)].rstrip(' ._-')}_{digest}"
    return cleaned


def _allocate_unique_stem(raw: str, seen_lower: set[str]) -> str:
    """Allocate a case-insensitively unique NTFS-safe filename stem."""
    base = _safe_note_stem(raw)
    if base.lower() not in seen_lower:
        seen_lower.add(base.lower())
        return base
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    trimmed = base[: max(1, _MAX_NOTE_STEM_LEN - 9)].rstrip(" ._-")
    candidate = f"{trimmed}_{digest}"
    counter = 2
    while candidate.lower() in seen_lower:
        candidate = f"{trimmed}_{digest}_{counter}"
        counter += 1
    seen_lower.add(candidate.lower())
    return candidate


def _wikilink(target_id: str, stem_map: Mapping[str, str] | None = None) -> str:
    """Render an Obsidian wikilink aligned with allocated unique filename stems."""
    stem = (
        stem_map[target_id]
        if (stem_map is not None and target_id in stem_map)
        else _safe_note_stem(target_id)
    )
    if stem == target_id:
        return f"[[{target_id}]]"
    return f"[[{stem}|{target_id}]]"


def _render_frontmatter(data: dict[str, Any]) -> str:
    dumped = yaml.safe_dump(
        data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).rstrip("\n")
    return f"---\n{dumped}\n---\n"


def _callout(kind: str, title: str, body_lines: list[str]) -> str:
    lines = [f"> [!{kind}] {title}"]
    for raw_line in body_lines:
        for subline in str(raw_line).splitlines() or [""]:
            lines.append(f"> {subline}" if subline else ">")
    return "\n".join(lines)


def _format_authors(rec: SourceRecord) -> str:
    if not rec.csl.author:
        return "Unknown"
    names: list[str] = []
    for author in rec.csl.author:
        if author.family and author.given:
            names.append(f"{author.family}, {author.given}")
        elif author.family:
            names.append(author.family)
        elif author.literal:
            names.append(author.literal)
        elif author.given:
            names.append(author.given)
    return "; ".join(names) if names else "Unknown"


def _parsed_year(rec: SourceRecord) -> int | None:
    raw = extract_year(rec)
    return int(raw) if raw.isdigit() else None


def _clean_tags(base_tags: list[str], extra_tags: list[str] | None = None) -> list[str]:
    out: list[str] = []
    for raw in [*base_tags, *(extra_tags or [])]:
        cleaned = re.sub(r"\s+", "-", str(raw).strip().lstrip("#"))
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def _source_warning_callouts(rec: SourceRecord) -> list[str]:
    """Build visible Obsidian ``> [!warning]`` callouts for tier/retraction/VoR caveats."""
    callouts: list[str] = []

    if (
        rec.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        or rec.verification.retraction_status == "retracted"
        or rec.lifecycle_status == "blocked_retracted"
    ):
        reason = rec.verification.retraction_reason or "Retraction notice recorded."
        body = [
            f"This source is flagged **RETRACTED_BLOCKED** (`retraction_status: "
            f"{rec.verification.retraction_status}`).",
            f"Reason: {reason}",
        ]
        if rec.verification.allow_retracted_as_subject:
            body.append(
                "Exception active: `allow_retracted_as_subject=true` (meta-research subject only)."
            )
        else:
            body.append("Do NOT cite or use this source to support claims or synthesis.")
        callouts.append(_callout("warning", "RETRACTED_BLOCKED — Do Not Cite", body))
    elif rec.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED:
        callouts.append(
            _callout(
                "warning",
                "UNVERIFIED_BLOCKED — Pending Layer A Verification",
                [
                    f"Verification status is `{rec.verification.status.value}` "
                    f"(`retraction_status: {rec.verification.retraction_status}`).",
                    "Run `ri verify catalog` before citing this source.",
                ],
            )
        )
    elif rec.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY:
        callouts.append(
            _callout(
                "warning",
                "L2_ABSTRACT_ONLY — Abstract Only (Full Text Not Read)",
                [
                    "Only the abstract has been inspected (`full_text_read: false`).",
                    "Do not assert detailed methodological, sample, or subgroup claims without "
                    "ingesting the full text.",
                ],
            )
        )
    elif rec.evidence_tier == EvidenceTier.L3_METADATA_CITED:
        att = rec.user_attestation
        att_line = (
            f"Attestation: `{att.reason}` by `{att.attested_by}`"
            + (f" — {att.notes}" if att.notes else "")
            if att is not None
            else "Missing `user_attestation` — add human attestation before submission."
        )
        callouts.append(
            _callout(
                "warning",
                "L3_METADATA_CITED — Metadata Only (Full Text Not Ingested)",
                [
                    "Full text was not parsed (`full_text_read: false`, `span_verified: false`).",
                    att_line,
                ],
            )
        )

    if rec.verification.retraction_status == "expression_of_concern":
        callouts.append(
            _callout(
                "warning",
                "Expression of Concern",
                [
                    rec.verification.retraction_reason
                    or "An expression of concern has been issued for this work.",
                ],
            )
        )

    if rec.verification.vor_status == "superseded_by_vor" and rec.verification.superseded_by_doi:
        callouts.append(
            _callout(
                "warning",
                "Preprint Superseded by Version of Record (VoR)",
                [
                    f"Prefer the peer-reviewed Version of Record DOI: "
                    f"`{rec.verification.superseded_by_doi}`."
                ],
            )
        )

    return callouts


def _render_source_note(
    rec: SourceRecord,
    linked_evidence: list[EvidenceUnit],
    linked_claims: list[ClaimRecord],
    *,
    evidence_stems: Mapping[str, str] | None = None,
    claim_stems: Mapping[str, str] | None = None,
) -> tuple[str, int]:
    doi = normalize_doi(rec.identifiers.doi or rec.csl.DOI)
    year = _parsed_year(rec)
    frontmatter: dict[str, Any] = {
        "source_id": rec.source_id,
        "citekey": rec.citekey,
        "title": rec.csl.title,
        "doi": doi,
        "year": year,
        "evidence_tier": rec.evidence_tier.value,
        "verification_status": rec.verification.status.value,
        "retraction_status": rec.verification.retraction_status,
        "lifecycle_status": rec.lifecycle_status,
        "tags": _clean_tags(
            ["research-intel/source", f"tier/{rec.evidence_tier.value}"],
            rec.tags,
        ),
    }
    if rec.identifiers.zotero_item_key:
        zkey_clean = rec.identifiers.zotero_item_key.strip()
        if _ZOTERO_ITEM_KEY_RE.fullmatch(zkey_clean):
            frontmatter["zotero_item_key"] = zkey_clean

    parts: list[str] = [
        _render_frontmatter(frontmatter),
        f"# {rec.csl.title}",
        "",
        f"- **Citekey:** `@{rec.citekey}`",
        f"- **Source ID:** `{rec.source_id}`",
        f"- **Authors:** {_format_authors(rec)}",
        f"- **Year:** {year if year is not None else 'n.d.'}",
        f"- **Venue:** {rec.csl.container_title or 'N/A'}",
        f"- **DOI:** `{doi}`" if doi else "- **DOI:** N/A",
        f"- **Evidence Tier:** `{rec.evidence_tier.value}`",
        f"- **Verification:** `{rec.verification.status.value}` "
        f"(retraction: `{rec.verification.retraction_status}`)",
    ]
    if rec.identifiers.zotero_item_key:
        zkey = rec.identifiers.zotero_item_key.strip()
        if _ZOTERO_ITEM_KEY_RE.fullmatch(zkey):
            parts.append(f"- **Zotero:** [Open in Zotero](zotero://select/library/items/{zkey})")
        else:
            safe_zkey = re.sub(r"[\r\n`\[\]()]+", "_", zkey)[:64]
            parts.append(f"- **Zotero Key:** `{safe_zkey}`")
    parts.append("")

    warning_blocks = _source_warning_callouts(rec)
    for block in warning_blocks:
        parts.append(block)
        parts.append("")

    if rec.csl.abstract and rec.csl.abstract.strip():
        parts.append("## Abstract")
        parts.append("")
        parts.append(_callout("quote", "Abstract", [rec.csl.abstract.strip()]))
        parts.append("")

    parts.append("## Linked Evidence")
    parts.append("")
    if linked_evidence:
        for ev in linked_evidence:
            loc = f"p. {ev.anchor.page_no}" if ev.anchor.page_no else ev.anchor.anchor_status
            parts.append(
                f"- {_wikilink(ev.evidence_id, evidence_stems)} "
                f"(`{ev.evidence_tier.value}`, `{ev.kind}`, {loc})"
            )
            parts.append(
                _callout(
                    "quote",
                    f"{ev.evidence_id} ({ev.evidence_tier.value})",
                    [ev.verbatim_quote],
                )
            )
            parts.append("")
    else:
        parts.append("_No evidence units linked to this source yet._")
        parts.append("")

    parts.append("## Linked Claims")
    parts.append("")
    if linked_claims:
        for claim in linked_claims:
            parts.append(
                f"- {_wikilink(claim.claim_id, claim_stems)} (`{claim.modality}`, "
                f"`{claim.entailment.status.value}`): {claim.statement}"
            )
    else:
        parts.append("_No claims linked to this source yet._")
    parts.append("")

    return "\n".join(parts), len(warning_blocks)


def _render_evidence_note(
    ev: EvidenceUnit,
    source: SourceRecord | None,
    linked_claims: list[ClaimRecord],
    *,
    source_stems: Mapping[str, str] | None = None,
    claim_stems: Mapping[str, str] | None = None,
) -> tuple[str, int]:
    citekey = source.citekey if source is not None else ev.source_id
    doi = normalize_doi(source.identifiers.doi or source.csl.DOI) if source is not None else None
    year = _parsed_year(source) if source is not None else None
    retraction_status = source.verification.retraction_status if source is not None else "unchecked"

    frontmatter: dict[str, Any] = {
        "evidence_id": ev.evidence_id,
        "source_id": ev.source_id,
        "citekey": citekey,
        "doi": doi,
        "year": year,
        "evidence_tier": ev.evidence_tier.value,
        "retraction_status": retraction_status,
        "kind": ev.kind,
        "anchor_status": ev.anchor.anchor_status,
        "anchor_verified": ev.anchor_verified,
        "data_origin": ev.data_origin,
        "tags": _clean_tags(
            [
                "research-intel/evidence",
                f"tier/{ev.evidence_tier.value}",
                f"kind/{ev.kind}",
            ]
        ),
    }

    parts: list[str] = [
        _render_frontmatter(frontmatter),
        f"# Evidence `{ev.evidence_id}`",
        "",
        f"- **Source:** {_wikilink(citekey, source_stems)} (`@{citekey}`, `{ev.source_id}`)",
        f"- **Evidence Tier:** `{ev.evidence_tier.value}`",
        f"- **Kind:** `{ev.kind}`",
        f"- **Anchor:** `{ev.anchor.parser_engine}` / `{ev.anchor.anchor_status}` "
        f"(verified: `{ev.anchor_verified}`)",
    ]
    if ev.anchor.page_no is not None:
        parts.append(f"- **Page:** {ev.anchor.page_no}")
    if ev.anchor.section_path:
        parts.append(f"- **Section:** `{ev.anchor.section_path}`")
    parts.append("")

    warning_count = 0
    if source is not None and (
        source.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        or source.verification.retraction_status == "retracted"
    ):
        parts.append(
            _callout(
                "warning",
                "RETRACTED_BLOCKED Source",
                [
                    f"Parent source {_wikilink(citekey, source_stems)} is retracted and blocked "
                    "from synthesis."
                ],
            )
        )
        parts.append("")
        warning_count += 1
    elif ev.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY:
        parts.append(
            _callout(
                "warning",
                "L2_ABSTRACT_ONLY Evidence",
                ["Extracted from abstract only (`full_text_read: false`)."],
            )
        )
        parts.append("")
        warning_count += 1
    elif ev.evidence_tier == EvidenceTier.L3_METADATA_CITED:
        parts.append(
            _callout(
                "warning",
                "L3_METADATA_CITED Evidence",
                ["Metadata-only attestation (`full_text_read: false`, `span_verified: false`)."],
            )
        )
        parts.append("")
        warning_count += 1

    if ev.data_origin == "synthetic_demo":
        parts.append(
            _callout(
                "warning",
                "SYNTHETIC_DEMO Data",
                ["This unit contains synthetic demonstration data; do not report as real results."],
            )
        )
        parts.append("")
        warning_count += 1

    quote_title = f"Verbatim Quote ({ev.evidence_tier.value})"
    if ev.anchor.page_no is not None:
        quote_title += f" — p. {ev.anchor.page_no}"
    parts.append(_callout("quote", quote_title, [ev.verbatim_quote]))
    parts.append("")

    if ev.surrounding_context:
        parts.append("## Surrounding Context")
        parts.append("")
        parts.append(ev.surrounding_context)
        parts.append("")

    if ev.structured_values:
        parts.append("## Structured Values")
        parts.append("")
        for k, v in sorted(ev.structured_values.items()):
            parts.append(f"- **{k}:** `{v}`")
        parts.append("")

    parts.append("## Linked Claims")
    parts.append("")
    if linked_claims:
        for claim in linked_claims:
            parts.append(f"- {_wikilink(claim.claim_id, claim_stems)}: {claim.statement}")
    else:
        parts.append("_No claims reference this evidence unit yet._")
    parts.append("")

    return "\n".join(parts), warning_count


def _render_claim_note(
    claim: ClaimRecord,
    evidence_by_id: dict[str, EvidenceUnit],
    sources_by_id: dict[str, SourceRecord],
    *,
    source_stems: Mapping[str, str] | None = None,
    evidence_stems: Mapping[str, str] | None = None,
) -> tuple[str, int]:
    linked_sources: list[SourceRecord] = []
    seen_sids: set[str] = set()
    for link in claim.evidence_links:
        ev = evidence_by_id.get(link.evidence_id)
        if ev is not None:
            src = sources_by_id.get(ev.source_id)
            if src is not None and src.source_id not in seen_sids:
                seen_sids.add(src.source_id)
                linked_sources.append(src)

    primary = linked_sources[0] if linked_sources else None
    citekeys = [s.citekey for s in linked_sources]
    retraction_status = "clean"
    if any(
        s.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        or s.verification.retraction_status == "retracted"
        for s in linked_sources
    ):
        retraction_status = "retracted"
    elif any(s.verification.retraction_status == "expression_of_concern" for s in linked_sources):
        retraction_status = "expression_of_concern"
    elif not linked_sources or any(
        s.verification.retraction_status == "unchecked" for s in linked_sources
    ):
        retraction_status = "unchecked"

    frontmatter: dict[str, Any] = {
        "claim_id": claim.claim_id,
        "citekey": primary.citekey if primary is not None else None,
        "citekeys": citekeys,
        "doi": normalize_doi(primary.identifiers.doi or primary.csl.DOI)
        if primary is not None
        else None,
        "year": _parsed_year(primary) if primary is not None else None,
        "evidence_tier": claim.strongest_evidence_tier.value,
        "retraction_status": retraction_status,
        "modality": claim.modality,
        "entailment_status": claim.entailment.status.value,
        "tags": _clean_tags(
            [
                "research-intel/claim",
                f"tier/{claim.strongest_evidence_tier.value}",
                f"modality/{claim.modality}",
            ]
        ),
    }

    parts: list[str] = [
        _render_frontmatter(frontmatter),
        f"# Claim `{claim.claim_id}`",
        "",
        "## Statement",
        "",
        claim.statement,
        "",
        f"- **Modality:** `{claim.modality}`",
        f"- **Strongest Evidence Tier:** `{claim.strongest_evidence_tier.value}`",
        f"- **Entailment Status:** `{claim.entailment.status.value}`",
    ]
    if citekeys:
        links_str = ", ".join(_wikilink(ck, source_stems) for ck in citekeys)
        parts.append(f"- **Linked Sources:** {links_str}")
    parts.append("")

    warning_count = 0
    if retraction_status == "retracted":
        parts.append(
            _callout(
                "warning",
                "RETRACTED_BLOCKED Dependency",
                ["One or more sources backing this claim are marked RETRACTED_BLOCKED."],
            )
        )
        parts.append("")
        warning_count += 1

    if claim.strongest_evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY:
        parts.append(
            _callout(
                "warning",
                "L2_ABSTRACT_ONLY Claim",
                [
                    "Claim rests only on abstract-level evidence; verify full text before "
                    "finalizing."
                ],
            )
        )
        parts.append("")
        warning_count += 1
    elif claim.strongest_evidence_tier == EvidenceTier.L3_METADATA_CITED:
        parts.append(
            _callout(
                "warning",
                "L3_METADATA_CITED Claim",
                ["Claim rests only on metadata-level human attestation (`full_text_read: false`)."],
            )
        )
        parts.append("")
        warning_count += 1

    if claim.entailment.status in _BLOCKING_ENTAILMENT or claim.entailment.overreach_flags:
        flags = ", ".join(claim.entailment.overreach_flags) or "none"
        parts.append(
            _callout(
                "warning",
                f"Entailment Audit Flag (`{claim.entailment.status.value}`)",
                [
                    f"Overreach flags: `{flags}`.",
                    claim.entailment.rationale or "Revision required before submission.",
                ],
            )
        )
        parts.append("")
        warning_count += 1

    if claim.scope_caveats:
        parts.append("## Scope Caveats")
        parts.append("")
        for caveat in claim.scope_caveats:
            parts.append(f"- {caveat}")
        parts.append("")

    parts.append("## Linked Evidence")
    parts.append("")
    for link in claim.evidence_links:
        ev = evidence_by_id.get(link.evidence_id)
        if ev is not None:
            src = sources_by_id.get(ev.source_id)
            ck_ref = f" ({_wikilink(src.citekey, source_stems)})" if src is not None else ""
            parts.append(
                f"- `{link.relation}` -> {_wikilink(ev.evidence_id, evidence_stems)}{ck_ref} "
                f"[`{ev.evidence_tier.value}`]"
            )
            parts.append(_callout("quote", ev.evidence_id, [ev.verbatim_quote]))
            parts.append("")
        else:
            parts.append(
                f"- `{link.relation}` -> {_wikilink(link.evidence_id, evidence_stems)} "
                "_(missing unit)_"
            )
            parts.append("")

    return "\n".join(parts), warning_count


def _guard_no_symlink_components(root: Path, rel_path: Path) -> None:
    """Reject any pre-existing symlink directory/file along ``root / rel_path``."""
    cursor = root
    for part in rel_path.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise PathEscapeError(
                f"Refusing to traverse symlink inside Obsidian vault target: {cursor}"
            )


def _export_synthesis_file(
    src_path: Path,
    rel_path: Path,
    vault_root: Path,
    sources_by_citekey: dict[str, SourceRecord],
    *,
    source_stems: Mapping[str, str] | None = None,
) -> tuple[Path, bytes, int]:
    """Export a ``knowledge/synthesis/*.md`` note with frontmatter & aligned source wikilinks."""
    raw = read_text_utf8(src_path)
    synth_rel = Path("synthesis") / rel_path
    _guard_no_symlink_components(vault_root, synth_rel)
    out_path = resolve_safe_path(vault_root, synth_rel)

    referenced: list[SourceRecord] = []
    seen_keys: set[str] = set()
    for match in _PANDOC_CITEKEY_RE.finditer(raw):
        ck = match.group(1)
        rec = sources_by_citekey.get(ck)
        if rec is not None and rec.citekey not in seen_keys:
            seen_keys.add(rec.citekey)
            referenced.append(rec)
    for match in _WIKILINK_RE.finditer(raw):
        target = match.group(1).strip()
        rec = sources_by_citekey.get(target)
        if rec is not None and rec.citekey not in seen_keys:
            seen_keys.add(rec.citekey)
            referenced.append(rec)

    content = raw
    if not _FRONTMATTER_RE.match(content):
        fm: dict[str, Any] = {
            "citekey": referenced[0].citekey if referenced else None,
            "doi": normalize_doi(referenced[0].identifiers.doi or referenced[0].csl.DOI)
            if referenced
            else None,
            "year": _parsed_year(referenced[0]) if referenced else None,
            "evidence_tier": referenced[0].evidence_tier.value if referenced else None,
            "retraction_status": referenced[0].verification.retraction_status
            if referenced
            else "unchecked",
            "tags": ["research-intel/synthesis"],
        }
        content = _render_frontmatter(fm) + "\n" + content

    warning_count = 0
    if referenced:
        footer: list[str] = ["", "## Referenced Sources", ""]
        for rec in referenced:
            footer.append(
                f"- {_wikilink(rec.citekey, source_stems)} — {rec.csl.title} "
                f"(`{rec.evidence_tier.value}`, `{rec.verification.retraction_status}`)"
            )
            if (
                rec.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
                or rec.verification.retraction_status == "retracted"
            ):
                footer.append(
                    _callout(
                        "warning",
                        f"RETRACTED_BLOCKED Reference: {rec.citekey}",
                        [
                            f"Remove or quarantine retracted source "
                            f"{_wikilink(rec.citekey, source_stems)}."
                        ],
                    )
                )
                warning_count += 1
            elif rec.evidence_tier in (
                EvidenceTier.L2_ABSTRACT_ONLY,
                EvidenceTier.L3_METADATA_CITED,
            ):
                warning_count += 1
        content = content.rstrip("\n") + "\n" + "\n".join(footer) + "\n"

    normalized_content = content.replace("\r\n", "\n").replace("\r", "\n")
    write_text_utf8(out_path, normalized_content)
    return out_path, normalized_content.encode("utf-8"), warning_count


def export_obsidian_vault(
    ws: Workspace,
    out_dir: Path | str,
) -> ObsidianExportResult:
    """Export workspace catalog, evidence, claims, and synthesis into an Obsidian vault."""
    raw_target = Path(out_dir)
    if raw_target.is_symlink():
        raise PathEscapeError(f"Obsidian vault target must not be a symlink: {raw_target}")
    target_dir = raw_target.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    # Guard pre-existing symlinked subdirectories inside target_dir (SSRF / path escape)
    for subdir_name in ("sources", "evidence", "claims", "synthesis"):
        raw_sub = target_dir / subdir_name
        if raw_sub.is_symlink():
            raise PathEscapeError(
                f"Pre-existing symlinked subdirectory forbidden inside vault target: {raw_sub}"
            )
        safe_sub = resolve_safe_path(target_dir, subdir_name)
        safe_sub.mkdir(parents=True, exist_ok=True)

    cfg = ws.load_config()
    catalog = ws.load_catalog()
    evidence_list = load_evidence(ws)
    claims_list = load_claims(ws)

    sorted_sources = sorted(catalog.sources, key=sort_key)
    sources_by_id = {s.source_id: s for s in sorted_sources}
    sources_by_citekey = {s.citekey: s for s in sorted_sources}
    evidence_by_id = {ev.evidence_id: ev for ev in evidence_list}

    evidence_by_source: dict[str, list[EvidenceUnit]] = defaultdict(list)
    for ev in evidence_list:
        evidence_by_source[ev.source_id].append(ev)

    claims_by_evidence: dict[str, list[ClaimRecord]] = defaultdict(list)
    claims_by_source: dict[str, list[ClaimRecord]] = defaultdict(list)
    for claim in claims_list:
        seen_src: set[str] = set()
        for link in claim.evidence_links:
            claims_by_evidence[link.evidence_id].append(claim)
            linked_ev = evidence_by_id.get(link.evidence_id)
            if linked_ev is not None and linked_ev.source_id not in seen_src:
                seen_src.add(linked_ev.source_id)
                claims_by_source[linked_ev.source_id].append(claim)

    # Pre-allocate all collision-safe filename stems BEFORE rendering notes so every
    # [[wikilink]] matches the exact emitted filename even on case-insensitive collisions.
    seen_source_stems: set[str] = set()
    source_stems: dict[str, str] = {
        rec.citekey: _allocate_unique_stem(rec.citekey, seen_source_stems)
        for rec in sorted_sources
    }
    seen_evidence_stems: set[str] = set()
    evidence_stems: dict[str, str] = {
        ev.evidence_id: _allocate_unique_stem(ev.evidence_id, seen_evidence_stems)
        for ev in evidence_list
    }
    seen_claim_stems: set[str] = set()
    claim_stems: dict[str, str] = {
        claim.claim_id: _allocate_unique_stem(claim.claim_id, seen_claim_stems)
        for claim in claims_list
    }

    files_written: list[Path] = []
    written_bytes: dict[str, bytes] = {}
    warnings: list[CliMessage] = []
    flagged_warnings = 0

    def _write_vault_note(rel_path: Path, text: str) -> Path:
        _guard_no_symlink_components(target_dir, rel_path)
        dest = resolve_safe_path(target_dir, rel_path)
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        write_text_utf8(dest, normalized)
        rel_posix = dest.relative_to(target_dir).as_posix()
        written_bytes[rel_posix] = normalized.encode("utf-8")
        files_written.append(dest)
        return dest

    for rec in sorted_sources:
        note_text, warn_cnt = _render_source_note(
            rec,
            evidence_by_source.get(rec.source_id, []),
            claims_by_source.get(rec.source_id, []),
            evidence_stems=evidence_stems,
            claim_stems=claim_stems,
        )
        flagged_warnings += warn_cnt
        stem = source_stems[rec.citekey]
        _write_vault_note(Path("sources") / f"{stem}.md", note_text)

    for ev in evidence_list:
        note_text, warn_cnt = _render_evidence_note(
            ev,
            sources_by_id.get(ev.source_id),
            claims_by_evidence.get(ev.evidence_id, []),
            source_stems=source_stems,
            claim_stems=claim_stems,
        )
        flagged_warnings += warn_cnt
        stem = evidence_stems[ev.evidence_id]
        _write_vault_note(Path("evidence") / f"{stem}.md", note_text)

    for claim in claims_list:
        note_text, warn_cnt = _render_claim_note(
            claim,
            evidence_by_id,
            sources_by_id,
            source_stems=source_stems,
            evidence_stems=evidence_stems,
        )
        flagged_warnings += warn_cnt
        stem = claim_stems[claim.claim_id]
        _write_vault_note(Path("claims") / f"{stem}.md", note_text)

    synthesis_exported = 0
    synthesis_rel_names: list[str] = []
    if ws.synthesis_dir.is_dir():
        synth_root_resolved = ws.synthesis_dir.resolve()
        for md_file in sorted(ws.synthesis_dir.rglob("*.md")):
            if md_file.is_symlink():
                continue
            try:
                resolved_md = md_file.resolve()
            except OSError:
                continue
            if not resolved_md.is_relative_to(synth_root_resolved):
                continue
            if not resolved_md.is_file():
                continue
            rel = md_file.relative_to(ws.synthesis_dir)
            written, payload_bytes, warn_cnt = _export_synthesis_file(
                resolved_md,
                rel,
                target_dir,
                sources_by_citekey,
                source_stems=source_stems,
            )
            flagged_warnings += warn_cnt
            rel_posix = written.relative_to(target_dir).as_posix()
            written_bytes[rel_posix] = payload_bytes
            files_written.append(written)
            synthesis_exported += 1
            synthesis_rel_names.append(rel.with_suffix("").as_posix())

    retracted_sources = [
        s
        for s in sorted_sources
        if s.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        or s.verification.retraction_status == "retracted"
    ]
    if retracted_sources:
        warnings.append(
            CliMessage(
                code="RETRACTED_SOURCES_FLAGGED",
                message=(
                    f"{len(retracted_sources)} retracted source(s) exported with visible "
                    "RETRACTED_BLOCKED warning callouts."
                ),
            )
        )

    # Render vault Index.md MOC
    index_fm: dict[str, Any] = {
        "workspace_id": cfg.workspace_id,
        "title": cfg.title,
        "locale": cfg.locale,
        "generated_at": utc_now_iso(),
        "tags": ["research-intel/index"],
    }
    index_lines: list[str] = [
        _render_frontmatter(index_fm),
        f"# {cfg.title} — Research Vault",
        "",
        f"- **Workspace:** `{cfg.workspace_id}` (`{cfg.locale}`)",
        f"- **Sources:** {len(sorted_sources)}",
        f"- **Evidence Units:** {len(evidence_list)}",
        f"- **Claims:** {len(claims_list)}",
        f"- **Synthesis Notes:** {synthesis_exported}",
        "",
    ]
    if retracted_sources:
        index_lines.append(
            _callout(
                "warning",
                "Blocked / Retracted Sources Present",
                [
                    "The following sources are flagged **RETRACTED_BLOCKED** — do not cite:",
                    *[
                        f"- {_wikilink(s.citekey, source_stems)} (`{s.source_id}`)"
                        for s in retracted_sources
                    ],
                ],
            )
        )
        index_lines.append("")

    index_lines.extend(["## Sources", ""])
    if sorted_sources:
        for s in sorted_sources:
            index_lines.append(
                f"- {_wikilink(s.citekey, source_stems)} — {s.csl.title} "
                f"(`{s.evidence_tier.value}`, `{s.verification.retraction_status}`)"
            )
    else:
        index_lines.append("_No sources in catalog._")
    index_lines.extend(["", "## Claims", ""])
    if claims_list:
        for c in claims_list:
            index_lines.append(
                f"- {_wikilink(c.claim_id, claim_stems)} "
                f"(`{c.strongest_evidence_tier.value}`): {c.statement}"
            )
    else:
        index_lines.append("_No claims recorded._")
    index_lines.extend(["", "## Synthesis", ""])
    if synthesis_rel_names:
        for name in synthesis_rel_names:
            index_lines.append(f"- [[synthesis/{name}|{name}]]")
    else:
        index_lines.append("_No synthesis notes found._")
    index_lines.extend(
        [
            "",
            "## Obsidian 2026 Cockpit",
            "",
            "- [[Synthesis-Graph.canvas]] — Interactive JSON Canvas 1.0 synthesis map",
            "- [[Dashboard.base]] — Obsidian Bases view (Sources by Tier & Claims Pending Audit)",
            "",
        ]
    )

    _write_vault_note(Path("Index.md"), "\n".join(index_lines))

    # Render JSON Canvas 1.0 Synthesis-Graph.canvas (zero dependencies)
    canvas_text = _render_synthesis_canvas_json(
        ws,
        evidence_list=evidence_list,
        claims_list=claims_list,
        evidence_stems=evidence_stems,
        claim_stems=claim_stems,
    )
    canvas_dest = _write_vault_note(Path("Synthesis-Graph.canvas"), canvas_text)

    # Render Obsidian 1.9+ YAML Bases Dashboard.base (zero dependencies)
    base_text = _render_dashboard_base_yaml(locale=cfg.locale)
    base_dest = _write_vault_note(Path("Dashboard.base"), base_text)

    # Compute deterministic vault manifest hash from in-memory UTF-8 bytes (zero disk re-reads)
    hasher = hashlib.sha256()
    for rel_posix in sorted(written_bytes):
        hasher.update(rel_posix.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(written_bytes[rel_posix])
        hasher.update(b"\n")
    vault_digest = hasher.hexdigest()

    used_ids = [
        *[s.source_id for s in sorted_sources],
        *[e.evidence_id for e in evidence_list],
        *[c.claim_id for c in claims_list],
    ]
    safe_note = redact_secrets(
        f"Exported Obsidian vault to {target_dir.name} "
        f"(sources={len(sorted_sources)}, evidence={len(evidence_list)}, "
        f"claims={len(claims_list)}, synthesis={synthesis_exported}, "
        "canvas=Synthesis-Graph.canvas, base=Dashboard.base)."
    )[:480]
    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri interop obsidian-export",
        used_entity_ids=used_ids[:100],
        output_sha256=vault_digest,
        llm_involved=False,
        disclosure_category="none",
        human_verified=False,
        summary_note=safe_note,
    )

    return ObsidianExportResult(
        out_dir=target_dir,
        sources_exported=len(sorted_sources),
        evidence_exported=len(evidence_list),
        claims_exported=len(claims_list),
        synthesis_exported=synthesis_exported,
        flagged_warnings_count=flagged_warnings,
        files_written=[str(p) for p in files_written],
        warnings=warnings,
        provenance_event_id=prov.prov_id,
        canvas_path=str(canvas_dest),
        base_path=str(base_dest),
    )


def _render_synthesis_canvas_json(
    ws: Workspace,
    *,
    evidence_list: list[EvidenceUnit],
    claims_list: list[ClaimRecord],
    evidence_stems: Mapping[str, str],
    claim_stems: Mapping[str, str],
) -> str:
    """Build an Obsidian JSON Canvas 1.0 document for ``Synthesis-Graph.canvas``.

    Prefers ``knowledge/synthesis_graph.json`` (including colored ``SUPPORTS``,
    ``CONTRADICTS``, ``QUALIFIES``, ``EXTENDS`` edges and Research Gaps), falling back to
    claim-to-evidence links when no saved synthesis graph exists yet.
    """
    from research_intel.knowledge.synthesis_graph import load_synthesis_graph

    try:
        graph = load_synthesis_graph(ws)
    except Exception:  # noqa: BLE001
        graph = None

    evidence_by_id = {ev.evidence_id: ev for ev in evidence_list}
    claims_by_id = {clm.claim_id: clm for clm in claims_list}

    raw_edges: list[tuple[str, str, str, str, str | None]] = []
    node_order: list[str] = []
    seen_nodes: set[str] = set()

    def _add_node_id(nid: str) -> None:
        if nid not in seen_nodes:
            seen_nodes.add(nid)
            node_order.append(nid)

    if graph is not None and (graph.edges or graph.gaps):
        for edge in graph.edges:
            _add_node_id(edge.from_id)
            _add_node_id(edge.to_id)
            raw_edges.append(
                (edge.edge_id, edge.from_id, edge.to_id, edge.relation, edge.difference_axis)
            )
        for gap in graph.gaps:
            for ev_id in gap.supporting_evidence_ids:
                _add_node_id(ev_id)
    else:
        relation_map = {
            "supports": "SUPPORTS",
            "contradicts": "CONTRADICTS",
            "qualifies": "QUALIFIES",
        }
        edge_idx = 0
        for clm in claims_list:
            _add_node_id(clm.claim_id)
            for link in clm.evidence_links:
                _add_node_id(link.evidence_id)
                edge_idx += 1
                rel = relation_map.get(link.relation.lower(), "SUPPORTS")
                raw_edges.append(
                    (f"link-{edge_idx:03d}", link.evidence_id, clm.claim_id, rel, None)
                )

    ev_nodes = [n for n in node_order if n in evidence_by_id or n.startswith("ev-")]
    clm_nodes = [n for n in node_order if n not in set(ev_nodes)]

    canvas_nodes: list[dict[str, Any]] = []
    node_side_x: dict[str, int] = {}

    for idx, nid in enumerate(ev_nodes):
        y = idx * 220
        node_side_x[nid] = 0
        if nid in evidence_stems:
            canvas_nodes.append(
                {
                    "id": nid,
                    "type": "file",
                    "file": f"evidence/{evidence_stems[nid]}.md",
                    "x": 0,
                    "y": y,
                    "width": 360,
                    "height": 170,
                    "color": _CANVAS_NODE_COLORS["evidence"],
                }
            )
        else:
            canvas_nodes.append(
                {
                    "id": nid,
                    "type": "text",
                    "text": redact_secrets(f"Evidence `{nid}`"),
                    "x": 0,
                    "y": y,
                    "width": 360,
                    "height": 140,
                    "color": _CANVAS_NODE_COLORS["evidence"],
                }
            )

    for idx, nid in enumerate(clm_nodes):
        y = idx * 240
        node_side_x[nid] = 520
        if nid in claim_stems:
            canvas_nodes.append(
                {
                    "id": nid,
                    "type": "file",
                    "file": f"claims/{claim_stems[nid]}.md",
                    "x": 520,
                    "y": y,
                    "width": 400,
                    "height": 190,
                    "color": _CANVAS_NODE_COLORS["claim"],
                }
            )
        else:
            clm_rec = claims_by_id.get(nid)
            txt = clm_rec.statement if clm_rec is not None else nid
            canvas_nodes.append(
                {
                    "id": nid,
                    "type": "text",
                    "text": redact_secrets(f"**{nid}**\n\n{txt}"),
                    "x": 520,
                    "y": y,
                    "width": 400,
                    "height": 170,
                    "color": _CANVAS_NODE_COLORS["claim"],
                }
            )

    canvas_edges: list[dict[str, Any]] = []
    for edge_id, from_id, to_id, relation, diff_axis in raw_edges:
        same_col = node_side_x.get(from_id, 0) == node_side_x.get(to_id, 0)
        label = f"{relation} ({diff_axis})" if diff_axis else relation
        canvas_edges.append(
            {
                "id": edge_id,
                "fromNode": from_id,
                "fromSide": "right" if not same_col else "bottom",
                "toNode": to_id,
                "toSide": "left" if not same_col else "top",
                "toEnd": "arrow",
                "color": _CANVAS_RELATION_COLORS.get(relation, "#0072B2"),
                "label": label,
            }
        )

    if graph is not None and graph.gaps:
        for idx, gap in enumerate(graph.gaps):
            gap_node_id = f"gap-{gap.gap_id}" if not gap.gap_id.startswith("gap-") else gap.gap_id
            canvas_nodes.append(
                {
                    "id": gap_node_id,
                    "type": "text",
                    "text": redact_secrets(
                        f"### Research Gap `{gap.gap_id}` (`{gap.priority}`)\n\n{gap.statement}"
                    ),
                    "x": 1060,
                    "y": idx * 220,
                    "width": 360,
                    "height": 170,
                    "color": _CANVAS_NODE_COLORS["gap"],
                }
            )
            for ev_id in gap.supporting_evidence_ids:
                if ev_id in node_side_x:
                    canvas_edges.append(
                        {
                            "id": f"edge-{ev_id}-{gap_node_id}",
                            "fromNode": ev_id,
                            "fromSide": "right",
                            "toNode": gap_node_id,
                            "toSide": "left",
                            "toEnd": "arrow",
                            "color": _CANVAS_NODE_COLORS["gap"],
                            "label": "MOTIVATES_GAP",
                        }
                    )

    payload = {"nodes": canvas_nodes, "edges": canvas_edges}
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _render_dashboard_base_yaml(*, locale: str = "en") -> str:
    """Build an Obsidian 1.9+ YAML Bases cockpit (``Dashboard.base``)."""
    is_tr = locale == "tr"
    doc: dict[str, Any] = {
        "filters": {
            "or": [
                'file.inFolder("sources")',
                'file.inFolder("claims")',
                'file.inFolder("evidence")',
            ]
        },
        "properties": {
            "citekey": {"displayName": "Atıf Anahtarı" if is_tr else "Citekey"},
            "evidence_tier": {"displayName": "Kanıt Katmanı" if is_tr else "Evidence Tier"},
            "retraction_status": {"displayName": "Geri Çekme" if is_tr else "Retraction Status"},
            "entailment_status": {
                "displayName": "Denetim Durumu" if is_tr else "Entailment Status"
            },
            "modality": {"displayName": "Kip" if is_tr else "Modality"},
            "year": {"displayName": "Yıl" if is_tr else "Year"},
            "doi": {"displayName": "DOI"},
        },
        "views": [
            {
                "type": "table",
                "name": "Tier'a göre Kaynaklar" if is_tr else "Sources by Tier",
                "filters": {"and": ['file.inFolder("sources")']},
                "order": [
                    "file.name",
                    "citekey",
                    "evidence_tier",
                    "retraction_status",
                    "year",
                    "doi",
                ],
                "sort": [
                    {"property": "evidence_tier", "direction": "ASC"},
                    {"property": "year", "direction": "DESC"},
                ],
            },
            {
                "type": "table",
                "name": "Denetim Bekleyen İddialar" if is_tr else "Claims Pending Audit",
                "filters": {
                    "and": [
                        'file.inFolder("claims")',
                        {
                            "or": [
                                'entailment_status == "PENDING"',
                                'entailment_status == "OVERREACH"',
                                'entailment_status == "UNSUPPORTED_NEI"',
                                'entailment_status == "CONTRADICTED"',
                            ]
                        },
                    ]
                },
                "order": [
                    "file.name",
                    "entailment_status",
                    "evidence_tier",
                    "modality",
                    "citekey",
                ],
                "sort": [{"property": "entailment_status", "direction": "ASC"}],
            },
            {
                "type": "table",
                "name": (
                    "Engelli / Geri Çekilmiş Kaynaklar"
                    if is_tr
                    else "Blocked & Retracted Sources"
                ),
                "filters": {
                    "and": [
                        'file.inFolder("sources")',
                        {
                            "or": [
                                'evidence_tier == "RETRACTED_BLOCKED"',
                                'evidence_tier == "UNVERIFIED_BLOCKED"',
                                'retraction_status == "retracted"',
                            ]
                        },
                    ]
                },
                "order": ["file.name", "citekey", "evidence_tier", "retraction_status", "doi"],
            },
        ],
    }
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, default_flow_style=False)
