"""Offline deterministic tests for Phase 3 Optional Headless Batch Pipeline Runner (ADR-001)."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
import yaml

import research_intel.batch.runner as batch_runner_mod
from research_intel.audit.privacy import scan_workspace_privacy
from research_intel.batch import (
    VALID_BATCH_STEP_KINDS,
    BatchRunNotFoundError,
    BatchRunState,
    BatchSpec,
    BatchSpecDriftError,
    BatchStepSpec,
    InvalidRunIdError,
    OptionalBatchDependencyError,
    batch_runs_dir,
    build_prefect_flow,
    checkpoint_path_for,
    compute_spec_sha256,
    is_prefect_available,
    list_batch_runs,
    load_batch_run,
    load_batch_spec,
    run_batch,
)
from research_intel.cli.app import main as cli_main
from research_intel.core.io_utils import sha256_file, write_json, write_jsonl, write_text_utf8
from research_intel.core.provenance import load_events, record_event
from research_intel.core.workspace import Workspace
from research_intel.schemas import (
    ClaimEntailment,
    ClaimRecord,
    CliEnvelope,
    CslAuthor,
    CslIssued,
    CslItem,
    EntailmentStatus,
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
    UserAttestation,
    VerificationStatus,
)

SAMPLE_SHA256 = "b" * 64


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    CliEnvelope.model_validate(payload)
    return code, payload


def _make_source(
    *,
    source_id: str = "src-cohen-1960",
    citekey: str = "Cohen1960",
    family: str = "Cohen",
    year: int = 1960,
    title: str = "A Coefficient of Agreement for Nominal Scales",
    doi: str | None = "10.1177/001316446002000104",
    abstract: str | None = None,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    ver_status: VerificationStatus = VerificationStatus.VERIFIED,
    retraction_status: str = "clean",
    retraction_reason: str | None = None,
    attested: bool = False,
) -> SourceRecord:
    lifecycle = "full_text_parsed" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "verified"
    if tier == EvidenceTier.RETRACTED_BLOCKED:
        lifecycle = "blocked_retracted"
    elif tier == EvidenceTier.UNVERIFIED_BLOCKED:
        lifecycle = "blocked_unverified"
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family=family, given="J.")],
            issued=CslIssued(date_parts=[[year]]),
            DOI=doi,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(doi=doi),
        evidence_tier=tier,
        lifecycle_status=lifecycle,  # type: ignore[arg-type]
        verification=SourceVerification(
            status=ver_status,
            reconciliation_score=0.98 if ver_status == VerificationStatus.VERIFIED else 0.1,
            retraction_status=retraction_status,  # type: ignore[arg-type]
            retraction_reason=retraction_reason,
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(
            local_pdf_path=(
                "sources/pdfs/paper.pdf" if tier == EvidenceTier.L1_FULLTEXT_SPAN else None
            ),
            pdf_sha256=SAMPLE_SHA256 if tier == EvidenceTier.L1_FULLTEXT_SPAN else None,
            ingest_method="oa_api" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "abstract_only",
        ),
        user_attestation=(
            UserAttestation(attested_by="lead", reason="paywalled_paper") if attested else None
        ),
    )


def _make_populated_workspace(tmp_path: Path, name: str = "batch-ws") -> Workspace:
    ws = Workspace.init_workspace(
        tmp_path / name,
        pack_id="tubitak-2209a",
        locale="tr",
        title="Kanıt Tabanlı Toplu Doğrulama Çalışması",
    )
    catalog = SourceCatalog(
        sources=[
            _make_source(
                source_id="src-cohen-1960",
                citekey="Cohen1960",
                family="Cohen",
                year=1960,
                tier=EvidenceTier.L1_FULLTEXT_SPAN,
            ),
            _make_source(
                source_id="src-yilmaz-2023",
                citekey="Yilmaz2023",
                family="Yılmaz",
                year=2023,
                doi="10.1000/yilmaz2023",
                abstract="Abstract reports 0.84 macro-F1 on Turkish academic benchmark.",
                tier=EvidenceTier.L2_ABSTRACT_ONLY,
            ),
            _make_source(
                source_id="src-kaya-2021",
                citekey="Kaya2021",
                family="Kaya",
                year=2021,
                doi=None,
                tier=EvidenceTier.L3_METADATA_CITED,
                attested=True,
            ),
        ]
    )
    ws.save_catalog(catalog)

    write_jsonl(
        ws.evidence_path,
        [
            EvidenceUnit(
                evidence_id="ev-cohen-001",
                source_id="src-cohen-1960",
                evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                kind="quote",
                verbatim_quote="Kappa adjusts observed nominal agreement for chance agreement.",
                surrounding_context="Chance-corrected nominal agreement definition.",
                anchor=SourceSpan(
                    parser_engine="pypdfium2",
                    doc_sha256=SAMPLE_SHA256,
                    page_no=2,
                    charspan=(0, 62),
                    anchor_status="exact_match",
                ),
                anchor_verified=True,
                data_origin="literature_extracted",
            ),
            EvidenceUnit(
                evidence_id="ev-yilmaz-002",
                source_id="src-yilmaz-2023",
                evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
                kind="quote",
                verbatim_quote="Abstract reports 0.84 macro-F1 on Turkish academic benchmark.",
                structured_values={"full_text_read": False, "span_verified": False},
                anchor=SourceSpan(
                    parser_engine="api_abstract",
                    anchor_status="abstract_matched",
                ),
                anchor_verified=True,
                data_origin="literature_extracted",
            ),
        ],
    )

    write_jsonl(
        ws.claims_path,
        [
            ClaimRecord(
                claim_id="clm-kappa-001",
                statement="Cohen's kappa corrects nominal agreement for chance agreement.",
                modality="methodological",
                strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
                evidence_links=[EvidenceLink(evidence_id="ev-cohen-001", relation="supports")],
                entailment=ClaimEntailment(
                    status=EntailmentStatus.SUPPORTED,
                    deterministic_numbers_ok=True,
                    tier_overclaim_ok=True,
                    overreach_flags=[],
                    rationale="Direct verbatim L1 quote supports the methodological definition.",
                    verifier_model="claude-sonnet-4-6",
                ),
            )
        ],
    )

    record_event(
        ws,
        activity_type="source_verify",
        tool_name="ri verify catalog",
        summary_note="Initial catalog verification recorded cleanly.",
    )
    return ws


def _full_pipeline_dict(*, workspace_path: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": "2.0.0",
        "batch_name": "nightly-audit",
        "workspace_path": workspace_path,
        "fail_fast": True,
        "steps": [
            {"step_id": "verify", "kind": "verify_catalog", "params": {"offline": True}},
            {"step_id": "index", "kind": "rebuild_index"},
            {"step_id": "gates", "kind": "check_gates", "params": {"persist": True}},
            {"step_id": "privacy", "kind": "check_privacy"},
            {"step_id": "mast", "kind": "mast_scan"},
            {
                "step_id": "disclosure",
                "kind": "export_disclosure",
                "params": {"format": "tubitak-uyz"},
            },
            {"step_id": "bib", "kind": "export_bib"},
        ],
    }


# ---------------------------------------------------------------------------
# 1. Spec Loading & Validation
# ---------------------------------------------------------------------------


def test_load_batch_spec_yaml_and_json_roundtrip(tmp_path: Path) -> None:
    payload = _full_pipeline_dict()
    yaml_path = tmp_path / "pipeline.yaml"
    json_path = tmp_path / "pipeline.json"

    write_text_utf8(yaml_path, yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))
    write_json(json_path, payload)

    spec_yaml = load_batch_spec(yaml_path)
    spec_json = load_batch_spec(json_path)

    assert spec_yaml.schema_version == "2.0.0"
    assert spec_yaml.batch_name == "nightly-audit"
    assert spec_yaml.fail_fast is True
    assert len(spec_yaml.steps) == 7
    assert tuple(s.kind for s in spec_yaml.steps) == VALID_BATCH_STEP_KINDS
    assert spec_yaml == spec_json
    assert compute_spec_sha256(spec_yaml) == compute_spec_sha256(spec_json)
    assert len(compute_spec_sha256(spec_yaml)) == 64


@pytest.mark.parametrize(
    "bad_payload",
    [
        # Wrong schema_version
        {
            "schema_version": "1.0.0",
            "batch_name": "bad-ver",
            "steps": [{"step_id": "s1", "kind": "rebuild_index"}],
        },
        # Disallowed LLM step kind (ADR-001 Layer 1 zero-LLM enforcement!)
        {
            "schema_version": "2.0.0",
            "batch_name": "no-llm",
            "steps": [{"step_id": "s1", "kind": "llm_synthesize"}],
        },
        # Empty steps list
        {"schema_version": "2.0.0", "batch_name": "empty", "steps": []},
        # Duplicate step_id
        {
            "schema_version": "2.0.0",
            "batch_name": "dup",
            "steps": [
                {"step_id": "dup-1", "kind": "rebuild_index"},
                {"step_id": "dup-1", "kind": "check_privacy"},
            ],
        },
        # Unknown extra top-level key
        {
            "schema_version": "2.0.0",
            "batch_name": "extra",
            "unexpected_key": True,
            "steps": [{"step_id": "s1", "kind": "rebuild_index"}],
        },
        # Path traversal in step_id
        {
            "schema_version": "2.0.0",
            "batch_name": "bad-id",
            "steps": [{"step_id": "../escape", "kind": "rebuild_index"}],
        },
        # Invalid disclosure format
        {
            "schema_version": "2.0.0",
            "batch_name": "bad-fmt",
            "steps": [
                {
                    "step_id": "disc",
                    "kind": "export_disclosure",
                    "params": {"format": "invalid-style"},
                }
            ],
        },
        # Invalid privacy scope
        {
            "schema_version": "2.0.0",
            "batch_name": "bad-scope",
            "steps": [
                {
                    "step_id": "priv",
                    "kind": "check_privacy",
                    "params": {"scopes": ["provenance", "unknown_scope"]},
                }
            ],
        },
        # Invalid gate ID
        {
            "schema_version": "2.0.0",
            "batch_name": "bad-gate",
            "steps": [
                {
                    "step_id": "gates",
                    "kind": "check_gates",
                    "params": {"gates": ["CG99_INVALID"]},
                }
            ],
        },
        # Out-of-range MAST failure rate
        {
            "schema_version": "2.0.0",
            "batch_name": "bad-mast",
            "steps": [
                {
                    "step_id": "mast",
                    "kind": "mast_scan",
                    "params": {"max_failure_rate": 1.5},
                }
            ],
        },
    ],
)
def test_invalid_batch_spec_rejected(tmp_path: Path, bad_payload: dict[str, Any]) -> None:
    spec_file = tmp_path / "invalid.yaml"
    write_text_utf8(spec_file, yaml.safe_dump(bad_payload, sort_keys=False))
    with pytest.raises(ValueError):
        load_batch_spec(spec_file)


def test_load_batch_spec_missing_empty_and_non_mapping(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_batch_spec(tmp_path / "missing.yaml")

    empty_file = tmp_path / "empty.yaml"
    write_text_utf8(empty_file, "   \n")
    with pytest.raises(ValueError, match="empty"):
        load_batch_spec(empty_file)

    list_file = tmp_path / "list.json"
    write_text_utf8(list_file, "[1, 2, 3]\n")
    with pytest.raises(ValueError, match="object"):
        load_batch_spec(list_file)


# ---------------------------------------------------------------------------
# 2. Full Headless Batch Run on Populated Workspace
# ---------------------------------------------------------------------------


def test_full_headless_batch_run_populated_workspace(tmp_path: Path) -> None:
    ws = _make_populated_workspace(tmp_path)
    spec = BatchSpec.model_validate(_full_pipeline_dict())

    state = run_batch(ws, spec, run_id="full-run-001")

    assert state.run_id == "full-run-001"
    assert state.batch_name == "nightly-audit"
    assert state.status == "passed"
    assert state.exit_code == int(ExitCode.OK)
    assert state.finished_at is not None
    assert state.resumed is False
    assert state.resumed_step_ids == []
    assert len(state.steps) == 7
    assert all(cp.status == "passed" for cp in state.steps)
    assert all(cp.exit_code == 0 for cp in state.steps)
    assert all(cp.error is None for cp in state.steps)

    # Checkpoint persisted atomically inside git-ignored .research/batch-runs/
    cp_path = checkpoint_path_for(ws, "full-run-001")
    assert cp_path.is_file()
    assert cp_path.parent == batch_runs_dir(ws)
    assert cp_path.is_relative_to(ws.research_dir)

    reloaded = load_batch_run(ws, "full-run-001")
    assert reloaded == state
    listed = list_batch_runs(ws)
    assert [r.run_id for r in listed] == ["full-run-001"]

    # Artifacts produced deterministically
    assert (ws.research_dir / "index.db").is_file()
    assert (ws.outputs_dir / "ai-disclosure-tubitak-uyz.md").is_file()
    assert ws.library_bib_path.is_file()
    bib_text = ws.library_bib_path.read_text(encoding="utf-8")
    assert "@article{Cohen1960" in bib_text

    # Scrubbed ProvenanceEvent recorded in logs/provenance.jsonl
    assert state.provenance_event_id is not None
    events = load_events(ws)
    batch_events = [e for e in events if e.prov_id == state.provenance_event_id]
    assert len(batch_events) == 1
    ev = batch_events[0]
    assert ev.tool_name == "ri batch run"
    assert ev.agent_kind == "deterministic_tool"
    assert ev.llm_involved is False
    assert ev.disclosure_category == "none"
    assert ev.input_sha256 == state.spec_sha256
    assert ev.output_sha256 is not None
    assert "full-run-001" in ev.generated_entity_ids

    # Privacy scan stays clean after batch execution
    priv = scan_workspace_privacy(ws)
    assert priv["ok"] is True


# ---------------------------------------------------------------------------
# 3. Fail-Fast on Retracted Catalog -> Fix -> Resume Skipping Passed Steps
# ---------------------------------------------------------------------------


def test_fail_fast_retracted_catalog_then_resume_skips_passed_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_populated_workspace(tmp_path)

    # Inject a RETRACTED source into catalog so verify_catalog fails closed (exit 4)
    catalog = ws.load_catalog()
    catalog.sources.append(
        _make_source(
            source_id="src-retracted-999",
            citekey="Retracted2020",
            family="BadActor",
            year=2020,
            title="Fabricated Results Paper",
            doi="10.1000/retracted-999",
            tier=EvidenceTier.RETRACTED_BLOCKED,
            ver_status=VerificationStatus.RETRACTED_BLOCKED,
            retraction_status="retracted",
            retraction_reason="Data fabrication confirmed by editorial notice",
        )
    )
    ws.save_catalog(catalog)

    # Put rebuild_index BEFORE verify_catalog so step 1 passes before step 2 fails!
    spec = BatchSpec(
        batch_name="retract-recovery",
        fail_fast=True,
        steps=[
            BatchStepSpec(step_id="step-index", kind="rebuild_index"),
            BatchStepSpec(
                step_id="step-verify",
                kind="verify_catalog",
                params={"offline": True},
            ),
            BatchStepSpec(step_id="step-gates", kind="check_gates"),
            BatchStepSpec(step_id="step-privacy", kind="check_privacy"),
            BatchStepSpec(step_id="step-mast", kind="mast_scan"),
            BatchStepSpec(step_id="step-bib", kind="export_bib"),
        ],
    )

    first = run_batch(ws, spec, run_id="recover-001")
    assert first.status == "failed"
    assert first.exit_code == int(ExitCode.GATE_BLOCKED)
    by_id = {cp.step_id: cp for cp in first.steps}
    assert by_id["step-index"].status == "passed"
    assert by_id["step-verify"].status == "failed"
    assert by_id["step-verify"].exit_code == int(ExitCode.GATE_BLOCKED)
    assert by_id["step-verify"].error is not None
    assert "RETRACTED_BLOCKED" in by_id["step-verify"].error
    for later in ("step-gates", "step-privacy", "step-mast", "step-bib"):
        assert by_id[later].status == "skipped"
        assert by_id[later].summary.get("reason") == "halted_by_fail_fast"

    # Fix catalog by removing the retracted source
    clean_catalog = ws.load_catalog()
    clean_catalog.sources = [
        s for s in clean_catalog.sources if s.source_id != "src-retracted-999"
    ]
    ws.save_catalog(clean_catalog)

    # Spy on rebuild_index to prove it is NOT re-executed on --resume!
    index_calls = 0
    real_rebuild = batch_runner_mod.rebuild_index

    def _spy_rebuild(workspace: Workspace) -> Any:
        nonlocal index_calls
        index_calls += 1
        return real_rebuild(workspace)

    monkeypatch.setattr(batch_runner_mod, "rebuild_index", _spy_rebuild)

    resumed = run_batch(ws, spec, run_id="recover-001", resume=True)
    assert index_calls == 0
    assert resumed.status == "passed"
    assert resumed.exit_code == int(ExitCode.OK)
    assert resumed.resumed is True
    assert resumed.resumed_step_ids == ["step-index"]
    assert all(cp.status == "passed" for cp in resumed.steps)
    # Original duration/summary of step-index preserved from checkpoint
    assert resumed.steps[0].duration_ms == first.steps[0].duration_ms


def test_no_fail_fast_and_optional_steps(tmp_path: Path) -> None:
    ws = _make_populated_workspace(tmp_path)

    # Inject a privacy violation in outputs/ so check_privacy fails
    write_text_utf8(
        ws.outputs_dir / "leak-note.md",
        "# Draft\nContact: researcher@example.edu\n",
    )

    # 1. With fail_fast=False, required failing step does NOT skip subsequent steps
    spec_continue = BatchSpec(
        batch_name="continue-on-error",
        fail_fast=True,
        steps=[
            BatchStepSpec(step_id="priv", kind="check_privacy", required=True),
            BatchStepSpec(step_id="idx", kind="rebuild_index", required=True),
        ],
    )
    res_cont = run_batch(ws, spec_continue, run_id="cont-001", fail_fast=False)
    assert res_cont.status == "failed"
    assert res_cont.exit_code == int(ExitCode.GATE_BLOCKED)
    assert res_cont.steps[0].status == "failed"
    assert res_cont.steps[1].status == "passed"

    # 2. With required=False on failing step, overall run still passes
    spec_opt = BatchSpec(
        batch_name="optional-privacy",
        fail_fast=True,
        steps=[
            BatchStepSpec(step_id="priv", kind="check_privacy", required=False),
            BatchStepSpec(step_id="idx", kind="rebuild_index", required=True),
        ],
    )
    res_opt = run_batch(ws, spec_opt, run_id="opt-001")
    assert res_opt.status == "passed"
    assert res_opt.exit_code == int(ExitCode.OK)
    assert res_opt.steps[0].status == "failed"
    assert res_opt.steps[1].status == "passed"


# ---------------------------------------------------------------------------
# 4. Resume Spec Drift Rejection & Path Traversal Guards
# ---------------------------------------------------------------------------


def test_resume_rejects_modified_spec_sha256_fail_closed(tmp_path: Path) -> None:
    ws = _make_populated_workspace(tmp_path)
    spec_v1 = BatchSpec(
        batch_name="drift-check",
        steps=[
            BatchStepSpec(step_id="idx", kind="rebuild_index"),
            BatchStepSpec(step_id="priv", kind="check_privacy"),
        ],
    )
    run_batch(ws, spec_v1, run_id="drift-001")

    # Modify the spec (extra step or changed param)
    spec_v2 = BatchSpec(
        batch_name="drift-check",
        steps=[
            BatchStepSpec(step_id="idx", kind="rebuild_index"),
            BatchStepSpec(
                step_id="priv",
                kind="check_privacy",
                params={"scopes": ["provenance"]},
            ),
        ],
    )
    assert compute_spec_sha256(spec_v1) != compute_spec_sha256(spec_v2)

    with pytest.raises(BatchSpecDriftError) as exc_info:
        run_batch(ws, spec_v2, run_id="drift-001", resume=True)
    assert exc_info.value.exit_code == ExitCode.USAGE_ERROR
    assert exc_info.value.code == "BATCH_SPEC_DRIFT"


def test_invalid_run_id_and_missing_checkpoint_fail_closed(tmp_path: Path) -> None:
    ws = _make_populated_workspace(tmp_path)
    spec = BatchSpec(
        batch_name="guard-test",
        steps=[BatchStepSpec(step_id="idx", kind="rebuild_index")],
    )

    with pytest.raises(InvalidRunIdError):
        run_batch(ws, spec, run_id="../escape")

    with pytest.raises(BatchRunNotFoundError):
        load_batch_run(ws, "does-not-exist")

    with pytest.raises(BatchRunNotFoundError):
        run_batch(ws, spec, run_id="does-not-exist", resume=True)


def test_step_output_path_traversal_blocked(tmp_path: Path) -> None:
    ws = _make_populated_workspace(tmp_path)
    spec = BatchSpec(
        batch_name="path-escape-guard",
        steps=[
            BatchStepSpec(
                step_id="bib-escape",
                kind="export_bib",
                params={"out": "../../outside.bib"},
            )
        ],
    )
    state = run_batch(ws, spec, run_id="escape-001")
    assert state.status == "failed"
    assert state.exit_code == int(ExitCode.GATE_BLOCKED)
    assert state.steps[0].status == "failed"
    assert state.steps[0].error is not None
    assert "escapes root" in state.steps[0].error
    assert not (tmp_path / "outside.bib").exists()


# ---------------------------------------------------------------------------
# 5. Optional Lazy Prefect 3.0 Wrapper
# ---------------------------------------------------------------------------


def test_prefect_absent_raises_optional_batch_dependency_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_populated_workspace(tmp_path)
    spec = BatchSpec(
        batch_name="prefect-absent",
        steps=[BatchStepSpec(step_id="idx", kind="rebuild_index")],
    )

    # Simulate prefect not installed
    monkeypatch.setitem(sys.modules, "prefect", None)
    assert is_prefect_available() is False

    with pytest.raises(OptionalBatchDependencyError) as exc_info:
        build_prefect_flow(spec, ws.root)

    err = exc_info.value
    assert err.package == "prefect"
    assert err.extra == "batch"
    assert "uv sync --extra batch" in str(err)
    assert "uv sync --extra batch" in err.remediation


def test_prefect_mocked_flow_construction_and_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_populated_workspace(tmp_path)
    spec = BatchSpec(
        batch_name="nightly-prefect",
        steps=[
            BatchStepSpec(step_id="idx", kind="rebuild_index"),
            BatchStepSpec(step_id="priv", kind="check_privacy"),
            BatchStepSpec(step_id="bib", kind="export_bib"),
        ],
    )

    recorded_flow_names: list[str] = []
    fake_prefect = types.ModuleType("prefect")

    def _fake_flow(*, name: str | None = None):
        def _decorator(fn: Any) -> Any:
            recorded_flow_names.append(str(name))

            def _wrapped(*args: Any, **kwargs: Any) -> Any:
                return fn(*args, **kwargs)

            _wrapped.prefect_flow_name = name  # type: ignore[attr-defined]
            _wrapped.is_mock_prefect_flow = True  # type: ignore[attr-defined]
            return _wrapped

        return _decorator

    fake_prefect.flow = _fake_flow  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "prefect", fake_prefect)

    assert is_prefect_available() is True

    flow_fn = build_prefect_flow(spec, ws.root)
    assert getattr(flow_fn, "is_mock_prefect_flow", False) is True
    assert getattr(flow_fn, "prefect_flow_name", None) == "research-intel-nightly-prefect"
    assert recorded_flow_names == ["research-intel-nightly-prefect"]

    result = flow_fn(run_id="prefect-run-001")
    assert isinstance(result, BatchRunState)
    assert result.status == "passed"
    assert result.exit_code == int(ExitCode.OK)
    assert result.run_id == "prefect-run-001"
    assert checkpoint_path_for(ws, "prefect-run-001").is_file()

    # Also verify Path loading into build_prefect_flow
    spec_file = tmp_path / "prefect-spec.yaml"
    write_text_utf8(spec_file, yaml.safe_dump(spec.model_dump(mode="json"), sort_keys=False))
    flow_from_path = build_prefect_flow(spec_file, ws.root, flow_name="custom-flow")
    assert getattr(flow_from_path, "prefect_flow_name", None) == "custom-flow"


def test_prefect_not_eagerly_imported_and_resume_latest_without_run_id(tmp_path: Path) -> None:
    # Importing research_intel.batch must NEVER eagerly import prefect
    assert "prefect" not in sys.modules

    ws = _make_populated_workspace(tmp_path)
    cat = ws.load_catalog()
    cat.sources.append(
        _make_source(
            source_id="src-unverified-01",
            citekey="Unver2024",
            family="Unver",
            year=2024,
            doi="10.1000/unver-01",
            tier=EvidenceTier.UNVERIFIED_BLOCKED,
            ver_status=VerificationStatus.UNVERIFIED,
            retraction_status="clean",
        )
    )
    ws.save_catalog(cat)

    spec = BatchSpec(
        batch_name="auto-resume-latest",
        steps=[
            BatchStepSpec(step_id="idx", kind="rebuild_index"),
            BatchStepSpec(step_id="ver", kind="verify_catalog", params={"offline": True}),
            BatchStepSpec(step_id="bib", kind="export_bib"),
        ],
    )
    failed = run_batch(ws, spec)
    assert failed.status == "failed"
    assert failed.exit_code == int(ExitCode.GATE_BLOCKED)

    # Fix unverified source and resume WITHOUT passing run_id (picks latest matching batch_name)
    fixed = ws.load_catalog()
    fixed.sources = [s for s in fixed.sources if s.source_id != "src-unverified-01"]
    ws.save_catalog(fixed)

    resumed = run_batch(ws, spec, resume=True)
    assert resumed.run_id == failed.run_id
    assert resumed.resumed is True
    assert resumed.resumed_step_ids == ["idx"]
    assert resumed.status == "passed"
    assert resumed.exit_code == int(ExitCode.OK)


# ---------------------------------------------------------------------------
# 6. CLI `ri batch` --json Round-Trips
# ---------------------------------------------------------------------------


def test_cli_batch_validate_run_resume_drift_and_status_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_populated_workspace(tmp_path)
    spec_path = tmp_path / "nightly.yaml"
    write_text_utf8(
        spec_path,
        yaml.safe_dump(_full_pipeline_dict(), sort_keys=False, allow_unicode=True),
    )

    # 1. Missing subcommand -> USAGE_ERROR
    code, env = _run_cli_json(capsys, ["batch", "--json"])
    assert code == int(ExitCode.USAGE_ERROR)
    assert env["ok"] is False
    assert env["errors"][0]["code"] == "MISSING_SUBCOMMAND"

    # 2. ri batch validate --spec FILE --json -> OK
    code, env = _run_cli_json(
        capsys,
        ["batch", "validate", "--spec", str(spec_path), "--json"],
    )
    assert code == int(ExitCode.OK)
    assert env["ok"] is True
    assert env["data"]["valid"] is True
    assert env["data"]["steps_count"] == 7
    assert len(env["data"]["spec_sha256"]) == 64

    # 3. Invalid spec via CLI -> USAGE_ERROR
    bad_spec = tmp_path / "bad.json"
    write_json(
        bad_spec,
        {
            "schema_version": "2.0.0",
            "batch_name": "bad",
            "steps": [{"step_id": "x", "kind": "call_openai"}],
        },
    )
    code, env = _run_cli_json(
        capsys,
        ["batch", "validate", "--spec", str(bad_spec), "--json"],
    )
    assert code == int(ExitCode.USAGE_ERROR)
    assert env["ok"] is False
    assert env["errors"][0]["code"] == "INVALID_BATCH_SPEC"

    # 4. ri batch run --spec FILE --run-id ID --json -> OK (all 7 steps)
    code, env = _run_cli_json(
        capsys,
        [
            "batch",
            "run",
            "--spec",
            str(spec_path),
            "--run-id",
            "cli-001",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert env["ok"] is True
    assert env["command"] == "ri batch run"
    assert env["provenance_event_id"] is not None
    assert env["data"]["run_id"] == "cli-001"
    assert env["data"]["status"] == "passed"
    assert len(env["data"]["steps"]) == 7

    # 5. ri batch status (list all) & ri batch status --run-id ID
    code, env = _run_cli_json(
        capsys,
        ["batch", "status", "--workspace", str(ws.root), "--json"],
    )
    assert code == int(ExitCode.OK)
    assert env["ok"] is True
    assert env["data"]["count"] == 1
    assert env["data"]["latest"]["run_id"] == "cli-001"

    code, env = _run_cli_json(
        capsys,
        ["batch", "status", "--run-id", "cli-001", "--workspace", str(ws.root), "--json"],
    )
    assert code == int(ExitCode.OK)
    assert env["data"]["run"]["run_id"] == "cli-001"
    assert env["data"]["run"]["status"] == "passed"

    # 6. Unknown run-id in status -> USAGE_ERROR
    code, env = _run_cli_json(
        capsys,
        ["batch", "status", "--run-id", "no-such-run", "--workspace", str(ws.root), "--json"],
    )
    assert code == int(ExitCode.USAGE_ERROR)
    assert env["ok"] is False
    assert env["errors"][0]["code"] == "BATCH_RUN_NOT_FOUND"

    # 7. Resume with drifted spec via CLI -> USAGE_ERROR (BATCH_SPEC_DRIFT)
    drifted_path = tmp_path / "drifted.yaml"
    drifted = _full_pipeline_dict()
    drifted["batch_name"] = "nightly-audit-modified"
    write_text_utf8(drifted_path, yaml.safe_dump(drifted, sort_keys=False))

    code, env = _run_cli_json(
        capsys,
        [
            "batch",
            "run",
            "--spec",
            str(drifted_path),
            "--run-id",
            "cli-001",
            "--resume",
            "--workspace",
            str(ws.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.USAGE_ERROR)
    assert env["ok"] is False
    assert env["errors"][0]["code"] == "BATCH_SPEC_DRIFT"


def test_cli_batch_run_fail_fast_and_no_fail_fast_and_workspace_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_populated_workspace(tmp_path)
    # Inject a retracted source to trigger exit 4
    cat = ws.load_catalog()
    cat.sources.append(
        _make_source(
            source_id="src-bad-01",
            citekey="Bad2022",
            family="Bad",
            year=2022,
            doi="10.1000/bad-01",
            tier=EvidenceTier.RETRACTED_BLOCKED,
            ver_status=VerificationStatus.RETRACTED_BLOCKED,
            retraction_status="retracted",
            retraction_reason="Retracted test case",
        )
    )
    ws.save_catalog(cat)

    # Use workspace_path inside the spec itself (omitting --workspace flag!)
    spec_path = tmp_path / "ws-spec.json"
    write_json(
        spec_path,
        {
            "schema_version": "2.0.0",
            "batch_name": "cli-failfast",
            "workspace_path": str(ws.root),
            "fail_fast": True,
            "steps": [
                {"step_id": "idx", "kind": "rebuild_index"},
                {"step_id": "ver", "kind": "verify_catalog", "params": {"offline": True}},
                {"step_id": "bib", "kind": "export_bib"},
            ],
        },
    )

    # Default fail-fast -> exit 4, step 3 skipped
    code, env = _run_cli_json(
        capsys,
        ["batch", "run", "--spec", str(spec_path), "--run-id", "ff-01", "--json"],
    )
    assert code == int(ExitCode.GATE_BLOCKED)
    assert env["ok"] is False
    statuses = {s["step_id"]: s["status"] for s in env["data"]["steps"]}
    assert statuses == {"idx": "passed", "ver": "failed", "bib": "skipped"}

    # With --no-fail-fast -> exit 4, but step 3 still executes and passes
    code, env = _run_cli_json(
        capsys,
        [
            "batch",
            "run",
            "--spec",
            str(spec_path),
            "--run-id",
            "noff-01",
            "--no-fail-fast",
            "--json",
        ],
    )
    assert code == int(ExitCode.GATE_BLOCKED)
    assert env["ok"] is False
    statuses_noff = {s["step_id"]: s["status"] for s in env["data"]["steps"]}
    assert statuses_noff == {"idx": "passed", "ver": "failed", "bib": "passed"}

    # Fix catalog and resume ff-01 via CLI -> exit 0!
    fixed_cat = ws.load_catalog()
    fixed_cat.sources = [s for s in fixed_cat.sources if s.source_id != "src-bad-01"]
    ws.save_catalog(fixed_cat)

    code, env = _run_cli_json(
        capsys,
        [
            "batch",
            "run",
            "--spec",
            str(spec_path),
            "--run-id",
            "ff-01",
            "--resume",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert env["ok"] is True
    assert env["data"]["resumed"] is True
    assert env["data"]["resumed_step_ids"] == ["idx"]
    assert all(s["status"] == "passed" for s in env["data"]["steps"])


# ---------------------------------------------------------------------------
# 7. v2.1 Security & Resume Integrity Regressions (V21-014, V21-034, XMOD-07)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "protected_out",
    [
        "workspace.json",
        "state/workflow.json",
        "sources/catalog.json",
        "logs/provenance.jsonl",
        "AGENTS.md",
        "CLAUDE.md",
        ".git/config",
        ".research/sneaky.md",
        "outputs/disclosure.md:hidden_stream",
        "outputs/NUL.md",
        "outputs/report.md.",
    ],
)
def test_batch_export_blocks_protected_files_and_ntfs_vectors_v21_014(
    tmp_path: Path,
    protected_out: str,
) -> None:
    ws = _make_populated_workspace(tmp_path)
    orig_workflow = ws.state_path.read_text(encoding="utf-8")
    spec = BatchSpec(
        batch_name="protect-canonical",
        steps=[
            BatchStepSpec(
                step_id="disc",
                kind="export_disclosure",
                params={"format": "generic", "out": protected_out},
            )
        ],
    )
    state = run_batch(ws, spec, run_id="protect-001")
    assert state.status == "failed"
    assert state.exit_code == int(ExitCode.GATE_BLOCKED)
    assert state.steps[0].status == "failed"
    assert ws.state_path.read_text(encoding="utf-8") == orig_workflow


@pytest.mark.parametrize("bad_run_id", ["CON", "NUL", "COM1", "LPT1.run", "run."])
def test_batch_rejects_windows_reserved_and_trailing_dot_run_ids_v21_014(
    tmp_path: Path,
    bad_run_id: str,
) -> None:
    ws = _make_populated_workspace(tmp_path)
    spec = BatchSpec(
        batch_name="win-run-id",
        steps=[BatchStepSpec(step_id="idx", kind="rebuild_index")],
    )
    with pytest.raises(InvalidRunIdError):
        run_batch(ws, spec, run_id=bad_run_id)


def test_batch_provenance_sha_matches_disk_and_resume_detects_tamper_and_mutation_v21_034(
    tmp_path: Path,
) -> None:
    ws = _make_populated_workspace(tmp_path)

    # 1. Provenance output_sha256 MUST exactly equal sha256_file(checkpoint_path)
    spec_ok = BatchSpec(
        batch_name="sha-exact",
        steps=[
            BatchStepSpec(step_id="gates", kind="check_gates"),
            BatchStepSpec(step_id="bib", kind="export_bib"),
        ],
    )
    state_ok = run_batch(ws, spec_ok, run_id="sha-001")
    assert state_ok.status == "passed"
    assert state_ok.workspace_fingerprint_sha256 is not None
    cp_path = checkpoint_path_for(ws, "sha-001")
    events = load_events(ws)
    prov_ev = next(e for e in events if e.prov_id == state_ok.provenance_event_id)
    assert prov_ev.output_sha256 == sha256_file(cp_path)

    # 2. Tampering checkpoint status='passed' on a failed check_gates MUST force re-execution
    ws_tamper = _make_populated_workspace(tmp_path, name="tamper-ws")
    cat = ws_tamper.load_catalog()
    cat.sources.append(
        _make_source(
            source_id="src-tamper-ret",
            citekey="RetTamper2024",
            tier=EvidenceTier.RETRACTED_BLOCKED,
            ver_status=VerificationStatus.RETRACTED_BLOCKED,
            retraction_status="retracted",
        )
    )
    ws_tamper.save_catalog(cat)
    spec_tamper = BatchSpec(
        batch_name="tamper-gates",
        steps=[
            BatchStepSpec(step_id="gates", kind="check_gates"),
            BatchStepSpec(step_id="bib", kind="export_bib"),
        ],
    )
    failed_run = run_batch(ws_tamper, spec_tamper, run_id="tamper-001")
    assert failed_run.status == "failed"
    assert failed_run.steps[0].status == "failed"

    # Attacker edits checkpoint JSON to claim check_gates passed!
    tamper_cp = checkpoint_path_for(ws_tamper, "tamper-001")
    raw_cp = json.loads(tamper_cp.read_text(encoding="utf-8"))
    raw_cp["steps"][0]["status"] = "passed"
    raw_cp["steps"][0]["exit_code"] = 0
    raw_cp["steps"][0]["error"] = None
    write_json(tamper_cp, raw_cp)

    resumed_tamper = run_batch(ws_tamper, spec_tamper, run_id="tamper-001", resume=True)
    assert resumed_tamper.status == "failed"
    assert resumed_tamper.exit_code == int(ExitCode.GATE_BLOCKED)
    assert "gates" not in resumed_tamper.resumed_step_ids
    assert resumed_tamper.steps[0].status == "failed"

    # 3. Mutating catalog AFTER check_gates passed MUST force re-execution of check_gates on resume
    ws_mut = _make_populated_workspace(tmp_path, name="mut-ws")
    write_text_utf8(ws_mut.outputs_dir / "leak.md", "Email: author@example.edu\n")
    spec_mut = BatchSpec(
        batch_name="mut-gates",
        steps=[
            BatchStepSpec(step_id="gates", kind="check_gates"),
            BatchStepSpec(step_id="priv", kind="check_privacy"),
        ],
    )
    run_1 = run_batch(ws_mut, spec_mut, run_id="mut-001")
    assert run_1.steps[0].status == "passed"
    assert run_1.steps[1].status == "failed"

    # Remove privacy leak BUT inject retracted source into catalog before resuming
    (ws_mut.outputs_dir / "leak.md").unlink()
    mut_cat = ws_mut.load_catalog()
    mut_cat.sources.append(
        _make_source(
            source_id="src-late-ret",
            citekey="LateRet2024",
            tier=EvidenceTier.RETRACTED_BLOCKED,
            ver_status=VerificationStatus.RETRACTED_BLOCKED,
            retraction_status="retracted",
        )
    )
    ws_mut.save_catalog(mut_cat)

    run_2 = run_batch(ws_mut, spec_mut, run_id="mut-001", resume=True)
    assert "gates" not in run_2.resumed_step_ids
    assert run_2.status == "failed"
    assert run_2.steps[0].status == "failed"


def test_batch_symlink_skip_yaml_size_cap_and_explicit_workspace_override_v21_034(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws_a = _make_populated_workspace(tmp_path, name="ws-a")
    ws_b = _make_populated_workspace(tmp_path, name="ws-b")

    # 1. 2 MiB spec size cap (AUD-054)
    huge_spec = tmp_path / "huge.yaml"
    huge_spec.write_bytes(b"schema_version: '2.0.0'\n# " + (b"x" * (2 * 1024 * 1024 + 64)))
    with pytest.raises(ValueError, match="maximum allowed size"):
        load_batch_spec(huge_spec)

    # 2. Explicit --workspace overrides spec.workspace_path
    spec_file = tmp_path / "override.json"
    write_json(
        spec_file,
        {
            "schema_version": "2.0.0",
            "batch_name": "override-ws",
            "workspace_path": str(ws_b.root),
            "steps": [{"step_id": "idx", "kind": "rebuild_index"}],
        },
    )
    code, env = _run_cli_json(
        capsys,
        [
            "batch",
            "run",
            "--spec",
            str(spec_file),
            "--run-id",
            "ovr-001",
            "--workspace",
            str(ws_a.root),
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert env["ok"] is True
    assert checkpoint_path_for(ws_a, "ovr-001").is_file()
    assert not checkpoint_path_for(ws_b, "ovr-001").exists()

    # 3. list_batch_runs skips symlink checkpoints & load_batch_run rejects symlinks
    target_cp = checkpoint_path_for(ws_a, "ovr-001").resolve()
    orig_is_symlink = Path.is_symlink

    def _fake_is_symlink(self: Path) -> bool:
        if self.resolve() == target_cp:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    assert list_batch_runs(ws_a) == []
    with pytest.raises(batch_runner_mod.BatchRunnerError, match="Symlink"):
        load_batch_run(ws_a, "ovr-001")


def test_batch_transient_http_429_503_partial_failure_recovery_xmod_07(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_populated_workspace(tmp_path)
    spec = BatchSpec(
        batch_name="transient-recovery",
        fail_fast=True,
        steps=[
            BatchStepSpec(step_id="idx", kind="rebuild_index"),
            BatchStepSpec(step_id="ver", kind="verify_catalog", params={"recheck": True}),
            BatchStepSpec(step_id="bib", kind="export_bib"),
        ],
    )

    real_verify = batch_runner_mod.verify_catalog
    calls = 0

    def _flaky_verify(workspace: Workspace, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return types.SimpleNamespace(
                ok=False,
                exit_code=ExitCode.TRANSIENT_ERROR,
                total_sources=3,
                tier_counts={"L1_FULLTEXT_SPAN": 1},
                blocked_source_ids=[],
                retracted_source_ids=[],
                unverified_source_ids=[],
                transient_error_source_ids=["src-cohen-1960"],
                strict_violation_source_ids=[],
                gate_status=types.SimpleNamespace(value="fail"),
                provenance_event_id=None,
                errors=[types.SimpleNamespace(message="Upstream HTTP 503 / 429 rate limited")],
            )
        return real_verify(workspace, offline=True)

    monkeypatch.setattr(batch_runner_mod, "verify_catalog", _flaky_verify)

    first = run_batch(ws, spec, run_id="transient-001")
    assert first.status == "failed"
    assert first.steps[0].status == "passed"
    assert first.steps[1].status == "failed"
    assert first.steps[1].exit_code == int(ExitCode.TRANSIENT_ERROR)
    assert first.steps[2].status == "skipped"

    resumed = run_batch(ws, spec, run_id="transient-001", resume=True)
    assert resumed.status == "passed"
    assert resumed.exit_code == int(ExitCode.OK)
    assert resumed.resumed_step_ids == ["idx"]
    assert all(s.status == "passed" for s in resumed.steps)
