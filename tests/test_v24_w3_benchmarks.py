"""Wave 3C tests for offline Golden Scientific Accuracy Benchmarks (`ri eval benchmark`)."""

from __future__ import annotations

import json
import platform
from pathlib import Path
from typing import Any

import pytest

from research_intel import __version__ as ENGINE_VERSION
from research_intel.adapters.sync import find_engine_root
from research_intel.cli import cmd_eval
from research_intel.cli.app import main as cli_main
from research_intel.evals import benchmarks as bench_mod
from research_intel.evals.benchmarks import (
    BENCHMARK_SUITE_NAMES,
    BenchmarkSuiteResult,
    SuiteBenchmarkResult,
    render_benchmarks_markdown,
    run_benchmarks,
)
from research_intel.schemas.common import SCHEMA_VERSION, CliEnvelope, ExitCode

REPO_ROOT: Path = find_engine_root()


def _run_cli_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    code = cli_main(argv)
    out = capsys.readouterr().out
    payload = json.loads(out)
    CliEnvelope.model_validate(payload)
    return code, payload


@pytest.fixture(scope="module")
def full_benchmark_result() -> BenchmarkSuiteResult:
    """Execute the full 7-suite offline benchmark once for shared assertions."""
    return run_benchmarks("all")


# ---------------------------------------------------------------------------
# 1. Full 7-Suite Scientific Accuracy Verification
# ---------------------------------------------------------------------------


def test_all_seven_benchmark_suites_pass_with_scientific_thresholds(
    full_benchmark_result: BenchmarkSuiteResult,
) -> None:
    res = full_benchmark_result
    assert res.all_passed is True, [
        (s.suite, s.failures) for s in res.suites if not s.passed
    ]
    assert res.engine_version == ENGINE_VERSION
    assert res.schema_version == SCHEMA_VERSION == "2.0.0"
    assert res.python_version == platform.python_version()
    assert res.suite_filter == "all"
    assert len(res.dataset_sha256) == 64
    assert all(ch in "0123456789abcdef" for ch in res.dataset_sha256)
    assert res.duration_ms > 0.0
    assert [s.suite for s in res.suites] == list(BENCHMARK_SUITE_NAMES)

    # Strict RFC 8259 JSON serialization (zero NaN / Infinity)
    dumped = json.dumps(res.to_dict(), allow_nan=False)
    assert "NaN" not in dumped and "Infinity" not in dumped

    by_name = {s.suite: s for s in res.suites}

    # 1. metafor: Colditz BCG 13 RCTs vs R metafor <= 5e-5
    meta = by_name["metafor"]
    assert meta.passed is True
    assert meta.metrics["studies_count"] == 13
    assert meta.metrics["estimators"] == ["reml", "dl", "pm", "sj"]
    assert meta.metrics["max_abs_error"] <= 5e-5

    # 2. dedup: ASySD offline golden pairs P/R/F1 >= 0.95 & 0 distinct-DOI merges
    dedup = by_name["dedup"]
    assert dedup.passed is True
    assert dedup.metrics["precision"] >= 0.95
    assert dedup.metrics["recall"] >= 0.95
    assert dedup.metrics["f1"] >= 0.95
    assert dedup.metrics["false_merges"] == 0
    assert dedup.metrics["distinct_doi_false_merges"] == 0
    assert dedup.metrics["hard_vetoes_passed"] is True

    # 3. forensics: statcheck + GRIM + SPRITE + tortured + clean text
    forn = by_name["forensics"]
    assert forn.passed is True
    assert forn.metrics["f1"] >= 0.90
    assert forn.metrics["clean_text_fp"] == 0
    for det in ("statcheck", "grim", "sprite", "tortured_phrases", "clean_manuscript_scan"):
        assert det in forn.metrics["by_detector"]
        assert forn.metrics["by_detector"][det]["fp"] == 0

    # 4. screening: SAFE WSS@95, Recall@50%, 0 bidirectional Slot A <-> B leakage
    scr = by_name["screening"]
    assert scr.passed is True
    assert scr.metrics["wss_95"] >= 0.25
    assert scr.metrics["recall_at_50"] >= 0.90
    assert scr.metrics["slot_leakage_violations"] == 0

    # 5. pdf: 2-column XY-Cut++ + Booktabs + 3-vector prompt-injection stripping
    pdf = by_name["pdf"]
    assert pdf.passed is True
    assert pdf.metrics["layout_mode_page1"] == "xycut_multicolumn"
    assert pdf.metrics["reading_order_accuracy"] == 1.0
    assert pdf.metrics["table_strategy"] == "booktabs"
    assert pdf.metrics["table_cell_accuracy"] == 1.0
    assert pdf.metrics["hidden_text_leaks"] == 0
    assert pdf.metrics["attack_vectors_detected"] == 3
    assert pdf.metrics["positive_control_preserved"] is True
    assert pdf.metrics["anchor_accuracy"] == 1.0

    # 6. retrieval: Bilingual TR/EN FTS5 Recall@10, MRR, nDCG@10 + 0 retracted leaks
    ret = by_name["retrieval"]
    assert ret.passed is True
    assert ret.metrics["recall_at_10"] >= 0.95
    assert ret.metrics["mrr"] >= 0.90
    assert ret.metrics["ndcg_at_10"] >= 0.90
    assert ret.metrics["retracted_leaks"] == 0

    # 7. drift: Claim-Drift bilingual TR/EN pairs Precision, Recall, F1
    drift = by_name["drift"]
    assert drift.passed is True
    assert drift.metrics["precision"] >= 0.95
    assert drift.metrics["recall"] >= 0.90
    assert drift.metrics["f1"] >= 0.92
    assert drift.metrics["fp"] == 0


# ---------------------------------------------------------------------------
# 2. Determinism, Single-Suite Filtering, and Error Handling
# ---------------------------------------------------------------------------


def test_dataset_sha256_is_deterministic_across_repeated_runs(
    full_benchmark_result: BenchmarkSuiteResult,
) -> None:
    run_a = run_benchmarks("metafor")
    run_b = run_benchmarks("metafor")
    assert run_a.dataset_sha256 == run_b.dataset_sha256
    assert run_a.suites[0].dataset_sha256 == run_b.suites[0].dataset_sha256

    # Single-suite dataset hashes match the per-suite hashes from the full run
    full_by_name = {s.suite: s.dataset_sha256 for s in full_benchmark_result.suites}
    for suite_name in ("metafor", "dedup", "forensics", "pdf"):
        single = run_benchmarks(suite_name)
        assert len(single.suites) == 1
        assert single.suites[0].suite == suite_name
        assert single.suites[0].passed is True
        assert single.suites[0].dataset_sha256 == full_by_name[suite_name]


def test_unknown_suite_raises_value_error_and_lazy_constants_match() -> None:
    assert cmd_eval._BENCHMARK_SUITES == ("all", *BENCHMARK_SUITE_NAMES)
    with pytest.raises(ValueError, match="Unknown benchmark suite"):
        run_benchmarks("nonexistent_suite")


# ---------------------------------------------------------------------------
# 3. Markdown Renderer & CLI Contract (--format, --out, --strict)
# ---------------------------------------------------------------------------


def test_render_benchmarks_markdown_structure_and_dict_parity(
    full_benchmark_result: BenchmarkSuiteResult,
) -> None:
    md_from_dc = render_benchmarks_markdown(full_benchmark_result)
    md_from_dict = render_benchmarks_markdown(full_benchmark_result.to_dict())
    assert md_from_dc == md_from_dict
    assert "\r\n" not in md_from_dc
    assert md_from_dc.endswith("\n")
    assert "# Scientific Accuracy Benchmarks (`research-intel`)" in md_from_dc
    assert full_benchmark_result.dataset_sha256 in md_from_dc
    assert "## Summary Scorecard" in md_from_dc
    assert "## Reproducibility" in md_from_dc
    for name in BENCHMARK_SUITE_NAMES:
        assert f"| `{name}` |" in md_from_dc


def test_cli_benchmark_json_markdown_out_and_strict_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Passing JSON run + --out file write + --strict -> ExitCode.OK (0)
    json_out = tmp_path / "bench_metafor.json"
    code, env = _run_cli_json(
        capsys,
        [
            "eval",
            "benchmark",
            "--suite",
            "metafor",
            "--format",
            "json",
            "--out",
            str(json_out),
            "--strict",
            "--json",
        ],
    )
    assert code == int(ExitCode.OK)
    assert env["ok"] is True
    assert env["data"]["all_passed"] is True
    assert env["data"]["output_path"] == str(json_out.resolve())
    assert json_out.is_file()
    saved_json = json.loads(json_out.read_text(encoding="utf-8"))
    assert saved_json["all_passed"] is True
    assert "output_path" not in saved_json
    assert saved_json["suites"][0]["suite"] == "metafor"

    # 2. Markdown mode without --json prints raw Markdown & writes pure UTF-8 LF file
    md_out = tmp_path / "bench_dedup.md"
    code_md = cli_main(
        [
            "eval",
            "benchmark",
            "--suite",
            "dedup",
            "--format",
            "markdown",
            "--out",
            str(md_out),
            "--strict",
        ]
    )
    captured_md = capsys.readouterr()
    assert code_md == int(ExitCode.OK)
    assert captured_md.out.startswith("# Scientific Accuracy Benchmarks")
    assert md_out.is_file()
    md_bytes = md_out.read_bytes()
    assert not md_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in md_bytes
    assert "| `dedup` |" in md_bytes.decode("utf-8")

    # 3. Markdown mode WITH --json writes Markdown file & emits CliEnvelope JSON on stdout
    md_out_json = tmp_path / "bench_dedup_json.md"
    code_mj, env_mj = _run_cli_json(
        capsys,
        [
            "eval",
            "benchmark",
            "--suite",
            "dedup",
            "--format",
            "markdown",
            "--out",
            str(md_out_json),
            "--json",
        ],
    )
    assert code_mj == int(ExitCode.OK)
    assert env_mj["data"]["format"] == "markdown"
    assert env_mj["data"]["markdown"].startswith("# Scientific Accuracy Benchmarks")
    assert md_out_json.read_text(encoding="utf-8") == env_mj["data"]["markdown"]

    # 4. Simulated failing suite: non-strict -> ExitCode.OK (0) with warning;
    #    --strict -> ExitCode.GATE_BLOCKED (4) with BENCHMARK_THRESHOLD_FAILED error!
    failing_result = BenchmarkSuiteResult(
        engine_version=ENGINE_VERSION,
        schema_version=SCHEMA_VERSION,
        python_version=platform.python_version(),
        suite_filter="metafor",
        dataset_sha256="a" * 64,
        duration_ms=12.34,
        all_passed=False,
        suites=[
            SuiteBenchmarkResult(
                suite="metafor",
                title="Synthetic Failing Suite",
                passed=False,
                duration_ms=12.34,
                dataset_sha256="b" * 64,
                summary="max_abs_error=1.00e-03 > 5e-05",
                metrics={"max_abs_error": 1e-3},
                thresholds={"max_abs_error_lte": 5e-5},
                failures=["max_abs_error=1.000e-03 exceeded 5.0e-05"],
                methodology="Synthetic failure test.",
            )
        ],
    )
    monkeypatch.setattr(bench_mod, "run_benchmarks", lambda suite="all": failing_result)

    rc_warn, env_warn = _run_cli_json(capsys, ["eval", "benchmark", "--suite", "metafor", "--json"])
    assert rc_warn == int(ExitCode.OK)
    assert env_warn["ok"] is True
    assert env_warn["data"]["all_passed"] is False
    assert any(w["code"] == "BENCHMARK_THRESHOLD_FAILED" for w in env_warn["warnings"])
    assert env_warn["errors"] == []

    rc_strict, env_strict = _run_cli_json(
        capsys, ["eval", "benchmark", "--suite", "metafor", "--strict", "--json"]
    )
    assert rc_strict == int(ExitCode.GATE_BLOCKED)
    assert env_strict["ok"] is False
    assert env_strict["data"]["all_passed"] is False
    assert any(e["code"] == "BENCHMARK_THRESHOLD_FAILED" for e in env_strict["errors"])


def test_cli_benchmark_unknown_suite_returns_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc, env = _run_cli_json(capsys, ["eval", "benchmark", "--suite", "invalid-suite", "--json"])
    assert rc == int(ExitCode.USAGE_ERROR)
    assert env["ok"] is False


# ---------------------------------------------------------------------------
# 4. Live Generated docs/BENCHMARKS.md Verification
# ---------------------------------------------------------------------------


def test_docs_benchmarks_md_exists_and_matches_live_dataset_sha256(
    full_benchmark_result: BenchmarkSuiteResult,
) -> None:
    doc_path = REPO_ROOT / "docs" / "BENCHMARKS.md"
    assert doc_path.is_file(), "docs/BENCHMARKS.md must be generated by ri eval benchmark"
    raw = doc_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "docs/BENCHMARKS.md must have no UTF-8 BOM"
    assert b"\r\n" not in raw, "docs/BENCHMARKS.md must use LF line endings"
    text = raw.decode("utf-8")
    assert full_benchmark_result.dataset_sha256 in text
    assert "**PASS** (`7/7` suites passed)" in text
    for name in BENCHMARK_SUITE_NAMES:
        assert f"| `{name}` |" in text
