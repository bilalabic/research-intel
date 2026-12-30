"""Zero-Python declarative custom Domain Pack validation engine (R23-070).

Allows custom user packs (under ``<workspace>/.research/packs/<pack_id>/`` or
``~/.research-intel/packs/<pack_id>/``) to declare rich document and catalog
validation rules purely in JSON without ever executing arbitrary user Python.

Supported declarative rule blocks:
- ``document_candidates`` / ``require_document`` / ``require_document_stages``
- ``required_sections`` (Turkish/English alias matching, subsection aggregation,
  ``min_chars`` / ``max_chars`` / ``min_words`` / ``max_words``)
- ``word_bounds`` (whole-document and/or per-section min/max word limits)
- ``forbidden_patterns`` / ``required_patterns`` / ``placeholders`` (ReDoS-bounded
  regex evaluation over comment/fence-stripped prose)
- ``table_checks`` (word-bounded column matching, row bounds, non-empty cells,
  locale-aware numeric column sums and Total/Toplam row reconciliation)
- ``min_verified_sources`` (catalog verification count, L1 minimum, DOI check,
  and blocked/retracted source guard)
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from research_intel.core.io_utils import read_text_utf8
from research_intel.core.security import PathEscapeError, resolve_safe_path
from research_intel.core.text import (
    fold_tr,
    is_generated_report,
    parse_pipe_tables,
    strip_fenced_blocks,
    strip_markdown,
)
from research_intel.core.workspace import Workspace
from research_intel.packs.registry import load_pack_rules
from research_intel.schemas.common import (
    VERIFIED_EVIDENCE_TIERS,
    EvidenceTier,
    VerificationStatus,
)

Severity = Literal["error", "warning"]

MAX_REGEX_PATTERN_LEN = 256
MAX_REGEX_NESTING = 8
MAX_REGEX_REPEAT = 200
MAX_REGEX_UNBOUNDED_QUANTIFIERS = 2
MAX_REGEX_SCAN_CHARS = 500_000

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_LEADING_SECTION_NUM_RE = re.compile(
    r"^(?:(?:chapter|section|bolum|part)\s+\d+\s*[:.\-–—]?\s*|\d+(?:\.\d+)*\.?\s+)",
    re.IGNORECASE,
)
_WORD_TOKEN_RE = re.compile(r"\b[^\W_]+(?:[-'’][^\W_]+)*\b")
_BRACE_QUANT_RE = re.compile(r"\{(\d*)(?:,(\d*))?\}")
_INLINE_FLAG_GROUP_RE = re.compile(r"\(\?[aiLmsux]+(?:-[imsx]+)?(?::|\))")
_BACKREF_RE = re.compile(r"(?:\\(?:[1-9]\d*|g<[^>]+>)|\(\?P=[^)]+\))")
_CURRENCY_RE = re.compile(
    r"(?i)(?:\b(?:tl|try|usd|eur|gbp)\b|[₺€$£])",
)


class UnsafeRegexError(ValueError):
    """Raised when a declarative pack regex exceeds safety or ReDoS bounds."""


def _normalize_stage_token(stage: str | None) -> str | None:
    if stage is None:
        return None
    cleaned = stage.strip().lower().replace("_", "-")
    return cleaned or None


def _stage_applies(allowed_stages: list[str] | None, current_stage: str | None) -> bool:
    if not allowed_stages or current_stage is None:
        return True
    normalized = {_normalize_stage_token(s) for s in allowed_stages if s}
    return current_stage in normalized


def _normalize_heading(raw_heading: str) -> str:
    folded = fold_tr(raw_heading, ascii_fold=True)
    folded = _LEADING_SECTION_NUM_RE.sub("", folded)
    folded = re.sub(r"[^a-z0-9\s]+", " ", folded)
    return re.sub(r"\s+", " ", folded).strip()


def _strip_comments(text: str) -> str:
    return _HTML_COMMENT_RE.sub("", text)


def _count_words(text: str) -> int:
    cleaned = strip_markdown(_strip_comments(strip_fenced_blocks(text, preserve_newlines=False)))
    return len(_WORD_TOKEN_RE.findall(cleaned))


def _count_chars(text: str) -> int:
    cleaned = strip_markdown(_strip_comments(strip_fenced_blocks(text, preserve_newlines=False)))
    return len(re.sub(r"\s+", " ", cleaned).strip())


def _is_quantifier_at(pattern: str, idx: int) -> tuple[bool, int, bool, bool, bool]:
    """Inspect quantifier starting at ``idx``.

    Returns ``(is_quant, next_idx, is_multi, is_unbounded, can_match_empty)``.
    """
    n = len(pattern)
    if idx >= n:
        return False, idx, False, False, False
    ch = pattern[idx]
    if ch in "*+":
        nxt = idx + 1
        if nxt < n and pattern[nxt] in "?+":
            nxt += 1
        return True, nxt, True, True, ch == "*"
    if ch == "?":
        nxt = idx + 1
        if nxt < n and pattern[nxt] in "?+":
            nxt += 1
        return True, nxt, False, False, True
    if ch == "{":
        m = _BRACE_QUANT_RE.match(pattern, idx)
        if m and (m.group(1) or m.group(2)):
            lo = int(m.group(1)) if m.group(1) else 0
            hi_raw = m.group(2)
            if lo > MAX_REGEX_REPEAT:
                raise UnsafeRegexError(
                    f"Regex quantifier lower bound {lo} exceeds safe maximum ({MAX_REGEX_REPEAT})."
                )
            if hi_raw is not None and hi_raw != "":
                hi = int(hi_raw)
                if hi > MAX_REGEX_REPEAT:
                    raise UnsafeRegexError(
                        f"Regex quantifier upper bound {hi} exceeds safe maximum "
                        f"({MAX_REGEX_REPEAT})."
                    )
                multi = hi > 1
                unbounded = False
            elif hi_raw == "":
                multi = True
                unbounded = True
            else:
                multi = lo > 1
                unbounded = False
            nxt = m.end()
            if nxt < n and pattern[nxt] in "?+":
                nxt += 1
            return True, nxt, multi, unbounded, lo == 0
    return False, idx, False, False, False


def _validate_safe_regex_pattern(pattern: str) -> None:
    """Statically reject ReDoS-prone or unbounded regex patterns before compilation."""
    if not isinstance(pattern, str) or not pattern:
        raise UnsafeRegexError("Regex pattern must be a non-empty string.")
    if len(pattern) > MAX_REGEX_PATTERN_LEN:
        raise UnsafeRegexError(
            f"Regex pattern length ({len(pattern)}) exceeds safe limit ({MAX_REGEX_PATTERN_LEN})."
        )
    if "\x00" in pattern:
        raise UnsafeRegexError("Regex pattern must not contain NUL bytes.")

    # Strip character-class interiors when scanning for backrefs and structure.
    stripped_for_backref: list[str] = []
    # Stack entries: [had_inner_quant, had_alt, entry_prev_unbounded, any_branch_unbounded, zero_w]
    group_stack: list[list[bool]] = []
    unbounded_count = 0
    prev_unbounded = False
    i = 0
    n = len(pattern)

    def _record_atom_quantifier(after_idx: int) -> int:
        nonlocal unbounded_count, prev_unbounded
        is_q, next_i, _is_multi, is_unbounded, can_match_empty = _is_quantifier_at(
            pattern, after_idx
        )
        if is_q:
            if group_stack:
                group_stack[-1][0] = True
            if is_unbounded:
                unbounded_count += 1
                if unbounded_count > MAX_REGEX_UNBOUNDED_QUANTIFIERS:
                    raise UnsafeRegexError(
                        "Pattern exceeds safe maximum of "
                        f"{MAX_REGEX_UNBOUNDED_QUANTIFIERS} unbounded quantifiers (ReDoS risk)."
                    )
                if prev_unbounded:
                    raise UnsafeRegexError(
                        "Consecutive unbounded quantifiers rejected (polynomial ReDoS risk)."
                    )
                prev_unbounded = True
            elif not can_match_empty:
                prev_unbounded = False
            return next_i
        prev_unbounded = False
        return after_idx

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                raise UnsafeRegexError("Trailing escape in regex pattern.")
            nxt_ch = pattern[i + 1]
            atom_end = i + 2
            if nxt_ch == "x" and i + 4 <= n:
                atom_end = i + 4
            elif nxt_ch == "u" and i + 6 <= n:
                atom_end = i + 6
            elif nxt_ch == "U" and i + 10 <= n:
                atom_end = i + 10
            stripped_for_backref.append(pattern[i:atom_end])
            if nxt_ch in "bBAZ":
                # Zero-width assertion: does not separate consecutive unbounded quantifiers.
                i = atom_end
                continue
            i = _record_atom_quantifier(atom_end)
            continue

        if ch == "[":
            j = i + 1
            if j < n and pattern[j] == "^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                if pattern[j] == "\\":
                    if j + 1 >= n:
                        raise UnsafeRegexError("Trailing escape inside character class.")
                    j += 2
                else:
                    j += 1
            if j >= n:
                raise UnsafeRegexError("Unclosed character class in regex pattern.")
            i = _record_atom_quantifier(j + 1)
            continue

        stripped_for_backref.append(ch)

        if ch in "^$":
            i += 1
            continue

        if ch == "|":
            if group_stack:
                group_stack[-1][1] = True
                if prev_unbounded:
                    group_stack[-1][3] = True
                prev_unbounded = group_stack[-1][2]
            else:
                prev_unbounded = False
            i += 1
            continue

        if ch == "(":
            if i + 1 < n and pattern[i + 1] == "?":
                if pattern.startswith("(?P=", i):
                    raise UnsafeRegexError(
                        "Named backreferences are forbidden in declarative rules."
                    )
                if pattern.startswith("(?#", i):
                    end_comment = pattern.find(")", i + 3)
                    if end_comment == -1:
                        raise UnsafeRegexError("Unclosed regex comment group.")
                    i = end_comment + 1
                    continue
                flag_match = _INLINE_FLAG_GROUP_RE.match(pattern, i)
                if flag_match and flag_match.group(0).endswith(")"):
                    # Standalone inline flag like (?i); does not open a group or consume chars.
                    i = flag_match.end()
                    continue
            if len(group_stack) >= MAX_REGEX_NESTING:
                raise UnsafeRegexError(
                    f"Regex group nesting exceeds safe maximum ({MAX_REGEX_NESTING})."
                )
            is_zero_width = False
            next_pos = i + 1
            if i + 1 < n and pattern[i + 1] == "?":
                flag_match = _INLINE_FLAG_GROUP_RE.match(pattern, i)
                if flag_match and flag_match.group(0).endswith(":"):
                    next_pos = flag_match.end()
                elif pattern.startswith("(?P<", i):
                    end_name = pattern.find(">", i + 4)
                    next_pos = (end_name + 1) if end_name != -1 else i + 2
                elif pattern.startswith(("(?<=", "(?<!"), i):
                    is_zero_width = True
                    next_pos = i + 4
                elif pattern.startswith(("(?=", "(?!"), i):
                    is_zero_width = True
                    next_pos = i + 3
                elif pattern.startswith(("(?:", "(?>"), i):
                    next_pos = i + 3
            group_stack.append([False, False, prev_unbounded, False, is_zero_width])
            i = next_pos
            continue

        if ch == ")":
            if not group_stack:
                i += 1
                continue
            (
                had_inner_quant,
                had_alt,
                entry_prev_unbounded,
                any_branch_unbounded,
                is_zero_width,
            ) = group_stack.pop()
            is_q, next_i, is_multi, is_unbounded, can_match_empty = _is_quantifier_at(
                pattern, i + 1
            )
            if is_q and is_multi:
                if had_inner_quant:
                    raise UnsafeRegexError(
                        "Nested quantified group rejected (catastrophic backtracking / ReDoS risk)."
                    )
                if had_alt:
                    raise UnsafeRegexError(
                        "Quantified alternation group rejected (ReDoS risk)."
                    )
            if is_unbounded:
                unbounded_count += 1
                if unbounded_count > MAX_REGEX_UNBOUNDED_QUANTIFIERS:
                    raise UnsafeRegexError(
                        "Pattern exceeds safe maximum of "
                        f"{MAX_REGEX_UNBOUNDED_QUANTIFIERS} unbounded quantifiers (ReDoS risk)."
                    )
                if entry_prev_unbounded:
                    raise UnsafeRegexError(
                        "Consecutive unbounded quantifiers rejected (polynomial ReDoS risk)."
                    )
            if group_stack:
                if is_q or had_inner_quant:
                    group_stack[-1][0] = True
                if had_alt:
                    group_stack[-1][1] = True
            if is_unbounded:
                prev_unbounded = True
            elif is_zero_width:
                prev_unbounded = entry_prev_unbounded
            elif can_match_empty:
                prev_unbounded = entry_prev_unbounded or prev_unbounded or any_branch_unbounded
            else:
                prev_unbounded = prev_unbounded or any_branch_unbounded
            i = next_i if is_q else i + 1
            continue

        # Stray quantifier without preceding atom (e.g. invalid syntax) or normal literal / '.'.
        is_q, next_i, _is_multi, is_unbounded, _can_empty = _is_quantifier_at(pattern, i)
        if is_q:
            if group_stack:
                group_stack[-1][0] = True
            if is_unbounded:
                unbounded_count += 1
                if unbounded_count > MAX_REGEX_UNBOUNDED_QUANTIFIERS:
                    raise UnsafeRegexError(
                        "Pattern exceeds safe maximum of "
                        f"{MAX_REGEX_UNBOUNDED_QUANTIFIERS} unbounded quantifiers (ReDoS risk)."
                    )
                if prev_unbounded:
                    raise UnsafeRegexError(
                        "Consecutive unbounded quantifiers rejected (polynomial ReDoS risk)."
                    )
                prev_unbounded = True
            i = next_i
            continue

        i = _record_atom_quantifier(i + 1)

    outside_classes = "".join(stripped_for_backref)
    if _BACKREF_RE.search(outside_classes):
        raise UnsafeRegexError("Regex backreferences are forbidden in declarative pack rules.")


def compile_safe_regex(pattern: str, *, case_insensitive: bool = False) -> re.Pattern[str]:
    """Validate and compile a bounded regex safe against catastrophic backtracking."""
    _validate_safe_regex_pattern(pattern)
    flags = re.IGNORECASE if case_insensitive else 0
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise UnsafeRegexError(f"Invalid regex pattern {pattern!r}: {exc}") from exc


def _parse_aggregated_sections(md: str) -> dict[str, str]:
    """Parse Markdown sections aggregating child subsections into parent headings.

    Respects CommonMark code fences so ``#`` inside fenced blocks is ignored.
    """
    text = md.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    entries: list[tuple[int, str, list[str]]] = []

    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_open_re = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
    fence_close_re = re.compile(r"^\s*(`{3,}|~{3,})[ \t]*$")

    for line in text.splitlines():
        if not in_fence:
            fm = fence_open_re.match(line)
            if fm:
                marker, info = fm.group(1), fm.group(2)
                valid_open = not (
                    (marker[0] == "`" and "`" in info)
                    or (marker[0] == "~" and "~" in info.strip())
                )
                if valid_open:
                    in_fence = True
                    fence_char, fence_len = marker[0], len(marker)
                    if entries:
                        entries[-1][2].append(line)
                    continue
        else:
            cm = fence_close_re.match(line)
            if cm and cm.group(1)[0] == fence_char and len(cm.group(1)) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
            if entries:
                entries[-1][2].append(line)
            continue

        hm = _HEADING_RE.match(line)
        if hm:
            level = len(hm.group(1))
            title = hm.group(2).strip()
            entries.append((level, title, []))
            continue

        if entries:
            entries[-1][2].append(line)

    aggregated: dict[str, str] = {}
    for idx, (level, title, lines) in enumerate(entries):
        combined: list[str] = list(lines)
        for j in range(idx + 1, len(entries)):
            sub_level, sub_title, sub_lines = entries[j]
            if sub_level <= level:
                break
            combined.append(f"{'#' * sub_level} {sub_title}")
            combined.extend(sub_lines)
        body = "\n".join(combined).strip()
        if title in aggregated:
            if body:
                aggregated[title] = (aggregated[title] + "\n\n" + body).strip()
        else:
            aggregated[title] = body
    return aggregated


def _find_section_by_aliases(
    sections: dict[str, str],
    aliases: list[str],
) -> tuple[str, str] | None:
    norm_aliases = [_normalize_heading(a) for a in aliases if a and a.strip()]
    norm_aliases = [a for a in norm_aliases if a]
    if not norm_aliases:
        return None

    # Pass 1: exact normalized heading match
    for title, body in sections.items():
        norm_title = _normalize_heading(title)
        if norm_title in norm_aliases:
            return title, body

    # Pass 2: word-bounded alias match inside heading
    for title, body in sections.items():
        norm_title = _normalize_heading(title)
        for alias in norm_aliases:
            if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", norm_title):
                return title, body
    return None


def _match_column_header(headers: list[str], spec: str | list[str]) -> str | None:
    aliases = [spec] if isinstance(spec, str) else list(spec)
    folded_headers = [(h, fold_tr(h, ascii_fold=True).strip()) for h in headers]

    for alias in aliases:
        target = fold_tr(alias, ascii_fold=True).strip()
        if not target:
            continue
        for raw_h, fh in folded_headers:
            if fh == target:
                return raw_h

    for alias in aliases:
        target = fold_tr(alias, ascii_fold=True).strip()
        if not target:
            continue
        if re.fullmatch(r"[^\w\s]+", target):
            for raw_h, fh in folded_headers:
                if target in fh:
                    return raw_h
        else:
            pat = re.compile(rf"(?<!\w){re.escape(target)}(?!\w)")
            for raw_h, fh in folded_headers:
                if pat.search(fh):
                    return raw_h
    return None


def _parse_table_number(raw: str, *, locale: str = "en") -> float | None:
    cleaned = _CURRENCY_RE.sub("", raw or "").replace("%", "").strip()
    if not cleaned:
        return None
    m = re.search(r"[-+]?\d[\d.,]*", cleaned)
    if not m:
        return None
    token = m.group(0)
    if "," in token and "." in token:
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        if re.fullmatch(r"[-+]?\d{1,3}(?:,\d{3})+", token) and locale != "tr":
            token = token.replace(",", "")
        else:
            token = token.replace(",", ".")
    elif "." in token:
        if locale == "tr" and re.fullmatch(r"[-+]?\d{1,3}(?:\.\d{3})+", token):
            token = token.replace(".", "")
    try:
        val = float(token)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


class DeclarativeSectionRule(BaseModel):
    """Rule requiring a Markdown section with optional character/word bounds."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    aliases: list[str] = Field(default_factory=list)
    min_chars: int | None = Field(default=None, ge=0)
    max_chars: int | None = Field(default=None, ge=0)
    min_words: int | None = Field(default=None, ge=0)
    max_words: int | None = Field(default=None, ge=0)
    stages: list[str] | None = None
    severity: Severity = "error"

    @model_validator(mode="after")
    def _check_bounds(self) -> DeclarativeSectionRule:
        if (
            self.min_chars is not None
            and self.max_chars is not None
            and self.min_chars > self.max_chars
        ):
            raise ValueError(f"Section {self.id!r}: min_chars > max_chars")
        if (
            self.min_words is not None
            and self.max_words is not None
            and self.min_words > self.max_words
        ):
            raise ValueError(f"Section {self.id!r}: min_words > max_words")
        return self


class DeclarativeWordBoundSpec(BaseModel):
    """Document-level or section-level word count bounds."""

    model_config = ConfigDict(extra="forbid")

    aliases: list[str] = Field(default_factory=list)
    min_words: int | None = Field(default=None, ge=0)
    max_words: int | None = Field(default=None, ge=0)
    stages: list[str] | None = None
    severity: Severity = "error"

    @model_validator(mode="after")
    def _check_bounds(self) -> DeclarativeWordBoundSpec:
        if (
            self.min_words is not None
            and self.max_words is not None
            and self.min_words > self.max_words
        ):
            raise ValueError("word_bounds: min_words cannot exceed max_words")
        return self


class DeclarativePatternRule(BaseModel):
    """Bounded regex check (forbidden or required pattern)."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    pattern: str
    message: str | None = None
    case_insensitive: bool = False
    section: str | None = None
    section_aliases: list[str] = Field(default_factory=list)
    stages: list[str] | None = None
    severity: Severity = "error"
    max_matches: int = Field(default=0, ge=0)
    min_matches: int = Field(default=1, ge=1)


class DeclarativeTableCheck(BaseModel):
    """Declarative Markdown pipe-table validation rule."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    section: str | None = None
    section_aliases: list[str] = Field(default_factory=list)
    required: bool = True
    min_rows: int | None = Field(default=None, ge=0)
    max_rows: int | None = Field(default=None, ge=0)
    required_columns: list[str | list[str]] = Field(default_factory=list)
    non_empty_columns: list[str | list[str]] = Field(default_factory=list)
    sum_column: str | list[str] | None = None
    sum_target: float | None = None
    sum_tolerance: float = Field(default=0.01, ge=0.0)
    sum_equals_total_row: bool = False
    total_row_labels: list[str] = Field(
        default_factory=lambda: ["total", "toplam", "genel toplam"]
    )
    stages: list[str] | None = None
    severity: Severity = "error"

    @model_validator(mode="after")
    def _check_rows(self) -> DeclarativeTableCheck:
        if (
            self.min_rows is not None
            and self.max_rows is not None
            and self.min_rows > self.max_rows
        ):
            raise ValueError(f"table_checks[{self.id!r}]: min_rows > max_rows")
        return self


class DeclarativeMinSourcesRule(BaseModel):
    """Minimum verified source count and tier guard on ``sources/catalog.json``."""

    model_config = ConfigDict(extra="forbid")

    count: int = Field(default=0, ge=0)
    l1_min: int = Field(default=0, ge=0)
    require_doi: bool = False
    reject_blocked: bool = True
    stages: list[str] | None = None
    severity: Severity = "error"


class DeclarativePackRules(BaseModel):
    """Validated JSON rules structure for ``validate_declarative_pack``."""

    model_config = ConfigDict(extra="allow")

    document_candidates: list[str] = Field(default_factory=list)
    require_document: bool = False
    require_document_stages: list[str] = Field(default_factory=list)
    required_sections: list[DeclarativeSectionRule] = Field(default_factory=list)
    word_bounds: dict[str, Any] | None = None
    forbidden_patterns: list[str | DeclarativePatternRule] = Field(default_factory=list)
    required_patterns: list[str | DeclarativePatternRule] = Field(default_factory=list)
    placeholders: list[str] = Field(default_factory=list)
    table_checks: list[DeclarativeTableCheck] = Field(default_factory=list)
    min_verified_sources: int | DeclarativeMinSourcesRule | None = None


def _normalize_word_bounds(
    raw_bounds: dict[str, Any] | None,
) -> tuple[DeclarativeWordBoundSpec | None, dict[str, DeclarativeWordBoundSpec]]:
    if not raw_bounds:
        return None, {}
    doc_bound: DeclarativeWordBoundSpec | None = None
    sec_bounds: dict[str, DeclarativeWordBoundSpec] = {}

    if any(k in raw_bounds for k in ("min_words", "max_words")):
        doc_bound = DeclarativeWordBoundSpec.model_validate(raw_bounds)
        return doc_bound, sec_bounds

    for key, val in raw_bounds.items():
        if key == "document" and isinstance(val, dict):
            doc_bound = DeclarativeWordBoundSpec.model_validate(val)
        elif key == "sections" and isinstance(val, dict):
            for sec_id, sec_cfg in val.items():
                if isinstance(sec_cfg, dict):
                    sec_bounds[str(sec_id)] = DeclarativeWordBoundSpec.model_validate(sec_cfg)
        elif isinstance(val, dict):
            sec_bounds[str(key)] = DeclarativeWordBoundSpec.model_validate(val)
    return doc_bound, sec_bounds


def _normalize_pattern_rule(
    entry: str | DeclarativePatternRule,
    *,
    default_id: str,
) -> DeclarativePatternRule:
    if isinstance(entry, DeclarativePatternRule):
        return entry
    return DeclarativePatternRule(id=default_id, pattern=entry)


def _resolve_target_document(
    ws: Workspace,
    parsed_rules: DeclarativePackRules,
    doc_path: Path | str | None,
) -> tuple[Path | None, list[str]]:
    path_errors: list[str] = []
    if doc_path is not None:
        try:
            resolved = resolve_safe_path(ws.root, doc_path)
        except PathEscapeError as exc:
            path_errors.append(f"Unsafe document path {doc_path!r}: {exc}")
            return None, path_errors
        return (resolved if resolved.is_file() else None), path_errors

    if parsed_rules.document_candidates:
        for cand in parsed_rules.document_candidates:
            try:
                resolved = resolve_safe_path(ws.root, cand)
            except PathEscapeError as exc:
                path_errors.append(f"Unsafe document_candidates entry {cand!r}: {exc}")
                continue
            if resolved.is_file() and not resolved.is_symlink():
                return resolved, path_errors
        return None, path_errors

    for folder in (ws.outputs_dir / "drafts", ws.outputs_dir):
        if not folder.is_dir():
            continue
        for md_file in sorted(folder.glob("*.md")):
            if md_file.is_symlink() or not md_file.is_file():
                continue
            if is_generated_report(md_file):
                continue
            return md_file, path_errors
    return None, path_errors


def _emit_finding(
    message: str,
    *,
    severity: Severity,
    errors: list[str],
    warnings: list[str],
) -> None:
    if severity == "warning":
        warnings.append(message)
    else:
        errors.append(message)


def _evaluate_min_verified_sources(
    ws: Workspace,
    raw_rule: int | DeclarativeMinSourcesRule | None,
    norm_stage: str | None,
    errors: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    if raw_rule is None:
        return {"configured": False, "ok": True}

    rule = (
        DeclarativeMinSourcesRule(count=raw_rule)
        if isinstance(raw_rule, int)
        else raw_rule
    )
    if not _stage_applies(rule.stages, norm_stage):
        return {"configured": True, "skipped": True, "ok": True}

    catalog = ws.load_catalog()
    verified_count = 0
    l1_count = 0
    blocked_ids: list[str] = []

    for src in catalog.sources:
        is_retracted = src.verification.retraction_status == "retracted"
        is_blocked_tier = src.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED or (
            src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
            and not src.verification.allow_retracted_as_subject
        )
        if is_blocked_tier or (is_retracted and not src.verification.allow_retracted_as_subject):
            blocked_ids.append(src.source_id)
            continue

        if (
            src.evidence_tier in VERIFIED_EVIDENCE_TIERS
            and src.verification.status == VerificationStatus.VERIFIED
        ):
            if rule.require_doi and not (src.identifiers.doi or src.csl.DOI):
                continue
            verified_count += 1
            if src.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN:
                l1_count += 1

    ok = True
    if rule.reject_blocked and blocked_ids:
        ok = False
        _emit_finding(
            f"Catalog contains {len(blocked_ids)} blocked/unverified/retracted source(s): "
            f"{', '.join(blocked_ids[:5])}",
            severity=rule.severity,
            errors=errors,
            warnings=warnings,
        )
    if verified_count < rule.count:
        ok = False
        _emit_finding(
            f"Verified sources count ({verified_count}) is below required minimum ({rule.count})",
            severity=rule.severity,
            errors=errors,
            warnings=warnings,
        )
    if l1_count < rule.l1_min:
        ok = False
        _emit_finding(
            f"Verified L1_FULLTEXT_SPAN sources ({l1_count}) is below required minimum "
            f"({rule.l1_min})",
            severity=rule.severity,
            errors=errors,
            warnings=warnings,
        )

    return {
        "configured": True,
        "ok": ok,
        "verified_count": verified_count,
        "min_required": rule.count,
        "l1_count": l1_count,
        "l1_min": rule.l1_min,
        "blocked_count": len(blocked_ids),
    }


def _evaluate_table_check(
    check: DeclarativeTableCheck,
    sections: dict[str, str],
    full_md: str,
    *,
    locale: str,
    errors: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    target_text = full_md
    if check.section or check.section_aliases:
        aliases = list(check.section_aliases)
        if check.section and check.section not in aliases:
            aliases.insert(0, check.section)
        sec_hit = _find_section_by_aliases(sections, aliases)
        if sec_hit is None:
            if check.required:
                _emit_finding(
                    f"Table check {check.id!r}: required section ({aliases[0]!r}) not found",
                    severity=check.severity,
                    errors=errors,
                    warnings=warnings,
                )
                return {"ok": False, "table_found": False, "reason": "section_missing"}
            return {"ok": True, "table_found": False, "skipped": True}
        target_text = sec_hit[1]

    tables = parse_pipe_tables(_strip_comments(target_text))
    if not tables or not tables[0]:
        if check.required:
            _emit_finding(
                f"Table check {check.id!r}: required Markdown table not found",
                severity=check.severity,
                errors=errors,
                warnings=warnings,
            )
            return {"ok": False, "table_found": False, "reason": "table_missing"}
        return {"ok": True, "table_found": False}

    rows = tables[0]
    headers = list(rows[0].keys())
    total_labels = {fold_tr(lbl, ascii_fold=True).strip() for lbl in check.total_row_labels}

    data_rows: list[dict[str, str]] = []
    total_rows: list[dict[str, str]] = []
    for row in rows:
        first_val = fold_tr(next(iter(row.values()), ""), ascii_fold=True).strip()
        if first_val in total_labels:
            total_rows.append(row)
        else:
            data_rows.append(row)

    ok = True
    row_count = len(data_rows)
    if check.min_rows is not None and row_count < check.min_rows:
        ok = False
        _emit_finding(
            f"Table check {check.id!r}: found {row_count} data row(s), "
            f"minimum required is {check.min_rows}",
            severity=check.severity,
            errors=errors,
            warnings=warnings,
        )
    if check.max_rows is not None and row_count > check.max_rows:
        ok = False
        _emit_finding(
            f"Table check {check.id!r}: found {row_count} data row(s), "
            f"maximum allowed is {check.max_rows}",
            severity=check.severity,
            errors=errors,
            warnings=warnings,
        )

    matched_required_cols: dict[str, str | None] = {}
    for col_spec in check.required_columns:
        label = col_spec if isinstance(col_spec, str) else col_spec[0]
        matched = _match_column_header(headers, col_spec)
        matched_required_cols[label] = matched
        if matched is None:
            ok = False
            _emit_finding(
                f"Table check {check.id!r}: missing required column {label!r}",
                severity=check.severity,
                errors=errors,
                warnings=warnings,
            )

    for col_spec in check.non_empty_columns:
        label = col_spec if isinstance(col_spec, str) else col_spec[0]
        matched = _match_column_header(headers, col_spec)
        if matched is None:
            ok = False
            _emit_finding(
                f"Table check {check.id!r}: non-empty column {label!r} not found",
                severity=check.severity,
                errors=errors,
                warnings=warnings,
            )
            continue
        empty_rows = [
            idx + 1 for idx, row in enumerate(data_rows) if not (row.get(matched) or "").strip()
        ]
        if empty_rows:
            ok = False
            _emit_finding(
                f"Table check {check.id!r}: column {matched!r} has empty cell(s) at row(s) "
                f"{empty_rows[:5]}",
                severity=check.severity,
                errors=errors,
                warnings=warnings,
            )

    sum_info: dict[str, Any] = {}
    if check.sum_column is not None:
        sum_col = _match_column_header(headers, check.sum_column)
        if sum_col is None:
            ok = False
            _emit_finding(
                f"Table check {check.id!r}: sum column {check.sum_column!r} not found",
                severity=check.severity,
                errors=errors,
                warnings=warnings,
            )
        else:
            running_sum = 0.0
            unparseable = 0
            for row in data_rows:
                val = _parse_table_number(row.get(sum_col, ""), locale=locale)
                if val is None:
                    unparseable += 1
                else:
                    running_sum += val
            sum_info = {
                "column": sum_col,
                "computed_sum": round(running_sum, 4),
                "unparseable_cells": unparseable,
            }
            if unparseable > 0:
                ok = False
                _emit_finding(
                    f"Table check {check.id!r}: {unparseable} unparseable numeric cell(s) in "
                    f"column {sum_col!r}",
                    severity=check.severity,
                    errors=errors,
                    warnings=warnings,
                )
            if check.sum_target is not None:
                sum_info["target"] = check.sum_target
                if not math.isclose(running_sum, check.sum_target, abs_tol=check.sum_tolerance):
                    ok = False
                    _emit_finding(
                        f"Table check {check.id!r}: column {sum_col!r} sum ({running_sum:g}) "
                        f"does not match expected target ({check.sum_target:g})",
                        severity=check.severity,
                        errors=errors,
                        warnings=warnings,
                    )
            if check.sum_equals_total_row:
                if not total_rows:
                    ok = False
                    _emit_finding(
                        f"Table check {check.id!r}: missing Total/Toplam summary row for "
                        f"column {sum_col!r}",
                        severity=check.severity,
                        errors=errors,
                        warnings=warnings,
                    )
                else:
                    declared = _parse_table_number(total_rows[-1].get(sum_col, ""), locale=locale)
                    sum_info["declared_total"] = declared
                    if declared is None or not math.isclose(
                        running_sum, declared, abs_tol=check.sum_tolerance
                    ):
                        ok = False
                        _emit_finding(
                            f"Table check {check.id!r}: column {sum_col!r} sum ({running_sum:g}) "
                            f"does not match Total row ({declared})",
                            severity=check.severity,
                            errors=errors,
                            warnings=warnings,
                        )

    return {
        "ok": ok,
        "table_found": True,
        "data_row_count": row_count,
        "headers": headers,
        "required_columns": matched_required_cols,
        **({"sum": sum_info} if sum_info else {}),
    }


def validate_declarative_pack(
    ws: Workspace,
    rules: dict[str, Any] | None = None,
    stage: str | None = None,
    *,
    strict: bool = False,
    packs_dir: Path | str | None = None,
    doc_path: Path | str | None = None,
) -> dict[str, Any]:
    """Validate a workspace against a zero-Python declarative Domain Pack ruleset.

    Can be invoked directly with explicit ``rules`` (e.g., ``validate_declarative_pack(ws, rules,
    stage)``) or automatically via ``packs/runner.py`` where ``rules=None`` loads the active pack's
    configured JSON rules file safely from workspace, user, or built-in pack directories.
    """
    cfg = ws.load_config()
    pack_id = cfg.active_pack.pack_id
    norm_stage = _normalize_stage_token(stage)
    errors: list[str] = []
    warnings: list[str] = []
    checks: dict[str, Any] = {}

    # 1. Load rules if not explicitly provided
    raw_rules: dict[str, Any]
    if rules is None:
        try:
            raw_rules = load_pack_rules(
                pack_id,
                cfg.active_pack.rules_file,
                packs_dir=packs_dir,
                workspace_root=ws.root,
            )
        except (FileNotFoundError, ValueError, OSError) as exc:
            return {
                "ok": False,
                "pack_id": pack_id,
                "stage": norm_stage,
                "document": None,
                "errors": [f"Failed to load declarative pack rules: {exc}"],
                "warnings": [],
                "checks": {"rules": {"ok": False, "error": str(exc)}},
            }
    else:
        raw_rules = rules

    # 2. Validate declarative rule schema
    try:
        parsed_rules = DeclarativePackRules.model_validate(raw_rules)
        doc_word_bound, sec_word_bounds = _normalize_word_bounds(parsed_rules.word_bounds)
    except (ValidationError, ValueError) as exc:
        return {
            "ok": False,
            "pack_id": pack_id,
            "stage": norm_stage,
            "document": None,
            "errors": [f"Invalid declarative pack rules schema: {exc}"],
            "warnings": [],
            "checks": {"rules": {"ok": False, "error": str(exc)}},
        }
    checks["rules"] = {"ok": True}

    # 3. Always evaluate catalog-level min_verified_sources
    checks["min_verified_sources"] = _evaluate_min_verified_sources(
        ws,
        parsed_rules.min_verified_sources,
        norm_stage,
        errors,
        warnings,
    )

    # 4. Locate target document safely inside workspace
    target_doc, path_errors = _resolve_target_document(ws, parsed_rules, doc_path)
    errors.extend(path_errors)

    if target_doc is None:
        req_stages = {
            _normalize_stage_token(s) for s in parsed_rules.require_document_stages if s
        }
        must_exist = (
            strict
            or parsed_rules.require_document
            or (norm_stage is not None and norm_stage in req_stages)
        )
        msg = (
            "No target Markdown document found for declarative pack validation "
            f"(candidates: {parsed_rules.document_candidates or ['outputs/drafts/*.md']})"
        )
        if must_exist:
            errors.append(msg)
        else:
            warnings.append(msg)
        checks["document"] = {"found": False, "required": must_exist}
        return {
            "ok": len(errors) == 0,
            "pack_id": pack_id,
            "stage": norm_stage,
            "document": None,
            "errors": errors,
            "warnings": warnings,
            "checks": checks,
        }

    rel_doc = target_doc.relative_to(ws.root).as_posix()
    raw_md = read_text_utf8(target_doc)
    sections = _parse_aggregated_sections(raw_md)
    prose_full = _strip_comments(strip_fenced_blocks(raw_md, preserve_newlines=True))
    checks["document"] = {
        "found": True,
        "path": rel_doc,
        "word_count": _count_words(raw_md),
        "section_count": len(sections),
    }

    # 5. Required sections
    sec_results: dict[str, Any] = {}
    for srule in parsed_rules.required_sections:
        if not _stage_applies(srule.stages, norm_stage):
            sec_results[srule.id] = {"skipped": True, "ok": True}
            continue
        aliases = srule.aliases or [srule.id]
        hit = _find_section_by_aliases(sections, aliases)
        if hit is None:
            _emit_finding(
                f"Missing required section {srule.id!r} (expected heading matching {aliases})",
                severity=srule.severity,
                errors=errors,
                warnings=warnings,
            )
            sec_results[srule.id] = {"ok": False, "found": False}
            continue
        matched_title, body = hit
        chars = _count_chars(body)
        words = _count_words(body)
        sec_ok = True
        if srule.min_chars is not None and chars < srule.min_chars:
            sec_ok = False
            _emit_finding(
                f"Section {srule.id!r} ({matched_title!r}) too short: "
                f"{chars} chars < min {srule.min_chars}",
                severity=srule.severity,
                errors=errors,
                warnings=warnings,
            )
        if srule.max_chars is not None and chars > srule.max_chars:
            sec_ok = False
            _emit_finding(
                f"Section {srule.id!r} ({matched_title!r}) too long: "
                f"{chars} chars > max {srule.max_chars}",
                severity=srule.severity,
                errors=errors,
                warnings=warnings,
            )
        if srule.min_words is not None and words < srule.min_words:
            sec_ok = False
            _emit_finding(
                f"Section {srule.id!r} ({matched_title!r}) below word minimum: "
                f"{words} words < min {srule.min_words}",
                severity=srule.severity,
                errors=errors,
                warnings=warnings,
            )
        if srule.max_words is not None and words > srule.max_words:
            sec_ok = False
            _emit_finding(
                f"Section {srule.id!r} ({matched_title!r}) exceeds word limit: "
                f"{words} words > max {srule.max_words}",
                severity=srule.severity,
                errors=errors,
                warnings=warnings,
            )
        sec_results[srule.id] = {
            "ok": sec_ok,
            "found": True,
            "matched_heading": matched_title,
            "chars": chars,
            "words": words,
        }
    checks["required_sections"] = sec_results

    # 6. Word bounds (document-level and section-level)
    wb_results: dict[str, Any] = {}
    if doc_word_bound is not None and _stage_applies(doc_word_bound.stages, norm_stage):
        total_words = _count_words(raw_md)
        wb_ok = True
        if doc_word_bound.min_words is not None and total_words < doc_word_bound.min_words:
            wb_ok = False
            _emit_finding(
                f"Document word count ({total_words}) below minimum ({doc_word_bound.min_words})",
                severity=doc_word_bound.severity,
                errors=errors,
                warnings=warnings,
            )
        if doc_word_bound.max_words is not None and total_words > doc_word_bound.max_words:
            wb_ok = False
            _emit_finding(
                f"Document word count ({total_words}) exceeds maximum ({doc_word_bound.max_words})",
                severity=doc_word_bound.severity,
                errors=errors,
                warnings=warnings,
            )
        wb_results["document"] = {
            "ok": wb_ok,
            "words": total_words,
            "min_words": doc_word_bound.min_words,
            "max_words": doc_word_bound.max_words,
        }

    for sec_id, bound in sec_word_bounds.items():
        if not _stage_applies(bound.stages, norm_stage):
            wb_results[sec_id] = {"skipped": True, "ok": True}
            continue
        aliases = bound.aliases or [sec_id]
        hit = _find_section_by_aliases(sections, aliases)
        if hit is None:
            wb_results[sec_id] = {"ok": False, "found": False}
            _emit_finding(
                f"Word bound section {sec_id!r} not found (expected heading matching {aliases})",
                severity=bound.severity,
                errors=errors,
                warnings=warnings,
            )
            continue
        matched_title, body = hit
        words = _count_words(body)
        sb_ok = True
        if bound.min_words is not None and words < bound.min_words:
            sb_ok = False
            _emit_finding(
                f"Section {sec_id!r} ({matched_title!r}) word count ({words}) below minimum "
                f"({bound.min_words})",
                severity=bound.severity,
                errors=errors,
                warnings=warnings,
            )
        if bound.max_words is not None and words > bound.max_words:
            sb_ok = False
            _emit_finding(
                f"Section {sec_id!r} ({matched_title!r}) word count ({words}) exceeds maximum "
                f"({bound.max_words})",
                severity=bound.severity,
                errors=errors,
                warnings=warnings,
            )
        wb_results[sec_id] = {
            "ok": sb_ok,
            "found": True,
            "matched_heading": matched_title,
            "words": words,
            "min_words": bound.min_words,
            "max_words": bound.max_words,
        }
    checks["word_bounds"] = wb_results

    # 7. Forbidden patterns (+ placeholders) & required patterns (bounded regex safety)
    def _select_pattern_text(prule: DeclarativePatternRule) -> tuple[str | None, str]:
        if prule.section or prule.section_aliases:
            aliases = list(prule.section_aliases)
            if prule.section and prule.section not in aliases:
                aliases.insert(0, prule.section)
            hit = _find_section_by_aliases(sections, aliases)
            if hit is None:
                return None, aliases[0]
            txt = _strip_comments(strip_fenced_blocks(hit[1], preserve_newlines=True))
            return txt, hit[0]
        return prose_full, "document"

    def _bound_scan_text(txt: str, label: str) -> str:
        if len(txt) > MAX_REGEX_SCAN_CHARS:
            warnings.append(
                f"Pattern scan truncated at {MAX_REGEX_SCAN_CHARS} chars for {label!r}."
            )
            return txt[:MAX_REGEX_SCAN_CHARS]
        return txt

    all_forbidden: list[DeclarativePatternRule] = [
        _normalize_pattern_rule(entry, default_id=f"forbidden_{idx + 1}")
        for idx, entry in enumerate(parsed_rules.forbidden_patterns)
    ]
    for idx, ph in enumerate(parsed_rules.placeholders):
        all_forbidden.append(
            DeclarativePatternRule(
                id=f"placeholder_{idx + 1}",
                pattern=ph,
                message=f"Forbidden placeholder pattern matched: {ph}",
            )
        )

    forb_results: dict[str, Any] = {}
    for idx, prule in enumerate(all_forbidden):
        rule_id = prule.id or f"forbidden_{idx + 1}"
        if not _stage_applies(prule.stages, norm_stage):
            forb_results[rule_id] = {"skipped": True, "ok": True}
            continue
        try:
            compiled = compile_safe_regex(prule.pattern, case_insensitive=prule.case_insensitive)
        except UnsafeRegexError as exc:
            errors.append(f"Unsafe forbidden pattern {rule_id!r}: {exc}")
            forb_results[rule_id] = {"ok": False, "error": str(exc)}
            continue
        scope_text, scope_label = _select_pattern_text(prule)
        if scope_text is None:
            forb_results[rule_id] = {"ok": True, "matches": 0, "scope_missing": scope_label}
            continue
        matches = compiled.findall(_bound_scan_text(scope_text, rule_id))
        hit_count = len(matches)
        pat_ok = hit_count <= prule.max_matches
        if not pat_ok:
            msg = prule.message or (
                f"Forbidden pattern {rule_id!r} ({prule.pattern!r}) matched {hit_count} time(s) "
                f"in {scope_label!r} (max allowed: {prule.max_matches})"
            )
            _emit_finding(msg, severity=prule.severity, errors=errors, warnings=warnings)
        forb_results[rule_id] = {"ok": pat_ok, "matches": hit_count, "scope": scope_label}
    checks["forbidden_patterns"] = forb_results

    req_results: dict[str, Any] = {}
    for idx, raw_entry in enumerate(parsed_rules.required_patterns):
        prule = _normalize_pattern_rule(raw_entry, default_id=f"required_{idx + 1}")
        rule_id = prule.id or f"required_{idx + 1}"
        if not _stage_applies(prule.stages, norm_stage):
            req_results[rule_id] = {"skipped": True, "ok": True}
            continue
        try:
            compiled = compile_safe_regex(prule.pattern, case_insensitive=prule.case_insensitive)
        except UnsafeRegexError as exc:
            errors.append(f"Unsafe required pattern {rule_id!r}: {exc}")
            req_results[rule_id] = {"ok": False, "error": str(exc)}
            continue
        scope_text, scope_label = _select_pattern_text(prule)
        if scope_text is None:
            _emit_finding(
                f"Required pattern {rule_id!r}: target section {scope_label!r} not found",
                severity=prule.severity,
                errors=errors,
                warnings=warnings,
            )
            req_results[rule_id] = {"ok": False, "matches": 0, "scope_missing": scope_label}
            continue
        matches = compiled.findall(_bound_scan_text(scope_text, rule_id))
        hit_count = len(matches)
        pat_ok = hit_count >= prule.min_matches
        if not pat_ok:
            msg = prule.message or (
                f"Required pattern {rule_id!r} ({prule.pattern!r}) matched {hit_count} time(s) "
                f"in {scope_label!r} (minimum required: {prule.min_matches})"
            )
            _emit_finding(msg, severity=prule.severity, errors=errors, warnings=warnings)
        req_results[rule_id] = {"ok": pat_ok, "matches": hit_count, "scope": scope_label}
    checks["required_patterns"] = req_results

    # 8. Table checks
    tbl_results: dict[str, Any] = {}
    for tcheck in parsed_rules.table_checks:
        if not _stage_applies(tcheck.stages, norm_stage):
            tbl_results[tcheck.id] = {"skipped": True, "ok": True}
            continue
        tbl_results[tcheck.id] = _evaluate_table_check(
            tcheck,
            sections,
            raw_md,
            locale=cfg.locale,
            errors=errors,
            warnings=warnings,
        )
    checks["table_checks"] = tbl_results

    return {
        "ok": len(errors) == 0,
        "pack_id": pack_id,
        "stage": norm_stage,
        "document": rel_doc,
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
    }


__all__ = [
    "DeclarativeMinSourcesRule",
    "DeclarativePackRules",
    "DeclarativePatternRule",
    "DeclarativeSectionRule",
    "DeclarativeTableCheck",
    "DeclarativeWordBoundSpec",
    "MAX_REGEX_NESTING",
    "MAX_REGEX_PATTERN_LEN",
    "MAX_REGEX_REPEAT",
    "MAX_REGEX_SCAN_CHARS",
    "UnsafeRegexError",
    "compile_safe_regex",
    "validate_declarative_pack",
]
