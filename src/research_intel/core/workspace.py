"""Canonical research workspace discovery, initialization, and typed store I/O."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from research_intel.core.io_utils import read_json, read_jsonl, write_json, write_text_utf8
from research_intel.core.security import resolve_safe_path
from research_intel.core.text import fold_tr
from research_intel.schemas.catalog import SourceCatalog
from research_intel.schemas.common import (
    GateState,
    Locale,
    SkillDistributionMode,
    utc_now_iso,
)
from research_intel.schemas.state import (
    CapabilityGatesMap,
    GateCheckResult,
    PackStageState,
    WorkflowState,
)
from research_intel.schemas.workspace import (
    ActivePackRef,
    PrivacyPolicy,
    ProjectType,
    WorkspaceConfig,
)

DEFAULT_PACK_RULES: dict[str, str] = {
    "tubitak-2209a": "rules/2209a-2026.json",
    "journal-article": "rules/imrad-styles.json",
    "literature-review": "rules/prisma-2020.json",
    "thesis": "rules/thesis-structure.json",
    "grant-proposal": "rules/grant-generic.json",
}

_WORKSPACE_GITIGNORE = """# Disposable and privacy-isolated Research Intelligence layer
.research/

# Copyrighted local PDFs and raw private datasets
sources/pdfs/
data/raw/

# Python / editor artifacts
.venv/
__pycache__/
*.py[cod]
.pytest_cache/
.ruff_cache/
.DS_Store
Thumbs.db
"""

_WORKSPACE_GITATTRIBUTES = """# Enforce pure LF line endings for cross-platform & CI-G8 hygiene
* text=auto eol=lf
*.md text eol=lf
*.json text eol=lf
*.jsonl text eol=lf
*.yaml text eol=lf
*.yml text eol=lf
*.bib text eol=lf
*.py text eol=lf
*.ps1 text eol=crlf
"""


def default_title_for_locale(locale: Locale) -> str:
    """Return a clean localized default project title when ``--title`` is omitted."""
    return "Araştırma Projesi" if locale == "tr" else "Research Intelligence Project"


def slugify_workspace_id(raw: str) -> str:
    """Convert arbitrary text or folder name into a valid schema v2.0 kebab-case workspace_id."""
    folded = fold_tr(raw, ascii_fold=True)
    slug = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if len(slug) < 2:
        slug = "research-workspace"
    return slug[:64].rstrip("-")


def _render_agents_md(config: WorkspaceConfig) -> str:
    pack = config.active_pack
    return f"""# Research Workspace Instructions (`{config.workspace_id}`)

- **Title:** {config.title}
- **Active Pack:** `{pack.pack_id}` (`v{pack.pack_version}`, `{pack.rules_file}`)
- **Locale:** `{config.locale}` · **Project Type:** `{config.project_type}`
- **Skill Distribution Mode:** `{config.skill_distribution_mode}`

## Operating Rules

1. **Deterministic Kernel First:** Execute verification, ingestion, capability gate checks,
   and exports via `ri <cmd> --json` (run `ri quickstart` for guided next steps).
2. **PowerShell 5.1 UTF-8 Safety:** Always pass structured payloads via `--input <file.json>` or
   `--stdin` (never raw inline JSON CLI arguments).
3. **Fail-Closed Evidence Discipline:** Never cite `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED`
   sources. Preserve `L1_FULLTEXT_SPAN`, `L2_ABSTRACT_ONLY`, and `L3_METADATA_CITED` tier labels.
4. **Privacy Boundary:** Canonical files live in `workspace.json`, `state/workflow.json`,
   `sources/catalog.json`, `knowledge/*.jsonl`, and `logs/provenance.jsonl` (zero secrets, emails,
   PII, or raw prompts). Disposable caches and traces stay inside `.research/` (git-ignored).
"""


class Workspace:
    """Typed handle to a Research Intelligence Kit user workspace."""

    def __init__(self, root: Path | str) -> None:
        self.root: Path = Path(root).resolve()

    # Canonical file and directory properties
    @property
    def config_path(self) -> Path:
        return self.root / "workspace.json"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def state_path(self) -> Path:
        return self.state_dir / "workflow.json"

    @property
    def sources_dir(self) -> Path:
        return self.root / "sources"

    @property
    def catalog_path(self) -> Path:
        return self.sources_dir / "catalog.json"

    @property
    def pdfs_dir(self) -> Path:
        return self.sources_dir / "pdfs"

    @property
    def library_bib_path(self) -> Path:
        return self.sources_dir / "library.bib"

    @property
    def knowledge_dir(self) -> Path:
        return self.root / "knowledge"

    @property
    def evidence_path(self) -> Path:
        return self.knowledge_dir / "evidence.jsonl"

    @property
    def claims_path(self) -> Path:
        return self.knowledge_dir / "claims.jsonl"

    @property
    def synthesis_dir(self) -> Path:
        return self.knowledge_dir / "synthesis"

    @property
    def analysis_dir(self) -> Path:
        return self.root / "analysis"

    @property
    def outputs_dir(self) -> Path:
        return self.root / "outputs"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def provenance_path(self) -> Path:
        return self.logs_dir / "provenance.jsonl"

    @property
    def decisions_path(self) -> Path:
        return self.logs_dir / "decisions.md"

    @property
    def open_questions_path(self) -> Path:
        return self.logs_dir / "open-questions.md"

    @property
    def research_dir(self) -> Path:
        return self.root / ".research"

    @property
    def cache_dir(self) -> Path:
        return self.research_dir / "cache"

    @property
    def entailment_dir(self) -> Path:
        return self.research_dir / "entailment"

    @property
    def traces_dir(self) -> Path:
        return self.research_dir / "traces"

    @property
    def tmp_dir(self) -> Path:
        return self.research_dir / "tmp"

    @staticmethod
    def find_root(start: Path | str | None = None) -> Path | None:
        """Walk upward from ``start`` (or cwd) to locate the nearest ``workspace.json``."""
        current = Path(start).resolve() if start is not None else Path.cwd().resolve()
        if current.is_file():
            current = current.parent
        for directory in (current, *current.parents):
            if (directory / "workspace.json").is_file():
                return directory
        return None

    @classmethod
    def open(cls, path: Path | str | None = None) -> Workspace:
        """Open an existing workspace from ``path`` or by searching upward from cwd."""
        if path is not None:
            candidate = Path(path).resolve()
            if (candidate / "workspace.json").is_file():
                return cls(candidate)
            found = cls.find_root(candidate)
            if found is not None:
                return cls(found)
            raise FileNotFoundError(f"No workspace.json found at or above {candidate}")
        found = cls.find_root()
        if found is None:
            raise FileNotFoundError(
                f"No workspace.json found at or above {Path.cwd().resolve()}"
            )
        return cls(found)

    @classmethod
    def init_workspace(
        cls,
        path: Path | str,
        *,
        pack_id: str = "tubitak-2209a",
        locale: Locale = "tr",
        title: str | None = None,
        workspace_id: str | None = None,
        project_type: ProjectType = "empirical_study",
        pack_version: str | None = None,
        rules_file: str | None = None,
        skill_distribution_mode: SkillDistributionMode = "global",
        pack_config: dict[str, Any] | None = None,
        force: bool = False,
        with_templates: bool = False,
    ) -> Workspace:
        """Initialize a clean v2.0 Research Intelligence workspace (zero copied motor skills)."""
        from research_intel.packs.registry import get_pack, list_packs

        root = Path(path).resolve()
        ws = cls(root)
        if ws.config_path.exists() and not force:
            raise FileExistsError(
                f"Workspace already initialized at {ws.config_path}; pass force=True to overwrite."
            )

        # Validate Domain Pack strictly against installed packs/ manifests (V21-010 / UPG-03).
        try:
            manifest = get_pack(pack_id)
        except (FileNotFoundError, ValueError) as exc:
            try:
                installed = [m.pack_id for m in list_packs()]
            except Exception:  # noqa: BLE001
                installed = sorted(DEFAULT_PACK_RULES)
            avail = ", ".join(installed) if installed else "(none discovered)"
            raise ValueError(
                f"Unknown or invalid Domain Pack {pack_id!r}. Installed packs: {avail}."
            ) from exc

        now = utc_now_iso()
        resolved_title = (
            title.strip()
            if isinstance(title, str) and title.strip()
            else default_title_for_locale(locale)
        )
        resolved_id = workspace_id or slugify_workspace_id(root.name or resolved_title)
        resolved_rules = (
            rules_file
            or manifest.default_rules
            or DEFAULT_PACK_RULES.get(pack_id, f"rules/{pack_id}.json")
        )
        resolved_version = pack_version or manifest.version

        config = WorkspaceConfig(
            workspace_id=resolved_id,
            title=resolved_title,
            project_type=project_type,
            locale=locale,
            skill_distribution_mode=skill_distribution_mode,
            active_pack=ActivePackRef(
                pack_id=manifest.pack_id,
                pack_version=resolved_version,
                rules_file=resolved_rules,
            ),
            privacy_policy=PrivacyPolicy(),
            pack_config=dict(pack_config or {}),
            created_at=now,
            updated_at=now,
        )

        initial_pack_stage = (
            PackStageState(
                pack_id=manifest.pack_id,
                current_stage=manifest.workflow_stages.stages[0].id,
                completed_stages=[],
            )
            if manifest.workflow_stages and manifest.workflow_stages.stages
            else None
        )

        state = WorkflowState(
            workspace_id=config.workspace_id,
            capability_gates=CapabilityGatesMap(
                CG1_WORKSPACE_VALID=GateCheckResult(
                    status=GateState.PASS,
                    blocking_issues_count=0,
                    checked_at=now,
                )
            ),
            pack_stage=initial_pack_stage,
            updated_at=now,
        )

        catalog = SourceCatalog(updated_at=now, sources=[])

        for directory in (
            ws.root,
            ws.state_dir,
            ws.sources_dir,
            ws.pdfs_dir,
            ws.knowledge_dir,
            ws.synthesis_dir,
            ws.analysis_dir,
            ws.outputs_dir,
            ws.logs_dir,
            ws.cache_dir,
            ws.entailment_dir,
            ws.traces_dir,
            ws.tmp_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        ws.save_config(config)
        ws.save_state(state)
        ws.save_catalog(catalog)

        for jsonl_file in (ws.evidence_path, ws.claims_path, ws.provenance_path):
            if not jsonl_file.exists() or force:
                write_text_utf8(jsonl_file, "")

        if not ws.decisions_path.exists() or force:
            write_text_utf8(ws.decisions_path, "# Decisions Log\n\n")
        if not ws.open_questions_path.exists() or force:
            write_text_utf8(ws.open_questions_path, "# Open Questions\n\n")

        write_text_utf8(ws.root / ".gitignore", _WORKSPACE_GITIGNORE)
        write_text_utf8(ws.root / ".gitattributes", _WORKSPACE_GITATTRIBUTES)
        write_text_utf8(ws.root / "AGENTS.md", _render_agents_md(config))
        write_text_utf8(ws.root / "CLAUDE.md", "@AGENTS.md\n")

        if with_templates:
            ws.copy_pack_templates(force=force)

        return ws

    def copy_pack_templates(self, *, force: bool = False) -> list[str]:
        """Copy starter templates declared by the active Domain Pack into ``outputs/``."""
        from research_intel.packs.registry import get_pack, pack_root

        config = self.load_config()
        manifest = get_pack(config.active_pack.pack_id)
        p_root = pack_root(manifest.pack_id)
        copied: list[str] = []

        for tpl in manifest.templates:
            src_path = resolve_safe_path(p_root, tpl.path)
            if not src_path.is_file():
                continue
            target_subdir = "drafts" if tpl.format == "markdown" else "templates"
            dest_dir = self.outputs_dir / target_subdir
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = resolve_safe_path(dest_dir, src_path.name)
            if dest_path.exists() and not force:
                continue
            shutil.copy2(src_path, dest_path)
            copied.append(dest_path.relative_to(self.root).as_posix())

        return copied

    def safe_path(self, rel: Path | str) -> Path:
        """Resolve a path strictly inside this workspace root."""
        return resolve_safe_path(self.root, rel)

    def load_config(self) -> WorkspaceConfig:
        """Load and validate ``workspace.json``."""
        return WorkspaceConfig.model_validate(read_json(self.config_path))

    def save_config(self, config: WorkspaceConfig) -> Path:
        """Validate and atomically write ``workspace.json``."""
        validated = WorkspaceConfig.model_validate(config.model_dump(mode="json", by_alias=True))
        return write_json(self.config_path, validated)

    def load_state(self) -> WorkflowState:
        """Load and validate ``state/workflow.json``."""
        return WorkflowState.model_validate(read_json(self.state_path))

    def save_state(self, state: WorkflowState) -> Path:
        """Validate and atomically write ``state/workflow.json``."""
        validated = WorkflowState.model_validate(state.model_dump(mode="json", by_alias=True))
        return write_json(self.state_path, validated)

    def load_catalog(self) -> SourceCatalog:
        """Load and validate ``sources/catalog.json`` (returns empty catalog if missing)."""
        if not self.catalog_path.exists():
            return SourceCatalog()
        return SourceCatalog.model_validate(read_json(self.catalog_path))

    def save_catalog(self, catalog: SourceCatalog) -> Path:
        """Validate and atomically write ``sources/catalog.json``."""
        validated = SourceCatalog.model_validate(catalog.model_dump(mode="json", by_alias=True))
        return write_json(self.catalog_path, validated)

    def count_evidence(self) -> int:
        return len(read_jsonl(self.evidence_path))

    def count_claims(self) -> int:
        return len(read_jsonl(self.claims_path))

    def count_provenance(self) -> int:
        return len(read_jsonl(self.provenance_path))
