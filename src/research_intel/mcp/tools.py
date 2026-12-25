"""Five coarse-grained dual-surface MCP 2026-07-28 tools with zero duplicated business logic.

Every tool:
1. Enforces a strict workspace boundary & path-traversal lock against ``allowed_workspace_root``
   (pinned at server startup) via ``resolve_safe_path`` + ``Path.is_relative_to``.
2. Delegates 100% of domain logic to the existing deterministic Layer 1 kernel modules.
3. Returns a Pydantic-validated ``CliEnvelope`` matching the ``ri`` CLI JSON contract.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from research_intel.core.io_utils import sha256_file, write_json, write_text_utf8
from research_intel.core.provenance import (
    export_ai_disclosure,
    export_prov_jsonld,
    record_event,
)
from research_intel.core.security import redact_secrets, resolve_safe_path
from research_intel.core.workspace import Workspace
from research_intel.knowledge.search_mem import InMemorySearchIndex, SearchKind
from research_intel.schemas.common import CliEnvelope, CliMessage, ExitCode, Locale
from research_intel.schemas.pack import DisclosureFormat

if TYPE_CHECKING:
    from research_intel.discovery.http_client import AcademicHttpClient
    from research_intel.verify.retraction import RetractionWatchIndex

QueryMode = Literal["auto", "mem", "fts", "hybrid"]
QueryKind = Literal["all", "source", "evidence", "claim"]
ExportFormat = Literal["ai-disclosure", "prov-jsonld", "bib", "csl", "xlsx", "obsidian"]
EVIDENCE_EXPLORER_URI = "ui://research-intel/evidence-explorer"

TOOL_NAMES: tuple[str, ...] = (
    "discover_sources",
    "verify_catalog",
    "query_evidence",
    "audit_workspace",
    "export_artifact",
)

_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_WINDOWS_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![/\\])")
_WINDOWS_RESERVED_DEVICE_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_PROTECTED_TOP_LEVEL_NAMES: frozenset[str] = frozenset(
    {
        "workspace.json",
        "agents.md",
        "claude.md",
        ".gitignore",
        ".gitattributes",
        ".git",
        ".research",
        "state",
        "knowledge",
        "logs",
        "data",
        "analysis",
    }
)
MAX_QUERY_LENGTH = 2000
_VALID_QUERY_MODES: frozenset[str] = frozenset({"auto", "mem", "fts", "hybrid"})
_VALID_QUERY_KINDS: frozenset[str] = frozenset({"all", "source", "evidence", "claim"})
_VALID_EXPORT_FORMATS: frozenset[str] = frozenset(
    {"ai-disclosure", "prov-jsonld", "bib", "csl", "xlsx", "obsidian"}
)
_VALID_DISCLOSURE_FORMATS: frozenset[str] = frozenset(
    {"tubitak-uyz", "ieee", "elsevier", "generic"}
)


class WorkspaceBoundaryError(ValueError):
    """Raised when a requested workspace or output path violates the server boundary lock."""


def _contains_traversal_segment(raw_path: str) -> bool:
    normalized = raw_path.replace("\\", "/")
    parts = [segment for segment in normalized.split("/") if segment]
    return ".." in parts


def _has_forbidden_raw_prefix(raw_path: str) -> bool:
    if "\x00" in raw_path:
        return True
    if raw_path.startswith(("\\\\", "//")):
        return True
    return False


def _assert_safe_relative_segments(segments: Sequence[str], *, context: str) -> None:
    """Reject Windows NTFS ADS colons, reserved device names, and trailing dots/spaces."""
    for seg in segments:
        if not seg or seg in {".", ".."}:
            continue
        if ":" in seg:
            raise WorkspaceBoundaryError(
                f"NTFS alternate data stream or ':' in {context} segment rejected."
            )
        if seg.endswith((".", " ")) or seg != seg.rstrip(" ."):
            raise WorkspaceBoundaryError(
                f"Trailing dot or whitespace in {context} segment rejected."
            )
        stem = seg.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_DEVICE_NAMES:
            raise WorkspaceBoundaryError(
                f"Reserved Windows device name in {context} segment rejected: {seg!r}"
            )


def _extract_raw_non_drive_segments(raw_path: str) -> list[str]:
    normalized = raw_path.replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", normalized):
        normalized = normalized[3:]
    elif normalized.startswith("/"):
        normalized = normalized.lstrip("/")
    return [segment for segment in normalized.split("/") if segment]


def validate_workspace_path(
    workspace_root: str | Path | None,
    *,
    allowed_workspace_root: Path | str | None = None,
) -> Path:
    """Resolve and strictly confine ``workspace_root`` inside ``allowed_workspace_root``.

    Rejects null bytes, UNC paths, Windows drive-relative paths, NTFS ADS streams,
    reserved Windows device names, trailing dot/space segments, ``..`` traversal
    segments, absolute paths outside the pinned root, and escaping symlinks.
    """
    pinned: Path | None = (
        Path(allowed_workspace_root).resolve() if allowed_workspace_root is not None else None
    )

    if workspace_root is None or str(workspace_root).strip() in {"", "."}:
        if pinned is None:
            raise WorkspaceBoundaryError(
                "workspace_root is required when no allowed_workspace_root is pinned."
            )
        return pinned

    raw = str(workspace_root).strip()
    if _has_forbidden_raw_prefix(raw):
        raise WorkspaceBoundaryError("Unsafe or network workspace_root path rejected.")
    if _WINDOWS_DRIVE_RELATIVE_RE.match(raw) is not None:
        raise WorkspaceBoundaryError("Drive-relative Windows workspace_root path rejected.")
    if _contains_traversal_segment(raw):
        raise WorkspaceBoundaryError("Path traversal ('..') in workspace_root rejected.")
    _assert_safe_relative_segments(
        _extract_raw_non_drive_segments(raw),
        context="workspace_root",
    )

    if pinned is not None:
        try:
            candidate = resolve_safe_path(pinned, raw)
        except ValueError as exc:
            raise WorkspaceBoundaryError(
                "Requested workspace_root escapes pinned allowed_workspace_root."
            ) from exc
        if not candidate.is_relative_to(pinned):
            raise WorkspaceBoundaryError(
                "Requested workspace_root escapes pinned allowed_workspace_root."
            )
        _assert_safe_relative_segments(
            candidate.relative_to(pinned).parts,
            context="workspace_root",
        )
        return candidate

    candidate = Path(raw).resolve()
    return candidate


def resolve_confined_output_path(
    workspace_root: Path,
    out_rel_path: str | Path,
    *,
    allowed_workspace_root: Path | None = None,
    export_format: str | None = None,
) -> Path:
    """Resolve a relative export path strictly inside ``outputs/`` (or ``sources/library.bib``).

    Explicitly blocks canonical/governance files (``workspace.json``, ``state/``,
    ``knowledge/``, ``logs/``, ``sources/catalog.json``, ``AGENTS.md``, ``CLAUDE.md``,
    ``.gitignore``, ``.git/``, ``.research/``), traversal, symlinks escaping ``outputs/``,
    NTFS ADS, Windows drive-relative paths, reserved device names, and trailing dots/spaces.
    """
    raw = str(out_rel_path).strip()
    if not raw:
        raise WorkspaceBoundaryError("out_rel_path must not be empty.")
    if _has_forbidden_raw_prefix(raw):
        raise WorkspaceBoundaryError("Unsafe or network out_rel_path rejected.")
    if _contains_traversal_segment(raw):
        raise WorkspaceBoundaryError("Path traversal ('..') in out_rel_path rejected.")

    rel_obj = Path(raw)
    if (
        rel_obj.is_absolute()
        or bool(rel_obj.anchor)
        or _WINDOWS_DRIVE_PREFIX_RE.match(raw) is not None
        or raw.startswith(("/", "\\"))
    ):
        raise WorkspaceBoundaryError(
            "out_rel_path must be a relative path inside the workspace outputs/ directory."
        )

    raw_segments = [seg for seg in raw.replace("\\", "/").split("/") if seg]
    if not raw_segments:
        raise WorkspaceBoundaryError("out_rel_path must target a file or subdirectory in outputs/.")
    _assert_safe_relative_segments(raw_segments, context="out_rel_path")

    ws_resolved = workspace_root.resolve()
    try:
        candidate = resolve_safe_path(ws_resolved, raw)
    except ValueError as exc:
        raise WorkspaceBoundaryError("out_rel_path escapes workspace boundary.") from exc

    if not candidate.is_relative_to(ws_resolved):
        raise WorkspaceBoundaryError("out_rel_path escapes workspace boundary.")

    if allowed_workspace_root is not None:
        pinned = allowed_workspace_root.resolve()
        if not candidate.is_relative_to(pinned):
            raise WorkspaceBoundaryError("out_rel_path escapes pinned allowed_workspace_root.")

    rel_parts = candidate.relative_to(ws_resolved).parts
    if not rel_parts:
        raise WorkspaceBoundaryError("out_rel_path must not target the workspace root directory.")
    _assert_safe_relative_segments(rel_parts, context="out_rel_path")

    top_lower = rel_parts[0].lower()
    if top_lower in _PROTECTED_TOP_LEVEL_NAMES:
        raise WorkspaceBoundaryError(
            f"Overwriting protected workspace path under {rel_parts[0]!r} is forbidden."
        )

    outputs_resolved = (ws_resolved / "outputs").resolve()
    in_outputs = candidate.is_relative_to(outputs_resolved) and candidate != outputs_resolved
    library_bib_resolved = (ws_resolved / "sources" / "library.bib").resolve()
    is_allowed_bib = export_format == "bib" and candidate == library_bib_resolved

    if not (in_outputs or is_allowed_bib):
        raise WorkspaceBoundaryError(
            "out_rel_path must reside strictly inside outputs/ "
            "(or sources/library.bib when format='bib')."
        )

    return candidate


def open_confined_workspace(
    workspace_root: str | Path | None,
    *,
    allowed_workspace_root: Path | str | None = None,
) -> Workspace:
    """Open a ``Workspace`` strictly within ``allowed_workspace_root`` (zero upward escape)."""
    pinned = Path(allowed_workspace_root).resolve() if allowed_workspace_root is not None else None
    candidate = validate_workspace_path(workspace_root, allowed_workspace_root=pinned)

    if (candidate / "workspace.json").is_file():
        ws = Workspace(candidate)
    else:
        found = Workspace.find_root(candidate)
        if found is None:
            raise FileNotFoundError("No workspace.json found within allowed_workspace_root.")
        if pinned is not None and not found.resolve().is_relative_to(pinned):
            raise WorkspaceBoundaryError(
                "Resolved workspace escapes pinned allowed_workspace_root."
            )
        ws = Workspace(found)

    if pinned is not None and not ws.root.resolve().is_relative_to(pinned):
        raise WorkspaceBoundaryError("Workspace escapes pinned allowed_workspace_root.")
    return ws


_open_confined_workspace = open_confined_workspace


def _workspace_meta(ws: Workspace) -> tuple[str | None, Locale | None, dict[str, str] | None]:
    ws_id: str | None = None
    locale: Locale | None = None
    gates: dict[str, str] | None = None
    try:
        cfg = ws.load_config()
        ws_id = cfg.workspace_id
        locale = cfg.locale
    except (FileNotFoundError, ValueError):
        pass
    try:
        gates = ws.load_state().capability_gates.as_status_dict()
    except (FileNotFoundError, ValueError):
        pass
    return ws_id, locale, gates


def _boundary_error_envelope(command: str, exc: WorkspaceBoundaryError) -> CliEnvelope:
    return CliEnvelope(
        command=command,
        ok=False,
        exit_code=int(ExitCode.GATE_BLOCKED),
        errors=[
            CliMessage(
                code="WORKSPACE_BOUNDARY_VIOLATION",
                message=redact_secrets(str(exc)),
                remediation=(
                    "Pass a workspace_root and relative out_rel_path strictly within the "
                    "server's pinned allowed_workspace_root."
                ),
            )
        ],
    )


def _workspace_missing_envelope(command: str, exc: FileNotFoundError) -> CliEnvelope:
    return CliEnvelope(
        command=command,
        ok=False,
        exit_code=int(ExitCode.USAGE_ERROR),
        errors=[
            CliMessage(
                code="WORKSPACE_NOT_FOUND",
                message=redact_secrets(str(exc)),
                remediation="Initialize a workspace via 'ri init' or pass a valid workspace_root.",
            )
        ],
    )


def _to_cli_messages(items: list[dict[str, Any]], *, default_code: str) -> list[CliMessage]:
    out: list[CliMessage] = []
    for item in items:
        code = str(item.get("code") or item.get("id") or default_code)
        msg = str(item.get("message") or code)
        source_id = item.get("source_id")
        details = {
            k: v
            for k, v in item.items()
            if k not in {"code", "message", "source_id"} and v is not None
        }
        out.append(
            CliMessage(
                code=code,
                message=redact_secrets(msg),
                source_id=str(source_id) if source_id is not None else None,
                details=details,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Tool 1: discover_sources
# ---------------------------------------------------------------------------


def discover_sources(
    workspace_root: str | Path | None,
    query: str,
    providers: Sequence[str] | None = None,
    limit: int = 10,
    save: bool = False,
    *,
    allowed_workspace_root: Path | str | None = None,
    http: AcademicHttpClient | None = None,
    http_provider: Callable[[Path], AcademicHttpClient] | None = None,
) -> CliEnvelope:
    """Search academic literature via ``discovery.orchestrator.search_literature``."""
    command = "ri discover search"
    try:
        ws = _open_confined_workspace(
            workspace_root,
            allowed_workspace_root=allowed_workspace_root,
        )
    except WorkspaceBoundaryError as exc:
        return _boundary_error_envelope(command, exc)
    except FileNotFoundError as exc:
        return _workspace_missing_envelope(command, exc)

    ws_id, locale, gates = _workspace_meta(ws)

    if not isinstance(query, str) or not query.strip():
        return CliEnvelope(
            command=command,
            ok=False,
            exit_code=int(ExitCode.USAGE_ERROR),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="MISSING_QUERY",
                    message="Provide a non-empty search query string.",
                )
            ],
        )

    if len(query) > MAX_QUERY_LENGTH:
        return CliEnvelope(
            command=command,
            ok=False,
            exit_code=int(ExitCode.USAGE_ERROR),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="QUERY_TOO_LONG",
                    message=f"query exceeds maximum length of {MAX_QUERY_LENGTH} characters.",
                )
            ],
        )

    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 100:
        return CliEnvelope(
            command=command,
            ok=False,
            exit_code=int(ExitCode.USAGE_ERROR),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="INVALID_LIMIT",
                    message=f"limit must be an integer between 1 and 100, got {limit!r}.",
                )
            ],
        )

    normalized_providers: Sequence[str] | None
    if providers is None:
        normalized_providers = None
    elif isinstance(providers, str):
        normalized_providers = [p.strip() for p in providers.split(",") if p.strip()]
    else:
        normalized_providers = [str(p) for p in providers if str(p).strip()]

    from research_intel.discovery.orchestrator import search_literature

    effective_http = (
        http
        if http is not None
        else (http_provider(ws.root) if http_provider is not None else None)
    )
    res = search_literature(
        ws,
        query,
        providers=normalized_providers,
        limit=limit,
        save=bool(save),
        http=effective_http,
    )

    if not res.providers_succeeded and res.providers_queried:
        return CliEnvelope(
            command=command,
            ok=False,
            exit_code=int(ExitCode.TRANSIENT_ERROR),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            warnings=res.warnings,
            errors=[
                CliMessage(
                    code="ALL_PROVIDERS_UNAVAILABLE",
                    message="All discovery providers failed or were unreachable.",
                )
            ],
            provenance_event_id=res.provenance_event_id,
            telemetry=res.telemetry,
            data={
                "query": res.query,
                "count": 0,
                "saved_count": 0,
                "candidates": [],
            },
        )

    return CliEnvelope(
        command=command,
        ok=True,
        exit_code=int(ExitCode.OK),
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res.warnings,
        provenance_event_id=res.provenance_event_id,
        telemetry=res.telemetry,
        data={
            "query": res.query,
            "providers_queried": res.providers_queried,
            "providers_succeeded": res.providers_succeeded,
            "count": len(res.candidates),
            "saved_count": res.saved_count,
            "candidates": [c.model_dump(mode="json", by_alias=True) for c in res.candidates],
        },
    )


# ---------------------------------------------------------------------------
# Tool 2: verify_catalog
# ---------------------------------------------------------------------------


def verify_catalog(
    workspace_root: str | Path | None,
    doi: str | None = None,
    title: str | None = None,
    strict: bool = False,
    allow_retracted_as_subject: bool = False,
    *,
    offline: bool = False,
    recheck: bool = False,
    save_id: str | None = None,
    allowed_workspace_root: Path | str | None = None,
    http: AcademicHttpClient | None = None,
    rw_index: RetractionWatchIndex | None = None,
    http_provider: Callable[[Path], AcademicHttpClient] | None = None,
    rw_index_provider: Callable[[Path], RetractionWatchIndex | None] | None = None,
) -> CliEnvelope:
    """Run Layer A verification via ``verify.service.verify_source`` or ``verify_catalog``."""
    is_single = bool((doi and doi.strip()) or (title and title.strip()))
    command = "ri verify source" if is_single else "ri verify catalog"

    try:
        ws = _open_confined_workspace(
            workspace_root,
            allowed_workspace_root=allowed_workspace_root,
        )
    except WorkspaceBoundaryError as exc:
        return _boundary_error_envelope(command, exc)
    except FileNotFoundError as exc:
        return _workspace_missing_envelope(command, exc)

    ws_id, locale, _ = _workspace_meta(ws)

    from research_intel.verify.service import verify_catalog as verify_catalog_service
    from research_intel.verify.service import verify_source

    effective_rw = (
        rw_index
        if rw_index is not None
        else (rw_index_provider(ws.root) if rw_index_provider is not None else None)
    )
    effective_http = (
        http
        if http is not None
        else (
            http_provider(ws.root)
            if (http_provider is not None and (is_single or not offline))
            else None
        )
    )

    if is_single:
        res_src = verify_source(
            ws,
            doi=doi,
            title=title,
            save_id=save_id,
            allow_retracted_as_subject=bool(allow_retracted_as_subject),
            http=effective_http,
            rw_index=effective_rw,
        )
        _, _, gates = _workspace_meta(ws)
        return CliEnvelope(
            command=command,
            ok=res_src.ok,
            exit_code=int(res_src.exit_code),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            warnings=res_src.warnings,
            errors=res_src.errors,
            provenance_event_id=res_src.provenance_event_id,
            telemetry=res_src.telemetry,
            data=res_src.to_data_dict(),
        )

    res_cat = verify_catalog_service(
        ws,
        strict=bool(strict),
        recheck=bool(recheck),
        offline=bool(offline),
        http=effective_http,
        rw_index=effective_rw,
    )
    _, _, gates = _workspace_meta(ws)
    return CliEnvelope(
        command=command,
        ok=res_cat.ok,
        exit_code=int(res_cat.exit_code),
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=res_cat.warnings,
        errors=res_cat.errors,
        provenance_event_id=res_cat.provenance_event_id,
        telemetry=res_cat.telemetry,
        data={
            "total_sources": res_cat.total_sources,
            "tier_counts": res_cat.tier_counts,
            "blocked_source_ids": res_cat.blocked_source_ids,
            "retracted_source_ids": res_cat.retracted_source_ids,
            "unverified_source_ids": res_cat.unverified_source_ids,
            "transient_error_source_ids": res_cat.transient_error_source_ids,
            "strict_violation_source_ids": res_cat.strict_violation_source_ids,
            "cg2_status": res_cat.gate_status.value,
        },
    )


# ---------------------------------------------------------------------------
# Tool 3: query_evidence
# ---------------------------------------------------------------------------


def query_evidence(
    workspace_root: str | Path | None,
    query: str,
    mode: QueryMode = "auto",
    limit: int = 10,
    *,
    kind: QueryKind = "all",
    evidence_tier: str | None = None,
    semantic: bool = False,
    allowed_workspace_root: Path | str | None = None,
) -> CliEnvelope:
    """Query sources, evidence, and claims via in-memory BM25, SQLite FTS5, or hybrid RRF."""
    command = "ri search" if (mode == "mem" and not semantic) else "ri index query"
    try:
        ws = _open_confined_workspace(
            workspace_root,
            allowed_workspace_root=allowed_workspace_root,
        )
    except WorkspaceBoundaryError as exc:
        return _boundary_error_envelope(command, exc)
    except FileNotFoundError as exc:
        return _workspace_missing_envelope(command, exc)

    ws_id, locale, gates = _workspace_meta(ws)

    if not isinstance(query, str) or not query.strip():
        return CliEnvelope(
            command=command,
            ok=False,
            exit_code=int(ExitCode.USAGE_ERROR),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="MISSING_QUERY",
                    message="Provide a non-empty search query string.",
                )
            ],
        )

    if len(query) > MAX_QUERY_LENGTH:
        return CliEnvelope(
            command=command,
            ok=False,
            exit_code=int(ExitCode.USAGE_ERROR),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="QUERY_TOO_LONG",
                    message=f"query exceeds maximum length of {MAX_QUERY_LENGTH} characters.",
                )
            ],
        )

    if mode not in _VALID_QUERY_MODES:
        return CliEnvelope(
            command=command,
            ok=False,
            exit_code=int(ExitCode.USAGE_ERROR),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="INVALID_QUERY_MODE",
                    message=(
                        f"Unsupported mode {mode!r}; expected one of "
                        f"{sorted(_VALID_QUERY_MODES)}."
                    ),
                )
            ],
        )

    if kind not in _VALID_QUERY_KINDS:
        return CliEnvelope(
            command=command,
            ok=False,
            exit_code=int(ExitCode.USAGE_ERROR),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="INVALID_QUERY_KIND",
                    message=(
                        f"Unsupported kind {kind!r}; expected one of "
                        f"{sorted(_VALID_QUERY_KINDS)}."
                    ),
                )
            ],
        )

    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 200:
        return CliEnvelope(
            command=command,
            ok=False,
            exit_code=int(ExitCode.USAGE_ERROR),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="INVALID_LIMIT",
                    message=f"limit must be an integer between 1 and 200, got {limit!r}.",
                )
            ],
        )

    resolved_mode: Literal["mem", "fts", "hybrid"]
    if semantic:
        resolved_mode = "hybrid"
    elif mode == "auto":
        from research_intel.index.sqlite_fts import FTS5_AUTO_THRESHOLD, index_db_path

        if index_db_path(ws).is_file():
            resolved_mode = "fts"
        else:
            total_docs = (
                len(ws.load_catalog().sources) + ws.count_evidence() + ws.count_claims()
            )
            resolved_mode = "fts" if total_docs > FTS5_AUTO_THRESHOLD else "mem"
    else:
        resolved_mode = mode

    t0 = time.perf_counter()

    if resolved_mode == "mem":
        index = InMemorySearchIndex.from_workspace(ws)
        kinds_filter: set[SearchKind] | None = None if kind == "all" else {kind}
        tier_clean = (
            evidence_tier.strip()
            if isinstance(evidence_tier, str) and evidence_tier.strip()
            else None
        )
        try:
            hits = index.search(
                query,
                kinds=kinds_filter,
                limit=limit,
                evidence_tier=tier_clean,
            )
        except TypeError:
            raw_limit = max(index.document_count, limit, 1) if tier_clean else limit
            raw_hits = index.search(query, kinds=kinds_filter, limit=raw_limit)
            hits = (
                [h for h in raw_hits if h.evidence_tier == tier_clean][:limit]
                if tier_clean
                else raw_hits
            )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return CliEnvelope(
            command="ri search",
            ok=True,
            exit_code=int(ExitCode.OK),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            telemetry={
                "elapsed_ms": elapsed_ms,
                "indexed_docs": index.document_count,
                "mode": "in_memory",
            },
            data={
                "query": query,
                "kind": kind,
                "evidence_tier": evidence_tier,
                "mode": "in_memory",
                "count": len(hits),
                "hits": [h.model_dump(mode="json") for h in hits],
            },
        )

    from research_intel.index.semantic_vec import (
        is_sqlite_vec_available,
        query_hybrid,
        resolve_default_embedder,
    )

    enable_semantic = resolved_mode == "hybrid"
    embedder = (
        resolve_default_embedder(ws, auto_rebuild=True)
        if (enable_semantic and is_sqlite_vec_available())
        else None
    )
    hybrid = query_hybrid(
        ws,
        query,
        embedder=embedder,
        enable_semantic=enable_semantic,
        kind=kind,
        evidence_tier=evidence_tier,
        limit=limit,
        auto_rebuild=True,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    warnings: list[CliMessage] = []
    if hybrid.warning_code and hybrid.warning_message:
        warnings.append(
            CliMessage(
                code=hybrid.warning_code,
                message=hybrid.warning_message,
                remediation=hybrid.remediation,
            )
        )

    return CliEnvelope(
        command="ri index query",
        ok=True,
        exit_code=int(ExitCode.OK),
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        telemetry={"elapsed_ms": elapsed_ms, "mode": hybrid.mode},
        warnings=warnings,
        data={
            "query": query,
            "kind": kind,
            "evidence_tier": evidence_tier,
            "mode": hybrid.mode,
            "semantic_requested": hybrid.semantic_requested,
            "semantic_used": hybrid.semantic_used,
            "count": len(hybrid.hits),
            "hits": [h.model_dump(mode="json") for h in hybrid.hits],
        },
    )


# ---------------------------------------------------------------------------
# Tool 4: audit_workspace
# ---------------------------------------------------------------------------


def audit_workspace(
    workspace_root: str | Path | None,
    strict: bool = False,
    stage: str | None = None,
    *,
    allowed_workspace_root: Path | str | None = None,
) -> CliEnvelope:
    """Evaluate capability gates (CG1..CG5) and scan workspace privacy."""
    command = "ri check gates"
    try:
        ws = _open_confined_workspace(
            workspace_root,
            allowed_workspace_root=allowed_workspace_root,
        )
    except WorkspaceBoundaryError as exc:
        return _boundary_error_envelope(command, exc)
    except FileNotFoundError as exc:
        return _workspace_missing_envelope(command, exc)

    from research_intel.audit.capability_gates import evaluate_gates
    from research_intel.audit.consistency import check_consistency
    from research_intel.audit.privacy import scan_workspace_privacy

    strict_flag = bool(strict)
    privacy_rep = scan_workspace_privacy(ws)
    consistency_rep = check_consistency(ws)
    if strict_flag:
        gate_privacy_rep: dict[str, Any] = privacy_rep
    else:
        prov_errors = [f for f in privacy_rep["errors"] if f.get("scope") == "provenance"]
        prov_warnings = [f for f in privacy_rep["warnings"] if f.get("scope") == "provenance"]
        gate_privacy_rep = {
            "ok": len(prov_errors) == 0,
            "errors": prov_errors,
            "warnings": prov_warnings,
            "scopes": {"provenance": privacy_rep["scopes"].get("provenance", {})},
        }

    gates_rep = evaluate_gates(
        ws,
        stage=stage,
        strict=strict_flag,
        persist=True,
        consistency_report=consistency_rep,
        privacy_report=gate_privacy_rep,
    )

    warnings_list: list[CliMessage] = []
    errors_list: list[CliMessage] = []

    warnings_list.extend(_to_cli_messages(gates_rep["warnings"], default_code="GATE_WARNING"))
    errors_list.extend(_to_cli_messages(gates_rep["errors"], default_code="GATE_FAILED"))

    seen_errors = {e.message for e in errors_list}
    for item in _to_cli_messages(privacy_rep["errors"], default_code="PRIVACY_VIOLATION"):
        if item.message not in seen_errors:
            errors_list.append(item)
            seen_errors.add(item.message)

    seen_warnings = {w.message for w in warnings_list}
    for item in _to_cli_messages(privacy_rep["warnings"], default_code="PRIVACY_WARNING"):
        if item.message not in seen_warnings:
            warnings_list.append(item)
            seen_warnings.add(item.message)

    all_ok = bool(gates_rep["ok"]) and bool(privacy_rep["ok"])
    return CliEnvelope(
        command=command,
        ok=all_ok,
        exit_code=int(ExitCode.OK if all_ok else ExitCode.GATE_BLOCKED),
        workspace_id=gates_rep["workspace_id"],
        locale=gates_rep["locale"],
        capability_gates=gates_rep["capability_gates"],
        warnings=warnings_list,
        errors=errors_list,
        data={
            "evaluated_gates": gates_rep["evaluated_gates"],
            "gates": gates_rep["gates"],
            "counters": gates_rep["counters"],
            "privacy": {
                "ok": privacy_rep["ok"],
                "scanned_files": privacy_rep["scanned_files"],
                "scopes": privacy_rep["scopes"],
            },
        },
    )


# ---------------------------------------------------------------------------
# Tool 5: export_artifact
# ---------------------------------------------------------------------------


def export_artifact(
    workspace_root: str | Path | None,
    format: ExportFormat = "ai-disclosure",
    disclosure_format: DisclosureFormat = "tubitak-uyz",
    out_rel_path: str | None = None,
    *,
    allowed_workspace_root: Path | str | None = None,
) -> CliEnvelope:
    """Export workspace artifacts strictly confined inside ``workspace_root``."""
    command = f"ri export {format}"
    pinned = Path(allowed_workspace_root).resolve() if allowed_workspace_root is not None else None

    try:
        ws = _open_confined_workspace(
            workspace_root,
            allowed_workspace_root=pinned,
        )
    except WorkspaceBoundaryError as exc:
        return _boundary_error_envelope(command, exc)
    except FileNotFoundError as exc:
        return _workspace_missing_envelope(command, exc)

    ws_id, locale, gates = _workspace_meta(ws)

    if format not in _VALID_EXPORT_FORMATS:
        return CliEnvelope(
            command="ri export",
            ok=False,
            exit_code=int(ExitCode.USAGE_ERROR),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            errors=[
                CliMessage(
                    code="UNSUPPORTED_EXPORT_FORMAT",
                    message=(
                        f"Unsupported export format {format!r}; expected one of "
                        f"{sorted(_VALID_EXPORT_FORMATS)}."
                    ),
                )
            ],
        )

    confined_out: Path | None = None
    if out_rel_path is not None:
        try:
            confined_out = resolve_confined_output_path(
                ws.root,
                out_rel_path,
                allowed_workspace_root=pinned,
                export_format=format,
            )
        except WorkspaceBoundaryError as exc:
            return _boundary_error_envelope(command, exc)

    if format == "ai-disclosure":
        if disclosure_format not in _VALID_DISCLOSURE_FORMATS:
            return CliEnvelope(
                command="ri export ai-disclosure",
                ok=False,
                exit_code=int(ExitCode.USAGE_ERROR),
                workspace_id=ws_id,
                locale=locale,
                capability_gates=gates,
                errors=[
                    CliMessage(
                        code="INVALID_DISCLOSURE_FORMAT",
                        message=(
                            f"Unsupported disclosure_format {disclosure_format!r}; "
                            f"expected one of {sorted(_VALID_DISCLOSURE_FORMATS)}."
                        ),
                    )
                ],
            )
        text = export_ai_disclosure(ws, fmt=disclosure_format)
        out_written: str | None = None
        if confined_out is not None:
            write_text_utf8(confined_out, text)
            out_written = str(confined_out)
        return CliEnvelope(
            command="ri export ai-disclosure",
            ok=True,
            exit_code=int(ExitCode.OK),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            data={
                "format": disclosure_format,
                "content": text,
                "output_path": out_written,
            },
        )

    if format == "prov-jsonld":
        graph_doc = export_prov_jsonld(ws)
        out_written = None
        if confined_out is not None:
            write_json(confined_out, graph_doc)
            out_written = str(confined_out)
        return CliEnvelope(
            command="ri export prov-jsonld",
            ok=True,
            exit_code=int(ExitCode.OK),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            data={
                "node_count": len(graph_doc.get("@graph", [])),
                "output_path": out_written,
                "jsonld": graph_doc,
            },
        )

    if format == "bib":
        from research_intel.export.bib_csl import export_bibtex

        catalog = ws.load_catalog()
        content = export_bibtex(catalog, include_blocked=False)
        target = confined_out if confined_out is not None else ws.library_bib_path
        write_text_utf8(target, content)
        digest = sha256_file(target)
        entry_count = content.count("\n@") + (1 if content.lstrip().startswith("@") else 0)
        prov = record_event(
            ws,
            activity_type="export_artifact",
            tool_name="ri export bib",
            output_sha256=digest,
            summary_note=f"Exported {entry_count} BibTeX entries to {target.name}.",
        )
        return CliEnvelope(
            command="ri export bib",
            ok=True,
            exit_code=int(ExitCode.OK),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            provenance_event_id=prov.prov_id,
            data={
                "output_path": str(target),
                "entries_count": entry_count,
                "sha256": digest,
            },
        )

    if format == "csl":
        from research_intel.export.bib_csl import export_csl_json

        catalog = ws.load_catalog()
        items = export_csl_json(catalog, include_blocked=False)
        target = (
            confined_out
            if confined_out is not None
            else (ws.outputs_dir / "references.csl.json").resolve()
        )
        write_json(target, items)
        digest = sha256_file(target)
        prov = record_event(
            ws,
            activity_type="export_artifact",
            tool_name="ri export csl",
            output_sha256=digest,
            summary_note=f"Exported {len(items)} CSL-JSON items to {target.name}.",
        )
        return CliEnvelope(
            command="ri export csl",
            ok=True,
            exit_code=int(ExitCode.OK),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            provenance_event_id=prov.prov_id,
            data={
                "output_path": str(target),
                "entries_count": len(items),
                "sha256": digest,
            },
        )

    if format == "xlsx":
        from research_intel.export.xlsx_matrix import export_workspace_matrix_xlsx

        info = export_workspace_matrix_xlsx(ws, out_path=confined_out)
        digest = sha256_file(info["output_path"])
        prov = record_event(
            ws,
            activity_type="export_artifact",
            tool_name="ri export table",
            output_sha256=digest,
            summary_note=(
                f"Exported one-way Excel matrix ({info['sources_count']} sources, "
                f"{info['evidence_count']} evidence units)."
            ),
        )
        info["sha256"] = digest
        return CliEnvelope(
            command="ri export table",
            ok=True,
            exit_code=int(ExitCode.OK),
            workspace_id=ws_id,
            locale=locale,
            capability_gates=gates,
            provenance_event_id=prov.prov_id,
            data=info,
        )

    # obsidian
    from research_intel.interop.obsidian import export_obsidian_vault

    target_dir = (
        confined_out
        if confined_out is not None
        else (ws.outputs_dir / "obsidian-vault").resolve()
    )
    obs_res = export_obsidian_vault(ws, target_dir)
    return CliEnvelope(
        command="ri interop obsidian-export",
        ok=True,
        exit_code=int(ExitCode.OK),
        workspace_id=ws_id,
        locale=locale,
        capability_gates=gates,
        warnings=obs_res.warnings,
        provenance_event_id=obs_res.provenance_event_id,
        data={
            "out_dir": str(obs_res.out_dir),
            "sources_exported": obs_res.sources_exported,
            "evidence_exported": obs_res.evidence_exported,
            "claims_exported": obs_res.claims_exported,
            "synthesis_exported": obs_res.synthesis_exported,
            "flagged_warnings_count": obs_res.flagged_warnings_count,
            "files_written_count": len(obs_res.files_written),
            "files_written": obs_res.files_written,
        },
    )


# ---------------------------------------------------------------------------
# Tool Registry & MCP 2026-07-28 JSON Schemas
# ---------------------------------------------------------------------------


def get_tool_definitions() -> list[dict[str, Any]]:
    """Return the 5 coarse-grained MCP 2026-07-28 tool schemas."""
    ui_meta: dict[str, Any] = {"ui": {"resourceUri": EVIDENCE_EXPLORER_URI}}
    return [
        {
            "name": "discover_sources",
            "description": (
                "Search academic literature across Zero-Key Day-1 providers "
                "(Crossref, Europe PMC, arXiv) and optional OpenAlex, deduplicating into "
                "CSL-JSON SourceRecord candidates."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_root": {
                        "type": "string",
                        "description": (
                            "Workspace directory inside the server's pinned "
                            "allowed_workspace_root (defaults to server root)."
                        ),
                    },
                    "query": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_QUERY_LENGTH,
                        "description": "Academic literature search query.",
                    },
                    "providers": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["openalex", "crossref", "europe_pmc", "arxiv"],
                        },
                        "description": "Optional explicit provider allowlist.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "default": 10,
                        "description": "Maximum deduplicated candidates to return.",
                    },
                    "save": {
                        "type": "boolean",
                        "default": False,
                        "description": "Persist discovered candidates into sources/catalog.json.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
        },
        {
            "name": "verify_catalog",
            "description": (
                "Run fail-closed Layer A source or catalog verification (retraction checks, "
                "Preprint-to-VoR checks, and L1/L2/L3 Tiered Evidence classification)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_root": {
                        "type": "string",
                        "description": (
                            "Workspace directory inside the server's pinned "
                            "allowed_workspace_root (defaults to server root)."
                        ),
                    },
                    "doi": {
                        "type": ["string", "null"],
                        "description": "Optional DOI to verify a single source.",
                    },
                    "title": {
                        "type": ["string", "null"],
                        "description": "Optional title to verify a single source.",
                    },
                    "strict": {
                        "type": "boolean",
                        "default": False,
                        "description": "Fail closed on superseded preprints or concerns.",
                    },
                    "allow_retracted_as_subject": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Permit retracted paper ONLY as a meta-research subject."
                        ),
                    },
                    "offline": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Verify catalog offline without network authority queries."
                        ),
                    },
                    "recheck": {
                        "type": "boolean",
                        "default": False,
                        "description": "Force remote re-verification of verified catalog items.",
                    },
                    "save_id": {
                        "type": ["string", "null"],
                        "description": "Optional source_id under which to save a single source.",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            "_meta": {"ui": dict(ui_meta["ui"])},
        },
        {
            "name": "query_evidence",
            "description": (
                "Search workspace sources, evidence units, and claims using Turkish-folded "
                "in-memory BM25 ('mem'), SQLite FTS5 ('fts'), hybrid RRF ('hybrid'), or 'auto'."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_root": {
                        "type": "string",
                        "description": (
                            "Workspace directory inside the server's pinned "
                            "allowed_workspace_root (defaults to server root)."
                        ),
                    },
                    "query": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_QUERY_LENGTH,
                        "description": "Full-text or hybrid search query.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["auto", "mem", "fts", "hybrid"],
                        "default": "auto",
                        "description": "Retrieval backend mode.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "default": 10,
                        "description": "Maximum ranked hits to return.",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["all", "source", "evidence", "claim"],
                        "default": "all",
                        "description": "Optional record type filter.",
                    },
                    "evidence_tier": {
                        "type": ["string", "null"],
                        "description": "Optional Tiered Evidence filter (L1/L2/L3).",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": True,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "_meta": {"ui": dict(ui_meta["ui"])},
        },
        {
            "name": "audit_workspace",
            "description": (
                "Evaluate all five non-linear Core Capability Gates (CG1..CG5) and scan "
                "workspace provenance, outputs, and cache for privacy or secret leaks."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_root": {
                        "type": "string",
                        "description": (
                            "Workspace directory inside the server's pinned "
                            "allowed_workspace_root (defaults to server root)."
                        ),
                    },
                    "strict": {
                        "type": "boolean",
                        "default": False,
                        "description": "Enable strict gate and full-workspace privacy checks.",
                    },
                    "stage": {
                        "type": ["string", "null"],
                        "description": "Optional Domain Pack workflow stage for CG5.",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "_meta": {"ui": dict(ui_meta["ui"])},
        },
        {
            "name": "export_artifact",
            "description": (
                "Export AI usage disclosure, W3C PROV-O JSON-LD, BibTeX, CSL-JSON, Excel "
                "literature matrix, or Obsidian vault strictly inside workspace_root."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_root": {
                        "type": "string",
                        "description": (
                            "Workspace directory inside the server's pinned "
                            "allowed_workspace_root (defaults to server root)."
                        ),
                    },
                    "format": {
                        "type": "string",
                        "enum": [
                            "ai-disclosure",
                            "prov-jsonld",
                            "bib",
                            "csl",
                            "xlsx",
                            "obsidian",
                        ],
                        "default": "ai-disclosure",
                        "description": "Target export artifact format.",
                    },
                    "disclosure_format": {
                        "type": "string",
                        "enum": ["tubitak-uyz", "ieee", "elsevier", "generic"],
                        "default": "tubitak-uyz",
                        "description": "Disclosure template when format='ai-disclosure'.",
                    },
                    "out_rel_path": {
                        "type": ["string", "null"],
                        "description": (
                            "Optional relative output path strictly confined inside "
                            "workspace_root (absolute paths and '..' are blocked)."
                        ),
                    },
                },
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        },
    ]


def execute_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    allowed_workspace_root: Path | str | None = None,
    http: AcademicHttpClient | None = None,
    rw_index: RetractionWatchIndex | None = None,
    http_provider: Callable[[Path], AcademicHttpClient] | None = None,
    rw_index_provider: Callable[[Path], RetractionWatchIndex | None] | None = None,
) -> CliEnvelope:
    """Dispatch one of the 5 coarse-grained MCP tools and return a validated ``CliEnvelope``."""
    args = dict(arguments or {})
    ws_root = args.get("workspace_root")

    if name == "discover_sources":
        return discover_sources(
            workspace_root=ws_root,
            query=args.get("query", ""),
            providers=args.get("providers"),
            limit=args.get("limit", 10),
            save=bool(args.get("save", False)),
            allowed_workspace_root=allowed_workspace_root,
            http=http,
            http_provider=http_provider,
        )

    if name == "verify_catalog":
        return verify_catalog(
            workspace_root=ws_root,
            doi=args.get("doi"),
            title=args.get("title"),
            strict=bool(args.get("strict", False)),
            allow_retracted_as_subject=bool(args.get("allow_retracted_as_subject", False)),
            offline=bool(args.get("offline", False)),
            recheck=bool(args.get("recheck", False)),
            save_id=args.get("save_id"),
            allowed_workspace_root=allowed_workspace_root,
            http=http,
            rw_index=rw_index,
            http_provider=http_provider,
            rw_index_provider=rw_index_provider,
        )

    if name == "query_evidence":
        return query_evidence(
            workspace_root=ws_root,
            query=args.get("query", ""),
            mode=args.get("mode", "auto"),
            limit=args.get("limit", 10),
            kind=args.get("kind", "all"),
            evidence_tier=args.get("evidence_tier"),
            allowed_workspace_root=allowed_workspace_root,
        )

    if name == "audit_workspace":
        return audit_workspace(
            workspace_root=ws_root,
            strict=bool(args.get("strict", False)),
            stage=args.get("stage"),
            allowed_workspace_root=allowed_workspace_root,
        )

    if name == "export_artifact":
        return export_artifact(
            workspace_root=ws_root,
            format=args.get("format", "ai-disclosure"),
            disclosure_format=args.get("disclosure_format", "tubitak-uyz"),
            out_rel_path=args.get("out_rel_path"),
            allowed_workspace_root=allowed_workspace_root,
        )

    raise KeyError(f"Unknown MCP tool {name!r}; expected one of {list(TOOL_NAMES)}.")


__all__ = [
    "EVIDENCE_EXPLORER_URI",
    "ExportFormat",
    "MAX_QUERY_LENGTH",
    "QueryKind",
    "QueryMode",
    "TOOL_NAMES",
    "WorkspaceBoundaryError",
    "audit_workspace",
    "discover_sources",
    "execute_tool",
    "export_artifact",
    "get_tool_definitions",
    "open_confined_workspace",
    "query_evidence",
    "resolve_confined_output_path",
    "validate_workspace_path",
    "verify_catalog",
]
