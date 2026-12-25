"""Pandoc ``--citeproc`` reproducible bundle exporter and graceful optional renderer.

Implements ADR-008 Pandoc interoperability:
- Writes canonical CSL-JSON bibliography (``references.csl.json``), strictly excluding
  ``UNVERIFIED_BLOCKED`` and ``RETRACTED_BLOCKED`` sources.
- Normalizes inline citations (Obsidian ``[[citekey]]``, author-year ``(Author, Year)``,
  and existing Pandoc ``[@citekey]``) into canonical Pandoc ``[@citekey]`` syntax while
  preserving fenced code blocks and inline code spans untouched.
- Emits an exact reproducible ``pandoc`` CLI command array + ``pandoc-manifest.json``.
- Executes ``pandoc`` via ``subprocess.run(..., timeout=120)`` ONLY when explicitly
  requested (``execute=True``) and ``shutil.which("pandoc")`` is available; otherwise
  cleanly degrades with a structured warning and copy-paste command.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from research_intel.core.io_utils import read_text_utf8, sha256_file, write_json, write_text_utf8
from research_intel.core.provenance import record_event
from research_intel.core.security import (
    is_windows_reserved_name,
    redact_secrets,
    resolve_safe_path,
)
from research_intel.core.text import _is_fence_close, _match_fence_open, extract_citations
from research_intel.core.workspace import Workspace
from research_intel.export.bib_csl import (
    export_csl_json,
    is_source_blocked,
    source_citation_keys,
)
from research_intel.schemas.catalog import SourceCatalog, SourceRecord
from research_intel.schemas.common import SCHEMA_VERSION, CliMessage, utc_now_iso

PANDOC_TIMEOUT = 120
CslStyleName = Literal["apa", "ieee", "vancouver", "tubitak"]
OutputFormat = Literal["docx", "pdf", "html"]

SUPPORTED_CSL_STYLES: tuple[str, ...] = ("apa", "ieee", "vancouver", "tubitak")
SUPPORTED_OUTPUT_FORMATS: tuple[str, ...] = ("docx", "pdf", "html")
_CSL_STYLE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_INLINE_CODE_RE = re.compile(r"(`+[^`]*?`+)")
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")
# Linear-time possessive bracket/paren scanners (eliminates O(N^2) ReDoS on unclosed '['/'(')
_BRACKET_CITE_RE = re.compile(r"\[([^\[\]]++)\]")
_AT_CITEKEY_RE = re.compile(r"(?<![A-Za-z0-9._%+-])(-?)@([A-Za-z][A-Za-z0-9_:-]{2,64})")
_PAREN_GROUP_RE = re.compile(r"\(([^()]++)\)")
_YEAR_HINT_RE = re.compile(r"(?:(?:18|19|20)\d{2}[a-z]?|t\.y\.|n\.d\.)")
_SEMICOLON_SEP_RE = re.compile(r"\s*+;\s*+")


@dataclass
class PandocBundle:
    """Reproducible Pandoc ``--citeproc`` bundle metadata and command specification."""

    out_dir: Path
    source_markdown: Path
    normalized_markdown: Path
    bibliography_path: Path
    manifest_path: Path
    output_path: Path
    csl_style: str
    csl_file: Path | None
    output_format: OutputFormat
    command: list[str]
    command_str: str
    bibliography_entries_count: int
    excluded_blocked_count: int
    normalized_citations_count: int
    cited_citekeys: list[str] = field(default_factory=list)
    blocked_citekeys: list[str] = field(default_factory=list)
    unknown_citekeys: list[str] = field(default_factory=list)
    warnings: list[CliMessage] = field(default_factory=list)
    provenance_event_id: str | None = None

    def to_manifest_dict(self, *, workspace_id: str, locale: str) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "workspace_id": workspace_id,
            "locale": locale,
            "created_at": utc_now_iso(),
            "source_markdown": str(self.source_markdown),
            "source_markdown_sha256": sha256_file(self.source_markdown),
            "normalized_markdown": str(self.normalized_markdown),
            "normalized_markdown_sha256": sha256_file(self.normalized_markdown),
            "bibliography_path": str(self.bibliography_path),
            "bibliography_sha256": sha256_file(self.bibliography_path),
            "bibliography_entries_count": self.bibliography_entries_count,
            "excluded_blocked_count": self.excluded_blocked_count,
            "csl_style": self.csl_style,
            "csl_file": str(self.csl_file) if self.csl_file is not None else None,
            "output_format": self.output_format,
            "output_path": str(self.output_path),
            "normalized_citations_count": self.normalized_citations_count,
            "cited_citekeys": list(self.cited_citekeys),
            "blocked_citekeys": list(self.blocked_citekeys),
            "unknown_citekeys": list(self.unknown_citekeys),
            "command": list(self.command),
            "command_str": self.command_str,
        }


@dataclass
class PandocExecutionResult:
    """Structured result of ``run_pandoc_if_available``."""

    executed: bool
    available: bool
    pandoc_path: str | None
    ok: bool
    returncode: int | None
    output_path: Path | None
    command: list[str]
    command_str: str
    stdout: str = ""
    stderr: str = ""
    warnings: list[CliMessage] = field(default_factory=list)
    errors: list[CliMessage] = field(default_factory=list)


def _build_citation_lookups(
    catalog: SourceCatalog,
) -> tuple[
    dict[str, SourceRecord],
    dict[str, SourceRecord],
    dict[tuple[str, str], list[SourceRecord]],
]:
    exact: dict[str, SourceRecord] = {}
    ci_buckets: dict[str, list[SourceRecord]] = {}
    author_year: dict[tuple[str, str], list[SourceRecord]] = {}

    for rec in catalog.sources:
        exact[rec.citekey] = rec
        ci_buckets.setdefault(rec.citekey.casefold(), []).append(rec)
        for pair in source_citation_keys(rec):
            author_year.setdefault(pair, []).append(rec)

    ci_unique: dict[str, SourceRecord] = {
        k: recs[0] for k, recs in ci_buckets.items() if len(recs) == 1
    }
    return exact, ci_unique, author_year


def _resolve_citekey(
    token: str,
    exact: dict[str, SourceRecord],
    ci_unique: dict[str, SourceRecord],
) -> SourceRecord | None:
    cleaned = token.strip()
    if cleaned in exact:
        return exact[cleaned]
    return ci_unique.get(cleaned.casefold())


def _normalize_prose_chunk(
    chunk: str,
    exact: dict[str, SourceRecord],
    ci_unique: dict[str, SourceRecord],
    author_year: dict[tuple[str, str], list[SourceRecord]],
) -> tuple[str, int]:
    """Normalize Obsidian wikilinks, Pandoc citations, and parenthetical author-year citations."""
    changes = 0

    # 1. Obsidian wikilinks [[citekey]] / [[citekey|Alias]] -> [@citekey]
    def _replace_wikilink(match: re.Match[str]) -> str:
        nonlocal changes
        raw_target = match.group(1).strip()
        rec = _resolve_citekey(raw_target, exact, ci_unique)
        if rec is None:
            return match.group(0)
        changes += 1
        return f"[@{rec.citekey}]"

    out = _WIKILINK_RE.sub(_replace_wikilink, chunk)

    # 2. Canonicalize citekey casing inside existing Pandoc brackets [@key; @key2]
    def _replace_bracket(match: re.Match[str]) -> str:
        nonlocal changes
        inner = match.group(1)
        if "@" not in inner or _AT_CITEKEY_RE.search(inner) is None:
            return match.group(0)

        def _canon_at(at_match: re.Match[str]) -> str:
            nonlocal changes
            suppress, key = at_match.group(1), at_match.group(2)
            rec = _resolve_citekey(key, exact, ci_unique)
            if rec is not None and rec.citekey != key:
                changes += 1
                return f"{suppress}@{rec.citekey}"
            return at_match.group(0)

        normalized_inner = _AT_CITEKEY_RE.sub(_canon_at, inner)
        normalized_inner = _SEMICOLON_SEP_RE.sub("; ", normalized_inner.strip())
        if normalized_inner != inner:
            return f"[{normalized_inner}]"
        return match.group(0)

    out = _BRACKET_CITE_RE.sub(_replace_bracket, out)

    # 3. Parenthetical (Author, Year) or (Author, Year; Other, Year) -> [@citekey]
    def _replace_paren(match: re.Match[str]) -> str:
        nonlocal changes
        inner = match.group(1)
        if _YEAR_HINT_RE.search(inner) is None:
            return match.group(0)
        parts = [p.strip() for p in inner.split(";") if p.strip()]
        if not parts:
            return match.group(0)

        resolved_keys: list[str] = []
        for part in parts:
            pairs = extract_citations(f"({part})")
            if len(pairs) != 1:
                return match.group(0)
            pair = next(iter(pairs))
            matches = author_year.get(pair)
            if not matches or len(matches) != 1:
                return match.group(0)
            resolved_keys.append(f"@{matches[0].citekey}")

        changes += len(resolved_keys)
        return "[" + "; ".join(resolved_keys) + "]"

    out = _PAREN_GROUP_RE.sub(_replace_paren, out)
    return out, changes


def _collect_cited_keys_from_prose(
    seg: str,
    exact: dict[str, SourceRecord],
    ci_unique: dict[str, SourceRecord],
) -> set[str]:
    """Extract cited Pandoc keys from prose without false-flagging bare ``@decorator`` handles."""
    found: set[str] = set()
    bracket_ranges: list[tuple[int, int]] = []
    for bmatch in _BRACKET_CITE_RE.finditer(seg):
        inner = bmatch.group(1)
        if "@" not in inner:
            continue
        has_cite = False
        for amatch in _AT_CITEKEY_RE.finditer(inner):
            found.add(amatch.group(2))
            has_cite = True
        if has_cite:
            bracket_ranges.append(bmatch.span())

    for amatch in _AT_CITEKEY_RE.finditer(seg):
        pos = amatch.start()
        if any(lo <= pos < hi for lo, hi in bracket_ranges):
            continue
        key = amatch.group(2)
        if _resolve_citekey(key, exact, ci_unique) is not None:
            found.add(key)
        elif any(ch.isdigit() for ch in key):
            # Narrative citekeys like @Smith2024 are checked; bare @dataclass handles are ignored
            found.add(key)
    return found


def normalize_pandoc_citations(
    markdown_text: str,
    catalog: SourceCatalog,
) -> tuple[str, int, list[str], list[str], list[str]]:
    """Normalize inline citations to Pandoc ``[@citekey]`` while skipping fenced/inline code."""
    exact, ci_unique, author_year = _build_citation_lookups(catalog)

    out_lines: list[str] = []
    total_changes = 0
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in markdown_text.splitlines():
        if not in_fence:
            opened = _match_fence_open(line)
            if opened is not None:
                in_fence = True
                fence_char, fence_len = opened
                out_lines.append(line)
                continue
        else:
            if _is_fence_close(line, fence_char, fence_len):
                in_fence = False
                fence_char = ""
                fence_len = 0
            out_lines.append(line)
            continue

        segments = _INLINE_CODE_RE.split(line)
        rebuilt: list[str] = []
        for idx, seg in enumerate(segments):
            if idx % 2 == 1:
                # Odd indices are inline `code` spans — leave untouched
                rebuilt.append(seg)
            else:
                norm_seg, count = _normalize_prose_chunk(seg, exact, ci_unique, author_year)
                total_changes += count
                rebuilt.append(norm_seg)
        out_lines.append("".join(rebuilt))

    normalized_text = "\n".join(out_lines) + ("\n" if markdown_text.endswith("\n") else "")

    # Collect cited Pandoc keys outside code blocks & inline code
    cited_set: set[str] = set()
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in normalized_text.splitlines():
        if not in_fence:
            opened = _match_fence_open(line)
            if opened is not None:
                in_fence = True
                fence_char, fence_len = opened
                continue
        else:
            if _is_fence_close(line, fence_char, fence_len):
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue
        segments = _INLINE_CODE_RE.split(line)
        for idx, seg in enumerate(segments):
            if idx % 2 == 1:
                continue
            cited_set.update(_collect_cited_keys_from_prose(seg, exact, ci_unique))

    cited_sorted = sorted(cited_set)
    blocked_cited: list[str] = []
    unknown_cited: list[str] = []
    for ck in cited_sorted:
        rec = _resolve_citekey(ck, exact, ci_unique)
        if rec is None:
            unknown_cited.append(ck)
        elif is_source_blocked(rec):
            blocked_cited.append(rec.citekey)

    return normalized_text, total_changes, cited_sorted, sorted(set(blocked_cited)), unknown_cited


def _discover_workspace_csl_file(ws: Workspace, style_name: str) -> Path | None:
    """Locate a matching ``<style_name>.csl`` file inside standard workspace directories."""
    if not _CSL_STYLE_NAME_RE.fullmatch(style_name):
        return None
    filename = style_name if style_name.lower().endswith(".csl") else f"{style_name}.csl"
    candidates = (
        Path("styles") / filename,
        Path("csl") / filename,
        Path(filename),
        Path("outputs") / filename,
    )
    for rel in candidates:
        try:
            cand = ws.safe_path(rel)
        except ValueError:
            continue
        if cand.is_file():
            return cand
    return None


def _build_pandoc_command(
    *,
    normalized_md: Path,
    bibliography: Path,
    output_path: Path,
    output_format: OutputFormat,
    locale: str,
    csl_style: str,
    csl_file: Path | None,
) -> list[str]:
    del csl_style  # Pandoc --citeproc ignores '--metadata csl-style=...'; styling requires --csl.
    cmd: list[str] = ["pandoc"]
    if output_format in {"docx", "html"}:
        cmd.append("--sandbox")
    cmd.extend(
        [
            "--from",
            "markdown+citations",
            "--citeproc",
            "--bibliography",
            str(bibliography),
            "--metadata",
            f"lang={locale}",
        ]
    )
    if csl_file is not None:
        cmd.extend(["--csl", str(csl_file)])

    if output_format == "docx":
        cmd.extend(["--to", "docx", "-o", str(output_path)])
    elif output_format == "html":
        cmd.extend(["--to", "html5", "--standalone", "-o", str(output_path)])
    else:
        # PDF output uses -no-shell-escape to block TeX \write18 command execution
        cmd.extend(["--pdf-engine-opt=-no-shell-escape", "-o", str(output_path)])

    cmd.extend(["--", str(normalized_md)])
    return cmd


def _resolve_pandoc_path(ws: Workspace, raw_path: Path | str) -> Path:
    p = Path(raw_path)
    if p.is_absolute():
        resolved = p.resolve()
        if resolved.is_relative_to(ws.root):
            return ws.safe_path(resolved)
        # Validate parent + filename safely against ADS, reserved names, null bytes, UNC
        return resolve_safe_path(resolved.parent, resolved.name)
    return ws.safe_path(p)


def export_pandoc_bundle(
    ws: Workspace,
    markdown_path: Path | str,
    out_dir: Path | str,
    *,
    csl_style: str = "apa",
    output_format: OutputFormat = "docx",
    csl_file: Path | str | None = None,
) -> PandocBundle:
    """Create a reproducible Pandoc ``--citeproc`` bundle + canonical CSL-JSON bibliography."""
    src_md = _resolve_pandoc_path(ws, markdown_path)
    if not src_md.is_file():
        raise FileNotFoundError(f"Input Markdown file not found: {src_md}")

    resolved_csl_file: Path | None = None
    effective_csl_style = csl_style
    if csl_file is not None:
        if not _CSL_STYLE_NAME_RE.fullmatch(csl_style):
            raise ValueError(
                f"Invalid csl_style {csl_style!r}; expected pattern ^[A-Za-z0-9._-]{{1,64}}$."
            )
        csl_candidate = _resolve_pandoc_path(ws, csl_file)
        if not csl_candidate.is_file():
            raise FileNotFoundError(f"CSL style file not found: {csl_candidate}")
        resolved_csl_file = csl_candidate
    elif csl_style in SUPPORTED_CSL_STYLES:
        # Auto-discover workspace <style>.csl (e.g. styles/apa.csl) so --csl actually wires up.
        resolved_csl_file = _discover_workspace_csl_file(ws, csl_style)
    else:
        maybe_path = Path(csl_style)
        if maybe_path.suffix.lower() == ".csl":
            if maybe_path.is_file():
                resolved_csl_file = _resolve_pandoc_path(ws, maybe_path)
            else:
                ws_candidate = _resolve_pandoc_path(ws, maybe_path)
                if ws_candidate.is_file():
                    resolved_csl_file = ws_candidate
        if resolved_csl_file is not None:
            stem_clean = re.sub(r"[^A-Za-z0-9._-]+", "_", resolved_csl_file.stem)[:64] or "custom"
            effective_csl_style = stem_clean
        else:
            raise ValueError(
                f"Unsupported csl_style {csl_style!r}; expected one of "
                f"{SUPPORTED_CSL_STYLES} or an existing .csl file path."
            )

    if output_format not in SUPPORTED_OUTPUT_FORMATS:
        raise ValueError(
            f"Unsupported output_format {output_format!r}; expected one of "
            f"{SUPPORTED_OUTPUT_FORMATS}."
        )

    target_dir = _resolve_pandoc_path(ws, out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    cfg = ws.load_config()
    catalog = ws.load_catalog()

    csl_items = export_csl_json(catalog, include_blocked=False)
    excluded_blocked_count = sum(1 for rec in catalog.sources if is_source_blocked(rec))

    bibliography_path = resolve_safe_path(target_dir, "references.csl.json")
    write_json(bibliography_path, csl_items)

    raw_md = read_text_utf8(src_md)
    (
        normalized_md_text,
        normalized_count,
        cited_citekeys,
        blocked_citekeys,
        unknown_citekeys,
    ) = normalize_pandoc_citations(raw_md, catalog)

    safe_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", src_md.stem).strip(" .") or "document"
    if is_windows_reserved_name(safe_stem):
        safe_stem = f"doc_{safe_stem}"
    safe_stem = safe_stem[:100].rstrip(" .") or "document"
    normalized_md_path = resolve_safe_path(target_dir, f"{safe_stem}.pandoc.md")
    write_text_utf8(normalized_md_path, normalized_md_text)

    output_path = resolve_safe_path(target_dir, f"{safe_stem}.{output_format}")
    command = _build_pandoc_command(
        normalized_md=normalized_md_path,
        bibliography=bibliography_path,
        output_path=output_path,
        output_format=output_format,
        locale=cfg.locale,
        csl_style=effective_csl_style,
        csl_file=resolved_csl_file,
    )
    command_str = shlex.join(command)

    warnings: list[CliMessage] = []
    if resolved_csl_file is None:
        warnings.append(
            CliMessage(
                code="CSL_FILE_NOT_PROVIDED",
                message=(
                    f"No .csl file was supplied or found for style '{effective_csl_style}'; "
                    "Pandoc --citeproc defaults to Chicago author-date without '--csl <file.csl>'."
                ),
                remediation=(
                    f"Pass csl_file / '--csl <path.csl>' or place "
                    f"'styles/{effective_csl_style}.csl' inside your workspace."
                ),
            )
        )
    if blocked_citekeys:
        warnings.append(
            CliMessage(
                code="BLOCKED_SOURCE_CITED",
                message=(
                    f"Input Markdown cites {len(blocked_citekeys)} blocked/retracted source(s) "
                    f"({', '.join(blocked_citekeys)}); excluded from references.csl.json."
                ),
                remediation="Remove or replace blocked citations before final rendering.",
            )
        )
    if unknown_citekeys:
        warnings.append(
            CliMessage(
                code="UNKNOWN_CITEKEY",
                message=(
                    f"Input Markdown contains {len(unknown_citekeys)} citekey(s) not present in "
                    f"sources/catalog.json: {', '.join(unknown_citekeys)}."
                ),
            )
        )

    manifest_path = resolve_safe_path(target_dir, "pandoc-manifest.json")
    bundle = PandocBundle(
        out_dir=target_dir,
        source_markdown=src_md,
        normalized_markdown=normalized_md_path,
        bibliography_path=bibliography_path,
        manifest_path=manifest_path,
        output_path=output_path,
        csl_style=effective_csl_style if csl_style not in SUPPORTED_CSL_STYLES else csl_style,
        csl_file=resolved_csl_file,
        output_format=output_format,
        command=command,
        command_str=command_str,
        bibliography_entries_count=len(csl_items),
        excluded_blocked_count=excluded_blocked_count,
        normalized_citations_count=normalized_count,
        cited_citekeys=cited_citekeys,
        blocked_citekeys=blocked_citekeys,
        unknown_citekeys=unknown_citekeys,
        warnings=warnings,
    )

    manifest = bundle.to_manifest_dict(workspace_id=cfg.workspace_id, locale=cfg.locale)
    write_json(manifest_path, manifest)

    safe_note = redact_secrets(
        f"Exported Pandoc --citeproc bundle ({output_format}, style={bundle.csl_style}) "
        f"with {len(csl_items)} CSL-JSON entries (excluded_blocked={excluded_blocked_count})."
    )[:480]
    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri interop pandoc-bundle",
        input_sha256=sha256_file(src_md),
        output_sha256=sha256_file(manifest_path),
        llm_involved=False,
        disclosure_category="none",
        human_verified=False,
        summary_note=safe_note,
    )
    bundle.provenance_event_id = prov.prov_id
    return bundle


def run_pandoc_if_available(
    bundle: PandocBundle,
    *,
    execute: bool = False,
    timeout: int = PANDOC_TIMEOUT,
) -> PandocExecutionResult:
    """Execute ``pandoc`` via ``subprocess.run`` ONLY when ``execute=True`` and pandoc exists."""
    pandoc_bin = shutil.which("pandoc")
    if not execute:
        return PandocExecutionResult(
            executed=False,
            available=pandoc_bin is not None,
            pandoc_path=pandoc_bin,
            ok=True,
            returncode=None,
            output_path=None,
            command=list(bundle.command),
            command_str=bundle.command_str,
        )

    if pandoc_bin is None:
        return PandocExecutionResult(
            executed=False,
            available=False,
            pandoc_path=None,
            ok=True,
            returncode=None,
            output_path=None,
            command=list(bundle.command),
            command_str=bundle.command_str,
            warnings=[
                CliMessage(
                    code="PANDOC_NOT_INSTALLED",
                    message=(
                        "Pandoc executable was not found in PATH; bundle files and manifest "
                        "were generated without executing pandoc."
                    ),
                    remediation=(
                        "Install Pandoc (https://pandoc.org/installing.html) and run:\n"
                        f"{bundle.command_str}"
                    ),
                )
            ],
        )

    run_cmd = [pandoc_bin, *bundle.command[1:]]
    run_kwargs: dict[str, Any] = {
        "check": False,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if bundle.output_format == "pdf":
        # Paranoid TeX file-access guards alongside -no-shell-escape
        tex_env = dict(os.environ)
        tex_env["openin_any"] = "p"
        tex_env["openout_any"] = "p"
        run_kwargs["env"] = tex_env

    try:
        proc = subprocess.run(run_cmd, **run_kwargs)
    except subprocess.TimeoutExpired:
        return PandocExecutionResult(
            executed=True,
            available=True,
            pandoc_path=pandoc_bin,
            ok=False,
            returncode=None,
            output_path=None,
            command=list(bundle.command),
            command_str=bundle.command_str,
            errors=[
                CliMessage(
                    code="PANDOC_TIMEOUT",
                    message=f"Pandoc execution timed out after {timeout}s.",
                    remediation=f"Run manually to inspect output:\n{bundle.command_str}",
                )
            ],
        )

    stdout = redact_secrets(proc.stdout or "")
    stderr = redact_secrets(proc.stderr or "")
    if proc.returncode != 0:
        detail = stderr.strip() or stdout.strip() or f"exit code {proc.returncode}"
        return PandocExecutionResult(
            executed=True,
            available=True,
            pandoc_path=pandoc_bin,
            ok=False,
            returncode=proc.returncode,
            output_path=None,
            command=list(bundle.command),
            command_str=bundle.command_str,
            stdout=stdout,
            stderr=stderr,
            errors=[
                CliMessage(
                    code="PANDOC_EXECUTION_FAILED",
                    message=f"Pandoc exited with code {proc.returncode}: {detail[:300]}",
                    remediation=f"Inspect command:\n{bundle.command_str}",
                )
            ],
        )

    return PandocExecutionResult(
        executed=True,
        available=True,
        pandoc_path=pandoc_bin,
        ok=True,
        returncode=0,
        output_path=bundle.output_path if bundle.output_path.exists() else None,
        command=list(bundle.command),
        command_str=bundle.command_str,
        stdout=stdout,
        stderr=stderr,
    )
