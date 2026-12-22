"""Cross-document semantic consistency, citation-vs-catalog, and synthetic-leak guards."""

from __future__ import annotations

import fnmatch
import importlib
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from docx import Document
from docx.oxml.ns import qn

from research_intel.audit.writing_lint import is_generated_report, strip_noise
from research_intel.core.io_utils import read_jsonl, read_text_utf8
from research_intel.core.text import (
    extract_citations,
    fold_tr,
    parse_markdown_sections,
    section_key,
)
from research_intel.core.workspace import Workspace
from research_intel.schemas.catalog import SourceCatalog, SourceRecord
from research_intel.schemas.claims import ClaimRecord
from research_intel.schemas.common import VERIFIED_EVIDENCE_TIERS, EvidenceTier
from research_intel.schemas.evidence import EvidenceUnit
from research_intel.schemas.pack import SectionEquivalenceRule

DEFAULT_SECTION_EQUIVALENCE_MAP: tuple[SectionEquivalenceRule, ...] = (
    SectionEquivalenceRule(
        role="abstract",
        label="Abstract / Özet",
        document_patterns={"_default": ["özet", "abstract", "summary"]},
        title_keywords=["özet", "abstract", "summary"],
    ),
    SectionEquivalenceRule(
        role="background_literature",
        label="Background & Literature / Konunun Önemi ve Literatür",
        document_patterns={"proposal": ["1", "1.*", "2", "2.*"], "tybs": ["1.1", "1.1.*"]},
        title_keywords=[
            "konunun önemi",
            "önem",
            "literatür",
            "giriş",
            "introduction",
            "background",
            "related work",
            "literature",
        ],
    ),
    SectionEquivalenceRule(
        role="objectives",
        label="Objectives / Amaç ve Hedefler",
        document_patterns={"proposal": ["3"], "tybs": ["1.2", "1.2.*"]},
        title_keywords=["amaç", "hedef", "objective", "aim", "goal"],
    ),
    SectionEquivalenceRule(
        role="methodology",
        label="Methodology / Yöntem",
        document_patterns={"proposal": ["4", "4.*"], "tybs": ["2", "2.*"]},
        title_keywords=["yöntem", "metodoloji", "method", "methodology"],
    ),
    SectionEquivalenceRule(
        role="timeline",
        label="Work Plan & Timeline / Çalışma Takvimi",
        document_patterns={"proposal": ["5.1"], "tybs": ["3.1"]},
        title_keywords=[
            "çalışma takvimi",
            "takvim",
            "iş paketi",
            "timeline",
            "work plan",
            "schedule",
        ],
    ),
    SectionEquivalenceRule(
        role="risk_management",
        label="Risk Management / Risk Yönetimi",
        document_patterns={"proposal": ["5.3"], "tybs": ["3.2"]},
        title_keywords=["risk", "b planı", "contingency"],
    ),
    SectionEquivalenceRule(
        role="facilities",
        label="Research Facilities / Araştırma Olanakları",
        document_patterns={"proposal": ["5.4"], "tybs": ["3.3"]},
        title_keywords=["olanak", "altyapı", "facilities", "infrastructure"],
    ),
    SectionEquivalenceRule(
        role="broader_impact",
        label="Broader Impact / Yaygın Etki",
        document_patterns={"proposal": ["7", "7.*"], "tybs": ["4", "4.*"]},
        title_keywords=["yaygın etki", "etki", "impact", "dissemination"],
    ),
    SectionEquivalenceRule(
        role="results",
        label="Results / Bulgular",
        document_patterns={"_default": ["bulgular", "results"]},
        title_keywords=["bulgular", "sonuçlar", "results", "findings"],
    ),
    SectionEquivalenceRule(
        role="discussion",
        label="Discussion / Tartışma",
        document_patterns={"_default": ["tartışma", "discussion"]},
        title_keywords=["tartışma", "discussion", "limitations", "sınırlılıklar"],
    ),
)

_PLACEHOLDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("TBD", re.compile(r"\bTBD\b")),
    ("TODO", re.compile(r"\bTODO\b")),
    ("XXX", re.compile(r"\bXXX\b")),
    ("[KAYNAK", re.compile(r"\[KAYNAK", re.IGNORECASE)),
    ("[CITATION", re.compile(r"\[CITATION", re.IGNORECASE)),
    ("[DOĞRULANMADI", re.compile(r"\[DO[ĞG]RULANMADI", re.IGNORECASE)),
    ("[UNVERIFIED", re.compile(r"\[UNVERIFIED", re.IGNORECASE)),
    ("[ATIF", re.compile(r"\[ATIF", re.IGNORECASE)),
    ("???", re.compile(r"\?\?\?")),
    ("Lorem ipsum", re.compile(r"\bLorem\s+ipsum\b", re.IGNORECASE)),
)

_SYNTHETIC_MARKER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SENTETİK", re.compile(r"(?:\bSENTET[İI]K\b|\[SENTET[İI]K\])")),
    ("synthetic_demo", re.compile(r"\bsynthetic_demo\b", re.IGNORECASE)),
    ("mock-data.json", re.compile(r"\bmock[-_]data\.json\b", re.IGNORECASE)),
    ("SYNTHETIC_DATA", re.compile(r"(?:\[SYNTHETIC\]|\bSYNTHETIC_DATA\b|\bMOCK_DATA\b)")),
)

_REFERENCE_HEADINGS: frozenset[str] = frozenset(
    {"kaynaklar", "kaynakca", "references", "bibliography"}
)

_UNIT_CANONICAL: dict[str, str] = {
    "tl": "tl",
    "usd": "usd",
    "eur": "eur",
    "ay": "month",
    "month": "month",
    "months": "month",
    "hafta": "week",
    "week": "week",
    "weeks": "week",
    "puan": "point",
    "point": "point",
    "points": "point",
    "katilimci": "participant",
    "participant": "participant",
    "participants": "participant",
    "gozlem": "observation",
    "observation": "observation",
    "observations": "observation",
    "orneklem": "sample",
    "sample": "sample",
    "samples": "sample",
}

_PCT_PREFIX_RE = re.compile(r"%\s*(\d+(?:[.,]\d+)?)")
_PCT_SUFFIX_RE = re.compile(r"(?<!\w)(\d+(?:[.,]\d+)?)\s*%")
_SAMPLE_N_RE = re.compile(r"\b[Nn]\s*(>=|<=|[=≥≤<>])\s*(\d+)\b")
_DECIMAL_THRESH_RE = re.compile(r"(?<![\d.])(0[.,]\d+)(?!\d)")
_UNIT_NUM_RE = re.compile(
    r"\b(\d+(?:[.,]\d+)?)\s*"
    r"(TL|USD|EUR|ay|months?|hafta|weeks?|puan|points?|kat[ıi]l[ıi]mc[ıi]|participants?|"
    r"g[öo]zlem|observations?|[öo]rneklem|samples?)\b",
    re.IGNORECASE,
)

_TEXT_LEAK_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".txt", ".json", ".jsonl", ".csv", ".tsv", ".yaml", ".yml", ".html", ".tex"}
)


def _norm_number(raw: str) -> str:
    cleaned = raw.strip().replace(",", ".")
    if "." in cleaned:
        cleaned = cleaned.rstrip("0").rstrip(".")
    return cleaned or "0"


def extract_section_metrics(text: str) -> set[str]:
    """Extract normalized quantitative metrics (percentages, N, thresholds, units) from text."""
    cleaned = strip_noise(text)
    metrics: set[str] = set()

    for m in _PCT_PREFIX_RE.finditer(cleaned):
        metrics.add(f"%{_norm_number(m.group(1))}")
    for m in _PCT_SUFFIX_RE.finditer(cleaned):
        metrics.add(f"%{_norm_number(m.group(1))}")

    for m in _SAMPLE_N_RE.finditer(cleaned):
        op = m.group(1).replace(">=", "≥").replace("<=", "≤")
        metrics.add(f"n{op}{int(m.group(2))}")

    for m in _DECIMAL_THRESH_RE.finditer(cleaned):
        metrics.add(_norm_number(m.group(1)))

    for m in _UNIT_NUM_RE.finditer(cleaned):
        num = _norm_number(m.group(1))
        unit_folded = fold_tr(m.group(2), ascii_fold=True)
        unit = _UNIT_CANONICAL.get(unit_folded, unit_folded)
        metrics.add(f"{num} {unit}")

    return metrics


def _load_equivalence_map(
    ws: Workspace,
    explicit_map: Sequence[SectionEquivalenceRule] | None = None,
) -> list[SectionEquivalenceRule]:
    if explicit_map is not None:
        return list(explicit_map)

    try:
        config = ws.load_config()
    except Exception:  # noqa: BLE001
        return list(DEFAULT_SECTION_EQUIVALENCE_MAP)

    # 1. Try lazily loading section_equivalence_map from active pack manifest
    try:
        registry_mod = importlib.import_module("research_intel.packs.registry")
        get_pack = getattr(registry_mod, "get_pack", None)
        if callable(get_pack):
            pack_manifest = get_pack(config.active_pack.pack_id)
            pack_rules = getattr(pack_manifest, "section_equivalence_map", None)
            if pack_rules:
                return list(pack_rules)
    except Exception:  # noqa: BLE001
        pass

    # 2. Check workspace pack_config override
    raw_cfg_rules = config.pack_config.get("section_equivalence_map")
    if isinstance(raw_cfg_rules, list) and raw_cfg_rules:
        try:
            return [SectionEquivalenceRule.model_validate(item) for item in raw_cfg_rules]
        except Exception:  # noqa: BLE001
            pass

    return list(DEFAULT_SECTION_EQUIVALENCE_MAP)


def _pattern_matches_key(sec_key: str, pattern: str) -> bool:
    sk = fold_tr(sec_key, ascii_fold=False)
    pat = fold_tr(pattern.strip(), ascii_fold=False)
    if not pat:
        return False
    if sk == pat:
        return True
    if pat.endswith(".*"):
        prefix = pat[:-2]
        if sk == prefix or sk.startswith(prefix + "."):
            return True
    return fnmatch.fnmatchcase(sk, pat)


def _match_doc_pattern_key(doc_stem: str, document_patterns: dict[str, list[str]]) -> str | None:
    stem = fold_tr(doc_stem, ascii_fold=True)
    # Prefer exact match, then longest prefix/substring match (excluding _default)
    for key in document_patterns:
        if key == "_default":
            continue
        if fold_tr(key, ascii_fold=True) == stem:
            return key
    candidates = [
        key
        for key in document_patterns
        if key != "_default" and fold_tr(key, ascii_fold=True) in stem
    ]
    if candidates:
        return max(candidates, key=len)
    return None


def _resolve_section_role(
    doc_stem: str,
    title: str,
    rules: Sequence[SectionEquivalenceRule],
) -> SectionEquivalenceRule | None:
    skey = section_key(title)
    title_folded = fold_tr(title, ascii_fold=True)

    # Pass 1: explicit document_patterns for this document name
    doc_has_explicit_patterns = False
    for rule in rules:
        matched_doc_key = _match_doc_pattern_key(doc_stem, rule.document_patterns)
        if matched_doc_key is not None:
            doc_has_explicit_patterns = True
            patterns = rule.document_patterns[matched_doc_key]
            if any(_pattern_matches_key(skey, pat) for pat in patterns):
                return rule

    # Pass 2: _default document_patterns
    for rule in rules:
        default_pats = rule.document_patterns.get("_default") or []
        if any(_pattern_matches_key(skey, pat) for pat in default_pats):
            return rule

    # Pass 3: semantic title_keywords fallback
    best_rule: SectionEquivalenceRule | None = None
    best_kw_len = 0
    for rule in rules:
        for kw in rule.title_keywords:
            kw_folded = fold_tr(kw, ascii_fold=True)
            if kw_folded and kw_folded in title_folded and len(kw_folded) > best_kw_len:
                # If document matched explicit pattern rules for other numbered sections,
                # still allow title keywords to map clearly named sections (e.g. Abstract).
                best_rule = rule
                best_kw_len = len(kw_folded)
    if best_rule is not None:
        return best_rule

    if doc_has_explicit_patterns:
        return None
    return None


def _group_sections_by_role(
    doc_stem: str,
    sections: dict[str, str],
    rules: Sequence[SectionEquivalenceRule],
) -> dict[str, tuple[str, str]]:
    """Map semantic role -> (label, combined_body)."""
    grouped: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    for title, body in sections.items():
        rule = _resolve_section_role(doc_stem, title, rules)
        if rule is None:
            continue
        grouped.setdefault(rule.role, []).append(body)
        labels[rule.role] = rule.label
    return {role: (labels[role], "\n".join(parts)) for role, parts in grouped.items()}


def _strip_references_section(md: str) -> str:
    """Remove trailing References/Kaynaklar sections before extracting inline citations."""
    lines = strip_noise(md).splitlines()
    kept: list[str] = []
    in_refs = False
    ref_level = 0
    for line in lines:
        hm = re.match(r"^(#{1,3})\s+(.+?)\s*#*\s*$", line)
        if hm:
            level = len(hm.group(1))
            heading_clean = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", hm.group(2).strip())
            heading_folded = fold_tr(heading_clean, ascii_fold=True)
            if heading_folded in _REFERENCE_HEADINGS:
                in_refs = True
                ref_level = level
                continue
            if in_refs and level <= ref_level:
                in_refs = False
        if not in_refs:
            kept.append(line)
    return "\n".join(kept)


def _source_citation_keys(
    src: SourceRecord,
    institution_aliases: dict[str, list[str]] | None = None,
) -> set[tuple[str, str]]:
    """Compute normalized ``(ascii_folded_author, year)`` lookup keys for a catalog source."""
    years: set[str] = set()
    if src.csl.issued and src.csl.issued.date_parts and src.csl.issued.date_parts[0]:
        years.add(str(src.csl.issued.date_parts[0][0]))
    else:
        years.update({"t.y.", "n.d."})

    author_tokens: set[str] = set()
    if src.csl.author:
        first = src.csl.author[0]
        for raw in (first.family, first.literal):
            if raw:
                folded_full = fold_tr(raw, ascii_fold=True)
                author_tokens.add(folded_full)
                parts = folded_full.split()
                if parts:
                    author_tokens.add(parts[0])
                    author_tokens.add(parts[-1])

    # Statute number (e.g. "6698 sayılı Kanun")
    m_statute = re.match(r"^\s*(\d{4})\s+say[ıi]l[ıi]\b", src.csl.title, re.IGNORECASE)
    if m_statute:
        author_tokens.add(m_statute.group(1))

    # Citekey leading alpha prefix
    m_ck = re.match(r"^([A-Za-z]+)", src.citekey)
    if m_ck:
        author_tokens.add(fold_tr(m_ck.group(1), ascii_fold=True))

    # Expand institution aliases bidirectionally (match exact canonical/alias forms)
    if institution_aliases:
        expanded: set[str] = set(author_tokens)
        for canonical, aliases in institution_aliases.items():
            c_fold = fold_tr(canonical, ascii_fold=True)
            a_folds = {fold_tr(a, ascii_fold=True) for a in aliases}
            exact_forms = {c_fold} | a_folds
            if author_tokens & exact_forms:
                expanded.update(exact_forms)
        author_tokens = expanded

    return {(tok, yr) for tok in author_tokens if tok for yr in years}


def _is_source_verified_active(src: SourceRecord) -> bool:
    if src.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED:
        return False
    if src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED:
        return bool(src.verification.allow_retracted_as_subject)
    return src.evidence_tier in VERIFIED_EVIDENCE_TIERS


def _build_catalog_citation_sets(
    catalog: SourceCatalog,
    institution_aliases: dict[str, list[str]] | None = None,
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    verified_keys: set[tuple[str, str]] = set()
    blocked_keys: set[tuple[str, str]] = set()
    for src in catalog.sources:
        keys = _source_citation_keys(src, institution_aliases)
        if _is_source_verified_active(src):
            verified_keys.update(keys)
        else:
            blocked_keys.update(keys)
    return verified_keys, blocked_keys


def _load_mock_data_values(ws: Workspace) -> list[dict[str, str]]:
    candidates = (
        ws.analysis_dir / "mock-data.json",
        ws.root / "data" / "mock-data.json",
        ws.research_dir / "mock-data.json",
    )
    items: list[dict[str, str]] = []
    for path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(read_text_utf8(path))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(payload, dict) and isinstance(payload.get("values"), list):
            for entry in payload["values"]:
                if isinstance(entry, dict) and entry.get("value") is not None:
                    val = str(entry["value"]).strip()
                    if len(val) >= 3:
                        items.append(
                            {
                                "field": str(entry.get("field", "unknown")),
                                "value": val,
                                "location": str(entry.get("location", path.name)),
                            }
                        )
    return items


def _read_doc_plain_text(path: Path) -> str:
    if path.suffix.lower() == ".docx":
        doc = Document(str(path))
        return "\n".join(
            "".join(t.text or "" for t in p.iter(qn("w:t")))
            for p in doc.element.body.iter(qn("w:p"))
        )
    return read_text_utf8(path)


def _relative_label(ws: Workspace, path: Path) -> str:
    try:
        return path.resolve().relative_to(ws.root).as_posix()
    except ValueError:
        return path.as_posix()


def detect_synthetic_leaks(
    ws: Workspace,
    *,
    docs: Sequence[Path | str] | None = None,
) -> list[dict[str, Any]]:
    """Detect synthetic/mock data markers leaking into outputs or claims."""
    leaks: list[dict[str, Any]] = []
    mock_values = _load_mock_data_values(ws)

    # 1. Inspect outputs/ files + explicitly provided docs
    scan_paths: list[Path] = []
    seen_resolved: set[Path] = set()

    if ws.outputs_dir.is_dir():
        for path in sorted(ws.outputs_dir.rglob("*")):
            if path.is_file() and (
                path.suffix.lower() in _TEXT_LEAK_EXTENSIONS or path.suffix.lower() == ".docx"
            ):
                resolved = path.resolve()
                if resolved not in seen_resolved:
                    seen_resolved.add(resolved)
                    scan_paths.append(path)

    for raw_doc in docs or ():
        doc_path = Path(raw_doc)
        if doc_path.is_file():
            resolved = doc_path.resolve()
            if resolved not in seen_resolved:
                seen_resolved.add(resolved)
                scan_paths.append(doc_path)

    for path in scan_paths:
        rel = _relative_label(ws, path)
        try:
            text = _read_doc_plain_text(path)
        except Exception:  # noqa: BLE001
            continue

        for marker_name, rx in _SYNTHETIC_MARKER_PATTERNS:
            if rx.search(text):
                leaks.append(
                    {
                        "code": "SYNTHETIC_LEAK",
                        "location": rel,
                        "marker": marker_name,
                        "message": (
                            f"Synthetic/mock data marker '{marker_name}' "
                            f"leaked into output '{rel}'."
                        ),
                    }
                )

        for mock_item in mock_values:
            val = mock_item["value"]
            if re.search(rf"(?<!\w){re.escape(val)}(?!\w)", text):
                leaks.append(
                    {
                        "code": "SYNTHETIC_LEAK",
                        "location": rel,
                        "marker": f"mock-data:{mock_item['field']}",
                        "message": (
                            f"Mock data value for '{mock_item['field']}' leaked into '{rel}'."
                        ),
                    }
                )

    # 2. Inspect claims.jsonl -> evidence.jsonl for data_origin == "synthetic_demo"
    if ws.claims_path.is_file() and ws.evidence_path.is_file():
        try:
            ev_rows = read_jsonl(ws.evidence_path)
            clm_rows = read_jsonl(ws.claims_path)
        except ValueError:
            ev_rows, clm_rows = [], []

        synthetic_ev_ids: set[str] = set()
        for row in ev_rows:
            try:
                ev = EvidenceUnit.model_validate(row)
                if ev.data_origin == "synthetic_demo":
                    synthetic_ev_ids.add(ev.evidence_id)
            except Exception:  # noqa: BLE001
                continue

        for row in clm_rows:
            try:
                claim = ClaimRecord.model_validate(row)
            except Exception:  # noqa: BLE001
                continue
            linked_synth = [
                link.evidence_id
                for link in claim.evidence_links
                if link.evidence_id in synthetic_ev_ids
            ]
            if linked_synth or "synthetic_as_real" in claim.entailment.overreach_flags:
                leaks.append(
                    {
                        "code": "SYNTHETIC_LEAK",
                        "location": f"knowledge/claims.jsonl#{claim.claim_id}",
                        "marker": "data_origin=synthetic_demo",
                        "message": (
                            f"Claim '{claim.claim_id}' relies on synthetic_demo evidence "
                            f"{linked_synth or ['overreach_flag']}."
                        ),
                    }
                )

    return leaks


def _is_protocol_vs_review_pair(name_a: str, name_b: str) -> bool:
    stems = {Path(name_a).stem.lower(), Path(name_b).stem.lower()}
    return "review-protocol" in stems and "systematic-review" in stems


def _discover_markdown_docs(ws: Workspace, docs: Sequence[Path | str] | None) -> list[Path]:
    if docs:
        resolved: list[Path] = []
        for item in docs:
            p = Path(item)
            if not p.is_absolute():
                candidate = ws.root / p
                p = candidate if candidate.exists() else p
            if not p.is_file():
                raise FileNotFoundError(f"Document not found for consistency check: {item}")
            if is_generated_report(p):
                continue
            resolved.append(p)
        return resolved

    if not ws.outputs_dir.is_dir():
        return []
    return sorted(
        p for p in ws.outputs_dir.rglob("*.md") if p.is_file() and not is_generated_report(p)
    )


def check_consistency(
    ws: Workspace,
    *,
    docs: Sequence[Path | str] | None = None,
    equivalence_map: Sequence[SectionEquivalenceRule] | None = None,
) -> dict[str, Any]:
    """Run semantic cross-doc numeric/citation consistency, placeholder, and synthetic checks."""
    doc_paths = _discover_markdown_docs(ws, docs)
    rules = _load_equivalence_map(ws, equivalence_map)

    try:
        config = ws.load_config()
        institution_aliases = config.institution_aliases
    except Exception:  # noqa: BLE001
        institution_aliases = {}

    try:
        catalog = ws.load_catalog()
    except Exception:  # noqa: BLE001
        catalog = SourceCatalog()

    verified_keys, blocked_keys = _build_catalog_citation_sets(catalog, institution_aliases)

    problems: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    numeric_comparisons: list[dict[str, Any]] = []
    citation_summary: dict[str, dict[str, Any]] = {}

    doc_role_maps: list[tuple[str, dict[str, tuple[str, str]]]] = []

    for doc_path in doc_paths:
        rel = _relative_label(ws, doc_path)
        raw_text = read_text_utf8(doc_path)
        cleaned = strip_noise(raw_text)
        sections = parse_markdown_sections(cleaned, max_level=3)
        role_map = _group_sections_by_role(doc_path.stem, sections, rules)
        doc_role_maps.append((rel, role_map))

        # 1. Placeholders (excluding legitimate [[KAYNAKCA]] / [[BIBLIOGRAPHY]] directives)
        scan_ph = cleaned.replace("[[KAYNAKCA]]", "").replace("[[BIBLIOGRAPHY]]", "")
        for ph_label, rx in _PLACEHOLDER_PATTERNS:
            if rx.search(scan_ph):
                problems.append(
                    {
                        "code": "PLACEHOLDER_REMAINING",
                        "doc": rel,
                        "message": f"Unresolved placeholder '{ph_label}' found in '{rel}'.",
                    }
                )

        # 2. Citations vs catalog
        body_no_refs = _strip_references_section(raw_text)
        extracted = extract_citations(body_no_refs, institution_aliases=institution_aliases)
        matched_count = 0
        uncataloged: list[str] = []
        blocked_cited: list[str] = []

        for author_raw, year_raw in sorted(extracted):
            author_ascii = fold_tr(author_raw, ascii_fold=True)
            year_norm = year_raw[:4] if year_raw and year_raw[0].isdigit() else year_raw
            key_exact = (author_ascii, year_raw)
            key_base = (author_ascii, year_norm)

            if key_exact in verified_keys or key_base in verified_keys:
                matched_count += 1
            elif key_exact in blocked_keys or key_base in blocked_keys:
                cite_str = f"{author_raw} ({year_raw})"
                blocked_cited.append(cite_str)
                problems.append(
                    {
                        "code": "CITED_BLOCKED_SOURCE",
                        "doc": rel,
                        "message": (
                            f"Blocked/unverified catalog source cited in '{rel}': {cite_str}."
                        ),
                    }
                )
            else:
                cite_str = f"{author_raw} ({year_raw})"
                uncataloged.append(cite_str)
                problems.append(
                    {
                        "code": "UNCATALOGED_CITATION",
                        "doc": rel,
                        "message": (
                            f"Citation '{cite_str}' in '{rel}' is missing from verified "
                            "sources/catalog.json."
                        ),
                    }
                )

        citation_summary[rel] = {
            "total": len(extracted),
            "verified_matched": matched_count,
            "uncataloged": uncataloged,
            "blocked_cited": blocked_cited,
        }

    # 3. Pairwise semantic role numeric consistency (fixes BUG-07!)
    for idx_a in range(len(doc_role_maps)):
        name_a, map_a = doc_role_maps[idx_a]
        for idx_b in range(idx_a + 1, len(doc_role_maps)):
            name_b, map_b = doc_role_maps[idx_b]
            shared_roles = sorted(set(map_a) & set(map_b))
            for role in shared_roles:
                label, body_a = map_a[role]
                _, body_b = map_b[role]
                metrics_a = extract_section_metrics(body_a)
                metrics_b = extract_section_metrics(body_b)
                only_a = sorted(metrics_a - metrics_b)
                only_b = sorted(metrics_b - metrics_a)
                comparison = {
                    "role": role,
                    "label": label,
                    "doc_a": name_a,
                    "doc_b": name_b,
                    "only_in_a": only_a,
                    "only_in_b": only_b,
                    "consistent": not (only_a or only_b),
                }
                numeric_comparisons.append(comparison)
                if only_a and only_b:
                    problems.append(
                        {
                            "code": "NUMERIC_MISMATCH",
                            "doc": f"{name_a} <-> {name_b}",
                            "role": role,
                            "message": (
                                f"Semantic section '{label}' has conflicting numbers between "
                                f"'{name_a}' ({only_a}) and '{name_b}' ({only_b})."
                            ),
                        }
                    )
                elif (only_a or only_b) and not _is_protocol_vs_review_pair(name_a, name_b):
                    warnings.append(
                        {
                            "code": "NUMERIC_ASYMMETRY",
                            "doc": f"{name_a} <-> {name_b}",
                            "role": role,
                            "message": (
                                f"Semantic section '{label}' lists additional numeric values in "
                                f"one document only ({name_a}: {only_a or '-'}; "
                                f"{name_b}: {only_b or '-'})."
                            ),
                        }
                    )

    # 4. Synthetic-data leak detection
    synthetic_leaks = detect_synthetic_leaks(ws, docs=doc_paths)
    for leak in synthetic_leaks:
        problems.append(
            {
                "code": leak["code"],
                "doc": leak["location"],
                "message": leak["message"],
            }
        )

    return {
        "ok": len(problems) == 0,
        "docs_checked": [_relative_label(ws, p) for p in doc_paths],
        "problems": problems,
        "warnings": warnings,
        "synthetic_leaks": synthetic_leaks,
        "numeric_comparisons": numeric_comparisons,
        "citation_summary": citation_summary,
    }


__all__ = [
    "DEFAULT_SECTION_EQUIVALENCE_MAP",
    "check_consistency",
    "detect_synthetic_leaks",
    "extract_section_metrics",
]
