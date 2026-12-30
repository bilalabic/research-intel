"""Thesis / Dissertation (Bilingual TR+EN Abstract + Chapters) declarative Domain Pack validator."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from research_intel.core.io_utils import read_text_utf8
from research_intel.core.text import norm_words, parse_markdown_sections, strip_markdown
from research_intel.core.workspace import Workspace
from research_intel.packs.generic_validators import (
    _check_citations_and_references,
    _check_keywords_line,
    _check_placeholders,
    _check_relative_links,
    _check_required_sections,
    _clean_word_count,
    _finalize_result,
    _find_section,
    _get_nested,
    _has_disclosure_statement,
    _load_pack_rules_safe,
    _locate_document,
    _strip_comments,
)


def validate_thesis_workspace(
    ws: Workspace,
    *,
    stage: str | None = None,
    strict: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Declarative graduate thesis validator (chapter structure + bilingual TR/EN abstracts)."""
    rules = _load_pack_rules_safe(ws, "thesis", packs_dir=packs_dir)
    cfg = ws.load_config()
    norm_stage = (stage or "").strip().lower().replace("_", "-") or None

    errors: list[str] = []
    warnings: list[str] = []
    results: list[dict[str, Any]] = []
    checks: dict[str, Any] = {"stage": norm_stage}

    cands = tuple(
        _get_nested(rules, "document_candidates", [])
        or (
            "outputs/drafts/thesis.md",
            "outputs/drafts/dissertation.md",
            "outputs/drafts/thesis-outline.md",
            "outputs/thesis.md",
        )
    )
    doc_path = _locate_document(ws, ("thesis", "dissertation", "outline"), cands)
    if doc_path is None:
        msg = "Thesis manuscript/outline (outputs/drafts/thesis.md) not found"
        if (
            norm_stage
            in {"proposal", "literature", "methodology", "findings", "writing", "defense-ready"}
            or strict
        ):
            errors.append(msg)
        else:
            warnings.append(msg)
        checks["document_found"] = False
        return _finalize_result(errors, warnings, checks, strict=strict)

    md_text = read_text_utf8(doc_path)
    secs = parse_markdown_sections(md_text, max_level=3)
    checks["document_found"] = True
    checks["file"] = str(doc_path)

    # 1. Bilingual Turkish (Özet) + English (Abstract) verification
    bi_cfg = rules.get("bilingual_abstract") or {}
    require_bilingual = cfg.pack_config.get(
        "require_bilingual_abstract", bool(bi_cfg.get("required", True))
    )
    tr_aliases = list(bi_cfg.get("tr_aliases") or ["ozet", "turkce ozet"])
    en_aliases = list(bi_cfg.get("en_aliases") or ["abstract", "english abstract"])
    abs_min = int(bi_cfg.get("min_words", 50))
    abs_max = int(bi_cfg.get("max_words", 350))

    tr_sec = _find_section(secs, tr_aliases)
    en_sec = _find_section(secs, en_aliases, exclude_headings={tr_sec[0]} if tr_sec else None)

    bilingual_check: dict[str, Any] = {
        "required": bool(require_bilingual),
        "tr_found": tr_sec is not None,
        "en_found": en_sec is not None,
    }

    if require_bilingual:
        if tr_sec is None:
            errors.append("Bilingual thesis requirement failed: Turkish 'Özet' section is missing")
        if en_sec is None:
            errors.append(
                "Bilingual thesis requirement failed: English 'Abstract' section is missing"
            )
    else:
        if tr_sec is None and en_sec is None:
            errors.append("Thesis must include an Abstract ('Özet' or 'Abstract') section")

    for label, sec in (("Özet (TR)", tr_sec), ("Abstract (EN)", en_sec)):
        if sec is None:
            continue
        words = _clean_word_count(sec[1])
        bilingual_check[f"{label}_words"] = words
        if words < abs_min:
            errors.append(f"Thesis {label} too short: {words} words (minimum {abs_min})")
        elif words > abs_max:
            errors.append(f"Thesis {label} exceeds word limit: {words} words (maximum {abs_max})")

    if tr_sec is not None and en_sec is not None:
        kw_line_re = re.compile(
            r"(?:^|\n)\s*(?:[-*•]\s*)?\**(?:anahtar\s+kelimeler|anahtar\s+s[oö]zc[uü]kler|"
            r"keywords?|key\s+words?)\**\s*[:\-]\**[^\n]*",
            flags=re.IGNORECASE,
        )
        tr_clean = kw_line_re.sub("", _strip_comments(tr_sec[1]))
        en_clean = kw_line_re.sub("", _strip_comments(en_sec[1]))
        tr_norm = norm_words(strip_markdown(tr_clean))
        en_norm = norm_words(strip_markdown(en_clean))
        if tr_norm and tr_norm == en_norm:
            errors.append(
                "Bilingual thesis 'Özet' and 'Abstract' contain identical text; "
                "provide distinct Turkish and English abstracts"
            )
    checks["bilingual_abstract"] = bilingual_check

    # 1b. Enforce thesis bilingual_abstract keywords_min / keywords_max bounds
    kw_min = bi_cfg.get("keywords_min")
    kw_max = bi_cfg.get("keywords_max")
    if kw_min is not None and kw_max is not None:
        tr_kw_found = _check_keywords_line(
            secs,
            md_text,
            min_kw=int(kw_min),
            max_kw=int(kw_max),
            aliases=("anahtar kelimeler", "anahtar sozcukler"),
            errors=errors,
            warnings=warnings,
            missing_severity="ignore",
            label="thesis TR keywords",
            results=results,
        )
        en_kw_found = _check_keywords_line(
            secs,
            md_text,
            min_kw=int(kw_min),
            max_kw=int(kw_max),
            aliases=("keywords", "key words"),
            errors=errors,
            warnings=warnings,
            missing_severity="ignore",
            label="thesis EN keywords",
            results=results,
        )
        bilingual_check["tr_keywords_found"] = tr_kw_found
        bilingual_check["en_keywords_found"] = en_kw_found
        if not tr_kw_found and not en_kw_found:
            warnings.append(
                f"Recommended thesis keywords line missing (expected {kw_min}-{kw_max} keywords)"
            )

    # 2. Required chapters (stage-aware)
    _check_required_sections(
        secs,
        rules.get("required_chapters", []),
        md_text=md_text,
        stage=norm_stage,
        errors=errors,
        results=results,
    )

    # 3. Ethics / Originality declaration
    ethics_cfg = rules.get("ethics_declaration") or {}
    ethics_stages = set(ethics_cfg.get("stages") or ["writing", "defense-ready"])
    need_ethics = (
        norm_stage is None
        or norm_stage in ethics_stages
        or cfg.privacy_policy.ethics_approval_required
    )
    if need_ethics:
        eth_aliases = list(
            ethics_cfg.get("aliases")
            or [
                "ethics",
                "ethical approval",
                "declaration of originality",
                "etik",
                "etik kurul",
                "ozgunluk beyani",
            ]
        )
        has_ethics = _has_disclosure_statement(secs, md_text, eth_aliases)
        checks["ethics_declaration"] = has_ethics
        if not has_ethics:
            errors.append(
                "Thesis ethics/originality declaration missing (add an Ethics/Originality "
                "section or labeled statement)"
            )

    # 4. Citations, placeholders, relative links
    checks["citations"] = _check_citations_and_references(
        secs, rules, ws, citation_mode="author-year", errors=errors, warnings=warnings
    )
    checks["placeholders"] = _check_placeholders(md_text, rules, errors)
    checks["relative_links"] = _check_relative_links(md_text, errors)
    checks["sections"] = results
    return _finalize_result(errors, warnings, checks, strict=strict)


__all__ = ["validate_thesis_workspace"]
