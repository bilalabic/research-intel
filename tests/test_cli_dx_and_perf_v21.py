"""v2.1 Wave A tests for CLI performance, lazy barrels, wheel packaging, human DX,
dynamic pack stages, ri doctor --fix, ri quickstart, ri synthesis, and Wave B hooks.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
import tomllib
import types
from pathlib import Path
from typing import Any

import pytest

import research_intel
from research_intel.cli import app as cli_app
from research_intel.cli import cmd_audit
from research_intel.cli.app import (
    _hoist_global_flags,
    build_parser,
    clear_parser_cache,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.cli_envelope import emit_result, render_gates_table, render_table
from research_intel.core.io_utils import read_text_utf8, write_json, write_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.knowledge.store import add_claim, add_evidence
from research_intel.schemas import (
    ClaimRecord,
    CliEnvelope,
    CliMessage,
    CslAuthor,
    CslIssued,
    CslItem,
    EvidenceLink,
    EvidenceTier,
    EvidenceUnit,
    ExitCode,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceSpan,
    SourceVerification,
    VerificationStatus,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

ALL_FIVE_PACKS_STAGES: tuple[tuple[str, str, str], ...] = (
    ("tubitak-2209a", "rules/2209a-2026.json", "proposal"),
    ("journal-article", "rules/imrad-styles.json", "draft"),
    ("literature-review", "rules/prisma-2020.json", "protocol"),
    ("thesis", "rules/thesis-structure.json", "defense-ready"),
    ("grant-proposal", "rules/grant-generic.json", "budget-timeline"),
)


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _find_ri_executable() -> Path:
    candidates = [Path(sys.executable).parent, Path(sys.executable).resolve().parent]
    for scripts_dir in candidates:
        for name in ("ri.exe", "ri"):
            cand = scripts_dir / name
            if cand.is_file():
                return cand
    raise FileNotFoundError(f"Could not locate 'ri' executable under {candidates[0]}")


# ---------------------------------------------------------------------------
# 1. Packaging & Wheel Bundling (V21-011 / CONTRACT-03 / RT-06)
# ---------------------------------------------------------------------------


def test_pyproject_wheel_force_include_zero_bloat_and_version_lock() -> None:
    pyproject_path = REPO_ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    # Dynamic version SSOT lock: pyproject.toml matches research_intel.__version__
    assert data["project"]["version"] == research_intel.__version__

    # CI-G8: exact 11 original runtime dependencies, 0 new runtime deps, 0 forbidden
    deps = data["project"]["dependencies"]
    assert len(deps) == 11
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {
        "pydantic",
        "httpx",
        "pypdfium2",
        "pdfplumber",
        "python-docx",
        "openpyxl",
        "scipy",
        "numpy",
        "matplotlib",
        "pypdf",
        "pyyaml",
    }

    # CONTRACT-03: Hatchling wheel force-include bundles packs, skills, and roles
    force_include = data["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force_include["packs"] == "research_intel/_bundled/packs"
    assert force_include[".agents/skills"] == "research_intel/_bundled/.agents/skills"
    assert force_include["specs/roles"] == "research_intel/_bundled/specs/roles"


# ---------------------------------------------------------------------------
# 2. Performance, Lazy Imports & Zero runpy RuntimeWarning (V21-012 / V21-030)
# ---------------------------------------------------------------------------


def test_ri_version_startup_latency_and_zero_runpy_warning() -> None:
    ri_exe = _find_ri_executable()
    expected_version_banner = f"research-intel {research_intel.__version__}"

    # Warm once, then measure warm latency
    first = subprocess.run(
        [str(ri_exe), "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=10,
    )
    assert first.returncode == 0
    assert expected_version_banner in first.stdout

    t0 = time.perf_counter()
    warm = subprocess.run(
        [str(ri_exe), "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=10,
    )
    warm_ms = (time.perf_counter() - t0) * 1000.0
    assert warm.returncode == 0
    assert expected_version_banner in warm.stdout
    warm_limit_ms = 2000.0 if (sys.platform == "win32" or os.environ.get("CI")) else 500.0
    assert warm_ms < warm_limit_ms, (
        f"Warm ri --version took {warm_ms:.1f} ms (expected < {warm_limit_ms:.0f} ms)"
    )

    # python -m research_intel --version and python -m research_intel.cli.app --version: 0 warnings
    for mod in ("research_intel", "research_intel.cli.app"):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", mod, "-V"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=10,
        )
        assert proc.returncode == 0, proc.stderr
        assert expected_version_banner in proc.stdout
        assert "RuntimeWarning" not in proc.stderr


def test_lazy_imports_cli_app_export_and_ingest_barrels() -> None:
    script = """
import sys
import research_intel.cli.app as app
import research_intel.export as exp
import research_intel.ingest as ing

# Build default lazy parser (no cmd_* modules imported)
p = app.build_parser(eager=False)
assert p is not None

heavy = [
    m for m in (
        "matplotlib",
        "scipy",
        "numpy",
        "docx",
        "openpyxl",
        "pypdf",
        "pdfplumber",
        "pypdfium2",
        "lxml",
    )
    if m in sys.modules
]
assert not heavy, f"Heavy modules eagerly imported: {heavy}"

# Wave B lazy export mappings exist (CONTRACT-06)
assert "pabak" in exp.__all__
assert "gwet_ac1" in exp.__all__
assert "export_prisma_flow" in exp.__all__
assert exp._LAZY_EXPORTS["pabak"] == ("research_intel.export.stats_agreement", "pabak")
assert exp._LAZY_EXPORTS["gwet_ac1"] == ("research_intel.export.stats_agreement", "gwet_ac1")
assert exp._LAZY_EXPORTS["export_prisma_flow"] == (
    "research_intel.export.prisma_flow",
    "export_prisma_flow",
)

# Accessing a lightweight symbol does not load matplotlib/scipy
assert callable(exp.format_entry_tubitak)
assert "matplotlib" not in sys.modules
assert "scipy" not in sys.modules
assert ing.CanonicalDocument is not None
assert "pdfplumber" not in sys.modules
print("LAZY_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "LAZY_OK" in proc.stdout


def test_build_parser_eager_and_wave_b_pluggable_hooks(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # CONTRACT-09: eager=True discovers all registered commands
    eager_parser = build_parser(eager=True)
    sub_actions = [a for a in eager_parser._actions if isinstance(a, argparse._SubParsersAction)]
    assert sub_actions
    top_commands = set(sub_actions[0].choices)
    expected_top = {
        "init",
        "status",
        "doctor",
        "config",
        "quickstart",
        "synthesis",
        "screen",
        "pack",
        "check",
        "audit",
    }
    assert expected_top <= top_commands

    # Verify locked Wave B extension constants
    assert cmd_audit.CHECK_EXTENSION_MODULES == (
        "research_intel.cli.ext_check_stats",
        "research_intel.cli.ext_check_living",
        "research_intel.cli.ext_check_drift",
    )
    assert cmd_audit.AUDIT_EXTENSION_MODULES == (
        "research_intel.cli.ext_audit_citation_context",
    )

    # Simulate Wave B dropping in ext_check_stats, ext_audit_citation_context, and cmd_screen
    fake_check_mod = types.ModuleType("research_intel.cli.ext_check_stats")

    def _reg_check(subparsers: Any, global_parent: argparse.ArgumentParser) -> None:
        p = subparsers.add_parser("stats-integrity", parents=[global_parent], help="Mock Wave B")
        p.set_defaults(
            handler=lambda args: emit_result(
                "ri check stats-integrity",
                ok=True,
                exit_code=ExitCode.OK,
                as_json=bool(getattr(args, "json", False)),
                data={"hook": "ext_check_stats"},
            )
        )

    fake_check_mod.register_subcommands = _reg_check  # type: ignore[attr-defined]

    fake_audit_mod = types.ModuleType("research_intel.cli.ext_audit_citation_context")

    def _reg_audit(subparsers: Any, global_parent: argparse.ArgumentParser) -> None:
        p = subparsers.add_parser(
            "prepare-citation-context", parents=[global_parent], help="Mock Wave B"
        )
        p.set_defaults(
            handler=lambda args: emit_result(
                "ri audit prepare-citation-context",
                ok=True,
                exit_code=ExitCode.OK,
                as_json=bool(getattr(args, "json", False)),
                data={"hook": "ext_audit_citation_context"},
            )
        )

    fake_audit_mod.register_subcommands = _reg_audit  # type: ignore[attr-defined]

    fake_screen_mod = types.ModuleType("research_intel.cli.cmd_screen")

    def _reg_screen(subparsers: Any) -> None:
        p = subparsers.add_parser(
            "screen", parents=[cli_app.GLOBAL_PARENT_PARSER], help="Mock Wave B screen"
        )
        p.set_defaults(
            handler=lambda args: emit_result(
                "ri screen",
                ok=True,
                exit_code=ExitCode.OK,
                as_json=bool(getattr(args, "json", False)),
                data={"hook": "cmd_screen"},
            )
        )

    fake_screen_mod.register = _reg_screen  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "research_intel.cli.ext_check_stats", fake_check_mod)
    monkeypatch.setitem(
        sys.modules, "research_intel.cli.ext_audit_citation_context", fake_audit_mod
    )
    monkeypatch.setitem(sys.modules, "research_intel.cli.cmd_screen", fake_screen_mod)
    clear_parser_cache()

    try:
        code1, res1 = _run_cli_json(capsys, ["check", "stats-integrity", "--json"])
        assert code1 == 0 and res1["data"]["hook"] == "ext_check_stats"

        code2, res2 = _run_cli_json(capsys, ["audit", "prepare-citation-context", "--json"])
        assert code2 == 0 and res2["data"]["hook"] == "ext_audit_citation_context"

        code3, res3 = _run_cli_json(capsys, ["screen", "--json"])
        assert code3 == 0 and res3["data"]["hook"] == "cmd_screen"
    finally:
        clear_parser_cache()


# ---------------------------------------------------------------------------
# 3. Human-Mode DX: Remediation, Tables & RFC 8259 Strict JSON (V21-012 / UPG-06)
# ---------------------------------------------------------------------------


def test_cli_envelope_human_remediation_tables_and_rfc8259_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Human mode prints remediation on BOTH warnings and errors + avoids raw dict repr
    rc = emit_result(
        "ri demo",
        ok=False,
        exit_code=ExitCode.GATE_BLOCKED,
        as_json=False,
        workspace_id="demo-ws",
        capability_gates={"CG1_WORKSPACE_VALID": "passed", "CG2_SOURCES_VERIFIED": "failed"},
        data={
            "counts": {"sources": 3, "claims": 1},
            "items": [{"id": "a", "score": 0.91}, {"id": "b", "score": 0.72}],
        },
        warnings=[
            CliMessage(
                code="W_DEMO",
                message="Minor advisory.",
                remediation="Run 'ri status' to double-check.",
            )
        ],
        errors=[
            CliMessage(
                code="E_DEMO",
                message="Blocking failure.",
                remediation="Run 'ri verify catalog' to fix CG2.",
            )
        ],
    )
    assert rc == int(ExitCode.GATE_BLOCKED)
    cap = capsys.readouterr()
    assert "CG1_WORKSPACE_VALID" in cap.out
    assert "-> Remediation: Run 'ri status' to double-check." in cap.out
    assert "-> Remediation: Run 'ri verify catalog' to fix CG2." in cap.err
    assert "{'sources':" not in cap.out
    assert "[{'id':" not in cap.out

    # 2. RFC 8259 strict JSON sanitizes NaN / +/-Inf to null (never invalid JSON)
    rc_json = emit_result(
        "ri stats demo",
        ok=True,
        exit_code=ExitCode.OK,
        as_json=True,
        data={"finite": 1.25, "nan_val": float("nan"), "inf_val": float("inf")},
    )
    assert rc_json == 0
    raw_out = capsys.readouterr().out
    assert "NaN" not in raw_out and "Infinity" not in raw_out
    parsed = json.loads(raw_out)
    assert parsed["data"]["finite"] == 1.25
    assert parsed["data"]["nan_val"] is None
    assert parsed["data"]["inf_val"] is None

    # 3. Table & gate helper sanity
    tbl = render_table(["Name", "Count"], [["Alpha", 12], ["Beta", 3]])
    assert "Name" in tbl and "Alpha" in tbl and "12" in tbl
    gtbl = render_gates_table({"CG1_WORKSPACE_VALID": "passed"})
    assert "PASS" in gtbl


# ---------------------------------------------------------------------------
# 4. ri init Validation, Default Rules, pack_stage & Dynamic Pack Stages (V21-010)
# ---------------------------------------------------------------------------


def test_ri_init_invalid_pack_rejection_and_all_five_packs_dynamic_stages(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Invalid pack typo fails closed with exit 2 and visible remediation
    bad_dir = tmp_path / "typo-pack-ws"
    code_bad, res_bad = _run_cli_json(
        capsys, ["init", str(bad_dir), "--pack", "tubitak-2209", "--json"]
    )
    assert code_bad == int(ExitCode.USAGE_ERROR)
    assert res_bad["ok"] is False
    assert res_bad["errors"][0]["code"] == "INIT_FAILED"
    assert res_bad["errors"][0]["remediation"]
    assert not (bad_dir / "workspace.json").exists()

    # 2. All 5 official packs: accurate default_rules, pack_stage, .gitattributes, AGENTS.md,
    #    AND dynamic `ri pack check --stage <stage>` passes argparse without hardcoded rejection!
    for pack_id, expected_rules, test_stage in ALL_FIVE_PACKS_STAGES:
        ws_dir = tmp_path / f"ws-{pack_id}"
        loc = "tr" if pack_id == "tubitak-2209a" else "en"
        code, init_res = _run_cli_json(
            capsys,
            ["init", str(ws_dir), "--pack", pack_id, "--locale", loc, "--with-templates", "--json"],
        )
        assert code == int(ExitCode.OK), init_res
        assert init_res["data"]["active_pack"]["rules_file"] == expected_rules
        assert init_res["data"]["pack_stage"] is not None
        assert init_res["data"]["pack_stage"]["pack_id"] == pack_id
        assert init_res["data"]["copied_templates"]

        # Localized default title when --title is omitted
        if loc == "tr":
            assert init_res["data"]["title"] == "Araştırma Projesi"
        else:
            assert init_res["data"]["title"] == "Research Intelligence Project"

        # Generated AGENTS.md uses `ri <cmd> --json` (never broken standalone `uv run ri`)
        agents_text = read_text_utf8(ws_dir / "AGENTS.md")
        assert "ri <cmd> --json" in agents_text
        assert "uv run ri" not in agents_text

        # Generated .gitattributes is pure LF
        ga_bytes = (ws_dir / ".gitattributes").read_bytes()
        assert b"\r" not in ga_bytes
        assert b"eol=lf" in ga_bytes

        # Dynamic --stage acceptance (not rejected by argparse with exit 2!)
        chk_code, chk_res = _run_cli_json(
            capsys,
            ["pack", "check", "--stage", test_stage, "--workspace", str(ws_dir), "--json"],
        )
        assert chk_code in (int(ExitCode.OK), int(ExitCode.GATE_BLOCKED)), chk_res
        assert chk_res["data"]["stage"] == test_stage
        assert chk_res["data"]["checks"].get("stage", {}).get("ok") is True

        # Invalid stage is cleanly rejected by runner.py (not argparse crash) with valid stages
        bad_stage_code, bad_stage_res = _run_cli_json(
            capsys,
            ["pack", "check", "--stage", "nonexistent-stage", "--workspace", str(ws_dir), "--json"],
        )
        assert bad_stage_code == int(ExitCode.GATE_BLOCKED)
        assert bad_stage_res["ok"] is False
        assert any("Unknown stage" in e["message"] for e in bad_stage_res["errors"])


# ---------------------------------------------------------------------------
# 5. Router Hardening, Missing Subcommands, --json Argparse & Explicit --workspace (V21-030)
# ---------------------------------------------------------------------------


def test_router_hoist_argparse_json_missing_subcommands_and_workspace_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. _hoist_global_flags never steals option values (AUD-050)
    assert _hoist_global_flags(["init", "--title", "--json"]) == ["init", "--title", "--json"]
    assert _hoist_global_flags(["init", "--title", "--workspace", "foo"]) == [
        "init",
        "--title",
        "--workspace",
        "foo",
    ]
    assert _hoist_global_flags(["check", "all", "--strict", "--workspace", "/ws", "--json"]) == [
        "--workspace",
        "/ws",
        "--json",
        "check",
        "all",
        "--strict",
    ]

    # 2. Group commands without subcommand emit valid CliEnvelope JSON (AUD-040)
    for argv in (["pack", "--json"], ["config", "--json"], ["synthesis", "--json"], ["--json"]):
        code, res = _run_cli_json(capsys, argv)
        assert code == int(ExitCode.USAGE_ERROR), argv
        assert res["ok"] is False
        assert res["errors"][0]["code"] == "MISSING_SUBCOMMAND"
        assert res["errors"][0]["remediation"]

    # 3. Argparse usage error with --json emits structured ARGPARSE_ERROR CliEnvelope (UPG-12)
    code_ap, res_ap = _run_cli_json(capsys, ["pack", "check", "--unknown-flag-xyz", "--json"])
    assert code_ap == int(ExitCode.USAGE_ERROR)
    assert res_ap["ok"] is False
    assert res_ap["errors"][0]["code"] == "ARGPARSE_ERROR"
    assert res_ap["errors"][0]["remediation"]

    # 4. Explicit nonexistent --workspace is NEVER silently swallowed (AUD-051)
    missing_ws = tmp_path / "does-not-exist-ws"
    draft_md = tmp_path / "draft.md"
    write_text_utf8(draft_md, "# Özet\nTest metni.\n")
    for argv in (
        ["check", "writing", str(draft_md), "--workspace", str(missing_ws), "--json"],
        ["check", "report", str(tmp_path / "fake.docx"), "--workspace", str(missing_ws), "--json"],
        ["pack", "validate", "--workspace", str(missing_ws), "--json"],
        ["check", "gates", "--workspace", str(missing_ws), "--json"],
        ["check", "all", "--workspace", str(missing_ws), "--json"],
    ):
        code_m, res_m = _run_cli_json(capsys, argv)
        assert code_m == int(ExitCode.USAGE_ERROR), (argv, res_m)
        assert res_m["errors"][0]["code"] == "WORKSPACE_NOT_FOUND"

    # 5. --locale alias works on `ri check writing` (UPG-14)
    code_w, res_w = _run_cli_json(
        capsys, ["check", "writing", str(draft_md), "--locale", "tr", "--json"]
    )
    assert code_w == int(ExitCode.OK)
    assert res_w["data"]["locale"] == "tr"

    # 6. Dotted '.' key in `ri config set` returns clean exit 2 INVALID_CONFIG_KEY (AUD-057)
    ws = Workspace.init_workspace(tmp_path / "cfg-ws", title="Config Guard Test")
    bad_dot = tmp_path / "bad_dot.json"
    write_json(bad_dot, {".": 1})
    code_dot, res_dot = _run_cli_json(
        capsys, ["config", "set", "--workspace", str(ws.root), "--input", str(bad_dot), "--json"]
    )
    assert code_dot == int(ExitCode.USAGE_ERROR)
    assert res_dot["errors"][0]["code"] == "INVALID_CONFIG_KEY"

    # 7. Corrupt workspace.json on `ri index status` returns exit 2 WORKSPACE_SCHEMA_ERROR
    ws.config_path.write_text("{corrupt json", encoding="utf-8")
    code_idx, res_idx = _run_cli_json(
        capsys, ["index", "status", "--workspace", str(ws.root), "--json"]
    )
    assert code_idx == int(ExitCode.USAGE_ERROR)
    assert res_idx["errors"][0]["code"] == "WORKSPACE_SCHEMA_ERROR"


# ---------------------------------------------------------------------------
# 6. ri doctor, ri doctor --fix & ri quickstart (V21-030 / UPG-13)
# ---------------------------------------------------------------------------


def test_ri_doctor_diagnostics_fix_and_resilience(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_val = "live-secret-token-never-print-999"
    monkeypatch.setenv("OPENALEX_API_KEY", secret_val)

    ws = Workspace.init_workspace(
        tmp_path / "doc-ws", pack_id="journal-article", locale="en", title="Doctor Fix Test"
    )

    # Break several safe-to-repair items
    (ws.tmp_dir).rmdir()
    (ws.root / ".gitignore").unlink()
    (ws.root / ".gitattributes").unlink()
    cfg = ws.load_config()
    cfg.active_pack.rules_file = "rules/nonexistent-rules.json"
    ws.save_config(cfg)
    st = ws.load_state()
    st.pack_stage = None
    ws.save_state(st)

    # 1. Pre-fix doctor detects all warnings without leaking env secret values
    code_pre, pre = _run_cli_json(capsys, ["doctor", "--workspace", str(ws.root), "--json"])
    assert code_pre == int(ExitCode.OK)
    assert secret_val not in json.dumps(pre)
    assert pre["data"]["checks"]["api_env_keys"]["OPENALEX_API_KEY"] is True
    assert pre["data"]["checks"]["license_hygiene"]["checked_count"] == 10
    assert pre["data"]["checks"]["workspace"]["gitignore_research_isolated"] is False
    assert pre["data"]["checks"]["workspace"]["research_subdirs_ok"] is False
    assert pre["data"]["checks"]["workspace"]["active_pack_rules"]["ok"] is False

    # 2. `ri doctor --fix` safely repairs all 4 issues
    code_fix, fixed = _run_cli_json(
        capsys, ["doctor", "--fix", "--workspace", str(ws.root), "--json"]
    )
    assert code_fix == int(ExitCode.OK)
    assert len(fixed["data"]["fixes_applied"]) >= 4
    assert ws.tmp_dir.is_dir()
    assert (ws.root / ".gitignore").is_file()
    assert (ws.root / ".gitattributes").is_file()
    assert ws.load_config().active_pack.rules_file == "rules/imrad-styles.json"
    assert ws.load_state().pack_stage is not None
    assert fixed["data"]["checks"]["workspace"]["gitignore_research_isolated"] is True
    assert fixed["data"]["checks"]["workspace"]["research_subdirs_ok"] is True
    assert fixed["data"]["checks"]["workspace"]["active_pack_rules"]["ok"] is True

    # 3. Human-mode `ri doctor` prints crisp tables without raw dict repr
    rc_h = cli_main(["doctor", "--workspace", str(ws.root)])
    assert rc_h == 0
    h_out = capsys.readouterr().out
    assert "External Tools:" in h_out
    assert "Workspace Checks:" in h_out
    assert "{'version':" not in h_out

    # 4. Resilience: ri doctor reports missing heavy dep cleanly instead of crashing
    real_find_spec = importlib.util.find_spec

    def _fake_find_spec(name: str, package: str | None = None):
        if name == "matplotlib":
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", _fake_find_spec)
    real_version = importlib.metadata.version

    def _fake_version(dist: str) -> str:
        if dist == "matplotlib":
            raise importlib.metadata.PackageNotFoundError(dist)
        return real_version(dist)

    monkeypatch.setattr(importlib.metadata, "version", _fake_version)
    code_miss, miss = _run_cli_json(capsys, ["doctor", "--json"])
    assert code_miss == int(ExitCode.USAGE_ERROR)
    assert miss["ok"] is False
    assert any(e["code"] == "MISSING_DEPENDENCIES" for e in miss["errors"])


def test_ri_quickstart_with_and_without_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Outside workspace with explicit pack
    monkeypatch.chdir(tmp_path)
    code1, res1 = _run_cli_json(
        capsys, ["quickstart", "--pack", "literature-review", "--locale", "en", "--json"]
    )
    assert code1 == int(ExitCode.OK)
    assert res1["data"]["pack_id"] == "literature-review"
    assert res1["data"]["workspace_detected"] is False
    assert len(res1["data"]["steps"]) >= 4

    # 2. Human mode renders guided table cleanly with proper Turkish UTF-8 diacritics
    rc_h = cli_main(["quickstart", "--pack", "tubitak-2209a", "--locale", "tr"])
    assert rc_h == 0
    h_out = capsys.readouterr().out
    assert "Guided Steps:" in h_out
    assert "tubitak-2209a" in h_out
    assert "Çalışma alanını oluştur" in h_out
    assert "Ortam sağlığını doğrula" in h_out

    # 2b. PRISMA quickstart includes ri screen & ri export prisma-flow guidance
    code_pr, res_pr = _run_cli_json(
        capsys, ["quickstart", "--pack", "literature-review", "--locale", "tr", "--json"]
    )
    assert code_pr == int(ExitCode.OK)
    pr_cmds = " ".join(s["command"] for s in res_pr["data"]["steps"])
    assert "ri screen " in pr_cmds
    assert "ri export prisma-flow" in pr_cmds
    assert "ri discover search" in pr_cmds

    # 3. Inside an initialized workspace
    ws = Workspace.init_workspace(
        tmp_path / "qs-ws", pack_id="thesis", locale="en", title="Quickstart Thesis"
    )
    code2, res2 = _run_cli_json(capsys, ["quickstart", "--workspace", str(ws.root), "--json"])
    assert code2 == int(ExitCode.OK)
    assert res2["data"]["workspace_detected"] is True
    assert res2["data"]["pack_id"] == "thesis"
    assert res2["capability_gates"]["CG1_WORKSPACE_VALID"] == "passed"

    # 4. Invalid pack rejected with exit 2 and remediation
    code3, res3 = _run_cli_json(capsys, ["quickstart", "--pack", "nonexistent-pack", "--json"])
    assert code3 == int(ExitCode.USAGE_ERROR)
    assert res3["errors"][0]["code"] == "PACK_NOT_FOUND"
    assert res3["errors"][0]["remediation"]


# ---------------------------------------------------------------------------
# 7. First-Class `ri synthesis validate|render` CLI (V21-012 / V21-030)
# ---------------------------------------------------------------------------


def test_ri_synthesis_validate_render_and_fail_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = Workspace.init_workspace(tmp_path / "synth-cli-ws", title="Synthesis CLI Test")
    src = SourceRecord(
        source_id="src-synth01",
        citekey="Yilmaz2025",
        csl=CslItem(
            id="Yilmaz2025",
            type="article-journal",
            title="Synthesis Benchmark Study",
            author=[CslAuthor(family="Yilmaz", given="Deniz")],
            issued=CslIssued(date_parts=[[2025]]),
            DOI="10.1000/synth.2025",
        ),
        identifiers=SourceIdentifiers(doi="10.1000/synth.2025"),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.99,
            retraction_status="clean",
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(ingest_method="oa_api"),
    )
    ws.save_catalog(SourceCatalog(sources=[src]))
    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-synth01",
            source_id="src-synth01",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote="Treatment improved accuracy by 15%.",
            anchor=SourceSpan(
                parser_engine="jats_xml",
                doc_sha256="a" * 64,
                anchor_status="exact_match",
            ),
            anchor_verified=True,
        ),
    )
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-synth01",
            statement="Treatment yields measurable accuracy improvements.",
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-synth01", relation="supports")],
        ),
    )

    # Render before validate -> exit 2 with remediation
    code_miss, res_miss = _run_cli_json(
        capsys, ["synthesis", "render", "--workspace", str(ws.root), "--json"]
    )
    assert code_miss == int(ExitCode.USAGE_ERROR)
    assert res_miss["errors"][0]["code"] == "SYNTHESIS_GRAPH_NOT_FOUND"
    assert res_miss["errors"][0]["remediation"]

    # Validate + render via --out
    graph_file = tmp_path / "graph.json"
    out_md = tmp_path / "matrix.md"
    write_json(
        graph_file,
        {
            "schema_version": "2.0.0",
            "themes": [
                {
                    "theme_id": "thm-1",
                    "title": "Accuracy Gains",
                    "summary": "Core effect.",
                    "claim_ids": ["clm-synth01"],
                    "evidence_ids": ["ev-synth01"],
                }
            ],
            "edges": [
                {
                    "edge_id": "edge-1",
                    "from_id": "ev-synth01",
                    "to_id": "clm-synth01",
                    "relation": "SUPPORTS",
                    "reason": "Direct L1 support.",
                    "evidence_ids": ["ev-synth01"],
                }
            ],
            "gaps": [],
        },
    )
    code_ok, res_ok = _run_cli_json(
        capsys,
        [
            "synthesis",
            "validate",
            "--workspace",
            str(ws.root),
            "--input",
            str(graph_file),
            "--out",
            str(out_md),
            "--locale",
            "en",
            "--json",
        ],
    )
    assert code_ok == int(ExitCode.OK), res_ok
    assert res_ok["provenance_event_id"] is not None
    assert out_md.is_file()
    assert "```mermaid\nflowchart LR\n" in out_md.read_text(encoding="utf-8")

    # Render saved graph to stdout in human mode
    rc_ren = cli_main(["synthesis", "render", "--workspace", str(ws.root), "--locale", "en"])
    assert rc_ren == 0
    ren_stdout = capsys.readouterr().out
    assert "```mermaid\nflowchart LR\n" in ren_stdout

    # Fail-closed on fabricated ID -> exit 4
    bad_graph = tmp_path / "bad_graph.json"
    write_json(
        bad_graph,
        {
            "schema_version": "2.0.0",
            "themes": [],
            "edges": [
                {
                    "edge_id": "edge-bad",
                    "from_id": "ev-fake999",
                    "to_id": "clm-synth01",
                    "relation": "SUPPORTS",
                    "reason": "Fabricated.",
                    "evidence_ids": ["ev-fake999"],
                }
            ],
            "gaps": [],
        },
    )
    code_fail, res_fail = _run_cli_json(
        capsys,
        [
            "synthesis",
            "validate",
            "--workspace",
            str(ws.root),
            "--input",
            str(bad_graph),
            "--json",
        ],
    )
    assert code_fail == int(ExitCode.GATE_BLOCKED)
    assert res_fail["errors"][0]["code"] == "ORPHAN_SYNTHESIS_REFERENCE"
    assert res_fail["errors"][0]["remediation"]
