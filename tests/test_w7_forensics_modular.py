"""Wave 7 Modular Forensics Regression & Facade Identity Test Suite.

Verifies clean decomposition of ``research_intel.audit.forensics_extra`` into:
- ``research_intel.audit.forensics_tortured`` (Cabanac et al. 2021 tortured phrases)
- ``research_intel.audit.forensics_numeric`` (DEBIT, Bhatia-Davis, Group-t, ANCHOR,
  duplicate summary stats, shared exact Decimal/table helpers)
- ``research_intel.audit.forensics_sprite_port`` (seeded NumPy SPRITE,
  Carlisle-Stouffer, PORT correlation-matrix PSD & Cauchy-Schwarz checks)

Enforces:
1. 100% identity parity (``is``) between direct sub-module exports and ``forensics_extra``
   facade re-exports (both public ``__all__`` and private ``_...`` helpers).
2. Permanence of modularization (``forensics_extra.py < 1,000`` LOC).
3. Zero circular imports across the 4 forensics modules (strict DAG) and pure UTF-8 LF hygiene.
4. Functional equivalence smoke tests via both direct sub-module imports and facade.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

import research_intel.audit.forensics_extra as forensics_extra
import research_intel.audit.forensics_numeric as forensics_numeric
import research_intel.audit.forensics_sprite_port as forensics_sprite_port
import research_intel.audit.forensics_tortured as forensics_tortured
from research_intel.audit.forensics_extra import (
    audit_forensics_payload,
)
from research_intel.audit.forensics_numeric import (
    FORENSICS_CHECKS,
    FORENSICS_REMEDIATION,
    anchor_variance_check,
    bhatia_davis_check,
    contingency_2x2_check,
    debit_check,
    group_f_recalc_check,
    group_t_recalc_check,
    regression_table_check,
    scan_anchor_tables,
    scan_bhatia_davis_text,
    scan_contingency_2x2_tables,
    scan_debit_text,
    scan_duplicate_summary_tuples,
    scan_group_f_text,
    scan_group_t_text,
    scan_regression_tables,
)
from research_intel.audit.forensics_sprite_port import (
    CARLISLE_CORRELATION_CAVEAT,
    Z_CURVE_LOW_K_ADVISORY,
    CarlisleStoufferResult,
    PortMatrixResult,
    SpriteResult,
    ZCurveResult,
    carlisle_stouffer_check,
    port_matrix_check,
    scan_carlisle_stouffer_tables,
    scan_port_tables,
    scan_sprite_text,
    scan_z_curve_results,
    sprite_check,
    z_curve_check,
)
from research_intel.audit.forensics_tortured import (
    TORTURED_PHRASES_LEXICON,
    scan_tortured_phrases,
)

AUDIT_DIR = Path(forensics_extra.__file__).resolve().parent


def _ast_defined_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id != "__all__":
                    names.add(tgt.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id != "__all__":
                names.add(node.target.id)
    return names


def _audit_internal_imports(path: Path) -> set[str]:
    """Return sibling ``forensics_*`` module basenames imported by ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    siblings = {
        "forensics_extra",
        "forensics_numeric",
        "forensics_tortured",
        "forensics_sprite_port",
    }
    deps: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            tail = node.module.rsplit(".", 1)[-1]
            if tail in siblings:
                deps.add(tail)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                tail = alias.name.rsplit(".", 1)[-1]
                if tail in siblings:
                    deps.add(tail)
    return deps


# ---------------------------------------------------------------------------
# 1. Modularization Permanence, UTF-8 LF Hygiene & Zero-Cycle DAG Guard
# ---------------------------------------------------------------------------


def test_forensics_extra_facade_loc_budget_and_utf8_lf_hygiene() -> None:
    facade_path = AUDIT_DIR / "forensics_extra.py"
    facade_lines = facade_path.read_text(encoding="utf-8").splitlines()
    assert len(facade_lines) < 1000, (
        f"forensics_extra.py must stay a lean facade (< 1,000 LOC); got {len(facade_lines)}"
    )

    for fname in (
        "forensics_extra.py",
        "forensics_numeric.py",
        "forensics_tortured.py",
        "forensics_sprite_port.py",
    ):
        raw = (AUDIT_DIR / fname).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{fname} must not have UTF-8 BOM"
        assert b"\r" not in raw, f"{fname} must use LF line endings only"
        raw.decode("utf-8")


def test_forensics_submodule_import_dag_has_zero_cycles() -> None:
    num_deps = _audit_internal_imports(AUDIT_DIR / "forensics_numeric.py")
    tor_deps = _audit_internal_imports(AUDIT_DIR / "forensics_tortured.py")
    sp_deps = _audit_internal_imports(AUDIT_DIR / "forensics_sprite_port.py")
    ext_deps = _audit_internal_imports(AUDIT_DIR / "forensics_extra.py")

    assert num_deps == set(), f"forensics_numeric must be a leaf module; imports {num_deps}"
    assert tor_deps == {"forensics_numeric"}, (
        f"forensics_tortured must only import forensics_numeric; got {tor_deps}"
    )
    assert sp_deps == {"forensics_numeric"}, (
        f"forensics_sprite_port must only import forensics_numeric; got {sp_deps}"
    )
    assert ext_deps == {
        "forensics_numeric",
        "forensics_tortured",
        "forensics_sprite_port",
    }


# ---------------------------------------------------------------------------
# 2. 100% Identity-Match (``is``) Between Sub-Modules and Facade
# ---------------------------------------------------------------------------


def test_public_direct_imports_identity_match_facade() -> None:
    # Tortured phrases
    assert TORTURED_PHRASES_LEXICON is forensics_extra.TORTURED_PHRASES_LEXICON
    assert scan_tortured_phrases is forensics_extra.scan_tortured_phrases

    # Numeric forensics
    assert FORENSICS_CHECKS is forensics_extra.FORENSICS_CHECKS
    assert FORENSICS_REMEDIATION is forensics_extra.FORENSICS_REMEDIATION
    assert debit_check is forensics_extra.debit_check
    assert bhatia_davis_check is forensics_extra.bhatia_davis_check
    assert group_t_recalc_check is forensics_extra.group_t_recalc_check
    assert group_f_recalc_check is forensics_extra.group_f_recalc_check
    assert regression_table_check is forensics_extra.regression_table_check
    assert contingency_2x2_check is forensics_extra.contingency_2x2_check
    assert anchor_variance_check is forensics_extra.anchor_variance_check
    assert scan_duplicate_summary_tuples is forensics_extra.scan_duplicate_summary_tuples
    assert scan_debit_text is forensics_extra.scan_debit_text
    assert scan_bhatia_davis_text is forensics_extra.scan_bhatia_davis_text
    assert scan_group_t_text is forensics_extra.scan_group_t_text
    assert scan_group_f_text is forensics_extra.scan_group_f_text
    assert scan_regression_tables is forensics_extra.scan_regression_tables
    assert scan_contingency_2x2_tables is forensics_extra.scan_contingency_2x2_tables
    assert scan_anchor_tables is forensics_extra.scan_anchor_tables

    # SPRITE, Carlisle-Stouffer, PORT & Z-Curve 2.0
    assert CARLISLE_CORRELATION_CAVEAT is forensics_extra.CARLISLE_CORRELATION_CAVEAT
    assert Z_CURVE_LOW_K_ADVISORY is forensics_extra.Z_CURVE_LOW_K_ADVISORY
    assert SpriteResult is forensics_extra.SpriteResult
    assert CarlisleStoufferResult is forensics_extra.CarlisleStoufferResult
    assert PortMatrixResult is forensics_extra.PortMatrixResult
    assert ZCurveResult is forensics_extra.ZCurveResult
    assert sprite_check is forensics_extra.sprite_check
    assert carlisle_stouffer_check is forensics_extra.carlisle_stouffer_check
    assert port_matrix_check is forensics_extra.port_matrix_check
    assert z_curve_check is forensics_extra.z_curve_check
    assert scan_sprite_text is forensics_extra.scan_sprite_text
    assert scan_port_tables is forensics_extra.scan_port_tables
    assert scan_carlisle_stouffer_tables is forensics_extra.scan_carlisle_stouffer_tables
    assert scan_z_curve_results is forensics_extra.scan_z_curve_results


def test_all_defined_public_and_private_symbols_reexported_identically() -> None:
    expected_all = {
        "CARLISLE_CORRELATION_CAVEAT",
        "FORENSICS_CHECKS",
        "FORENSICS_REMEDIATION",
        "TORTURED_PHRASES_LEXICON",
        "Z_CURVE_LOW_K_ADVISORY",
        "CarlisleStoufferResult",
        "PortMatrixResult",
        "SpriteResult",
        "ZCurveResult",
        "anchor_variance_check",
        "audit_forensics_payload",
        "bhatia_davis_check",
        "carlisle_stouffer_check",
        "contingency_2x2_check",
        "debit_check",
        "group_f_recalc_check",
        "group_t_recalc_check",
        "port_matrix_check",
        "regression_table_check",
        "scan_anchor_tables",
        "scan_bhatia_davis_text",
        "scan_carlisle_stouffer_tables",
        "scan_contingency_2x2_tables",
        "scan_debit_text",
        "scan_duplicate_summary_tuples",
        "scan_group_f_text",
        "scan_group_t_text",
        "scan_port_tables",
        "scan_regression_tables",
        "scan_sprite_text",
        "scan_tortured_phrases",
        "scan_z_curve_results",
        "sprite_check",
        "z_curve_check",
    }
    assert set(forensics_extra.__all__) == expected_all

    submodules: tuple[tuple[str, ModuleType], ...] = (
        ("forensics_numeric.py", forensics_numeric),
        ("forensics_tortured.py", forensics_tortured),
        ("forensics_sprite_port.py", forensics_sprite_port),
    )
    for fname, submod in submodules:
        defined = _ast_defined_names(AUDIT_DIR / fname)
        assert defined, f"Expected symbols in {fname}"
        for sym in sorted(defined):
            assert hasattr(forensics_extra, sym), (
                f"forensics_extra facade is missing symbol {sym!r} from {fname}"
            )
            assert getattr(forensics_extra, sym) is getattr(submod, sym), (
                f"Facade re-export forensics_extra.{sym} does not identity-match {fname}.{sym}"
            )


def test_lazy_cache_globals_track_forensics_numeric_live_after_init() -> None:
    """Calling _numpy() and _scipy_stats() first must keep facade re-exports live-identical."""
    np_mod = forensics_numeric._numpy()
    scipy_stats_mod = forensics_numeric._scipy_stats()
    assert np_mod is not None
    assert scipy_stats_mod is not None
    assert forensics_extra._NUMPY is forensics_numeric._NUMPY
    assert forensics_extra._NUMPY is np_mod
    assert forensics_extra._SCIPY_STATS is forensics_numeric._SCIPY_STATS
    assert forensics_extra._SCIPY_STATS is scipy_stats_mod
    assert "_NUMPY" in dir(forensics_extra)
    assert "_SCIPY_STATS" in dir(forensics_extra)
    with pytest.raises(AttributeError):
        _ = forensics_extra._DOES_NOT_EXIST_IN_FACADE


# ---------------------------------------------------------------------------
# 3. Functional Smoke Tests (Direct Sub-Module Imports & Facade Parity)
# ---------------------------------------------------------------------------


def test_smoke_tortured_phrases_direct_and_facade() -> None:
    sample = (
        "We trained a profound learning model using counterfeit consciousness "
        "and a bolster vector machine.\n"
        "```python\n"
        "# irregular woodland inside code fence must be ignored\n"
        "```\n"
    )
    direct = scan_tortured_phrases(sample, doc="paper.md")
    via_facade = forensics_extra.scan_tortured_phrases(sample, doc="paper.md")
    assert direct == via_facade
    phrases = {f["details"]["phrase"] for f in direct}
    assert phrases == {
        "profound learning",
        "counterfeit consciousness",
        "bolster vector machine",
    }
    assert all(f["code"] == "FORENSICS_TORTURED_PHRASE" for f in direct)

    clean = "We trained a deep learning model using artificial intelligence and random forest."
    assert scan_tortured_phrases(clean) == []


def test_smoke_numeric_debit_bhatia_group_t_anchor_duplicate_direct_and_facade() -> None:
    # DEBIT
    d_ok = debit_check("0.50", "0.53", 10)
    assert d_ok == forensics_extra.debit_check("0.50", "0.53", 10)
    assert d_ok["status"] == "consistent"
    assert d_ok["consistent"] is True

    d_pop = debit_check("0.50", "0.50", 10)
    assert d_pop["status"] == "population_sd_suspected"
    assert d_pop["consistent"] is False

    # Bhatia-Davis
    bd_ok = bhatia_davis_check("3.00", "1.50", 20, 1, 5)
    bd_bad = bhatia_davis_check("3.00", "2.50", 20, 1, 5)
    assert bd_ok == forensics_extra.bhatia_davis_check("3.00", "1.50", 20, 1, 5)
    assert bd_ok["consistent"] is True
    assert bd_bad["consistent"] is False

    # Group-t + SD-vs-SE probe
    gt_ok = group_t_recalc_check(25, "12.00", "2.00", 25, "10.00", "2.00", "3.54")
    assert gt_ok == forensics_extra.group_t_recalc_check(
        25, "12.00", "2.00", 25, "10.00", "2.00", "3.54"
    )
    assert gt_ok["status"] == "consistent"

    # ANCHOR
    subgroups = [(20, "10.00", "2.00"), (20, "14.00", "2.00")]
    anc_ok = anchor_variance_check(subgroups, 40, "12.00", "2.84")
    anc_bad = anchor_variance_check(subgroups, 40, "12.00", "2.00")
    assert anc_ok == forensics_extra.anchor_variance_check(subgroups, 40, "12.00", "2.84")
    assert anc_ok["consistent"] is True
    assert anc_bad["consistent"] is False
    assert anc_bad["naive_sd_average_suspected"] is True

    # Duplicate summary tuples
    dup_table = (
        "| Group | M | SD |\n"
        "| --- | --- | --- |\n"
        "| Alpha | 3.45 | 0.87 |\n"
        "| Beta | 3.45 | 0.87 |\n"
        "| Gamma | 3.45 | 0.87 |\n"
    )
    dup_direct = scan_duplicate_summary_tuples(dup_table)
    dup_facade = forensics_extra.scan_duplicate_summary_tuples(dup_table)
    assert dup_direct == dup_facade
    assert len(dup_direct) == 1
    assert dup_direct[0]["code"] == "FORENSICS_DUPLICATE_SUMMARY_STATS"


def test_smoke_sprite_carlisle_port_and_payload_orchestrator() -> None:
    # SPRITE (deterministic seeded feasible + impossible precheck)
    # Valid sample [1, 2, 2, 3, 3, 3, 3, 4, 4, 5]: M = 3.00, sample SD = sqrt(12/9) = 1.1547 -> 1.15
    sp_ok = sprite_check("3.00", "1.15", 10, 1, 5, seed=2209)
    sp_facade = forensics_extra.sprite_check("3.00", "1.15", 10, 1, 5, seed=2209)
    assert isinstance(sp_ok, SpriteResult)
    assert sp_ok.status == "feasible"
    assert sp_ok.consistent is True
    assert sp_ok.solutions == sp_facade.solutions

    # A-GRIMMER parity impossible (n=10, M=3.00, SD=1.00 -> SS=9 is odd) & Bhatia-Davis impossible
    sp_parity_imp = sprite_check("3.00", "1.00", 10, 1, 5, seed=2209)
    assert sp_parity_imp.status == "impossible_precheck"
    assert sp_parity_imp.consistent is False

    sp_imp = sprite_check("3.00", "3.00", 10, 1, 5, seed=2209)
    assert sp_imp.status == "impossible_precheck"
    assert sp_imp.consistent is False

    # Carlisle-Stouffer
    cs_ok = carlisle_stouffer_check([0.22, 0.48, 0.61, 0.83])
    cs_facade = forensics_extra.carlisle_stouffer_check([0.22, 0.48, 0.61, 0.83])
    assert isinstance(cs_ok, CarlisleStoufferResult)
    assert cs_ok == cs_facade
    assert cs_ok.status == "consistent"
    assert cs_ok.caveat == CARLISLE_CORRELATION_CAVEAT

    cs_sim = carlisle_stouffer_check([0.999, 0.999, 0.999, 0.999, 0.999])
    assert cs_sim.status == "too_similar"

    # PORT PSD & Cauchy-Schwarz triangle inequality
    valid_corr = [[1.0, 0.5, 0.5], [0.5, 1.0, 0.5], [0.5, 0.5, 1.0]]
    invalid_corr = [[1.0, 0.9, 0.9], [0.9, 1.0, -0.9], [0.9, -0.9, 1.0]]
    p_ok = port_matrix_check(valid_corr)
    p_bad = port_matrix_check(invalid_corr)
    assert isinstance(p_ok, PortMatrixResult)
    assert p_ok == forensics_extra.port_matrix_check(valid_corr)
    assert p_ok.status == "consistent"
    assert p_ok.is_psd is True
    assert p_bad.status == "non_psd"
    assert p_bad.is_psd is False
    assert len(p_bad.triangle_violations) >= 1

    # Top-level payload orchestrator via facade
    payload: dict[str, Any] = {
        "sprite": [
            {
                "label": "s1",
                "mean": "3.00",
                "sd": "3.00",
                "n": 10,
                "scale_min": 1,
                "scale_max": 5,
            }
        ],
        "carlisle_stouffer": [{"label": "c1", "p_values": [0.999, 0.999, 0.999, 0.999, 0.999]}],
        "port": [{"label": "p1", "matrix": invalid_corr}],
    }
    report = audit_forensics_payload(payload)
    assert report["counters"] == {
        "sprite_checked": 1,
        "carlisle_stouffer_checked": 1,
        "port_checked": 1,
        "group_f_checked": 0,
        "regression_table_checked": 0,
        "contingency_2x2_checked": 0,
        "z_curve_checked": 0,
    }
    codes = {f["code"] for f in report["findings"]}
    assert codes == {
        "FORENSICS_SPRITE_IMPOSSIBLE",
        "FORENSICS_CARLISLE_TOO_SIMILAR",
        "FORENSICS_PORT_NON_PSD",
    }
