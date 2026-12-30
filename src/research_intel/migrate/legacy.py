"""Lossless legacy v0.1.x (tubitak-2209a-kit) -> v2.0 (research-intel) migration bridge.

Supports:
- ``--out DIR``: side-by-side lossless conversion leaving legacy source untouched.
- ``--in-place``: creates & verifies SHA-256 backup under ``.research/migration-backup-<ts>/``
  BEFORE mutating a single file, enabling exact byte-for-byte ``--rollback``.
- ``--dry-run``: runs full conversion and Pydantic v2 validation in memory with ZERO writes.
- ``--rollback MANIFEST``: verifies backup SHA-256 hashes and restores exact original bytes.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from research_intel import __version__
from research_intel.core.io_utils import (
    read_json,
    read_text_utf8,
    sha256_file,
    write_json,
    write_jsonl,
    write_text_utf8,
)
from research_intel.core.provenance import record_events_batch
from research_intel.core.security import (
    detect_provenance_violations,
    redact_secrets,
    resolve_safe_path,
    validate_ooxml_zip,
)
from research_intel.core.text import fold_tr, normalize_doi, parse_pipe_tables
from research_intel.core.workspace import (
    _WORKSPACE_GITATTRIBUTES,
    _WORKSPACE_GITIGNORE,
    Workspace,
    _render_agents_md,
    slugify_workspace_id,
)
from research_intel.schemas.catalog import (
    AttestationReason,
    AuthoritySource,
    CslAuthor,
    CslIssued,
    CslItem,
    CslType,
    IngestMethod,
    LifecycleStatus,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    UserAttestation,
)
from research_intel.schemas.common import (
    DOI_PATTERN,
    EvidenceTier,
    GateState,
    VerificationStatus,
    utc_now_iso,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan
from research_intel.schemas.provenance import (
    ActivityType,
    DisclosureCategory,
    ProvenanceEvent,
)
from research_intel.schemas.screening import SearchBranch, SearchLogEntry
from research_intel.schemas.state import (
    CapabilityGatesMap,
    GateCheckResult,
    PackStageState,
    WorkflowCounters,
    WorkflowState,
)
from research_intel.schemas.workspace import (
    ActivePackRef,
    PrivacyPolicy,
    ProjectType,
    Researcher,
    WorkspaceConfig,
)

_DOI_RE = re.compile(DOI_PATTERN)
_QUERY_SECRET_STRIP_RE = re.compile(
    r"[?&](?:api_key|apikey|token|access_token|secret|password|passwd|mailto|x-api-key|key)=[^&\s'\"<>]+",
    re.IGNORECASE,
)
_HEADER_SECRET_STRIP_RE = re.compile(
    r"(?:authorization\s*:\s*bearer|x-api-key\s*:|api-key\s*:)\s*[^\s'\"<>]+",
    re.IGNORECASE,
)
_BEARER_STRIP_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}\b")
_EMAIL_SCRUB_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_TCKN_EXPLICIT_SCRUB_RE = re.compile(
    r"\b(?:tckn|tc\s*kimlik(?:\s*no)?)\s*[:=#]?\s*\d{11}\b",
    re.IGNORECASE,
)
_ELEVEN_DIGITS_RE = re.compile(r"(?<![A-Za-z0-9])([1-9]\d{10})(?![A-Za-z0-9])")
_PROMPT_TAG_RE = re.compile(
    r"(?:(?:system|user|assistant)\s+prompt\s*:|</?(?:system|user_request|system_prompt)>|"
    r"\b(?:BEGIN|RAW)\s+PROMPT\b|```prompt\b)",
    re.IGNORECASE,
)
_USER_ASSISTANT_RE = re.compile(r"(?is)(?:^|\n)\s*user\s*:.+?\n\s*assistant\s*:.*")

_PROJECT_TYPE_MAP: dict[str, ProjectType] = {
    "software": "software_system",
    "software_system": "software_system",
    "experiment": "experiment_lab",
    "experiment_lab": "experiment_lab",
    "field-study": "survey_field",
    "survey": "survey_field",
    "survey_field": "survey_field",
    "data-analysis": "empirical_study",
    "empirical_study": "empirical_study",
    "design": "theoretical_method",
    "theoretical_method": "theoretical_method",
    "systematic_review": "systematic_review",
    "mixed_methods": "mixed_methods",
    "other": "empirical_study",
}

_CSL_TYPE_MAP: dict[str, CslType] = {
    "article": "article-journal",
    "article-journal": "article-journal",
    "inproceedings": "paper-conference",
    "paper-conference": "paper-conference",
    "preprint": "article",
    "book": "book",
    "chapter": "chapter",
    "thesis": "thesis",
    "legal": "legislation",
    "legislation": "legislation",
    "standard": "standard",
    "web": "webpage",
    "webpage": "webpage",
    "report": "report",
    "dataset": "dataset",
    "software": "software",
}

_AUTHORITY_MAP: dict[str, AuthoritySource] = {
    "crossref": "crossref",
    "openalex": "openalex",
    "semantic_scholar": "semantic_scholar",
    "semanticscholar": "semantic_scholar",
    "s2": "semantic_scholar",
    "europe_pmc": "europe_pmc",
    "europepmc": "europe_pmc",
    "pubmed": "pubmed",
    "arxiv": "arxiv",
    "unpaywall": "unpaywall",
    "datacite": "datacite",
    "core": "core",
    "orcid": "orcid",
    "retraction_watch": "retraction_watch_offline",
    "retraction_watch_offline": "retraction_watch_offline",
    "tr_dizin": "tr_dizin",
    "dergipark": "dergipark_oai",
    "dergipark_oai": "dergipark_oai",
    "harman_oai": "harman_oai",
    "publisher_page": "manual_hitl",
    "manual_hitl": "manual_hitl",
}

_MATRIX_COL_MAP: dict[str, str] = {
    "Kaynak ID": "legacy_source_key",
    "Yazar": "author",
    "Yıl": "year",
    "Çalışmanın başlığı": "title",
    "Araştırma amacı": "research_purpose",
    "Yöntem": "method",
    "Veri/örneklem": "data_sample",
    "Temel bulgular": "key_findings",
    "Sınırlılıklar": "limitations",
    "Projeyle ilişkisi": "project_relevance",
    "DOI": "doi",
    "Doğrulama durumu": "legacy_verification_status",
    "Okunan kaynak": "source_read",
    "Satırı hazırlayan / tarih": "prepared_by_date",
}


def _is_valid_tckn(digits: str) -> bool:
    if len(digits) != 11 or digits[0] == "0" or not digits.isdigit():
        return False
    nums = [int(c) for c in digits]
    d10 = ((sum(nums[0:9:2]) * 7) - sum(nums[1:8:2])) % 10
    d11 = sum(nums[:10]) % 10
    return nums[9] == d10 and nums[10] == d11


_PENDING_VERIFY_EXACT: frozenset[str] = frozenset(
    {
        "hayir",
        "no",
        "bekliyor",
        "tbd",
        "todo",
        "pending",
        "unverified",
        "-",
        "—",
        "–",
        "yok",
        "n/a",
        "na",
    }
)
_PENDING_VERIFY_SUBSTRINGS: tuple[str, ...] = (
    "bekliyor",
    "kontrol etmeli",
    "ad / tarih",
    "ad/tarih",
    "tbd",
    "todo",
    "pending",
    "unverified",
    "onaylanmadi",
    "yapilmadi",
)


def _scrub_legacy_text(text: str) -> tuple[str, bool]:
    """Scrub API keys, bearer tokens, emails, TCKNs, and raw prompt dumps."""
    if not text:
        return "", False
    had_violation = bool(detect_provenance_violations(text))
    cleaned = _QUERY_SECRET_STRIP_RE.sub("", text)
    cleaned = _HEADER_SECRET_STRIP_RE.sub("[REDACTED_AUTH]", cleaned)
    cleaned = _BEARER_STRIP_RE.sub("[REDACTED_TOKEN]", cleaned)
    cleaned = redact_secrets(cleaned)
    cleaned = _EMAIL_SCRUB_RE.sub("[REDACTED_EMAIL]", cleaned)
    cleaned = _TCKN_EXPLICIT_SCRUB_RE.sub("[REDACTED_TCKN]", cleaned)
    cleaned = _ELEVEN_DIGITS_RE.sub(
        lambda m: "[REDACTED_TCKN]" if _is_valid_tckn(m.group(1)) else m.group(1),
        cleaned,
    )
    cleaned = _USER_ASSISTANT_RE.sub("[REDACTED_PROMPT]", cleaned)
    cleaned = _PROMPT_TAG_RE.sub("[REDACTED_PROMPT]", cleaned)
    changed = had_violation or (cleaned != text)
    return cleaned.strip(), changed


def _scrub_legacy_document(raw_text: str) -> tuple[str, bool]:
    """Scrub secrets, PII, and prompts across a multi-line trace file keeping line breaks."""
    if not raw_text:
        return "", False
    had_violation = bool(detect_provenance_violations(raw_text))
    cleaned_multi = _USER_ASSISTANT_RE.sub("\n[REDACTED_PROMPT]", raw_text)
    changed = had_violation or (cleaned_multi != raw_text)
    out_lines: list[str] = []
    for line in cleaned_multi.splitlines():
        if not line.strip():
            out_lines.append("")
            continue
        cleaned_line, line_changed = _scrub_legacy_text(line)
        if line_changed:
            changed = True
        out_lines.append(cleaned_line)
    result = "\n".join(out_lines) + ("\n" if raw_text.endswith("\n") else "")
    return result, changed


def _is_human_verified_uyz(clean_verify: str) -> bool:
    """Return True only when human verification column reflects completed verification (AUD-027)."""
    folded = fold_tr(clean_verify, ascii_fold=True).strip()
    if not folded or folded in _PENDING_VERIFY_EXACT:
        return False
    return not any(sub in folded for sub in _PENDING_VERIFY_SUBSTRINGS)


def _rewrite_legacy_report_ref(raw_ref: str) -> str:
    """Rewrite legacy ``report/...`` references to v2.0 ``outputs/...`` (AUD-056)."""
    normalized = raw_ref.replace("\\", "/").strip()
    return re.sub(r"(?<!\w)report/", "outputs/", normalized)


def _slug_id(raw: str, *, min_len: int = 4, max_len: int = 56, fallback: str = "item") -> str:
    folded = fold_tr(raw, ascii_fold=True)
    slug = re.sub(r"[^a-z0-9_-]+", "-", folded).strip("-_")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        slug = fallback
    if len(slug) < min_len:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:6]
        slug = f"{slug}-{digest}"
    return slug[:max_len].rstrip("-_")


def _make_source_id(legacy_id: str, used: set[str]) -> str:
    base = f"src-{_slug_id(legacy_id, min_len=4, max_len=56, fallback='ref')}"
    cand = base
    n = 2
    while cand in used:
        cand = f"{base[:58]}-{n}"
        n += 1
    used.add(cand)
    return cand


def _make_citekey(legacy_id: str, used: set[str]) -> str:
    folded = fold_tr(legacy_id, ascii_fold=True)
    cleaned = re.sub(r"[^A-Za-z0-9_:-]+", "_", folded).strip("_:-")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"Ref_{cleaned or 'item'}"
    if len(cleaned) < 3:
        cleaned = f"{cleaned}_ref"
    cand = cleaned[:64]
    n = 2
    while cand in used:
        cand = f"{cleaned[:58]}_{n}"
        n += 1
    used.add(cand)
    return cand


def _make_evidence_id(legacy_id: str, index: int, used: set[str]) -> str:
    slug = _slug_id(legacy_id, min_len=4, max_len=48, fallback=f"row{index}")
    base = f"ev-leg-{slug}"
    if len(base) < 9:
        base = f"{base}-{index:03d}"
    cand = base[:64]
    n = 2
    while cand in used:
        cand = f"{base[:58]}-{n}"
        n += 1
    used.add(cand)
    return cand


def _parse_iso_date(raw: str | None) -> str:
    if not raw or not str(raw).strip():
        return utc_now_iso()
    text = str(raw).strip()
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        if "T" in text:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                return (
                    parsed.astimezone(UTC)
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
            except ValueError:
                pass
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}T00:00:00Z"
    dm = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", text)
    if dm:
        return f"{dm.group(3)}-{dm.group(2)}-{dm.group(1)}T00:00:00Z"
    return utc_now_iso()


def _parse_authors(raw_authors: Any, cite_as: str | None = None) -> list[CslAuthor] | None:
    authors_in = raw_authors if isinstance(raw_authors, list) else []
    out: list[CslAuthor] = []
    for item in authors_in:
        s = str(item).strip()
        if not s:
            continue
        if "," in s:
            family, given = s.split(",", 1)
            out.append(CslAuthor(family=family.strip() or None, given=given.strip() or None))
        else:
            out.append(CslAuthor(literal=s))
    if not out and cite_as:
        out.append(CslAuthor(literal=str(cite_as).strip()))
    return out or None


def _parse_issued(raw_year: Any) -> CslIssued | None:
    if raw_year is None:
        return None
    m = re.search(r"(1[89]\d{2}|20\d{2})", str(raw_year))
    if not m:
        return None
    return CslIssued(date_parts=[[int(m.group(1))]])


def _attestation_reason(legacy_type: str) -> AttestationReason:
    mapping: dict[str, AttestationReason] = {
        "book": "printed_book",
        "legal": "legal_or_technical_standard",
        "thesis": "yok_thesis_awaiting_pdf",
        "web": "institutional_report",
        "report": "institutional_report",
    }
    return mapping.get(legacy_type.lower(), "paywalled_paper")


def _infer_disclosure_and_activity(
    stage_text: str, nature_text: str
) -> tuple[ActivityType, DisclosureCategory]:
    combined = fold_tr(f"{stage_text} {nature_text}", ascii_fold=True)
    if any(k in combined for k in ("tarama", "literatur", "search", "anahtar")):
        return "api_discovery", "literature_search_assist"
    if any(k in combined for k in ("ozet", "sentez", "matris", "summar")):
        return "claim_synthesize", "summarization_assist"
    if any(k in combined for k in ("kod", "analiz", "python", "istatistik", "grafik", "code")):
        return "statistical_analysis", "code_analysis_assist"
    if any(k in combined for k in ("hakem", "denetim", "elestir", "review", "audit")):
        return "reviewer_simulation", "critical_review_simulation"
    if any(k in combined for k in ("bicim", "tablo", "docx", "sablon", "format")):
        return "export_artifact", "formatting_assist"
    if any(k in combined for k in ("dil", "yazim", "uslup", "duzelt", "edit")):
        return "language_edit", "language_editing"
    return "draft_write", "language_editing"


def _is_git_dirty(repo_dir: Path) -> bool:
    if not (repo_dir / ".git").exists():
        return False
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _enumerate_snapshot_files(root: Path) -> list[dict[str, Any]]:
    """Inventory all files under ``root`` (excluding .git and existing migration backups)."""
    entries: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        # Never walk into .git or existing migration backups
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d != ".git"
            and not (rel_dir == Path(".research") and d.startswith("migration-backup-"))
        )
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            if full.is_symlink():
                continue
            rel_posix = full.relative_to(root).as_posix()
            entries.append(
                {
                    "rel_path": rel_posix,
                    "sha256": sha256_file(full),
                    "size": full.stat().st_size,
                }
            )
    entries.sort(key=lambda item: item["rel_path"])
    return entries


def _create_verified_backup(
    source_root: Path,
    backup_parent: Path,
    *,
    mode: str,
    target_root: Path,
    snapshot_files: list[dict[str, Any]],
    copy_files: bool,
) -> tuple[Path, Path]:
    """Create SHA-256 verified backup directory and write ``manifest.sha256.json``."""
    # Capture BEFORE backup_dir.mkdir() creates .research/ (AUD-036 rollback orphan fix)
    had_research_dir = (source_root / ".research").exists()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = backup_parent / f"migration-backup-{stamp}"
    if backup_dir.exists():
        backup_dir = backup_parent / f"migration-backup-{stamp}-{secrets.token_hex(3)}"
    backup_files_dir = backup_dir / "files"
    backup_dir.mkdir(parents=True, exist_ok=True)

    if copy_files:
        backup_files_dir.mkdir(parents=True, exist_ok=True)
        for entry in snapshot_files:
            rel = entry["rel_path"]
            src_file = resolve_safe_path(source_root, rel)
            dst_file = resolve_safe_path(backup_files_dir, rel)
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            actual = sha256_file(dst_file)
            if actual != entry["sha256"]:
                raise RuntimeError(
                    f"Backup SHA-256 verification failed for {rel}: "
                    f"expected {entry['sha256']}, got {actual}"
                )

    manifest = {
        "schema_version": "2.0.0",
        "created_at": utc_now_iso(),
        "mode": mode,
        "source_root": str(source_root.resolve()),
        "target_root": str(target_root.resolve()),
        "backup_dir": str(backup_dir.resolve()),
        "backup_files_dir": str(backup_files_dir.resolve()) if copy_files else None,
        "had_research_dir": had_research_dir,
        "file_count": len(snapshot_files),
        "files": snapshot_files,
    }
    manifest_path = backup_dir / "manifest.sha256.json"
    write_json(manifest_path, manifest)
    return backup_dir, manifest_path


def rollback_migration(
    rollback_manifest: Path | str,
    *,
    dry_run: bool = False,
    cleanup_backup: bool = True,
) -> dict[str, Any]:
    """Verify backup SHA-256 manifest and restore target workspace byte-for-byte."""
    candidate = Path(rollback_manifest).resolve()
    manifest_path = (
        candidate / "manifest.sha256.json" if candidate.is_dir() else candidate
    )
    if not manifest_path.is_file():
        return {
            "ok": False,
            "mode": "rollback",
            "errors": [f"Rollback manifest not found: {manifest_path}"],
            "warnings": [],
        }

    manifest = read_json(manifest_path)
    target_root = Path(manifest["target_root"]).resolve()
    backup_dir = Path(manifest["backup_dir"]).resolve()
    raw_files_dir = manifest.get("backup_files_dir")
    if not raw_files_dir:
        return {
            "ok": False,
            "mode": "rollback",
            "errors": [
                "Manifest does not contain a file snapshot "
                "(only --in-place backups support rollback)."
            ],
            "warnings": [],
        }
    backup_files_dir = Path(raw_files_dir).resolve()
    entries: list[dict[str, Any]] = list(manifest.get("files") or [])

    # 1. Fail-closed pre-verification of every backup file before modifying target_root
    errors: list[str] = []
    for entry in entries:
        rel = entry["rel_path"]
        bfile = resolve_safe_path(backup_files_dir, rel)
        if not bfile.is_file():
            errors.append(f"Backup file missing: {rel}")
            continue
        actual = sha256_file(bfile)
        if actual != entry["sha256"]:
            errors.append(
                f"Backup file corrupted ({rel}): expected {entry['sha256'][:16]}, got {actual[:16]}"
            )
    if errors:
        return {
            "ok": False,
            "mode": "rollback",
            "dry_run": dry_run,
            "target_root": str(target_root),
            "errors": errors,
            "warnings": [],
        }

    original_rels = {entry["rel_path"] for entry in entries}
    to_remove: list[str] = []
    for dirpath, dirnames, filenames in os.walk(target_root):
        current = Path(dirpath).resolve()
        if current == target_root / ".git" or current.is_relative_to(target_root / ".git"):
            dirnames[:] = []
            continue
        if current == backup_dir or current.is_relative_to(backup_dir):
            dirnames[:] = []
            continue
        for fname in filenames:
            fpath = current / fname
            rel_posix = fpath.relative_to(target_root).as_posix()
            if rel_posix not in original_rels:
                to_remove.append(rel_posix)

    if dry_run:
        return {
            "ok": True,
            "mode": "rollback",
            "dry_run": True,
            "target_root": str(target_root),
            "files_to_restore": len(entries),
            "files_to_remove": sorted(to_remove),
            "errors": [],
            "warnings": [],
        }

    # 2. Remove migration-created files outside backup_dir and .git
    for rel in to_remove:
        target_file = resolve_safe_path(target_root, rel)
        target_file.unlink(missing_ok=True)

    # 3. Restore every backed-up file byte-for-byte
    for entry in entries:
        rel = entry["rel_path"]
        src_file = resolve_safe_path(backup_files_dir, rel)
        dst_file = resolve_safe_path(target_root, rel)
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)

    # 4. Verify restored SHA-256 parity for every file
    verified_count = 0
    for entry in entries:
        rel = entry["rel_path"]
        dst_file = resolve_safe_path(target_root, rel)
        actual = sha256_file(dst_file)
        if actual != entry["sha256"]:
            errors.append(
                f"Post-rollback SHA-256 mismatch for {rel}: "
                f"expected {entry['sha256'][:16]}, got {actual[:16]}"
            )
        else:
            verified_count += 1

    if errors:
        return {
            "ok": False,
            "mode": "rollback",
            "dry_run": False,
            "target_root": str(target_root),
            "restored_count": verified_count,
            "errors": errors,
            "warnings": [],
        }

    # 5. Clean up empty migration directories (and backup dir once 100% verified)
    if cleanup_backup and backup_dir.is_relative_to(target_root):
        shutil.rmtree(backup_dir, ignore_errors=True)

    had_research_dir = bool(manifest.get("had_research_dir", False))
    for dirpath, _dirnames, _filenames in os.walk(target_root, topdown=False):
        current = Path(dirpath).resolve()
        if current == target_root:
            continue
        if current == target_root / ".git" or current.is_relative_to(target_root / ".git"):
            continue
        if current == target_root / ".research" and had_research_dir:
            continue
        try:
            if not any(current.iterdir()):
                current.rmdir()
        except OSError:
            pass

    return {
        "ok": True,
        "mode": "rollback",
        "dry_run": False,
        "target_root": str(target_root),
        "restored_count": verified_count,
        "removed_count": len(to_remove),
        "errors": [],
        "warnings": [],
    }


def _convert_project_json(
    legacy_project: dict[str, Any],
    source_root: Path,
    warnings: list[str],
) -> WorkspaceConfig:
    proj_raw = legacy_project.get("project")
    proj: dict[str, Any] = proj_raw if isinstance(proj_raw, dict) else {}
    team_raw = legacy_project.get("team")
    team: dict[str, Any] = team_raw if isinstance(team_raw, dict) else {}
    call_raw = legacy_project.get("call")
    call: dict[str, Any] = call_raw if isinstance(call_raw, dict) else {}
    checks_raw = legacy_project.get("checks")
    checks: dict[str, Any] = checks_raw if isinstance(checks_raw, dict) else {}
    docs_raw = legacy_project.get("documents")
    docs: dict[str, Any] = docs_raw if isinstance(docs_raw, dict) else {}

    raw_title = str(proj.get("title") or "").strip()
    if len(raw_title) < 3:
        raw_title = "TBD (Legacy 2209-A Projesi)"
        warnings.append("Legacy project.title was empty or too short; defaulted to placeholder.")
    title = raw_title[:300]

    short_name = str(proj.get("short_name") or "").strip()
    ws_id_seed = short_name or (source_root.name if source_root.name else title)
    workspace_id = slugify_workspace_id(ws_id_seed)

    raw_type = str(proj.get("project_type") or "").strip().lower()
    if "|" in raw_type:
        raw_type = "empirical_study"
    project_type: ProjectType = _PROJECT_TYPE_MAP.get(raw_type, "empirical_study")

    rules_file_raw = str(call.get("rules_file") or "2209a-2026.json").strip()
    rules_file = (
        rules_file_raw if rules_file_raw.startswith("rules/") else f"rules/{rules_file_raw}"
    )

    researchers: list[Researcher] = []
    lead = team.get("lead")
    if isinstance(lead, dict) and str(lead.get("name") or "").strip():
        researchers.append(
            Researcher(
                role="lead",
                display_name=str(lead["name"]).strip(),
                affiliation=str(lead.get("department") or "").strip() or None,
            )
        )
    for member in team.get("members") or []:
        if isinstance(member, dict) and str(member.get("name") or "").strip():
            researchers.append(
                Researcher(
                    role="co_researcher",
                    display_name=str(member["name"]).strip(),
                    affiliation=str(member.get("department") or "").strip() or None,
                )
            )
        elif isinstance(member, str) and member.strip():
            researchers.append(Researcher(role="co_researcher", display_name=member.strip()))
    advisor = team.get("advisor")
    if isinstance(advisor, dict) and str(advisor.get("name") or "").strip():
        researchers.append(
            Researcher(
                role="advisor",
                display_name=str(advisor["name"]).strip(),
                affiliation=str(advisor.get("institution") or "").strip() or None,
            )
        )

    inst_aliases: dict[str, list[str]] = {}
    raw_aliases = checks.get("institution_aliases") or {}
    if isinstance(raw_aliases, dict):
        for alias_key, canonical_val in raw_aliases.items():
            ak = str(alias_key).strip()
            if isinstance(canonical_val, list):
                cleaned = [str(v).strip() for v in canonical_val if str(v).strip()]
                if ak and cleaned:
                    inst_aliases[ak] = cleaned
            else:
                cv = str(canonical_val or "").strip()
                if ak and cv:
                    inst_aliases.setdefault(cv, [])
                    if ak not in inst_aliases[cv]:
                        inst_aliases[cv].append(ak)

    remapped_docs: dict[str, Any] = {}
    for k, v in docs.items():
        if isinstance(v, str):
            remapped = re.sub(r"^report/", "outputs/", v.replace("\\", "/"))
            remapped_docs[k] = remapped
        else:
            remapped_docs[k] = v

    pack_config: dict[str, Any] = {
        "legacy_import": True,
        "short_name": short_name,
        "keywords": list(proj.get("keywords") or []),
        "scientific_field": proj.get("scientific_field"),
        "priority_area": proj.get("priority_area"),
        "timeline": legacy_project.get("timeline") or {},
        "budget": legacy_project.get("budget") or {},
        "documents": remapped_docs,
        "checks": {
            "extra_brands": list(checks.get("extra_brands") or []),
            "internal_id_patterns": list(checks.get("internal_id_patterns") or []),
            "ethics_required": checks.get("ethics_required"),
        },
        "ai_tools": list(legacy_project.get("ai_tools") or []),
    }

    now = utc_now_iso()
    return WorkspaceConfig(
        workspace_id=workspace_id,
        title=title,
        project_type=project_type,
        locale="tr",
        skill_distribution_mode="global",
        active_pack=ActivePackRef(
            pack_id="tubitak-2209a",
            pack_version="1.0.0",
            rules_file=rules_file,
        ),
        researchers=researchers,
        institution_aliases=inst_aliases,
        privacy_policy=PrivacyPolicy(
            scrub_provenance_git=True,
            block_secrets_in_cache=True,
            kvkk_personal_data_present=False,
            ethics_approval_required=bool(checks.get("ethics_required")),
        ),
        pack_config=pack_config,
        created_at=now,
        updated_at=now,
    )


def _convert_references(
    source_root: Path,
    warnings: list[str],
) -> tuple[SourceCatalog, dict[str, SourceRecord]]:
    refs_path = source_root / "sources" / "references.json"
    if not refs_path.is_file():
        return SourceCatalog(updated_at=utc_now_iso(), sources=[]), {}

    raw_refs = read_json(refs_path)
    if not isinstance(raw_refs, list):
        raise ValueError(f"Legacy references.json must be a JSON array: {refs_path}")

    verification_dir = source_root / "sources" / "verification"
    pdf_dir = source_root / "sources" / "pdf"
    used_source_ids: set[str] = set()
    used_citekeys: set[str] = set()
    legacy_to_record: dict[str, SourceRecord] = {}
    records: list[SourceRecord] = []

    for idx, raw in enumerate(raw_refs):
        if not isinstance(raw, dict):
            warnings.append(f"Skipped non-object entry at references.json[{idx}]")
            continue

        legacy_id = str(raw.get("id") or f"ref_{idx + 1}").strip()
        source_id = _make_source_id(legacy_id, used_source_ids)
        citekey = _make_citekey(legacy_id, used_citekeys)
        legacy_type = str(raw.get("type") or "article").strip().lower()
        csl_type: CslType = _CSL_TYPE_MAP.get(legacy_type, "article")

        # Load optional legacy sources/verification/<id>.json sidecar
        ver_sidecar: dict[str, Any] = {}
        ver_file = verification_dir / f"{legacy_id}.json"
        if ver_file.is_file():
            try:
                loaded = read_json(ver_file)
                if isinstance(loaded, dict):
                    ver_sidecar = loaded
            except ValueError:
                warnings.append(f"Malformed legacy verification sidecar skipped: {ver_file.name}")

        raw_doi = normalize_doi(str(raw.get("doi") or ver_sidecar.get("doi") or ""))
        valid_doi: str | None = None
        issues: list[str] = []
        if raw_doi:
            if _DOI_RE.match(raw_doi):
                valid_doi = raw_doi
            else:
                issues.append(f"Legacy DOI format did not match strict pattern: {raw_doi}")

        abstract = str(raw.get("abstract") or ver_sidecar.get("abstract") or "").strip() or None
        notes = str(raw.get("notes") or raw.get("note") or "").strip()
        url = str(raw.get("url") or "").strip() or None

        csl = CslItem(
            id=citekey,
            type=csl_type,
            title=str(raw.get("title") or legacy_id).strip(),
            author=_parse_authors(raw.get("authors"), raw.get("cite_as")),
            issued=_parse_issued(raw.get("year")),
            container_title=str(raw.get("venue") or "").strip() or None,
            volume=raw.get("volume") or None,
            issue=raw.get("issue") or None,
            page=str(raw.get("pages") or "").strip() or None,
            DOI=valid_doi,
            URL=url,
            abstract=abstract,
        )

        # Map legacy verification status -> honest v2.0 tier (NEVER fabricating L1_FULLTEXT_SPAN!)
        legacy_status = str(raw.get("status") or "UNVERIFIED").strip().upper()
        consulted: list[AuthoritySource] = []
        for src_name in ver_sidecar.get("agreeing_sources") or raw.get("agreeing_sources") or []:
            mapped = _AUTHORITY_MAP.get(str(src_name).strip().lower())
            if mapped and mapped not in consulted:
                consulted.append(mapped)

        attestation: UserAttestation | None = None
        ingest_method: IngestMethod = "metadata_only"

        if legacy_status in {"VERIFIED", "PARTIAL", "PUBLISHER_PAGE"}:
            v_status = (
                VerificationStatus.VERIFIED
                if legacy_status == "VERIFIED"
                else VerificationStatus.PARTIAL
            )
            if legacy_status == "PUBLISHER_PAGE" and "manual_hitl" not in consulted:
                consulted.append("manual_hitl")
            if abstract:
                tier = EvidenceTier.L2_ABSTRACT_ONLY
                ingest_method = "abstract_only"
            else:
                tier = EvidenceTier.L3_METADATA_CITED
                ingest_method = "metadata_only"
                att_note = (
                    f"Legacy v0.1 migration (status={legacy_status})"
                    + (f"; {notes}" if notes else "")
                )[:500]
                attestation = UserAttestation(
                    attested_by="legacy-migration",
                    attested_at=utc_now_iso(),
                    reason=_attestation_reason(legacy_type),
                    notes=att_note,
                )
            lifecycle: LifecycleStatus = "verified"
            issues.append(
                "Migrated from v0.1: retraction_checked=false, vor_checked=false; "
                "run 'ri verify catalog' to recheck retractions and VoR."
            )
        elif legacy_status == "CONFLICT":
            v_status = VerificationStatus.CONFLICT
            tier = EvidenceTier.UNVERIFIED_BLOCKED
            lifecycle = "blocked_unverified"
        elif legacy_status == "NOT_FOUND":
            v_status = VerificationStatus.NOT_FOUND
            tier = EvidenceTier.UNVERIFIED_BLOCKED
            lifecycle = "blocked_unverified"
        else:
            v_status = VerificationStatus.UNVERIFIED
            tier = EvidenceTier.UNVERIFIED_BLOCKED
            lifecycle = "blocked_unverified"

        if notes and attestation is None:
            issues.append(f"Legacy note: {notes[:300]}")

        checked_at = _parse_iso_date(
            ver_sidecar.get("checked_utc") or raw.get("checked_utc") or raw.get("verified_at")
        )

        # Link local PDF if present under sources/pdf/ (without upgrading tier to L1!)
        local_pdf_path: str | None = None
        pdf_sha256: str | None = None
        if pdf_dir.is_dir():
            cand_pdf = pdf_dir / f"{legacy_id}.pdf"
            if cand_pdf.is_file():
                local_pdf_path = f"sources/pdfs/{cand_pdf.name}"
                pdf_sha256 = sha256_file(cand_pdf)

        tags = ["legacy_import"]
        if legacy_status:
            tags.append(f"legacy_status:{legacy_status.lower()}")

        record = SourceRecord(
            source_id=source_id,
            citekey=citekey,
            csl=csl,
            identifiers=SourceIdentifiers(doi=valid_doi),
            evidence_tier=tier,
            user_attestation=attestation,
            lifecycle_status=lifecycle,
            verification=SourceVerification(
                status=v_status,
                retraction_status="unchecked",
                vor_status="preprint_only" if legacy_type == "preprint" else "unknown",
                sources_consulted=consulted,
                issues=issues,
                checked_at=checked_at,
            ),
            files=SourceFiles(
                local_pdf_path=local_pdf_path,
                pdf_sha256=pdf_sha256,
                ingest_method=ingest_method,
            ),
            tags=tags,
        )
        records.append(record)
        legacy_to_record[legacy_id] = record

    if records:
        warnings.append(
            f"Migrated {len(records)} legacy sources with retraction_status='unchecked'; "
            "run 'ri verify catalog' to check retractions and preprint->VoR status."
        )

    return SourceCatalog(updated_at=utc_now_iso(), sources=records), legacy_to_record


def _convert_literature_matrix(
    source_root: Path,
    legacy_to_record: dict[str, SourceRecord],
    warnings: list[str],
) -> list[EvidenceUnit]:
    matrix_xlsx = source_root / "sources" / "literature-matrix.xlsx"
    matrix_rows_dir = source_root / "sources" / "matrix-rows"

    merged_rows: dict[str, dict[str, Any]] = {}
    row_order: list[str] = []

    if matrix_xlsx.is_file():
        validate_ooxml_zip(matrix_xlsx)
        wb = load_workbook(matrix_xlsx, data_only=True)
        ws_sheet = wb["Matris"] if "Matris" in wb.sheetnames else wb.active
        rows_iter = list(ws_sheet.iter_rows(values_only=True))
        if rows_iter:
            headers = [str(h).strip() if h is not None else "" for h in rows_iter[0]]
            for row_vals in rows_iter[1:]:
                row_dict = {
                    headers[i]: row_vals[i]
                    for i in range(min(len(headers), len(row_vals)))
                    if headers[i]
                }
                rid = str(row_dict.get("Kaynak ID") or "").strip()
                if not rid:
                    continue
                if rid not in merged_rows:
                    row_order.append(rid)
                merged_rows[rid] = row_dict
        wb.close()

    if matrix_rows_dir.is_dir():
        for jpath in sorted(matrix_rows_dir.glob("*.json")):
            try:
                jrow = read_json(jpath)
            except ValueError:
                warnings.append(f"Skipped malformed legacy matrix row JSON: {jpath.name}")
                continue
            if not isinstance(jrow, dict):
                continue
            rid = str(jrow.get("Kaynak ID") or "").strip()
            if not rid:
                continue
            if rid in merged_rows:
                warnings.append(
                    f"Matrix conflict for {rid!r} between XLSX and {jpath.name}; "
                    "preferring matrix-rows JSON entry."
                )
            else:
                row_order.append(rid)
            merged_rows[rid] = jrow

    used_ev_ids: set[str] = set()
    units: list[EvidenceUnit] = []
    now = utc_now_iso()

    for idx, legacy_id in enumerate(row_order, start=1):
        row = merged_rows[legacy_id]
        rec = legacy_to_record.get(legacy_id)
        if rec is None:
            warnings.append(
                f"Skipped matrix row {legacy_id!r}: source not found in references.json."
            )
            continue
        if rec.evidence_tier in {
            EvidenceTier.UNVERIFIED_BLOCKED,
            EvidenceTier.RETRACTED_BLOCKED,
        }:
            warnings.append(
                f"Skipped matrix row {legacy_id!r}: source tier is {rec.evidence_tier.value} "
                "(blocked sources cannot produce verified EvidenceUnits)."
            )
            continue

        findings = str(row.get("Temel bulgular") or "").strip()
        purpose = str(row.get("Araştırma amacı") or "").strip()
        title = str(row.get("Çalışmanın başlığı") or "").strip()
        quote = (findings or purpose or title or f"Legacy matrix entry for {legacy_id}")[:4000]

        limitations = str(row.get("Sınırlılıklar") or "").strip()
        relevance = str(row.get("Projeyle ilişkisi") or "").strip()
        ctx_parts = [
            p
            for p in (
                f"Sınırlılıklar: {limitations}" if limitations else "",
                f"İlişki: {relevance}" if relevance else "",
            )
            if p
        ]
        context = " | ".join(ctx_parts)[:6000] if ctx_parts else None

        structured: dict[str, str | int | float | bool | None] = {
            "legacy_import": True,
            "span_verified": False,
            # AUD-026: explicit full_text_read=False on migrated L2/L3 evidence for CG3 compliance
            "full_text_read": rec.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN,
        }
        for tr_col, en_key in _MATRIX_COL_MAP.items():
            val = row.get(tr_col)
            if isinstance(val, (str, int, float, bool)) or val is None:
                structured[en_key] = val.strip() if isinstance(val, str) else val
            else:
                structured[en_key] = str(val)

        folded_findings = fold_tr(findings, ascii_fold=True)
        kind = "metadata_attestation" if "tam metin okunmadi" in folded_findings else "finding"

        unit = EvidenceUnit(
            evidence_id=_make_evidence_id(legacy_id, idx, used_ev_ids),
            source_id=rec.source_id,
            evidence_tier=rec.evidence_tier,
            kind=kind,
            verbatim_quote=quote,
            surrounding_context=context,
            structured_values=structured,
            anchor=SourceSpan(
                parser_engine="legacy_import",
                doc_sha256=rec.doc_sha256,
                anchor_status="legacy_unanchored",
            ),
            anchor_verified=False,
            data_origin="literature_extracted",
            created_at=now,
        )
        units.append(unit)

    return units


def _convert_ai_use_log(
    source_root: Path,
    workspace_id: str,
    warnings: list[str],
) -> tuple[list[ProvenanceEvent], str | None, int, int]:
    """Convert ``logs/ai-use-log.md`` into privacy-scrubbed ``ProvenanceEvent`` records."""
    ai_log_path = source_root / "logs" / "ai-use-log.md"
    raw_content: str | None = None
    events: list[ProvenanceEvent] = []
    scrubbed_count = 0
    rejected_count = 0

    if ai_log_path.is_file():
        raw_content = read_text_utf8(ai_log_path)
        tables = parse_pipe_tables(raw_content)
        row_idx = 0
        for table in tables:
            for row in table:
                row_idx += 1
                vals = {k: str(v).strip() for k, v in row.items()}
                if not any(vals.values()):
                    continue

                def _col(*needles: str, row_vals: dict[str, str] = vals) -> str:
                    for h, val in row_vals.items():
                        fh = fold_tr(h, ascii_fold=True)
                        if any(fold_tr(n, ascii_fold=True) in fh for n in needles):
                            return val
                    return ""

                raw_date = _col("tarih", "date")
                raw_tool = _col("araç", "arac", "tool", "sürüm", "surum")
                raw_stage = _col("aşama", "asama", "bölüm", "bolum", "stage")
                raw_nature = _col("nitelik", "kullanım", "kullanim", "nature")
                raw_output = _col("çıktı", "cikti", "output", "dosya")
                raw_verify = _col("insan", "doğrulama", "dogrulama", "verify")

                raw_joined = " | ".join(
                    x for x in (raw_tool, raw_stage, raw_nature, raw_output, raw_verify) if x
                )
                if not raw_joined:
                    continue

                clean_tool, s1 = _scrub_legacy_text(raw_tool or "legacy-ai-tool")
                clean_stage, s2 = _scrub_legacy_text(raw_stage)
                clean_nature, s3 = _scrub_legacy_text(raw_nature)
                clean_output, s4 = _scrub_legacy_text(raw_output)
                clean_verify, s5 = _scrub_legacy_text(raw_verify)
                if s1 or s2 or s3 or s4 or s5:
                    scrubbed_count += 1
                    warnings.append(
                        "Scrubbed raw secret/PII/prompt content from "
                        f"logs/ai-use-log.md row {row_idx}."
                    )

                activity_type, disclosure_cat = _infer_disclosure_and_activity(
                    clean_stage, clean_nature
                )
                ts = _parse_iso_date(raw_date)
                human_verified = _is_human_verified_uyz(clean_verify)

                note_parts = [
                    p
                    for p in (
                        f"Aşama: {clean_stage}" if clean_stage else "",
                        f"Nitelik: {clean_nature}" if clean_nature else "",
                        f"Doğrulama: {clean_verify}" if clean_verify else "",
                    )
                    if p
                ]
                summary_note = " | ".join(note_parts)[:500] or "Legacy ÜYZ log entry"

                # Deterministic prov_id for migration idempotency
                digest = hashlib.sha256(
                    f"{row_idx}|{ts}|{clean_tool}|{summary_note}".encode()
                ).hexdigest()[:12]
                prov_id = f"prov-leg-{digest}"
                rewritten_output = _rewrite_legacy_report_ref(clean_output) if clean_output else ""
                gen_entities = [rewritten_output] if rewritten_output else []

                try:
                    ev = ProvenanceEvent(
                        prov_id=prov_id,
                        timestamp=ts,
                        activity_type=activity_type,
                        tool_name=clean_tool or "legacy-ai-tool",
                        tool_version="legacy-v0.1",
                        agent_kind="llm_model",
                        agent_id=_slug_id(clean_tool or "legacy-llm", min_len=3, max_len=40),
                        host_platform="cli_local",
                        model_id=clean_tool or None,
                        used_entity_ids=[],
                        generated_entity_ids=gen_entities,
                        was_derived_from=[],
                        llm_involved=True,
                        disclosure_category=disclosure_cat,
                        human_verified=human_verified,
                        summary_note=summary_note,
                        privacy_scrubbed=True,
                    )
                    events.append(ev)
                except ValueError:
                    rejected_count += 1
                    warnings.append(
                        f"Rejected logs/ai-use-log.md row {row_idx}: failed privacy validation."
                    )

    mig_digest = hashlib.sha256(f"legacy_migration|{workspace_id}".encode()).hexdigest()[:12]
    events.append(
        ProvenanceEvent(
            prov_id=f"prov-mig-{mig_digest}",
            timestamp=utc_now_iso(),
            activity_type="legacy_migration",
            tool_name="ri migrate-legacy",
            tool_version=__version__,
            agent_kind="deterministic_tool",
            agent_id="ri-migrate-legacy",
            host_platform="cli_local",
            used_entity_ids=[],
            generated_entity_ids=[f"ws:{workspace_id}"],
            was_derived_from=[],
            llm_involved=False,
            disclosure_category="none",
            human_verified=True,
            summary_note=(
                f"Lossless v0.1 -> v2.0 migration ({len(events)} legacy AI log rows imported, "
                f"{scrubbed_count} scrubbed, {rejected_count} rejected)."
            ),
            privacy_scrubbed=True,
        )
    )
    return events, raw_content, scrubbed_count, rejected_count


def _parse_nonneg_int(raw: str) -> int | None:
    match = re.search(r"\d+", raw)
    return int(match.group(0)) if match else None


def _parse_search_log(source_root: Path) -> tuple[str | None, list[SearchLogEntry]]:
    """Parse legacy ``sources/search-log.md`` into schema-valid ``SearchLogEntry`` records."""
    search_log_path = source_root / "sources" / "search-log.md"
    if not search_log_path.is_file():
        return None, []
    raw = read_text_utf8(search_log_path)
    entries: list[SearchLogEntry] = []
    row_idx = 0
    for table in parse_pipe_tables(raw):
        for row in table:
            cleaned = {k.strip(): str(v).strip() for k, v in row.items()}
            if not any(cleaned.values()):
                continue
            row_idx += 1

            def _col(*needles: str, row_vals: dict[str, str] = cleaned) -> str:
                for header, val in row_vals.items():
                    fh = fold_tr(header, ascii_fold=True)
                    if any(fold_tr(n, ascii_fold=True) in fh for n in needles):
                        return val
                return ""

            raw_date = _col("tarih", "date")
            raw_db = _col("veri tabani", "veritabani", "database", "provider", "source", "kaynak")
            raw_query = _col("query", "sorgu", "arama", "anahtar")
            raw_filter = _col("filtre", "filter", "kriter")
            raw_results = _col("sonuc", "result", "hits", "toplam", "bulunan", "identified")
            raw_screened = _col("taranan", "screened", "dedup", "tekil")
            raw_included = _col("dahil", "included", "secilen", "saved")
            raw_note = _col("not", "note", "aciklama", "comment")

            executed_at = _parse_iso_date(raw_date)
            clean_db, _ = _scrub_legacy_text(raw_db)
            clean_query, _ = _scrub_legacy_text(raw_query)
            clean_filter, _ = _scrub_legacy_text(raw_filter)
            clean_note, _ = _scrub_legacy_text(raw_note)

            providers: list[str] = []
            if clean_db:
                for piece in re.split(r"[,;/+]+", clean_db):
                    slug = _slug_id(piece, min_len=2, max_len=40, fallback="legacy").replace(
                        "-", "_"
                    )
                    if slug and slug not in providers:
                        providers.append(slug)

            db_folded = fold_tr(clean_db, ascii_fold=True)
            other_cues = ("manuel", "manual", "snowball", "kartopu", "el ile", "website", "other")
            branch: SearchBranch = (
                "other_methods" if any(c in db_folded for c in other_cues) else "database_register"
            )

            n_raw = _parse_nonneg_int(raw_results)
            n_scr = _parse_nonneg_int(raw_screened)
            n_inc = _parse_nonneg_int(raw_included)
            inc_val = n_inc if n_inc is not None else 0
            dedup_val = n_scr if n_scr is not None else (n_raw if n_raw is not None else inc_val)
            raw_val = n_raw if n_raw is not None else max(dedup_val, inc_val)
            raw_val = max(raw_val, dedup_val, inc_val)
            dedup_val = min(max(dedup_val, inc_val), raw_val)
            inc_val = min(inc_val, dedup_val)

            note_parts = [
                p
                for p in (
                    f"Filtre: {clean_filter}" if clean_filter else "",
                    clean_note,
                )
                if p
            ]
            notes = " | ".join(note_parts)[:500] if note_parts else None
            digest = hashlib.sha256(
                f"{row_idx}|{executed_at}|{','.join(providers)}|{clean_query}|{raw_val}".encode()
            ).hexdigest()[:12]

            per_provider_counts = (
                {providers[0]: raw_val} if len(providers) == 1 and raw_val > 0 else {}
            )
            entries.append(
                SearchLogEntry(
                    search_id=f"srch-leg-{digest}",
                    executed_at=executed_at,
                    tool_name="ri migrate-legacy",
                    branch=branch,
                    source_kind="local_import",
                    query=clean_query[:2000] if clean_query else None,
                    providers=providers,
                    raw_count=raw_val,
                    dedup_count=dedup_val,
                    saved_count=inc_val,
                    saved=bool(raw_val > 0 or inc_val > 0),
                    per_provider_counts=per_provider_counts,
                    source_ids=[],
                    notes=notes,
                )
            )
    return raw, entries


def _infer_workflow_state(
    config: WorkspaceConfig,
    catalog: SourceCatalog,
    evidence: list[EvidenceUnit],
    source_root: Path,
) -> WorkflowState:
    now = utc_now_iso()
    l1 = sum(1 for s in catalog.sources if s.evidence_tier == EvidenceTier.L1_FULLTEXT_SPAN)
    l2 = sum(1 for s in catalog.sources if s.evidence_tier == EvidenceTier.L2_ABSTRACT_ONLY)
    l3 = sum(1 for s in catalog.sources if s.evidence_tier == EvidenceTier.L3_METADATA_CITED)
    blocked = sum(
        1
        for s in catalog.sources
        if s.evidence_tier in {EvidenceTier.UNVERIFIED_BLOCKED, EvidenceTier.RETRACTED_BLOCKED}
    )

    if blocked > 0:
        cg2 = GateCheckResult(status=GateState.FAIL, blocking_issues_count=blocked, checked_at=now)
    elif len(catalog.sources) > 0:
        cg2 = GateCheckResult(status=GateState.PASS, blocking_issues_count=0, checked_at=now)
    else:
        cg2 = GateCheckResult(status=GateState.PENDING, blocking_issues_count=0, checked_at=now)

    # Infer 2209-A pack_stage from existing legacy artifacts (using KebabId stage names)
    def _has_real_md(path: Path) -> bool:
        if not path.is_file():
            return False
        text = read_text_utf8(path)
        stripped = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
        non_tbd = [
            ln.strip()
            for ln in stripped.splitlines()
            if ln.strip() and not ln.strip().startswith("#") and ln.strip() != "TBD"
        ]
        return len(non_tbd) >= 3

    final_dir = source_root / "report" / "final"
    has_final = final_dir.is_dir() and any(final_dir.glob("*.docx"))
    has_tybs = _has_real_md(source_root / "report" / "tybs" / "tybs-application.md")
    has_proposal = _has_real_md(source_root / "report" / "drafts" / "proposal.md")

    if has_final:
        pack_stage = PackStageState(
            pack_id="tubitak-2209a",
            current_stage="final-report",
            completed_stages=[
                "scoping",
                "discovery",
                "proposal",
                "tybs-check",
                "advisor-review",
                "execution",
            ],
        )
    elif has_tybs:
        pack_stage = PackStageState(
            pack_id="tubitak-2209a",
            current_stage="tybs-check",
            completed_stages=["scoping", "discovery", "proposal"],
        )
    elif has_proposal:
        pack_stage = PackStageState(
            pack_id="tubitak-2209a",
            current_stage="proposal",
            completed_stages=["scoping", "discovery"],
        )
    elif catalog.sources:
        pack_stage = PackStageState(
            pack_id="tubitak-2209a",
            current_stage="discovery",
            completed_stages=["scoping"],
        )
    else:
        pack_stage = PackStageState(
            pack_id="tubitak-2209a",
            current_stage="scoping",
            completed_stages=[],
        )

    return WorkflowState(
        workspace_id=config.workspace_id,
        capability_gates=CapabilityGatesMap(
            CG1_WORKSPACE_VALID=GateCheckResult(
                status=GateState.PASS, blocking_issues_count=0, checked_at=now
            ),
            CG2_SOURCES_VERIFIED=cg2,
            CG3_EVIDENCE_LINKED=GateCheckResult(
                status=GateState.PENDING, blocking_issues_count=0, checked_at=now
            ),
            CG4_CLAIMS_AUDITED=GateCheckResult(
                status=GateState.PENDING, blocking_issues_count=0, checked_at=now
            ),
            CG5_PACK_VALIDATED=GateCheckResult(
                status=GateState.PENDING, blocking_issues_count=0, checked_at=now
            ),
        ),
        pack_stage=pack_stage,
        counters=WorkflowCounters(
            total_sources=len(catalog.sources),
            l1_fulltext_sources=l1,
            l2_abstract_sources=l2,
            l3_metadata_sources=l3,
            blocked_sources=blocked,
            evidence_units=len(evidence),
            claims_total=0,
            claims_blocking_entailment=0,
        ),
        updated_at=now,
    )


def _plan_artifact_copies(source_root: Path) -> list[tuple[Path, str]]:
    """Return list of (src_abs_path, dst_rel_posix) for lossless asset preservation."""
    copies: list[tuple[Path, str]] = []

    def _add_tree(src_sub: str, dst_prefix: str) -> None:
        base = source_root / src_sub
        if not base.is_dir():
            return
        for item in sorted(base.rglob("*")):
            if item.is_file() and not item.is_symlink() and item.name != ".gitkeep":
                rel = item.relative_to(base).as_posix()
                copies.append((item, f"{dst_prefix}/{rel}"))

    _add_tree("report", "outputs")
    _add_tree("sources/pdf", "sources/pdfs")
    _add_tree("sources/pdfs", "sources/pdfs")
    _add_tree("data", "data")
    _add_tree("analysis", "analysis")
    _add_tree("figures", "figures")
    _add_tree("tables", "tables")

    for log_name in ("decisions.md", "open-questions.md", "quality-audit.md", "revision-plan.md"):
        p = source_root / "logs" / log_name
        if p.is_file():
            copies.append((p, f"logs/{log_name}"))

    return copies


def migrate_legacy(
    source_dir: Path | str | None = None,
    out_dir: Path | str | None = None,
    in_place: bool = False,
    dry_run: bool = False,
    rollback_manifest: Path | str | None = None,
    *,
    allow_dirty: bool = False,
    force: bool = False,
    packs_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Migrate a legacy v0.1.x ``tubitak-2209a-kit`` workspace losslessly to v2.0.

    - If ``rollback_manifest`` is provided, restores byte-for-byte from backup.
    - If ``dry_run=True``, runs full conversion and Pydantic v2 validation with ZERO writes.
    - If ``in_place=True``, creates and SHA-256 verifies ``.research/migration-backup-<ts>/``
      before mutating any file.
    - If ``out_dir`` is provided, writes a clean v2.0 workspace leaving ``source_dir`` untouched.
    """
    _ = packs_dir  # reserved for future pack-specific migration hooks
    if rollback_manifest is not None:
        return rollback_migration(rollback_manifest, dry_run=dry_run)

    if source_dir is None:
        raise ValueError("source_dir is required unless --rollback is specified.")
    if out_dir is not None and in_place:
        raise ValueError("Specify either out_dir (--out) or in_place (--in-place), not both.")
    if out_dir is None and not in_place and not dry_run:
        raise ValueError("Specify --out <DIR> or --in-place (or --dry-run to preview).")

    src_root = Path(source_dir).resolve()
    if not src_root.is_dir():
        return {
            "ok": False,
            "mode": "dry_run" if dry_run else ("in_place" if in_place else "out"),
            "errors": [f"Legacy source directory not found: {src_root}"],
            "warnings": [],
        }

    if in_place and not dry_run and not allow_dirty and _is_git_dirty(src_root):
        return {
            "ok": False,
            "mode": "in_place",
            "errors": [
                "Git working tree has uncommitted changes; "
                "commit/stash first or pass --allow-dirty."
            ],
            "warnings": [],
        }

    project_json_path = src_root / "project.json"
    if not project_json_path.is_file():
        example_path = src_root / "project.example.json"
        if example_path.is_file():
            err_msg = (
                f"Legacy project.json not found in {src_root} (only project.example.json exists). "
                "Copy and populate project.example.json -> project.json first, or initialize a "
                "fresh workspace with 'ri init --pack tubitak-2209a'."
            )
        else:
            err_msg = f"Legacy project.json not found in {src_root}"
        return {
            "ok": False,
            "mode": "dry_run" if dry_run else ("in_place" if in_place else "out"),
            "errors": [err_msg],
            "warnings": [],
        }

    target_root = src_root if in_place else (
        Path(out_dir).resolve() if out_dir is not None else src_root
    )
    mode = "in_place" if in_place else ("out" if out_dir is not None else "dry_run")

    if (
        out_dir is not None
        and not dry_run
        and not force
        and (target_root / "workspace.json").is_file()
    ):
        return {
            "ok": False,
            "mode": mode,
            "errors": [
                "Target directory already contains a v2.0 workspace "
                f"({target_root / 'workspace.json'}). "
                "Pass --force to overwrite or specify a different --out directory."
            ],
            "warnings": [],
        }

    warnings: list[str] = []
    legacy_project = read_json(project_json_path)
    if not isinstance(legacy_project, dict):
        return {
            "ok": False,
            "mode": "dry_run" if dry_run else ("in_place" if in_place else "out"),
            "errors": ["Legacy project.json must be a JSON object."],
            "warnings": [],
        }

    # 1. Compute full source SHA-256 inventory before touching anything
    snapshot_files = _enumerate_snapshot_files(src_root)

    # 2. Run all conversions and strict Pydantic v2 validations in memory
    config = _convert_project_json(legacy_project, src_root, warnings)
    catalog, legacy_to_record = _convert_references(src_root, warnings)
    evidence_units = _convert_literature_matrix(src_root, legacy_to_record, warnings)
    prov_events, raw_ai_log, scrubbed_rows, rejected_rows = _convert_ai_use_log(
        src_root, config.workspace_id, warnings
    )
    raw_search_log, search_entries = _parse_search_log(src_root)
    state = _infer_workflow_state(config, catalog, evidence_units, src_root)
    planned_copies = _plan_artifact_copies(src_root)

    skipped_cache = (src_root / "sources" / "cache").exists()
    if skipped_cache:
        warnings.append(
            "Skipped legacy sources/cache/ (excluded to prevent BUG-02 API key cache leakage)."
        )

    deduped_warnings = list(dict.fromkeys(warnings))
    next_steps = [
        f"ri verify catalog --workspace \"{target_root}\"",
        f"ri check all --workspace \"{target_root}\"",
        f"ri check privacy --workspace \"{target_root}\"",
    ]

    summary: dict[str, Any] = {
        "ok": True,
        "mode": mode,
        "dry_run": dry_run,
        "source_root": str(src_root),
        "target_root": str(target_root),
        "workspace_id": config.workspace_id,
        "pack_id": config.active_pack.pack_id,
        "pack_stage": state.pack_stage.current_stage if state.pack_stage else None,
        "source_file_count": len(snapshot_files),
        "counts": {
            "sources": len(catalog.sources),
            "l1_fulltext_sources": state.counters.l1_fulltext_sources,
            "l2_abstract_sources": state.counters.l2_abstract_sources,
            "l3_metadata_sources": state.counters.l3_metadata_sources,
            "blocked_sources": state.counters.blocked_sources,
            "evidence_units": len(evidence_units),
            "provenance_events": len(prov_events),
            "ai_log_scrubbed_rows": scrubbed_rows,
            "ai_log_rejected_rows": rejected_rows,
            "search_history_entries": len(search_entries),
            "copied_artifacts": len(planned_copies),
        },
        "skipped_legacy_cache": skipped_cache,
        "backup_manifest": None,
        "backup_dir": None,
        "next_steps": next_steps,
        "errors": [],
        "warnings": deduped_warnings,
    }

    if dry_run:
        return summary

    # 3. Create & verify SHA-256 backup BEFORE any mutation!
    backup_parent = target_root / ".research"
    backup_dir, manifest_path = _create_verified_backup(
        src_root,
        backup_parent,
        mode=mode,
        target_root=target_root,
        snapshot_files=snapshot_files,
        copy_files=in_place,
    )
    summary["backup_dir"] = str(backup_dir)
    summary["backup_manifest"] = str(manifest_path)

    # 4. Ensure canonical v2.0 workspace directory structure
    for subdir in (
        target_root / "state",
        target_root / "sources" / "pdfs",
        target_root / "knowledge" / "synthesis",
        target_root / "analysis",
        target_root / "outputs",
        target_root / "logs",
        target_root / ".research" / "cache",
        target_root / ".research" / "entailment",
        target_root / ".research" / "traces",
        target_root / ".research" / "tmp",
    ):
        subdir.mkdir(parents=True, exist_ok=True)

    # 5. Copy legacy artifacts losslessly (avoiding self-overwrite when in_place)
    for src_file, dst_rel in planned_copies:
        dst_file = resolve_safe_path(target_root, dst_rel)
        if src_file.resolve() == dst_file.resolve():
            continue
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)

    # 6. Write canonical v2.0 files (all validated by Pydantic v2!)
    write_json(target_root / "workspace.json", config)
    write_json(target_root / "state" / "workflow.json", state)
    write_json(target_root / "sources" / "catalog.json", catalog)
    write_jsonl(target_root / "knowledge" / "evidence.jsonl", evidence_units)
    if not (target_root / "knowledge" / "claims.jsonl").exists():
        write_text_utf8(target_root / "knowledge" / "claims.jsonl", "")
    prov_path = target_root / "logs" / "provenance.jsonl"
    write_text_utf8(prov_path, "")
    if prov_events:
        record_events_batch(Workspace(target_root), prov_events)

    if raw_ai_log is not None:
        # AUD-027: scrub raw secrets, emails, TCKNs, and prompts BEFORE writing trace archive
        scrubbed_ai_log, _ = _scrub_legacy_document(raw_ai_log)
        write_text_utf8(
            target_root / ".research" / "traces" / "legacy-ai-use-log.md",
            scrubbed_ai_log,
        )

    if raw_search_log is not None:
        scrubbed_search_log, _ = _scrub_legacy_document(raw_search_log)
        write_text_utf8(
            target_root / "knowledge" / "synthesis" / "legacy-search-log.md",
            scrubbed_search_log,
        )
    if search_entries:
        write_jsonl(target_root / "sources" / "search_log.jsonl", search_entries)

    if not (target_root / "logs" / "decisions.md").exists():
        write_text_utf8(target_root / "logs" / "decisions.md", "# Decisions Log\n\n")
    if not (target_root / "logs" / "open-questions.md").exists():
        write_text_utf8(target_root / "logs" / "open-questions.md", "# Open Questions\n\n")

    write_text_utf8(target_root / ".gitignore", _WORKSPACE_GITIGNORE)
    write_text_utf8(target_root / ".gitattributes", _WORKSPACE_GITATTRIBUTES)
    write_text_utf8(target_root / "AGENTS.md", _render_agents_md(config))
    write_text_utf8(target_root / "CLAUDE.md", "@AGENTS.md\n")

    # 7. In-place hygiene: remove legacy cache dir that might carry BUG-02 API key leaks
    if in_place and skipped_cache:
        shutil.rmtree(target_root / "sources" / "cache", ignore_errors=True)

    return summary
