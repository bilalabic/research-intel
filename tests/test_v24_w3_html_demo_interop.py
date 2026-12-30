"""Wave 3A regression & E2E tests: HTML Evidence Dossier, 60s Offline Demo,
RIS Export, RAISE-2025 CLI format, Obsidian 2026 Canvas+Bases, and Quarto Bundle.

100% offline: zero network requests, zero API keys.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest
import yaml

from research_intel.cli import cmd_demo, cmd_export
from research_intel.cli.app import GLOBAL_PARENT_PARSER
from research_intel.cli.app import main as cli_main
from research_intel.cli.demo_workspace import (
    create_demo_workspace,
    format_demo_human_summary,
)
from research_intel.core.io_utils import read_text_utf8, write_json, write_text_utf8
from research_intel.core.security import PathEscapeError
from research_intel.core.workspace import Workspace
from research_intel.discovery.orchestrator import _parse_ris
from research_intel.export.html_dossier import (
    STRICT_CSP_POLICY,
    export_html_dossier,
    render_html_dossier,
)
from research_intel.interop.obsidian import export_obsidian_vault
from research_intel.interop.quarto import export_quarto_bundle
from research_intel.knowledge.store import add_claim, add_evidence, load_claims, load_evidence
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceCatalog,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.claims import (
    ClaimEntailment,
    ClaimRecord,
    EntailmentStatus,
    EvidenceLink,
)
from research_intel.schemas.common import (
    CliEnvelope,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan

_SCRIPT_DATA_RE = re.compile(
    r'<script\s+id="ri-dossier-data"\s+type="application/json">(.*?)</script>',
    re.DOTALL,
)
_SHA_DUMMY = "a" * 64


def _run_cli_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


# ---------------------------------------------------------------------------
# 1. 60-Second Offline Demo Workspace (core/demo_workspace.py + cli/cmd_demo.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pack", "locale"),
    [
        ("literature-review", "tr"),
        ("journal-article", "en"),
        ("tubitak-2209a", "tr"),
    ],
)
def test_demo_workspace_offline_fast_complete_and_adr009_labeled(
    tmp_path: Path,
    pack: Any,
    locale: Any,
) -> None:
    import scipy.stats  # noqa: F401  # exclude one-time C-extension import from runtime budget

    target = tmp_path / f"demo-{pack}-{locale}"
    t0 = time.process_time()
    res = create_demo_workspace(target, pack=pack, locale=locale)
    elapsed = time.process_time() - t0

    assert elapsed < 15.0, f"Offline demo exceeded 15s CPU budget ({elapsed:.2f}s)"
    assert res["pack"] == pack
    assert res["locale"] == locale
    assert res["data_origin"] == "synthetic_demo"
    assert "SENTETİK" in res["synthetic_disclaimer"]

    ws = Workspace.open(target)
    cfg = ws.load_config()
    assert cfg.active_pack.pack_id == pack
    assert cfg.locale == locale
    assert "synthetic_demo" in cfg.title.lower()

    # 6 sources: 1 RETRACTED_BLOCKED + 1 L2_ABSTRACT_ONLY + 4 L1_FULLTEXT_SPAN
    cat = ws.load_catalog()
    assert len(cat.sources) == 6
    tiers = [s.evidence_tier for s in cat.sources]
    assert tiers.count(EvidenceTier.RETRACTED_BLOCKED) == 1
    assert tiers.count(EvidenceTier.L2_ABSTRACT_ONLY) == 1
    assert tiers.count(EvidenceTier.L1_FULLTEXT_SPAN) == 4

    # 4 evidence units (all synthetic_demo) + 3 claims
    evs = load_evidence(ws)
    clms = load_claims(ws)
    assert len(evs) == 4
    assert all(ev.data_origin == "synthetic_demo" for ev in evs)
    assert len(clms) == 3

    # Caught findings verified
    caught = res["caught_findings"]
    assert caught["retracted_source_quarantined"]["tier"] == "RETRACTED_BLOCKED"
    assert caught["abstract_only_flagged"]["tier"] == "L2_ABSTRACT_ONLY"
    assert caught["screening_conflict_resolved"]["conflict_source_id"] == "src-demo-0004"
    assert caught["screening_conflict_resolved"]["conflict_resolution"] == "include"
    assert caught["synthesis_contradiction"]["relation"] == "CONTRADICTS"
    assert caught["rob2_overall_distribution"]["low"] == 2
    assert caught["rob2_overall_distribution"]["some_concerns"] == 1
    assert caught["rob2_overall_distribution"]["high"] == 1
    assert caught["statcheck_inconsistency_caught"]["ok"] is False
    assert caught["statcheck_inconsistency_caught"]["errors_count"] >= 1
    assert any(
        f["code"] == "STATCHECK_DECISION_ERROR"
        for f in caught["statcheck_inconsistency_caught"]["findings"]
    )
    assert caught["provenance_chain"]["ok"] is True
    assert caught["provenance_chain"]["head_sha256"]

    # Auto-generated PRISMA SVG + HTML Evidence Dossier exist and are valid
    svg_path = Path(res["artifacts"]["prisma_flow_svg"])
    html_path = Path(res["artifacts"]["evidence_dossier_html"])
    assert svg_path == (ws.outputs_dir / "prisma-flow.svg").resolve()
    assert html_path == (ws.outputs_dir / "evidence-dossier.html").resolve()
    assert svg_path.is_file()
    assert html_path.is_file()
    ET.fromstring(read_text_utf8(svg_path).encode("utf-8"))

    # Clean human summary renders findings & paths
    human = format_demo_human_summary(res)
    assert "Vance2022RetractedDemo" in human
    assert "STATCHECK_DECISION_ERROR" in human
    assert str(html_path) in human
    assert str(svg_path) in human


def test_cmd_demo_register_pure_argparse_and_cli_handler(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = argparse.ArgumentParser(prog="ri", parents=[GLOBAL_PARENT_PARSER])
    sub = parser.add_subparsers(dest="command")
    cmd_demo.register(sub)

    target = tmp_path / "cli-demo-ws"
    ns = parser.parse_args(
        ["demo", str(target), "--pack", "literature-review", "--locale", "en", "--json"]
    )
    rc = ns.handler(ns)
    assert rc == int(ExitCode.OK)
    out = json.loads(capsys.readouterr().out)
    CliEnvelope.model_validate(out)
    assert out["ok"] is True
    assert out["data"]["counts"]["sources_total"] == 6
    assert Path(out["data"]["artifacts"]["evidence_dossier_html"]).is_file()

    # Live top-level `ri demo` dispatch through cli.app.main
    live_dir = tmp_path / "live-cli-demo"
    rc_live, live_payload = _run_cli_json(
        capsys,
        ["demo", str(live_dir), "--pack", "journal-article", "--locale", "tr", "--json"],
    )
    assert rc_live == int(ExitCode.OK)
    assert live_payload["ok"] is True
    assert live_payload["data"]["pack"] == "journal-article"

    # Re-running without --force fails cleanly with USAGE_ERROR
    ns_dup = parser.parse_args(["demo", str(target), "--json"])
    rc_dup = ns_dup.handler(ns_dup)
    assert rc_dup == int(ExitCode.USAGE_ERROR)
    out_dup = json.loads(capsys.readouterr().out)
    assert out_dup["ok"] is False
    assert out_dup["errors"][0]["code"] == "DEMO_INIT_ERROR"

    # Re-running with --force succeeds in human mode too
    ns_force = parser.parse_args(["demo", str(target), "--locale", "tr", "--force"])
    rc_force = ns_force.handler(ns_force)
    assert rc_force == int(ExitCode.OK)
    human_out = capsys.readouterr().out
    assert "SENTETİK" in human_out
    assert "evidence-dossier.html" in human_out


# ---------------------------------------------------------------------------
# 2. Single-File Offline Interactive HTML5 Evidence Dossier (XSS/CSP/Sections)
# ---------------------------------------------------------------------------


def test_html_dossier_offline_csp_all_7_sections_and_traceability(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    demo_dir = tmp_path / "dossier-ws"
    demo_res = create_demo_workspace(demo_dir, pack="literature-review", locale="en")
    ws = Workspace.open(demo_dir)
    meta_file = Path(demo_res["artifacts"]["demo_meta_input_json"])
    out_html = tmp_path / "custom-dossier.html"

    rc, payload = _run_cli_json(
        capsys,
        [
            "export",
            "report-html",
            "--workspace",
            str(ws.root),
            "--out",
            str(out_html),
            "--meta-input",
            str(meta_file),
            "--locale",
            "en",
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK)
    assert payload["ok"] is True
    assert payload["provenance_event_id"] is not None
    data = payload["data"]
    assert Path(data["output_path"]) == out_html.resolve()
    assert set(data["sections"]) >= {
        "capability_gates_kpi",
        "prisma_2020_svg",
        "synthesis_graph",
        "appraisal_grade",
        "meta_analysis",
        "cross_traceability_drawer",
        "provenance_sha256_chain",
    }

    html_text = read_text_utf8(out_html)
    # Strict CSP, zero external CDN/scripts/fonts, print & light/dark CSS
    assert f'content="{STRICT_CSP_POLICY}"' in html_text
    assert "@media print" in html_text
    assert "prefers-color-scheme: dark" in html_text
    assert 'data-theme' in html_text
    assert "http://cdn" not in html_text.lower()
    assert "https://cdn" not in html_text.lower()
    assert "fonts.googleapis.com" not in html_text.lower()
    assert "<script src=" not in html_text.lower()
    assert '<link rel="stylesheet"' not in html_text.lower()
    # Zero innerHTML in vanilla JS (DOM XSS prevention)
    assert "innerHTML" not in html_text

    # Verify all 7 sections present
    assert "CG1_WORKSPACE_VALID" in html_text
    assert "PRISMA 2020" in html_text
    assert 'id="synthesis-svg"' in html_text
    assert "CONTRADICTS" in html_text
    assert "Retraction SPOF" in html_text
    assert "GRADE" in html_text
    assert "Prediction Interval" in html_text
    assert 'class="forest-svg"' in html_text
    assert 'id="trace-drawer"' in html_text
    assert "SHA-256 CHAIN VERIFIED" in html_text

    # Embedded JSON parses cleanly and contains Claim -> Evidence -> Source cross-traceability
    m = _SCRIPT_DATA_RE.search(html_text)
    assert m is not None
    embedded = json.loads(m.group(1))
    assert len(embedded["sources"]) == 6
    assert len(embedded["evidence"]) == 4
    assert len(embedded["claims"]) == 3
    ev1 = next(e for e in embedded["evidence"] if e["evidence_id"] == "ev-demo-0001")
    assert ev1["page_no"] == 4
    assert ev1["charspan"] == [120, 268]
    src1 = next(s for s in embedded["sources"] if s["source_id"] == "src-demo-0001")
    assert src1["citekey"] == "Kaya2025Demo"
    assert src1["doi"] == "10.5555/demo.ri.2025.001"
    assert src1["evidence_tier"] == "L1_FULLTEXT_SPAN"
    assert embedded["synthesis_graph"]["available"] is True
    assert len(embedded["synthesis_graph"]["spof_source_ids"]) >= 1


def test_html_dossier_xss_and_secret_redaction_and_inspect_sr_forward_compat(
    tmp_path: Path,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "xss-ws", locale="tr", title="XSS & Secret Test")
    evil_xss = '</script><img src=x onerror="alert(1)">'
    leaked_secret = "sk-proj-supersecretkey998877665544332211"
    leaked_bearer = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload123.sig456"

    src = SourceRecord(
        source_id="src-xss-0001",
        citekey="Evil2025",
        csl=CslItem(
            id="Evil2025",
            type="article-journal",
            title=f"Adversarial Paper {evil_xss} key={leaked_secret}",
            author=[CslAuthor(family="Test", given="Ada")],
            issued=CslIssued(date_parts=[[2025]]),
            DOI="10.1000/xss.2025",
        ),
        identifiers=SourceIdentifiers(doi="10.1000/xss.2025"),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="full_text_parsed",
        verification=SourceVerification(status=VerificationStatus.VERIFIED),
    )
    ws.save_catalog(SourceCatalog(sources=[src]))
    ev = EvidenceUnit(
        evidence_id="ev-xss-0001",
        source_id="src-xss-0001",
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="quote",
        verbatim_quote=f"Quote with {evil_xss} and {leaked_bearer}",
        anchor=SourceSpan(
            parser_engine="pypdfium2",
            doc_sha256=_SHA_DUMMY,
            page_no=2,
            char_start=10,
            char_end=65,
            anchor_status="exact_match",
        ),
        anchor_verified=True,
    )
    add_evidence(ws, ev)
    clm = ClaimRecord(
        claim_id="clm-xss-0001",
        statement=f"Claim referencing {evil_xss} safely.",
        modality="descriptive",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        evidence_links=[
            EvidenceLink(
                evidence_id="ev-xss-0001",
                relation="supports",
                evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            )
        ],
        entailment=ClaimEntailment(status=EntailmentStatus.SUPPORTED),
    )
    add_claim(ws, clm)

    # Also test forward-compatible INSPECT-SR record in sources/appraisal.jsonl
    inspect_sr_row = {
        "schema_version": "2.0.0",
        "appraisal_id": "apr-inspect-20260101-abcd",
        "source_id": "src-xss-0001",
        "study_label": "Evil2025",
        "tool": "inspect_sr",
        "outcome": "Trustworthiness",
        "domains": [
            {
                "domain_id": "D1",
                "domain_name": "Post-publication notices",
                "judgment": "low_concerns",
            },
            {"domain_id": "D2", "domain_name": "Study governance", "judgment": "some_concerns"},
            {"domain_id": "D3", "domain_name": "Text and figures", "judgment": "low_concerns"},
            {"domain_id": "D4", "domain_name": "Study results", "judgment": "low_concerns"},
        ],
        "overall_judgment": "some_concerns",
        "assessor_id": "qa-reviewer",
        "assessor_kind": "human",
    }
    write_text_utf8(ws.sources_dir / "appraisal.jsonl", json.dumps(inspect_sr_row) + "\n")

    html_doc, meta = render_html_dossier(ws, locale="auto")
    assert meta["locale"] == "tr"
    assert "appraisal_grade" in meta["sections"]
    assert "inspect_sr" in html_doc

    # Zero raw XSS breakout or secret leak anywhere in HTML
    assert evil_xss not in html_doc
    assert '<img src=x onerror="alert(1)">' not in html_doc
    assert leaked_secret not in html_doc
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in html_doc
    assert "[REDACTED]" in html_doc

    # Embedded script JSON must still parse cleanly without premature </script> breakout
    m = _SCRIPT_DATA_RE.search(html_doc)
    assert m is not None
    raw_script_body = m.group(1)
    assert "</script>" not in raw_script_body.lower()
    parsed = json.loads(raw_script_body)
    assert "[REDACTED]" in parsed["sources"][0]["title"]
    assert "[REDACTED]" in parsed["evidence"][0]["verbatim_quote"]


def test_export_html_dossier_invalid_meta_input_fails_cleanly(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "bad-meta-ws", locale="en", title="Bad Meta")
    bad_meta = tmp_path / "bad_meta.json"
    write_json(bad_meta, {"not_studies": 123})
    with pytest.raises(ValueError, match="studies"):
        export_html_dossier(ws, meta_input=bad_meta)


# ---------------------------------------------------------------------------
# 3. `ri export ris` & `ri export ai-disclosure --format raise-2025`
# ---------------------------------------------------------------------------


def test_cli_export_ris_and_ai_disclosure_raise_2025_choice(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    demo_dir = tmp_path / "ris-ws"
    create_demo_workspace(demo_dir, pack="literature-review", locale="en")
    ws = Workspace.open(demo_dir)
    ris_out = tmp_path / "exported.ris"

    # Default excludes RETRACTED_BLOCKED (5 of 6 exported)
    rc, payload = _run_cli_json(
        capsys,
        ["export", "ris", "--workspace", str(ws.root), "--out", str(ris_out), "--json"],
    )
    assert rc == int(ExitCode.OK)
    assert payload["ok"] is True
    assert payload["data"]["entries_count"] == 5
    assert payload["data"]["include_blocked"] is False
    assert payload["provenance_event_id"] is not None
    ris_text = read_text_utf8(ris_out)
    assert "Vance2022RetractedDemo" not in ris_text
    assert "Kaya2025Demo" in ris_text
    parsed = _parse_ris(ris_text)
    assert len(parsed) == 5

    # --include-blocked includes retracted source and emits warning
    ris_all = tmp_path / "exported_all.ris"
    rc2, payload2 = _run_cli_json(
        capsys,
        [
            "export",
            "ris",
            "--workspace",
            str(ws.root),
            "--out",
            str(ris_all),
            "--include-blocked",
            "--json",
        ],
    )
    assert rc2 == int(ExitCode.OK)
    assert payload2["data"]["entries_count"] == 6
    assert any(w["code"] == "BLOCKED_SOURCES_INCLUDED" for w in payload2["warnings"])
    assert "Vance2022RetractedDemo" in read_text_utf8(ris_all)

    # Parser accepts --format raise-2025 on `ri export ai-disclosure` and executes end-to-end
    p = argparse.ArgumentParser(prog="ri", parents=[GLOBAL_PARENT_PARSER])
    sp = p.add_subparsers(dest="command")
    cmd_export.register(sp)
    ns = p.parse_args(["export", "ai-disclosure", "--format", "raise-2025"])
    assert ns.format == "raise-2025"

    rc_raise, raise_payload = _run_cli_json(
        capsys,
        [
            "export",
            "ai-disclosure",
            "--workspace",
            str(ws.root),
            "--format",
            "raise-2025",
            "--json",
        ],
    )
    assert rc_raise == int(ExitCode.OK)
    assert raise_payload["ok"] is True
    assert raise_payload["data"]["format"] == "raise-2025"
    assert "RAISE" in raise_payload["data"]["content"]


# ---------------------------------------------------------------------------
# 4. Obsidian 2026 Cockpit (Synthesis-Graph.canvas + Dashboard.base)
# ---------------------------------------------------------------------------


def test_obsidian_2026_cockpit_canvas_and_base_yaml(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    demo_dir = tmp_path / "obs-demo-ws"
    create_demo_workspace(demo_dir, pack="literature-review", locale="tr")
    ws = Workspace.open(demo_dir)
    vault_dir = tmp_path / "vault-2026"

    rc, payload = _run_cli_json(
        capsys,
        [
            "interop",
            "obsidian-export",
            "--workspace",
            str(ws.root),
            "--out",
            str(vault_dir),
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK)
    assert payload["ok"] is True
    data = payload["data"]

    canvas_file = vault_dir / "Synthesis-Graph.canvas"
    base_file = vault_dir / "Dashboard.base"
    assert canvas_file.is_file()
    assert base_file.is_file()
    assert Path(data["canvas_path"]) == canvas_file.resolve()
    assert Path(data["base_path"]) == base_file.resolve()

    # Pure UTF-8 LF (no BOM, no CR)
    for fpath in (canvas_file, base_file):
        raw_bytes = fpath.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        assert b"\r" not in raw_bytes

    # JSON Canvas 1.0 schema verification
    canvas = json.loads(read_text_utf8(canvas_file))
    assert isinstance(canvas["nodes"], list)
    assert isinstance(canvas["edges"], list)
    assert len(canvas["nodes"]) >= 7  # 4 evidence + 3 claims + 1 gap
    node_ids = {n["id"] for n in canvas["nodes"]}
    for edge in canvas["edges"]:
        assert edge["fromNode"] in node_ids
        assert edge["toNode"] in node_ids
        assert edge["toEnd"] == "arrow"
        assert edge["color"].startswith("#")

    rel_colors = {e["label"].split(" ")[0]: e["color"] for e in canvas["edges"]}
    assert rel_colors["SUPPORTS"] == "#009E73"
    assert rel_colors["CONTRADICTS"] == "#D55E00"
    assert rel_colors["QUALIFIES"] == "#E69F00"

    # File nodes resolve to actual exported vault Markdown notes
    for node in canvas["nodes"]:
        if node["type"] == "file":
            assert (vault_dir / node["file"]).is_file(), f"Missing canvas target: {node['file']}"

    # Obsidian 1.9+ YAML Bases verification
    base_doc = yaml.safe_load(read_text_utf8(base_file))
    assert isinstance(base_doc, dict)
    assert "properties" in base_doc
    assert "evidence_tier" in base_doc["properties"]
    assert "entailment_status" in base_doc["properties"]
    views = base_doc["views"]
    assert isinstance(views, list) and len(views) >= 3
    view_names = [v["name"] for v in views]
    assert any("Tier" in name for name in view_names)
    assert any("Denetim Bekleyen" in name for name in view_names)

    # Index.md links both cockpit files
    index_md = read_text_utf8(vault_dir / "Index.md")
    assert "[[Synthesis-Graph.canvas]]" in index_md
    assert "[[Dashboard.base]]" in index_md

    # Empty workspace still emits valid empty canvas + valid Dashboard.base
    empty_ws = Workspace.init_workspace(tmp_path / "empty-obs", locale="en", title="Empty Vault")
    empty_vault = tmp_path / "empty-vault-out"
    empty_res = export_obsidian_vault(empty_ws, empty_vault)
    assert empty_res.canvas_path is not None and empty_res.base_path is not None
    empty_canvas = json.loads(read_text_utf8(empty_vault / "Synthesis-Graph.canvas"))
    assert empty_canvas == {"nodes": [], "edges": []}
    empty_base = yaml.safe_load(read_text_utf8(empty_vault / "Dashboard.base"))
    assert any("Claims Pending Audit" in v["name"] for v in empty_base["views"])


# ---------------------------------------------------------------------------
# 5. Quarto Manuscript Bundle (interop/quarto.py + ri interop quarto-bundle)
# ---------------------------------------------------------------------------


def test_quarto_manuscript_bundle_cli_and_security(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    demo_dir = tmp_path / "quarto-demo-ws"
    create_demo_workspace(demo_dir, pack="journal-article", locale="en")
    ws = Workspace.open(demo_dir)
    bundle_dir = tmp_path / "quarto-out"

    rc, payload = _run_cli_json(
        capsys,
        [
            "interop",
            "quarto-bundle",
            "--workspace",
            str(ws.root),
            "--out",
            str(bundle_dir),
            "--title",
            "Clinical AI Evidence Manuscript",
            "--json",
        ],
    )
    assert rc == int(ExitCode.OK)
    assert payload["ok"] is True
    assert payload["provenance_event_id"] is not None
    data = payload["data"]

    yml_path = bundle_dir / "_quarto.yml"
    qmd_path = bundle_dir / "index.qmd"
    bib_path = bundle_dir / "references.csl.json"
    fig_dir = bundle_dir / "figures"
    assert yml_path.is_file()
    assert qmd_path.is_file()
    assert bib_path.is_file()
    assert fig_dir.is_dir()
    assert (fig_dir / "prisma-flow.svg").is_file()
    assert "prisma-flow.svg" in data["figures_copied"]

    # _quarto.yml structure
    qyml = yaml.safe_load(read_text_utf8(yml_path))
    assert qyml["project"]["type"] == "manuscript"
    assert qyml["manuscript"]["article"] == "index.qmd"
    assert qyml["bibliography"] == "references.csl.json"
    assert qyml["title"] == "Clinical AI Evidence Manuscript"

    # references.csl.json excludes retracted source by default
    csl_items = json.loads(read_text_utf8(bib_path))
    assert len(csl_items) == 5
    assert data["excluded_blocked_count"] == 1
    assert all(item["id"] != "Vance2022RetractedDemo" for item in csl_items)

    # index.qmd embeds citations, contradictions, appraisal table, PRISMA figure, provenance
    qmd_text = read_text_utf8(qmd_path)
    assert "Clinical AI Evidence Manuscript" in qmd_text
    assert "@Kaya2025Demo" in qmd_text
    assert "Vance2022RetractedDemo" not in qmd_text
    assert "CONTRADICTS" in qmd_text
    assert "figures/prisma-flow.svg" in qmd_text
    assert "::: {#refs}" in qmd_text
    assert "Provenance SHA-256 Chain" in qmd_text

    # Symlink target rejected fail-closed
    outside = tmp_path / "outside-quarto"
    outside.mkdir()
    sym_target = tmp_path / "symlink-quarto"
    try:
        os.symlink(outside, sym_target, target_is_directory=True)
        symlink_ok = True
    except (OSError, NotImplementedError):
        symlink_ok = False
    if symlink_ok:
        with pytest.raises(PathEscapeError):
            export_quarto_bundle(ws, sym_target)


# ---------------------------------------------------------------------------
# 6. Round-2 Security Regressions (HTML Dossier, Demo Non-Empty, Quarto Symlinks)
# ---------------------------------------------------------------------------


def test_html_dossier_rejects_traversal_unsafe_names_and_symlinks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = Workspace.init_workspace(tmp_path / "sec-dossier-ws", locale="en", title="Sec Dossier")
    escaped_probe = tmp_path / "escaped.html"

    # Lexical traversal, null-byte, UNC, drive-relative, ADS, reserved names & trailing dot/space
    bad_paths: list[Path | str] = [
        ws.outputs_dir / ".." / ".." / "escaped.html",
        "../escaped.html",
        "outputs\\..\\escaped.html",
        "dossier\x00.html",
        "//server/share/dossier.html",
        "\\\\server\\share\\dossier.html",
        "C:dossier.html",
        tmp_path / "dossier.html:ads",
        tmp_path / "CON.html",
        tmp_path / "NUL",
        str(tmp_path / "dossier.html "),
        str(tmp_path / "dossier.html."),
        "",
    ]
    for bad in bad_paths:
        with pytest.raises(PathEscapeError):
            export_html_dossier(ws, out_path=bad)
    assert not escaped_probe.exists()

    # Live CLI rejects traversal with USAGE_ERROR and does not create escaped file
    rc, payload = _run_cli_json(
        capsys,
        [
            "export",
            "report-html",
            "--workspace",
            str(ws.root),
            "--out",
            str(ws.outputs_dir / ".." / ".." / "escaped.html"),
            "--json",
        ],
    )
    assert rc == int(ExitCode.USAGE_ERROR)
    assert payload["ok"] is False
    assert payload["errors"][0]["code"] == "EXPORT_HTML_DOSSIER_ERROR"
    assert not escaped_probe.exists()

    # Symlink leaf, symlink ancestor, and default outputs symlink protections
    outside_dir = tmp_path / "outside-dossier"
    outside_dir.mkdir()
    victim = outside_dir / "victim.html"
    write_text_utf8(victim, "VICTIM_ORIGINAL")

    sym_leaf = tmp_path / "sym-dossier.html"
    sym_dir = tmp_path / "sym-out-dir"
    try:
        os.symlink(victim, sym_leaf)
        os.symlink(outside_dir, sym_dir, target_is_directory=True)
        symlink_ok = True
    except (OSError, NotImplementedError):
        symlink_ok = False

    if symlink_ok:
        # Explicit symlink leaf
        with pytest.raises(PathEscapeError):
            export_html_dossier(ws, out_path=sym_leaf)
        assert read_text_utf8(victim) == "VICTIM_ORIGINAL"

        # Explicit symlink ancestor directory
        with pytest.raises(PathEscapeError):
            export_html_dossier(ws, out_path=sym_dir / "nested.html")
        assert not (outside_dir / "nested.html").exists()

        # Default out_path=None with symlinked outputs/evidence-dossier.html
        default_file = ws.outputs_dir / "evidence-dossier.html"
        os.symlink(victim, default_file)
        with pytest.raises(PathEscapeError):
            export_html_dossier(ws, out_path=None)
        assert read_text_utf8(victim) == "VICTIM_ORIGINAL"
        default_file.unlink()

        # Default out_path=None with symlinked outputs/ directory
        ws_sym_out = Workspace.init_workspace(
            tmp_path / "sec-dossier-sym-outputs", locale="en", title="Sym Outputs"
        )
        ws_sym_out.outputs_dir.rmdir()
        os.symlink(outside_dir, ws_sym_out.outputs_dir, target_is_directory=True)
        with pytest.raises(PathEscapeError):
            export_html_dossier(ws_sym_out, out_path=None)
        assert not (outside_dir / "evidence-dossier.html").exists()


def test_demo_workspace_rejects_non_empty_dir_file_and_symlink_without_force(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Existing non-empty directory WITHOUT workspace.json must fail when force=False
    non_empty = tmp_path / "user-existing-dir"
    user_dossier = non_empty / "outputs" / "evidence-dossier.html"
    write_text_utf8(user_dossier, "USER_KEEP_ME")

    with pytest.raises(FileExistsError):
        create_demo_workspace(non_empty, force=False)
    assert read_text_utf8(user_dossier) == "USER_KEEP_ME"

    rc, payload = _run_cli_json(capsys, ["demo", str(non_empty), "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    assert payload["ok"] is False
    assert payload["errors"][0]["code"] == "DEMO_INIT_ERROR"
    assert read_text_utf8(user_dossier) == "USER_KEEP_ME"

    # 2. Existing regular file target rejected with FileExistsError
    existing_file = tmp_path / "not-a-dir.txt"
    write_text_utf8(existing_file, "DO_NOT_CLOBBER")
    with pytest.raises(FileExistsError):
        create_demo_workspace(existing_file, force=False)
    assert read_text_utf8(existing_file) == "DO_NOT_CLOBBER"

    # 3. Existing EMPTY directory is allowed with force=False
    empty_dir = tmp_path / "empty-demo-dir"
    empty_dir.mkdir()
    ok_res = create_demo_workspace(empty_dir, locale="en", force=False)
    assert ok_res["data_origin"] == "synthetic_demo"

    # 4. Symlink target rejected fail-closed even when force=True
    outside_target = tmp_path / "outside-demo-target"
    outside_target.mkdir()
    sym_target = tmp_path / "symlink-demo-target"
    try:
        os.symlink(outside_target, sym_target, target_is_directory=True)
        symlink_ok = True
    except (OSError, NotImplementedError):
        symlink_ok = False

    if symlink_ok:
        for force_flag in (False, True):
            with pytest.raises(PathEscapeError):
                create_demo_workspace(sym_target, force=force_flag)
        assert list(outside_target.iterdir()) == []


def test_quarto_bundle_guards_pre_resolve_intra_bundle_symlinks(tmp_path: Path) -> None:
    demo_dir = tmp_path / "quarto-sym-ws"
    create_demo_workspace(demo_dir, pack="literature-review", locale="en")
    ws = Workspace.open(demo_dir)

    # Probe whether OS allows file symlinks
    probe_src = tmp_path / "probe_src.txt"
    probe_lnk = tmp_path / "probe_lnk.txt"
    write_text_utf8(probe_src, "probe")
    try:
        os.symlink(probe_src, probe_lnk)
    except (OSError, NotImplementedError):
        pytest.skip("OS does not permit symlink creation")

    # 1. Intra-bundle symlinks for references.csl.json, _quarto.yml, index.qmd
    for target_name in ("references.csl.json", "_quarto.yml", "index.qmd"):
        bdir = tmp_path / f"bundle-{target_name.replace('.', '_')}"
        bdir.mkdir()
        keep_file = bdir / "keep_me.txt"
        write_text_utf8(keep_file, "KEEP_INTACT")
        os.symlink(keep_file, bdir / target_name)
        with pytest.raises(PathEscapeError):
            export_quarto_bundle(ws, bdir)
        assert read_text_utf8(keep_file) == "KEEP_INTACT"

    # 2. Intra-bundle symlink for copied figure in figures/prisma-flow.svg
    bdir_copy = tmp_path / "bundle-fig-copy"
    (bdir_copy / "figures").mkdir(parents=True)
    keep_svg_copy = bdir_copy / "figures" / "keep_me.svg"
    write_text_utf8(keep_svg_copy, "<svg>KEEP_COPY</svg>")
    os.symlink(keep_svg_copy, bdir_copy / "figures" / "prisma-flow.svg")
    with pytest.raises(PathEscapeError):
        export_quarto_bundle(ws, bdir_copy)
    assert read_text_utf8(keep_svg_copy) == "<svg>KEEP_COPY</svg>"

    # 3. Intra-bundle symlink for auto-generated figures/prisma-flow.svg (must NOT be swallowed)
    existing_ws_svg = ws.outputs_dir / "prisma-flow.svg"
    if existing_ws_svg.exists():
        existing_ws_svg.unlink()
    bdir_autogen = tmp_path / "bundle-fig-autogen"
    (bdir_autogen / "figures").mkdir(parents=True)
    keep_svg_auto = bdir_autogen / "figures" / "keep_me.svg"
    write_text_utf8(keep_svg_auto, "<svg>KEEP_AUTOGEN</svg>")
    os.symlink(keep_svg_auto, bdir_autogen / "figures" / "prisma-flow.svg")
    with pytest.raises(PathEscapeError):
        export_quarto_bundle(ws, bdir_autogen)
    assert read_text_utf8(keep_svg_auto) == "<svg>KEEP_AUTOGEN</svg>"

