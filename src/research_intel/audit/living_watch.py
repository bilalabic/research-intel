"""Living evidence watch: retraction / EoC / correction / VoR delta tracker + 5-hop impact tracer.

Implements ``ri check living-watch`` (V21-043, cap-living-watch):

- Maintains a PII-free snapshot at ``state/living_watch_snapshot.json`` (source IDs, DOIs,
  statuses, and dates only -- never titles, author names, notice reasons, or emails) written
  atomically via :func:`research_intel.core.io_utils.atomic_replace`.
- Classifies per-source deltas between the snapshot and the current ``sources/catalog.json``
  (optionally overlaid with the offline Retraction Watch cache and, ONLY when ``online=True``,
  a live re-check through ``verify/service.py``):

  ============================  ==========  ==============================================
  Code                          Severity    Exit policy
  ============================  ==========  ==============================================
  ``RETRACTED_NEW``             CRITICAL    Exit 4 unless ``allow_retracted_as_subject``
  ``RETRACTED_UNRESOLVED``      CRITICAL    Exit 4 while dependents remain (fail-closed)
  ``EOC_NEW``                   HIGH        WARNING; Exit 4 under ``strict``
  ``VOR_PUBLISHED``             MEDIUM      WARNING; Exit 4 under ``strict``
  ``CORRECTION_NEW``            MEDIUM      WARNING (numbers must be re-verified)
  ``REINSTATED``                INFO        never blocks
  ``FLAGGED_PERSISTING``        varies      advisory (``all_flagged=True`` only)
  ============================  ==========  ==============================================

- Traces five deterministic hops: ``sources/catalog.json`` -> ``knowledge/evidence.jsonl`` ->
  ``knowledge/claims.jsonl`` (``CLAIM_COLLAPSED`` / ``CLAIM_DEGRADED`` /
  ``CLAIM_REVERIFY_NUMBERS``) -> ``knowledge/synthesis_graph.json`` (edges, gaps, themes) ->
  ``outputs/**/*.md`` (exact section heading, 1-based line number, concrete remediation).
- Optionally renders a PRISMA-LSR style living-surveillance Markdown report confined inside
  the workspace via :func:`research_intel.core.security.resolve_safe_path`.

Zero network by default; zero LLM calls; zero new dependencies.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from research_intel.core.io_utils import atomic_replace, read_json, read_jsonl, read_text_utf8
from research_intel.core.security import PathEscapeError, redact_secrets, resolve_safe_path
from research_intel.core.text import extract_citations, fold_tr, normalize_doi
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import SCHEMA_VERSION, ExitCode, utc_now_iso

SNAPSHOT_RELPATH = "state/living_watch_snapshot.json"
SNAPSHOT_KIND = "living_watch_snapshot"
TOOL_NAME = "ri check living-watch"

RETRACTED_NEW = "RETRACTED_NEW"
RETRACTED_UNRESOLVED = "RETRACTED_UNRESOLVED"
EOC_NEW = "EOC_NEW"
CORRECTION_NEW = "CORRECTION_NEW"
VOR_PUBLISHED = "VOR_PUBLISHED"
REINSTATED = "REINSTATED"
FLAGGED_PERSISTING = "FLAGGED_PERSISTING"

CLAIM_COLLAPSED = "CLAIM_COLLAPSED"
CLAIM_DEGRADED = "CLAIM_DEGRADED"
CLAIM_REVERIFY_NUMBERS = "CLAIM_REVERIFY_NUMBERS"
CLAIM_SUBJECT_EXEMPT = "CLAIM_SUBJECT_EXEMPT"
CLAIM_REINSTATED = "CLAIM_REINSTATED"

DELTA_SEVERITY: dict[str, str] = {
    RETRACTED_NEW: "CRITICAL",
    RETRACTED_UNRESOLVED: "CRITICAL",
    EOC_NEW: "HIGH",
    VOR_PUBLISHED: "MEDIUM",
    CORRECTION_NEW: "MEDIUM",
    REINSTATED: "INFO",
}

CLAIM_SEVERITY: dict[str, str] = {
    CLAIM_COLLAPSED: "CRITICAL",
    CLAIM_DEGRADED: "HIGH",
    CLAIM_REVERIFY_NUMBERS: "MEDIUM",
    CLAIM_SUBJECT_EXEMPT: "INFO",
    CLAIM_REINSTATED: "INFO",
}

_SEVERITY_RANK: dict[str, int] = {"INFO": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
_CLAIM_RANK: dict[str, int] = {
    CLAIM_REINSTATED: 0,
    CLAIM_SUBJECT_EXEMPT: 1,
    CLAIM_REVERIFY_NUMBERS: 2,
    CLAIM_DEGRADED: 3,
    CLAIM_COLLAPSED: 4,
}
_STATUS_RANK: dict[str, int] = {
    "unchecked": 0,
    "clean": 1,
    "corrected_notice": 2,
    "expression_of_concern": 3,
    "retracted": 4,
}
_FLAGGED_STATUSES: frozenset[str] = frozenset(
    {"retracted", "expression_of_concern", "corrected_notice"}
)
_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "doi",
    "retraction_status",
    "retraction_doi",
    "retraction_date",
    "retraction_source",
    "vor_status",
    "superseded_by_doi",
    "allow_retracted_as_subject",
    "evidence_tier",
    "observed_via",
)
_MAX_OUTPUT_BYTES = 5 * 1024 * 1024
_MAX_LINE_SCAN_CHARS = 4000
_ID_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_-])((?:clm|ev)-[a-z0-9_-]{6,64})")
_ANCHOR_RE = re.compile(r"<!--\s*clm:\s*([^>]{1,400}?)\s*-->", re.IGNORECASE)
_CITEKEY_RE = re.compile(r"(?<![\w.@])@([A-Za-z][A-Za-z0-9_:-]{2,64})")
_DOI_RE = re.compile(r"(?<![\w/.])(10\.\d{4,9}/[^\s\])>,;\"'<]{1,200})")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
GENERATED_REPORT_MARKER = "<!-- ri-generated-report -->"
_GENERATED_REPORT_FILENAMES: frozenset[str] = frozenset(
    {"ai-disclosure.md", "living-watch.md"}
)


class LivingWatchError(ValueError):
    """Usage-level living-watch failure (e.g. report path escaping the workspace)."""

    def __init__(self, message: str, *, code: str = "LIVING_WATCH_ERROR") -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = ExitCode.USAGE_ERROR


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def atomic_write_text(path: Path, text: str) -> Path:
    """Write pure-LF UTF-8 (no BOM) text through a sibling temp file + ``atomic_replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    fd, tmp_name = tempfile.mkstemp(prefix=".ri_tmp_", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(normalized)
        atomic_replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _status_rank(status: str | None) -> int:
    return _STATUS_RANK.get(str(status or "unchecked"), 0)


def _rel_posix(ws: Workspace, path: Path) -> str:
    try:
        return path.resolve().relative_to(ws.root.resolve()).as_posix()
    except ValueError:
        return path.name


def _first_author_key(csl: dict[str, Any]) -> str | None:
    authors = csl.get("author")
    if not isinstance(authors, list) or not authors:
        return None
    first = authors[0]
    if not isinstance(first, dict):
        return None
    raw = first.get("family") or first.get("literal")
    if not isinstance(raw, str) or not raw.strip():
        return None
    words = fold_tr(raw.strip(), ascii_fold=False).split()
    return words[0] if words else None


def _issued_year(csl: dict[str, Any]) -> str | None:
    issued = csl.get("issued")
    if not isinstance(issued, dict):
        return None
    parts = issued.get("date-parts") or issued.get("date_parts")
    if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
        try:
            return str(int(parts[0][0]))
        except (TypeError, ValueError):
            return None
    return None


def _load_catalog_sources(ws: Workspace) -> list[dict[str, Any]]:
    if not ws.catalog_path.is_file():
        return []
    raw = read_json(ws.catalog_path)
    sources = raw.get("sources") if isinstance(raw, dict) else None
    if not isinstance(sources, list):
        raise ValueError("sources/catalog.json must contain a 'sources' list.")
    return [s for s in sources if isinstance(s, dict) and isinstance(s.get("source_id"), str)]


# ---------------------------------------------------------------------------
# Hop 1: observed source state, overlays, and snapshot delta classification
# ---------------------------------------------------------------------------


def source_state(src: dict[str, Any]) -> dict[str, Any]:
    """Return the PII-free watch state of one catalog source dict (no titles/authors/reasons)."""
    ver = src.get("verification") if isinstance(src.get("verification"), dict) else {}
    ident = src.get("identifiers") if isinstance(src.get("identifiers"), dict) else {}
    csl = src.get("csl") if isinstance(src.get("csl"), dict) else {}
    status = str(ver.get("retraction_status") or "unchecked")
    tier = str(src.get("evidence_tier") or "")
    if tier == "RETRACTED_BLOCKED" and status != "retracted":
        status = "retracted"
    return {
        "doi": normalize_doi(_clean_str(ident.get("doi")) or _clean_str(csl.get("DOI"))),
        "retraction_status": status,
        "retraction_doi": normalize_doi(_clean_str(ver.get("retraction_doi"))),
        "retraction_date": _clean_str(ver.get("retraction_date")),
        "retraction_source": _clean_str(ver.get("retraction_source")),
        "vor_status": str(ver.get("vor_status") or "unknown"),
        "superseded_by_doi": normalize_doi(_clean_str(ver.get("superseded_by_doi"))),
        "allow_retracted_as_subject": bool(ver.get("allow_retracted_as_subject", False)),
        "evidence_tier": tier,
        "observed_via": "catalog",
    }


def _apply_retraction_overlay(
    state: dict[str, Any],
    *,
    status: str | None,
    retraction_doi: str | None,
    retraction_date: str | None,
    retraction_source: str | None,
    via: str,
) -> bool:
    if status is None or _status_rank(status) <= _status_rank(state["retraction_status"]):
        return False
    state["retraction_status"] = status
    state["retraction_doi"] = normalize_doi(retraction_doi) or state.get("retraction_doi")
    state["retraction_date"] = _clean_str(retraction_date) or state.get("retraction_date")
    state["retraction_source"] = _clean_str(retraction_source) or via
    state["observed_via"] = via
    return True


def _overlay_retraction_watch(
    states: dict[str, dict[str, Any]],
    sources: dict[str, dict[str, Any]],
    rw_index: Any,
) -> int:
    from research_intel.verify.retraction import check_retraction

    changed = 0
    for sid, state in states.items():
        csl = sources[sid].get("csl") if isinstance(sources[sid].get("csl"), dict) else {}
        title = _clean_str(csl.get("title"))
        if not state.get("doi") and not title:
            continue
        res = check_retraction(doi=state.get("doi"), title=title, rw_index=rw_index)
        if res.status in _FLAGGED_STATUSES and _apply_retraction_overlay(
            state,
            status=res.status,
            retraction_doi=res.retraction_doi,
            retraction_date=res.retraction_date,
            retraction_source=res.retraction_source or "retraction_watch_offline",
            via="retraction_watch_cache",
        ):
            changed += 1
    return changed


def _overlay_online(
    states: dict[str, dict[str, Any]],
    sources: dict[str, dict[str, Any]],
    *,
    rw_index: Any,
    http: Any,
    warnings: list[dict[str, Any]],
) -> int:
    """Re-check sources live via ``verify_source(None, ...)`` (read-only: no catalog writes)."""
    from research_intel.verify.service import verify_source

    changed = 0
    for sid, state in states.items():
        csl = sources[sid].get("csl") if isinstance(sources[sid].get("csl"), dict) else {}
        title = _clean_str(csl.get("title"))
        if not state.get("doi") and not title:
            continue
        try:
            res = verify_source(
                None,
                doi=state.get("doi"),
                title=None if state.get("doi") else title,
                allow_retracted_as_subject=bool(state.get("allow_retracted_as_subject")),
                http=http,
                rw_index=rw_index,
            )
        except Exception as exc:  # noqa: BLE001 - network/provider failures stay advisory
            warnings.append(
                {
                    "code": "LIVING_WATCH_ONLINE_RECHECK_FAILED",
                    "message": redact_secrets(f"Online re-check failed for {sid}: {exc}")[:400],
                    "source_id": sid,
                    "remediation": "Retry later or run offline with the cached catalog state.",
                }
            )
            continue
        if int(res.exit_code) == int(ExitCode.TRANSIENT_ERROR):
            warnings.append(
                {
                    "code": "LIVING_WATCH_ONLINE_TRANSIENT",
                    "message": f"Online re-check for {sid} hit a transient network error.",
                    "source_id": sid,
                    "remediation": "Retry once the upstream bibliographic services recover.",
                }
            )
            continue
        ver = res.record.verification
        if _apply_retraction_overlay(
            state,
            status=ver.retraction_status,
            retraction_doi=ver.retraction_doi,
            retraction_date=ver.retraction_date,
            retraction_source=ver.retraction_source,
            via="online",
        ):
            changed += 1
        sup = normalize_doi(ver.superseded_by_doi)
        if (ver.vor_status == "superseded_by_vor" or sup) and (
            state.get("vor_status") != "superseded_by_vor" or sup != state.get("superseded_by_doi")
        ):
            state["vor_status"] = "superseded_by_vor"
            state["superseded_by_doi"] = sup or state.get("superseded_by_doi")
            state["observed_via"] = "online"
            changed += 1
    return changed


def _is_superseded(state: dict[str, Any] | None) -> bool:
    if not state:
        return False
    return state.get("vor_status") == "superseded_by_vor" or bool(state.get("superseded_by_doi"))


def classify_delta(prev: dict[str, Any] | None, cur: dict[str, Any]) -> list[str]:
    """Classify status transitions; ``prev=None`` compares against an implicit clean baseline."""
    p_ret = str(prev.get("retraction_status") or "unchecked") if prev else "clean"
    c_ret = str(cur.get("retraction_status") or "unchecked")
    codes: list[str] = []
    if c_ret == "retracted" and p_ret != "retracted":
        codes.append(RETRACTED_NEW)
    if c_ret == "expression_of_concern" and p_ret != "expression_of_concern":
        codes.append(EOC_NEW)
    if c_ret in {"clean", "corrected_notice"} and p_ret in {"retracted", "expression_of_concern"}:
        codes.append(REINSTATED)
    if c_ret == "corrected_notice":
        prev_notice = prev.get("retraction_doi") if prev else None
        cur_notice = cur.get("retraction_doi")
        if p_ret != "corrected_notice" or (
            prev_notice and cur_notice and prev_notice != cur_notice
        ):
            codes.append(CORRECTION_NEW)
    if _is_superseded(cur):
        cur_sup = cur.get("superseded_by_doi")
        prev_sup = prev.get("superseded_by_doi") if prev else None
        if not _is_superseded(prev) or (cur_sup and cur_sup != prev_sup):
            codes.append(VOR_PUBLISHED)
    return codes


def _carry_sticky_overlay(
    prev: dict[str, Any] | None,
    cur: dict[str, Any],
    *,
    overlays_run: set[str],
) -> None:
    """Keep stricter overlay-observed statuses when that overlay did not run this time."""
    if not prev:
        return
    via = str(prev.get("observed_via") or "catalog")
    if via == "catalog" or via in overlays_run:
        return
    if _status_rank(prev.get("retraction_status")) > _status_rank(cur.get("retraction_status")):
        for key in ("retraction_status", "retraction_doi", "retraction_date", "retraction_source"):
            cur[key] = prev.get(key)
        cur["observed_via"] = via


def load_snapshot(ws: Workspace) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Load ``state/living_watch_snapshot.json``; malformed snapshots reset with a warning."""
    path = ws.root / SNAPSHOT_RELPATH
    if not path.is_file():
        return None, []
    try:
        raw = read_json(path)
    except (OSError, ValueError) as exc:
        return None, [
            {
                "code": "LIVING_WATCH_SNAPSHOT_RESET",
                "message": f"Unreadable living-watch snapshot was reset: {type(exc).__name__}.",
                "remediation": "A fresh baseline snapshot has been written.",
            }
        ]
    if (
        not isinstance(raw, dict)
        or raw.get("snapshot_kind") != SNAPSHOT_KIND
        or not isinstance(raw.get("sources"), dict)
    ):
        return None, [
            {
                "code": "LIVING_WATCH_SNAPSHOT_RESET",
                "message": "Living-watch snapshot had an unexpected structure and was reset.",
                "remediation": "A fresh baseline snapshot has been written.",
            }
        ]
    return raw, []


def build_snapshot(
    states: dict[str, dict[str, Any]],
    *,
    previous: dict[str, Any] | None,
    catalog_sha256: str | None,
) -> dict[str, Any]:
    """Build the PII-free snapshot document (statuses only, deterministic key order)."""
    now = utc_now_iso()
    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_kind": SNAPSHOT_KIND,
        "privacy": (
            "PII-free: source IDs, DOIs, statuses, and dates only "
            "(no titles, author names, notice reasons, or emails)."
        ),
        "created_at": (previous or {}).get("created_at") or now,
        "updated_at": now,
        "run_count": int((previous or {}).get("run_count") or 0) + 1,
        "catalog_sha256": catalog_sha256,
        "sources": {
            sid: {key: states[sid].get(key) for key in _SNAPSHOT_FIELDS}
            for sid in sorted(states)
        },
    }


# ---------------------------------------------------------------------------
# Remediation text
# ---------------------------------------------------------------------------


def _remediation_for(code: str, *, citekey: str, state: dict[str, Any]) -> str:
    doi = state.get("doi") or "<doi>"
    notice = state.get("retraction_doi")
    notice_txt = f" (notice DOI {notice})" if notice else ""
    if code in {RETRACTED_NEW, RETRACTED_UNRESOLVED}:
        if state.get("allow_retracted_as_subject"):
            return (
                f"{citekey} is retracted{notice_txt} but allowed as a meta-research subject; "
                "state the retraction explicitly wherever it is discussed."
            )
        return (
            f"Remove or rewrite every sentence relying on retracted source {citekey}{notice_txt}; "
            "re-ground affected claims on valid evidence, then re-run 'ri check living-watch' "
            "and 'ri check gates'. Only for meta-research on the retraction itself use "
            f"'ri verify source --doi {doi} --save <id> --allow-retracted-as-subject'."
        )
    if code == EOC_NEW:
        return (
            f"Add an explicit Expression-of-Concern caveat for {citekey}{notice_txt}, prefer "
            "corroborating sources, and avoid sole reliance on it for key claims."
        )
    if code == CORRECTION_NEW:
        return (
            f"Re-verify every number, table value, and effect size taken from {citekey} against "
            f"the published correction{notice_txt}; then run 'ri check claim-drift'."
        )
    if code == VOR_PUBLISHED:
        vor = state.get("superseded_by_doi") or "<vor-doi>"
        return (
            f"Preprint {citekey} now has a Version of Record ({vor}): re-ingest the VoR, "
            "re-anchor evidence spans, update the citation, then run 'ri check claim-drift'."
        )
    if code == REINSTATED:
        return f"{citekey} was reinstated; review whether earlier removals can be restored."
    return f"Review the flagged status of {citekey} before submission."


def _claim_remediation(impact: str, claim_id: str) -> str:
    if impact == CLAIM_COLLAPSED:
        return (
            f"Claim {claim_id} has no valid supporting evidence left: delete it from drafts or "
            "re-ground it on new verified evidence before submission."
        )
    if impact == CLAIM_DEGRADED:
        return (
            f"Claim {claim_id} lost part of its support: weaken the wording, cite the remaining "
            "valid evidence, and re-run 'ri audit prepare-entailment'."
        )
    if impact == CLAIM_REVERIFY_NUMBERS:
        return (
            f"Re-check numbers in claim {claim_id} against the corrected / Version-of-Record "
            "source, then run 'ri check claim-drift'."
        )
    if impact == CLAIM_SUBJECT_EXEMPT:
        return f"Claim {claim_id} cites a retraction studied as subject; keep explicit disclosure."
    return f"Claim {claim_id} depends on a reinstated source; no action required."


# ---------------------------------------------------------------------------
# Hops 2-5
# ---------------------------------------------------------------------------


def _collect_graph_hits(graph: Any, affected_ids: set[str]) -> dict[str, list[dict[str, Any]]]:
    hits: dict[str, list[dict[str, Any]]] = {"edges": [], "gaps": [], "themes": []}
    if not isinstance(graph, dict) or not affected_ids:
        return hits

    def _walk_strings(value: Any, depth: int = 0, *, scan_prose: bool = False) -> set[str]:
        found: set[str] = set()
        if depth > 8:
            return found
        if isinstance(value, str):
            if value in affected_ids:
                found.add(value)
            if scan_prose:
                for tok in _ID_TOKEN_RE.findall(value):
                    if tok in affected_ids:
                        found.add(tok)
        elif isinstance(value, dict):
            for item in value.values():
                found |= _walk_strings(item, depth + 1, scan_prose=scan_prose)
        elif isinstance(value, list):
            for item in value:
                found |= _walk_strings(item, depth + 1, scan_prose=scan_prose)
        return found

    for edge in graph.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        matched = _walk_strings(
            [edge.get("from_id"), edge.get("to_id"), edge.get("evidence_ids") or []]
        )
        if matched:
            hits["edges"].append(
                {
                    "edge_id": str(edge.get("edge_id") or ""),
                    "relation": str(edge.get("relation") or ""),
                    "from_id": str(edge.get("from_id") or ""),
                    "to_id": str(edge.get("to_id") or ""),
                    "matched_ids": sorted(matched),
                }
            )
    for gap in graph.get("gaps") or []:
        if not isinstance(gap, dict):
            continue
        matched = _walk_strings(gap.get("supporting_evidence_ids") or [])
        if matched:
            hits["gaps"].append(
                {
                    "gap_id": str(gap.get("gap_id") or ""),
                    "priority": str(gap.get("priority") or ""),
                    "matched_ids": sorted(matched),
                }
            )
    for idx, theme in enumerate(graph.get("themes") or []):
        if not isinstance(theme, dict):
            continue
        matched = _walk_strings(theme, scan_prose=True)
        if matched:
            label = theme.get("theme_id") or theme.get("id") or theme.get("label") or f"#{idx}"
            hits["themes"].append({"theme": str(label)[:120], "matched_ids": sorted(matched)})
    return hits


def _is_generated_report(path: Path, text: str | None = None) -> bool:
    if path.name.lower() in _GENERATED_REPORT_FILENAMES:
        return True
    if text is None:
        try:
            with path.open("rb") as fh:
                head = fh.read(256).decode("utf-8-sig", errors="ignore")
        except OSError:
            return False
    else:
        head = text.lstrip("\ufeff")[:256]
    return head.lstrip().startswith(GENERATED_REPORT_MARKER)


def _iter_output_docs(ws: Workspace) -> list[Path]:
    if not ws.outputs_dir.is_dir():
        return []
    docs: list[Path] = []
    for path in sorted(ws.outputs_dir.rglob("*.md")):
        try:
            if path.is_file() and path.stat().st_size <= _MAX_OUTPUT_BYTES:
                docs.append(path)
        except OSError:
            continue
    return docs


def _heading_title(line: str) -> str | None:
    stripped = line.strip()
    if not stripped.startswith("#"):
        return None
    level = len(stripped) - len(stripped.lstrip("#"))
    if level > 6 or len(stripped) == level or stripped[level] not in " \t":
        return None
    title = stripped[level:].strip().rstrip("#").strip()
    return title or None


def _scan_outputs(
    ws: Workspace,
    *,
    affected_claims: dict[str, str],
    traced_evidence: dict[str, str],
    citekeys: dict[str, str],
    dois: dict[str, str],
    author_years: dict[tuple[str, str], str],
    exclude: set[Path],
) -> list[dict[str, Any]]:
    """Return manuscript hits as ``{file, line, section, match_kind, token, ...}`` dicts."""
    hits: list[dict[str, Any]] = []
    for doc in _iter_output_docs(ws):
        if doc.resolve() in exclude or _is_generated_report(doc):
            continue
        try:
            text = read_text_utf8(doc)
        except (OSError, UnicodeDecodeError):
            continue
        if _is_generated_report(doc, text):
            continue
        rel = _rel_posix(ws, doc)
        section = "(document start)"
        in_fence = False
        seen: set[tuple[int, str, str]] = set()
        for line_no, raw_line in enumerate(text.split("\n"), start=1):
            if _FENCE_RE.match(raw_line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            title = _heading_title(raw_line)
            if title is not None:
                section = title[:200]
                continue
            line = raw_line[:_MAX_LINE_SCAN_CHARS]
            found: list[tuple[str, str, str | None, str | None]] = []
            for m in _ANCHOR_RE.finditer(line):
                for tok in re.split(r"[\s,;]+", m.group(1)):
                    cid = tok.strip().lower()
                    if cid in affected_claims:
                        found.append(("claim_anchor", cid, affected_claims[cid], cid))
            for m in _ID_TOKEN_RE.finditer(line):
                tok = m.group(1)
                if tok in affected_claims:
                    found.append(("claim_id", tok, affected_claims[tok], tok))
                elif tok in traced_evidence:
                    found.append(("evidence_id", tok, traced_evidence[tok], None))
            for m in _CITEKEY_RE.finditer(line):
                key = m.group(1)
                if key in citekeys:
                    found.append(("citekey", "@" + key, citekeys[key], None))
            for m in _DOI_RE.finditer(line):
                norm = normalize_doi(m.group(1))
                if norm and norm in dois:
                    found.append(("doi", norm, dois[norm], None))
            if author_years and "(" in line:
                for key, year in extract_citations(line):
                    sid = author_years.get((key, year)) or author_years.get((key, year[:4]))
                    if sid:
                        found.append(("author_year", f"{key} ({year})", sid, None))
            for kind, token, sid, claim_id in found:
                dedupe = (line_no, sid or "", claim_id or "")
                if dedupe in seen:
                    continue
                seen.add(dedupe)
                hits.append(
                    {
                        "file": rel,
                        "line": line_no,
                        "section": section,
                        "match_kind": kind,
                        "token": token,
                        "source_id": sid,
                        "claim_id": claim_id,
                    }
                )
    return hits


# ---------------------------------------------------------------------------
# PRISMA-LSR report
# ---------------------------------------------------------------------------


def _md_cell(value: Any) -> str:
    text = "-" if value is None or value == "" else str(value)
    return text.replace("|", "\\|").replace("\n", " ")[:240]


def _md_table(headers: list[str], rows: Iterable[Iterable[Any]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    body = ["| " + " | ".join(_md_cell(c) for c in row) + " |" for row in rows]
    return [*lines, *(body or ["| " + " | ".join("-" for _ in headers) + " |"])]


def render_report_md(result: dict[str, Any]) -> str:
    """Render a PRISMA-LSR living-surveillance impact report (pure LF Markdown)."""
    deltas = result["deltas"]
    impact = result["impact"]
    counters = result["counters"]
    status = "BLOCKED (exit 4)" if not result["ok"] else "PASS (exit 0)"
    lines: list[str] = [
        GENERATED_REPORT_MARKER,
        "# Living Evidence Watch Report (PRISMA-LSR)",
        "",
        f"- Generated: {result['generated_at']}",
        f"- Workspace: {result.get('workspace_id') or '-'}",
        f"- Surveillance mode: {result['mode']}"
        + (" + Retraction Watch overlay" if result["sync_retractions"] else ""),
        f"- Baseline run: {'yes' if result['baseline_run'] else 'no'}"
        f" (snapshot run #{result['snapshot_run_count']})",
        f"- Strict mode: {'yes' if result['strict'] else 'no'}",
        f"- Gate outcome: {status}",
        "",
        "## 1. Surveillance Summary",
        "",
        *_md_table(
            ["Metric", "Count"],
            [
                ["Sources checked", counters["sources_checked"]],
                ["Status changes / flags", counters["deltas"]],
                ["Blocking findings", counters["blocking"]],
                ["Evidence units affected", counters["evidence_affected"]],
                ["Claims collapsed", counters["claims_collapsed"]],
                ["Claims degraded", counters["claims_degraded"]],
                ["Claims needing number re-verification", counters["claims_reverify"]],
                ["Synthesis graph elements affected", counters["graph_elements"]],
                ["Manuscript locations", counters["output_locations"]],
            ],
        ),
        "",
        "## 2. Source Status Changes (Hop 1)",
        "",
        *_md_table(
            ["Code", "Severity", "Source", "Previous", "Current", "Notice DOI", "Exempt"],
            [
                [
                    d["code"],
                    d["severity"],
                    d["citekey"] or d["source_id"],
                    d["previous_status"],
                    d["current_status"],
                    d["retraction_doi"],
                    "yes" if d["exempted"] else "no",
                ]
                for d in deltas
            ],
        ),
        "",
        "## 3. Evidence Impact (Hop 2)",
        "",
        *_md_table(
            ["Evidence", "Source", "Trigger"],
            [[e["evidence_id"], e["source_id"], ", ".join(e["codes"])] for e in impact["evidence"]],
        ),
        "",
        "## 4. Claim Impact (Hop 3)",
        "",
        *_md_table(
            ["Claim", "Impact", "Lost evidence", "Remaining support"],
            [
                [
                    c["claim_id"],
                    c["impact"],
                    ", ".join(c["lost_evidence_ids"]) or "-",
                    ", ".join(c["remaining_supporting_evidence_ids"]) or "none",
                ]
                for c in impact["claims"]
            ],
        ),
        "",
        "## 5. Synthesis Graph Impact (Hop 4)",
        "",
        *_md_table(
            ["Element", "Kind", "Matched IDs"],
            [
                *[[e["edge_id"], f"edge {e['relation']}", ", ".join(e["matched_ids"])]
                  for e in impact["synthesis_graph"]["edges"]],
                *[[g["gap_id"], f"gap ({g['priority']})", ", ".join(g["matched_ids"])]
                  for g in impact["synthesis_graph"]["gaps"]],
                *[[t["theme"], "theme", ", ".join(t["matched_ids"])]
                  for t in impact["synthesis_graph"]["themes"]],
            ],
        ),
        "",
        "## 6. Manuscript Locations (Hop 5)",
        "",
        *_md_table(
            ["File", "Line", "Section", "Match", "Token"],
            [
                [o["file"], o["line"], o["section"], o["match_kind"], o["token"]]
                for o in impact["outputs"]
            ],
        ),
        "",
        "## 7. Remediation Checklist",
        "",
    ]
    actions: list[str] = []
    for d in deltas:
        actions.append(f"- [ ] {d['code']} {d['citekey'] or d['source_id']}: {d['remediation']}")
    for c in impact["claims"]:
        actions.append(f"- [ ] {c['impact']} {c['claim_id']}: {c['remediation']}")
    for o in impact["outputs"]:
        actions.append(f"- [ ] {o['file']}:{o['line']} ({o['section']}): {o['remediation']}")
    lines.extend(actions or ["- [x] No action required in this surveillance cycle."])
    lines.extend(
        [
            "",
            "## 8. Methods Note",
            "",
            "Living surveillance compared the current source catalog against the previous "
            "PII-free snapshot (state/living_watch_snapshot.json), following PRISMA-LSR "
            "reporting of update cycles. Status changes were traced deterministically through "
            "evidence, claims, the synthesis graph, and manuscript drafts without any LLM calls."
            + (
                " Retraction Watch data are used under Crossref's open attribution terms."
                if result["sync_retractions"]
                else ""
            ),
            "",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def resolve_report_path(ws: Workspace, report_md: Path | str) -> Path:
    """Confine ``--report-md`` inside the workspace; raise ``LivingWatchError`` otherwise."""
    raw = Path(report_md)
    candidate: Path | str = raw
    if not raw.is_absolute():
        cwd_candidate = (Path.cwd() / raw).resolve()
        try:
            cwd_candidate.relative_to(ws.root.resolve())
            candidate = cwd_candidate
        except ValueError:
            candidate = raw
    try:
        target = resolve_safe_path(ws.root, candidate)
    except (PathEscapeError, ValueError, OSError) as exc:
        raise LivingWatchError(
            f"--report-md must stay inside the workspace: {exc}", code="REPORT_PATH_ESCAPE"
        ) from exc
    if target.suffix.lower() != ".md":
        raise LivingWatchError("--report-md must end with '.md'.", code="REPORT_PATH_INVALID")
    return target


def run_living_watch(
    ws: Workspace,
    *,
    strict: bool = False,
    all_flagged: bool = False,
    sync_retractions: bool = False,
    online: bool = False,
    report_md: Path | str | None = None,
    http: Any = None,
    record_provenance: bool = True,
) -> dict[str, Any]:
    """Run the living-watch delta classifier + 5-hop impact tracer and persist the snapshot."""
    report_path = resolve_report_path(ws, report_md) if report_md is not None else None
    warnings: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    info: list[dict[str, Any]] = []

    sources_list = _load_catalog_sources(ws)
    sources = {s["source_id"]: s for s in sources_list}
    states = {sid: source_state(src) for sid, src in sources.items()}
    catalog_sha = (
        hashlib.sha256(ws.catalog_path.read_bytes()).hexdigest()
        if ws.catalog_path.is_file()
        else None
    )

    overlays_run: set[str] = set()
    rw_index: Any = None
    if sync_retractions:
        from research_intel.verify.retraction import (
            load_retraction_watch_cache,
            sync_retraction_watch,
        )

        if online:
            try:
                sync_retraction_watch(ws, http=http)
            except Exception as exc:  # noqa: BLE001 - keep cached data on download failure
                warnings.append(
                    {
                        "code": "RETRACTION_SYNC_FAILED",
                        "message": redact_secrets(f"Retraction Watch download failed: {exc}")[
                            :400
                        ],
                        "remediation": "Falling back to the existing offline cache, if any.",
                    }
                )
        rw_index = load_retraction_watch_cache(ws)
        if rw_index is None:
            warnings.append(
                {
                    "code": "RETRACTION_CACHE_MISSING",
                    "message": "No offline Retraction Watch cache found; overlay skipped.",
                    "remediation": (
                        "Import a CSV with 'ri verify retractions --csv FILE' or rerun with "
                        "'--online --sync-retractions'."
                    ),
                }
            )
        else:
            _overlay_retraction_watch(states, sources, rw_index)
            overlays_run.add("retraction_watch_cache")
    if online:
        _overlay_online(states, sources, rw_index=rw_index, http=http, warnings=warnings)
        overlays_run.add("online")

    snapshot, snap_warnings = load_snapshot(ws)
    warnings.extend(snap_warnings)
    baseline_run = snapshot is None
    prev_sources: dict[str, Any] = snapshot["sources"] if snapshot else {}

    # --- Hop 1: per-source delta classification -------------------------------------
    delta_codes: dict[str, list[str]] = {}
    for sid in sorted(states):
        prev = prev_sources.get(sid) if isinstance(prev_sources.get(sid), dict) else None
        _carry_sticky_overlay(prev, states[sid], overlays_run=overlays_run)
        codes = classify_delta(prev, states[sid])
        if codes:
            delta_codes[sid] = codes

    def _is_blocking_retraction(sid: str) -> bool:
        st = states[sid]
        return st["retraction_status"] == "retracted" and not st["allow_retracted_as_subject"]

    persisting_candidates: set[str] = set()
    for sid, st in states.items():
        if sid in delta_codes:
            continue
        if _is_blocking_retraction(sid) or (
            all_flagged and (st["retraction_status"] in _FLAGGED_STATUSES or _is_superseded(st))
        ):
            persisting_candidates.add(sid)

    traced: set[str] = set(delta_codes) | persisting_candidates

    # --- Hop 2: evidence ---------------------------------------------------------------
    evidence_rows = read_jsonl(ws.evidence_path)
    ev_source: dict[str, str] = {}
    for row in evidence_rows:
        eid, sid = row.get("evidence_id"), row.get("source_id")
        if isinstance(eid, str) and isinstance(sid, str):
            ev_source[eid] = sid
    invalid_sources = {sid for sid in states if _is_blocking_retraction(sid)}

    # --- Hop 3: claims -----------------------------------------------------------------
    claim_rows = read_jsonl(ws.claims_path)
    claims_by_source: dict[str, set[str]] = {}
    claim_links: dict[str, list[tuple[str, str]]] = {}
    for row in claim_rows:
        cid = row.get("claim_id")
        if not isinstance(cid, str):
            continue
        links: list[tuple[str, str]] = []
        for link in row.get("evidence_links") or []:
            if isinstance(link, dict) and isinstance(link.get("evidence_id"), str):
                eid = link["evidence_id"]
                links.append((eid, str(link.get("relation") or "supports")))
                sid = ev_source.get(eid)
                if sid:
                    claims_by_source.setdefault(sid, set()).add(cid)
        claim_links[cid] = links

    citekey_of = {sid: str(sources[sid].get("citekey") or sid) for sid in sources}

    def _source_hop5_maps(
        sids: Iterable[str],
    ) -> tuple[dict[str, str], dict[str, str], dict[tuple[str, str], str]]:
        ck: dict[str, str] = {}
        dmap: dict[str, str] = {}
        ay: dict[tuple[str, str], str] = {}
        for sid in sids:
            src = sources[sid]
            if isinstance(src.get("citekey"), str):
                ck[src["citekey"]] = sid
            if states[sid].get("doi"):
                dmap[states[sid]["doi"]] = sid
            csl = src.get("csl") if isinstance(src.get("csl"), dict) else {}
            key, year = _first_author_key(csl), _issued_year(csl)
            if key and year:
                ay[(key, year)] = sid
        return ck, dmap, ay

    # Persisting retractions only stay blocking while dependents (claims/outputs) remain.
    exclude_docs: set[Path] = {report_path.resolve()} if report_path is not None else set()
    if persisting_candidates:
        ck, dmap, ay = _source_hop5_maps(persisting_candidates)
        probe_hits = _scan_outputs(
            ws,
            affected_claims={},
            traced_evidence={},
            citekeys=ck,
            dois=dmap,
            author_years=ay,
            exclude=exclude_docs,
        )
        with_output_refs = {h["source_id"] for h in probe_hits}
        for sid in sorted(persisting_candidates):
            has_dependents = bool(claims_by_source.get(sid)) or sid in with_output_refs
            if _is_blocking_retraction(sid) and has_dependents:
                delta_codes[sid] = [RETRACTED_UNRESOLVED]
            elif all_flagged:
                delta_codes[sid] = [FLAGGED_PERSISTING]
            else:
                traced.discard(sid)

    traced = set(delta_codes)

    deltas: list[dict[str, Any]] = []
    blocking_count = 0
    for sid in sorted(delta_codes):
        st = states[sid]
        prev = prev_sources.get(sid) if isinstance(prev_sources.get(sid), dict) else None
        exempt = bool(st["allow_retracted_as_subject"]) and st["retraction_status"] == "retracted"
        for code in delta_codes[sid]:
            if code == FLAGGED_PERSISTING:
                severity = "HIGH" if st["retraction_status"] == "expression_of_concern" else "LOW"
            else:
                severity = DELTA_SEVERITY[code]
            if code in {RETRACTED_NEW, RETRACTED_UNRESOLVED} and exempt:
                severity = "INFO"
            blocking = (code in {RETRACTED_NEW, RETRACTED_UNRESOLVED} and not exempt) or (
                strict and code in {EOC_NEW, VOR_PUBLISHED}
            )
            blocking_count += int(blocking)
            remediation = _remediation_for(code, citekey=citekey_of[sid], state=st)
            entry = {
                "code": code,
                "severity": severity,
                "blocking": blocking,
                "is_new": code not in {RETRACTED_UNRESOLVED, FLAGGED_PERSISTING},
                "exempted": exempt,
                "source_id": sid,
                "citekey": citekey_of[sid],
                "doi": st.get("doi"),
                "previous_status": (prev or {}).get("retraction_status")
                if prev
                else ("(baseline)" if baseline_run else "(new source)"),
                "current_status": st["retraction_status"],
                "previous_vor_status": (prev or {}).get("vor_status") if prev else None,
                "current_vor_status": st.get("vor_status"),
                "superseded_by_doi": st.get("superseded_by_doi"),
                "retraction_doi": st.get("retraction_doi"),
                "retraction_date": st.get("retraction_date"),
                "retraction_source": st.get("retraction_source"),
                "observed_via": st.get("observed_via"),
                "message": (
                    f"{code} for {citekey_of[sid]} ({sid}): "
                    f"{(prev or {}).get('retraction_status', 'baseline')} -> "
                    f"{st['retraction_status']}"
                    + (f"; VoR {st.get('superseded_by_doi')}" if code == VOR_PUBLISHED else "")
                    + ("; allowed as meta-research subject" if exempt else "")
                ),
                "remediation": remediation,
            }
            deltas.append(entry)
            msg = {
                "code": code,
                "message": entry["message"],
                "source_id": sid,
                "remediation": remediation,
                "severity": severity,
            }
            if blocking:
                errors.append(msg)
            elif severity == "INFO":
                info.append(msg)
            else:
                warnings.append(msg)

    # Hop 2 result
    traced_evidence: dict[str, str] = {
        eid: sid for eid, sid in sorted(ev_source.items()) if sid in traced
    }
    evidence_impact = [
        {"evidence_id": eid, "source_id": sid, "codes": list(delta_codes[sid])}
        for eid, sid in traced_evidence.items()
    ]

    # Hop 3 result
    claims_impact: list[dict[str, Any]] = []
    for cid in sorted(claim_links):
        links = claim_links[cid]
        touched = sorted({ev_source[e] for e, _ in links if ev_source.get(e) in traced})
        if not touched:
            continue
        supporting = [e for e, rel in links if rel == "supports"]
        lost = [e for e in supporting if ev_source.get(e) in invalid_sources]
        remaining = [
            e for e in supporting if e in ev_source and ev_source[e] not in invalid_sources
        ]
        codes_here = sorted({c for sid in touched for c in delta_codes[sid]})
        impact = CLAIM_REINSTATED
        for sid in touched:
            st = states[sid]
            if sid in invalid_sources:
                cand = CLAIM_COLLAPSED if not remaining else CLAIM_DEGRADED
            elif st["retraction_status"] == "expression_of_concern":
                cand = CLAIM_DEGRADED
            elif st["retraction_status"] == "corrected_notice" or _is_superseded(st):
                cand = CLAIM_REVERIFY_NUMBERS
            elif st["retraction_status"] == "retracted":
                cand = CLAIM_SUBJECT_EXEMPT
            else:
                cand = CLAIM_REINSTATED
            if _CLAIM_RANK[cand] > _CLAIM_RANK[impact]:
                impact = cand
        entry = {
            "claim_id": cid,
            "impact": impact,
            "severity": CLAIM_SEVERITY[impact],
            "source_ids": touched,
            "delta_codes": codes_here,
            "lost_evidence_ids": sorted(lost),
            "remaining_supporting_evidence_ids": sorted(remaining),
            "remediation": _claim_remediation(impact, cid),
        }
        claims_impact.append(entry)
        msg = {
            "code": impact,
            "message": f"{impact}: claim {cid} via {', '.join(touched)} ({', '.join(codes_here)}).",
            "remediation": entry["remediation"],
            "severity": entry["severity"],
            "claim_id": cid,
        }
        if impact == CLAIM_COLLAPSED:
            errors.append(msg)
        elif entry["severity"] == "INFO":
            info.append(msg)
        else:
            warnings.append(msg)

    affected_claims = {c["claim_id"]: c["source_ids"][0] for c in claims_impact}
    claim_impact_of = {c["claim_id"]: c["impact"] for c in claims_impact}

    # Hop 4
    graph_path = ws.knowledge_dir / "synthesis_graph.json"
    graph: Any = None
    if graph_path.is_file():
        try:
            graph = read_json(graph_path)
        except (OSError, ValueError):
            warnings.append(
                {
                    "code": "SYNTHESIS_GRAPH_UNREADABLE",
                    "message": "knowledge/synthesis_graph.json could not be parsed; hop 4 skipped.",
                    "remediation": "Repair the graph with 'ri synthesis' and re-run.",
                }
            )
    graph_hits = _collect_graph_hits(graph, set(affected_claims) | set(traced_evidence))

    # Hop 5
    ck, dmap, ay = _source_hop5_maps(traced)
    output_hits = _scan_outputs(
        ws,
        affected_claims=affected_claims,
        traced_evidence=traced_evidence,
        citekeys=ck,
        dois=dmap,
        author_years=ay,
        exclude=exclude_docs,
    )
    worst_code: dict[str, str] = {}
    for sid, codes in delta_codes.items():
        worst_code[sid] = max(codes, key=lambda c: _SEVERITY_RANK.get(DELTA_SEVERITY.get(c, "LOW")))
    for hit in output_hits:
        sid = hit["source_id"]
        cid = hit.get("claim_id")
        if cid and claim_impact_of.get(cid) in {CLAIM_COLLAPSED, CLAIM_DEGRADED}:
            hit["remediation"] = (
                f"Line {hit['line']} in section '{hit['section']}' relies on "
                + _claim_remediation(claim_impact_of[cid], cid)
            )
        else:
            hit["remediation"] = (
                f"Line {hit['line']} in section '{hit['section']}': "
                + _remediation_for(worst_code.get(sid, ""), citekey=citekey_of.get(sid, sid),
                                   state=states.get(sid, {}))
            )
        hit["delta_code"] = worst_code.get(sid)

    ok = blocking_count == 0 and not errors
    exit_code = ExitCode.OK if ok else ExitCode.GATE_BLOCKED

    # Persist the PII-free snapshot atomically (also after blocking runs: blocking persists
    # through RETRACTED_UNRESOLVED while dependents remain).
    snapshot_doc = build_snapshot(states, previous=snapshot, catalog_sha256=catalog_sha)
    snapshot_text = json.dumps(snapshot_doc, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(ws.root / SNAPSHOT_RELPATH, snapshot_text)

    ws_id: str | None = None
    try:
        ws_id = ws.load_config().workspace_id
    except Exception:  # noqa: BLE001
        ws_id = None

    counters = {
        "sources_checked": len(states),
        "deltas": len(deltas),
        "blocking": blocking_count,
        "evidence_affected": len(evidence_impact),
        "claims_collapsed": sum(1 for c in claims_impact if c["impact"] == CLAIM_COLLAPSED),
        "claims_degraded": sum(1 for c in claims_impact if c["impact"] == CLAIM_DEGRADED),
        "claims_reverify": sum(1 for c in claims_impact if c["impact"] == CLAIM_REVERIFY_NUMBERS),
        "graph_elements": sum(len(v) for v in graph_hits.values()),
        "output_locations": len(output_hits),
    }
    by_code: dict[str, int] = {}
    for d in deltas:
        by_code[d["code"]] = by_code.get(d["code"], 0) + 1
    counters["by_code"] = by_code

    result: dict[str, Any] = {
        "ok": ok,
        "exit_code": int(exit_code),
        "generated_at": utc_now_iso(),
        "workspace_id": ws_id,
        "mode": "online" if online else "offline",
        "sync_retractions": bool(sync_retractions),
        "strict": bool(strict),
        "all_flagged": bool(all_flagged),
        "baseline_run": baseline_run,
        "snapshot_path": SNAPSHOT_RELPATH,
        "snapshot_run_count": snapshot_doc["run_count"],
        "snapshot_sha256": _sha256_text(snapshot_text),
        "deltas": deltas,
        "impact": {
            "evidence": evidence_impact,
            "claims": claims_impact,
            "synthesis_graph": graph_hits,
            "outputs": output_hits,
        },
        "counters": counters,
        "errors": errors,
        "warnings": warnings,
        "info": info,
        "report_md": None,
        "provenance_event_id": None,
    }

    if report_path is not None:
        atomic_write_text(report_path, render_report_md(result))
        result["report_md"] = _rel_posix(ws, report_path)

    if record_provenance:
        from research_intel.core.provenance import record_event

        params = {
            "strict": bool(strict),
            "all_flagged": bool(all_flagged),
            "sync_retractions": bool(sync_retractions),
            "online": bool(online),
            "report_md": result["report_md"],
        }
        generated = [SNAPSHOT_RELPATH] + ([result["report_md"]] if result["report_md"] else [])
        event = record_event(
            ws,
            activity_type="living_watch_check",
            tool_name=TOOL_NAME,
            used_entity_ids=sorted(traced)[:200],
            generated_entity_ids=generated,
            parameters_sha256=_sha256_text(json.dumps(params, sort_keys=True)),
            output_sha256=result["snapshot_sha256"],
            llm_involved=False,
            disclosure_category="none",
            human_verified=False,
            summary_note=(
                f"Living watch ({result['mode']}): {len(states)} sources, {len(deltas)} deltas, "
                f"{blocking_count} blocking, {counters['claims_collapsed']} collapsed claims, "
                f"{len(output_hits)} manuscript locations."
            )[:480],
        )
        result["provenance_event_id"] = event.prov_id
    return result


__all__ = [
    "CLAIM_COLLAPSED",
    "CLAIM_DEGRADED",
    "CLAIM_REVERIFY_NUMBERS",
    "CORRECTION_NEW",
    "EOC_NEW",
    "FLAGGED_PERSISTING",
    "REINSTATED",
    "RETRACTED_NEW",
    "RETRACTED_UNRESOLVED",
    "SNAPSHOT_RELPATH",
    "VOR_PUBLISHED",
    "LivingWatchError",
    "atomic_write_text",
    "build_snapshot",
    "classify_delta",
    "load_snapshot",
    "render_report_md",
    "resolve_report_path",
    "run_living_watch",
    "source_state",
]
