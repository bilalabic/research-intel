"""v2.4 Wave 1 regression tests: 4->1 cycles, PEP 562 lazy barrels, and CLI lazy imports."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from research_intel.adapters.sync import find_engine_root

REPO_ROOT: Path = find_engine_root()
SRC_PKG: Path = REPO_ROOT / "src" / "research_intel"

HEAVY_PACKAGES: tuple[str, ...] = (
    "scipy",
    "numpy",
    "matplotlib",
    "httpx",
    "docx",
    "openpyxl",
    "yaml",
    "pydantic",
    "pypdf",
    "pypdfium2",
    "pdfplumber",
    "lxml",
)

HEAVY_NON_SCHEMA_PACKAGES: tuple[str, ...] = (
    "scipy",
    "numpy",
    "matplotlib",
    "httpx",
    "docx",
    "openpyxl",
    "pypdf",
    "pypdfium2",
    "pdfplumber",
    "lxml",
)


def _run_py_json(code: str) -> dict[str, object]:
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"Subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout.strip())


# ---------------------------------------------------------------------------
# 1. PEP 562 Lazy Barrels & Zero Heavy Eager Imports
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "package_name",
    (
        "research_intel.schemas",
        "research_intel.core",
        "research_intel.export",
        "research_intel.ingest",
    ),
)
def test_lazy_barrel_import_loads_zero_heavy_packages(package_name: str) -> None:
    payload = _run_py_json(
        f"""
import json, sys, importlib
importlib.import_module({package_name!r})
loaded = [m for m in {HEAVY_PACKAGES!r} if m in sys.modules]
print(json.dumps({{"loaded": loaded}}))
"""
    )
    assert payload["loaded"] == [], f"Importing {package_name} eagerly loaded {payload['loaded']}"


def test_lazy_barrels_preserve_submodule_imports_and_unknown_attribute_error() -> None:
    # Submodule imports must never be shadowed by _LAZY_EXPORTS
    from research_intel.core import (
        doctor,
        pack_registry,
        quickstart,
        review_packets,
        stats_primitives,
    )
    from research_intel.schemas import catalog, common, provenance, screening

    assert callable(doctor.run_doctor)
    assert callable(quickstart.run_quickstart)
    assert callable(review_packets.canonical_packet_digest)
    assert callable(pack_registry.list_packs)
    assert callable(stats_primitives.wilson_ci)
    assert hasattr(screening, "ScreeningRecord")
    assert hasattr(catalog, "SourceCatalog")
    assert hasattr(common, "SCHEMA_VERSION")
    assert hasattr(provenance, "ProvenanceEvent")

    import research_intel.core as core_pkg
    import research_intel.export as export_pkg
    import research_intel.ingest as ingest_pkg
    import research_intel.schemas as schemas_pkg

    missing_attr = "__definitely_nonexistent_v24_symbol__"
    for pkg in (core_pkg, schemas_pkg, export_pkg, ingest_pkg):
        with pytest.raises(AttributeError):
            getattr(pkg, missing_attr)
        exported_dir = set(dir(pkg))
        assert set(pkg.__all__) <= exported_dir

    # Spot-check lazy attribute resolution on core & schemas barrels
    assert schemas_pkg.SCHEMA_VERSION == "2.0.0"
    assert schemas_pkg.SourceCatalog is catalog.SourceCatalog
    assert core_pkg.normalize_doi("https://doi.org/10.1000/XYZ") == "10.1000/xyz"


def test_lazy_barrels_declare_static_type_checking_reexports_for_all_symbols() -> None:
    """Every _LAZY_EXPORTS key must have a matching static import under `if TYPE_CHECKING:`."""
    for rel_path in (
        "schemas/__init__.py",
        "core/__init__.py",
        "export/__init__.py",
        "ingest/__init__.py",
    ):
        src = (SRC_PKG / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel_path)

        lazy_keys: set[str] = set()
        tc_names: set[str] = set()
        has_not_tc_getattr = False

        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id == "_LAZY_EXPORTS" and isinstance(node.value, ast.Dict):
                    for k in node.value.keys:
                        if isinstance(k, ast.Constant) and isinstance(k.value, str):
                            lazy_keys.add(k.value)
            elif isinstance(node, ast.If):
                if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
                    for sub in node.body:
                        if isinstance(sub, ast.ImportFrom):
                            for alias in sub.names:
                                tc_names.add(alias.asname or alias.name)
                elif (
                    isinstance(node.test, ast.UnaryOp)
                    and isinstance(node.test.op, ast.Not)
                    and isinstance(node.test.operand, ast.Name)
                    and node.test.operand.id == "TYPE_CHECKING"
                ):
                    for sub in node.body:
                        if isinstance(sub, ast.FunctionDef) and sub.name == "__getattr__":
                            has_not_tc_getattr = True

        assert lazy_keys, f"Missing _LAZY_EXPORTS dict in {rel_path}"
        assert lazy_keys == tc_names, (
            f"TYPE_CHECKING mismatch in {rel_path}: "
            f"missing={sorted(lazy_keys - tc_names)}, extra={sorted(tc_names - lazy_keys)}"
        )
        assert has_not_tc_getattr, (
            f"__getattr__ must be guarded by `if not TYPE_CHECKING:` in {rel_path}"
        )


# ---------------------------------------------------------------------------
# 2. Cycle Breaking (4 -> 1) & Facade Parity
# ---------------------------------------------------------------------------


def test_subpackage_cycles_reduced_from_4_to_1_and_schemas_is_leaf() -> None:
    subpackages = sorted(
        p.name for p in SRC_PKG.iterdir() if p.is_dir() and not p.name.startswith("_")
    )
    subpkg_set = set(subpackages)
    edges: set[tuple[str, str]] = set()

    for py_file in sorted(SRC_PKG.rglob("*.py")):
        rel = py_file.relative_to(SRC_PKG)
        src_pkg = rel.parts[0] if len(rel.parts) >= 2 and rel.parts[0] in subpkg_set else None
        if src_pkg is None:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if len(parts) >= 2 and parts[0] == "research_intel" and parts[1] in subpkg_set:
                        if parts[1] != src_pkg:
                            edges.add((src_pkg, parts[1]))
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                parts = (node.module or "").split(".")
                if len(parts) >= 2 and parts[0] == "research_intel" and parts[1] in subpkg_set:
                    if parts[1] != src_pkg:
                        edges.add((src_pkg, parts[1]))

    cycles_2 = {(min(a, b), max(a, b)) for a, b in edges if (b, a) in edges}
    assert cycles_2 == {("adapters", "cli")}, f"Unexpected 2-cycles: {sorted(cycles_2)}"
    # schemas is now a pure zero-outgoing-edge leaf subpackage
    schemas_out = sorted(dst for src, dst in edges if src == "schemas")
    assert schemas_out == [], f"schemas must be a leaf subpackage, found edges: {schemas_out}"
    assert ("core", "packs") not in edges
    assert ("audit", "export") not in edges


def test_cycle_break_facades_and_security_public_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from research_intel.core import pack_registry, security, stats_primitives, text
    from research_intel.export import stats as export_stats
    from research_intel.export import stats_agreement
    from research_intel.packs import registry as packs_registry
    from research_intel.schemas import _primitives

    # core <-> schemas primitives parity
    assert text.normalize_doi is _primitives.normalize_doi
    assert security.assert_clean_provenance is _primitives.assert_clean_provenance
    assert security.detect_provenance_violations is _primitives.detect_provenance_violations

    # core/security public + backward-compatible private aliases + SsrfBlockedError
    assert security.is_valid_tckn is security._is_valid_tckn
    assert security.ELEVEN_DIGITS_RE is security._ELEVEN_DIGITS_RE
    assert security.DRIVE_RELATIVE_RE is security._DRIVE_RELATIVE_RE
    assert issubclass(security.SsrfBlockedError, ValueError)
    with pytest.raises(security.SsrfBlockedError):
        security.resolve_and_validate_public_ips("127.0.0.1", 443)
    with pytest.raises(security.SsrfBlockedError):
        security.validate_public_http_url("http://169.254.169.254/latest", check_dns=False)

    # core <-> packs facade parity (including __file__ monkeypatch anchor)
    assert packs_registry.get_pack is pack_registry.get_pack
    assert packs_registry.list_packs is pack_registry.list_packs
    assert packs_registry.pack_root is pack_registry.pack_root
    assert (
        packs_registry.ALLOWED_VALIDATOR_ENTRY_POINTS
        is pack_registry.ALLOWED_VALIDATOR_ENTRY_POINTS
    )
    fake_pkg = tmp_path / "site-packages" / "research_intel"
    fake_reg = fake_pkg / "packs" / "registry.py"
    fake_reg.parent.mkdir(parents=True)
    fake_reg.write_text("# stub\n", encoding="utf-8")
    (fake_pkg / "_bundled" / "packs" / "demo").mkdir(parents=True)
    (fake_pkg / "_bundled" / "packs" / "demo" / "pack.json").write_text("{}", encoding="utf-8")
    monkeypatch.delenv("RESEARCH_INTEL_PACKS_DIR", raising=False)
    monkeypatch.setattr(packs_registry, "__file__", str(fake_reg))
    monkeypatch.chdir(tmp_path)
    assert packs_registry.default_packs_dir() == (fake_pkg / "_bundled" / "packs").resolve()

    # audit <-> export stats primitives parity (pure stdlib NormalDist == scipy to <1e-12)
    assert export_stats.wilson_ci is stats_primitives.wilson_ci
    assert export_stats.Proportion is stats_primitives.Proportion
    assert stats_agreement.pabak is stats_primitives.pabak
    assert stats_agreement.gwet_ac1 is stats_primitives.gwet_ac1
    assert (
        stats_agreement.KAPPA_PREVALENCE_PARADOX_WARNING
        == stats_primitives.KAPPA_PREVALENCE_PARADOX_WARNING
    )
    prop = stats_primitives.wilson_ci(17, 25, confidence=0.95)
    assert prop.estimate == pytest.approx(0.68)
    assert 0.48 < prop.low < prop.estimate < prop.high < 0.84


def test_core_stats_primitives_stdlib_only_no_scipy_import() -> None:
    payload = _run_py_json(
        """
import json, sys
from research_intel.core.stats_primitives import gwet_ac1, pabak, wilson_ci
p = wilson_ci(12, 20)
pb = pabak([[10, 1], [1, 8]])
ac = gwet_ac1([[10, 1], [1, 8]])
loaded = [m for m in ("scipy", "numpy", "matplotlib") if m in sys.modules]
print(json.dumps({"loaded": loaded, "est": p.estimate, "pabak": pb["pabak"], "ac1": ac["ac1"]}))
"""
    )
    assert payload["loaded"] == []
    assert payload["est"] == pytest.approx(0.6)
    assert payload["pabak"] == pytest.approx(0.8)


# ---------------------------------------------------------------------------
# 3. CLI Handler-Local Lazy Imports, Speed, DRY & Zero S101 Asserts
# ---------------------------------------------------------------------------


def test_owned_cli_modules_are_stdlib_only_at_import_time() -> None:
    modules = (
        "research_intel.cli.cmd_batch",
        "research_intel.cli.cmd_eval",
        "research_intel.cli.cmd_stats",
        "research_intel.cli.cmd_discover",
        "research_intel.cli.cmd_discover_tr",
        "research_intel.cli.cmd_interop",
        "research_intel.cli.cmd_migrate",
        "research_intel.cli.cmd_verify",
        "research_intel.cli.cmd_pack",
        "research_intel.cli.cmd_appraisal",
        "research_intel.cli.cmd_screen",
        "research_intel.cli.ext_audit_citation_context",
        "research_intel.cli.ext_check_drift",
        "research_intel.cli.ext_check_living",
        "research_intel.cli.ext_check_stats",
        "research_intel.cli.ext_export_prisma",
    )
    payload = _run_py_json(
        f"""
import importlib, json, sys
for mod_name in {modules!r}:
    importlib.import_module(mod_name)
loaded = [m for m in {HEAVY_PACKAGES!r} if m in sys.modules]
print(json.dumps({{"loaded": loaded}}))
"""
    )
    assert payload["loaded"] == [], f"CLI modules eagerly imported heavy deps: {payload['loaded']}"


def test_build_parser_eager_never_loads_scientific_or_office_stack() -> None:
    t0 = time.perf_counter()
    payload = _run_py_json(
        f"""
import json, sys, time
t0 = time.perf_counter()
from research_intel.cli.app import build_parser
build_parser(eager=True)
dt_ms = (time.perf_counter() - t0) * 1000.0
loaded = [m for m in {HEAVY_NON_SCHEMA_PACKAGES!r} if m in sys.modules]
print(json.dumps({{"dt_ms": round(dt_ms, 1), "loaded": loaded}}))
"""
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert payload["loaded"] == [], (
        f"build_parser(eager=True) loaded heavy packages: {payload['loaded']}"
    )
    # Guard against regression back to ~3.3s cold eager parser build (generous CI ceiling)
    assert float(payload["dt_ms"]) < 2500.0, f"build_parser(eager=True) regressed: {payload}"
    assert elapsed_ms < 5000.0


def test_cli_lazy_default_constants_match_canonical_backend_definitions() -> None:
    from research_intel.cli import cmd_eval, cmd_interop, cmd_verify
    from research_intel.evals.mast_scanner import DEFAULT_MAX_FAILURE_RATE
    from research_intel.evals.parity import DEFAULT_MAX_SCORE_SPREAD
    from research_intel.interop.pandoc import SUPPORTED_CSL_STYLES, SUPPORTED_OUTPUT_FORMATS
    from research_intel.interop.zotero import DEFAULT_ZOTERO_BASE_URL
    from research_intel.verify.retraction import RETRACTION_WATCH_CSV_URL

    assert cmd_eval._DEFAULT_MAX_FAILURE_RATE == DEFAULT_MAX_FAILURE_RATE
    assert cmd_eval._DEFAULT_MAX_SCORE_SPREAD == DEFAULT_MAX_SCORE_SPREAD
    assert cmd_interop._DEFAULT_ZOTERO_BASE_URL == DEFAULT_ZOTERO_BASE_URL
    assert cmd_interop._SUPPORTED_CSL_STYLES == SUPPORTED_CSL_STYLES
    assert cmd_interop._SUPPORTED_OUTPUT_FORMATS == SUPPORTED_OUTPUT_FORMATS
    assert cmd_verify._DEFAULT_RETRACTION_WATCH_CSV_URL == RETRACTION_WATCH_CSV_URL


def test_zero_s101_asserts_and_zero_duplicate_cli_helpers_in_owned_cli_files() -> None:
    s101_targets = (
        "cli/cmd_appraisal.py",
        "cli/cmd_discover_tr.py",
        "cli/cmd_interop.py",
        "cli/ext_export_prisma.py",
    )
    for rel in s101_targets:
        tree = ast.parse((SRC_PKG / rel).read_text(encoding="utf-8"), filename=rel)
        asserts = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Assert)]
        assert asserts == [], f"Production assert (S101) found in {rel} at lines {asserts}"

    dedup_targets = (
        "cli/cmd_batch.py",
        "cli/cmd_eval.py",
        "cli/cmd_stats.py",
        "cli/cmd_screen.py",
        "cli/ext_audit_citation_context.py",
        "cli/ext_check_drift.py",
        "cli/ext_check_living.py",
        "cli/ext_check_stats.py",
    )
    forbidden_defs = {"_ws_meta", "_to_cli_messages", "_to_messages", "_missing_subcommand"}
    for rel in dedup_targets:
        tree = ast.parse((SRC_PKG / rel).read_text(encoding="utf-8"), filename=rel)
        defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
        overlap = sorted(defined & forbidden_defs)
        assert not overlap, f"Duplicate CLI helper(s) still defined in {rel}: {overlap}"


@pytest.mark.parametrize("group", ("batch", "eval", "stats"))
def test_deduplicated_missing_subcommand_handler_emits_uniform_json(
    group: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from research_intel.cli.app import main as cli_main

    code = cli_main([group, "--json"])
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["errors"][0]["code"] == "MISSING_SUBCOMMAND"
    assert payload["errors"][0]["remediation"]
