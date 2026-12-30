"""CLI shell completion generator: ``ri completion bash|zsh|powershell [--out PATH]``.

Dynamically introspects ``build_parser(eager=True)`` so generated bash, zsh, and
PowerShell completion scripts stay 100% synchronized with live ``ri`` commands,
subcommands, options, and flag choices with zero third-party dependencies.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from research_intel import __version__
from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.core.cli_envelope import emit_result
from research_intel.core.cli_helpers import make_missing_subcommand_handler
from research_intel.core.io_utils import write_text_utf8
from research_intel.schemas.common import CliMessage, ExitCode

VALID_COMPLETION_SHELLS: tuple[str, ...] = ("bash", "zsh", "powershell")

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:@+/-]+$")
_CONTROL_WS_RE = re.compile(r"[\r\n\t]+")


@dataclass(frozen=True)
class CompletionNode:
    """Introspected CLI parser node for shell completion script generation."""

    path: tuple[str, ...]
    help_text: str
    subcommands: dict[str, CompletionNode] = field(default_factory=dict)
    options: tuple[str, ...] = ()
    option_choices: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _sanitize_help(text: str | None) -> str:
    """Sanitize argparse help copy into a safe single-line shell comment/description."""
    if not text or text == argparse.SUPPRESS:
        return ""
    cleaned = _CONTROL_WS_RE.sub(" ", str(text)).strip()
    cleaned = cleaned.replace("`", "").replace("$", "").replace("\\", "")
    return cleaned[:100]


def _sanitize_token(token: str) -> str | None:
    cleaned = str(token).strip()
    if not cleaned or not _SAFE_TOKEN_RE.match(cleaned):
        return None
    return cleaned


def _extract_completion_node(
    parser: argparse.ArgumentParser,
    path: tuple[str, ...] = (),
    help_text: str = "",
) -> CompletionNode:
    subcommands: dict[str, CompletionNode] = {}
    options_set: set[str] = set()
    option_choices: dict[str, tuple[str, ...]] = {}

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            help_by_name: dict[str, str] = {}
            for choice_action in getattr(action, "_choices_actions", ()):
                dest = str(getattr(choice_action, "dest", "") or "")
                htxt = getattr(choice_action, "help", "")
                if dest:
                    help_by_name[dest] = _sanitize_help(htxt)
            for name, subparser in sorted(action.choices.items()):
                if not isinstance(subparser, argparse.ArgumentParser):
                    continue
                safe_name = _sanitize_token(str(name))
                if safe_name is None:
                    continue
                sub_help = help_by_name.get(safe_name) or _sanitize_help(
                    getattr(subparser, "description", "")
                )
                subcommands[safe_name] = _extract_completion_node(
                    subparser,
                    (*path, safe_name),
                    sub_help,
                )
            continue

        if not action.option_strings:
            continue
        if action.help == argparse.SUPPRESS:
            continue

        parsed_choices: tuple[str, ...] = ()
        if action.choices is not None:
            safe_choices = [
                tok
                for c in action.choices
                if (tok := _sanitize_token(str(c))) is not None
            ]
            parsed_choices = tuple(sorted(set(safe_choices)))

        for opt in action.option_strings:
            safe_opt = _sanitize_token(opt)
            if safe_opt is None:
                continue
            options_set.add(safe_opt)
            if parsed_choices:
                option_choices[safe_opt] = parsed_choices

    return CompletionNode(
        path=path,
        help_text=help_text,
        subcommands=subcommands,
        options=tuple(sorted(options_set)),
        option_choices=option_choices,
    )


def introspect_cli_tree(parser: argparse.ArgumentParser | None = None) -> CompletionNode:
    """Introspect ``build_parser(eager=True)`` into a deterministic ``CompletionNode`` tree."""
    if parser is None:
        from research_intel.cli.app import build_parser

        parser = build_parser(eager=True)
    return _extract_completion_node(parser, (), "Research Intelligence Kit CLI")


def _flatten_nodes(node: CompletionNode) -> list[CompletionNode]:
    out = [node]
    for sub in node.subcommands.values():
        out.extend(_flatten_nodes(sub))
    return out


def _count_tree_commands(root: CompletionNode) -> tuple[int, int]:
    top_count = len(root.subcommands)
    sub_count = sum(len(child.subcommands) for child in root.subcommands.values())
    return top_count, sub_count


def _escape_single_quotes_sh(text: str) -> str:
    return text.replace("'", "'\"'\"'")


def _escape_single_quotes_ps(text: str) -> str:
    return text.replace("'", "''")


def generate_bash_completion(
    parser: argparse.ArgumentParser | None = None,
    *,
    root: CompletionNode | None = None,
) -> str:
    """Generate a self-contained bash completion script for ``ri``."""
    tree_root = root if root is not None else introspect_cli_tree(parser)
    nodes = _flatten_nodes(tree_root)
    global_opts = set(tree_root.options)

    known_paths = [
        " ".join(n.path)
        for n in nodes
        if n.path
    ]
    known_paths_blob = "|" + "|".join(known_paths) + "|"

    lines: list[str] = [
        f"# bash completion for ri (research-intel {__version__})",
        "# Load in current shell:  eval \"$(ri completion bash)\"",
        "# Or save persistently:   ri completion bash --out ~/.bash_completion.d/ri",
        "",
        "_ri_completions() {",
        "    local cur prev i w candidate cmd_path",
        '    cur="${COMP_WORDS[COMP_CWORD]}"',
        '    prev=""',
        "    if (( COMP_CWORD > 0 )); then",
        '        prev="${COMP_WORDS[COMP_CWORD-1]}"',
        "    fi",
        f'    local known_paths="{known_paths_blob}"',
        '    cmd_path=""',
        "    i=1",
        "    while (( i < COMP_CWORD )); do",
        '        w="${COMP_WORDS[i]}"',
        '        if [[ "$w" == "--" ]]; then',
        "            break",
        "        fi",
        '        if [[ "$w" == "--workspace" ]]; then',
        "            (( i += 2 ))",
        "            continue",
        "        fi",
        '        if [[ "$w" == -* ]]; then',
        "            (( i += 1 ))",
        "            continue",
        "        fi",
        '        if [[ -z "$cmd_path" ]]; then',
        '            candidate="$w"',
        "        else",
        '            candidate="$cmd_path $w"',
        "        fi",
        '        if [[ "$known_paths" == *"|${candidate}|"* ]]; then',
        '            cmd_path="$candidate"',
        "        fi",
        "        (( i += 1 ))",
        "    done",
        "",
        '    local opts=""',
        '    case "$cmd_path" in',
    ]

    for node in nodes:
        key = " ".join(node.path)
        merged_opts = sorted(global_opts | set(node.options))
        sub_names = sorted(node.subcommands.keys())
        words = " ".join([*sub_names, *merged_opts])
        lines.append(f'        "{key}")')
        if node.option_choices:
            lines.append('            case "$prev" in')
            for opt_name, choices in sorted(node.option_choices.items()):
                choice_str = " ".join(choices)
                lines.append(f'                "{opt_name}")')
                lines.append(
                    f'                    COMPREPLY=( $(compgen -W "{choice_str}" -- "$cur") )'
                )
                lines.append("                    return 0")
                lines.append("                    ;;")
            lines.append("            esac")
        lines.append(f'            opts="{words}"')
        lines.append("            ;;")

    lines.extend(
        [
            "    esac",
            "",
            '    COMPREPLY=( $(compgen -W "$opts" -- "$cur") )',
            "    return 0",
            "}",
            "",
            "complete -o default -F _ri_completions ri",
            "",
        ]
    )
    return "\n".join(lines)


def generate_zsh_completion(
    parser: argparse.ArgumentParser | None = None,
    *,
    root: CompletionNode | None = None,
) -> str:
    """Generate a self-contained zsh completion script for ``ri``."""
    tree_root = root if root is not None else introspect_cli_tree(parser)
    nodes = _flatten_nodes(tree_root)
    global_opts = set(tree_root.options)

    known_paths = [" ".join(n.path) for n in nodes if n.path]
    known_paths_blob = "|" + "|".join(known_paths) + "|"

    lines: list[str] = [
        "#compdef ri",
        f"# zsh completion for ri (research-intel {__version__})",
        "# Load in current shell:  eval \"$(ri completion zsh)\"",
        "# Or save to fpath:       ri completion zsh --out ~/.zsh/completions/_ri",
        "",
        "_ri() {",
        "    local cur prev i w candidate cmd_path",
        '    cur="${words[CURRENT]}"',
        '    prev="${words[CURRENT-1]:-}"',
        f'    local known_paths="{known_paths_blob}"',
        '    cmd_path=""',
        "    i=2",
        "    while (( i < CURRENT )); do",
        '        w="${words[i]}"',
        '        if [[ "$w" == "--" ]]; then',
        "            break",
        "        fi",
        '        if [[ "$w" == "--workspace" ]]; then',
        "            (( i += 2 ))",
        "            continue",
        "        fi",
        '        if [[ "$w" == -* ]]; then',
        "            (( i += 1 ))",
        "            continue",
        "        fi",
        '        if [[ -z "$cmd_path" ]]; then',
        '            candidate="$w"',
        "        else",
        '            candidate="$cmd_path $w"',
        "        fi",
        '        if [[ "$known_paths" == *"|${candidate}|"* ]]; then',
        '            cmd_path="$candidate"',
        "        fi",
        "        (( i += 1 ))",
        "    done",
        "",
        "    local -a subcmds flags choices",
        '    case "$cmd_path" in',
    ]

    for node in nodes:
        key = " ".join(node.path)
        merged_opts = sorted(global_opts | set(node.options))
        lines.append(f"        '{key}')")
        if node.option_choices:
            lines.append('            case "$prev" in')
            for opt_name, choices in sorted(node.option_choices.items()):
                ch_items = " ".join(f"'{c}'" for c in choices)
                lines.append(f"                '{opt_name}')")
                lines.append(f"                    choices=({ch_items})")
                lines.append("                    compadd -- $choices")
                lines.append("                    return 0")
                lines.append("                    ;;")
            lines.append("            esac")
        if node.subcommands:
            lines.append("            subcmds=(")
            for sub_name, sub_node in sorted(node.subcommands.items()):
                desc = _escape_single_quotes_sh(sub_node.help_text or f"ri {sub_name}")
                desc = desc.replace(":", " -")
                lines.append(f"                '{sub_name}:{desc}'")
            lines.append("            )")
            lines.append("            _describe -t commands 'ri command' subcmds")
        if merged_opts:
            flag_items = " ".join(f"'{opt}'" for opt in merged_opts)
            lines.append(f"            flags=({flag_items})")
            lines.append("            compadd -- $flags")
        lines.append("            ;;")

    lines.extend(
        [
            "    esac",
            "}",
            "",
            'if (( $+functions[compdef] )); then',
            "    compdef _ri ri",
            "fi",
            "",
        ]
    )
    return "\n".join(lines)


def generate_powershell_completion(
    parser: argparse.ArgumentParser | None = None,
    *,
    root: CompletionNode | None = None,
) -> str:
    """Generate a self-contained PowerShell ``Register-ArgumentCompleter`` script for ``ri``."""
    tree_root = root if root is not None else introspect_cli_tree(parser)
    nodes = _flatten_nodes(tree_root)
    global_opts = set(tree_root.options)

    lines: list[str] = [
        f"# PowerShell completion for ri (research-intel {__version__})",
        "# Load in session:  ri completion powershell | Out-String | Invoke-Expression",
        "# Or save to file:  ri completion powershell --out ri-completion.ps1",
        "",
        "Register-ArgumentCompleter -Native -CommandName 'ri' -ScriptBlock {",
        "    param($wordToComplete, $commandAst, $cursorPosition)",
        "    $tree = @{",
    ]

    for node in nodes:
        key = _escape_single_quotes_ps(" ".join(node.path))
        sub_names = sorted(node.subcommands.keys())
        merged_opts = sorted(global_opts | set(node.options))
        sub_arr = ", ".join(f"'{_escape_single_quotes_ps(s)}'" for s in sub_names)
        flag_arr = ", ".join(f"'{_escape_single_quotes_ps(f)}'" for f in merged_opts)
        choice_pairs: list[str] = []
        for opt_name, choices in sorted(node.option_choices.items()):
            ch_arr = ", ".join(f"'{_escape_single_quotes_ps(c)}'" for c in choices)
            choice_pairs.append(f"'{_escape_single_quotes_ps(opt_name)}' = @({ch_arr})")
        choices_ht = "@{ " + "; ".join(choice_pairs) + " }" if choice_pairs else "@{}"
        lines.append(
            f"        '{key}' = @{{ Subcommands = @({sub_arr}); "
            f"Flags = @({flag_arr}); Choices = {choices_ht} }}"
        )

    lines.extend(
        [
            "    }",
            "",
            "    $elements = @($commandAst.CommandElements | ForEach-Object { $_.Extent.Text })",
            "    $cmdPath = ''",
            "    $prev = ''",
            "    $limit = $elements.Count",
            "    if ($wordToComplete -ne '' -and $limit -gt 1) { $limit = $limit - 1 }",
            "    $i = 1",
            "    while ($i -lt $limit) {",
            "        $tok = $elements[$i]",
            "        if ($tok -eq '--') { break }",
            "        if ($tok -eq '--workspace') {",
            "            $prev = $tok",
            "            $i += 2",
            "            continue",
            "        }",
            "        $prev = $tok",
            "        if ($tok.StartsWith('-')) {",
            "            $i += 1",
            "            continue",
            "        }",
            "        $candidate = if ($cmdPath -eq '') { $tok } else { \"$cmdPath $tok\" }",
            "        if ($tree.ContainsKey($candidate)) {",
            "            $cmdPath = $candidate",
            "        }",
            "        $i += 1",
            "    }",
            "",
            "    $node = $tree[$cmdPath]",
            "    if ($null -eq $node) { $node = $tree[''] }",
            "",
            "    if ($prev -ne '' -and $node.Choices.ContainsKey($prev)) {",
            "        $candidates = $node.Choices[$prev]",
            "    } elseif ($wordToComplete.StartsWith('-')) {",
            "        $candidates = $node.Flags",
            "    } else {",
            "        $candidates = @($node.Subcommands) + @($node.Flags)",
            "    }",
            "",
            "    $candidates | Where-Object { $_ -like \"$wordToComplete*\" } | ForEach-Object {",
            "        [System.Management.Automation.CompletionResult]::new(",
            "            $_, $_, 'ParameterValue', $_",
            "        )",
            "    }",
            "}",
            "",
        ]
    )
    return "\n".join(lines)


def generate_completion_script(
    shell: str,
    parser: argparse.ArgumentParser | None = None,
    *,
    root: CompletionNode | None = None,
) -> str:
    """Dispatch shell completion generation for ``bash``, ``zsh``, or ``powershell``."""
    normalized = str(shell).strip().lower()
    if normalized == "bash":
        return generate_bash_completion(parser, root=root)
    if normalized == "zsh":
        return generate_zsh_completion(parser, root=root)
    if normalized == "powershell":
        return generate_powershell_completion(parser, root=root)
    raise ValueError(
        f"Unsupported shell {shell!r}; expected one of {', '.join(VALID_COMPLETION_SHELLS)}."
    )


def _handle_completion_shell(shell: str, args: argparse.Namespace) -> int:
    command = f"ri completion {shell}"
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    raw_out = getattr(args, "out", None)

    root = introspect_cli_tree()
    top_count, sub_count = _count_tree_commands(root)
    script = generate_completion_script(shell, root=root)
    script_bytes = len(script.encode("utf-8"))
    script_lines = script.count("\n")

    if raw_out is not None:
        out_str = str(raw_out).strip()
        if not out_str or "\x00" in out_str:
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="INVALID_OUTPUT_PATH",
                        message=f"Invalid --out path: {raw_out!r}.",
                    )
                ],
            )
        out_path = Path(out_str)
        if out_path.is_symlink():
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="SYMLINK_OUTPUT_REJECTED",
                        message=f"Refusing to overwrite symlinked output path: {out_path}.",
                    )
                ],
            )
        if out_path.is_dir():
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.USAGE_ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="OUTPUT_PATH_IS_DIR",
                        message=f"Output path is an existing directory: {out_path}.",
                    )
                ],
            )
        try:
            write_text_utf8(out_path, script)
        except OSError as exc:
            return emit_result(
                command,
                ok=False,
                exit_code=ExitCode.ERROR,
                as_json=as_json,
                errors=[
                    CliMessage(
                        code="WRITE_FAILED",
                        message=f"Failed to write {shell} completion script to {out_path}: {exc}",
                    )
                ],
            )

        data_out: dict[str, Any] = {
            "shell": shell,
            "out_path": str(out_path.resolve()),
            "bytes": script_bytes,
            "lines": script_lines,
            "commands_count": top_count,
            "subcommands_count": sub_count,
        }
        return emit_result(
            command,
            ok=True,
            exit_code=ExitCode.OK,
            as_json=as_json,
            quiet=quiet,
            human_text=(
                f"[OK] Wrote {shell} completion script to {out_path} "
                f"({script_bytes} bytes, {top_count} commands, {sub_count} subcommands)."
            ),
            data=data_out,
        )

    if as_json:
        return emit_result(
            command,
            ok=True,
            exit_code=ExitCode.OK,
            as_json=True,
            data={
                "shell": shell,
                "script": script,
                "bytes": script_bytes,
                "lines": script_lines,
                "commands_count": top_count,
                "subcommands_count": sub_count,
            },
        )

    sys.stdout.write(script)
    sys.stdout.flush()
    return int(ExitCode.OK)


def handle_completion_bash(args: argparse.Namespace) -> int:
    return _handle_completion_shell("bash", args)


def handle_completion_zsh(args: argparse.Namespace) -> int:
    return _handle_completion_shell("zsh", args)


def handle_completion_powershell(args: argparse.Namespace) -> int:
    return _handle_completion_shell("powershell", args)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``ri completion bash|zsh|powershell [--out PATH]``."""
    p_comp = subparsers.add_parser(
        "completion",
        parents=[GLOBAL_PARENT_PARSER],
        help="Generate bash, zsh, or PowerShell completion scripts from the live CLI parser.",
    )
    p_comp.set_defaults(
        handler=make_missing_subcommand_handler(
            p_comp,
            "ri completion",
            valid_subcommands=VALID_COMPLETION_SHELLS,
        )
    )
    sub = p_comp.add_subparsers(
        dest="completion_shell",
        metavar="<bash|zsh|powershell>",
    )

    for shell_name, handler_fn, help_desc in (
        ("bash", handle_completion_bash, "Generate bash completion script for ri."),
        ("zsh", handle_completion_zsh, "Generate zsh completion script (#compdef ri) for ri."),
        (
            "powershell",
            handle_completion_powershell,
            "Generate PowerShell Register-ArgumentCompleter script for ri.",
        ),
    ):
        p_shell = sub.add_parser(
            shell_name,
            parents=[GLOBAL_PARENT_PARSER],
            help=help_desc,
        )
        p_shell.add_argument(
            "--out",
            default=None,
            metavar="PATH",
            help="Write generated completion script to PATH instead of stdout.",
        )
        p_shell.set_defaults(handler=handler_fn)


__all__ = [
    "VALID_COMPLETION_SHELLS",
    "CompletionNode",
    "generate_bash_completion",
    "generate_completion_script",
    "generate_powershell_completion",
    "generate_zsh_completion",
    "handle_completion_bash",
    "handle_completion_powershell",
    "handle_completion_zsh",
    "introspect_cli_tree",
    "register",
]
