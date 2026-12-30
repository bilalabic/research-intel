"""TÜBİTAK 2209-A Domain Pack deterministic validators and official source watcher.

Ported and cleaned from v0.1.1 ``check_application.py``, ``check_report.py``, and
``call_watch.py`` on top of shared ``research_intel.core.text`` (zero duplication):
- BUG-01 closed: dual TÜBİTAK + APA DOI check against ``SourceCatalog`` or legacy refs.
- BUG-05 closed: ``Başlık`` explicitly scanned by the brand-ban validator.
- T07 template SHA-256 verification (``8401F2AE6E0E8D08``) + required section/placeholder checks.
- Allowlisted ``tubitak.gov.tr`` redirect-safe watcher via ``url_watch.py``.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

import httpx
from docx import Document
from docx.oxml.ns import qn

from research_intel.core.io_utils import read_text_utf8, sha256_file
from research_intel.core.security import validate_ooxml_zip
from research_intel.core.text import (
    extract_citations,
    fold_tr,
    norm_words,
    normalize_doi,
    parse_markdown_sections,
    parse_pipe_tables,
    strip_markdown,
)
from research_intel.core.workspace import Workspace
from research_intel.packs.registry import load_pack_rules, pack_root
from research_intel.packs.url_watch import watch_sources
from research_intel.schemas.catalog import SourceCatalog, SourceRecord

PACK_ID = "tubitak-2209a"
T07_TEMPLATE_SHA256_16 = "8401F2AE6E0E8D08"
T07_TEMPLATE_SHA256 = "8401f2ae6e0e8d081bf0122ee3a7660d8763d5285a78af8c5e258c73dc3aaf7b"
TUBITAK_ALLOWED_DOMAINS: tuple[str, ...] = ("tubitak.gov.tr",)

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", flags=re.DOTALL)
_FENCE_BLOCK_RE = re.compile(r"(```.*?```|~~~.*?~~~)", flags=re.DOTALL)
_MD_IMAGE_RE = re.compile(r"!\[[^\]\n]*\]\([^)\n]+\)")
RELATIVE_LINK_RE = re.compile(r"(?<!!)\[[^\]\n]*\]\((?!https?://|mailto:|#)[^)\n]+\)")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^\s*(`{3,}|~{3,})[ \t]*$")
_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_META_ACADEMIC_FOLLOW_RE = re.compile(
    r"^\s+(?:analiz\w*|analysis\w*|analytic\w*|veri\w*|data\w*|ogren\w*|learn\w*|"
    r"bilis\w*|cognit\w*|sentez\w*|synth\w*|regres\w*|arastirma\w*|research\w*|"
    r"model\w*|sezgisel\w*|heurist\w*|teori\w*|theory\w*|bilim\w*|science\w*|"
    r"degerlendir\w*|eval\w*|calisma\w*|study\w*|inceleme\w*|review\w*|"
    r"etiket\w*|tag\w*|ozellik\w*|feature\w*)\b"
)
_ISO_YM_RE = re.compile(r"\b((?:19|20)\d{2})[-/.](0?[1-9]|1[0-2])(?:[-/.]\d{1,2})?\b")
_YEAR_4DIGIT_RE = re.compile(r"\b(?:19|20)\d{2}\b")

T07_SECTIONS: dict[str, str] = {
    "intro": "Proje konusu hakkında kısa bilgi",
    "work": "Rapor dönemlerinde yapılan çalışmalar",
    "result": "Sonuç",
    "outputs": "Çıktılar",
    "expenses": "Proje ile ilgili harcama kalemleri",
}

PLACEHOLDER_PATTERNS: tuple[str, ...] = (
    r"\bTODO\b",
    r"\bXXX\b",
    r"\bTBD\b",
    r"\[KAYNAK",
    r"\[DOĞRULANMADI",
    r"\[ATIF",
    r"koyu harflerle yazılacak",
    r"\?\?\?",
    r"Lorem ipsum",
)

_CAPTION_STYLES: frozenset[str] = frozenset({"RI Caption", "KL Caption", "Caption"})
_SUMMARY_ROW_LABELS: frozenset[str] = frozenset(
    {"toplam", "genel toplam", "total", "grand total", "sum"}
)
_MAX_CONFIG_REGEX_LEN = 256


def _strip_comments_and_fences(text: str) -> str:
    return _FENCE_BLOCK_RE.sub("", _HTML_COMMENT_RE.sub("", text))


def _aggregate_section_bodies(md: str) -> tuple[dict[str, str], dict[str, str | None]]:
    """Aggregate each heading's body with descendant subsection prose (omitting subheadings).

    Returns ``(aggregated_bodies, parent_heading_map)`` while ignoring headings inside
    CommonMark fenced code blocks.
    """
    text = md.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    bodies: dict[str, str] = {}
    parent_map: dict[str, str | None] = {}
    stack: list[tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in text.splitlines():
        if not in_fence:
            fm = _FENCE_OPEN_RE.match(line)
            if fm is not None:
                marker, info = fm.group(1), fm.group(2)
                if not (marker[0] == "`" and "`" in info):
                    in_fence = True
                    fence_char, fence_len = marker[0], len(marker)
                    for _, h_title in stack:
                        bodies[h_title] += line + "\n"
                    continue
        else:
            cm = _FENCE_CLOSE_RE.match(line)
            if cm is not None:
                marker = cm.group(1)
                if marker[0] == fence_char and len(marker) >= fence_len:
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
            for _, h_title in stack:
                bodies[h_title] += line + "\n"
            continue

        hm = _ATX_HEADING_RE.match(line)
        if hm:
            level = len(hm.group(1))
            title = hm.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            parent_title = stack[-1][1] if stack else None
            if level <= 3:
                parent_map.setdefault(title, parent_title)
                if title in bodies:
                    if bodies[title].strip():
                        bodies[title] = bodies[title].rstrip("\n") + "\n\n"
                else:
                    bodies[title] = ""
                stack.append((level, title))
            continue

        for _, h_title in stack:
            bodies[h_title] += line + "\n"

    return bodies, parent_map


def _contains_banned_brand(text: str, brand: str) -> bool:
    """Case-insensitive, compound-safe commercial brand matcher."""
    if not brand:
        return False
    cleaned = _strip_comments_and_fences(text)
    if fold_tr(brand, ascii_fold=True) == "meta":
        for match in re.finditer(r"(?<![\w-])meta(?![\w-])", cleaned, flags=re.IGNORECASE):
            after = fold_tr(cleaned[match.end() : match.end() + 40], ascii_fold=True)
            if _META_ACADEMIC_FOLLOW_RE.match(after):
                continue
            return True
        return False
    return re.search(rf"(?<!\w){re.escape(brand)}(?!\w)", cleaned, flags=re.IGNORECASE) is not None


def _is_docx_heading_style(style: str) -> bool:
    fs = fold_tr(style, ascii_fold=True).strip()
    return fs.startswith("heading") or fs.startswith("baslik")


def _is_docx_references_heading(stripped: str) -> bool:
    cleaned = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", stripped).strip()
    return fold_tr(cleaned, ascii_fold=True) in {"kaynaklar", "kaynakca", "references"}


def _is_summary_row(row: dict[str, str]) -> bool:
    for val in row.values():
        cleaned = re.sub(r"[*_`:]+", "", str(val or "")).strip()
        if fold_tr(cleaned, ascii_fold=True) in _SUMMARY_ROW_LABELS:
            return True
    return False


def _get_nested(data: dict[str, Any], dotted: str, default: Any = None) -> Any:
    cur: Any = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _near(value: float, limit: float, ratio: float = 0.05) -> bool:
    if limit == 0:
        return value == 0
    return abs(value - limit) <= abs(limit) * ratio


def _title_matches(title: str, needle: str) -> bool:
    t = fold_tr(title, ascii_fold=False).strip()
    n = fold_tr(needle, ascii_fold=False).strip()
    if t.startswith(n):
        return True
    stripped = re.sub(r"^\s*#*\s*\d+(?:\.\d+)*\.?\s*", "", t).strip()
    return stripped.startswith(n)


def _find_section(secs: dict[str, str], prefix: str) -> tuple[str, str] | None:
    for heading, body in secs.items():
        if _title_matches(heading, prefix):
            return heading, body
    return None


def _is_t07_label(text: str, label: str) -> bool:
    stripped = text.strip()
    if not stripped.startswith(label):
        return False
    rest = stripped[len(label) :].strip()
    return rest == "" or rest[0] in ":(" or len(label) > 15


def _entry_author_year(entry: str) -> tuple[set[str], str]:
    """Extract (folded author key candidates, year) for BOTH TÜBİTAK and APA entries (BUG-01)."""
    m = re.search(
        r"\(((?:1[89]|20)\d{2}[a-z]?|t\.y\.|n\.d\.)|"
        r"(?:^|[\s.])((?:1[89]|20)\d{2}[a-z]?|t\.y)\.(?:\s|$)",
        entry,
    )
    year = ""
    if m:
        raw_y = m.group(1) or m.group(2)
        year = "t.y." if raw_y in ("t.y", "t.y.") else raw_y[:4]
    head = entry[: m.start()] if m else entry
    head = re.sub(r"^\s*(?:\[\d+\]|\d+\.)\s+", "", head)
    first = re.split(r"[,.(]", head)[0].strip()
    folded_full = fold_tr(first, ascii_fold=True)
    tokens = folded_full.split()
    keys: set[str] = set()
    if folded_full:
        keys.add(folded_full)
    if tokens:
        keys.add(tokens[0])
    return keys, year


def _build_alias_expansion(
    institution_aliases: dict[str, str] | dict[str, list[str]] | None,
) -> dict[str, set[str]]:
    """Map every folded alias/canonical/first-word token to its equivalence group."""
    groups: dict[str, set[str]] = {}
    if not institution_aliases:
        return groups

    def _link(a: str, b: str) -> None:
        fa = fold_tr(a, ascii_fold=True).strip()
        fb = fold_tr(b, ascii_fold=True).strip()
        if not fa or not fb:
            return
        tokens = {fa, fb}
        if fa.split():
            tokens.add(fa.split()[0])
        if fb.split():
            tokens.add(fb.split()[0])
        merged = set(tokens)
        for tok in list(tokens):
            merged |= groups.get(tok, set())
        for tok in merged:
            groups[tok] = merged

    for key, val in institution_aliases.items():
        if isinstance(val, str):
            _link(key, val)
        else:
            for alias in val:
                _link(key, alias)
    return groups


def _extract_reference_lines(ref_body: str) -> list[str]:
    """Extract numbered or plain reference entries from a Kaynakça section body."""
    cleaned = re.sub(r"<!--.*?-->", "", ref_body, flags=re.DOTALL)
    numbered = re.findall(r"^\s*\d+\.\s+(.+)$", cleaned, flags=re.MULTILINE)
    if numbered:
        return [e.strip() for e in numbered if e.strip()]
    entries: list[str] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip().lstrip("-*• ").strip()
        if not line or line in {"TBD", "[[KAYNAKCA]]"}:
            continue
        entries.append(line)
    return entries


def _catalog_record_keys(
    rec: SourceRecord | dict[str, Any],
    alias_groups: dict[str, set[str]],
) -> tuple[str, str, set[str], str, str]:
    """Return (rec_id, normalized_doi, author_keys, year, title_norm) for a source record."""
    keys: set[str] = set()
    if isinstance(rec, SourceRecord):
        rec_id = rec.citekey or rec.source_id
        raw_doi = rec.identifiers.doi or rec.csl.DOI or ""
        doi = normalize_doi(raw_doi) or ""
        title_norm = norm_words(rec.csl.title)
        year = ""
        if rec.csl.issued and rec.csl.issued.date_parts and rec.csl.issued.date_parts[0]:
            year = str(rec.csl.issued.date_parts[0][0])
        if rec.csl.author:
            first_a = rec.csl.author[0]
            for cand in (first_a.family, first_a.literal):
                if cand:
                    f = fold_tr(cand, ascii_fold=True)
                    keys.add(f)
                    if f.split():
                        keys.add(f.split()[0])
    else:
        rec_id = str(rec.get("id") or rec.get("citekey") or "?")
        doi = normalize_doi(str(rec.get("doi") or "")) or ""
        title_norm = norm_words(str(rec.get("title") or ""))
        raw_year = str(rec.get("year") or "").strip()
        year = "t.y." if raw_year in ("t.y", "t.y.") else raw_year[:4]
        authors = rec.get("authors")
        if isinstance(authors, list) and authors:
            first_author = str(authors[0]).split(",")[0].strip()
            if first_author:
                f = fold_tr(first_author, ascii_fold=True)
                keys.add(f)
                if f.split():
                    keys.add(f.split()[0])
        if rec.get("cite_as"):
            f = fold_tr(str(rec["cite_as"]), ascii_fold=True)
            keys.add(f)
            if f.split():
                keys.add(f.split()[0])

    expanded = set(keys)
    for k in list(keys):
        if k in alias_groups:
            expanded |= alias_groups[k]
    return rec_id, doi, expanded, year, title_norm


def _check_dois_in_entries(
    entries: list[str],
    records: list[SourceRecord | dict[str, Any]],
    alias_groups: dict[str, set[str]],
) -> list[str]:
    """Dual TÜBİTAK + APA DOI presence check closing BUG-01."""
    if not records:
        return []

    parsed_entries = [(e, *_entry_author_year(e), norm_words(e)) for e in entries]
    extracted_records = [_catalog_record_keys(r, alias_groups) for r in records]
    known_dois = {doi for _, doi, _, _, _ in extracted_records if doi}

    problems: list[str] = []
    for rec_id, doi, rec_keys, rec_year, title_core in extracted_records:
        if not doi:
            continue
        use_title = len(title_core) >= 12 or (
            len(title_core.split()) >= 2 and len(title_core) >= 8
        )

        both_matches = [
            e
            for e, e_keys, e_year, folded_e in parsed_entries
            if use_title
            and title_core in folded_e
            and rec_year
            and e_year == rec_year
            and bool(rec_keys & e_keys)
        ]
        if both_matches:
            matched = both_matches
        else:
            title_matches = [
                e
                for e, e_keys, e_year, folded_e in parsed_entries
                if use_title
                and title_core in folded_e
                and (not e_year or e_year == rec_year or bool(rec_keys & e_keys))
            ]
            if title_matches:
                matched = title_matches
            else:
                ay_matches = [
                    e
                    for e, e_keys, e_year, _ in parsed_entries
                    if rec_year and e_year == rec_year and bool(rec_keys & e_keys)
                ]
                other_dois = known_dois - {doi}
                matched = [e for e in ay_matches if not any(od in e.lower() for od in other_dois)]

        if matched and not any(doi in e.lower() for e in matched):
            problems.append(f"DOI'li kaynakta DOI yok: {rec_id} ({doi})")

    return problems


def _check_work_plan(
    rules: dict[str, Any],
    secs: dict[str, str],
    results: list[dict[str, Any]],
    errors: list[str],
    warnings: list[str],
) -> None:
    wp = _get_nested(rules, "work_plan", {}) or {}
    section_prefix = str(wp.get("section", "3.1"))
    cal = _find_section(secs, section_prefix) or _find_section(secs, "Çalışma takvimi")
    if not cal:
        errors.append(f"{section_prefix} Çalışma Takvimi bölümü bulunamadı")
        return

    tables = parse_pipe_tables(cal[1])
    if not tables or not tables[0]:
        errors.append(f"{section_prefix} Çalışma Takvimi tablosu bulunamadı veya boş")
        return

    rows = tables[0]
    headers = list(rows[0].keys())

    def _pick_col_re(*patterns: str) -> str | None:
        for h in headers:
            fh = fold_tr(h, ascii_fold=True)
            if any(re.search(pat, fh) for pat in patterns):
                return h
        return None

    col_pct = _pick_col_re(r"(?<!\w)katki\w*", r"%")
    col_month = _pick_col_re(r"(?<!\w)(?:ay|aylar\w*|sure\w*)(?!\w)")
    col_step = _pick_col_re(r"(?<!\w)(?:is\s+paket\w*|faaliyet\w*|is\s+adim\w*)")

    forbidden = [fold_tr(str(s), ascii_fold=True) for s in wp.get("forbidden_steps", [])]
    total_pct = 0.0
    max_month = 0
    iso_ym_points: list[tuple[int, int]] = []
    step_count = 0
    header_has_pct = bool(col_pct and "%" in col_pct)

    for row in rows:
        if _is_summary_row(row):
            continue
        step_count += 1
        if col_pct is not None:
            cell = row.get(col_pct, "")
            pct_matches = re.findall(r"%\s*(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*%", cell)
            if pct_matches:
                raw_pct = pct_matches[-1][0] or pct_matches[-1][1]
                total_pct += float(raw_pct.replace(",", "."))
            elif header_has_pct:
                plain = re.sub(r"[*_`:]+", "", cell).strip()
                m_plain = re.fullmatch(r"(\d+(?:[.,]\d+)?)", plain)
                if m_plain:
                    total_pct += float(m_plain.group(1).replace(",", "."))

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
                    max_month = max(max_month, max(months))

        if col_step is not None:
            raw_step = row.get(col_step, "").strip()
            folded_step = fold_tr(raw_step, ascii_fold=True)
            for bad in forbidden:
                if bad and bad in folded_step:
                    errors.append(f"Ayrı iş adımı olmamalı (yasak iş adımı): {raw_step}")

    if iso_ym_points:
        min_y, min_m = min(iso_ym_points)
        max_y, max_m = max(iso_ym_points)
        span_months = (max_y - min_y) * 12 + (max_m - min_m) + 1
        max_month = max(max_month, span_months)

    min_steps = int(wp.get("min_steps", 1))
    if step_count < min_steps:
        errors.append(
            f"Çalışma takvimi en az {min_steps} iş adımı içermelidir (bulunan: {step_count})"
        )

    target_pct = int(wp.get("contribution_total", 100))
    max_months = int(_get_nested(rules, "duration.max_months", 12))
    pct_display: int | float = (
        int(round(total_pct))
        if math.isclose(total_pct, round(total_pct), abs_tol=1e-9)
        else round(total_pct, 2)
    )

    results.append(
        {
            "rule": f"Katkı toplamı %{target_pct}",
            "value": pct_display,
            "ok": math.isclose(total_pct, float(target_pct), abs_tol=0.01),
        }
    )
    results.append(
        {
            "rule": f"Takvim ≤{max_months} ay",
            "value": max_month,
            "ok": 0 < max_month <= max_months,
        }
    )
    if 0 < max_month <= max_months and _near(max_month, max_months):
        warnings.append(f"En büyük ay ({max_month}) üst sınıra yakın — elle kontrol et")


def _check_budget(
    rules: dict[str, Any],
    budget: dict[str, Any] | None,
    results: list[dict[str, Any]],
    errors: list[str],
    warnings: list[str],
) -> None:
    max_tl = _get_nested(rules, "budget.max_tl")
    if not max_tl or not isinstance(budget, dict):
        return

    total = budget.get("total_tl")
    items = budget.get("items") or {}
    excluded = [
        fold_tr(str(x), ascii_fold=True)
        for x in _get_nested(rules, "budget.excluded_items", [])
    ]

    if isinstance(items, dict):
        for item_name, amount in items.items():
            if isinstance(amount, bool):
                errors.append(f"Bütçe gider kalemi geçersiz türde: {item_name}")
                continue
            if isinstance(amount, (int, float)):
                if not math.isfinite(amount) or amount < 0:
                    errors.append(
                        "Bütçe gider kalemi negatif veya geçersiz olamaz: "
                        f"{item_name} ({amount} TL)"
                    )
                    continue
                if amount > 0:
                    fname = fold_tr(str(item_name), ascii_fold=True)
                    for ex in excluded:
                        ex_head = ex.split("(")[0].strip()
                        if ex_head and ex_head in fname:
                            errors.append(
                                f"Bütçe dışı gider kalemi kullanılamaz: {item_name} ({amount} TL)"
                            )

    if isinstance(total, (int, float)) and not isinstance(total, bool):
        ok = math.isfinite(total) and (0 <= total <= max_tl)
        results.append({"rule": f"Bütçe ≤{max_tl} TL", "value": total, "ok": ok})
        if ok and total > 0 and _near(total, max_tl):
            warnings.append(f"Bütçe ({total} TL) üst sınıra yakın — elle kontrol et")
        if isinstance(items, dict) and items:
            finite_vals = [
                float(v)
                for v in items.values()
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            ]
            items_total = sum(finite_vals)
            if math.isfinite(total) and not math.isclose(items_total, float(total), abs_tol=0.01):
                errors.append(
                    f"Bütçe kalemleri toplamı ({items_total:.2f} TL) "
                    f"total_tl ({total} TL) ile uyuşmuyor"
                )


def validate_tybs_application(
    md_path: Path | str | None = None,
    *,
    md_text: str | None = None,
    rules: dict[str, Any] | None = None,
    workspace: Workspace | None = None,
    catalog: SourceCatalog | None = None,
    legacy_references: list[dict[str, Any]] | None = None,
    budget: dict[str, Any] | None = None,
    extra_brands: list[str] | None = None,
    internal_id_patterns: list[str] | None = None,
    institution_aliases: dict[str, str] | dict[str, list[str]] | None = None,
    tybs_mode: bool = True,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate a 2209-A proposal or TYBS Markdown document against call rules."""
    if md_text is None:
        if md_path is None:
            raise ValueError("Provide either md_path or md_text")
        md_text = read_text_utf8(md_path)

    active_rules = rules
    if active_rules is None:
        rules_rel = None
        if workspace is not None and workspace.config_path.is_file():
            cfg = workspace.load_config()
            rules_rel = cfg.active_pack.rules_file
        active_rules = load_pack_rules(
            PACK_ID,
            rules_rel,
            packs_dir=packs_dir,
            workspace_root=workspace.root if workspace is not None else None,
        )

    ws_cfg = None
    if workspace is not None and workspace.config_path.is_file():
        ws_cfg = workspace.load_config()

    effective_budget = budget
    if effective_budget is None and ws_cfg is not None:
        cfg_budget = ws_cfg.pack_config.get("budget")
        if isinstance(cfg_budget, dict):
            effective_budget = cfg_budget

    effective_aliases = institution_aliases
    if effective_aliases is None and ws_cfg is not None:
        effective_aliases = ws_cfg.institution_aliases

    effective_extra_brands = list(extra_brands or [])
    effective_id_patterns = list(internal_id_patterns or [])
    if ws_cfg is not None:
        ws_checks = ws_cfg.pack_config.get("checks") or {}
        if isinstance(ws_checks, dict):
            effective_extra_brands.extend(ws_checks.get("extra_brands") or [])
            effective_id_patterns.extend(ws_checks.get("internal_id_patterns") or [])

    secs = parse_markdown_sections(md_text, max_level=3)
    agg_secs, parent_map = _aggregate_section_bodies(md_text)
    results: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []

    # 1. Abstract word count
    ab_min = int(_get_nested(active_rules, "abstract.min_words", 25))
    ab_max = int(_get_nested(active_rules, "abstract.max_words", 450))
    ab = _find_section(secs, "Özet")
    if ab:
        words = len(strip_markdown(ab[1]).split())
        ok = ab_min <= words <= ab_max
        results.append({"rule": f"Özet {ab_min}–{ab_max} kelime", "value": words, "ok": ok})
        if ok and (_near(words, ab_min) or _near(words, ab_max)):
            warnings.append(f"Özet kelime sayısı ({words}) sınıra yakın — elle kontrol et")
    else:
        errors.append("Özet bölümü bulunamadı")

    # 2. Section minimum character counts (aggregating child ### subsections)
    sec_min = int(_get_nested(active_rules, "section_min_chars.min_chars", 350))
    for prefix in _get_nested(active_rules, "section_min_chars.sections", ["1.1", "1.2", "2."]):
        sec = _find_section(secs, str(prefix))
        if not sec:
            errors.append(f"{prefix} bölümü bulunamadı")
            continue
        effective_body = agg_secs.get(sec[0], sec[1])
        chars = len(strip_markdown(_HTML_COMMENT_RE.sub("", effective_body)))
        ok = chars >= sec_min
        results.append({"rule": f"{sec[0]} ≥{sec_min} karakter", "value": chars, "ok": ok})
        if ok and _near(chars, sec_min):
            warnings.append(f"{sec[0]} karakter sayısı ({chars}) sınıra yakın — elle kontrol et")

    # 3. Work plan (contribution total, duration, forbidden steps)
    _check_work_plan(active_rules, secs, results, errors, warnings)

    # 4. Title & Keywords
    title_sec = _find_section(secs, "Başlık")
    title_max = _get_nested(active_rules, "title.max_chars")
    if title_sec and title_max:
        n_title = len(strip_markdown(title_sec[1]))
        results.append(
            {
                "rule": f"Başlık ≤{title_max} karakter",
                "value": n_title,
                "ok": n_title <= title_max,
            }
        )

    kw_sec = _find_section(secs, "Anahtar")
    kw_min = _get_nested(active_rules, "keywords.min")
    kw_max = _get_nested(active_rules, "keywords.max")
    kw_sep = str(_get_nested(active_rules, "keywords.separator", ","))
    if kw_sec and kw_min and kw_max:
        kw_line = next((s.strip() for s in strip_markdown(kw_sec[1]).splitlines() if s.strip()), "")
        kw_list = [p.strip() for p in kw_line.split(kw_sep) if p.strip()]
        n_kw = len(kw_list)
        results.append(
            {
                "rule": f"Anahtar kelime {kw_min}–{kw_max}",
                "value": n_kw,
                "ok": kw_min <= n_kw <= kw_max,
            }
        )

    # 5. References size
    refs_sec = _find_section(secs, "Kaynakça") or _find_section(secs, "Kaynaklar")
    refs_max = _get_nested(active_rules, "references.max_chars")
    if refs_sec and refs_max:
        n_refs = len(refs_sec[1].strip())
        ok_refs = n_refs <= refs_max
        results.append({"rule": f"Kaynakça ≤{refs_max} karakter", "value": n_refs, "ok": ok_refs})
        if ok_refs and _near(n_refs, refs_max):
            warnings.append(
                f"Kaynakça karakter sayısı ({n_refs}) üst sınıra yakın — elle kontrol et"
            )

    # 6. Budget cap & item sum
    _check_budget(active_rules, effective_budget, results, errors, warnings)

    # 7. TYBS-specific checks (brand ban incl. Başlık BUG-05, links, citations, dual DOI BUG-01)
    if tybs_mode:
        tybs_prefixes = tuple(str(s) for s in active_rules.get("tybs_sections", []))

        def _in_tybs_scope(heading: str) -> bool:
            cur: str | None = heading
            seen_h: set[str] = set()
            while cur is not None and cur not in seen_h:
                seen_h.add(cur)
                if any(_title_matches(cur, pref) for pref in tybs_prefixes):
                    return True
                cur = parent_map.get(cur)
            return False

        body_parts = [body for heading, body in secs.items() if _in_tybs_scope(heading)]
        tybs_body = "\n".join(body_parts)
        # BUG-05 closed: rules brand_ban applies to BOTH Başlık and proposal body
        brand_body = f"{title_sec[1]}\n{tybs_body}" if title_sec else tybs_body

        default_brands = list(_get_nested(active_rules, "brand_ban.default_brands", []) or [])
        all_brands = list(dict.fromkeys([*default_brands, *effective_extra_brands]))
        for brand in all_brands:
            if _contains_banned_brand(brand_body, brand):
                errors.append(f"Marka/ürün adı (marka yasağı): {brand}")

        cleaned_tybs_for_links = _MD_IMAGE_RE.sub("", _strip_comments_and_fences(tybs_body))
        for match in RELATIVE_LINK_RE.finditer(cleaned_tybs_for_links):
            errors.append(f"İç kimlik/bağlantı TYBS metninde: {match.group(0)}")
        for pat in effective_id_patterns:
            if not isinstance(pat, str) or not pat:
                continue
            if len(pat) > _MAX_CONFIG_REGEX_LEN:
                errors.append(
                    f"Yapılandırma regex deseni çok uzun (>{_MAX_CONFIG_REGEX_LEN} karakter): "
                    f"{pat[:40]!r}"
                )
                continue
            try:
                compiled_pat = re.compile(pat)
            except re.error as exc:
                errors.append(f"Geçersiz yapılandırma regex deseni ({pat!r}): {exc}")
                continue
            for match in compiled_pat.finditer(tybs_body):
                errors.append(f"İç kimlik/bağlantı TYBS metninde: {match.group(0)}")

        if not refs_sec:
            errors.append("Kaynakça bölümü yok")
        else:
            entries = _extract_reference_lines(refs_sec[1])
            alias_groups = _build_alias_expansion(effective_aliases)

            ref_key_sets: list[tuple[set[str], str]] = [_entry_author_year(e) for e in entries]
            cited_raw = extract_citations(tybs_body, institution_aliases=effective_aliases)
            cited_norm: set[tuple[str, str]] = {
                (fold_tr(author, ascii_fold=True), year) for author, year in cited_raw
            }

            def _matches_ref_entry(c_key: str, c_year: str, e_keys: set[str], e_year: str) -> bool:
                if e_year != c_year:
                    return False
                c_tokens = {c_key}
                if c_key.split():
                    c_tokens.add(c_key.split()[0])
                for tok in list(c_tokens):
                    if tok in alias_groups:
                        c_tokens |= alias_groups[tok]
                return bool(c_tokens & e_keys)

            matched_ref_indices: set[int] = set()
            for c_key, c_year in sorted(cited_norm):
                hit = False
                for idx, (e_keys, e_year) in enumerate(ref_key_sets):
                    if _matches_ref_entry(c_key, c_year, e_keys, e_year):
                        hit = True
                        matched_ref_indices.add(idx)
                if not hit:
                    errors.append(f"Metindeki atıf kaynakçada yok: {c_key} ({c_year})")

            for idx, (e_keys, e_year) in enumerate(ref_key_sets):
                if idx not in matched_ref_indices and e_keys:
                    label = sorted(e_keys)[0]
                    errors.append(f"Kaynakçada var, metinde atıf yok: {label} ({e_year})")

            # Dual TÜBİTAK + APA DOI check (BUG-01)
            if _get_nested(active_rules, "references.doi_required", False):
                active_catalog = catalog
                if (
                    active_catalog is None
                    and workspace is not None
                    and workspace.catalog_path.is_file()
                ):
                    active_catalog = workspace.load_catalog()

                records_to_check: list[SourceRecord | dict[str, Any]] = []
                if active_catalog is not None and active_catalog.sources:
                    records_to_check.extend(active_catalog.sources)
                elif legacy_references:
                    records_to_check.extend(legacy_references)

                if records_to_check:
                    errors.extend(_check_dois_in_entries(entries, records_to_check, alias_groups))
                else:
                    warnings.append(
                        "Kaynak kataloğu boş olduğu için DOI eşleştirme kontrolü atlandı"
                    )

    for res in results:
        if not res["ok"]:
            errors.append(f"Kural sağlanmadı: {res['rule']} (değer {res['value']})")

    if strict and warnings:
        errors.extend(f"[strict] {w}" for w in warnings)

    return {
        "ok": len(errors) == 0,
        "file": str(md_path) if md_path is not None else None,
        "results": results,
        "errors": errors,
        "warnings": warnings,
    }


def _iter_docx_paragraphs(doc: Any) -> list[tuple[str, str]]:
    """Yield (text, style_name) across body, tables, and VML textboxes."""
    style_names = {s.style_id: s.name for s in doc.styles}
    out: list[tuple[str, str]] = []
    for p in doc.element.body.iter(qn("w:p")):
        text = "".join(t.text or "" for t in p.iter(qn("w:t")))
        style_el = p.find(qn("w:pPr") + "/" + qn("w:pStyle"))
        sid = style_el.get(qn("w:val")) if style_el is not None else ""
        out.append((text, style_names.get(sid, sid)))
    return out


def verify_t07_template_hash(
    template_path: Path | str | None = None,
    *,
    packs_dir: Path | str | None = None,
    workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Verify the official TÜBİTAK 2209-A T07 DOCX template SHA-256 (``8401F2AE6E0E8D08``)."""
    tpl = (
        Path(template_path)
        if template_path is not None
        else pack_root(PACK_ID, packs_dir=packs_dir, workspace_root=workspace_root)
        / "templates"
        / "official-report-template.docx"
    )
    if not tpl.is_file():
        return {
            "ok": False,
            "path": str(tpl),
            "expected_sha256_16": T07_TEMPLATE_SHA256_16,
            "actual_sha256_16": None,
            "error": f"T07 template file missing: {tpl}",
        }
    actual_full = sha256_file(tpl)
    actual_16 = actual_full[:16].upper()
    ok = actual_16 == T07_TEMPLATE_SHA256_16
    return {
        "ok": ok,
        "path": str(tpl),
        "expected_sha256_16": T07_TEMPLATE_SHA256_16,
        "actual_sha256_16": actual_16,
        "actual_sha256": actual_full,
        "error": None if ok else (
            f"T07 template SHA-256 mismatch: expected {T07_TEMPLATE_SHA256_16}, got {actual_16}"
        ),
    }


def validate_t07_report(
    docx_path: Path | str,
    *,
    template_path: Path | str | None = None,
    check_template_sha256: bool = True,
    workspace: Workspace | None = None,
    catalog: SourceCatalog | None = None,
    draft: bool = False,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate a TÜBİTAK 2209-A T07 final report DOCX."""
    errors: list[str] = []
    warnings: list[str] = []
    checks: dict[str, Any] = {}

    if check_template_sha256:
        tpl_check = verify_t07_template_hash(
            template_path,
            packs_dir=packs_dir,
            workspace_root=workspace.root if workspace is not None else None,
        )
        checks["template"] = tpl_check
        if not tpl_check["ok"]:
            errors.append(str(tpl_check["error"]))

    report_path = Path(docx_path)
    if not report_path.is_file():
        errors.append(f"Sonuç raporu DOCX bulunamadı: {report_path}")
        return {
            "ok": False,
            "file": str(report_path),
            "errors": errors,
            "warnings": warnings,
            "checks": checks,
        }

    validate_ooxml_zip(report_path)
    doc = Document(str(report_path))
    paras = _iter_docx_paragraphs(doc)

    captions: dict[str, list[int]] = {"Şekil": [], "Tablo": []}
    body_text: list[str] = []
    ref_entries: list[str] = []
    in_refs = False

    for text, style in paras:
        stripped = text.strip()
        if style in _CAPTION_STYLES:
            cm = re.match(r"(Şekil|Tablo)\s+(\d+)\.", stripped)
            if cm:
                captions[cm.group(1)].append(int(cm.group(2)))
            continue
        is_heading = _is_docx_heading_style(style)
        if is_heading and _is_docx_references_heading(stripped):
            in_refs = True
            continue
        if is_heading or stripped.startswith(
            ("PROJE YÜRÜTÜCÜSÜNÜN", "AKADEMİK DANIŞMAN", "İMZA", "Tarih")
        ):
            in_refs = False
        if in_refs and stripped:
            ref_entries.append(stripped)
        else:
            body_text.append(text)

    full_body = "\n".join(body_text)
    all_text = "\n".join(t for t, _ in paras)

    # 1. Caption numbering & cross-references
    for kind, nums in captions.items():
        if nums != list(range(1, len(nums) + 1)):
            errors.append(f"{kind} numaraları ardışık değil: {nums}")
        mentioned = {int(n) for n in re.findall(rf"{kind}\s+(\d+)", full_body)}
        for n in sorted(mentioned - set(nums)):
            errors.append(f"Metinde {kind} {n} atfı var ama başlığı (caption) yok")
        for n in sorted(set(nums) - mentioned):
            msg = f"{kind} {n} başlığı var ama metinde atıf yok"
            (warnings if draft else errors).append(msg)

    # 2. Citations vs reference entries + DOI check
    aliases = workspace.load_config().institution_aliases if (
        workspace is not None and workspace.config_path.is_file()
    ) else None
    alias_groups = _build_alias_expansion(aliases)
    cited_raw = extract_citations(full_body, institution_aliases=aliases)
    cited_norm = {(fold_tr(a, ascii_fold=True), y) for a, y in cited_raw}

    ref_key_sets: list[tuple[set[str], str]] = []
    for entry in ref_entries:
        ekeys, eyear = _entry_author_year(entry)
        if not ekeys or not eyear:
            errors.append(f"Kaynak girdisi biçimi tanınmadı: {entry[:60]}")
        ref_key_sets.append((ekeys, eyear))

    matched_refs: set[int] = set()
    for c_key, c_year in sorted(cited_norm):
        hit = False
        c_tokens = {c_key}
        if c_key.split():
            c_tokens.add(c_key.split()[0])
        for tok in list(c_tokens):
            if tok in alias_groups:
                c_tokens |= alias_groups[tok]
        for idx, (ekeys, eyear) in enumerate(ref_key_sets):
            if eyear == c_year and bool(c_tokens & ekeys):
                hit = True
                matched_refs.add(idx)
        if not hit:
            errors.append(f"Metin içi atıf kaynakçada yok: {c_key} ({c_year})")

    for idx, (ekeys, eyear) in enumerate(ref_key_sets):
        if idx not in matched_refs and ekeys and eyear:
            errors.append(f"Kaynakçada var, metinde atıf yok: {sorted(ekeys)[0]} ({eyear})")

    active_catalog = catalog
    if active_catalog is None and workspace is not None and workspace.catalog_path.is_file():
        active_catalog = workspace.load_catalog()
    if active_catalog is not None and active_catalog.sources and ref_entries:
        errors.extend(
            _check_dois_in_entries(ref_entries, list(active_catalog.sources), alias_groups)
        )

    # 3. Placeholders
    placeholders_found: list[str] = []
    for pat in PLACEHOLDER_PATTERNS:
        for m in re.finditer(pat, all_text):
            snippet = all_text[max(0, m.start() - 15) : m.end() + 15].replace("\n", " ")
            placeholders_found.append(snippet)
            errors.append(f"Placeholder/işaret kalmış: '{snippet}'")

    # 4. Required T07 sections present & non-empty
    labels = list(T07_SECTIONS.values())
    texts = [t.strip() for t, _ in paras]
    sections_present: list[str] = []
    empty_sections: list[str] = []
    for sec_key, label in T07_SECTIONS.items():
        sec_idx = next((i for i, t in enumerate(texts) if _is_t07_label(t, label)), None)
        if sec_idx is None:
            errors.append(f"T07 zorunlu bölüm etiketi eksik: {label}")
            continue
        sections_present.append(sec_key)
        nxt = next((x for x in texts[sec_idx + 1 :] if x), "")
        if any(_is_t07_label(nxt, lb) for lb in labels) or nxt.startswith(
            ("PROJE YÜRÜTÜCÜSÜNÜN", "Kaynaklar", "Kaynakça", "Tarih")
        ) or not nxt:
            empty_sections.append(sec_key)
            errors.append(f"T07 bölümü boş: {label}")

    # 5. Mock data leak check (outputs/mock-data.json)
    mock_warnings: list[str] = []
    if workspace is not None:
        mock_file = workspace.outputs_dir / "mock-data.json"
        if mock_file.is_file():
            try:
                mock_data = json.loads(read_text_utf8(mock_file))
            except json.JSONDecodeError:
                mock_data = {}
            for item in mock_data.get("values", []):
                val = item.get("value")
                if not val or len(str(val)) < 3:
                    continue
                if re.search(rf"(?<!\w){re.escape(str(val))}(?!\w)", all_text):
                    msg = f"Mock değer raporda kalmış ({item.get('field', '?')}): '{val}'"
                    mock_warnings.append(msg)
                    warnings.append(msg)

    if strict and warnings:
        errors.extend(f"[strict] {w}" for w in warnings)

    checks.update(
        {
            "captions": captions,
            "reference_entries": len(ref_entries),
            "sections_present": sections_present,
            "empty_sections": empty_sections,
            "placeholders_found": placeholders_found,
            "mock_warnings": mock_warnings,
        }
    )

    return {
        "ok": len(errors) == 0,
        "file": str(report_path),
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
    }


def watch_call_sources(
    *,
    pack_id: str = PACK_ID,
    rules_rel: str | None = None,
    packs_dir: Path | str | None = None,
    workspace_root: Path | str | None = None,
    cache_dir: Path | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Watch TÜBİTAK official call documents strictly allowlisted to ``tubitak.gov.tr``."""
    rules = load_pack_rules(
        pack_id,
        rules_rel,
        packs_dir=packs_dir,
        workspace_root=workspace_root,
    )
    sources = list(rules.get("sources") or [])
    report = watch_sources(
        sources,
        allowed_domains=TUBITAK_ALLOWED_DOMAINS,
        cache_dir=cache_dir,
        client=client,
    )
    report["pack_id"] = pack_id
    return report


def _locate_workspace_doc(
    ws: Workspace,
    doc_key: str,
    fallback_candidates: tuple[str, ...],
) -> Path | None:
    if ws.config_path.is_file():
        cfg = ws.load_config()
        docs = cfg.pack_config.get("documents") or {}
        if isinstance(docs, dict) and docs.get(doc_key):
            try:
                p = ws.safe_path(str(docs[doc_key]))
                if p.is_file():
                    return p
            except ValueError:
                pass
    for rel in fallback_candidates:
        cand = ws.root / rel
        if cand.is_file():
            return cand
    return None


def validate_workspace_tybs(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative validator entry point for proposal & TYBS application stages."""
    norm_stage = (stage or "").strip().lower().replace("_", "-")
    if norm_stage == "final-report":
        return {
            "ok": True,
            "errors": [],
            "warnings": [],
            "checks": {"skipped": "final-report stage"},
        }

    is_proposal_only = norm_stage == "proposal"
    if is_proposal_only:
        doc_path = _locate_workspace_doc(
            ws,
            "proposal",
            ("outputs/drafts/proposal.md", "report/drafts/proposal.md"),
        )
    else:
        doc_path = _locate_workspace_doc(
            ws,
            "tybs",
            (
                "outputs/tybs/tybs-application.md",
                "report/tybs/tybs-application.md",
                "outputs/drafts/tybs-application.md",
            ),
        )
        if doc_path is None and not norm_stage:
            doc_path = _locate_workspace_doc(
                ws,
                "proposal",
                ("outputs/drafts/proposal.md", "report/drafts/proposal.md"),
            )
            if doc_path is not None:
                is_proposal_only = True

    if doc_path is None:
        # Still check workspace budget cap even before drafts exist
        cfg = ws.load_config()
        rules = load_pack_rules(
            PACK_ID,
            cfg.active_pack.rules_file,
            packs_dir=packs_dir,
            workspace_root=ws.root,
        )
        b_results: list[dict[str, Any]] = []
        b_errors: list[str] = []
        b_warnings: list[str] = []
        _check_budget(rules, cfg.pack_config.get("budget"), b_results, b_errors, b_warnings)
        for res in b_results:
            if not res["ok"]:
                b_errors.append(f"Kural sağlanmadı: {res['rule']} (değer {res['value']})")

        msg = (
            "Öneri taslağı (proposal.md) bulunamadı"
            if is_proposal_only
            else "TYBS başvuru metni (tybs-application.md) bulunamadı"
        )
        if norm_stage in {"proposal", "tybs", "tybs-check"} or strict:
            b_errors.append(msg)
        else:
            b_warnings.append(msg)
        return {
            "ok": len(b_errors) == 0,
            "errors": b_errors,
            "warnings": b_warnings,
            "checks": {"budget": b_results, "document_found": False},
        }

    res = validate_tybs_application(
        doc_path,
        workspace=ws,
        tybs_mode=not is_proposal_only,
        strict=strict,
        packs_dir=packs_dir,
    )
    return {
        "ok": res["ok"],
        "errors": res["errors"],
        "warnings": res["warnings"],
        "checks": {
            "document_found": True,
            "file": res["file"],
            "tybs_mode": not is_proposal_only,
            "results": res["results"],
        },
    }


def validate_workspace_t07(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative validator entry point for T07 final report stage."""
    norm_stage = (stage or "").strip().lower().replace("_", "-")
    if norm_stage in {"proposal", "tybs", "tybs-check"}:
        return {
            "ok": True,
            "errors": [],
            "warnings": [],
            "checks": {"skipped": f"{norm_stage} stage"},
        }

    tpl_check = verify_t07_template_hash(packs_dir=packs_dir, workspace_root=ws.root)
    errors: list[str] = []
    warnings: list[str] = []
    if not tpl_check["ok"]:
        errors.append(str(tpl_check["error"]))

    doc_path = _locate_workspace_doc(ws, "final_report", ())
    if doc_path is None:
        for folder in (ws.outputs_dir / "final", ws.root / "report" / "final"):
            if folder.is_dir():
                docx_files = sorted(folder.glob("*.docx"))
                if docx_files:
                    doc_path = docx_files[0]
                    break

    if doc_path is None:
        msg = "T07 sonuç raporu DOCX dosyası (outputs/final/*.docx) bulunamadı"
        if norm_stage == "final-report" or strict:
            errors.append(msg)
        else:
            warnings.append(msg)
        return {
            "ok": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "checks": {"template": tpl_check, "document_found": False},
        }

    res = validate_t07_report(
        doc_path,
        check_template_sha256=False,
        workspace=ws,
        strict=strict,
        packs_dir=packs_dir,
    )
    errors.extend(res["errors"])
    warnings.extend(res["warnings"])
    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "checks": {"template": tpl_check, "report": res["checks"], "file": str(doc_path)},
    }
