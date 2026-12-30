"""Wave 4 (W4D) regression tests: Canonical JSON Schemas (R23-072), Declarative Custom User
Pack Engine + 4 Turkish Templates (R23-070), Full Dual Plugin Bundling, Portable
scripts/verify-local.sh, and G6 references/*.md bare-`ri` cleanup."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from research_intel.adapters.ci_gates import (
    check_ci_g2_zero_symlinks,
    check_ci_g9_cli_and_doc_grammar_drift,
)
from research_intel.adapters.plugins import (
    AgentPluginManifest,
    ClaudeMarketplaceManifest,
    ClaudePluginManifest,
    PluginBuildError,
    build_plugin_bundles,
    build_plugins,
)
from research_intel.adapters.sync import find_engine_root
from research_intel.batch.spec import BatchSpec, BatchStepSpec
from research_intel.core.io_utils import sha256_file, write_json, write_text_utf8
from research_intel.core.security import PathEscapeError
from research_intel.core.workspace import Workspace
from research_intel.packs.declarative import (
    UnsafeRegexError,
    compile_safe_regex,
    validate_declarative_pack,
)
from research_intel.packs.registry import (
    ALLOWED_VALIDATOR_ENTRY_POINTS,
    get_pack,
    list_packs,
    load_pack_rules,
    pack_root,
    resolve_entry_point,
    validate_pack_manifest,
)
from research_intel.packs.runner import validate_active_pack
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
    ExitCode,
    VerificationStatus,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan
from research_intel.schemas.pack import PackManifest
from research_intel.schemas.provenance import ProvenanceEvent
from research_intel.schemas.screening import ScreeningRecord
from research_intel.schemas.state import WorkflowState
from research_intel.schemas.workspace import WorkspaceConfig

REPO_ROOT = find_engine_root()
SAMPLE_SHA = "a" * 64

CANONICAL_SCHEMA_MODELS: list[tuple[str, type[Any]]] = [
    ("appraisal", StudyAppraisalRecord),
    ("workspace", WorkspaceConfig),
    ("state", WorkflowState),
    ("catalog", SourceCatalog),
    ("evidence", EvidenceUnit),
    ("claims", ClaimRecord),
    ("provenance", ProvenanceEvent),
    ("pack", PackManifest),
    ("screening", ScreeningRecord),
    ("citation_context", CitationContextRecord),
    ("batch_spec", BatchSpec),
]


def _assert_pure_lf_no_bom(path: Path) -> str:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path}"
    assert b"\r" not in raw, f"CR/CRLF in {path}"
    return raw.decode("utf-8")


def _make_source(
    source_id: str,
    citekey: str,
    *,
    tier: EvidenceTier = EvidenceTier.L1_FULLTEXT_SPAN,
    status: VerificationStatus = VerificationStatus.VERIFIED,
    retraction_status: str = "clean",
    doi: str | None = None,
) -> SourceRecord:
    resolved_doi = doi if doi is not None else f"10.1000/{source_id}"
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=f"Study {citekey}",
            author=[CslAuthor(family="Yılmaz", given="A.")],
            issued=CslIssued(date_parts=[[2024]]),
            container_title="Journal of Empirical Research",
            DOI=resolved_doi or None,
        ),
        identifiers=SourceIdentifiers(doi=resolved_doi or None),
        evidence_tier=tier,
        lifecycle_status=(
            "blocked_retracted"
            if tier == EvidenceTier.RETRACTED_BLOCKED
            else ("full_text_parsed" if tier == EvidenceTier.L1_FULLTEXT_SPAN else "verified")
        ),
        verification=SourceVerification(
            status=status,
            retraction_status=retraction_status,  # type: ignore[arg-type]
            sources_consulted=["crossref"],
        ),
    )


def _create_declarative_pack(
    pack_dir: Path,
    pack_id: str,
    rules: dict[str, Any],
    *,
    locales: list[str] | None = None,
    entry_point: str = "research_intel.packs.declarative:validate_declarative_pack",
) -> Path:
    rules_path = pack_dir / "rules" / "custom-rules.json"
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(rules_path, rules, indent=2)
    rules_sha = sha256_file(rules_path)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "pack_id": pack_id,
        "display_name": f"Custom Pack {pack_id}",
        "version": "1.0.0",
        "engine_compat": ">=2.0.0",
        "supported_locales": locales or ["tr", "en"],
        "default_rules": "rules/custom-rules.json",
        "rules_catalog": [
            {
                "id": "custom-rules",
                "path": "rules/custom-rules.json",
                "sha256": rules_sha,
            }
        ],
        "workflow_stages": {
            "mode": "linear",
            "stages": [
                {
                    "id": "draft",
                    "title": "Draft",
                    "required_capability_gates": ["CG1_WORKSPACE_VALID"],
                },
                {
                    "id": "final",
                    "title": "Final",
                    "required_capability_gates": ["CG1_WORKSPACE_VALID", "CG5_PACK_VALIDATED"],
                },
            ],
        },
        "validators": [
            {
                "id": "declarative-rules",
                "entry_point": entry_point,
                "gate": "CG5_PACK_VALIDATED",
                "fail_closed": True,
            }
        ],
    }
    write_json(pack_dir / "pack.json", manifest, indent=2)
    return pack_dir


# ---------------------------------------------------------------------------
# 1. Canonical JSON Schemas (specs/schemas/*.schema.json) & pyproject.toml
# ---------------------------------------------------------------------------


def test_canonical_json_schemas_draft_2020_12_live_parity_and_real_fixtures(
    tmp_path: Path,
) -> None:
    schemas_dir = REPO_ROOT / "specs" / "schemas"
    assert schemas_dir.is_dir()

    found_files = sorted(p.name for p in schemas_dir.glob("*.schema.json"))
    expected_files = sorted(f"{name}.schema.json" for name, _ in CANONICAL_SCHEMA_MODELS)
    assert found_files == expected_files

    # Verify pyproject.toml bundles specs/schemas cleanly without adding runtime deps
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force_include["specs/schemas"] == "research_intel/_bundled/specs/schemas"

    # Build REAL serialized fixtures across all 11 canonical models
    ws = Workspace.init_workspace(
        tmp_path / "ws-schema",
        pack_id="journal-article",
        locale="en",
        title="Schema Contract Study",
    )
    ws.save_catalog(SourceCatalog(sources=[_make_source("src-demo-01", "Yilmaz2024")]))

    real_payloads: dict[str, dict[str, Any]] = {
        "appraisal": json.loads(
            StudyAppraisalRecord(
                appraisal_id="apr-rob2-20261230-abcd1234",
                source_id="src-demo-01",
                study_label="Yilmaz2024",
                tool="rob2",
                domains=[
                    DomainJudgment(
                        domain_id=f"D{i}",
                        domain_name=f"Domain {i}",
                        judgment="low",
                    )
                    for i in range(1, 6)
                ],
                computed_overall_judgment="low",
                overall_judgment="low",
            ).model_dump_json(by_alias=True)
        ),
        "workspace": json.loads(ws.config_path.read_text(encoding="utf-8")),
        "state": json.loads(ws.state_path.read_text(encoding="utf-8")),
        "catalog": json.loads(ws.catalog_path.read_text(encoding="utf-8")),
        "evidence": json.loads(
            EvidenceUnit(
                evidence_id="ev-demo-0001",
                source_id="src-demo-01",
                evidence_tier="L1_FULLTEXT_SPAN",
                kind="finding",
                verbatim_quote="Treatment effect was significant (d = 0.42).",
                anchor=SourceSpan(
                    parser_engine="pypdfium2",
                    doc_sha256=SAMPLE_SHA,
                    page_no=3,
                    bbox=(10.0, 20.0, 300.0, 40.0),
                    char_start=0,
                    char_end=41,
                    anchor_status="exact_match",
                ),
                anchor_verified=True,
            ).model_dump_json(by_alias=True)
        ),
        "claims": json.loads(
            ClaimRecord(
                claim_id="clm-demo-0001",
                statement="Treatment significantly improved primary endpoint accuracy.",
                modality="descriptive",
                strongest_evidence_tier="L1_FULLTEXT_SPAN",
                evidence_links=[EvidenceLink(evidence_id="ev-demo-0001", relation="supports")],
            ).model_dump_json(by_alias=True)
        ),
        "provenance": json.loads(
            ProvenanceEvent(
                prov_id="prov-demo1234",
                activity_type="source_verify",
                tool_name="ri",
                tool_version="2.2.0",
                agent_kind="deterministic_tool",
                agent_id="ri-cli",
                llm_involved=False,
                disclosure_category="none",
                human_verified=True,
            ).model_dump_json(by_alias=True)
        ),
        "pack": json.loads(
            (REPO_ROOT / "packs" / "journal-article" / "pack.json").read_text(encoding="utf-8")
        ),
        "screening": json.loads(
            ScreeningRecord(
                record_id="scrrec-demo1234",
                record_type="vote",
                stage="title_abstract",
                source_id="src-demo-01",
                batch_id="scr-ta-abcdef012345",
                batch_sha256=SAMPLE_SHA,
                slot="a",
                actor_id="screener-a",
                actor_kind="human",
                decision="include",
            ).model_dump_json(by_alias=True)
        ),
        "citation_context": json.loads(
            CitationContextRecord(
                context_id="cc-0123456789abcdef",
                batch_id="cctx-20261230072200-01234567",
                batch_sha256=SAMPLE_SHA,
                doc_path="outputs/drafts/imrad-manuscript.md",
                source_id="src-demo-01",
                citekey="Yilmaz2024",
                line_no=14,
                citation_function="supporting",
                evidence_tier="L1_FULLTEXT_SPAN",
                labeler_model="haiku",
            ).model_dump_json(by_alias=True)
        ),
        "batch_spec": json.loads(
            BatchSpec(
                batch_name="ci-nightly",
                steps=[
                    BatchStepSpec(step_id="gates", kind="check_gates", params={"strict": True})
                ],
            ).model_dump_json(by_alias=True)
        ),
    }

    for name, model_cls in CANONICAL_SCHEMA_MODELS:
        schema_path = schemas_dir / f"{name}.schema.json"
        raw_text = _assert_pure_lf_no_bom(schema_path)
        schema = json.loads(raw_text)

        # Deterministic sort_keys=True + Draft 2020-12 header + valid meta-schema
        assert raw_text == json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert schema["$id"] == f"https://research-intel.local/specs/schemas/{name}.schema.json"
        jsonschema.Draft202012Validator.check_schema(schema)

        # Live Pydantic model parity
        live = model_cls.model_json_schema(by_alias=True)
        live["$schema"] = "https://json-schema.org/draft/2020-12/schema"
        live["$id"] = f"https://research-intel.local/specs/schemas/{name}.schema.json"
        assert schema == live, f"Schema drift detected for {name}.schema.json"

        # Real fixture validates cleanly
        validator = jsonschema.Draft202012Validator(schema)
        validator.validate(real_payloads[name])

        # Fail-closed rejection of unknown extra property
        bad_payload = dict(real_payloads[name])
        bad_payload["__unexpected_forbidden_key__"] = True
        with pytest.raises(jsonschema.ValidationError):
            validator.validate(bad_payload)

    # All 5 official packs/*/pack.json files validate against specs/schemas/pack.schema.json
    pack_schema = json.loads((schemas_dir / "pack.schema.json").read_text(encoding="utf-8"))
    pack_validator = jsonschema.Draft202012Validator(pack_schema)
    for manifest_file in sorted((REPO_ROOT / "packs").glob("*/pack.json")):
        pack_validator.validate(json.loads(manifest_file.read_text(encoding="utf-8")))


# ---------------------------------------------------------------------------
# 2. Declarative Custom User Pack Engine & User/Workspace Pack Discovery
# ---------------------------------------------------------------------------


def test_declarative_pack_rules_engine_sections_words_patterns_tables_and_sources(
    tmp_path: Path,
) -> None:
    ws = Workspace.init_workspace(
        tmp_path / "ws-decl",
        pack_id="journal-article",
        locale="tr",
        title="Bildirimsel Paket Testi",
    )
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source("src-a-0001", "Yilmaz2024", tier=EvidenceTier.L1_FULLTEXT_SPAN),
                _make_source("src-b-0002", "Kaya2023", tier=EvidenceTier.L2_ABSTRACT_ONLY),
            ]
        )
    )

    rules: dict[str, Any] = {
        "document_candidates": ["outputs/drafts/custom-doc.md"],
        "require_document": True,
        "required_sections": [
            {"id": "ozet", "aliases": ["ozet", "abstract"], "min_words": 10, "max_words": 80},
            {"id": "yontem", "aliases": ["yontem", "methods"], "min_chars": 40},
        ],
        "word_bounds": {
            "document": {"min_words": 30, "max_words": 500},
            "ozet": {"aliases": ["ozet"], "min_words": 10, "max_words": 80},
        },
        "forbidden_patterns": [
            {"id": "no-todo", "pattern": r"\bTODO\b", "message": "TODO yasaktır."},
            {
                "id": "no-brand",
                "pattern": r"\bChatGPT\b",
                "case_insensitive": True,
                "section": "yontem",
            },
        ],
        "required_patterns": [
            {"id": "ethics-id", "pattern": r"ETIK-\d{4}-\d{2}", "min_matches": 1},
        ],
        "table_checks": [
            {
                "id": "wp-weights",
                "section": "calisma takvimi",
                "min_rows": 2,
                "required_columns": [["is paketi", "wp"], ["katki", "%"]],
                "non_empty_columns": [["is paketi", "wp"]],
                "sum_column": ["katki", "%"],
                "sum_target": 100.0,
                "sum_tolerance": 0.01,
            },
            {
                "id": "budget-sum",
                "section": "butce",
                "min_rows": 2,
                "required_columns": ["kalem", "tutar"],
                "sum_column": "tutar",
                "sum_equals_total_row": True,
            },
        ],
        "min_verified_sources": {"count": 2, "l1_min": 1, "require_doi": True},
    }

    good_md = """# Örnek Çalışma

## Özet

Bu çalışma deterministik kanıt doğrulama mekanizmalarının bilimsel metin kalitesi
üzerindeki etkisini incelemektedir ve on beş kelimeden uzundur.

## 2. Yöntem

<!-- TODO yorum içinde kalmalıdır ve hata vermemelidir -->

```python
# TODO kod bloğu içinde kalmalıdır
brand = "ChatGPT"
```

### 2.1 Örneklem ve Etik

Çalışma için ETIK-2026-42 numaralı etik kurul onayı alınmış olup alt başlık metni
üst bölüme toplanır.

## 3. Çalışma Takvimi

| İş Paketi | Kaynak Notu | Katkı (%) |
| :--- | :--- | ---: |
| İP1 Hazırlık | Açıklama | %40 |
| İP2 Analiz | Açıklama | %60 |

## 4. Bütçe

| Kalem | Tutar (TL) |
| :--- | ---: |
| Sarf | 1.500 |
| Analiz | 2.500 |
| Toplam | 4.000 |
"""
    write_text_utf8(ws.outputs_dir / "drafts" / "custom-doc.md", good_md)

    res_ok = validate_declarative_pack(ws, rules, stage="final", strict=True)
    assert res_ok["ok"] is True, res_ok
    assert res_ok["errors"] == []
    assert res_ok["checks"]["required_sections"]["yontem"]["ok"] is True
    assert res_ok["checks"]["table_checks"]["wp-weights"]["sum"]["computed_sum"] == 100.0
    assert res_ok["checks"]["table_checks"]["budget-sum"]["sum"]["computed_sum"] == 4000.0
    assert res_ok["checks"]["min_verified_sources"]["ok"] is True

    # Failure scenario: forbidden pattern, missing required pattern, wrong sum, blocked source
    bad_md = (
        good_md.replace("ETIK-2026-42", "ONAY-YOK").replace("%60", "%50")
        + "\nTODO eksiktir.\n"
    )
    write_text_utf8(ws.outputs_dir / "drafts" / "custom-doc.md", bad_md)
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_source(
                    "src-bad-01",
                    "Bad2024",
                    tier=EvidenceTier.UNVERIFIED_BLOCKED,
                    status=VerificationStatus.UNVERIFIED,
                )
            ]
        )
    )
    res_bad = validate_declarative_pack(ws, rules, stage="final", strict=True)
    assert res_bad["ok"] is False
    assert any("TODO" in e for e in res_bad["errors"])
    assert any("ethics-id" in e for e in res_bad["errors"])
    assert any("wp-weights" in e for e in res_bad["errors"])
    assert any("blocked" in e.lower() for e in res_bad["errors"])


@pytest.mark.parametrize(
    "unsafe_pattern",
    [
        r"(a+)+$",
        r"(.+)*",
        r"(?:[a-z]+){2,}",
        r"(\w+\s*)+",
        r"(\w|\d)+",
        r"(a|a)+$",
        r"(a|aa)+$",
        r"((a|a))+$",
        r"(a?a?)+$",
        r"(a{0,1}a{0,1})+$",
        r"((a)?(a)?)+$",
        r".*.*.*.*!$",
        r"a+a+a+a+!$",
        r".*.*!$",
        r"a+a+!$",
        r"a+b?a+!$",
        r"a+xb+yc+!$",
        r"a+\x61+!$",
        r"a+(?#c)a+!$",
        r"(\w+)\1",
        r"a{500}",
        "a" * 300,
    ],
)
def test_declarative_pack_blocks_redos_and_unsafe_regex_patterns(
    tmp_path: Path,
    unsafe_pattern: str,
) -> None:
    assert issubclass(UnsafeRegexError, ValueError)
    with pytest.raises(UnsafeRegexError):
        compile_safe_regex(unsafe_pattern)

    ws = Workspace.init_workspace(tmp_path / "ws-regex", pack_id="journal-article", locale="en")
    write_text_utf8(ws.outputs_dir / "drafts" / "doc.md", "# Title\n\nBody text.\n")
    res = validate_declarative_pack(
        ws,
        {
            "document_candidates": ["outputs/drafts/doc.md"],
            "forbidden_patterns": [unsafe_pattern],
        },
        stage="draft",
    )
    assert res["ok"] is False
    assert any("Unsafe forbidden pattern" in e for e in res["errors"])


@pytest.mark.parametrize(
    "safe_pattern",
    [
        r"\bTODO\b",
        r"\bChatGPT\b",
        r"ETIK-\d{4}-\d{2}",
        r"^##\s+References\s*$",
        r"\b(?:TODO|FIXME|TBD)\b",
        r"(?:optional)?\s+word",
        r"\bDOI:\s*10\.\d{4,9}/\S+",
        r"Table\s+\d{1,3}",
        r"(?i)method\s+section",
    ],
)
def test_declarative_pack_allows_legitimate_safe_regex_patterns(safe_pattern: str) -> None:
    compiled = compile_safe_regex(safe_pattern)
    assert compiled.pattern == safe_pattern


def test_custom_user_and_workspace_packs_discovery_precedence_and_security(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "research_intel.packs.declarative:validate_declarative_pack" in (
        ALLOWED_VALIDATOR_ENTRY_POINTS
    )
    assert len(ALLOWED_VALIDATOR_ENTRY_POINTS) == 7
    assert callable(
        resolve_entry_point("research_intel.packs.declarative:validate_declarative_pack")
    )

    fake_home = tmp_path / "home"
    user_pack_dir = fake_home / ".research-intel" / "packs" / "my-horizon-pack"
    _create_declarative_pack(
        user_pack_dir,
        "my-horizon-pack",
        {
            "document_candidates": ["outputs/drafts/horizon.md"],
            "required_sections": [{"id": "excellence", "aliases": ["excellence"], "min_words": 5}],
            "min_verified_sources": 1,
        },
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # 1. Discoverable from ~/.research-intel/packs/
    assert pack_root("my-horizon-pack") == user_pack_dir.resolve()
    assert get_pack("my-horizon-pack").pack_id == "my-horizon-pack"
    discovered_ids = {m.pack_id for m in list_packs()}
    assert "my-horizon-pack" in discovered_ids
    assert validate_pack_manifest("my-horizon-pack")["ok"] is True

    # 2. Workspace-local .research/packs/<id>/ works end-to-end via validate_active_pack
    ws = Workspace.init_workspace(
        tmp_path / "ws-custom",
        pack_id="my-horizon-pack",
        locale="en",
        title="Horizon Custom Pack Study",
    )
    ws_pack_dir = ws.root / ".research" / "packs" / "my-ws-only-pack"
    _create_declarative_pack(
        ws_pack_dir,
        "my-ws-only-pack",
        {
            "document_candidates": ["outputs/drafts/ws-doc.md"],
            "required_sections": [{"id": "summary", "aliases": ["summary"], "min_words": 5}],
            "min_verified_sources": 1,
        },
    )
    assert pack_root("my-ws-only-pack", workspace_root=ws.root) == ws_pack_dir.resolve()
    assert "my-ws-only-pack" in {m.pack_id for m in list_packs(workspace_root=ws.root)}

    # Switch active_pack to workspace-local pack and validate end-to-end via runner.py
    cfg = ws.load_config()
    cfg.active_pack.pack_id = "my-ws-only-pack"
    cfg.active_pack.rules_file = "rules/custom-rules.json"
    ws.save_config(cfg)
    ws.save_catalog(SourceCatalog(sources=[_make_source("src-ok-01", "Demir2024")]))
    write_text_utf8(
        ws.outputs_dir / "drafts" / "ws-doc.md",
        "# Proposal\n\n## Summary\n\nEmpirical evaluation with verified protocol and metrics.\n",
    )
    runner_res = validate_active_pack(ws, stage="final", strict=True)
    assert runner_res["ok"] is True, runner_res

    # Workspace-local pack with same ID overrides ~/.research-intel/packs/
    ws_override = ws.root / ".research" / "packs" / "my-horizon-pack"
    _create_declarative_pack(
        ws_override,
        "my-horizon-pack",
        {"_source": "workspace-override", "required_sections": []},
    )
    assert pack_root("my-horizon-pack", workspace_root=ws.root) == ws_override.resolve()
    assert load_pack_rules("my-horizon-pack", workspace_root=ws.root)["_source"] == (
        "workspace-override"
    )

    # 3. Custom pack attempting arbitrary Python execution is strictly rejected!
    evil_dir = ws.root / ".research" / "packs" / "evil-rce-pack"
    _create_declarative_pack(
        evil_dir,
        "evil-rce-pack",
        {"required_sections": []},
        entry_point="research_intel.packs.evil_module:pwn",
    )
    evil_manifest_rep = validate_pack_manifest("evil-rce-pack", workspace_root=ws.root)
    assert evil_manifest_rep["ok"] is False
    assert any("allowlist" in e.lower() for e in evil_manifest_rep["errors"])

    # 4. Path traversal & symlink confinement blocked fail-closed
    for bad_id in ("../escape", "..\\escape", "a/b", "..", "."):
        with pytest.raises(ValueError):
            pack_root(bad_id, workspace_root=ws.root)

    outside_dir = tmp_path / "outside-pack"
    _create_declarative_pack(outside_dir, "sym-pack", {"required_sections": []})
    sym_link = ws.root / ".research" / "packs" / "sym-pack"
    sym_link_created = False
    try:
        sym_link.symlink_to(outside_dir, target_is_directory=True)
        sym_link_created = True
    except (OSError, NotImplementedError):
        sym_link_created = False
    if sym_link_created:
        with pytest.raises(PathEscapeError):
            pack_root("sym-pack", workspace_root=ws.root)

    # Path traversal inside document_candidates fails closed
    trav_res = validate_declarative_pack(
        ws,
        {"document_candidates": ["../../outside.md"], "require_document": True},
        stage="final",
    )
    assert trav_res["ok"] is False
    assert any("Unsafe document_candidates" in e for e in trav_res["errors"])


def test_registry_rejects_internal_and_intermediate_symlinks(tmp_path: Path) -> None:
    """Internal file symlinks and intermediate directory symlinks inside pack root fail closed."""
    ws = Workspace.init_workspace(
        tmp_path / "ws-sym-internal", pack_id="journal-article", locale="en"
    )
    packs_base = ws.root / ".research" / "packs"

    # 1. Internal file symlink: pack/rules/custom-rules.json -> pack/rules/real-rules.json
    file_sym_dir = packs_base / "sym-internal-file"
    _create_declarative_pack(file_sym_dir, "sym-internal-file", {"required_sections": []})
    real_rules = file_sym_dir / "rules" / "real-rules.json"
    rules_link = file_sym_dir / "rules" / "custom-rules.json"
    rules_link.rename(real_rules)
    try:
        rules_link.symlink_to(real_rules)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks require elevated privileges on Windows")

    with pytest.raises(PathEscapeError, match="Symlinked"):
        load_pack_rules("sym-internal-file", workspace_root=ws.root)
    rep_file = validate_pack_manifest("sym-internal-file", workspace_root=ws.root)
    assert rep_file["ok"] is False
    assert any("symlink" in e.lower() for e in rep_file["errors"])

    # 2. Internal intermediate directory symlink: pack/rules -> pack/real_rules
    dir_sym_pack = packs_base / "sym-internal-dir"
    _create_declarative_pack(dir_sym_pack, "sym-internal-dir", {"required_sections": []})
    real_rules_dir = dir_sym_pack / "real_rules"
    rules_dir_link = dir_sym_pack / "rules"
    rules_dir_link.rename(real_rules_dir)
    try:
        rules_dir_link.symlink_to(real_rules_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks require elevated privileges on Windows")

    with pytest.raises(PathEscapeError, match="Symlinked"):
        load_pack_rules("sym-internal-dir", workspace_root=ws.root)
    rep_dir = validate_pack_manifest("sym-internal-dir", workspace_root=ws.root)
    assert rep_dir["ok"] is False
    assert any("symlink" in e.lower() for e in rep_dir["errors"])


# ---------------------------------------------------------------------------
# 3. Four Turkish Starter Templates (.tr.md) & Auto-Localization Parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pack_id", "expected_files", "tr_marker", "en_marker"),
    [
        (
            "journal-article",
            ["outputs/drafts/imrad-manuscript.md", "outputs/drafts/response-to-reviewers.md"],
            "Makale Başlığı",
            "Manuscript Title",
        ),
        (
            "thesis",
            ["outputs/drafts/thesis-outline.md"],
            "Lisansüstü Tez Taslağı",
            "Graduate Thesis / Dissertation Outline",
        ),
        (
            "grant-proposal",
            ["outputs/drafts/grant-proposal.md"],
            "Rekabetçi Araştırma Proje Önerisi",
            "Competitive Research Grant Proposal",
        ),
    ],
)
def test_turkish_templates_auto_resolve_without_duplication_and_pass_hygiene(
    tmp_path: Path,
    pack_id: str,
    expected_files: list[str],
    tr_marker: str,
    en_marker: str,
) -> None:
    # Pack manifest still validates 100% cleanly (no duplicate entries in pack.json:templates[])
    assert validate_pack_manifest(pack_id, require_skills=True)["ok"] is True

    # Check pure UTF-8 no-BOM LF & zero `uv run ri` in every .tr.md template on disk
    tpl_dir = REPO_ROOT / "packs" / pack_id / "templates"
    tr_templates = sorted(tpl_dir.glob("*.tr.md"))
    assert tr_templates, f"No .tr.md templates found for {pack_id}"
    for tpl_file in tr_templates:
        content = _assert_pure_lf_no_bom(tpl_file)
        assert "uv run ri" not in content

    # locale="tr" copies sibling .tr.md into outputs/drafts/<en-stem>.md without duplication
    ws_tr = Workspace.init_workspace(
        tmp_path / f"ws-{pack_id}-tr",
        pack_id=pack_id,
        locale="tr",
        with_templates=True,
    )
    copied_tr = sorted(
        p.relative_to(ws_tr.root).as_posix() for p in (ws_tr.outputs_dir / "drafts").glob("*.md")
    )
    assert copied_tr == sorted(expected_files)
    first_tr_text = (ws_tr.root / expected_files[0]).read_text(encoding="utf-8")
    assert tr_marker in first_tr_text

    # locale="en" copies English template
    ws_en = Workspace.init_workspace(
        tmp_path / f"ws-{pack_id}-en",
        pack_id=pack_id,
        locale="en",
        with_templates=True,
    )
    copied_en = sorted(
        p.relative_to(ws_en.root).as_posix() for p in (ws_en.outputs_dir / "drafts").glob("*.md")
    )
    assert copied_en == sorted(expected_files)
    first_en_text = (ws_en.root / expected_files[0]).read_text(encoding="utf-8")
    assert en_marker in first_en_text


def test_ci_g9_grammar_passes_including_new_turkish_templates() -> None:
    g9 = check_ci_g9_cli_and_doc_grammar_drift(REPO_ROOT)
    assert g9.passed is True, g9.violations


# ---------------------------------------------------------------------------
# 4. Full Dual Plugin Bundling (skills + agents + AGENTS.md + MCP configs)
# ---------------------------------------------------------------------------


def test_dual_plugin_bundling_includes_agents_constitution_and_mcp_configs_deterministically(
    tmp_path: Path,
) -> None:
    assert build_plugin_bundles is build_plugins

    dist1 = tmp_path / "dist1"
    dist2 = tmp_path / "dist2"
    rep1 = build_plugin_bundles(REPO_ROOT, dist1)
    rep2 = build_plugins(REPO_ROOT, dist2)

    assert rep1.ok is True
    assert len(rep1.roles) == 6
    assert rep1.manifest_sha256 == rep2.manifest_sha256
    assert rep1.agent_plugin.bundle_sha256 == rep2.agent_plugin.bundle_sha256
    assert rep1.claude_plugin.bundle_sha256 == rep2.claude_plugin.bundle_sha256
    assert check_ci_g2_zero_symlinks(dist1).passed is True

    agent_dir = dist1 / "agent-plugin"
    claude_dir = dist1 / "claude-plugin"

    # Agent Plugins v1.0.0 bundle checks
    agent_manifest = AgentPluginManifest.model_validate(
        json.loads((agent_dir / "plugin.json").read_text(encoding="utf-8"))
    )
    assert len(agent_manifest.agents) == 6
    assert agent_manifest.rules == ["AGENTS.md"]
    assert agent_manifest.mcpConfig == "mcp_config.json"
    assert (agent_dir / "AGENTS.md").read_bytes() == (REPO_ROOT / "AGENTS.md").read_bytes()

    ag_mcp = json.loads((agent_dir / "mcp_config.json").read_text(encoding="utf-8"))
    assert "research-intel" in ag_mcp["mcpServers"]
    assert "${" not in (agent_dir / "mcp_config.json").read_text(encoding="utf-8")

    cx_mcp = tomllib.loads(
        (agent_dir / "codex" / "mcp_research_intel.toml").read_text(encoding="utf-8")
    )
    assert "research_intel" in cx_mcp["mcp_servers"]

    for role in rep1.roles:
        assert (agent_dir / "agents" / f"{role}.md").is_file()
        codex_toml = tomllib.loads(
            (agent_dir / "agents" / "codex" / f"{role}.toml").read_text(encoding="utf-8")
        )
        assert codex_toml["name"] == role

    # Claude Code Plugin bundle checks
    claude_manifest = ClaudePluginManifest.model_validate(
        json.loads((claude_dir / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    )
    market_manifest = ClaudeMarketplaceManifest.model_validate(
        json.loads((claude_dir / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    )
    assert len(claude_manifest.agents) == 6
    assert claude_manifest.rules == ["./AGENTS.md"]
    assert claude_manifest.mcpServers == "./.mcp.json"
    assert claude_manifest.mcpConfig == "./mcp_config.json"
    assert len(market_manifest.plugins[0].agents) == 6
    assert (claude_dir / "AGENTS.md").read_bytes() == (REPO_ROOT / "AGENTS.md").read_bytes()

    cl_mcp = json.loads((claude_dir / ".mcp.json").read_text(encoding="utf-8"))
    assert cl_mcp["mcpServers"]["research-intel"]["type"] == "stdio"
    assert (claude_dir / "mcp_config.json").read_bytes() == (claude_dir / ".mcp.json").read_bytes()
    for role in rep1.roles:
        assert (claude_dir / "agents" / f"{role}.md").is_file()

    # SHA-256 inventory includes agents/, AGENTS.md, and mcp_config.json in both bundles
    sha_doc = json.loads((dist1 / "manifest.sha256.json").read_text(encoding="utf-8"))
    assert sha_doc["roles"] == rep1.roles
    ag_rel_paths = {e["relative_path"] for e in sha_doc["bundles"]["agent-plugin"]["files"]}
    cl_rel_paths = {e["relative_path"] for e in sha_doc["bundles"]["claude-plugin"]["files"]}
    assert {"AGENTS.md", "mcp_config.json", "codex/mcp_research_intel.toml"}.issubset(ag_rel_paths)
    assert {"AGENTS.md", ".mcp.json", "mcp_config.json"}.issubset(cl_rel_paths)
    assert "agents/prisma-screener.md" in ag_rel_paths
    assert "agents/codex/prisma-screener.toml" in ag_rel_paths
    assert "agents/prisma-screener.md" in cl_rel_paths

    # Symlinked AGENTS.md fails closed
    fake_repo = tmp_path / "sym_repo"
    (fake_repo / ".agents" / "skills" / "demo-skill").mkdir(parents=True)
    write_text_utf8(
        fake_repo / ".agents" / "skills" / "demo-skill" / "SKILL.md",
        "---\nname: demo-skill\ndescription: Demo.\n---\n# Demo\n",
    )
    outside = tmp_path / "outside-agents.md"
    write_text_utf8(outside, "# Outside\n")
    created_symlink = False
    try:
        (fake_repo / "AGENTS.md").symlink_to(outside)
        created_symlink = True
    except (OSError, NotImplementedError):
        created_symlink = False
    if created_symlink:
        with pytest.raises(PluginBuildError) as exc_info:
            build_plugins(fake_repo, tmp_path / "sym_out", pack_ids=[])
        assert exc_info.value.code == "SYMLINK_FORBIDDEN"
        assert exc_info.value.exit_code == ExitCode.GATE_BLOCKED


# ---------------------------------------------------------------------------
# 5. G6 references/*.md Cleanliness & Portable scripts/verify-local.sh
# ---------------------------------------------------------------------------


def test_references_have_zero_uv_run_ri_and_verify_local_script_contract() -> None:
    ref_files = sorted((REPO_ROOT / ".agents" / "skills").glob("*/references/*.md")) + sorted(
        (REPO_ROOT / "packs").glob("*/skills/*/references/*.md")
    )
    assert len(ref_files) >= 10
    offenders: list[str] = []
    for rf in ref_files:
        text = _assert_pure_lf_no_bom(rf)
        if "uv run ri" in text:
            offenders.append(rf.relative_to(REPO_ROOT).as_posix())
    assert offenders == [], f"Remaining 'uv run ri' in references: {offenders}"

    script_path = REPO_ROOT / "scripts" / "verify-local.sh"
    assert script_path.is_file()
    if sys.platform != "win32":
        mode = script_path.stat().st_mode
        assert bool(mode & stat.S_IXUSR), "scripts/verify-local.sh must be executable"
        assert os.access(script_path, os.X_OK)
    else:
        git_bin = shutil.which("git")
        if git_bin is not None:
            git_proc = subprocess.run(
                [git_bin, "ls-files", "-s", "scripts/verify-local.sh"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if git_proc.returncode == 0 and git_proc.stdout.strip():
                assert git_proc.stdout.startswith("100755 "), (
                    f"scripts/verify-local.sh must be 100755 in git index: {git_proc.stdout!r}"
                )

    script_text = _assert_pure_lf_no_bom(script_path)
    assert script_text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in script_text
    assert "uv run --frozen ruff check ." in script_text
    assert "/opt/pipx/bin/mypy" in script_text
    assert "uv run --frozen pytest -q" in script_text
    assert "uv run --frozen ri compile-roles --check --json" in script_text
    assert "uv run --frozen ri sync-adapters --check --json" in script_text
    # Ensure zero bare `uv run ` invocations that could silently rewrite uv.lock
    for line in script_text.splitlines():
        if "uv run " in line:
            assert "uv run --frozen " in line, f"Unfrozen uv run in verify-local.sh: {line!r}"
