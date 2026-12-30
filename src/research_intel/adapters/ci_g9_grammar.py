"""CI-G9: Mechanical CLI-vs-Skills / Checklists / Templates / Docs / Evals Grammar Gate.

Introspects ``research_intel.cli.app.build_parser(eager=True)`` (or an injected parser) and
fails closed whenever any skill, reference, checklist, template, role prompt, root doc, or
eval dataset JSON cites a non-existent ``ri`` command/subcommand/flag/choice, hardcoded
``uv run ri`` in portable skills/role prompts, legacy v0.1 ``tools/*.py`` script, or removed
``research_intel.export.stats`` symbol.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from research_intel.adapters.ci_gates import CiGateResult

_SHELL_FENCE_LANGS: frozenset[str] = frozenset(
    {
        "",
        "bash",
        "sh",
        "shell",
        "zsh",
        "powershell",
        "pwsh",
        "ps1",
        "console",
        "text",
        "cmd",
        "dos",
    }
)
_FENCE_OPEN_RE: re.Pattern[str] = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_LEGACY_TOOLS_RE: re.Pattern[str] = re.compile(r"\btools/[A-Za-z0-9_-]+\.py\b")
_DEAD_STATS_API_RE: re.Pattern[str] = re.compile(
    r"\b(chi2_or_fisher|holm_adjust|classification_metrics)\b"
)
_BAD_WILSON_ALPHA_RE: re.Pattern[str] = re.compile(r"\bwilson_ci\s*\([^)]*\balpha\s*=")
_RI_CMD_PREFIX_RE: re.Pattern[str] = re.compile(r"^(?:uv\s+run\s+(?:--frozen\s+)?)?ri(?:\s+|$)")
_UV_RUN_RI_RE: re.Pattern[str] = re.compile(r"\buv\s+run\s+(?:--frozen\s+)?ri(?:\s+|$)")
_EVAL_RI_START_RE: re.Pattern[str] = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:uv\s+run\s+(?:--frozen\s+)?)?ri(?=[ \t]+[a-z0-9-])"
)
_PROMPT_PREFIX_RE: re.Pattern[str] = re.compile(r"^(?:\$|PS(?: [^>]+)?>)\s+")
_METAVAR_RE: re.Pattern[str] = re.compile(r"^[A-Z][A-Z0-9_]*$")
_SUBCMD_WORD_RE: re.Pattern[str] = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_PAREN_CHOICE_RE: re.Pattern[str] = re.compile(r"\(([^()]*\|[^()]*)\)")
_INLINE_CODE_RE: re.Pattern[str] = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1")

_ZERO_ARG_ACTION_TYPES: tuple[type[argparse.Action], ...] = (
    argparse._StoreTrueAction,
    argparse._StoreFalseAction,
    argparse._StoreConstAction,
    argparse._AppendConstAction,
    argparse._CountAction,
    argparse._HelpAction,
    argparse._VersionAction,
)


@dataclass(frozen=True)
class _OptionSpec:
    takes_value: bool
    nargs: int | str | None
    choices: frozenset[str] | None


@dataclass(frozen=True)
class _ParserNode:
    path: tuple[str, ...]
    subcommands: dict[str, _ParserNode]
    options: dict[str, _OptionSpec]
    min_positionals: int
    max_positionals: int | None


@dataclass(frozen=True)
class _CmdToken:
    text: str
    quoted: bool
    is_placeholder: bool


def _extract_parser_node(
    parser: argparse.ArgumentParser,
    path: tuple[str, ...] = ("ri",),
) -> _ParserNode:
    options: dict[str, _OptionSpec] = {}
    subcommands: dict[str, _ParserNode] = {}
    min_pos = 0
    max_pos: int | None = 0

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                if isinstance(subparser, argparse.ArgumentParser):
                    subcommands[str(name)] = _extract_parser_node(subparser, (*path, str(name)))
            continue

        if action.option_strings:
            takes_value = not (
                isinstance(action, _ZERO_ARG_ACTION_TYPES) or action.nargs == 0
            )
            choices = (
                frozenset(str(c) for c in action.choices)
                if action.choices is not None
                else None
            )
            spec = _OptionSpec(
                takes_value=takes_value,
                nargs=0 if not takes_value else action.nargs,
                choices=choices,
            )
            for opt in action.option_strings:
                options[opt] = spec
            continue

        if isinstance(action, argparse._HelpAction):
            continue

        nargs = action.nargs
        if nargs is None:
            min_pos += 1
            if max_pos is not None:
                max_pos += 1
        elif nargs == "?":
            if max_pos is not None:
                max_pos += 1
        elif nargs == "+":
            min_pos += 1
            max_pos = None
        elif nargs in ("*", argparse.REMAINDER, "..."):
            max_pos = None
        elif isinstance(nargs, int):
            min_pos += nargs
            if max_pos is not None:
                max_pos += nargs

    return _ParserNode(
        path=path,
        subcommands=subcommands,
        options=options,
        min_positionals=min_pos,
        max_positionals=max_pos,
    )


def _split_shell_chain(command_line: str) -> list[str]:
    """Split a shell line on unquoted ``&&``, ``||``, or ``;`` separators."""
    parts: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    angle_depth = 0
    idx = 0
    n = len(command_line)
    while idx < n:
        ch = command_line[idx]
        if in_quote is not None:
            buf.append(ch)
            if ch == in_quote and (idx == 0 or command_line[idx - 1] != "\\"):
                in_quote = None
            idx += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            buf.append(ch)
            idx += 1
            continue
        if ch == "<":
            angle_depth += 1
            buf.append(ch)
            idx += 1
            continue
        if ch == ">" and angle_depth > 0:
            angle_depth -= 1
            buf.append(ch)
            idx += 1
            continue
        if angle_depth == 0:
            if command_line[idx : idx + 2] in ("&&", "||"):
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                idx += 2
                continue
            if ch == ";":
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                idx += 1
                continue
        buf.append(ch)
        idx += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _expand_paren_choices(raw: str, *, limit: int = 16) -> list[str]:
    """Expand parenthesized option alternatives like ``(--input FILE | --stdin)``."""
    variants = [raw]
    for _ in range(4):
        next_variants: list[str] = []
        changed = False
        for item in variants:
            match = _PAREN_CHOICE_RE.search(item)
            if match is None:
                next_variants.append(item)
                continue
            branches = [b.strip() for b in match.group(1).split("|") if b.strip()]
            if not branches:
                next_variants.append(item)
                continue
            changed = True
            for branch in branches:
                expanded = f"{item[: match.start()]} {branch} {item[match.end() :]}"
                next_variants.append(expanded)
                if len(next_variants) >= limit:
                    break
            if len(next_variants) >= limit:
                break
        variants = next_variants
        if not changed:
            break
    return variants


def _tokenize_ri_command(raw: str) -> list[_CmdToken]:
    """Tokenize a Markdown CLI snippet preserving quoted strings and ``<placeholder>`` groups."""
    tokens: list[_CmdToken] = []
    idx = 0
    n = len(raw)
    while idx < n:
        ch = raw[idx]
        if ch.isspace() or ch in "[]":
            idx += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            idx += 1
            start = idx
            while idx < n and not (raw[idx] == quote and raw[idx - 1] != "\\"):
                idx += 1
            text = raw[start:idx]
            if idx < n and raw[idx] == quote:
                idx += 1
            is_ph = (
                text == "..."
                or (text.startswith("<") and text.endswith(">"))
                or (text.startswith("{") and text.endswith("}"))
            )
            tokens.append(_CmdToken(text=text, quoted=True, is_placeholder=is_ph))
            continue
        if ch in "<{":
            close_ch = ">" if ch == "<" else "}"
            end = raw.find(close_ch, idx + 1)
            if end != -1:
                text = raw[idx : end + 1]
                tokens.append(_CmdToken(text=text, quoted=False, is_placeholder=True))
                idx = end + 1
                continue
        start = idx
        while idx < n and not raw[idx].isspace() and raw[idx] not in "[]":
            if raw[idx] == "<":
                end_angle = raw.find(">", idx + 1)
                if end_angle != -1:
                    idx = end_angle + 1
                    continue
            idx += 1
        word = raw[start:idx]
        if word:
            is_ph = (
                word == "..."
                or ("<" in word and ">" in word)
                or ("{" in word and "}" in word)
                or bool(_METAVAR_RE.match(word))
            )
            tokens.append(_CmdToken(text=word, quoted=False, is_placeholder=is_ph))
    return tokens


def _is_negative_number(token: str) -> bool:
    if not token.startswith("-") or len(token) < 2:
        return False
    try:
        float(token)
        return True
    except ValueError:
        return False


def _validate_choice_value(
    val_tok: _CmdToken,
    choices: frozenset[str],
    opt_name: str,
    cmd_label: str,
) -> str | None:
    if val_tok.is_placeholder or not val_tok.text:
        return None
    text = val_tok.text
    if "|" in text:
        alts = [part.strip() for part in text.split("|") if part.strip()]
        if alts and all(alt in choices for alt in alts):
            return None
        bad = [alt for alt in alts if alt not in choices]
        return (
            f"Invalid choice(s) {bad!r} for '{opt_name}' on '{cmd_label}' "
            f"(allowed: {sorted(choices)})."
        )
    if text not in choices:
        return (
            f"Invalid choice '{text}' for '{opt_name}' on '{cmd_label}' "
            f"(allowed: {sorted(choices)})."
        )
    return None


def _validate_tokens_against_node(
    tokens: list[_CmdToken],
    node: _ParserNode,
    *,
    root_options: dict[str, _OptionSpec],
    is_code_block: bool,
) -> list[str]:
    violations: list[str] = []
    idx = 0
    cur = node
    n = len(tokens)

    # 1. Descend command / subcommand tree (allowing hoisted global options before commands).
    while cur.subcommands and idx < n:
        tok = tokens[idx]
        if tok.text == "...":
            return violations
        if tok.text.startswith("-") and tok.text != "-":
            opt_name, has_eq, inline_val = tok.text.partition("=")
            spec = cur.options.get(opt_name) or root_options.get(opt_name)
            if spec is None:
                violations.append(
                    f"Unknown flag '{opt_name}' for '{' '.join(cur.path)}'."
                )
                return violations
            idx += 1
            if spec.takes_value and not has_eq:
                if idx >= n or (
                    tokens[idx].text.startswith("-")
                    and tokens[idx].text != "-"
                    and not _is_negative_number(tokens[idx].text)
                ):
                    violations.append(
                        f"Missing value for flag '{opt_name}' on '{' '.join(cur.path)}'."
                    )
                    return violations
                if spec.choices is not None:
                    err = _validate_choice_value(
                        tokens[idx], spec.choices, opt_name, " ".join(cur.path)
                    )
                    if err:
                        violations.append(err)
                idx += 1
            elif spec.takes_value and has_eq and spec.choices is not None:
                err = _validate_choice_value(
                    _CmdToken(text=inline_val, quoted=False, is_placeholder=False),
                    spec.choices,
                    opt_name,
                    " ".join(cur.path),
                )
                if err:
                    violations.append(err)
            elif not spec.takes_value and has_eq:
                violations.append(
                    f"Flag '{opt_name}' on '{' '.join(cur.path)}' does not take a value."
                )
            continue

        if tok.is_placeholder:
            # Generic placeholder like `ri <cmd> --json` or `ri discover ... --json`.
            idx += 1
            break

        # Pipe or slash shorthand across subcommands (`list|validate|check` or `source/catalog`).
        if "|" in tok.text or (
            "/" in tok.text
            and "." not in tok.text
            and all(_SUBCMD_WORD_RE.match(p) for p in tok.text.split("/") if p)
        ):
            sep = "|" if "|" in tok.text else "/"
            alts = [part for part in tok.text.split(sep) if part]
            rest = tokens[idx + 1 :]
            for alt in alts:
                alt_tok = _CmdToken(text=alt, quoted=False, is_placeholder=False)
                violations.extend(
                    _validate_tokens_against_node(
                        [alt_tok, *rest],
                        cur,
                        root_options=root_options,
                        is_code_block=is_code_block,
                    )
                )
            return violations

        if tok.text not in cur.subcommands:
            violations.append(
                f"Unknown subcommand '{tok.text}' for '{' '.join(cur.path)}' "
                f"(valid: {sorted(cur.subcommands.keys())})."
            )
            return violations

        cur = cur.subcommands[tok.text]
        idx += 1

    # 2. Validate remaining options and positional arguments on the resolved parser node.
    cmd_label = " ".join(cur.path)
    allowed_opts = {**root_options, **cur.options}
    positional_count = 0
    saw_any_flag = False
    saw_help = False
    has_ellipsis = False
    stop_options = False

    while idx < n:
        tok = tokens[idx]
        if tok.text == "...":
            has_ellipsis = True
            idx += 1
            continue
        if not stop_options and tok.text == "--":
            stop_options = True
            idx += 1
            continue
        if (
            not stop_options
            and tok.text.startswith("-")
            and tok.text != "-"
            and not _is_negative_number(tok.text)
        ):
            opt_name, has_eq, inline_val = tok.text.partition("=")
            if opt_name in ("-h", "--help", "-V", "--version"):
                saw_help = True
                idx += 1
                continue
            spec = allowed_opts.get(opt_name)
            if spec is None:
                violations.append(f"Unknown flag '{opt_name}' for '{cmd_label}'.")
                idx += 1
                continue
            saw_any_flag = True
            idx += 1
            if not spec.takes_value:
                if has_eq:
                    violations.append(f"Flag '{opt_name}' on '{cmd_label}' does not take a value.")
                continue
            if has_eq:
                if spec.choices is not None:
                    err = _validate_choice_value(
                        _CmdToken(text=inline_val, quoted=False, is_placeholder=False),
                        spec.choices,
                        opt_name,
                        cmd_label,
                    )
                    if err:
                        violations.append(err)
                continue
            if spec.nargs == "+":
                consumed = 0
                while idx < n:
                    nxt = tokens[idx]
                    if nxt.text == "...":
                        has_ellipsis = True
                        consumed += 1
                        idx += 1
                        continue
                    if (
                        nxt.text.startswith("-")
                        and nxt.text != "-"
                        and not _is_negative_number(nxt.text)
                    ):
                        break
                    if spec.choices is not None:
                        err = _validate_choice_value(nxt, spec.choices, opt_name, cmd_label)
                        if err:
                            violations.append(err)
                    consumed += 1
                    idx += 1
                if consumed == 0 and not has_ellipsis:
                    violations.append(f"Missing value for flag '{opt_name}' on '{cmd_label}'.")
                continue
            if spec.nargs in ("*", "?"):
                if idx < n and not (
                    tokens[idx].text.startswith("-")
                    and tokens[idx].text != "-"
                    and not _is_negative_number(tokens[idx].text)
                ):
                    idx += 1
                continue
            # Single-value option (nargs is None or 1)
            if idx >= n:
                if not has_ellipsis:
                    violations.append(f"Missing value for flag '{opt_name}' on '{cmd_label}'.")
                continue
            val_tok = tokens[idx]
            if val_tok.text == "...":
                has_ellipsis = True
                idx += 1
                continue
            if (
                val_tok.text.startswith("-")
                and val_tok.text != "-"
                and not _is_negative_number(val_tok.text)
            ):
                violations.append(f"Missing value for flag '{opt_name}' on '{cmd_label}'.")
                continue
            if spec.choices is not None:
                err = _validate_choice_value(val_tok, spec.choices, opt_name, cmd_label)
                if err:
                    violations.append(err)
            idx += 1
            continue

        positional_count += 1
        idx += 1

    if not cur.subcommands:
        if cur.max_positionals is not None and positional_count > cur.max_positionals:
            violations.append(
                f"Unexpected extra positional argument(s) on '{cmd_label}' "
                f"(got {positional_count}, max {cur.max_positionals})."
            )
        if (
            cur.min_positionals > 0
            and positional_count < cur.min_positionals
            and (is_code_block or saw_any_flag)
            and not has_ellipsis
            and not saw_help
        ):
            violations.append(
                f"Missing required positional argument(s) on '{cmd_label}' "
                f"(got {positional_count}, required {cur.min_positionals})."
            )
    return violations


def _validate_ri_snippet(
    snippet: str,
    root_node: _ParserNode,
    *,
    is_code_block: bool,
) -> list[str]:
    cleaned = snippet.strip()
    if not _RI_CMD_PREFIX_RE.match(cleaned):
        return []
    if cleaned.startswith("uv run "):
        cleaned = cleaned[len("uv run ") :].strip()
        if cleaned.startswith("--frozen "):
            cleaned = cleaned[len("--frozen ") :].strip()
    if cleaned == "ri":
        return []
    rest = cleaned[2:].strip()
    if not rest:
        return []

    violations: list[str] = []
    for variant in _expand_paren_choices(rest):
        tokens = _tokenize_ri_command(variant)
        if not tokens:
            continue
        violations.extend(
            _validate_tokens_against_node(
                tokens,
                root_node,
                root_options=root_node.options,
                is_code_block=is_code_block,
            )
        )
    return violations


def _is_portable_skill_or_prompt(rel: str, path: Path) -> bool:
    """Return True for SKILL.md, references/*.md, and role prompts requiring bare ``ri``."""
    norm = rel.replace("\\", "/")
    is_md = path.suffix.lower() == ".md"
    if path.name == "SKILL.md" and (
        norm.startswith(".agents/skills/") or norm.startswith("packs/")
    ):
        return True
    if is_md and (path.parent.name == "references" or "/references/" in norm):
        return True
    return norm.startswith("specs/roles/prompts/") and is_md


def _iter_json_strings(obj: Any, prefix: str = "") -> Iterable[tuple[str, str]]:
    if isinstance(obj, str):
        yield prefix or "$", obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            sub = f"{prefix}.{k}" if prefix else str(k)
            yield from _iter_json_strings(v, sub)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            sub = f"{prefix}[{idx}]"
            yield from _iter_json_strings(item, sub)


def _validate_prose_ri_commands(
    text: str,
    root_node: _ParserNode,
) -> tuple[int, list[str]]:
    """Validate ``ri <cmd> ...`` invocations embedded in JSON eval dataset prose strings."""
    checked = 0
    violations: list[str] = []
    for match in _EVAL_RI_START_RE.finditer(text):
        tail = text[match.end() :].lstrip()
        raw_words = [
            w.rstrip(".:!?'\"")
            for w in re.split(r"[\s,;()\[\]{}]+", tail)
            if w.rstrip(".:!?'\"")
        ]
        if not raw_words:
            continue
        checked += 1
        cur = root_node
        idx = 0
        n = len(raw_words)
        failed = False

        while cur.subcommands and idx < n:
            w = raw_words[idx]
            if w.startswith("-") and w != "-":
                opt_name, has_eq, _ = w.partition("=")
                spec = cur.options.get(opt_name) or root_node.options.get(opt_name)
                if spec is None:
                    violations.append(
                        f"Unknown flag '{opt_name}' for '{' '.join(cur.path)}'."
                    )
                    failed = True
                    break
                idx += 1
                if spec.takes_value and not has_eq and idx < n:
                    idx += 1
                continue
            if w not in cur.subcommands:
                violations.append(
                    f"Unknown subcommand '{w}' for '{' '.join(cur.path)}' "
                    f"(valid: {sorted(cur.subcommands.keys())})."
                )
                failed = True
                break
            cur = cur.subcommands[w]
            idx += 1

        if failed or cur.subcommands:
            continue

        allowed_opts = {**root_node.options, **cur.options}
        cmd_label = " ".join(cur.path)
        while idx < n:
            w = raw_words[idx]
            if not (w.startswith("-") and w != "-" and not _is_negative_number(w)):
                break
            opt_name, has_eq, inline_val = w.partition("=")
            if opt_name in ("-h", "--help", "-V", "--version"):
                idx += 1
                continue
            spec = allowed_opts.get(opt_name)
            if spec is None:
                violations.append(f"Unknown flag '{opt_name}' for '{cmd_label}'.")
                idx += 1
                continue
            idx += 1
            if spec.takes_value and has_eq and spec.choices is not None:
                err = _validate_choice_value(
                    _CmdToken(text=inline_val, quoted=False, is_placeholder=False),
                    spec.choices,
                    opt_name,
                    cmd_label,
                )
                if err:
                    violations.append(err)
            elif spec.takes_value and not has_eq and idx < n and not raw_words[idx].startswith("-"):
                if spec.choices is not None:
                    err = _validate_choice_value(
                        _CmdToken(text=raw_words[idx], quoted=False, is_placeholder=False),
                        spec.choices,
                        opt_name,
                        cmd_label,
                    )
                    if err:
                        violations.append(err)
                idx += 1
    return checked, violations


def _collect_ci_g9_files(
    repo_root: Path,
    *,
    pack_ids: Sequence[str] | None = None,
) -> list[Path]:
    selected = set(pack_ids) if pack_ids is not None else None
    candidates: list[Path] = []

    agents_skills = repo_root / ".agents" / "skills"
    if agents_skills.is_dir():
        candidates.extend(sorted(agents_skills.glob("*/SKILL.md")))
        candidates.extend(sorted(agents_skills.glob("*/references/*.md")))

    packs_dir = repo_root / "packs"
    if packs_dir.is_dir():
        packs_readme = packs_dir / "README.md"
        if packs_readme.is_file():
            candidates.append(packs_readme)
        for pack_dir in sorted(p for p in packs_dir.iterdir() if p.is_dir()):
            if selected is not None and pack_dir.name not in selected:
                continue
            pack_readme = pack_dir / "README.md"
            if pack_readme.is_file():
                candidates.append(pack_readme)
            candidates.extend(sorted(pack_dir.glob("skills/*/SKILL.md")))
            candidates.extend(sorted(pack_dir.glob("skills/*/references/*.md")))
            candidates.extend(sorted(pack_dir.glob("checklists/*.md")))
            candidates.extend(sorted(pack_dir.glob("templates/*.md")))

    prompts_dir = repo_root / "specs" / "roles" / "prompts"
    if prompts_dir.is_dir():
        candidates.extend(sorted(prompts_dir.glob("*.md")))

    guides_dir = repo_root / "docs" / "guides"
    if guides_dir.is_dir():
        candidates.extend(sorted(guides_dir.glob("*.md")))

    for root_doc in ("AGENTS.md", "README.md", "SETUP.md", "CONTRIBUTING.md", "SECURITY.md"):
        doc_path = repo_root / root_doc
        if doc_path.is_file():
            candidates.append(doc_path)

    seen: set[Path] = set()
    unique: list[Path] = []
    for cand in candidates:
        if cand.is_symlink() or not cand.is_file():
            continue
        resolved = cand.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(cand)
    return unique


def check_ci_g9_cli_and_doc_grammar_drift(
    repo_root: Path,
    *,
    pack_ids: Sequence[str] | None = None,
    parser: argparse.ArgumentParser | None = None,
) -> CiGateResult:
    """CI-G9: Mechanical CLI-vs-Skills/Checklists/Templates/Docs/Evals grammar & legacy gate.

    Introspects ``research_intel.cli.app.build_parser(eager=True)`` and fails closed whenever
    any skill, reference, checklist, template, role prompt, root doc, or eval dataset JSON
    cites a non-existent ``ri`` command/subcommand/flag/choice, hardcoded ``uv run ri`` in
    portable skills/role prompts, legacy v0.1 ``tools/*.py`` script, or removed
    ``research_intel.export.stats`` symbol.
    """
    if parser is None:
        from research_intel.cli.app import build_parser

        parser = build_parser(eager=True)

    root_node = _extract_parser_node(parser, ("ri",))
    files = _collect_ci_g9_files(repo_root, pack_ids=pack_ids)
    violations: list[str] = []
    commands_checked = 0
    checked_files = len(files)

    for md_path in files:
        rel = md_path.relative_to(repo_root).as_posix()
        is_portable = _is_portable_skill_or_prompt(rel, md_path)
        try:
            text = md_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        lines = text.splitlines()
        in_fence = False
        fence_char = ""
        fence_len = 0
        fence_is_shell = False
        ignore_block = False
        ignore_next_fence = False
        ignore_this_fence = False
        pending_cmd = ""
        pending_line = 0

        for line_no, raw_line in enumerate(lines, 1):
            stripped = raw_line.strip()

            if "<!-- ci-g9:ignore-start -->" in raw_line:
                ignore_block = True
                continue
            if "<!-- ci-g9:ignore-end -->" in raw_line:
                ignore_block = False
                continue

            if not in_fence:
                if "<!-- ci-g9:ignore -->" in raw_line:
                    ignore_next_fence = True
                    continue
                m_open = _FENCE_OPEN_RE.match(raw_line)
                if m_open is not None:
                    fence_token = m_open.group(1)
                    info = m_open.group(2).strip()
                    if not (fence_token[0] == "`" and "`" in info):
                        in_fence = True
                        fence_char = fence_token[0]
                        fence_len = len(fence_token)
                        lang = info.split()[0].lower() if info else ""
                        fence_is_shell = lang in _SHELL_FENCE_LANGS
                        ignore_this_fence = ignore_block or ignore_next_fence
                        ignore_next_fence = False
                        pending_cmd = ""
                        pending_line = 0
                        continue
            else:
                if (
                    stripped
                    and set(stripped) == {fence_char}
                    and len(stripped) >= fence_len
                ):
                    if pending_cmd and fence_is_shell and not ignore_this_fence:
                        for seg in _split_shell_chain(pending_cmd):
                            seg = _PROMPT_PREFIX_RE.sub("", seg).strip()
                            if _RI_CMD_PREFIX_RE.match(seg):
                                commands_checked += 1
                                for msg in _validate_ri_snippet(
                                    seg, root_node, is_code_block=True
                                ):
                                    violations.append(f"{rel}:{pending_line}: {msg} [{seg}]")
                    in_fence = False
                    pending_cmd = ""
                    pending_line = 0
                    ignore_this_fence = False
                    continue

            if ignore_block or (in_fence and ignore_this_fence) or "ci-g9:ignore" in raw_line:
                continue

            # Ban hardcoded `uv run ri` inside portable SKILL.md, references/*.md, and role prompts.
            if is_portable and _UV_RUN_RI_RE.search(raw_line):
                violations.append(
                    f"{rel}:{line_no}: Hardcoded 'uv run ri' is forbidden in portable "
                    "skills, references, and role prompts; use bare 'ri' instead."
                )

            # Check dead legacy v0.1 tools/*.py and broken export.stats symbols everywhere.
            for legacy_m in _LEGACY_TOOLS_RE.finditer(raw_line):
                violations.append(
                    f"{rel}:{line_no}: Legacy v0.1 script reference '{legacy_m.group(0)}' "
                    "is forbidden; use deterministic 'ri' CLI."
                )
            for api_m in _DEAD_STATS_API_RE.finditer(raw_line):
                violations.append(
                    f"{rel}:{line_no}: Non-existent research_intel.export.stats symbol "
                    f"'{api_m.group(1)}' (use association_test, holm, or prf1)."
                )
            if _BAD_WILSON_ALPHA_RE.search(raw_line):
                violations.append(
                    f"{rel}:{line_no}: Invalid wilson_ci(..., alpha=...) signature "
                    "(use confidence=0.95)."
                )

            if in_fence:
                if not fence_is_shell:
                    continue
                if not stripped or stripped.startswith("#"):
                    continue
                if pending_cmd:
                    combined = f"{pending_cmd} {stripped}"
                else:
                    combined = stripped
                    pending_line = line_no
                if combined.endswith("\\") or combined.endswith("`"):
                    pending_cmd = combined[:-1].rstrip()
                    continue
                pending_cmd = ""
                for seg in _split_shell_chain(combined):
                    seg = _PROMPT_PREFIX_RE.sub("", seg).strip()
                    if _RI_CMD_PREFIX_RE.match(seg):
                        commands_checked += 1
                        for msg in _validate_ri_snippet(seg, root_node, is_code_block=True):
                            violations.append(f"{rel}:{pending_line}: {msg} [{seg}]")
                continue

            # Outside code blocks: reset single-line ignore_next_fence on non-empty prose
            if stripped:
                ignore_next_fence = False

            for code_m in _INLINE_CODE_RE.finditer(raw_line):
                snippet = code_m.group(2).replace(r"\|", "|").strip()
                if not _RI_CMD_PREFIX_RE.match(snippet):
                    continue
                commands_checked += 1
                for msg in _validate_ri_snippet(snippet, root_node, is_code_block=False):
                    violations.append(f"{rel}:{line_no}: {msg} [{snippet}]")

    # Also validate CLI commands embedded in evals/datasets/*.json.
    evals_datasets_dir = repo_root / "evals" / "datasets"
    if evals_datasets_dir.is_dir() and not evals_datasets_dir.is_symlink():
        for json_path in sorted(evals_datasets_dir.glob("*.json")):
            if json_path.is_symlink() or not json_path.is_file():
                continue
            checked_files += 1
            rel = json_path.relative_to(repo_root).as_posix()
            try:
                payload = json.loads(json_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                violations.append(f"{rel}: unreadable eval dataset JSON ({exc})")
                continue
            for jpath, text_val in _iter_json_strings(payload):
                for legacy_m in _LEGACY_TOOLS_RE.finditer(text_val):
                    violations.append(
                        f"{rel}:{jpath}: Legacy v0.1 script reference '{legacy_m.group(0)}' "
                        "is forbidden; use deterministic 'ri' CLI."
                    )
                for api_m in _DEAD_STATS_API_RE.finditer(text_val):
                    violations.append(
                        f"{rel}:{jpath}: Non-existent research_intel.export.stats symbol "
                        f"'{api_m.group(1)}' (use association_test, holm, or prf1)."
                    )
                n_checked, cmd_errs = _validate_prose_ri_commands(text_val, root_node)
                commands_checked += n_checked
                for msg in cmd_errs:
                    violations.append(f"{rel}:{jpath}: {msg}")

    passed = len(violations) == 0
    return CiGateResult(
        gate_id="CI-G9",
        name="CLI & Doc Grammar Drift",
        passed=passed,
        status="passed" if passed else "failed",
        violations=violations,
        details={
            "checked_files": checked_files,
            "commands_checked": commands_checked,
        },
    )


__all__ = [
    "_collect_ci_g9_files",
    "_extract_parser_node",
    "_is_portable_skill_or_prompt",
    "_validate_ri_snippet",
    "check_ci_g9_cli_and_doc_grammar_drift",
]
