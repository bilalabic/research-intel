"""Language-parameterized academic writing linter (``locale: tr | en``)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from research_intel.core.io_utils import read_text_utf8
from research_intel.core.text import (
    fold_tr,
    parse_markdown_sections,
    parse_pipe_tables,
    strip_markdown,
)
from research_intel.core.workspace import Workspace
from research_intel.rules import SUPPORTED_WRITING_LOCALES, load_writing_rules
from research_intel.schemas.common import Locale

_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_NUM_PREFIX_RE = re.compile(r"^\s*\d+(?:\.\d+)*\.?\s*")
_TRAILING_WEIGHT_RE = re.compile(r"(?:%\s*\d+[.,]?\d*|\d+[.,]?\d*\s*%)\s*$")
_LIST_ITEM_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+")
GENERATED_REPORT_MARKER = "<!-- ri-generated-report -->"
_GENERATED_REPORT_FILENAMES: frozenset[str] = frozenset(
    {"ai-disclosure.md", "living-watch.md"}
)


def is_generated_report(path: Path, text: str | None = None) -> bool:
    """Return True if ``path`` is a machine-generated system report (living-watch/ai-disclosure)."""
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


def strip_noise(md: str) -> str:
    """Blank out fenced code blocks and HTML comments while preserving line numbers."""
    normalized = md.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")

    def _keep_newlines(match: re.Match[str]) -> str:
        return "\n" * match.group(0).count("\n")

    cleaned = _FENCE_RE.sub(_keep_newlines, normalized)
    cleaned = _COMMENT_RE.sub(_keep_newlines, cleaned)
    return cleaned


def _build_line_index(text: str) -> list[int]:
    idx: list[int] = []
    line = 1
    for ch in text:
        idx.append(line)
        if ch == "\n":
            line += 1
    idx.append(line)
    return idx


def _section_line_map(md: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for line_no, line in enumerate(md.splitlines(), start=1):
        match = _HEADING_RE.match(line)
        if match:
            out.append((line_no, match.group(2).strip()))
    return out


def _section_levels(md: str) -> dict[str, int]:
    levels: dict[str, int] = {}
    for line in md.splitlines():
        match = _HEADING_RE.match(line)
        if match:
            title = match.group(2).strip()
            levels.setdefault(title, len(match.group(1)))
    return levels


def _is_h1_doc_title_or_empty(
    title: str,
    body: str,
    keys: list[str],
    section_levels: dict[str, int],
) -> bool:
    """Return True if a heading is an empty-body header or an H1 document title block."""
    if not strip_markdown(body).strip():
        return True
    if section_levels.get(title) == 1:
        t_fold = fold_tr(title.strip(), ascii_fold=False)
        stripped = _NUM_PREFIX_RE.sub("", t_fold).strip()
        # Keep genuine standalone section H1s like '# Özet', '# Abstract', '# 1. Giriş',
        # but skip multi-word H1 document titles where a keyword merely appears mid-title.
        starts_with_key = any(
            t_fold.startswith(fold_tr(k.strip(), ascii_fold=False))
            or stripped.startswith(fold_tr(k.strip(), ascii_fold=False))
            for k in keys
            if k.strip()
        )
        if not starts_with_key:
            return True
    return False


def _section_of(line_no: int, section_lines: list[tuple[int, str]], fallback: str) -> str:
    current = fallback
    for start, title in section_lines:
        if start <= line_no:
            current = title
        else:
            break
    return current


def _title_line(section_lines: list[tuple[int, str]], title: str) -> int:
    for start, heading in section_lines:
        if heading == title:
            return start
    return 1


def _quote(text: str, start: int, end: int, width: int = 72) -> str:
    lo = text.rfind("\n", 0, start) + 1
    hi = text.find("\n", end)
    if hi == -1:
        hi = len(text)
    snippet = re.sub(r"\s+", " ", text[lo:hi].strip())
    if len(snippet) > width:
        rel = start - lo
        half = width // 2
        a = max(0, rel - half)
        snippet = ("…" if a > 0 else "") + snippet[a : a + width] + "…"
    return snippet


def _shorten(text: str, width: int = 72) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    return cleaned if len(cleaned) <= width else cleaned[: width - 1] + "…"


def _title_matches_key(title: str, key: str) -> bool:
    t_fold = fold_tr(title.strip(), ascii_fold=False)
    k_fold = fold_tr(key.strip(), ascii_fold=False)
    if not k_fold:
        return False
    if t_fold.startswith(k_fold):
        return True
    stripped = _NUM_PREFIX_RE.sub("", t_fold).strip()
    if stripped.startswith(k_fold):
        return True
    # Keyword containment for non-numeric section cues (e.g. "objectives" in "Research Objectives")
    if not k_fold[0].isdigit() and k_fold in stripped:
        return True
    return False


def _find_matching_sections(
    sections: dict[str, str],
    keys: list[str],
) -> list[tuple[str, str]]:
    matched: list[tuple[str, str]] = []
    for title, body in sections.items():
        if any(_title_matches_key(title, key) for key in keys):
            matched.append((title, body))
    return matched


def _warn(
    *,
    check_id: str,
    section: str,
    line: int,
    quote: str,
    message: str,
    suggestion: str,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "section": section,
        "line": line,
        "quote": quote,
        "message": message,
        "suggestion": suggestion,
    }


def _check_patterns(
    md: str,
    rules: dict[str, Any],
    section_lines: list[tuple[int, str]],
    line_idx: list[int],
    untitled_label: str,
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    for entry in rules.get("patterns", []):
        raw_pat = entry.get("pattern")
        if not raw_pat:
            continue
        try:
            rx = re.compile(raw_pat, re.IGNORECASE)
        except re.error:
            continue
        secs_filter = entry.get("sections") or []
        for match in rx.finditer(md):
            ln = line_idx[match.start()] if match.start() < len(line_idx) else line_idx[-1]
            sec_title = _section_of(ln, section_lines, untitled_label)
            if secs_filter and not any(_title_matches_key(sec_title, p) for p in secs_filter):
                continue
            warnings.append(
                _warn(
                    check_id=str(entry["id"]),
                    section=sec_title,
                    line=ln,
                    quote=_quote(md, match.start(), match.end()),
                    message=str(entry["message"]),
                    suggestion=str(entry["suggestion"]),
                )
            )
    return warnings


def _check_abstract_scope(
    sections: dict[str, str],
    rules: dict[str, Any],
    section_lines: list[tuple[int, str]],
    section_levels: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    abstract_keys = list(rules.get("abstract_sections") or [])
    hints_map = rules.get("abstract_scope_hints") or {}
    if not abstract_keys or not hints_map:
        return warnings

    levels = section_levels or {}
    matches = [
        (title, body)
        for title, body in _find_matching_sections(sections, abstract_keys)
        if not _is_h1_doc_title_or_empty(title, body, abstract_keys, levels)
    ]
    if not matches:
        return warnings

    title, body = matches[0]
    text_folded = fold_tr(strip_markdown(body), ascii_fold=False)
    ln = _title_line(section_lines, title)
    tmpl = rules.get("messages", {}).get("abstract_scope_missing", {})
    for category, words in hints_map.items():
        folded_words = [fold_tr(str(w), ascii_fold=False) for w in words]
        if folded_words and not any(w in text_folded for w in folded_words):
            warnings.append(
                _warn(
                    check_id="abstract-scope-missing",
                    section=title,
                    line=ln,
                    quote=str(tmpl.get("quote", "{category}")).format(category=category),
                    message=str(tmpl.get("message", "Missing '{category}'")).format(
                        category=category
                    ),
                    suggestion=str(tmpl.get("suggestion", "Add '{category}'")).format(
                        category=category
                    ),
                )
            )
    return warnings


def _check_objectives_measurable(
    sections: dict[str, str],
    rules: dict[str, Any],
    section_lines: list[tuple[int, str]],
) -> list[dict[str, Any]]:
    obj_keys = list(rules.get("objectives_sections") or [])
    pat = (rules.get("objectives_measurable") or {}).get("pattern")
    if not obj_keys or not pat:
        return []
    matches = _find_matching_sections(sections, obj_keys)
    if not matches:
        return []

    title, body = matches[0]
    if re.search(pat, strip_markdown(body), re.IGNORECASE):
        return []
    tmpl = rules.get("messages", {}).get("unmeasured_objective", {})
    return [
        _warn(
            check_id="unmeasured-objective",
            section=title,
            line=_title_line(section_lines, title),
            quote=str(tmpl.get("quote", "No measurable objective threshold")),
            message=str(tmpl.get("message", "Objectives section lacks measurable target.")),
            suggestion=str(tmpl.get("suggestion", "Add a numeric threshold to objectives.")),
        )
    ]


def _check_citations_present(
    sections: dict[str, str],
    rules: dict[str, Any],
    section_lines: list[tuple[int, str]],
    section_levels: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    cite_keys = list(rules.get("citation_sections") or [])
    pat = (rules.get("citation") or {}).get("pattern")
    if not cite_keys or not pat:
        return []
    levels = section_levels or {}
    matches = [
        (title, body)
        for title, body in _find_matching_sections(sections, cite_keys)
        if not _is_h1_doc_title_or_empty(title, body, cite_keys, levels)
    ]
    if not matches:
        return []

    title, body = matches[0]
    if re.search(pat, body):
        return []
    tmpl = rules.get("messages", {}).get("missing_citation", {})
    return [
        _warn(
            check_id="missing-citation",
            section=title,
            line=_title_line(section_lines, title),
            quote=str(tmpl.get("quote", "No citation found")),
            message=str(tmpl.get("message", "Background section contains no citations.")),
            suggestion=str(tmpl.get("suggestion", "Support claims with verified citations.")),
        )
    ]


def _check_work_plan_metrics(
    sections: dict[str, str],
    rules: dict[str, Any],
    section_lines: list[tuple[int, str]],
) -> list[dict[str, Any]]:
    wp_keys = list(rules.get("work_plan_sections") or [])
    raw_cols = rules.get("work_plan_metric_columns") or []
    col_keys = [fold_tr(str(k), ascii_fold=False) for k in raw_cols]
    pat = (rules.get("success_metric_number") or {}).get("pattern")
    if not wp_keys or not col_keys or not pat:
        return []
    matches = _find_matching_sections(sections, wp_keys)
    if not matches:
        return []

    title, body = matches[0]
    tables = parse_pipe_tables(body)
    if not tables:
        return []

    base_line = _title_line(section_lines, title)
    tmpl = rules.get("messages", {}).get("unmeasured_success_metric", {})
    warnings: list[dict[str, Any]] = []

    for table in tables:
        if not table:
            continue
        headers = list(table[0].keys())
        metric_col = next(
            (h for h in headers if any(k in fold_tr(h, ascii_fold=False) for k in col_keys)),
            None,
        )
        if metric_col is None:
            continue
        for row in table:
            cell = row.get(metric_col, "").strip()
            if not cell:
                continue
            metric_text = _TRAILING_WEIGHT_RE.sub("", cell).strip(" —–-")
            if not metric_text:
                metric_text = cell
            if not re.search(pat, metric_text, re.IGNORECASE):
                warnings.append(
                    _warn(
                        check_id="unmeasured-success-metric",
                        section=title,
                        line=base_line,
                        quote=_shorten(cell),
                        message=str(
                            tmpl.get(
                                "message",
                                "Success metric cell contains no measurable criterion.",
                            )
                        ),
                        suggestion=str(
                            tmpl.get("suggestion", "Add a numeric threshold to the success metric.")
                        ),
                    )
                )
    return warnings


def _split_prose_blocks(body: str) -> list[str]:
    """Split a Markdown section body into prose/list blocks without merging bullets or tables."""
    blocks: list[str] = []
    buf: list[str] = []

    def _flush() -> None:
        if buf:
            blocks.append("\n".join(buf))
            buf.clear()

    for ln in body.splitlines():
        stripped = ln.strip()
        if not stripped or stripped.startswith("|"):
            _flush()
            continue
        if _LIST_ITEM_LINE_RE.match(ln):
            _flush()
            buf.append(ln)
            continue
        buf.append(ln)
    _flush()
    return blocks


def _check_long_sentences(
    sections: dict[str, str],
    rules: dict[str, Any],
    section_lines: list[tuple[int, str]],
) -> list[dict[str, Any]]:
    max_words = int((rules.get("long_sentence_words") or {}).get("max_words", 40))
    tmpl = rules.get("messages", {}).get("long_sentence", {})
    warnings: list[dict[str, Any]] = []

    for title, body in sections.items():
        long_count = 0
        for block in _split_prose_blocks(body):
            plain = strip_markdown(block)
            for sentence in re.split(r"(?<=[.!?])\s+|\n{2,}", plain):
                if len(sentence.split()) > max_words:
                    long_count += 1
        if long_count > 0:
            warnings.append(
                _warn(
                    check_id="long-sentence",
                    section=title,
                    line=_title_line(section_lines, title),
                    quote=str(tmpl.get("quote", "{count} sentence(s) > {max_words} words")).format(
                        count=long_count, max_words=max_words
                    ),
                    message=str(
                        tmpl.get("message", "{count} sentence(s) exceed {max_words} words.")
                    ).format(count=long_count, max_words=max_words),
                    suggestion=str(tmpl.get("suggestion", "Split long sentences for clarity.")),
                )
            )
    return warnings


def resolve_writing_locale(
    *,
    lang: str | None = None,
    workspace: Workspace | None = None,
    target_path: Path | None = None,
) -> Locale:
    """Resolve writing lint locale from explicit flag, workspace.json, or default ``tr``."""
    if lang is not None:
        normalized = lang.strip().lower()
        if normalized not in SUPPORTED_WRITING_LOCALES:
            raise ValueError(
                f"Unsupported locale {lang!r}; expected one of {sorted(SUPPORTED_WRITING_LOCALES)}."
            )
        return normalized  # type: ignore[return-value]

    ws = workspace
    if ws is None and target_path is not None:
        root = Workspace.find_root(target_path)
        if root is not None:
            ws = Workspace(root)

    if ws is not None:
        try:
            return ws.load_config().locale
        except Exception:  # noqa: BLE001
            pass

    return "tr"


def lint_markdown_text(
    raw_md: str,
    *,
    lang: Locale = "tr",
    file_label: str = "<memory>",
    strict: bool = False,
) -> dict[str, Any]:
    """Lint raw Markdown text using bundled ``writing-{lang}.json`` rules."""
    rules = load_writing_rules(lang)
    untitled = "(başlıksız)" if lang == "tr" else "(untitled)"

    max_words = int((rules.get("long_sentence_words") or {}).get("max_words", 40))

    if not raw_md.strip():
        return {
            "file": file_label,
            "locale": lang,
            "ok": True,
            "strict": strict,
            "warnings": [],
            "warning_count": 0,
            "max_sentence_words": max_words,
        }

    cleaned = strip_noise(raw_md)
    sections = parse_markdown_sections(cleaned, max_level=3)
    section_lines = _section_line_map(cleaned)
    section_levels = _section_levels(cleaned)
    line_idx = _build_line_index(cleaned)

    warnings: list[dict[str, Any]] = []
    warnings.extend(_check_patterns(cleaned, rules, section_lines, line_idx, untitled))
    warnings.extend(_check_work_plan_metrics(sections, rules, section_lines))
    warnings.extend(_check_objectives_measurable(sections, rules, section_lines))
    warnings.extend(_check_citations_present(sections, rules, section_lines, section_levels))
    warnings.extend(_check_long_sentences(sections, rules, section_lines))
    warnings.extend(_check_abstract_scope(sections, rules, section_lines, section_levels))

    warnings.sort(key=lambda item: (int(item["line"]), str(item["id"])))
    ok = (len(warnings) == 0) if strict else True
    return {
        "file": file_label,
        "locale": lang,
        "ok": ok,
        "strict": strict,
        "warnings": warnings,
        "warning_count": len(warnings),
        "max_sentence_words": int((rules.get("long_sentence_words") or {}).get("max_words", 40)),
    }


def check_writing(
    path: Path | str,
    *,
    lang: str | None = None,
    workspace: Workspace | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Read a Markdown file and run locale-parameterized academic writing lint."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Markdown file not found: {target}")
    resolved_locale = resolve_writing_locale(lang=lang, workspace=workspace, target_path=target)
    raw = read_text_utf8(target)
    return lint_markdown_text(
        raw,
        lang=resolved_locale,
        file_label=str(target),
        strict=strict,
    )


__all__ = [
    "GENERATED_REPORT_MARKER",
    "check_writing",
    "is_generated_report",
    "lint_markdown_text",
    "resolve_writing_locale",
    "strip_noise",
]
