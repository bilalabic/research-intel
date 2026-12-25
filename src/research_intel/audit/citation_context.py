"""4-class isolated citation context / function grounding (zero LLM calls in Layer 1).

Workflow (``ri audit prepare-citation-context`` / ``ri audit record-citation-context``):

1. ``prepare_citation_context`` scans workspace Markdown documents (or explicit ``--docs``),
   splits paragraphs into sentences using a TR/EN abbreviation-safe segmenter, extracts ``±1``
   sentence windows around every matched catalog citation, maps the enclosing Markdown heading
   to a SciCite ``section_role``, attaches ``evidence_tier`` and ``synthesis_graph`` edge
   summaries, wraps every untrusted window in ``<untrusted_source_excerpt>`` delimiters, and
   writes a SHA-256 tamper-checked packet to ``.research/citation_context/<batch_id>.json``.
2. An isolated host subagent labels each ``context_id`` with one of:
   ``supporting``, ``contrasting``, ``method_borrowed``, ``background``.
3. ``record_citation_context`` validates the payload and packet SHA-256 (tamper -> Exit 4),
   persists records to ``knowledge/citation_contexts.jsonl``, logs a privacy-scrubbed
   ``ProvenanceEvent(activity_type="citation_context_audit")``, and runs deterministic checks:
   - ``CITATION_POLARITY_CONFLICT`` (WARNING by default; ERROR + Exit 4 under ``--strict``)
   - ``METHOD_BORROWED_WITHOUT_FULLTEXT`` (WARNING on L2/L3 sources without full text)
   - ``ONE_SIDED_SYNTHESIS`` (WARNING when ``synthesis_graph.json`` has ``CONTRADICTS`` edges
     but zero ``contrasting`` citations exist).
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from research_intel.audit.entailment import wrap_untrusted_excerpt
from research_intel.core.io_utils import (
    read_json,
    read_jsonl,
    read_text_utf8,
    sha256_bytes,
    workspace_file_lock,
    write_json,
    write_jsonl,
)
from research_intel.core.provenance import record_event
from research_intel.core.security import PathEscapeError, redact_secrets, resolve_safe_path
from research_intel.core.text import fold_tr
from research_intel.core.workspace import Workspace
from research_intel.knowledge.synthesis_graph import SynthesisGraph, load_synthesis_graph
from research_intel.schemas.catalog import SourceCatalog, SourceRecord
from research_intel.schemas.citation_context import (
    CitationContextItem,
    CitationContextPacket,
    CitationContextRecord,
    CitationContextResultPayload,
    SectionRole,
)
from research_intel.schemas.claims import ClaimRecord
from research_intel.schemas.common import ExitCode, utc_now_iso
from research_intel.schemas.evidence import EvidenceUnit

CITATION_CONTEXTS_FILENAME = "citation_contexts.jsonl"

CODE_POLARITY_CONFLICT = "CITATION_POLARITY_CONFLICT"
CODE_METHOD_NO_FULLTEXT = "METHOD_BORROWED_WITHOUT_FULLTEXT"
CODE_ONE_SIDED_SYNTHESIS = "ONE_SIDED_SYNTHESIS"

GENERATED_REPORT_MARKER = "<!-- ri-generated-report -->"
_GENERATED_REPORT_FILENAMES: frozenset[str] = frozenset(
    {"ai-disclosure.md", "living-watch.md", "living-watch-report.md"}
)
_GENERATED_REPORT_PREFIXES: tuple[str, ...] = ("ai-disclosure-", "living-watch-")
_MANUSCRIPT_PROTECTED_NAMES: frozenset[str] = frozenset(
    {
        "manuscript.md",
        "paper.md",
        "draft.md",
        "proposal.md",
        "report.md",
        "thesis.md",
        "results.md",
        "systematic-review.md",
        "review-protocol.md",
        "tybs-application.md",
        "final-report.md",
        "article.md",
        "dissertation.md",
        "grant.md",
    }
)
_MANUSCRIPT_PROTECTED_DIRS: frozenset[str] = frozenset(
    {"drafts", "manuscript", "chapters", "sections", "final", "paper", "thesis", "proposal"}
)
_CLM_ANCHOR_RE = re.compile(r"<!--\s*clm\s*:\s*([^>]{1,400}?)\s*-->", re.IGNORECASE)
_CLM_ID_TOKEN_RE = re.compile(r"^clm-[a-z0-9_-]{6,64}$")
_COMMENT_ONLY_RE = re.compile(r"^(?:\s*<!--[^>]*-->\s*)+$")
_PAREN_PREFIX_STOPWORDS: frozenset[str] = frozenset(
    {"see", "cf", "bkz", "krs", "eg", "ie", "orn", "e.g", "i.e"}
)

# TR + EN abbreviations that must NOT terminate a sentence.
_ABBREV_TOKENS: frozenset[str] = frozenset(
    {
        # Turkish academic & general
        "dr",
        "prof",
        "doc",
        "doç",
        "yrd",
        "uzm",
        "ogr",
        "öğr",
        "gor",
        "gör",
        "ars",
        "arş",
        "vb",
        "vd",
        "bkz",
        "s",
        "ss",
        "syf",
        "sh",
        "no",
        "orn",
        "örn",
        "yy",
        "krs",
        "krş",
        "cev",
        "çev",
        "ed",
        "der",
        "c",
        "haz",
        "akt",
        "mad",
        "st",
        "t.c",
        # English academic & general
        "al",
        "e.g",
        "i.e",
        "etc",
        "vs",
        "cf",
        "fig",
        "figs",
        "tab",
        "eq",
        "eqs",
        "sec",
        "ch",
        "vol",
        "pp",
        "p",
        "mr",
        "mrs",
        "ms",
        "jr",
        "sr",
        "inc",
        "ltd",
        "co",
        "dept",
        "univ",
        "approx",
        "ref",
        "refs",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
    }
)

_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})[ \t]*$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_PANDOC_CITE_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z][A-Za-z0-9_:-]{2,64})")
_PAREN_CITE_RE = re.compile(
    r"\(((?:[^()]|\([^()]{0,40}\)){3,240}?(?:19|20)\d{2}[a-z]?"
    r"(?:\s*;\s*(?:[^()]|\([^()]{0,40}\)){3,240}?(?:19|20)\d{2}[a-z]?)*)\)"
)
_TR_POSS_SUFFIX = r"(?:['’][a-zçğıöşü]{1,12})?"
_NOBLE_PARTICLE = r"(?:(?:van|von|de|del|della|da|di|la|le|du|der|den|ten|ter|al|el|bin|ibn)\s+)"
_NARRATIVE_CITE_RE = re.compile(
    rf"\b((?:{_NOBLE_PARTICLE})*[A-ZÇĞİÖŞÜ][A-Za-zÇĞİÖŞÜçğıöşü-]{{1,40}}{_TR_POSS_SUFFIX}"
    rf"(?:\s+(?:et\s+al\.{_TR_POSS_SUFFIX}|vd\.{_TR_POSS_SUFFIX}"
    rf"|and\s+(?:{_NOBLE_PARTICLE})*[A-ZÇĞİÖŞÜ][A-Za-zÇĞİÖŞÜçğıöşü-]{{1,40}}{_TR_POSS_SUFFIX}"
    rf"|&\s+(?:{_NOBLE_PARTICLE})*[A-ZÇĞİÖŞÜ][A-Za-zÇĞİÖŞÜçğıöşü-]{{1,40}}{_TR_POSS_SUFFIX}"
    rf"|ve\s+(?:{_NOBLE_PARTICLE})*[A-ZÇĞİÖŞÜ][A-Za-zÇĞİÖŞÜçğıöşü-]{{1,40}}{_TR_POSS_SUFFIX}))?)"
    r"\s*\(((?:19|20)\d{2}[a-z]?)\)"
)
_TR_APOS_STRIP_RE = re.compile(r"['’][a-zçğıöşü]{1,12}$", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})[a-z]?\b")
_SENT_END_RE = re.compile(
    r'([.!?]+)(?:["\')\]]*)(?:[ \t]*<!--\s*clm\s*:[^>]{1,400}-->)*(\s+|$)',
    re.IGNORECASE,
)

_SECTION_ROLE_KEYWORDS: tuple[tuple[SectionRole, tuple[str, ...]], ...] = (
    (
        "methods",
        (
            "method",
            "methodology",
            "materials and methods",
            "experimental",
            "study design",
            "procedure",
            "yontem",
            "gerec ve yontem",
            "metodoloji",
            "arastirma modeli",
            "veri toplama",
        ),
    ),
    (
        "results",
        (
            "result",
            "finding",
            "analysis",
            "bulgu",
            "sonuclar ve bulgular",
            "deneysel sonuclar",
            "analiz",
        ),
    ),
    (
        "discussion",
        (
            "discussion",
            "limitation",
            "implication",
            "tartisma",
            "sinirlilik",
            "degerlendirme",
        ),
    ),
    (
        "conclusion",
        (
            "conclusion",
            "summary",
            "future work",
            "sonuc",
            "oneriler",
            "sonuc ve oneriler",
        ),
    ),
    (
        "background",
        (
            "background",
            "literature",
            "related work",
            "theoretical",
            "prior work",
            "literatur",
            "kuramsal",
            "arka plan",
            "ilgili calismalar",
            "kavramsal",
        ),
    ),
    (
        "introduction",
        (
            "introduction",
            "overview",
            "purpose",
            "giris",
            "amac",
            "problem durumu",
        ),
    ),
)


class CitationContextError(Exception):
    """Structured error raised during citation context preparation or recording."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "CITATION_CONTEXT_ERROR",
        exit_code: ExitCode = ExitCode.USAGE_ERROR,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.details = dict(details or {})


class CitationContextBlockedError(CitationContextError):
    """Fail-closed integrity, tamper, or strict-gate error returning Exit 4."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "CITATION_CONTEXT_BLOCKED",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, exit_code=ExitCode.GATE_BLOCKED, details=details)


# ---------------------------------------------------------------------------
# Paths & helpers
# ---------------------------------------------------------------------------


def citation_contexts_path(ws: Workspace) -> Path:
    """Return ``knowledge/citation_contexts.jsonl``."""
    return ws.knowledge_dir / CITATION_CONTEXTS_FILENAME


def citation_context_packets_dir(ws: Workspace) -> Path:
    """Return ``.research/citation_context``."""
    return ws.research_dir / "citation_context"


def load_citation_contexts(ws: Workspace) -> list[CitationContextRecord]:
    """Load and validate all persisted citation context records."""
    return [
        CitationContextRecord.model_validate(row) for row in read_jsonl(citation_contexts_path(ws))
    ]


def compute_citation_context_packet_sha256(packet: CitationContextPacket) -> str:
    """Canonical SHA-256 over every immutable packet field (excluding ``batch_sha256``)."""
    raw = json.dumps(
        packet.model_dump(mode="json", exclude={"batch_sha256"}),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return sha256_bytes(raw.encode("utf-8"))


def _generate_batch_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    return f"cctx-{stamp}-{secrets.token_hex(4)}"


def _make_context_id(doc_path: str, line_no: int, source_id: str, marker: str, idx: int) -> str:
    raw = f"{doc_path}|{line_no}|{source_id}|{marker}|{idx}".encode()
    return f"cc-{hashlib.sha256(raw).hexdigest()[:16]}"


# ---------------------------------------------------------------------------
# TR/EN abbreviation-safe sentence segmentation & SciCite section role
# ---------------------------------------------------------------------------


def infer_section_role(heading: str | None) -> SectionRole:
    """Map a TR/EN Markdown heading to a SciCite ``section_role``."""
    if not heading:
        return "other"
    norm = re.sub(r"^\s*\d+(?:\.\d+)*\.?\s*", "", fold_tr(heading, ascii_fold=True)).strip()
    if not norm:
        return "other"
    for role, needles in _SECTION_ROLE_KEYWORDS:
        if any(needle in norm for needle in needles):
            return role
    return "other"


def _is_abbreviation_boundary(text: str, dot_end: int) -> bool:
    """Return True if the period at ``text[dot_end - 1]`` belongs to an abbreviation or number."""
    # Decimal / numeric token like 0.05 or 1.2.3
    if dot_end < len(text) and text[dot_end].isdigit():
        return True
    # Extract the token immediately before the period
    start = dot_end - 1
    while start > 0 and (text[start - 1].isalpha() or text[start - 1] in "._"):
        start -= 1
    token = text[start : dot_end - 1].strip()
    if not token:
        return False
    low = token.lower()
    low_folded = fold_tr(token, ascii_fold=True)
    # Single-letter initial (e.g., "J. Cohen", "A. B. Yılmaz")
    if len(token) == 1 and token.isalpha():
        return True
    # Dotted multi-part abbreviation like "e.g.", "i.e.", "Ph.D.", "U.S.", "T.C."
    if "." in token and all(len(part) <= 3 for part in token.split(".") if part):
        return True
    if low in _ABBREV_TOKENS or low_folded in _ABBREV_TOKENS:
        return True
    # "et al." check: look back one word if token is "al"
    if low == "al":
        return True
    return False


def split_sentences(text: str) -> list[str]:
    """Split a paragraph into sentences without breaking on TR/EN academic abbreviations."""
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return []
    sentences: list[str] = []
    start = 0
    for match in _SENT_END_RE.finditer(cleaned):
        punct = match.group(1)
        punct_end = match.start(1) + len(punct)
        boundary_end = match.end()
        if punct == "." and _is_abbreviation_boundary(cleaned, punct_end):
            continue
        # Only split on whitespace or end-of-string; keep closing quotes/parens with the sentence
        piece = cleaned[start : match.start(2)].strip()
        if piece:
            sentences.append(piece)
        start = boundary_end
    tail = cleaned[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def extract_sentence_window(sentences: Sequence[str], index: int, radius: int = 1) -> str:
    """Return ``±radius`` sentences around ``index`` joined by single spaces."""
    if not sentences:
        return ""
    lo = max(0, index - radius)
    hi = min(len(sentences), index + radius + 1)
    return " ".join(sentences[lo:hi])


# ---------------------------------------------------------------------------
# Catalog matching & synthesis-graph context
# ---------------------------------------------------------------------------


def _source_author_year_index(catalog: SourceCatalog) -> tuple[
    dict[str, SourceRecord],
    dict[tuple[str, int], list[SourceRecord]],
]:
    by_citekey: dict[str, SourceRecord] = {}
    by_author_year: dict[tuple[str, int], list[SourceRecord]] = {}
    for src in catalog.sources:
        by_citekey[src.citekey.lower()] = src
        year: int | None = None
        if src.csl.issued and src.csl.issued.date_parts and src.csl.issued.date_parts[0]:
            first_y = src.csl.issued.date_parts[0][0]
            if isinstance(first_y, int):
                year = first_y
        if year is not None and src.csl.author:
            first_author = src.csl.author[0]
            surname = first_author.family or first_author.literal or ""
            surname_key = fold_tr(surname, ascii_fold=True).strip()
            if surname_key:
                bucket = by_author_year.setdefault((surname_key, year), [])
                if src not in bucket:
                    bucket.append(src)
                # Also index trailing token for compound surnames (e.g. "van der Berg" -> "berg")
                parts = surname_key.split()
                if len(parts) > 1 and parts[-1]:
                    tail_bucket = by_author_year.setdefault((parts[-1], year), [])
                    if src not in tail_bucket:
                        tail_bucket.append(src)
    return by_citekey, by_author_year


def _is_allowlisted_generated_report(path: Path) -> bool:
    name = path.name.lower()
    if name in _GENERATED_REPORT_FILENAMES:
        return True
    return name.endswith(".md") and name.startswith(_GENERATED_REPORT_PREFIXES)


def _is_protected_manuscript_path(path: Path) -> bool:
    name = path.name.lower()
    if name in _MANUSCRIPT_PROTECTED_NAMES:
        return True
    parent_parts = {p.lower() for p in path.parts[:-1]}
    return bool(parent_parts & _MANUSCRIPT_PROTECTED_DIRS)


def _is_generated_report(
    path: Path,
    text: str | None = None,
    *,
    explicit: bool = False,
) -> bool:
    """Return True for allowlisted generated reports; protect explicit/manuscript drafts."""
    if _is_allowlisted_generated_report(path):
        return True
    if explicit or _is_protected_manuscript_path(path):
        return False
    if text is None:
        try:
            with path.open("rb") as fh:
                head = fh.read(256).decode("utf-8-sig", errors="ignore")
        except OSError:
            return False
    else:
        head = text.lstrip("\ufeff")[:256]
    return head.lstrip().startswith(GENERATED_REPORT_MARKER)


def _extract_claim_anchors(text: str) -> list[str]:
    """Extract valid ``clm-...`` IDs from ``<!-- clm:... -->`` comments in ``text``."""
    out: list[str] = []
    for match in _CLM_ANCHOR_RE.finditer(text):
        for raw_tok in re.split(r"[\s,;]+", match.group(1)):
            cid = raw_tok.strip().lower()
            if _CLM_ID_TOKEN_RE.match(cid) and cid not in out:
                out.append(cid)
    return out


def _extract_citing_sentence_anchors(item: CitationContextItem) -> list[str]:
    """Extract explicit ``<!-- clm:... -->`` anchors strictly from the citing sentence."""
    raw = item.context_window
    if raw.startswith("<untrusted_source_excerpt>"):
        raw = raw[len("<untrusted_source_excerpt>") :]
    if raw.endswith("</untrusted_source_excerpt>"):
        raw = raw[: -len("</untrusted_source_excerpt>")]
    win_sents = split_sentences(raw)
    if not win_sents:
        return []

    # Attach comment-only trailing fragments (e.g. "Text (Yilmaz, 2024). <!-- clm:... -->")
    # to their immediately preceding prose sentence without merging distinct prose sentences.
    grouped: list[str] = []
    for s in win_sents:
        if _COMMENT_ONLY_RE.match(s) and grouped:
            grouped[-1] = f"{grouped[-1]} {s}"
        else:
            grouped.append(s)

    marker_low = item.cited_marker.lower()
    ck_low = f"@{item.citekey.lower()}"
    anchors: list[str] = []
    for s in grouped:
        s_low = s.lower()
        if marker_low in s_low or ck_low in s_low:
            for cid in _extract_claim_anchors(s):
                if cid not in anchors:
                    anchors.append(cid)
    return anchors


def _iter_paren_spans(sentence: str) -> list[str]:
    """Linear-time balanced scanner returning parenthetical spans supporting 1 nested level."""
    spans: list[str] = []
    stack: list[int] = []
    for idx, ch in enumerate(sentence):
        if ch == "(":
            stack.append(idx)
        elif ch == ")" and stack:
            open_idx = stack.pop()
            if len(stack) <= 1:
                inner = sentence[open_idx + 1 : idx]
                if 3 <= len(inner) <= 320:
                    spans.append(inner)
    return spans


def _clean_author_token(raw: str) -> str:
    stripped = _TR_APOS_STRIP_RE.sub("", raw.strip())
    return fold_tr(stripped, ascii_fold=True).strip()


def _match_citations_in_sentence(
    sentence: str,
    by_citekey: Mapping[str, SourceRecord],
    by_author_year: Mapping[tuple[str, int], list[SourceRecord]],
) -> list[tuple[SourceRecord, str]]:
    """Find all catalog-matched citations in ``sentence`` (preserving order, deduped per source)."""
    found: list[tuple[SourceRecord, str]] = []
    seen_sids: set[str] = set()

    def _add(src: SourceRecord, marker: str) -> None:
        if src.source_id not in seen_sids:
            seen_sids.add(src.source_id)
            found.append((src, marker[:300]))

    # 1. Pandoc-style @citekey or [@citekey]
    for m in _PANDOC_CITE_RE.finditer(sentence):
        key = m.group(1).lower()
        src = by_citekey.get(key)
        if src is not None:
            _add(src, m.group(0))

    # 2. Parenthetical (Author, 2024; ...) incl. 1 nested (...) e.g. (r(62) = 0,46; Yilmaz, 2024)
    for inner in _iter_paren_spans(sentence):
        for part in inner.split(";"):
            ym = _YEAR_RE.search(part)
            if not ym:
                continue
            year = int(ym.group(1))
            prefix = part[: ym.start()]
            tokens = re.findall(r"[A-Za-zÇĞİÖŞÜçğıöşü'’-]{2,}", prefix)
            if not tokens:
                continue
            filtered = [
                _clean_author_token(tok)
                for tok in tokens
                if _clean_author_token(tok)
                and _clean_author_token(tok) not in _PAREN_PREFIX_STOPWORDS
            ]
            if not filtered:
                filtered = [_clean_author_token(tokens[0])]
            cand_keys: list[str] = []
            # Try multi-word compound surname prefix first (e.g. "van der berg", "de la cruz")
            if len(filtered) >= 2:
                for span_len in range(min(4, len(filtered)), 1, -1):
                    compound = " ".join(filtered[:span_len])
                    if compound not in cand_keys:
                        cand_keys.append(compound)
            if filtered[0] and filtered[0] not in cand_keys:
                cand_keys.append(filtered[0])
            for author_key in cand_keys:
                matched_here = by_author_year.get((author_key, year), [])
                if matched_here:
                    for src in matched_here:
                        _add(src, f"({part.strip()})")
                    break

    # 3. Narrative Author (2024) / Yılmaz'ın (2024) / van der Berg et al. (2024)
    for m in _NARRATIVE_CITE_RE.finditer(sentence):
        author_part = m.group(1)
        year = int(m.group(2)[:4])
        # Strip trailing "et al.", "vd.", "and ...", "& ...", "ve ..."
        lead_author = re.split(
            r"\s+(?:et\s+al\.|vd\.|and\b|&|ve\b)",
            author_part,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip()
        words = [_clean_author_token(w) for w in lead_author.split() if _clean_author_token(w)]
        cand_keys = []
        if len(words) >= 2:
            cand_keys.append(" ".join(words))
        if words:
            if words[0] not in cand_keys:
                cand_keys.append(words[0])
            if words[-1] not in cand_keys:
                cand_keys.append(words[-1])
        for surname_key in cand_keys:
            matched_here = by_author_year.get((surname_key, year), [])
            if matched_here:
                for src in matched_here:
                    _add(src, m.group(0))
                break

    return found


def _build_source_synthesis_context(
    ws: Workspace,
    graph: SynthesisGraph | None,
) -> tuple[
    dict[str, dict[str, int]],
    dict[str, list[str]],
    dict[str, set[str]],
    dict[tuple[str, str], set[str]],
    list[tuple[set[str], str, set[str], str]],
]:
    """Map each ``source_id`` to directional synthesis counts, claims, and per-claim link roles."""
    evidence_to_source: dict[str, str] = {}
    for row in read_jsonl(ws.evidence_path):
        ev = EvidenceUnit.model_validate(row)
        evidence_to_source[ev.evidence_id] = ev.source_id

    claim_to_sources: dict[str, set[str]] = {}
    source_to_claims: dict[str, list[str]] = {}
    source_link_relations: dict[str, set[str]] = {}
    claim_source_relations: dict[tuple[str, str], set[str]] = {}
    for row in read_jsonl(ws.claims_path):
        claim = ClaimRecord.model_validate(row)
        sids: set[str] = set()
        for link in claim.evidence_links:
            sid = evidence_to_source.get(link.evidence_id)
            if sid:
                sids.add(sid)
                source_link_relations.setdefault(sid, set()).add(link.relation)
                claim_source_relations.setdefault((claim.claim_id, sid), set()).add(link.relation)
        claim_to_sources[claim.claim_id] = sids
        for sid in sids:
            source_to_claims.setdefault(sid, []).append(claim.claim_id)

    def _resolve_node_sids(node_id: str) -> set[str]:
        if node_id in claim_to_sources:
            return set(claim_to_sources[node_id])
        if node_id in evidence_to_source:
            return {evidence_to_source[node_id]}
        if node_id.startswith("src-"):
            return {node_id}
        return set()

    source_edge_counts: dict[str, dict[str, int]] = {}
    contradicts_edges: list[tuple[set[str], str, set[str], str]] = []
    if graph is not None:
        for edge in graph.edges:
            from_sids = _resolve_node_sids(edge.from_id)
            to_sids = _resolve_node_sids(edge.to_id)
            ev_sids = {
                evidence_to_source[eid]
                for eid in edge.evidence_ids
                if eid in evidence_to_source
            }
            if edge.relation == "CONTRADICTS":
                outgoing_sids = from_sids if from_sids else (ev_sids - to_sids)
                incoming_sids = to_sids - outgoing_sids
                contradicts_edges.append((outgoing_sids, edge.from_id, incoming_sids, edge.to_id))
                for sid in outgoing_sids:
                    counts = source_edge_counts.setdefault(sid, {})
                    counts["contradicts_outgoing"] = counts.get("contradicts_outgoing", 0) + 1
                for sid in incoming_sids:
                    counts = source_edge_counts.setdefault(sid, {})
                    counts["contradicted_by"] = counts.get("contradicted_by", 0) + 1
            else:
                involved_sids = from_sids | to_sids | ev_sids
                for sid in involved_sids:
                    counts = source_edge_counts.setdefault(sid, {})
                    counts[edge.relation] = counts.get(edge.relation, 0) + 1

    return (
        source_edge_counts,
        source_to_claims,
        source_link_relations,
        claim_source_relations,
        contradicts_edges,
    )


def _iter_markdown_paragraphs(text: str) -> list[tuple[int, str | None, str]]:
    """Yield ``(start_line_no, heading, paragraph_text)`` skipping CommonMark fenced blocks."""
    paragraphs: list[tuple[int, str | None, str]] = []
    heading: str | None = None
    in_fence = False
    fence_char = ""
    fence_len = 0
    buf: list[str] = []
    buf_start = 1

    def _flush() -> None:
        nonlocal buf
        if buf:
            joined = " ".join(ln.strip() for ln in buf if ln.strip()).strip()
            if joined:
                paragraphs.append((buf_start, heading, joined))
            buf = []

    for line_no, line in enumerate(text.splitlines(), start=1):
        if not in_fence:
            fm = _FENCE_OPEN_RE.match(line)
            if fm:
                marker, info = fm.group(1), fm.group(2)
                # CommonMark §4.5: backtick info string with backticks is inline (e.g. ```x```)
                if not (marker[0] == "`" and "`" in info):
                    _flush()
                    in_fence = True
                    fence_char, fence_len = marker[0], len(marker)
                    continue
        else:
            cm = _FENCE_CLOSE_RE.match(line)
            if cm and cm.group(1)[0] == fence_char and len(cm.group(1)) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue
        hm = _HEADING_RE.match(line)
        if hm:
            _flush()
            heading = hm.group(2).strip()
            continue
        if not line.strip():
            _flush()
            continue
        if not buf:
            buf_start = line_no
        buf.append(line)
    _flush()
    return paragraphs


def _has_existing_fulltext_file(ws: Workspace, src: SourceRecord) -> bool:
    """Return True only when ``local_pdf_path`` or ``jats_xml_path`` exists inside ``ws.root``."""
    for raw_path in (src.files.local_pdf_path, src.files.jats_xml_path):
        if not raw_path:
            continue
        try:
            resolved = resolve_safe_path(ws.root, raw_path)
        except (PathEscapeError, ValueError, OSError):
            continue
        if resolved.is_file():
            return True
    return False


def _resolve_doc_paths(ws: Workspace, docs: Sequence[str | Path] | None) -> list[Path]:
    if docs:
        resolved: list[Path] = []
        for raw in docs:
            p = Path(raw)
            candidate = p
            if not p.is_absolute():
                in_ws = ws.root / p
                candidate = in_ws if in_ws.exists() else (Path.cwd() / p)
            try:
                target = resolve_safe_path(ws.root, candidate.resolve())
            except (PathEscapeError, ValueError, OSError) as exc:
                raise CitationContextError(
                    f"Document must be inside the workspace: {raw} ({exc})",
                    code="DOC_PATH_ESCAPE",
                    details={"doc": str(raw)},
                ) from exc
            if not target.is_file():
                raise CitationContextError(
                    f"Document not found: {raw}",
                    code="DOCUMENT_NOT_FOUND",
                    details={"doc": str(raw)},
                )
            resolved.append(target)
        return resolved
    if not ws.outputs_dir.is_dir():
        return []
    return sorted(
        p for p in ws.outputs_dir.rglob("*.md") if p.is_file() and not _is_generated_report(p)
    )


# ---------------------------------------------------------------------------
# prepare-citation-context
# ---------------------------------------------------------------------------


def prepare_citation_context(
    ws: Workspace,
    *,
    docs: Sequence[str | Path] | None = None,
    batch_size: int | None = None,
) -> dict[str, Any]:
    """Extract citation windows and write a SHA-256 packet under ``.research/citation_context/``."""
    if batch_size is not None and batch_size <= 0:
        raise CitationContextError(
            "batch_size must be a positive integer.", code="INVALID_BATCH_SIZE"
        )
    config = ws.load_config()
    catalog = ws.load_catalog()
    by_citekey, by_author_year = _source_author_year_index(catalog)
    graph = load_synthesis_graph(ws)
    edge_counts, source_claims, _link_rels, _claim_src_rels, _contra_edges = (
        _build_source_synthesis_context(ws, graph)
    )

    explicit_docs = bool(docs)
    doc_paths = _resolve_doc_paths(ws, docs)
    if not doc_paths:
        raise CitationContextError(
            "No Markdown documents found to scan for citation contexts.",
            code="NO_DOCUMENTS_FOUND",
        )

    items: list[CitationContextItem] = []
    scanned_docs: list[Path] = []
    for doc_path in doc_paths:
        raw_md = read_text_utf8(doc_path)
        if _is_generated_report(doc_path, raw_md, explicit=explicit_docs):
            continue
        scanned_docs.append(doc_path)
        try:
            rel_doc = doc_path.resolve().relative_to(ws.root.resolve()).as_posix()
        except ValueError:
            rel_doc = doc_path.name
        for para_line, heading, para_text in _iter_markdown_paragraphs(raw_md):
            role = infer_section_role(heading)
            # Skip bibliography/references section so reference entries aren't treated as citations.
            if heading and any(
                tok in fold_tr(heading, ascii_fold=True)
                for tok in ("references", "bibliography", "kaynakca", "kaynaklar")
            ):
                continue
            raw_sentences = split_sentences(para_text)
            # Attach comment-only fragments immediately following a sentence without merging prose
            sentences: list[str] = []
            for s in raw_sentences:
                if _COMMENT_ONLY_RE.match(s) and sentences:
                    sentences[-1] = f"{sentences[-1]} {s}"
                else:
                    sentences.append(s)
            for sent_idx, sentence in enumerate(sentences):
                matches = _match_citations_in_sentence(sentence, by_citekey, by_author_year)
                if not matches:
                    continue
                window = extract_sentence_window(sentences, sent_idx, radius=1)
                wrapped = wrap_untrusted_excerpt(window)
                explicit_anchors = _extract_claim_anchors(sentence)
                for src, marker in matches:
                    full_text = _has_existing_fulltext_file(ws, src)
                    linked_claims = (
                        explicit_anchors
                        if explicit_anchors
                        else sorted(set(source_claims.get(src.source_id, [])))
                    )
                    ctx_id = _make_context_id(rel_doc, para_line, src.source_id, marker, sent_idx)
                    items.append(
                        CitationContextItem(
                            context_id=ctx_id,
                            doc_path=rel_doc,
                            source_id=src.source_id,
                            citekey=src.citekey,
                            cited_marker=marker,
                            line_no=para_line,
                            sentence_index=sent_idx,
                            section_heading=heading,
                            section_role=role,
                            context_window=wrapped,
                            evidence_tier=src.evidence_tier.value,
                            full_text_available=full_text,
                            synthesis_summary=dict(
                                sorted(edge_counts.get(src.source_id, {}).items())
                            ),
                            linked_claim_ids=linked_claims,
                        )
                    )

    # Deduplicate identical context_ids while preserving order
    deduped: list[CitationContextItem] = []
    seen_ids: set[str] = set()
    for item in items:
        if item.context_id not in seen_ids:
            seen_ids.add(item.context_id)
            deduped.append(item)
    if batch_size is not None:
        deduped = deduped[:batch_size]
    if not deduped:
        raise CitationContextError(
            "No catalog-matched citations found in the scanned Markdown document(s).",
            code="NO_CITATIONS_FOUND",
        )

    batch_id = _generate_batch_id()
    packet = CitationContextPacket(
        batch_id=batch_id,
        workspace_id=config.workspace_id,
        items=deduped,
    )
    digest = compute_citation_context_packet_sha256(packet)
    packet = packet.model_copy(update={"batch_sha256": digest})

    out_dir = citation_context_packets_dir(ws)
    out_dir.mkdir(parents=True, exist_ok=True)
    packet_path = resolve_safe_path(out_dir, f"{batch_id}.json")
    write_json(packet_path, packet)
    return {
        "batch_id": batch_id,
        "batch_sha256": digest,
        "rubric_version": packet.rubric_version,
        "packet_path": str(packet_path),
        "item_count": len(deduped),
        "context_ids": [it.context_id for it in deduped],
        "docs_scanned": [str(p) for p in scanned_docs],
    }


# ---------------------------------------------------------------------------
# record-citation-context + deterministic post-checks
# ---------------------------------------------------------------------------


def _run_deterministic_checks(
    ws: Workspace,
    all_records: Sequence[CitationContextRecord],
    batch_records: Sequence[CitationContextRecord],
    *,
    strict: bool,
    item_by_id: Mapping[str, CitationContextItem] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run symmetric claim-aware polarity, fulltext method-borrowed, and one-sided checks."""
    graph = load_synthesis_graph(ws)
    (
        edge_counts,
        _source_claims,
        link_rels,
        claim_src_rels,
        contradicts_edges,
    ) = _build_source_synthesis_context(ws, graph)

    warnings: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for rec in batch_records:
        # 1. CITATION_POLARITY_CONFLICT (symmetric on anchored claims; sentence-scoped anchors)
        if rec.citation_function == "supporting":
            item = item_by_id.get(rec.context_id) if item_by_id else None
            linked_claims = list(item.linked_claim_ids) if item is not None else []
            explicit_claims = (
                _extract_citing_sentence_anchors(item) if item is not None else []
            )
            src_edges = edge_counts.get(rec.source_id, {})
            src_links = link_rels.get(rec.source_id, set())

            directly_contradicts_anchored = False
            for cid in linked_claims:
                rels_on_claim = claim_src_rels.get((cid, rec.source_id), set())
                if "contradicts" in rels_on_claim:
                    directly_contradicts_anchored = True
                    break
                if "supports" not in rels_on_claim and any(
                    (rec.source_id in from_sids and to_id == cid)
                    or (rec.source_id in to_sids and from_id == cid)
                    for from_sids, from_id, to_sids, to_id in contradicts_edges
                ):
                    directly_contradicts_anchored = True
                    break

            explicitly_supports_anchored = bool(explicit_claims) and all(
                "supports" in claim_src_rels.get((cid, rec.source_id), set())
                and "contradicts" not in claim_src_rels.get((cid, rec.source_id), set())
                for cid in explicit_claims
            )

            contradicts_out = src_edges.get("contradicts_outgoing", 0)
            supports_edges = src_edges.get("SUPPORTS", 0)
            source_actively_contradicts = (
                contradicts_out > 0 and supports_edges == 0
            ) or ("contradicts" in src_links and "supports" not in src_links)

            has_polarity_conflict = directly_contradicts_anchored or (
                not explicitly_supports_anchored and source_actively_contradicts
            )
            if has_polarity_conflict:
                finding = {
                    "code": CODE_POLARITY_CONFLICT,
                    "message": (
                        f"Citation '{rec.context_id}' ({rec.citekey} in "
                        f"{rec.doc_path}:{rec.line_no}) is labeled 'supporting', but the source "
                        "actively contradicts the anchored claim or holds an unopposed outgoing "
                        "CONTRADICTS edge."
                    ),
                    "source_id": rec.source_id,
                    "context_id": rec.context_id,
                    "remediation": (
                        "Verify the citing sentence polarity or qualify the contradiction in the "
                        "manuscript and synthesis graph."
                    ),
                }
                if strict:
                    errors.append(finding)
                else:
                    warnings.append(finding)

        # 2. METHOD_BORROWED_WITHOUT_FULLTEXT (verified against real on-disk full-text file)
        if rec.citation_function == "method_borrowed" and not rec.full_text_available:
            warnings.append(
                {
                    "code": CODE_METHOD_NO_FULLTEXT,
                    "message": (
                        f"Citation '{rec.context_id}' ({rec.citekey}) borrows a method "
                        f"('method_borrowed') from a non-full-text source ({rec.evidence_tier})."
                    ),
                    "source_id": rec.source_id,
                    "context_id": rec.context_id,
                    "remediation": (
                        "Ingest the full text (PDF or JATS XML) to verify methodological details "
                        "before borrowing the method."
                    ),
                }
            )

    # 3. ONE_SIDED_SYNTHESIS
    total_contradicts = (
        sum(1 for e in graph.edges if e.relation == "CONTRADICTS") if graph is not None else 0
    )
    contrasting_count = sum(1 for r in all_records if r.citation_function == "contrasting")
    if total_contradicts > 0 and all_records and contrasting_count == 0:
        warnings.append(
            {
                "code": CODE_ONE_SIDED_SYNTHESIS,
                "message": (
                    f"Synthesis graph contains {total_contradicts} CONTRADICTS edge(s), "
                    "but zero 'contrasting' citations were recorded across the manuscript."
                ),
                "remediation": (
                    "Discuss and cite contradicting studies explicitly to avoid one-sided "
                    "synthesis."
                ),
            }
        )

    return warnings, errors


def record_citation_context(
    ws: Workspace,
    result_payload: CitationContextResultPayload | Mapping[str, Any],
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Validate SHA-256 packet, persist labels, log provenance, and run post-checks."""
    payload = (
        result_payload
        if isinstance(result_payload, CitationContextResultPayload)
        else CitationContextResultPayload.model_validate(result_payload)
    )
    try:
        packet_path = resolve_safe_path(
            citation_context_packets_dir(ws), f"{payload.batch_id}.json"
        )
    except ValueError as exc:
        raise CitationContextBlockedError(
            f"Unsafe batch_id rejected: {exc}", code="INVALID_BATCH_ID"
        ) from exc
    if not packet_path.is_file():
        raise CitationContextBlockedError(
            f"Prepared citation-context packet not found for batch_id '{payload.batch_id}'.",
            code="CITATION_CONTEXT_BATCH_NOT_FOUND",
            details={"batch_id": payload.batch_id},
        )
    try:
        packet = CitationContextPacket.model_validate(read_json(packet_path))
    except Exception as exc:  # noqa: BLE001
        raise CitationContextBlockedError(
            f"Stored citation-context packet '{payload.batch_id}' is corrupt or tampered: {exc}",
            code="PACKET_CORRUPT",
            details={"batch_id": payload.batch_id},
        ) from exc

    config = ws.load_config()
    if packet.workspace_id != config.workspace_id:
        raise CitationContextBlockedError(
            f"Packet workspace_id '{packet.workspace_id}' does not match active workspace.",
            code="WORKSPACE_MISMATCH",
        )
    expected_sha = compute_citation_context_packet_sha256(packet)
    if packet.batch_sha256 != expected_sha:
        raise CitationContextBlockedError(
            f"Stored packet '{payload.batch_id}' failed integrity verification "
            "(on-disk packet modified after preparation).",
            code="PACKET_TAMPERED",
            details={"batch_id": payload.batch_id},
        )
    if payload.batch_sha256 != expected_sha:
        raise CitationContextBlockedError(
            f"Citation-context payload batch_sha256 mismatch for '{payload.batch_id}': "
            "packet may be stale, tampered, or prompt-injected.",
            code="BATCH_SHA256_MISMATCH",
            details={
                "batch_id": payload.batch_id,
                "expected_sha256": expected_sha,
                "received_sha256": payload.batch_sha256,
            },
        )

    item_by_id = {item.context_id: item for item in packet.items}
    expected_set = set(item_by_id)
    label_by_id: dict[str, Any] = {}
    for lbl in payload.labels:
        if lbl.context_id in label_by_id:
            raise CitationContextBlockedError(
                f"Duplicate label for context_id '{lbl.context_id}'.",
                code="DUPLICATE_CONTEXT_LABEL",
            )
        if lbl.context_id not in expected_set:
            raise CitationContextBlockedError(
                f"Unexpected context_id '{lbl.context_id}' not in batch '{payload.batch_id}'.",
                code="UNEXPECTED_CONTEXT_LABEL",
            )
        label_by_id[lbl.context_id] = lbl
    missing = sorted(expected_set - set(label_by_id))
    if missing:
        raise CitationContextBlockedError(
            f"Incomplete citation-context batch '{payload.batch_id}': missing {missing}.",
            code="INCOMPLETE_CITATION_CONTEXT_BATCH",
            details={"missing_context_ids": missing},
        )

    now = utc_now_iso()
    batch_records: list[CitationContextRecord] = []
    class_counts: Counter[str] = Counter()
    for item in packet.items:
        lbl = label_by_id[item.context_id]
        rec = CitationContextRecord(
            context_id=item.context_id,
            batch_id=payload.batch_id,
            batch_sha256=expected_sha,
            doc_path=item.doc_path,
            source_id=item.source_id,
            citekey=item.citekey,
            line_no=item.line_no,
            section_role=item.section_role,
            citation_function=lbl.citation_function,
            confidence=lbl.confidence,
            rationale=redact_secrets(lbl.rationale)[:1000] if lbl.rationale else None,
            evidence_tier=item.evidence_tier,
            full_text_available=item.full_text_available,
            labeler_model=payload.labeler_model,
            recorded_at=now,
        )
        batch_records.append(rec)
        class_counts[lbl.citation_function] += 1

    store_path = citation_contexts_path(ws)
    batch_docs = {rec.doc_path for rec in batch_records}
    with workspace_file_lock(store_path):
        existing = load_citation_contexts(ws)
        # Drop stale ghost records from re-audited docs while preserving other documents
        kept = [r for r in existing if r.doc_path not in batch_docs]
        merged_by_id = {r.context_id: r for r in kept}
        for rec in batch_records:
            merged_by_id[rec.context_id] = rec
        all_records = list(merged_by_id.values())
        write_jsonl(store_path, all_records)

    warnings, errors = _run_deterministic_checks(
        ws, all_records, batch_records, strict=strict, item_by_id=item_by_id
    )

    output_digest = sha256_bytes(
        json.dumps(
            [r.model_dump(mode="json") for r in batch_records],
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    summary_note = redact_secrets(
        f"Recorded citation context audit {payload.batch_id}: "
        + ", ".join(f"{k}={v}" for k, v in sorted(class_counts.items()))
    )[:500]
    prov = record_event(
        ws,
        activity_type="citation_context_audit",
        tool_name="ri audit record-citation-context",
        agent_kind="llm_model",
        agent_id="citation-context-labeler",
        host_platform=payload.host_platform or "cli_local",
        model_id=payload.labeler_model,
        used_entity_ids=sorted({r.source_id for r in batch_records}),
        generated_entity_ids=[r.context_id for r in batch_records],
        input_sha256=expected_sha,
        output_sha256=output_digest,
        llm_involved=True,
        disclosure_category="critical_review_simulation",
        human_verified=False,
        summary_note=summary_note,
    )

    ok = len(errors) == 0
    return {
        "ok": ok,
        "exit_code": ExitCode.OK if ok else ExitCode.GATE_BLOCKED,
        "batch_id": payload.batch_id,
        "batch_sha256": expected_sha,
        "labeler_model": payload.labeler_model,
        "recorded_count": len(batch_records),
        "class_counts": dict(sorted(class_counts.items())),
        "warnings": warnings,
        "errors": errors,
        "store_path": str(citation_contexts_path(ws)),
        "provenance_event_id": prov.prov_id,
    }


__all__ = [
    "CITATION_CONTEXTS_FILENAME",
    "CODE_METHOD_NO_FULLTEXT",
    "CODE_ONE_SIDED_SYNTHESIS",
    "CODE_POLARITY_CONFLICT",
    "CitationContextBlockedError",
    "CitationContextError",
    "citation_context_packets_dir",
    "citation_contexts_path",
    "compute_citation_context_packet_sha256",
    "extract_sentence_window",
    "infer_section_role",
    "load_citation_contexts",
    "prepare_citation_context",
    "record_citation_context",
    "split_sentences",
]
