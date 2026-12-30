"""Wave 9 unit & integration tests: Day-1 scaffolding, CLI UX, CI-G9 pack READMEs & dead code."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from research_intel import __version__
from research_intel.adapters import ci_g9_grammar, mcp_configs
from research_intel.audit import citation_context, claim_drift, living_watch, privacy, screening
from research_intel.batch import spec as batch_spec
from research_intel.cli.app import _COMMAND_HELP, build_parser
from research_intel.cli.app import main as cli_main
from research_intel.core import doctor, quickstart
from research_intel.core.io_utils import read_text_utf8, write_text_utf8
from research_intel.core.workspace import Workspace
from research_intel.discovery import dergipark_oai, orchestrator, semantic_scholar
from research_intel.export import bib_csl, docx_writer
from research_intel.ingest import pdf_light
from research_intel.mcp.apps_ui import render_evidence_explorer_html
from research_intel.mcp.protocol import DEPRECATED_METHODS
from research_intel.packs import tubitak_2209a
from research_intel.schemas.common import ExitCode

_FORBIDDEN_PLACEHOLDER_RE = re.compile(
    r"\b(?:TODO|TBD|XXX|Lorem ipsum|SENTETİK|synthetic_demo)\b|\?\?\?",
)


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


@pytest.mark.parametrize(
    ("locale", "pack_id", "expected_title", "readme_marker", "plan_marker", "dec_hdr", "oq_hdr"),
    [
        (
            "tr",
            "tubitak-2209a",
            "Araştırma Projesi",
            "Klasör Sözleşmesi",
            "Araştırma Planı ve Çalışma Sözleşmesi",
            "# Karar Günlüğü",
            "# Açık Sorular",
        ),
        (
            "en",
            "journal-article",
            "Research Intelligence Project",
            "Workspace Folder Contract",
            "Research Plan & Study Charter",
            "# Decisions Log",
            "# Open Questions",
        ),
    ],
)
def test_fresh_init_day1_doctor_clean_localized_root_docs_and_next_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    locale: str,
    pack_id: str,
    expected_title: str,
    readme_marker: str,
    plan_marker: str,
    dec_hdr: str,
    oq_hdr: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    sub_rel = f"study-{locale}"
    code, init_res = _run_cli_json(
        capsys,
        ["init", sub_rel, "--pack", pack_id, "--locale", locale, "--with-templates", "--json"],
    )
    assert code == int(ExitCode.OK), init_res
    assert init_res["ok"] is True
    assert init_res["data"]["title"] == expected_title

    ws_root = tmp_path / sub_rel

    # S1: Fresh init creates all .research subdirs -> 0 MISSING_WORKSPACE_DIRS warnings in doctor
    expected_research_subdirs = (
        "cache",
        "entailment",
        "screening",
        "citation_context",
        "drift",
        "parsed",
        "traces",
        "tmp",
    )
    for sub in expected_research_subdirs:
        assert (ws_root / ".research" / sub).is_dir(), f"Missing .research/{sub}"

    doc_code, doc_res = _run_cli_json(
        capsys, ["doctor", "--workspace", str(ws_root), "--json"]
    )
    assert doc_code == int(ExitCode.OK), doc_res
    assert doc_res["data"]["checks"]["workspace"]["research_subdirs_ok"] is True
    assert doc_res["data"]["checks"]["workspace"]["gitattributes_present"] is True
    assert doc_res["data"]["checks"]["workspace"]["gitignore_research_isolated"] is True
    assert not any(
        w["code"] == "MISSING_WORKSPACE_DIRS" for w in doc_res["warnings"]
    ), doc_res["warnings"]

    # S3: .gitignore ignores secrets & keys
    gi_text = read_text_utf8(ws_root / ".gitignore")
    for pattern in (".research/", ".env", ".env.*", "*.pem", "*.key", ".DS_Store", "Thumbs.db"):
        assert pattern in gi_text

    # Root README.md & RESEARCH_PLAN.md created at ws.root ONLY (never in outputs/drafts/)
    readme_path = ws_root / "README.md"
    plan_path = ws_root / "RESEARCH_PLAN.md"
    assert readme_path.is_file()
    assert plan_path.is_file()
    draft_names = {p.name for p in (ws_root / "outputs" / "drafts").glob("*.md")}
    assert "README.md" not in draft_names
    assert "RESEARCH_PLAN.md" not in draft_names

    for doc_path, marker in ((readme_path, readme_marker), (plan_path, plan_marker)):
        raw = doc_path.read_bytes()
        assert b"\r" not in raw
        assert not raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("utf-8")
        assert marker in text
        assert "uv run ri" not in text
        assert _FORBIDDEN_PLACEHOLDER_RE.search(text) is None

    # AGENTS.md, CLAUDE.md, and localized logs
    assert (ws_root / "CLAUDE.md").read_text(encoding="utf-8") == "@AGENTS.md\n"
    assert not (ws_root / ".agents" / "skills").exists()
    agents_bytes = (ws_root / "AGENTS.md").read_bytes()
    assert b"\r" not in agents_bytes
    assert len(agents_bytes) <= 16_384
    agents_text = agents_bytes.decode("utf-8")
    assert len(agents_text.splitlines()) <= 200
    assert "ri <cmd> --json" in agents_text
    assert "uv run ri" not in agents_text
    assert "ri check all --strict --json" in agents_text
    assert "ri appraisal" in agents_text
    assert "ri stats meta" in agents_text
    assert dec_hdr in read_text_utf8(ws_root / "logs" / "decisions.md")
    assert oq_hdr in read_text_utf8(ws_root / "logs" / "open-questions.md")

    # Existing README.md & RESEARCH_PLAN.md are preserved on re-init (--force)
    write_text_utf8(readme_path, "# Custom User README\n")
    write_text_utf8(plan_path, "# Custom User Plan\n")
    Workspace.init_workspace(ws_root, pack_id=pack_id, locale=locale, force=True)
    assert read_text_utf8(readme_path) == "# Custom User README\n"
    assert read_text_utf8(plan_path) == "# Custom User Plan\n"

    # P1-4: Next Steps includes --workspace <dir> when initializing a subdirectory
    next_steps = init_res["data"]["next_steps"]
    assert next_steps
    assert all(f"--workspace {sub_rel}" in step for step in next_steps), next_steps


def test_tubitak_2209a_with_templates_tybs_check_finds_scaffolded_draft(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws_dir = tmp_path / "ws-2209a-tybs"
    ws = Workspace.init_workspace(
        ws_dir,
        pack_id="tubitak-2209a",
        locale="tr",
        with_templates=True,
    )
    assert (ws.outputs_dir / "drafts" / "tybs-application.md").is_file()
    assert not (ws.outputs_dir / "tybs" / "tybs-application.md").exists()

    # Direct validator & CLI both locate outputs/drafts/tybs-application.md
    direct = tubitak_2209a.validate_workspace_tybs(ws, stage="tybs")
    assert direct["checks"].get("document_found") is True
    assert "tybs-application.md" in str(direct["checks"].get("file", ""))

    code, res = _run_cli_json(
        capsys,
        ["pack", "check", "--stage", "tybs", "--workspace", str(ws.root), "--json"],
    )
    assert code in (int(ExitCode.OK), int(ExitCode.GATE_BLOCKED))
    val_checks = res["data"]["checks"].get("validators", {})
    assert any(
        isinstance(v, dict)
        and isinstance(v.get("checks"), dict)
        and v["checks"].get("document_found") is True
        and "tybs-application.md" in str(v["checks"].get("file", ""))
        for v in val_checks.values()
    ), val_checks
    assert not any("bulunamadı" in e["message"] for e in res["errors"])


def test_quickstart_en_defaults_to_journal_article_and_specializes_all_5_packs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    # Outside workspace: --locale en defaults to journal-article (no LOCALE_MISMATCH)
    code_en, res_en = _run_cli_json(capsys, ["quickstart", "--locale", "en", "--json"])
    assert code_en == int(ExitCode.OK)
    assert res_en["data"]["pack_id"] == "journal-article"
    assert res_en["data"]["locale"] == "en"
    assert not any(w["code"] == "LOCALE_MISMATCH" for w in res_en["warnings"])
    en_init_cmd = res_en["data"]["steps"][0]["command"]
    assert "--pack journal-article --locale en" in en_init_cmd

    # Outside workspace: --locale tr defaults to tubitak-2209a
    code_tr, res_tr = _run_cli_json(capsys, ["quickstart", "--locale", "tr", "--json"])
    assert code_tr == int(ExitCode.OK)
    assert res_tr["data"]["pack_id"] == "tubitak-2209a"

    # Specialized commands per pack
    expectations = {
        "tubitak-2209a": (
            "tr",
            ["ri tr-discover", "ri pack check --stage tybs", "ri check all --strict"],
        ),
        "literature-review": (
            "en",
            [
                "ri screen prepare",
                "ri appraisal",
                "ri stats meta",
                "ri export prisma-flow",
                "ri check all",
            ],
        ),
        "journal-article": ("en", ["ri config set", "ri stats meta", "ri check all"]),
        "thesis": ("en", ["ri config set", "ri synthesis validate", "ri check all"]),
        "grant-proposal": ("en", ["ri config set", "ri check all"]),
    }
    for pack_id, (loc, expected_tokens) in expectations.items():
        rep = quickstart.run_quickstart(pack=pack_id, locale=loc)
        assert rep.ok is True
        joined = "\n".join(s["command"] for s in rep.steps)
        for token in expected_tokens:
            assert token in joined, f"Pack {pack_id} quickstart missing {token!r}:\n{joined}"


def test_status_human_output_shows_next_step_and_preserves_json_schema(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-status", pack_id="journal-article", locale="en")

    rc_h = cli_main(["status", "--workspace", str(ws.root)])
    assert rc_h == int(ExitCode.OK)
    human_out = capsys.readouterr().out
    assert "Next Step:" in human_out
    assert "ri discover search" in human_out

    rc_j, res_j = _run_cli_json(capsys, ["status", "--workspace", str(ws.root), "--json"])
    assert rc_j == int(ExitCode.OK)
    assert set(res_j["data"].keys()) == {
        "workspace_root",
        "title",
        "project_type",
        "active_pack",
        "skill_distribution_mode",
        "pack_stage",
        "counters",
        "live_counts",
        "next_actions",
    }
    assert isinstance(res_j["data"]["next_actions"], list)


def test_doctor_gitignore_parser_gitattributes_warning_and_global_install_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "empty-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    ws = Workspace.init_workspace(tmp_path / "ws-gi", pack_id="journal-article", locale="en")

    # 1. Commented '# .research/' must be REJECTED
    write_text_utf8(ws.root / ".gitignore", "# .research/\n.venv/\n")
    rep_comment = doctor.run_doctor(workspace=ws.root, fix=False)
    assert rep_comment.checks["workspace"]["gitignore_research_isolated"] is False
    assert any(w["code"] == "MISSING_RESEARCH_GITIGNORE" for w in rep_comment.warnings)

    # 2. Negated '!.research/' must be REJECTED
    write_text_utf8(ws.root / ".gitignore", "!.research/\n")
    rep_neg = doctor.run_doctor(workspace=ws.root, fix=False)
    assert rep_neg.checks["workspace"]["gitignore_research_isolated"] is False

    # 3. Bare '.research' (no trailing slash) must be ACCEPTED
    write_text_utf8(ws.root / ".gitignore", "# comment\n.research\n")
    rep_bare = doctor.run_doctor(workspace=ws.root, fix=False)
    assert rep_bare.checks["workspace"]["gitignore_research_isolated"] is True

    # 4. Missing .gitattributes emits MISSING_GITATTRIBUTES warning & appears in human output
    (ws.root / ".gitattributes").unlink()
    rep_ga = doctor.run_doctor(workspace=ws.root, fix=False)
    assert rep_ga.checks["workspace"]["gitattributes_present"] is False
    assert any(w["code"] == "MISSING_GITATTRIBUTES" for w in rep_ga.warnings)
    human = doctor.format_doctor_human(rep_ga)
    assert ".gitattributes" in human

    # 5. Absent global skills/roles emits advisory hint pointing to ri install-skills
    hint = rep_ga.checks["skills_and_packs"]["global_install_hint"]
    assert hint and "ri install-skills --global --include-roles" in hint
    assert any(w["code"] == "GLOBAL_SKILLS_OR_ROLES_NOT_INSTALLED" for w in rep_ga.warnings)
    assert "ri install-skills --global --include-roles" in human


def test_cli_help_parity_runtime_strings_evidence_explorer_version_and_ci_g9_pack_readmes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. `ri export --help` includes prisma-flow and `ri export --json` lists all 9 subcommands
    eager = build_parser(eager=True)
    with pytest.raises(SystemExit) as exc_info:
        eager.parse_args(["export", "--help"])
    assert exc_info.value.code == 0
    export_help = capsys.readouterr().out
    assert "prisma-flow" in export_help

    rc_exp, res_exp = _run_cli_json(capsys, ["export", "--json"])
    assert rc_exp == int(ExitCode.USAGE_ERROR)
    assert res_exp["errors"][0]["code"] == "MISSING_SUBCOMMAND"
    assert "prisma-flow" in (res_exp["errors"][0]["remediation"] or "")

    # 2. Lazy/eager help parity & Layer 0 wording
    assert "v2.0" not in _COMMAND_HELP["init"]
    assert "prisma" in _COMMAND_HELP["export"].lower()
    assert "prov-o" in _COMMAND_HELP["export"].lower()
    assert "Layer 0" in DEPRECATED_METHODS["sampling/createMessage"]
    assert "Layer 1" not in DEPRECATED_METHODS["sampling/createMessage"]

    for cmd_path in (["audit", "--help"], ["batch", "--help"], ["batch", "run", "--help"]):
        with pytest.raises(SystemExit) as exc_h:
            eager.parse_args(cmd_path)
        assert exc_h.value.code == 0
        out = capsys.readouterr().out
        assert "Layer 1" not in out

    # 3. claim_drift remediation references 'ri claim add' (never 'ri knowledge')
    ws = Workspace.init_workspace(tmp_path / "ws-drift", pack_id="journal-article", locale="en")
    draft = ws.outputs_dir / "drafts" / "sample.md"
    write_text_utf8(
        draft,
        "# Results\n\n<!-- clm:clm-missing01 --> The sample size was 100.\n",
    )
    drift_res = claim_drift.run_claim_drift(ws, docs=[draft], record_provenance=False)
    unknown_findings = [
        f for f in drift_res["findings"] if f["code"] == claim_drift.CLAIM_ANCHOR_UNKNOWN
    ]
    assert unknown_findings
    assert "ri claim add" in unknown_findings[0]["remediation"]
    assert "ri knowledge" not in unknown_findings[0]["remediation"]

    # 4. Evidence Explorer renders live __version__ (not hardcoded 2.0.0)
    rendered = render_evidence_explorer_html(ws.root)
    assert f'version: "{__version__}"' in rendered
    assert "__RI_ENGINE_VERSION__" not in rendered
    assert 'version: "2.0.0"' not in rendered

    # 5. CI-G9 scans packs/README.md and packs/*/README.md
    mini_repo = tmp_path / "mini-repo"
    write_text_utf8(
        mini_repo / "packs" / "README.md",
        "# Packs\n\n```bash\nri status --nonexistent-pack-readme-flag\n```\n",
    )
    write_text_utf8(
        mini_repo / "packs" / "demo-pack" / "README.md",
        "# Demo Pack\n\n```bash\nri export --bogus-demo-flag\n```\n",
    )
    collected = ci_g9_grammar._collect_ci_g9_files(mini_repo)
    rel_collected = {p.relative_to(mini_repo).as_posix() for p in collected}
    assert "packs/README.md" in rel_collected
    assert "packs/demo-pack/README.md" in rel_collected
    g9 = ci_g9_grammar.check_ci_g9_cli_and_doc_grammar_drift(mini_repo, parser=eager)
    assert g9.passed is False
    assert any("packs/README.md" in v for v in g9.violations)
    assert any("packs/demo-pack/README.md" in v for v in g9.violations)


def test_dead_private_symbols_removed_and_provenance_tool_names_honest(tmp_path: Path) -> None:
    removed_symbols = [
        (orchestrator, "_merge_provider_records"),
        (semantic_scholar, "_batch_cache_key"),
        (screening, "_effective_lifecycle_decision"),
        (pdf_light, "_extract_page_filled_paths"),
        (pdf_light, "_locate_page_for_offset"),
        (pdf_light, "_TR_COMPOUND_PREFIXES"),
        (claim_drift, "_blank_code"),
        (claim_drift, "_RAW_WORD_RE"),
        (claim_drift, "_ASSOCIATIONAL_EN_RE"),
        (claim_drift, "_ASSOCIATIONAL_TR_RE"),
        (living_watch, "_first_author_key"),
        (mcp_configs, "_ALLOWED_LAUNCHERS"),
        (citation_context, "_PAREN_CITE_RE"),
        (privacy, "_CACHE_SECRET_CODES"),
        (batch_spec, "_SAFE_ID_RE"),
        (bib_csl, "_VERBATIM_BIB_FIELDS"),
        (docx_writer, "_INLINE_RE"),
        (tubitak_2209a, "_REFERENCE_STYLES"),
    ]
    for module, attr in removed_symbols:
        assert not hasattr(module, attr), f"Dead symbol {module.__name__}.{attr} still exists!"

    # Verify dergipark_oai.import_dergipark_export records honest Python tool_name
    ws = Workspace.init_workspace(tmp_path / "ws-prov", pack_id="journal-article", locale="en")
    ris_file = tmp_path / "sample.ris"
    write_text_utf8(
        ris_file,
        "TY  - JOUR\nTI  - Test Turkish Study\nAU  - Yilmaz, Ali\nPY  - 2025\nER  - \n",
    )
    dergipark_oai.import_dergipark_export(input_path=ris_file, ws=ws, save=False)
    prov_lines = read_text_utf8(ws.provenance_path).strip().splitlines()
    assert prov_lines
    last_ev = json.loads(prov_lines[-1])
    assert last_ev["tool_name"] == "research_intel.discovery.dergipark_oai:import_dergipark_export"
