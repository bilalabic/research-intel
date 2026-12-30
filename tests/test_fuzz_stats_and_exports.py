"""Deterministic fixed-seed pure-pytest fuzz suite for Wave B (V21-048).

Covers:
    FUZZ-08 (seed 220908): ``export/stats_extended.py`` finiteness, bounds, invariance, symmetry
    FUZZ-09 (seed 220909): ``export/stats.py`` bounds, Holm monotonicity, kappa/association guards
    FUZZ-11 (seed 220911): ``export/bib_csl.py`` brace balance & round-trip + ``md_to_docx.py`` /
                           ``docx_writer.py`` table/frontmatter/inline fuzzing
    FUZZ-13 (seed 220913): ``export/xlsx_matrix.py`` formula neutralization + ``interop/zotero.py``
                           SSRF strictness + ``audit/stats_integrity.py`` adversarial / ReDoS fuzz
    FUZZ-14 (seed 220914): ``export/meta_analysis.py`` finiteness, bounds, mKH truncation,
                           shift/negation/permutation invariance, and binary zero-cell fuzz
"""

from __future__ import annotations

import json
import math
import random
import time
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from docx import Document

from research_intel.audit.stats_integrity import (
    audit_text,
    grim_check,
    grimmer_check,
    parse_number,
    parse_pipe_tables,
    split_f_df,
)
from research_intel.discovery.orchestrator import _parse_bibtex
from research_intel.export.bib_csl import _bib_escape, to_bibtex_entry
from research_intel.export.docx_writer import add_inline_runs, coerce_tabular
from research_intel.export.md_to_docx import (
    _parse_pipe_table_block,
    build_docx,
    parse_frontmatter,
)
from research_intel.export.meta_analysis import run_meta_analysis
from research_intel.export.stats import (
    association_test,
    cohen_kappa,
    holm,
    mcnemar_test,
    prf1,
    wilson_ci,
)
from research_intel.export.stats_extended import (
    anova_oneway,
    cronbach_alpha,
    kruskal_wallis,
    mann_whitney_u,
    power_two_sample_t,
    t_test_two_sample,
)
from research_intel.export.xlsx_matrix import _safe_excel_cell, export_matrix_xlsx
from research_intel.interop.zotero import ZoteroSecurityError, validate_zotero_url
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.common import EvidenceTier, VerificationStatus
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan


def _assert_rfc8259_json(obj: Any) -> None:
    dumped = json.dumps(obj, allow_nan=False)
    assert "NaN" not in dumped and "Infinity" not in dumped


# ---------------------------------------------------------------------------
# FUZZ-08: export/stats_extended.py (seed 220908)
# ---------------------------------------------------------------------------


def test_fuzz_08_stats_extended_invariants_and_boundaries() -> None:
    rng = random.Random(220908)

    # Adversarial / degenerate boundaries must stay RFC-8259 finite
    for res in (
        kruskal_wallis([1, 1, 1], [1, 1, 1]),
        mann_whitney_u([1, 1, 1], [1, 1, 1]),
        t_test_two_sample([1, 1, 1], [2, 2, 2]),
        t_test_two_sample([1e155, 2e155, 3e155], [1e155, 2e155, 4e155]),
        anova_oneway([1, 1], [2, 2]),
        t_test_two_sample([1e-308, 2e-308, 3e-308], [2e-308, 3e-308, 4e-308]),
    ):
        _assert_rfc8259_json(res)
        assert 0.0 <= res["p"] <= 1.0

    # Reject NaN / Inf cleanly
    for bad in ([1.0, float("nan"), 3.0], [1.0, float("inf"), 3.0], [1.0, float("-inf"), 3.0]):
        with pytest.raises(ValueError):
            t_test_two_sample(bad, [1.0, 2.0, 3.0])
        with pytest.raises(ValueError):
            mann_whitney_u(bad, [1.0, 2.0, 3.0])
        with pytest.raises(ValueError):
            anova_oneway(bad, [1.0, 2.0, 3.0])
        with pytest.raises(ValueError):
            kruskal_wallis(bad, [1.0, 2.0, 3.0])

    # Randomized property loop: finiteness, bounds, shift/scale invariance, symmetry
    for _ in range(120):
        n1 = rng.randint(3, 18)
        n2 = rng.randint(3, 18)
        a = [rng.uniform(-50.0, 50.0) for _ in range(n1)]
        b = [rng.uniform(-50.0, 50.0) for _ in range(n2)]
        equal_var = rng.choice([True, False])

        res_ab = t_test_two_sample(a, b, equal_var=equal_var)
        res_ba = t_test_two_sample(b, a, equal_var=equal_var)
        _assert_rfc8259_json(res_ab)
        assert 0.0 <= res_ab["p"] <= 1.0
        if res_ab["ci_low"] is not None and res_ab["ci_high"] is not None:
            assert res_ab["ci_low"] <= res_ab["mean_diff"] <= res_ab["ci_high"]
        assert math.isclose(res_ab["p"], res_ba["p"], rel_tol=1e-9, abs_tol=1e-12)
        if res_ab["statistic"] is not None and res_ba["statistic"] is not None:
            assert math.isclose(
                res_ab["statistic"], -res_ba["statistic"], rel_tol=1e-9, abs_tol=1e-9
            )

        shift = rng.uniform(-1000.0, 1000.0)
        scale = rng.uniform(0.1, 100.0)
        res_shift = t_test_two_sample(
            [x + shift for x in a], [y + shift for y in b], equal_var=equal_var
        )
        res_scale = t_test_two_sample(
            [x * scale for x in a], [y * scale for y in b], equal_var=equal_var
        )
        assert math.isclose(res_ab["p"], res_shift["p"], rel_tol=1e-7, abs_tol=1e-9)
        assert math.isclose(res_ab["p"], res_scale["p"], rel_tol=1e-7, abs_tol=1e-9)

        mw = mann_whitney_u(a, b)
        _assert_rfc8259_json(mw)
        assert 0.0 <= mw["p"] <= 1.0

        c = [rng.uniform(-50.0, 50.0) for _ in range(rng.randint(3, 12))]
        an = anova_oneway(a, b, c)
        kw = kruskal_wallis(a, b, c)
        _assert_rfc8259_json(an)
        _assert_rfc8259_json(kw)
        assert 0.0 <= an["p"] <= 1.0 and 0.0 <= kw["p"] <= 1.0

    # Cronbach alpha & power_two_sample_t
    for _ in range(40):
        rows = rng.randint(4, 15)
        cols = rng.randint(2, 6)
        base = [rng.uniform(1.0, 5.0) for _ in range(rows)]
        mat = [[base[i] + rng.uniform(-0.5, 0.5) for _ in range(cols)] for i in range(rows)]
        al = cronbach_alpha(mat)
        _assert_rfc8259_json(al)
        assert al["ci_low"] <= al["alpha"] <= al["ci_high"]

        d = rng.uniform(0.3, 1.8)
        pw = power_two_sample_t(d, alpha=0.05, power=0.80, n1=rng.randint(5, 60))
        _assert_rfc8259_json(pw)
        assert 0.0 <= pw["achieved_power"] <= 1.0


# ---------------------------------------------------------------------------
# FUZZ-09: export/stats.py (seed 220909)
# ---------------------------------------------------------------------------


def test_fuzz_09_stats_core_invariants() -> None:
    rng = random.Random(220909)

    # Boundary & invalid inputs
    for bad_ps in ([0.01, float("nan"), 0.05], [1.5, 0.01], [-0.2, 0.05], [float("inf")]):
        with pytest.raises(ValueError):
            holm(bad_ps)
    with pytest.raises(ValueError):
        cohen_kappa(["a", "b", "a"], ["a", "b", "b"], confidence=1.5)
    with pytest.raises(ValueError):
        association_test([[0, 0, 0], [5, 5, 5]])

    # Degenerate 2x2 zero marginal handled cleanly via Fisher exact
    deg = association_test([[0, 0], [5, 5]])
    _assert_rfc8259_json(deg)
    assert 0.0 <= deg["p"] <= 1.0

    assert prf1(0, 0, 0)["f1"] is None
    for k, n in ((0, 1), (1, 1), (0, 1_000_000), (1_000_000, 1_000_000)):
        prop = wilson_ci(k, n)
        assert 0.0 <= prop.low <= prop.estimate + 1e-12
        assert prop.estimate <= prop.high + 1e-12 <= 1.0 + 1e-12

    for _ in range(150):
        n = rng.randint(1, 5000)
        k = rng.randint(0, n)
        prop = wilson_ci(k, n)
        assert 0.0 <= prop.low <= prop.estimate + 1e-12
        assert prop.estimate <= prop.high + 1e-12 <= 1.0 + 1e-12

        ps = [rng.random() for _ in range(rng.randint(1, 12))]
        h = holm(ps)
        _assert_rfc8259_json(h)
        for row in h:
            assert row["p"] <= row["p_holm"] + 1e-12
            assert 0.0 <= row["p_holm"] <= 1.0
        # Order preservation
        order = sorted(range(len(ps)), key=lambda i: ps[i])
        for i1, i2 in zip(order, order[1:], strict=False):
            assert h[i1]["p_holm"] <= h[i2]["p_holm"] + 1e-12

        labels = ["A", "B", "C"]
        m_len = rng.randint(4, 30)
        la = [rng.choice(labels) for _ in range(m_len)]
        lb = [rng.choice(labels) for _ in range(m_len)]
        kp = cohen_kappa(la, lb)
        _assert_rfc8259_json(kp)
        lo, hi = kp["kappa_ci"]
        assert -1.0 <= lo <= kp["kappa"] + 1e-12 and kp["kappa"] <= hi + 1e-12 <= 1.0 + 1e-12

        tp, fp, fn = rng.randint(0, 50), rng.randint(0, 50), rng.randint(0, 50)
        pr = prf1(tp, fp, fn)
        _assert_rfc8259_json(pr)
        if pr["precision"] is not None and pr["recall"] is not None and pr["f1"] is not None:
            assert 0.0 <= pr["f1"] <= 1.0
            if pr["precision"] > 0 and pr["recall"] > 0:
                assert min(pr["precision"], pr["recall"]) - 1e-12 <= pr["f1"]
                assert pr["f1"] <= max(pr["precision"], pr["recall"]) + 1e-12

        mc = mcnemar_test(
            rng.randint(0, 40), rng.randint(0, 40), rng.randint(0, 40), rng.randint(0, 40)
        )
        _assert_rfc8259_json(mc)
        assert 0.0 <= mc["p"] <= 1.0


# ---------------------------------------------------------------------------
# FUZZ-11: export/bib_csl.py + export/md_to_docx.py & docx_writer.py (seed 220911)
# ---------------------------------------------------------------------------


def _assert_balanced_braces(text: str) -> None:
    depth = 0
    i = 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        depth += (text[i] == "{") - (text[i] == "}")
        assert depth >= 0, f"Negative brace depth in {text!r}"
        i += 1
    assert depth == 0, f"Unclosed braces in {text!r}"


def test_fuzz_11_bib_escape_roundtrip_and_md_docx(tmp_path: Path) -> None:
    rng = random.Random(220911)
    alphabet = list("abcXYZ0123 {}[]\\&%$#_~^çğıöşüÇĞİÖŞÜ\t-")

    # BibTeX escaping & round-trip
    adversarial_titles = [
        r"Title } { \textbf{x} 50% & #1_a",
        "Cost is $100 & 50% #1_test ^2 ~approx",
        "Şahin, Özgür & Işık, İrem: {Türkçe} Çalışması",
    ]
    for title in adversarial_titles:
        _assert_balanced_braces(_bib_escape(title))

    for idx in range(80):
        rand_title = (
            "".join(rng.choice(alphabet) for _ in range(rng.randint(8, 45))).strip() or "Title"
        )
        _assert_balanced_braces(_bib_escape(rand_title))
        rec = SourceRecord(
            source_id=f"src-fuzz-{idx:03d}",
            citekey=f"Fuzz{2000 + (idx % 25)}a{idx}",
            csl=CslItem(
                id=f"Fuzz{2000 + (idx % 25)}a{idx}",
                type="article-journal",
                title=rand_title,
                author=[CslAuthor(family="Şahin", given="Özgür")],
                issued=CslIssued(date_parts=[[2000 + (idx % 25)]]),
                container_title="Journal of {Fuzz} & Testing",
            ),
            identifiers=SourceIdentifiers(),
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            lifecycle_status="verified",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                reconciliation_score=0.95,
                sources_consulted=["crossref"],
            ),
            files=SourceFiles(),
        )
        bib = to_bibtex_entry(rec)
        _assert_balanced_braces(bib)
        parsed = _parse_bibtex(bib)
        assert len(parsed) == 1
        assert parsed[0]["citekey"] == rec.citekey
        assert str(parsed[0]["year"]) == str(2000 + (idx % 25))

    # md_to_docx & docx_writer fuzzing
    for idx in range(30):
        ncols = rng.randint(2, 5)
        nrows = rng.randint(1, 5)
        hdr = "| " + " | ".join(f"Col{c}" for c in range(ncols)) + " |"
        sep = "| " + " | ".join("---" for _ in range(ncols)) + " |"
        body_rows = [
            "| " + " | ".join(f"**v{r}_{c}** \\| *x*" for c in range(ncols)) + " |"
            for r in range(nrows)
        ]
        headers, rows = _parse_pipe_table_block([hdr, sep, *body_rows])
        assert len(headers) == ncols
        assert len(rows) == nrows and all(len(r) == ncols for r in rows)

        meta, rest = parse_frontmatter(
            ["---", f"title: Fuzz {idx}", "author: Şahin", "---", "", "# Heading", "Text"]
        )
        assert meta["title"] == f"Fuzz {idx}"
        assert "# Heading" in rest

        coerced_h, coerced_r = coerce_tabular((headers, rows))
        assert coerced_h == headers and len(coerced_r) == nrows

    doc = Document()
    for s in ("plain **bold** and *italic* text", "***triple***", "unclosed **bold", ""):
        p = doc.add_paragraph()
        add_inline_runs(p, s)

    md_path = tmp_path / "fuzz.md"
    out_docx = tmp_path / "fuzz.docx"
    md_path.write_text(
        "---\ntitle: Fuzz Report\n---\n\n# Giriş\n\nMetin **kalın** ve *italik*.\n\n"
        "| A | B |\n| --- | ---: |\n| 1 | 2 |\n",
        encoding="utf-8",
    )
    build_docx(md_path, out_docx, locale="tr")
    assert out_docx.is_file()
    reloaded = Document(str(out_docx))
    assert len(reloaded.tables) >= 1


# ---------------------------------------------------------------------------
# FUZZ-13: export/xlsx_matrix.py + zotero SSRF + stats_integrity adversarial (seed 220913)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://169.254.169.254:23119",
        "http://2130706433:23119",
        "http://0x7f000001:23119",
        "http://[::ffff:169.254.169.254]:23119",
        "http://localhost@evil.com:23119",
        "file:///C:/Windows/win.ini",
        "http://0.0.0.0:23119",
        "ftp://127.0.0.1:23119",
        "",
    ],
)
def test_fuzz_13_zotero_ssrf_blocks_hostile_urls(bad_url: str) -> None:
    with pytest.raises(ZoteroSecurityError):
        validate_zotero_url(bad_url)


def test_fuzz_13_xlsx_formula_neutralization_and_stats_integrity_adversarial(
    tmp_path: Path,
) -> None:
    rng = random.Random(220913)
    hostile_strings = [
        '=HYPERLINK("http://evil.invalid","click")',
        "=CMD|' /C calc'!A0",
        "+1+1",
        "-2+3",
        "@SUM(A1:A2)",
        "  =1+1",
        "\t=2+2",
    ]
    for s in hostile_strings:
        safe = _safe_excel_cell(s)
        assert isinstance(safe, str) and safe.startswith("'")

    sources = [
        SourceRecord(
            source_id=f"src-xlsx-{i:02d}",
            citekey=f"Evil2024a{i}",
            csl=CslItem(
                id=f"Evil2024a{i}",
                type="article-journal",
                title=payload,
                author=[CslAuthor(family=payload[:12], given="A.")],
                issued=CslIssued(date_parts=[[2024]]),
            ),
            identifiers=SourceIdentifiers(),
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            lifecycle_status="verified",
            verification=SourceVerification(
                status=VerificationStatus.VERIFIED,
                reconciliation_score=0.9,
                sources_consulted=["crossref"],
            ),
            files=SourceFiles(),
        )
        for i, payload in enumerate(hostile_strings)
    ]
    evidence = [
        EvidenceUnit(
            evidence_id=f"ev-xlsx-{i:02d}a",
            source_id=f"src-xlsx-{i:02d}",
            evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
            kind="quote",
            verbatim_quote=payload,
            anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
            anchor_verified=True,
        )
        for i, payload in enumerate(hostile_strings)
    ]
    xlsx_path = tmp_path / "matrix.xlsx"
    export_matrix_xlsx(xlsx_path, catalog=SourceCatalog(sources=sources), evidence=evidence)
    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                assert cell.data_type != "f", f"Executable formula leaked: {cell.value!r}"
                if isinstance(cell.value, str) and cell.value:
                    assert not cell.value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")), (
                        f"Unescaped formula prefix: {cell.value!r}"
                    )
    wb.close()

    # Adversarial / ReDoS / unicode / NaN fuzzing against audit/stats_integrity.py
    t0 = time.perf_counter()
    redos_payloads = [
        "t(" + "1" * 2000 + ") = " + "9" * 2000 + ", p = ." + "0" * 2000,
        "F(" + "1, " * 500 + "2) = 3.14, p = .05",
        "|" + " a |" * 200 + "\n|" + " --- |" * 200 + "\n|" + " 10 (50%) |" * 200,
        "M = 3.45, SD = 1.20, n = 12 " * 100,
        "\x00\uffff\u2212NaN inf -inf t(NaN)=inf, p=NaN χ²(2)=6,50, p=0,039",
    ]
    for payload in redos_payloads:
        rep = audit_text(payload, lang="auto")
        _assert_rfc8259_json(rep)

    # Randomized adversarial strings + GRIM/A-GRIMMER fuzz
    tokens = ["t(", "F(", "r(", "z=", "Q(", "χ2(", "p=", "M=", "SD=", "N=", "n=", ",", ".", ";",
              "|", "---", "%", "(", ")", " ", "\n", "0", "1", "5", "9", "-", "Bonferroni", "NaN"]
    for _ in range(80):
        blob = "".join(rng.choice(tokens) for _ in range(rng.randint(10, 90)))
        rep = audit_text(blob, lang=rng.choice(["tr", "en", "auto"]))
        _assert_rfc8259_json(rep)
        _ = parse_number(blob[:20], lang=rng.choice(["tr", "en"]))
        _ = split_f_df(blob[:25])
        _ = parse_pipe_tables(blob)

    for _ in range(100):
        n_val = rng.randint(2, 40)
        vals = [rng.randint(1, 7) for _ in range(n_val)]
        m_exact = sum(vals) / n_val
        var_exact = sum((x - m_exact) ** 2 for x in vals) / (n_val - 1)
        m_str = f"{m_exact:.2f}"
        sd_str = f"{math.sqrt(var_exact):.2f}"
        g = grim_check(m_str, n_val)
        assert g["status"] in {"consistent", "not_applicable"}
        gm = grimmer_check(m_str, sd_str, n_val)
        assert gm["status"] in {"consistent", "not_applicable"}

    assert time.perf_counter() - t0 < 5.0


# ---------------------------------------------------------------------------
# FUZZ-14: export/meta_analysis.py (seed 220914)
# ---------------------------------------------------------------------------


def test_fuzz_14_meta_analysis_invariants_and_boundaries() -> None:
    rng = random.Random(220914)

    # Degenerate boundaries must stay strictly RFC-8259 finite (no NaN / Inf)
    boundary_cases: list[tuple[list[dict[str, Any]], str]] = [
        ([{"yi": 0.0, "vi": 0.1}, {"yi": 0.0, "vi": 0.1}], "generic"),
        ([{"yi": 1.5, "vi": 0.05}, {"yi": 1.5, "vi": 0.05}, {"yi": 1.5, "vi": 0.05}], "generic"),
        ([{"yi": -2.0, "vi": 1e-8}, {"yi": 2.0, "vi": 1e4}, {"yi": 0.5, "vi": 0.1}], "generic"),
        ([{"a": 0, "b": 10, "c": 0, "d": 10}, {"a": 10, "b": 0, "c": 0, "d": 10}], "log_or"),
        ([{"a": 0, "b": 10, "c": 0, "d": 10}, {"a": 5, "b": 5, "c": 0, "d": 10}], "log_rr"),
        ([{"a": 0, "b": 10, "c": 0, "d": 10}, {"a": 0, "b": 15, "c": 0, "d": 15}], "rd"),
        ([{"r": -0.99, "n": 4}, {"r": 0.99, "n": 4}, {"r": 0.0, "n": 50}], "fisher_z"),
    ]
    for studies, measure in boundary_cases:
        for est in ("dl", "pm", "reml", "sj"):
            res = run_meta_analysis(
                studies,
                measure=measure,  # type: ignore[arg-type]
                estimator=est,  # type: ignore[arg-type]
                ci_method="mkh",
            )
            _assert_rfc8259_json(res)
            assert res["heterogeneity"]["tau2"] >= 0.0
            assert 0.0 <= res["heterogeneity"]["i2"] <= 1.0
            assert 0.0 <= res["random_effects"]["p"] <= 1.0

    # Randomized generic property loop: finiteness, bounds, mKH >= Wald SE, shift/neg/perm
    estimators = ("dl", "pm", "reml", "sj")
    for trial in range(70):
        k = rng.randint(2, 12)
        yi = [rng.uniform(-3.0, 3.0) for _ in range(k)]
        vi = [10.0 ** rng.uniform(-2.5, 0.5) for _ in range(k)]
        est = estimators[trial % 4]
        ci_method = "mkh" if trial % 2 == 0 else "wald"
        studies = [{"study_id": f"F{i}", "yi": yi[i], "vi": vi[i]} for i in range(k)]

        res = run_meta_analysis(
            studies,
            estimator=est,  # type: ignore[arg-type]
            ci_method=ci_method,  # type: ignore[arg-type]
        )
        _assert_rfc8259_json(res)

        fe = res["fixed_effect"]
        re = res["random_effects"]
        het = res["heterogeneity"]
        assert fe["ci_low"] <= fe["estimate"] <= fe["ci_high"]
        assert re["ci_low"] <= re["estimate"] <= re["ci_high"]
        assert re["mkh"]["se"] >= re["wald"]["se"] - 1e-12
        assert het["tau2"] >= 0.0
        assert het["q"] >= 0.0
        assert 0.0 <= het["p_q"] <= 1.0
        assert 0.0 <= het["i2"] <= 1.0
        assert 0.0 <= het["i2_re"] <= 1.0
        assert het["tau2_ci"][0] <= het["tau2_ci"][1] + 1e-12
        assert 0.0 <= het["i2_ci"][0] <= het["i2_ci"][1] + 1e-12 <= 1.0 + 1e-12
        assert math.isclose(
            sum(st["weight_fe"] for st in res["studies"]), 1.0, rel_tol=1e-9, abs_tol=1e-9
        )
        assert math.isclose(
            sum(st["weight_re"] for st in res["studies"]), 1.0, rel_tol=1e-9, abs_tol=1e-9
        )

        # Paule-Mandel defining equation when tau2_pm > 0
        t2_pm = het["tau2_estimators"]["pm"]
        if t2_pm > 1e-9:
            w_pm = [1.0 / (v + t2_pm) for v in vi]
            mu_pm = sum(wi * y for wi, y in zip(w_pm, yi, strict=True)) / sum(w_pm)
            q_pm = sum(wi * ((y - mu_pm) ** 2) for wi, y in zip(w_pm, yi, strict=True))
            assert math.isclose(q_pm, float(k - 1), rel_tol=1e-6, abs_tol=1e-6)

        if k >= 3:
            pi = res["prediction_interval"]
            assert pi["available"] is True
            assert pi["low"] <= re["estimate"] <= pi["high"]

        # Shift, negation, and permutation invariance on first 20 trials
        if trial < 20:
            shift = rng.uniform(-25.0, 25.0)
            res_shift = run_meta_analysis(
                [{"study_id": f"F{i}", "yi": yi[i] + shift, "vi": vi[i]} for i in range(k)],
                estimator=est,  # type: ignore[arg-type]
                ci_method=ci_method,  # type: ignore[arg-type]
                include_bias=False,
                include_influence=False,
            )
            assert math.isclose(
                res_shift["random_effects"]["estimate"],
                re["estimate"] + shift,
                rel_tol=1e-6,
                abs_tol=1e-6,
            )
            assert math.isclose(
                res_shift["heterogeneity"]["tau2"], het["tau2"], rel_tol=1e-5, abs_tol=1e-7
            )

            res_neg = run_meta_analysis(
                [{"study_id": f"F{i}", "yi": -yi[i], "vi": vi[i]} for i in range(k)],
                estimator=est,  # type: ignore[arg-type]
                ci_method=ci_method,  # type: ignore[arg-type]
                include_bias=False,
                include_influence=False,
            )
            assert math.isclose(
                res_neg["random_effects"]["estimate"], -re["estimate"], rel_tol=1e-6, abs_tol=1e-6
            )
            assert math.isclose(
                res_neg["random_effects"]["p"], re["p"], rel_tol=1e-6, abs_tol=1e-7
            )

            perm = list(studies)
            rng.shuffle(perm)
            res_perm = run_meta_analysis(
                perm,
                estimator=est,  # type: ignore[arg-type]
                ci_method=ci_method,  # type: ignore[arg-type]
                include_bias=False,
                include_influence=False,
            )
            assert math.isclose(
                res_perm["random_effects"]["estimate"], re["estimate"], rel_tol=1e-6, abs_tol=1e-6
            )
            assert math.isclose(
                res_perm["heterogeneity"]["q"], het["q"], rel_tol=1e-8, abs_tol=1e-8
            )

    # Randomized raw-arm converter fuzzing (SMD, MD, binary 2x2 with zero cells, Fisher z)
    for _ in range(25):
        k = rng.randint(3, 7)
        smd_studies = [
            {
                "study_id": f"C{i}",
                "m1": rng.uniform(-10.0, 10.0),
                "sd1": rng.uniform(0.5, 5.0),
                "n1": rng.randint(4, 50),
                "m2": rng.uniform(-10.0, 10.0),
                "sd2": rng.uniform(0.5, 5.0),
                "n2": rng.randint(4, 50),
            }
            for i in range(k)
        ]
        _assert_rfc8259_json(run_meta_analysis(smd_studies, measure="smd", estimator="reml"))
        _assert_rfc8259_json(run_meta_analysis(smd_studies, measure="md", estimator="dl"))

        bin_studies = [
            {
                "study_id": f"B{i}",
                "a": rng.randint(0, 20),
                "b": rng.randint(1, 40),
                "c": rng.randint(0, 20),
                "d": rng.randint(1, 40),
            }
            for i in range(k)
        ]
        for bin_m in ("log_or", "log_rr", "rd"):
            _assert_rfc8259_json(
                run_meta_analysis(bin_studies, measure=bin_m, estimator="pm")  # type: ignore[arg-type]
            )

        cor_studies = [
            {"study_id": f"R{i}", "r": rng.uniform(-0.92, 0.92), "n": rng.randint(6, 120)}
            for i in range(k)
        ]
        res_cor = run_meta_analysis(cor_studies, measure="fisher_z", estimator="sj")
        _assert_rfc8259_json(res_cor)
        bt_r = res_cor["random_effects"]["back_transformed"]["estimate"]
        assert -1.0 <= bt_r <= 1.0

