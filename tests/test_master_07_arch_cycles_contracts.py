"""Master Test Suite 07 — Architecture, AST Dependency Cycles, JSON Schemas,
3-Host Portability & Bundling, Backward Compatibility, and Performance SLAs.

Covers Master Test Plan Categories C1, C10, and C12 (100% deterministic offline).
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from openpyxl import Workbook

from research_intel.adapters import ci_g9_grammar, ci_gates
from research_intel.adapters.ci_gates import (
    CANONICAL_CORE_SKILLS,
    CANONICAL_PACK_SKILLS,
    check_ci_g2_zero_symlinks,
)
from research_intel.adapters.plugins import build_plugins
from research_intel.adapters.roles import compile_roles
from research_intel.adapters.sync import find_engine_root, sync_adapters
from research_intel.audit.forensics_extra import scan_tortured_phrases
from research_intel.batch.spec import BatchSpec, BatchStepSpec
from research_intel.cli import cmd_workspace
from research_intel.cli.app import build_parser
from research_intel.cli.cmd_cache import inspect_cache_status
from research_intel.core import doctor, quickstart
from research_intel.core.io_utils import read_json, write_json, write_text_utf8
from research_intel.core.provenance import record_event, verify_provenance_chain
from research_intel.core.text import strip_fenced_blocks
from research_intel.core.workspace import Workspace
from research_intel.discovery import importers, orchestrator
from research_intel.discovery.http_client import AcademicHttpClient, cache_key_for_url
from research_intel.ingest.models import CanonicalDocument
from research_intel.mcp import apps_ui
from research_intel.migrate.legacy import migrate_legacy
from research_intel.packs import (
    generic_validators,
    val_grant_proposal,
    val_journal_article,
    val_literature_review,
    val_thesis,
)
from research_intel.schemas.appraisal import DomainJudgment, StudyAppraisalRecord
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceCatalog,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.citation_context import CitationContextRecord
from research_intel.schemas.claims import ClaimRecord, EvidenceLink
from research_intel.schemas.common import (
    SCHEMA_VERSION,
    EvidenceTier,
    VerificationStatus,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan
from research_intel.schemas.pack import PackManifest
from research_intel.schemas.provenance import ProvenanceEvent
from research_intel.schemas.screening import ScreeningRecord
from research_intel.schemas.state import WorkflowState
from research_intel.schemas.workspace import WorkspaceConfig
from research_intel.verify.retraction import RetractionRecord, RetractionWatchIndex

REPO_ROOT: Path = find_engine_root()
SAMPLE_SHA: str = "a" * 64

CANONICAL_SCHEMA_MODELS: tuple[tuple[str, type[Any]], ...] = (
    ("appraisal", StudyAppraisalRecord),
    ("batch_spec", BatchSpec),
    ("catalog", SourceCatalog),
    ("citation_context", CitationContextRecord),
    ("claims", ClaimRecord),
    ("evidence", EvidenceUnit),
    ("pack", PackManifest),
    ("provenance", ProvenanceEvent),
    ("screening", ScreeningRecord),
    ("state", WorkflowState),
    ("workspace", WorkspaceConfig),
)

BASELINE_2_CYCLES: frozenset[tuple[str, str]] = frozenset(
    {
        ("adapters", "cli"),
    }
)

FORBIDDEN_RUNTIME_OR_DEV_DISTS: frozenset[str] = frozenset(
    {
        "pymupdf",
        "fitz",
        "mineru",
        "magic-pdf",
        "marker-pdf",
        "openai",
        "anthropic",
        "google-genai",
        "google-generativeai",
        "litellm",
        "langchain",
        "langgraph",
        "crewai",
        "autogen",
        "pyautogen",
    }
)

FORBIDDEN_SOURCE_IMPORTS: frozenset[str] = frozenset(
    {
        "openai",
        "anthropic",
        "google.genai",
        "litellm",
        "langchain",
        "langgraph",
        "crewai",
        "autogen",
        "pyautogen",
        "fitz",
        "pymupdf",
        "mineru",
        "magic_pdf",
        "marker",
        "marker_pdf",
    }
)

ALL_16_SKILLS: tuple[str, ...] = tuple(
    sorted(
        (
            *CANONICAL_CORE_SKILLS,
            *(skill for pack_skills in CANONICAL_PACK_SKILLS.values() for skill in pack_skills),
        )
    )
)


def _normalize_dist_name(dep_spec: str) -> str:
    """Extract normalized PEP 503 package name from a PEP 508 dependency specifier."""
    head = re.split(r"[\s\[<>=!~;@]", dep_spec.strip(), maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", head).lower()


def _find_ri_executable() -> Path:
    names = ("ri.exe", "ri") if sys.platform == "win32" else ("ri", "ri.exe")
    for scripts_dir in (Path(sys.executable).parent, Path(sys.executable).resolve().parent):
        for name in names:
            cand = scripts_dir / name
            if cand.is_file():
                return cand
    raise FileNotFoundError(f"Could not find 'ri' CLI binary next to {sys.executable}")


# ---------------------------------------------------------------------------
# 1. C1 — JSON Schema Draft 2020-12 Parity, SCHEMA_VERSION & MIT Hygiene
# ---------------------------------------------------------------------------


def test_c1_all_10_json_schemas_draft_2020_12_and_live_model_parity(tmp_path: Path) -> None:
    schemas_dir = REPO_ROOT / "specs" / "schemas"
    assert schemas_dir.is_dir(), f"Missing schemas directory: {schemas_dir}"

    schema_files = sorted(p.name for p in schemas_dir.glob("*.schema.json"))
    expected_files = sorted(f"{name}.schema.json" for name, _ in CANONICAL_SCHEMA_MODELS)
    assert schema_files == expected_files
    assert len(schema_files) == 11

    ws = Workspace.init_workspace(
        tmp_path / "ws-c1",
        pack_id="journal-article",
        locale="en",
        title="Master Schema Contract Study",
    )
    src = SourceRecord(
        source_id="src-c1-0001",
        citekey="Yilmaz2025",
        csl=CslItem(
            id="Yilmaz2025",
            type="article-journal",
            title="Deterministic Contract Validation for Empirical Literature",
            author=[CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[2025]]),
            container_title="Journal of Reproducible Science",
            DOI="10.1000/c1.2025.001",
        ),
        identifiers=SourceIdentifiers(doi="10.1000/c1.2025.001"),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="full_text_parsed",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.99,
            retraction_status="clean",
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
    )
    ws.save_catalog(SourceCatalog(sources=[src]))

    live_models: dict[str, Any] = {
        "appraisal": StudyAppraisalRecord(
            appraisal_id="apr-inspsr-20261230-abcd1234",
            source_id="src-c1-0001",
            study_label="Yilmaz2025",
            tool="inspect_sr",
            domains=[
                DomainJudgment(
                    domain_id="D1",
                    domain_name="Post-publication notices",
                    category="trustworthiness",
                    judgment="low_concerns",
                ),
                DomainJudgment(
                    domain_id="D2",
                    domain_name="Study conduct, governance and transparency",
                    category="trustworthiness",
                    judgment="low_concerns",
                ),
                DomainJudgment(
                    domain_id="D3",
                    domain_name="Text and figures",
                    category="trustworthiness",
                    judgment="low_concerns",
                ),
                DomainJudgment(
                    domain_id="D4",
                    domain_name="Study results",
                    category="trustworthiness",
                    judgment="low_concerns",
                ),
            ],
            computed_overall_judgment="low_concerns",
            overall_judgment="low_concerns",
        ),
        "workspace": ws.load_config(),
        "state": ws.load_state(),
        "catalog": ws.load_catalog(),
        "evidence": EvidenceUnit(
            evidence_id="ev-c1-0001",
            source_id="src-c1-0001",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            kind="finding",
            verbatim_quote="Effect size reached d = 0.54 (95% CI [0.31, 0.77]).",
            anchor=SourceSpan(
                parser_engine="pypdfium2",
                doc_sha256=SAMPLE_SHA,
                page_no=2,
                bbox=(12.0, 24.0, 410.0, 48.0),
                char_start=0,
                char_end=50,
                anchor_status="exact_match",
            ),
            anchor_verified=True,
        ),
        "claims": ClaimRecord(
            claim_id="clm-c1-0001",
            statement="Structured protocols significantly improved reproducibility.",
            modality="descriptive",
            strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            evidence_links=[EvidenceLink(evidence_id="ev-c1-0001", relation="supports")],
        ),
        "provenance": ProvenanceEvent(
            prov_id="prov-c1000001",
            activity_type="source_verify",
            tool_name="ri verify catalog",
            tool_version="2.2.0",
            agent_kind="deterministic_tool",
            agent_id="ri-cli",
            llm_involved=False,
            disclosure_category="none",
            human_verified=True,
        ),
        "pack": PackManifest.model_validate(
            read_json(REPO_ROOT / "packs" / "journal-article" / "pack.json")
        ),
        "screening": ScreeningRecord(
            record_id="scrrec-c1000001",
            record_type="vote",
            stage="title_abstract",
            source_id="src-c1-0001",
            batch_id="scr-ta-c10000000001",
            batch_sha256=SAMPLE_SHA,
            slot="a",
            actor_id="reviewer-a",
            actor_kind="human",
            decision="include",
        ),
        "citation_context": CitationContextRecord(
            context_id="cc-0123456789abcdef",
            batch_id="cctx-20261230090000-01234567",
            batch_sha256=SAMPLE_SHA,
            doc_path="outputs/drafts/imrad-manuscript.md",
            source_id="src-c1-0001",
            citekey="Yilmaz2025",
            line_no=12,
            citation_function="supporting",
            evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            labeler_model="haiku",
        ),
        "batch_spec": BatchSpec(
            batch_name="master-contract-batch",
            steps=[BatchStepSpec(step_id="gates", kind="check_gates", params={"strict": True})],
        ),
    }

    for name, model_cls in CANONICAL_SCHEMA_MODELS:
        schema_path = schemas_dir / f"{name}.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))

        # 1. Schema meta-validation under JSON Schema Draft 2020-12
        assert schema.get("$schema") == "https://json-schema.org/draft/2020-12/schema"
        jsonschema.Draft202012Validator.check_schema(schema)

        # 2. Live Pydantic schema parity
        live_schema = model_cls.model_json_schema(by_alias=True)
        live_schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
        live_schema["$id"] = f"https://research-intel.local/specs/schemas/{name}.schema.json"
        assert schema == live_schema, f"Schema drift between {schema_path.name} and {model_cls}"

        # 3. Real live model_dump(mode="json") validates cleanly
        instance = live_models[name]
        assert isinstance(instance, model_cls)
        dumped = instance.model_dump(mode="json", by_alias=True)
        validator = jsonschema.Draft202012Validator(schema)
        validator.validate(dumped)

        # 4. Unknown extra field fails closed
        bad_payload = dict(dumped)
        bad_payload["__forbidden_extra_key__"] = "unexpected"
        with pytest.raises(jsonschema.ValidationError):
            validator.validate(bad_payload)

    # All 5 official packs/*/pack.json manifests also validate against pack.schema.json
    pack_schema = json.loads((schemas_dir / "pack.schema.json").read_text(encoding="utf-8"))
    pack_validator = jsonschema.Draft202012Validator(pack_schema)
    pack_manifests = sorted((REPO_ROOT / "packs").glob("*/pack.json"))
    assert len(pack_manifests) == 5
    for manifest_path in pack_manifests:
        pack_validator.validate(read_json(manifest_path))


def test_c1_schema_version_and_pyproject_mit_clean_zero_llm_sdks() -> None:
    assert SCHEMA_VERSION == "2.0.0"

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["license"] == "MIT"

    all_dep_specs: list[str] = list(pyproject["project"].get("dependencies", []))
    for group_deps in pyproject["project"].get("optional-dependencies", {}).values():
        all_dep_specs.extend(group_deps)
    for group_deps in pyproject.get("dependency-groups", {}).values():
        all_dep_specs.extend(group_deps)

    normalized = {_normalize_dist_name(spec) for spec in all_dep_specs}
    violations = sorted(normalized & FORBIDDEN_RUNTIME_OR_DEV_DISTS)
    assert not violations, f"Forbidden AGPL/GPL/LLM-SDK dependency in pyproject.toml: {violations}"


# ---------------------------------------------------------------------------
# 2. C1 & C12 — AST Package Dependency Cycle Guard & W4C Facade Contracts
# ---------------------------------------------------------------------------


def _build_subpackage_dependency_graph(
    pkg_root: Path,
) -> tuple[list[str], set[tuple[str, str]], list[str]]:
    """Parse every `.py` under `src/research_intel/` via AST for edges and forbidden imports."""
    subpackages = sorted(
        p.name for p in pkg_root.iterdir() if p.is_dir() and not p.name.startswith("_")
    )
    subpkg_set = set(subpackages)
    edges: set[tuple[str, str]] = set()
    forbidden_hits: list[str] = []

    for py_file in sorted(pkg_root.rglob("*.py")):
        rel = py_file.relative_to(pkg_root)
        src_pkg = rel.parts[0] if len(rel.parts) >= 2 and rel.parts[0] in subpkg_set else None
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mod_name = alias.name
                    top = mod_name.split(".", 1)[0]
                    two = ".".join(mod_name.split(".")[:2])
                    if top in FORBIDDEN_SOURCE_IMPORTS or two in FORBIDDEN_SOURCE_IMPORTS:
                        forbidden_hits.append(f"{rel.as_posix()}:{node.lineno} imports {mod_name}")
                    parts = mod_name.split(".")
                    if (
                        src_pkg is not None
                        and len(parts) >= 2
                        and parts[0] == "research_intel"
                        and parts[1] in subpkg_set
                        and parts[1] != src_pkg
                    ):
                        edges.add((src_pkg, parts[1]))
            elif isinstance(node, ast.ImportFrom):
                mod_name = node.module or ""
                if node.level == 0:
                    top = mod_name.split(".", 1)[0]
                    two = ".".join(mod_name.split(".")[:2])
                    if top in FORBIDDEN_SOURCE_IMPORTS or two in FORBIDDEN_SOURCE_IMPORTS:
                        forbidden_hits.append(f"{rel.as_posix()}:{node.lineno} imports {mod_name}")
                    parts = mod_name.split(".")
                    if (
                        src_pkg is not None
                        and len(parts) >= 2
                        and parts[0] == "research_intel"
                        and parts[1] in subpkg_set
                        and parts[1] != src_pkg
                    ):
                        edges.add((src_pkg, parts[1]))
                elif src_pkg is not None:
                    pkg_parts = list(rel.parts[:-1])
                    up = node.level - 1
                    if up <= len(pkg_parts):
                        base = pkg_parts[: len(pkg_parts) - up]
                        target_parts = base + (mod_name.split(".") if mod_name else [])
                        if (
                            target_parts
                            and target_parts[0] in subpkg_set
                            and target_parts[0] != src_pkg
                        ):
                            edges.add((src_pkg, target_parts[0]))

    return subpackages, edges, forbidden_hits


def test_c12_ast_package_dependency_cycle_guard_and_zero_forbidden_imports() -> None:
    pkg_root = REPO_ROOT / "src" / "research_intel"
    subpackages, edges, forbidden_hits = _build_subpackage_dependency_graph(pkg_root)

    # Confirm all expected architecture subpackages are scanned
    for expected in (
        "adapters",
        "audit",
        "batch",
        "cli",
        "core",
        "discovery",
        "evals",
        "export",
        "index",
        "ingest",
        "interop",
        "knowledge",
        "mcp",
        "migrate",
        "packs",
        "rules",
        "schemas",
        "verify",
    ):
        assert expected in subpackages

    # ZERO forbidden LLM SDK or AGPL PDF engine imports anywhere in src/research_intel/
    assert not forbidden_hits, f"Forbidden imports detected in src/: {forbidden_hits}"

    # 2-cycles must be a subset of the documented baseline cycle (ZERO new cycles!)
    cycles_2: set[tuple[str, str]] = {(min(a, b), max(a, b)) for a, b in edges if (b, a) in edges}
    unexpected_cycles = sorted(cycles_2 - BASELINE_2_CYCLES)
    assert not unexpected_cycles, (
        f"New 2-package dependency cycle(s) introduced: {unexpected_cycles} "
        f"(all cycles={sorted(cycles_2)}, baseline={sorted(BASELINE_2_CYCLES)})"
    )
    assert cycles_2 <= BASELINE_2_CYCLES


def test_c12_all_five_w4c_facade_import_contracts(tmp_path: Path) -> None:
    # 1. mcp.apps_ui loads mcp/assets/evidence_explorer.html cleanly
    asset_path = apps_ui._EVIDENCE_EXPLORER_TEMPLATE_PATH
    assert asset_path.is_file()
    assert asset_path.as_posix().endswith("mcp/assets/evidence_explorer.html")
    ws_ui = Workspace.init_workspace(
        tmp_path / "ws-facade-ui",
        pack_id="journal-article",
        locale="en",
        title="Facade __RI_SOURCES_SECTION__ <script>bad()</script>",
    )
    rendered_html = apps_ui.render_evidence_explorer_html(ws_ui.root)
    assert "<!DOCTYPE html>" in rendered_html
    assert "default-src 'none'" in rendered_html
    assert "&lt;script&gt;bad()&lt;/script&gt;" in rendered_html
    assert rendered_html.count('id="sources-panel"') == 1

    # 2. packs.generic_validators re-exports all 4 validators + _parse_number with live parity
    for pack_id, facade_fn, direct_fn in (
        (
            "literature-review",
            generic_validators.validate_prisma_review,
            val_literature_review.validate_prisma_review,
        ),
        (
            "journal-article",
            generic_validators.validate_imrad_article,
            val_journal_article.validate_imrad_article,
        ),
        (
            "thesis",
            generic_validators.validate_thesis_workspace,
            val_thesis.validate_thesis_workspace,
        ),
        (
            "grant-proposal",
            generic_validators.validate_grant_proposal,
            val_grant_proposal.validate_grant_proposal,
        ),
    ):
        assert callable(facade_fn) and callable(direct_fn)
        ws_p = Workspace.init_workspace(
            tmp_path / f"ws-fac-{pack_id}", pack_id=pack_id, locale="en"
        )
        assert facade_fn(ws_p, strict=False) == direct_fn(ws_p, strict=False)
    assert callable(generic_validators._parse_number)
    assert generic_validators._parse_number("2.500,75", locale="tr") == pytest.approx(2500.75)

    # 3. adapters.ci_gates re-exports CI-G9 helpers with live functional parity
    assert callable(ci_gates.check_ci_g9_cli_and_doc_grammar_drift)
    assert callable(ci_g9_grammar.check_ci_g9_cli_and_doc_grammar_drift)
    for sym in ("parse_frontmatter", "ANTIGRAVITY_ALLOWED_TOOLS", "run_all_ci_gates"):
        assert hasattr(ci_gates, sym)
    mini_root = tmp_path / "mini-ci-g9"
    write_text_utf8(
        mini_root / ".agents" / "skills" / "demo" / "SKILL.md",
        "# Demo\n\n```bash\nri status --json\n```\n",
    )
    eager_parser = build_parser(eager=True)
    assert (
        ci_gates.check_ci_g9_cli_and_doc_grammar_drift(mini_root, parser=eager_parser).to_dict()
        == ci_g9_grammar.check_ci_g9_cli_and_doc_grammar_drift(
            mini_root, parser=eager_parser
        ).to_dict()
    )

    # 4. discovery.orchestrator re-exports _parse_bibtex / _parse_ris from importers
    assert orchestrator._parse_bibtex is importers._parse_bibtex
    assert orchestrator._parse_ris is importers._parse_ris
    assert orchestrator.parse_bibtex is importers.parse_bibtex
    assert orchestrator.parse_ris is importers.parse_ris
    assert orchestrator.import_metadata is importers.import_metadata
    assert orchestrator.ImportResult is importers.ImportResult
    parsed_bib = orchestrator._parse_bibtex(
        "@article{Kaya2025, title={Facade Check}, author={Kaya, M.}, year={2025}}"
    )
    assert len(parsed_bib) == 1 and parsed_bib[0]["year"] == 2025

    # 5. cli.cmd_workspace delegates cleanly to core.doctor & core.quickstart
    assert not hasattr(cmd_workspace, "_copy_localized_pack_templates")
    assert cmd_workspace._CORE_DISTRIBUTIONS is doctor._CORE_DISTRIBUTIONS
    assert cmd_workspace._FORBIDDEN_MODULES is doctor._FORBIDDEN_MODULES
    assert cmd_workspace._check_dist_or_module is doctor._check_dist_or_module
    assert cmd_workspace._build_next_steps is quickstart.build_next_steps
    qs = quickstart.run_quickstart(workspace=ws_ui.root)
    assert qs.ok is True and qs.pack_id == "journal-article"


# ---------------------------------------------------------------------------
# 3. C10 — 3-Host Portability, Plugins & Wheel Bundling
# ---------------------------------------------------------------------------


def test_c10_roles_adapters_ci_gates_and_zero_symlinks(tmp_path: Path) -> None:
    # 1. compile_roles(check=True) -> 6 roles / 18 compiled targets all fresh
    role_rep = compile_roles(REPO_ROOT, check=True)
    assert role_rep.ok is True, f"Role compile violations: {role_rep.violations}"
    assert len(role_rep.roles) == 6
    assert len(role_rep.targets) == 18
    assert role_rep.changes == []
    assert role_rep.violations == []
    assert sorted(role_rep.roles) == [
        "evidence-verifier",
        "lit-scout",
        "method-reviewer",
        "paper-reader",
        "prisma-screener",
        "semantic-auditor",
    ]
    platforms = {t.platform for t in role_rep.targets}
    assert platforms == {"claude_code", "antigravity", "codex"}

    # 2. sync_adapters(check=True) -> 9/9 CI-G1..CI-G9 pass
    sync_rep = sync_adapters(REPO_ROOT, check=True)
    assert sync_rep.suite is not None
    gates_map = sync_rep.suite.gates
    assert sync_rep.ok is True, "sync_adapters(check=True) failed: " + str(
        [(gid, g.violations) for gid, g in gates_map.items() if not g.passed]
    )
    gate_ids = sorted(gates_map.keys())
    assert gate_ids == [f"CI-G{i}" for i in range(1, 10)]
    assert all(g.passed for g in gates_map.values())
    assert len(sync_rep.skills) == 16
    assert sorted(sync_rep.skills) == list(ALL_16_SKILLS)

    # 3. Explicitly verify CI-G9 enforces bare-`ri` rule inside */references/*.md
    parser = build_parser(eager=True)
    ref_ok = tmp_path / ".agents" / "skills" / "demo-skill" / "references" / "guide.md"
    write_text_utf8(ref_ok, "# Guide\n\n```bash\nri status --json\n```\n")
    g9_ok = ci_g9_grammar.check_ci_g9_cli_and_doc_grammar_drift(tmp_path, parser=parser)
    assert g9_ok.passed is True, g9_ok.violations

    write_text_utf8(ref_ok, "# Guide\n\n```bash\nuv run ri status --json\n```\n")
    g9_bare_bad = ci_g9_grammar.check_ci_g9_cli_and_doc_grammar_drift(tmp_path, parser=parser)
    assert g9_bare_bad.passed is False
    assert any("uv run ri" in v or "bare" in v.lower() for v in g9_bare_bad.violations)

    # 4. Zero symlinks anywhere in repository (gate + independent os.walk check)
    g2 = check_ci_g2_zero_symlinks(REPO_ROOT)
    assert g2.passed is True, g2.violations
    found_symlinks: list[str] = []
    skip_dirs = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache"}
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for entry in (*dirnames, *filenames):
            full = Path(dirpath) / entry
            if full.is_symlink():
                found_symlinks.append(full.relative_to(REPO_ROOT).as_posix())
    assert not found_symlinks, f"Forbidden symlinks in repo: {found_symlinks}"


def test_c10_dual_plugin_bundling_deterministic_sha256_and_wheel_config(tmp_path: Path) -> None:
    out_a = tmp_path / "plugins-a"
    out_b = tmp_path / "plugins-b"

    rep_a = build_plugins(REPO_ROOT, out_a)
    rep_b = build_plugins(REPO_ROOT, out_b)
    assert rep_a.ok is True and rep_b.ok is True
    assert rep_a.manifest_sha256 == rep_b.manifest_sha256
    assert rep_a.agent_plugin.bundle_sha256 == rep_b.agent_plugin.bundle_sha256
    assert rep_a.claude_plugin.bundle_sha256 == rep_b.claude_plugin.bundle_sha256

    manifest_a = read_json(out_a / "manifest.sha256.json")
    manifest_b = read_json(out_b / "manifest.sha256.json")
    assert manifest_a == manifest_b

    for bundle_name in ("agent-plugin", "claude-plugin"):
        b_dir = out_a / bundle_name
        assert (b_dir / "AGENTS.md").is_file()
        assert (b_dir / "mcp_config.json").is_file()
        assert (b_dir / "agents").is_dir()
        assert any((b_dir / "agents").rglob("*"))
        skills_dir = b_dir / "skills"
        assert skills_dir.is_dir()
        bundled_skills = sorted(p.name for p in skills_dir.iterdir() if p.is_dir())
        assert len(bundled_skills) == 16
        assert bundled_skills == list(ALL_16_SKILLS)

    # Zero symlinks inside built plugin bundles
    for dirpath, dirnames, filenames in os.walk(out_a):
        for entry in (*dirnames, *filenames):
            assert not (Path(dirpath) / entry).is_symlink()

    # Verify pyproject.toml wheel bundling includes all required assets
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel_cfg = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert "src/research_intel" in wheel_cfg["packages"]
    force_include = wheel_cfg["force-include"]
    for src_key, expected_target in (
        ("packs", "research_intel/_bundled/packs"),
        (".agents/skills", "research_intel/_bundled/.agents/skills"),
        ("specs/roles", "research_intel/_bundled/specs/roles"),
        ("specs/schemas", "research_intel/_bundled/specs/schemas"),
        ("evals/datasets", "research_intel/_bundled/evals/datasets"),
    ):
        assert force_include.get(src_key) == expected_target, (
            f"Missing or mismatched wheel force-include for {src_key!r}"
        )
    # mcp/assets/evidence_explorer.html lives directly inside packages = ["src/research_intel"]
    html_asset = REPO_ROOT / "src" / "research_intel" / "mcp" / "assets" / "evidence_explorer.html"
    assert html_asset.is_file() and html_asset.stat().st_size > 0


# ---------------------------------------------------------------------------
# 4. C12 — Backward Compatibility (v2.0 / v2.2 / v0.1) & Performance SLAs
# ---------------------------------------------------------------------------


def test_c12_backward_compatibility_v20_v22_and_legacy_v01_migration(tmp_path: Path) -> None:
    # 1. Legacy v2.0 minimal WorkspaceConfig payload
    legacy_ws_cfg = WorkspaceConfig.model_validate(
        {
            "schema_version": "2.0.0",
            "workspace_id": "ws-legacy-20",
            "title": "Legacy v2.0 Study",
            "locale": "tr",
            "active_pack": {
                "pack_id": "tubitak-2209a",
                "pack_version": "2026.1.0",
                "rules_file": "rules/2209a-2026.json",
            },
        }
    )
    assert legacy_ws_cfg.workspace_id == "ws-legacy-20"
    assert legacy_ws_cfg.locale == "tr"
    assert legacy_ws_cfg.schema_version == "2.0.0"

    # 2. Legacy v2.0 minimal CanonicalDocument payload (without tables/captions/footnotes/warnings)
    legacy_doc = CanonicalDocument.model_validate(
        {
            "doc_id": "doc-legacy-001",
            "doc_sha256": SAMPLE_SHA,
            "parser_backend": "pypdfium2",
            "page_count": 1,
            "full_text": "Legacy extracted full text content.",
        }
    )
    assert legacy_doc.doc_id == "doc-legacy-001"
    assert legacy_doc.tables == []
    assert legacy_doc.captions == []
    assert legacy_doc.footnotes == []

    # 3. Legacy ProvenanceEvent JSONL without chain_prev_sha256 / chain_event_sha256
    ws = Workspace.init_workspace(
        tmp_path / "ws-compat",
        pack_id="journal-article",
        locale="en",
        title="Backward Compat Workspace",
    )
    legacy_events = [
        {
            "schema_version": "2.0.0",
            "prov_id": "prov-legacy0001",
            "timestamp": "2026-01-10T10:00:00Z",
            "activity_type": "api_discovery",
            "tool_name": "ri discover search",
            "tool_version": "2.0.0",
            "agent_kind": "deterministic_tool",
            "agent_id": "ri-cli",
            "llm_involved": False,
            "disclosure_category": "none",
            "human_verified": True,
        },
        {
            "schema_version": "2.0.0",
            "prov_id": "prov-legacy0002",
            "timestamp": "2026-01-10T10:05:00Z",
            "activity_type": "source_verify",
            "tool_name": "ri verify catalog",
            "tool_version": "2.2.0",
            "agent_kind": "deterministic_tool",
            "agent_id": "ri-cli",
            "llm_involved": False,
            "disclosure_category": "none",
            "human_verified": True,
        },
    ]
    write_text_utf8(
        ws.provenance_path,
        "\n".join(json.dumps(ev) for ev in legacy_events) + "\n",
    )
    pre_chain = verify_provenance_chain(ws)
    assert pre_chain["ok"] is True, pre_chain
    assert pre_chain["legacy_unchained_events"] == 2
    assert pre_chain["chained_events"] == 0

    # Appending a new v2.3 event transitions seamlessly into hash chaining from genesis
    appended = record_event(
        ws,
        activity_type="human_review",
        tool_name="ri check gates",
        summary_note="Transitioned legacy provenance to hash chain.",
    )
    assert appended.chain_prev_sha256 == "0" * 64
    assert appended.chain_event_sha256 is not None
    post_chain = verify_provenance_chain(ws)
    assert post_chain["ok"] is True
    assert post_chain["legacy_unchained_events"] == 2
    assert post_chain["chained_events"] == 1

    # 4. Legacy .research/cache/<64hex>.json without etag / negative_status
    ws.cache_dir.mkdir(parents=True, exist_ok=True)
    fresh_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    pos_url = "https://api.crossref.org/works/10.1000/legacy-v20"
    neg_url = "https://api.crossref.org/works/10.1000/legacy-missing"
    pos_path = ws.cache_dir / f"{cache_key_for_url(pos_url)}.json"
    neg_path = ws.cache_dir / f"{cache_key_for_url(neg_url)}.json"

    # Legacy positive record using older "payload" field without etag or negative_status
    write_json(
        pos_path,
        {
            "url": pos_url,
            "fetched_utc": fresh_iso,
            "status_code": 200,
            "content_type": "json",
            "payload": {"message": {"DOI": "10.1000/legacy-v20"}},
        },
    )
    # Legacy negative record using "negative": true without "negative_status"
    write_json(
        neg_path,
        {
            "url": neg_url,
            "fetched_utc": fresh_iso,
            "status_code": 404,
            "negative": True,
            "content_type": "json",
            "body": None,
        },
    )

    with AcademicHttpClient(cache_dir=ws.cache_dir, use_cache=True) as client:
        pos_hit = client._read_cache(pos_url, expect_json=True)
        assert pos_hit is not None
        assert pos_hit.from_cache is True
        assert pos_hit.status_code == 200
        assert pos_hit.payload == {"message": {"DOI": "10.1000/legacy-v20"}}

        neg_hit = client._read_cache(neg_url, expect_json=True, allow_negative=True)
        assert neg_hit is not None
        assert neg_hit.from_cache is True
        assert neg_hit.not_found is True
        assert neg_hit.status_code == 404

    cache_status = inspect_cache_status(ws)
    assert cache_status["entry_count"] == 2
    assert cache_status["valid_entries"] == 2
    assert cache_status["negative_entries"] == 1
    assert cache_status["etag_entries"] == 0

    # 5. Legacy v0.1 tubitak-2209a-kit folder lossless migration via migrate_legacy()
    legacy_dir = tmp_path / "legacy-v01-kit"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    write_json(
        legacy_dir / "project.json",
        {
            "project": {
                "title": "Eski Sürüm 2209-A Projesi",
                "short_name": "eski-2209a",
                "keywords": ["kanıt", "doğrulama"],
                "project_type": "software",
            },
            "call": {"rules_file": "2209a-2026.json"},
            "timeline": {"duration_months": 9},
            "budget": {"total_tl": 5000, "items": {"Hizmet Alımı": 5000}},
        },
    )
    write_json(
        legacy_dir / "sources" / "references.json",
        [
            {
                "id": "yilmaz2024",
                "type": "article",
                "authors": ["Yılmaz, A."],
                "year": 2024,
                "title": "Türkçe Literatür Doğrulama Çalışması",
                "venue": "Örnek Dergi",
                "doi": "10.1000/legacy.2024",
            }
        ],
    )
    wb = Workbook()
    sheet = wb.active
    assert sheet is not None
    sheet.append(
        [
            "Kaynak ID",
            "Yazar",
            "Yıl",
            "Çalışmanın başlığı",
            "Araştırma amacı",
            "Yöntem",
            "Veri/örneklem",
            "Temel bulgular",
            "Sınırlılıklar",
            "Projeyle ilişkisi",
            "DOI",
            "Doğrulama durumu",
            "Okunan kaynak",
            "Satırı hazırlayan / tarih",
        ]
    )
    sheet.append(
        [
            "yilmaz2024",
            "Yılmaz, A.",
            2024,
            "Türkçe Literatür Doğrulama Çalışması",
            "Doğrulama değerlendirmesi",
            "Deneysel",
            "N=80",
            "Yüksek doğruluk gözlendi.",
            "Tek merkezli örneklem.",
            "Temel referans",
            "10.1000/legacy.2024",
            "verified",
            "abstract",
            "Ayşe / 2025-11-01",
        ]
    )
    matrix_path = legacy_dir / "sources" / "literature_matrix.xlsx"
    matrix_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(matrix_path)
    write_text_utf8(
        legacy_dir / "report" / "drafts" / "proposal.md",
        "# Özet\n\nBu çalışma [@yilmaz2024] bulgularını değerlendirir.\n",
    )

    migrated_out = tmp_path / "migrated-v20"
    mig_res = migrate_legacy(legacy_dir, out_dir=migrated_out, dry_run=False)
    assert mig_res["ok"] is True
    migrated_ws = Workspace.open(migrated_out)
    assert migrated_ws.load_config().locale == "tr"
    assert migrated_ws.load_config().active_pack.pack_id == "tubitak-2209a"
    assert len(migrated_ws.load_catalog().sources) == 1
    assert migrated_ws.provenance_path.is_file()
    assert verify_provenance_chain(migrated_ws)["ok"] is True


def test_c12_performance_slas_cold_start_retraction_tortured_and_fences() -> None:
    # SLA 1: Subprocess `ri --version` cold start (< 1500 ms local; < 5000 ms Windows/CI)
    ri_bin = _find_ri_executable()
    t0 = time.perf_counter()
    proc = subprocess.run(
        [str(ri_bin), "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=10,
    )
    cold_start_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0, proc.stderr
    assert "research-intel" in proc.stdout
    cold_limit_ms = 5000.0 if (sys.platform == "win32" or os.environ.get("CI")) else 1500.0
    assert cold_start_ms < cold_limit_ms, (
        f"ri --version cold start too slow: {cold_start_ms:.1f} ms "
        f"(expected < {cold_limit_ms:.0f} ms)"
    )

    # SLA 2: Retraction Watch rare-token index query on 1,000 synthetic diverse entries < 50 ms
    rw_records = [
        RetractionRecord(
            record_id=f"rw-sla-{i:04d}",
            title=(
                f"Longitudinal biomarker{i:04d} evaluation of therapeutic{i:04d} protocol "
                f"in cohort{i:04d} multicenter randomized trial"
            ),
            original_paper_doi=None,
            retraction_doi=f"10.1000/ret.sla.{i:04d}",
            retraction_nature="Retraction",
            reason="Data fabrication",
            retraction_date="2024-06-15",
            status="retracted",
            author="Yilmaz, A.",
            original_paper_year=2023,
        )
        for i in range(1000)
    ]
    rw_index = RetractionWatchIndex(rw_records)
    fuzzy_query = (
        "Longitudinal biomarker0777 evaluation of therapeutic0777 protocols "
        "in cohort0777 multicenter randomized trial"
    )
    t1 = time.perf_counter()
    rw_hit = rw_index.lookup(title=fuzzy_query, year=2023, author="Yilmaz, A.")
    rw_query_ms = (time.perf_counter() - t1) * 1000.0
    assert rw_hit is not None and rw_hit.record_id == "rw-sla-0777"
    assert rw_query_ms < 50.0, f"Retraction Watch rare-token query too slow: {rw_query_ms:.3f} ms"

    # SLA 3: Tortured-phrase scanner on 200 KB academic text < 1000 ms (CI-safe)
    para = (
        "In this multicenter clinical investigation we assess standardized endpoints using "
        "deterministic variance decomposition, robust calibration curves, and reproducible "
        "cross-validation splits across stratified adult cohorts.\n"
    )
    big_academic_text = (para * ((200_000 // len(para)) + 1))[:200_000] + (
        "\nThe authors reported counterfeit consciousness and bosonic energy anomalies.\n"
    )
    t2 = time.perf_counter()
    tp_findings = scan_tortured_phrases(big_academic_text)
    tortured_ms = (time.perf_counter() - t2) * 1000.0
    assert len(tp_findings) >= 1
    assert any(f["code"] == "FORENSICS_TORTURED_PHRASE" for f in tp_findings)
    assert tortured_ms < 1000.0, f"Tortured-phrase scan too slow on 200 KB: {tortured_ms:.2f} ms"

    # SLA 4: strip_fenced_blocks(preserve_offsets=True) on 200 KB Markdown < 500 ms & exact length
    md_block = (
        "## Empirical Results\n"
        "Accuracy reached 91.4% across stratified folds with inline `code_span` preserved.\n"
        "```python\n"
        "def simulate_metric(n: int) -> float:\n"
        "    return 0.001 * n  # hidden fence content\n"
        "```\n\n"
    )
    big_md = (md_block * ((200_000 // len(md_block)) + 1))[:200_000]
    t3 = time.perf_counter()
    stripped_md = strip_fenced_blocks(big_md, preserve_offsets=True)
    strip_ms = (time.perf_counter() - t3) * 1000.0
    assert len(stripped_md) == len(big_md)
    assert "hidden fence content" not in stripped_md
    assert "Accuracy reached 91.4%" in stripped_md
    assert strip_ms < 500.0, f"strip_fenced_blocks(200 KB) too slow: {strip_ms:.2f} ms"
