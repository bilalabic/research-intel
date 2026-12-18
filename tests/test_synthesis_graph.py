"""Tests for Synthesis Graph validation, persistence, Markdown/Mermaid rendering, and CLI."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from research_intel.core.io_utils import write_json
from research_intel.core.provenance import load_events
from research_intel.core.workspace import Workspace
from research_intel.knowledge.store import OrphanReferenceError, add_claim, add_evidence
from research_intel.knowledge.synthesis_graph import (
    ResearchGap,
    SynthesisEdge,
    SynthesisGraph,
    load_synthesis_graph,
    render_contradiction_matrix_md,
    synthesis_graph_path,
    validate_and_save_graph,
)
from research_intel.schemas import (
    ClaimRecord,
    CliEnvelope,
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

_HTML_TAG_PATTERN = re.compile(r"</?[A-Za-z][^>]*>")


def _make_verified_source(source_id: str, citekey: str, title: str, year: int) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family="Yilmaz", given="Aylin")],
            issued=CslIssued(date_parts=[[year]]),
            container_title="Journal of Empirical Studies",
            DOI=f"10.1000/{citekey}",
        ),
        identifiers=SourceIdentifiers(doi=f"10.1000/{citekey}"),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.98,
            retraction_status="clean",
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(ingest_method="oa_api"),
    )


def _seed_workspace(tmp_path: Path) -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / "ws-synth",
        title="Sentez Çelişki Grafiği Test Alanı",
        locale="tr",
    )
    catalog = SourceCatalog(
        sources=[
            _make_verified_source("src-alpha", "yilmaz2024", "Large Cohort Effectiveness", 2024),
            _make_verified_source("src-beta", "demir2025", "Small Rural Clinic Trial", 2025),
        ]
    )
    ws.save_catalog(catalog)

    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-alpha01",
            source_id="src-alpha",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote=(
                "Intervention reduced error rates by 22% across 1,200 urban participants."
            ),
            anchor=SourceSpan(
                parser_engine="jats_xml",
                doc_sha256="a" * 64,
                section_path="Results",
                anchor_status="exact_match",
            ),
            anchor_verified=True,
        ),
    )
    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-beta001",
            source_id="src-beta",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote=(
                "No statistically significant improvement was observed in 48 rural cases."
            ),
            anchor=SourceSpan(
                parser_engine="jats_xml",
                doc_sha256="a" * 64,
                section_path="Results",
                anchor_status="exact_match",
            ),
            anchor_verified=True,
        ),
    )
    add_evidence(
        ws,
        EvidenceUnit(
            evidence_id="ev-beta002",
            source_id="src-beta",
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="limitation",
            verbatim_quote="Follow-up window was limited to four weeks with self-reported scores.",
            anchor=SourceSpan(
                parser_engine="api_abstract",
                anchor_status="abstract_matched",
            ),
            anchor_verified=True,
        ),
    )

    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-alpha01",
            statement="Structured checklists reduce operational error rates in urban cohorts.",
            modality="correlational",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-alpha01", relation="supports")],
        ),
    )
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-beta001",
            statement="Checklist adoption shows null effect in small rural clinics over 4 weeks.",
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-beta001", relation="supports")],
        ),
    )
    add_claim(
        ws,
        ClaimRecord(
            claim_id="clm-gamma01",
            statement="Short follow-up duration limits generalizability of null findings.",
            modality="limitation",
            strongest_evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            scope_caveats=["Abstract-only source evidence."],
            evidence_links=[EvidenceLink(evidence_id="ev-beta002", relation="supports")],
        ),
    )
    return ws


def _sample_valid_payload() -> dict[str, Any]:
    return {
        "schema_version": "2.0.0",
        "themes": [
            {
                "theme_id": "thm-heterogeneity",
                "title": "Örneklem ve Bağlam Heterojenliği",
                "summary": "Kentsel ve kırsal örneklemler arasında etki yönü farklılaşmaktadır.",
                "claim_ids": ["clm-alpha01", "clm-beta001"],
                "evidence_ids": ["ev-alpha01", "ev-beta001"],
            }
        ],
        "edges": [
            {
                "edge_id": "edge-001",
                "from_id": "clm-beta001",
                "to_id": "clm-alpha01",
                "relation": "CONTRADICTS",
                "reason": (
                    "Kentsel kohortta %22 azalma (p < 0.05) bulunurken "
                    "kırsal örneklemde fark yok."
                ),
                "difference_axis": "sample",
                "evidence_ids": ["ev-alpha01", "ev-beta001"],
            },
            {
                "edge_id": "edge-002",
                "from_id": "clm-gamma01",
                "to_id": "clm-beta001",
                "relation": "QUALIFIES",
                "reason": "Dört haftalık öz-bildirim izlemi ölçüm hassasiyetini kısıtlar.",
                "difference_axis": "instrument",
                "evidence_ids": ["ev-beta002"],
            },
            {
                "edge_id": "edge-003",
                "from_id": "ev-alpha01",
                "to_id": "clm-alpha01",
                "relation": "SUPPORTS",
                "reason": "Tam metin bulgusu kentsel etki iddiasını doğrudan destekler.",
                "evidence_ids": ["ev-alpha01"],
            },
        ],
        "gaps": [
            {
                "gap_id": "gap-low-01",
                "statement": "Ölçek içi alt boyut puanlaması standartlaştırılmamıştır.",
                "supporting_evidence_ids": ["ev-beta002"],
                "priority": "low",
            },
            {
                "gap_id": "gap-high-01",
                "statement": "Kırsal kliniklerde 6 ay ve üzeri boylamsal çalışma eksiktir.",
                "supporting_evidence_ids": ["ev-beta001", "ev-beta002"],
                "priority": "high",
            },
            {
                "gap_id": "gap-med-01",
                "statement": (
                    "Kentsel ve kırsal örneklemleri aynı araçla karşılaştıran "
                    "çok merkezli veri yok."
                ),
                "supporting_evidence_ids": ["ev-alpha01", "ev-beta001"],
                "priority": "medium",
            },
        ],
    }


def test_validate_and_save_graph_persists_and_logs_provenance(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    before_events = len(load_events(ws))

    saved = validate_and_save_graph(ws, _sample_valid_payload())
    assert isinstance(saved, SynthesisGraph)
    assert saved.schema_version == "2.0.0"
    assert len(saved.themes) == 1
    assert len(saved.edges) == 3
    assert len(saved.gaps) == 3

    out_path = synthesis_graph_path(ws)
    assert out_path == ws.knowledge_dir / "synthesis_graph.json"
    assert out_path.is_file()

    # Pure LF, UTF-8 without BOM
    raw_bytes = out_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in raw_bytes

    reloaded = load_synthesis_graph(ws)
    assert reloaded is not None
    assert reloaded.model_dump(mode="json") == saved.model_dump(mode="json")

    events = load_events(ws)
    assert len(events) == before_events + 1
    ev = events[-1]
    assert ev.activity_type == "claim_synthesize"
    assert ev.llm_involved is False
    assert ev.disclosure_category == "none"
    assert ev.model_id is None
    assert ev.privacy_scrubbed is True
    assert ev.output_sha256 is not None and len(ev.output_sha256) == 64
    assert set(ev.used_entity_ids) == {
        "clm-alpha01",
        "clm-beta001",
        "clm-gamma01",
        "ev-alpha01",
        "ev-beta001",
        "ev-beta002",
    }


def test_validate_and_save_graph_llm_provenance_and_privacy_guard(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    graph_model = SynthesisGraph.model_validate(_sample_valid_payload())

    validate_and_save_graph(
        ws,
        graph_model,
        llm_involved=True,
        model_id="claude-sonnet-4-6",
        host_platform="claude_code",
    )
    ev = load_events(ws)[-1]
    assert ev.activity_type == "claim_synthesize"
    assert ev.llm_involved is True
    assert ev.model_id == "claude-sonnet-4-6"
    assert ev.agent_kind == "llm_model"
    assert ev.disclosure_category == "summarization_assist"
    assert ev.host_platform == "claude_code"
    assert ev.privacy_scrubbed is True

    # Privacy fail-closed: secret or email in model_id must be rejected cleanly
    before_count = len(load_events(ws))
    with pytest.raises(ValueError, match="Provenance privacy/security violation"):
        validate_and_save_graph(
            ws,
            graph_model,
            llm_involved=True,
            model_id="researcher@example.com",
        )
    assert len(load_events(ws)) == before_count


@pytest.mark.parametrize(
    ("mutator", "expected_fragment"),
    [
        (
            lambda p: p["edges"][0]["evidence_ids"].append("ev-fabricated99"),
            "ev-fabricated99",
        ),
        (
            lambda p: p["edges"][0].__setitem__("from_id", "clm-hallucinated01"),
            "clm-hallucinated01",
        ),
        (
            lambda p: p["edges"][0].__setitem__("to_id", "clm-ghost02"),
            "clm-ghost02",
        ),
        (
            lambda p: p["edges"][2].__setitem__("from_id", "ev-nonexistent01"),
            "ev-nonexistent01",
        ),
        (
            lambda p: p["edges"][0].__setitem__("from_id", "invented-node-id"),
            "invented-node-id",
        ),
        (
            lambda p: p["gaps"][0]["supporting_evidence_ids"].append("ev-fakegap01"),
            "ev-fakegap01",
        ),
        (
            lambda p: p["gaps"][0]["supporting_evidence_ids"].append("clm-alpha01"),
            "clm-alpha01",
        ),
        (
            lambda p: p["themes"][0]["claim_ids"].append("clm-faketheme01"),
            "clm-faketheme01",
        ),
        (
            lambda p: p["themes"][0]["evidence_ids"].append("ev-faketheme01"),
            "ev-faketheme01",
        ),
    ],
)
def test_validate_and_save_graph_fail_closed_on_fabricated_ids(
    tmp_path: Path,
    mutator: Any,
    expected_fragment: str,
) -> None:
    ws = _seed_workspace(tmp_path)
    before_events = len(load_events(ws))
    payload = _sample_valid_payload()
    mutator(payload)

    with pytest.raises((OrphanReferenceError, ValueError), match=re.escape(expected_fragment)):
        validate_and_save_graph(ws, payload)

    # Atomicity: failed validation must NOT write synthesis_graph.json or append provenance
    assert not synthesis_graph_path(ws).exists()
    assert len(load_events(ws)) == before_events


def test_synthesis_graph_rejects_duplicate_ids_and_invalid_literals(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)

    dup_edge_payload = _sample_valid_payload()
    dup_edge_payload["edges"][1]["edge_id"] = "edge-001"
    with pytest.raises(ValueError, match="Duplicate edge_id"):
        validate_and_save_graph(ws, dup_edge_payload)

    dup_gap_payload = _sample_valid_payload()
    dup_gap_payload["gaps"][1]["gap_id"] = "gap-low-01"
    with pytest.raises(ValueError, match="Duplicate gap_id"):
        validate_and_save_graph(ws, dup_gap_payload)

    bad_rel = _sample_valid_payload()
    bad_rel["edges"][0]["relation"] = "REFUTES"
    with pytest.raises(ValueError):
        validate_and_save_graph(ws, bad_rel)

    bad_axis = _sample_valid_payload()
    bad_axis["edges"][0]["difference_axis"] = "budget"
    with pytest.raises(ValueError):
        validate_and_save_graph(ws, bad_axis)

    assert not synthesis_graph_path(ws).exists()


def test_render_contradiction_matrix_md_tables_priority_and_html_free_mermaid() -> None:
    graph = SynthesisGraph(
        themes=[
            {
                "theme_id": "thm-1",
                "title": "Sample & Method <b>Split</b>",
                "summary": "Urban vs rural <br/> cohorts | pipe-test",
            }
        ],
        edges=[
            SynthesisEdge(
                edge_id="edge-c1",
                from_id="clm-beta001",
                to_id="clm-alpha01",
                relation="CONTRADICTS",
                reason="Null rural effect vs p < 0.05 urban gain <br/><b>alert</b> | extra",
                difference_axis="sample",
                evidence_ids=["ev-alpha01", "ev-beta001"],
            ),
            SynthesisEdge(
                edge_id="edge-q1",
                from_id="clm-gamma01",
                to_id="clm-beta001",
                relation="QUALIFIES",
                reason="Short 4-week instrument window.",
                difference_axis="instrument",
                evidence_ids=["ev-beta002"],
            ),
            SynthesisEdge(
                edge_id="edge-s1",
                from_id="ev-alpha01",
                to_id="clm-alpha01",
                relation="SUPPORTS",
                reason="Full-text urban evidence supports primary claim.",
                evidence_ids=["ev-alpha01"],
            ),
            SynthesisEdge(
                edge_id="edge-e1",
                from_id="clm-gamma01",
                to_id="clm-alpha01",
                relation="EXTENDS",
                reason="Extends checklist model with follow-up duration variable.",
                evidence_ids=["ev-beta002"],
            ),
        ],
        gaps=[
            ResearchGap(
                gap_id="gap-low",
                statement="Low priority psychometric calibration gap.",
                supporting_evidence_ids=["ev-beta002"],
                priority="low",
            ),
            ResearchGap(
                gap_id="gap-high",
                statement="High priority multi-center rural longitudinal gap <script>x</script>.",
                supporting_evidence_ids=["ev-beta001", "ev-beta002"],
                priority="high",
            ),
            ResearchGap(
                gap_id="gap-med",
                statement="Medium priority standardized instrument comparison.",
                supporting_evidence_ids=["ev-alpha01"],
                priority="medium",
            ),
        ],
    )

    md = render_contradiction_matrix_md(
        graph,
        node_labels={"clm-alpha01": "Urban <b>gain</b> <br/> (n=1200)"},
    )

    # Pure LF, no raw HTML tags anywhere
    assert "\r" not in md
    assert _HTML_TAG_PATTERN.search(md) is None
    assert "<br" not in md.lower()
    assert "<b>" not in md.lower()
    assert "<script" not in md.lower()

    # Scientific comparison preserved cleanly in Markdown cell
    assert "p < 0.05" in md
    # Pipe inside reason escaped cleanly
    assert "\\| extra" in md

    # Contradiction & Qualification table contains CONTRADICTS and QUALIFIES with difference_axis
    matrix_section = md.split("## Destekleyici ve Genişletici İlişkiler")[0]
    assert "`edge-c1`" in matrix_section
    assert "**CONTRADICTS**" in matrix_section
    assert "`sample`" in matrix_section
    assert "`edge-q1`" in matrix_section
    assert "**QUALIFIES**" in matrix_section
    assert "`instrument`" in matrix_section
    assert "`edge-s1`" not in matrix_section
    assert "`edge-e1`" not in matrix_section

    # Gaps are sorted high -> medium -> low
    idx_high = md.index("`gap-high`")
    idx_med = md.index("`gap-med`")
    idx_low = md.index("`gap-low`")
    assert idx_high < idx_med < idx_low

    # Mermaid flowchart LR block is valid and strictly HTML-free
    mermaid_match = re.search(r"```mermaid\n(.*?)\n```", md, re.DOTALL)
    assert mermaid_match is not None
    mermaid_body = mermaid_match.group(1)
    assert mermaid_body.startswith("flowchart LR\n")
    assert 'id_clm_beta001 -.->|"CONTRADICTS (sample)"| id_clm_alpha01' in mermaid_body
    assert 'id_clm_gamma01 -.->|"QUALIFIES (instrument)"| id_clm_beta001' in mermaid_body
    assert 'id_ev_alpha01 -->|"SUPPORTS"| id_clm_alpha01' in mermaid_body
    assert 'id_clm_gamma01 -->|"EXTENDS"| id_clm_alpha01' in mermaid_body
    assert "<" not in mermaid_body
    assert _HTML_TAG_PATTERN.search(mermaid_body) is None

    # Empty graph still renders clean Markdown + valid Mermaid flowchart LR
    empty_md = render_contradiction_matrix_md(SynthesisGraph(), locale="en")
    assert "```mermaid\nflowchart LR\n" in empty_md
    assert "No `CONTRADICTS` or `QUALIFIES` edges recorded." in empty_md


def test_cli_module_subprocess_input_render_md_and_json_roundtrip(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    input_file = tmp_path / "graph_input.json"
    out_md = tmp_path / "contradiction_report.md"
    write_json(input_file, _sample_valid_payload())

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "research_intel.knowledge.synthesis_graph",
            "--workspace",
            str(ws.root),
            "--input",
            str(input_file),
            "--render-md",
            str(out_md),
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == int(ExitCode.OK), f"stderr={proc.stderr}\nstdout={proc.stdout}"

    envelope_dict = json.loads(proc.stdout)
    envelope = CliEnvelope.model_validate(envelope_dict)
    assert envelope.ok is True
    assert envelope.exit_code == 0
    assert envelope.provenance_event_id is not None
    assert envelope.data["edges_count"] == 3
    assert envelope.data["contradictions_count"] == 1
    assert envelope.data["qualifies_count"] == 1
    assert envelope.data["gaps_count"] == 3
    assert Path(envelope.data["graph_path"]) == synthesis_graph_path(ws)
    assert Path(envelope.data["rendered_md_path"]) == out_md.resolve()

    # Check persisted JSON and rendered Markdown files
    saved_bytes = synthesis_graph_path(ws).read_bytes()
    assert not saved_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in saved_bytes
    assert "Örneklem ve Bağlam Heterojenliği" in saved_bytes.decode("utf-8")

    md_bytes = out_md.read_bytes()
    assert not md_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in md_bytes
    md_text = md_bytes.decode("utf-8")
    assert "```mermaid\nflowchart LR\n" in md_text
    assert "**CONTRADICTS**" in md_text
    assert "`gap-high-01`" in md_text
    assert _HTML_TAG_PATTERN.search(md_text) is None


def test_cli_module_subprocess_stdin_and_fail_closed_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import io

    from research_intel.knowledge.synthesis_graph import main as synth_main

    ws = _seed_workspace(tmp_path)
    valid_bytes = json.dumps(_sample_valid_payload(), ensure_ascii=False).encode("utf-8")

    class _FakeStdin:
        buffer = io.BytesIO(valid_bytes)

    monkeypatch.setattr("sys.stdin", _FakeStdin())
    ok_code = synth_main(
        [
            "--workspace",
            str(ws.root),
            "--stdin",
            "--llm-involved",
            "--model-id",
            "gpt-5.4",
            "--json",
        ]
    )
    ok_captured = capsys.readouterr()
    assert ok_code == int(ExitCode.OK), ok_captured.err
    ok_env = CliEnvelope.model_validate(json.loads(ok_captured.out))
    assert ok_env.ok is True
    last_prov = load_events(ws)[-1]
    assert last_prov.activity_type == "claim_synthesize"
    assert last_prov.llm_involved is True
    assert last_prov.model_id == "gpt-5.4"

    # Fail-closed check with fabricated evidence_id
    bad_payload = _sample_valid_payload()
    bad_payload["gaps"][0]["supporting_evidence_ids"].append("ev-doesnotexist99")
    bad_file = tmp_path / "bad_graph.json"
    write_json(bad_file, bad_payload)

    bad_code = synth_main(
        [
            "--workspace",
            str(ws.root),
            "--input",
            str(bad_file),
            "--json",
        ]
    )
    bad_captured = capsys.readouterr()
    assert bad_code == int(ExitCode.GATE_BLOCKED)
    bad_env = CliEnvelope.model_validate(json.loads(bad_captured.out))
    assert bad_env.ok is False
    assert bad_env.errors[0].code == "ORPHAN_SYNTHESIS_REFERENCE"
    assert "ev-doesnotexist99" in bad_env.errors[0].message


def test_first_class_ri_synthesis_validate_and_render(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from research_intel.cli.app import main as cli_main

    ws = _seed_workspace(tmp_path)
    input_file = tmp_path / "graph_ri.json"
    out_md = tmp_path / "ri_synthesis_matrix.md"
    write_json(input_file, _sample_valid_payload())

    code_val = cli_main(
        [
            "synthesis",
            "validate",
            "--workspace",
            str(ws.root),
            "--input",
            str(input_file),
            "--json",
        ]
    )
    val_out = capsys.readouterr().out
    assert code_val == int(ExitCode.OK)
    val_env = CliEnvelope.model_validate(json.loads(val_out))
    assert val_env.ok is True
    assert val_env.data["edges_count"] == 3
    assert val_env.provenance_event_id is not None

    code_ren = cli_main(
        [
            "synthesis",
            "render",
            "--workspace",
            str(ws.root),
            "--out",
            str(out_md),
            "--locale",
            "tr",
            "--json",
        ]
    )
    ren_out = capsys.readouterr().out
    assert code_ren == int(ExitCode.OK)
    ren_env = CliEnvelope.model_validate(json.loads(ren_out))
    assert ren_env.ok is True
    assert out_md.is_file()
    md_text = out_md.read_text(encoding="utf-8")
    assert "```mermaid\nflowchart LR\n" in md_text
    assert "**CONTRADICTS**" in md_text
    assert _HTML_TAG_PATTERN.search(md_text) is None
