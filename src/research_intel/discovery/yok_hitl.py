"""YÖK Ulusal Tez Merkezi strict HITL workflow & institutional OAI-PMH/Harman harvester.

Implements v2.0 permanent ethical & legal boundaries (ADR-010, ADR-012):
- **PERMANENT BAN:** ZERO YÖK Tez HTML scraping, ZERO CAPTCHA bypass, ZERO automated
  session/form scraping against ``tez.yok.gov.tr``.
- ``build_yok_search_plan()`` generates bilingual (TR/EN) search queries, a step-by-step
  human-in-the-loop (HITL) download checklist, and a metadata JSON template.
- ``import_yok_thesis()`` records ``yok_thesis_no``, verifies local PDF SHA-256 when provided
  (setting ``L1_FULLTEXT_SPAN`` with ``pdf_sha256`` or ``L3_METADATA_CITED`` with honest
  ``UserAttestation``), saves to ``sources/catalog.json``, and logs a scrubbed
  ``ProvenanceEvent``.
- ``harvest_institutional_oai()`` harvests standards-compliant OAI-PMH v2.0 ``oai_dc``
  endpoints from open university institutional repositories and ULAKBİM Harman with strict
  HTTPS + allowlist URL validation (explicitly blocking ``tez.yok.gov.tr`` and SSRF targets).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from research_intel.core.io_utils import atomic_replace, sha256_bytes, sha256_file
from research_intel.core.provenance import record_event
from research_intel.core.security import (
    is_forbidden_host_literal,
    is_windows_reserved_name,
    redact_secrets,
    resolve_safe_path,
)
from research_intel.core.text import fold_tr
from research_intel.core.workspace import Workspace
from research_intel.discovery.dedup import merge_source_records_monotonic
from research_intel.discovery.dergipark_oai import (
    OaiHarvestResult,
    OaiPacer,
    harvest_oai_pmh,
    validate_oai_base_url,
)
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    make_citekey,
    make_source_id,
    split_author_name,
)
from research_intel.schemas.catalog import (
    AttestationReason,
    CslAuthor,
    CslIssued,
    CslItem,
    LifecycleStatus,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
    UserAttestation,
)
from research_intel.schemas.common import (
    CliMessage,
    EvidenceTier,
    VerificationStatus,
)

YOK_PORTAL_URL = "https://tez.yok.gov.tr/UlusalTezMerkezi/tarama.jsp"
YOK_THESIS_NO_RE = re.compile(r"^[0-9]{4,10}$")

# Permanently prohibited hostnames (ADR-010: zero automated scraping/harvesting of YÖK Tez)
FORBIDDEN_YOK_HOSTS: tuple[str, ...] = (
    "tez.yok.gov.tr",
    "www.tez.yok.gov.tr",
)

# Default allowlisted domain suffixes for Turkish open institutional repositories & Harman
DEFAULT_INSTITUTIONAL_OAI_ALLOWLIST: tuple[str, ...] = (
    "harman.ulakbim.gov.tr",
    "openaccess.ulakbim.gov.tr",
    "aperta.ulakbim.gov.tr",
    ".edu.tr",
    ".gov.tr",
    ".org.tr",
)

ThesisType = Literal["master", "phd"]

_THESIS_TYPE_LABELS: dict[str, dict[str, str]] = {
    "master": {"tr": "Yüksek Lisans", "en": "Master's Thesis", "genre": "Yüksek Lisans Tezi"},
    "phd": {"tr": "Doktora", "en": "Doctoral Dissertation", "genre": "Doktora Tezi"},
}

_EMAIL_SCRUB_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


@dataclass
class YokImportResult:
    """Structured result of ``import_yok_thesis``."""

    record: SourceRecord
    evidence_tier: EvidenceTier
    pdf_verified: bool
    pdf_sha256: str | None = None
    saved: bool = False
    warnings: list[CliMessage] = field(default_factory=list)
    provenance_event_id: str | None = None


def _scrub_note(text: str) -> str:
    """Scrub secrets and emails so provenance summary notes always pass privacy gates."""
    safe = redact_secrets(text)
    return _EMAIL_SCRUB_RE.sub("[REDACTED_EMAIL]", safe)


def _normalize_thesis_types(thesis_types: Sequence[str] | None) -> list[ThesisType]:
    if not thesis_types:
        return ["master", "phd"]
    normalized: list[ThesisType] = []
    for raw in thesis_types:
        key = fold_tr(str(raw).strip(), ascii_fold=True)
        if key in ("master", "masters", "ms", "msc", "ma", "yuksek lisans", "yl"):
            val: ThesisType = "master"
        elif key in ("phd", "doctoral", "doctorate", "doktora", "dr"):
            val = "phd"
        else:
            raise ValueError(
                f"Unsupported thesis_type {raw!r}; expected 'master' or 'phd'."
            )
        if val not in normalized:
            normalized.append(val)
    return normalized or ["master", "phd"]


def build_yok_search_plan(
    query: str,
    keywords: Sequence[str] | None = None,
    year_from: int | None = None,
    thesis_types: Sequence[str] = ("master", "phd"),
    *,
    year_to: int | None = None,
) -> dict[str, Any]:
    """Build a strict HITL YÖK Ulusal Tez Merkezi search plan, checklist, and JSON template.

    Per ADR-010, this function performs ZERO network calls and ZERO scraping.
    """
    cleaned_query = re.sub(r"\s+", " ", query).strip()
    if not cleaned_query:
        raise ValueError("YÖK search plan query must not be empty.")

    cleaned_keywords = [
        re.sub(r"\s+", " ", str(k)).strip() for k in (keywords or []) if str(k).strip()
    ]
    norm_types = _normalize_thesis_types(thesis_types)
    if year_from is not None and not (1900 <= int(year_from) <= 2100):
        raise ValueError(f"year_from out of valid range: {year_from!r}")
    if year_to is not None and not (1900 <= int(year_to) <= 2100):
        raise ValueError(f"year_to out of valid range: {year_to!r}")
    if year_from is not None and year_to is not None and int(year_from) > int(year_to):
        raise ValueError(f"year_from ({year_from}) cannot be greater than year_to ({year_to}).")

    ascii_folded = fold_tr(cleaned_query, ascii_fold=True)
    tr_terms = [f'"{cleaned_query}"', *[f'"{kw}"' for kw in cleaned_keywords]]
    tr_boolean = " AND ".join(tr_terms)

    en_keywords = [kw for kw in cleaned_keywords if kw.isascii()]
    en_query = (
        " AND ".join([f'"{ascii_folded}"', *[f'"{kw}"' for kw in en_keywords]])
        if en_keywords
        else f'"{ascii_folded}"'
    )

    year_filter_desc = "Tüm yıllar / All years"
    if year_from is not None and year_to is not None:
        year_filter_desc = f"{year_from}–{year_to}"
    elif year_from is not None:
        year_filter_desc = f"{year_from} ve sonrası / {year_from}+"
    elif year_to is not None:
        year_filter_desc = f"{year_to} ve öncesi / up to {year_to}"

    type_labels_tr = [_THESIS_TYPE_LABELS[t]["tr"] for t in norm_types]
    type_labels_en = [_THESIS_TYPE_LABELS[t]["en"] for t in norm_types]

    bilingual_queries: dict[str, Any] = {
        "tr_primary": cleaned_query,
        "tr_ascii_folded": ascii_folded,
        "tr_boolean": tr_boolean,
        "en_secondary": en_query,
        "field_targets": [
            {"field": "Tez Adı (Title)", "query": cleaned_query},
            {"field": "Özet (Abstract)", "query": tr_boolean},
            {
                "field": "Dizin / Anahtar Kelimeler (Index Terms)",
                "query": ", ".join(cleaned_keywords) if cleaned_keywords else cleaned_query,
            },
        ],
    }

    hitl_checklist: list[dict[str, Any]] = [
        {
            "step": 1,
            "title": "Open YÖK Ulusal Tez Merkezi manually",
            "action": (
                f"Navigate in your browser to {YOK_PORTAL_URL} (Detaylı Tarama). "
                "Automated scraping, session automation, and CAPTCHA bypass are permanently "
                "prohibited under ADR-010."
            ),
        },
        {
            "step": 2,
            "title": "Enter bilingual search terms & filters",
            "action": (
                f"Search Tez Adı/Özet using '{cleaned_query}' (and folded/keyword variants), "
                f"filter Tez Türü to {', '.join(type_labels_tr)}, and Yıl to {year_filter_desc}."
            ),
        },
        {
            "step": 3,
            "title": "Complete human verification manually",
            "action": (
                "Complete any portal verification / CAPTCHA manually in your browser and "
                "review matching thesis records."
            ),
        },
        {
            "step": 4,
            "title": "Inspect permission status and download authorized PDF",
            "action": (
                "Check 'İzin Durumu'. For open/permitted theses ('İzinli'), download the PDF "
                "into 'sources/pdfs/yok-<tez_no>.pdf'. For restricted ('Kısıtlı') theses, "
                "record metadata only (will be honestly labeled L3_METADATA_CITED)."
            ),
        },
        {
            "step": 5,
            "title": "Fill metadata template and import into catalog",
            "action": (
                "Fill the metadata_template JSON below (include pdf_path if PDF was downloaded) "
                "and run: 'ri tr-discover yok-import --input <thesis.json> --save --json'."
            ),
        },
    ]

    metadata_template: dict[str, Any] = {
        "thesis_no": "123456",
        "title": "<Tez Başlığı / Thesis Title>",
        "author": "<Yazar Adı Soyadı / Author Full Name>",
        "year": year_from or 2024,
        "university": "<Üniversite ve Enstitü Adı / University Name>",
        "advisor": "<Danışman Unvanı ve Adı / Advisor Name>",
        "thesis_type": norm_types[0],
        "pdf_path": "sources/pdfs/yok-123456.pdf",
        "abstract": "<Tez özeti (isteğe bağlı) / Thesis abstract (optional)>",
        "language": "tr",
        "attested_by": "researcher",
        "notes": "Manually retrieved from YÖK Ulusal Tez Merkezi (HITL).",
    }

    return {
        "policy": "HITL_ONLY_NO_SCRAPING",
        "adr_ref": "ADR-010",
        "portal_url": YOK_PORTAL_URL,
        "query": cleaned_query,
        "keywords": cleaned_keywords,
        "year_from": year_from,
        "year_to": year_to,
        "thesis_types": norm_types,
        "thesis_type_labels": {"tr": type_labels_tr, "en": type_labels_en},
        "bilingual_queries": bilingual_queries,
        "hitl_checklist": hitl_checklist,
        "metadata_template": metadata_template,
    }


def render_yok_search_plan_markdown(plan: dict[str, Any]) -> str:
    """Render a YÖK HITL search plan dictionary as clean UTF-8 Markdown."""
    bq = plan["bilingual_queries"]
    lines = [
        "# YÖK Ulusal Tez Merkezi — HITL Arama Planı (ADR-010)",
        "",
        "> **Politika:** `HITL_ONLY_NO_SCRAPING` — YÖK Tez üzerinde otomatik HTML kazıma, "
        "oturum otomasyonu veya CAPTCHA aşımı kesinlikle yasaktır.",
        "",
        f"- **Portal:** {plan['portal_url']}",
        f"- **Ana Sorgu:** `{plan['query']}`",
        f"- **Anahtar Kelimeler:** {', '.join(plan['keywords']) or '(yok)'}",
        f"- **Yıl Aralığı:** {plan.get('year_from') or '*'} – {plan.get('year_to') or '*'}",
        f"- **Tez Türleri:** {', '.join(plan['thesis_type_labels']['tr'])} "
        f"({', '.join(plan['thesis_type_labels']['en'])})",
        "",
        "## Çift Dilli Sorgu Önerileri (Bilingual Queries)",
        "",
        f"- **TR Birincil:** `{bq['tr_primary']}`",
        f"- **TR ASCII Katlanmış:** `{bq['tr_ascii_folded']}`",
        f"- **TR Boolean:** `{bq['tr_boolean']}`",
        f"- **EN / İkincil:** `{bq['en_secondary']}`",
        "",
        "## Adım Adım HITL İndirme ve İçe Aktarma Kontrol Listesi",
        "",
    ]
    for item in plan["hitl_checklist"]:
        lines.append(f"- [ ] **Adım {item['step']} — {item['title']}:** {item['action']}")
    lines.extend(
        [
            "",
            "## Meta Veri Şablonu (`ri tr-discover yok-import --input thesis.json --save`)",
            "",
            "```json",
            json.dumps(plan["metadata_template"], ensure_ascii=False, indent=2),
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def _verify_pdf_magic_header(path: Path) -> None:
    """Verify the file begins with the canonical ``%PDF-`` magic signature."""
    with path.open("rb") as fh:
        header = fh.read(5)
    if header != b"%PDF-":
        raise ValueError(
            f"File {path.name!r} is not a valid PDF (missing '%PDF-' magic header)."
        )


def _safe_imported_pdf_name(thesis_no: str, original: Path) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", original.stem).strip("._ ")
    if not stem or is_windows_reserved_name(stem):
        stem = f"yok-{thesis_no}"
    if not stem.lower().startswith(f"yok-{thesis_no}"):
        stem = f"yok-{thesis_no}-{stem}"
    return f"{stem[:96]}.pdf"


def _resolve_pdf_path(
    ws: Workspace | None,
    pdf_path: Path | str,
    *,
    thesis_no: str | None = None,
) -> tuple[Path, str]:
    raw_path = Path(pdf_path)
    if raw_path.is_absolute():
        resolved = raw_path.resolve()
    elif ws is not None and (ws.root / raw_path).is_file():
        resolved = (ws.root / raw_path).resolve()
    else:
        resolved = raw_path.resolve()

    if not resolved.is_file():
        raise FileNotFoundError(f"YÖK thesis PDF file not found: {pdf_path}")
    if resolved.stat().st_size == 0:
        raise ValueError(f"YÖK thesis PDF file is empty (0 bytes): {resolved.name}")
    _verify_pdf_magic_header(resolved)

    if ws is not None:
        try:
            display_path = resolved.relative_to(ws.root).as_posix()
            # Ensure even in-workspace paths satisfy safe_path rules (no ADS/reserved names)
            ws.safe_path(display_path)
            return resolved, display_path
        except ValueError:
            # Copy external PDF cleanly into sources/pdfs/ so ws.safe_path() always succeeds
            ws.pdfs_dir.mkdir(parents=True, exist_ok=True)
            dest_name = _safe_imported_pdf_name(thesis_no or "thesis", resolved)
            dest_path = resolve_safe_path(ws.pdfs_dir, dest_name)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".ri_yok_",
                suffix=".pdf.tmp",
                dir=str(ws.pdfs_dir),
            )
            tmp_dest = Path(tmp_name)
            try:
                with resolved.open("rb") as src_fh, os.fdopen(fd, "wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh, length=65536)
                    dst_fh.flush()
                    os.fsync(dst_fh.fileno())
                atomic_replace(tmp_dest, dest_path)
            except BaseException:
                tmp_dest.unlink(missing_ok=True)
                raise
            display_path = dest_path.relative_to(ws.root).as_posix()
            return dest_path, display_path
    return resolved, str(resolved)


def import_yok_thesis(
    ws: Workspace | None,
    thesis_no: str,
    title: str,
    author: str | Sequence[str],
    year: int,
    university: str,
    advisor: str | None = None,
    thesis_type: ThesisType = "master",
    pdf_path: Path | str | None = None,
    abstract: str | None = None,
    *,
    language: str = "tr",
    attested_by: str = "researcher",
    notes: str | None = None,
    save: bool = True,
) -> YokImportResult:
    """Import a manually retrieved YÖK thesis with honest tiered evidence and SHA-256 verification.

    - When ``pdf_path`` is provided: verifies file existence and computes real SHA-256,
      setting ``EvidenceTier.L1_FULLTEXT_SPAN`` and ``files.pdf_sha256``.
    - When ``pdf_path`` is omitted: sets ``EvidenceTier.L3_METADATA_CITED`` with explicit
      ``UserAttestation(reason="yok_thesis_awaiting_pdf")``.
    """
    clean_no = str(thesis_no).strip().lstrip("#")
    if not YOK_THESIS_NO_RE.match(clean_no):
        raise ValueError(
            f"Invalid yok_thesis_no {thesis_no!r}; expected 4 to 10 digits (e.g. '785432')."
        )

    clean_title = re.sub(r"\s+", " ", str(title)).strip()
    if not clean_title:
        raise ValueError("YÖK thesis title must not be empty.")

    clean_university = re.sub(r"\s+", " ", str(university)).strip()
    if not clean_university:
        raise ValueError("YÖK thesis university must not be empty.")

    try:
        year_int = int(year)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid thesis year: {year!r}") from exc
    if not (1900 <= year_int <= 2100):
        raise ValueError(f"YÖK thesis year out of valid range [1900, 2100]: {year_int}")

    norm_type_list = _normalize_thesis_types([thesis_type])
    norm_type: ThesisType = norm_type_list[0]

    authors: list[CslAuthor] = []
    if isinstance(author, str):
        for piece in re.split(r"[;|]+", author):
            if piece.strip():
                authors.append(split_author_name(piece.strip()))
    else:
        for entry in author:
            text = str(entry).strip()
            if text:
                authors.append(split_author_name(text))
    if not authors:
        raise ValueError("YÖK thesis author must not be empty.")

    clean_advisor = re.sub(r"\s+", " ", advisor).strip() if advisor and advisor.strip() else None
    clean_abstract = (
        re.sub(r"\s+", " ", abstract).strip() if abstract and abstract.strip() else None
    )
    clean_attester = str(attested_by).strip() or "researcher"

    pdf_verified = False
    pdf_sha256: str | None = None
    stored_pdf_path: str | None = None
    warnings: list[CliMessage] = []

    if pdf_path is not None and str(pdf_path).strip():
        resolved_pdf, stored_pdf_path = _resolve_pdf_path(ws, pdf_path, thesis_no=clean_no)
        pdf_sha256 = sha256_file(resolved_pdf)
        pdf_verified = True
        evidence_tier = EvidenceTier.L1_FULLTEXT_SPAN
        attest_reason: AttestationReason = "institutional_report"
        default_note = (
            f"YÖK Ulusal Tez Merkezi HITL thesis #{clean_no} with local PDF SHA-256 verified."
        )
        lifecycle: LifecycleStatus = "full_text_parsed"
        files = SourceFiles(
            local_pdf_path=stored_pdf_path,
            pdf_sha256=pdf_sha256,
            ingest_method="manual_hitl_upload",
        )
        tags = ["yok_tez", f"yok_{norm_type}", "hitl_verified", "pdf_verified"]
    else:
        evidence_tier = EvidenceTier.L3_METADATA_CITED
        attest_reason = "yok_thesis_awaiting_pdf"
        default_note = (
            f"YÖK Ulusal Tez Merkezi HITL thesis #{clean_no} metadata only; "
            "awaiting manual authorized PDF download."
        )
        lifecycle = "verified"
        files = SourceFiles(ingest_method="metadata_only")
        tags = ["yok_tez", f"yok_{norm_type}", "hitl_verified", "awaiting_pdf"]

    source_id = make_source_id(explicit_id=f"yok-{clean_no}")
    csl_extra: dict[str, Any] = {
        "publisher": clean_university,
        "genre": _THESIS_TYPE_LABELS[norm_type]["genre"],
    }
    if clean_advisor:
        csl_extra["advisor"] = clean_advisor

    attestation = UserAttestation(
        attested_by=clean_attester,
        reason=attest_reason,
        notes=(notes.strip() if notes and notes.strip() else default_note)[:500],
    )

    def _build_record(existing_citekeys: set[str]) -> SourceRecord:
        ck = make_citekey(authors, year_int, clean_title, existing=existing_citekeys)
        return SourceRecord(
            source_id=source_id,
            citekey=ck,
            csl=CslItem(
                id=ck,
                type="thesis",
                title=clean_title,
                author=authors,
                issued=CslIssued(date_parts=[[year_int]]),
                container_title=clean_university,
                language=language.strip() or "tr",
                abstract=clean_abstract,
                **csl_extra,
            ),
            identifiers=SourceIdentifiers(yok_thesis_no=clean_no),
            evidence_tier=evidence_tier,
            user_attestation=attestation,
            lifecycle_status=lifecycle,
            verification=SourceVerification(
                status=VerificationStatus.MANUAL_HITL_VERIFIED,
                retraction_status="unchecked",
                vor_status="not_applicable",
                peer_reviewed=False,
                sources_consulted=["manual_hitl"],
            ),
            files=files,
            tags=tags,
        )

    saved_flag = False
    if save and ws is not None:
        with ws.update_catalog() as catalog:
            existing_citekeys = {s.citekey for s in catalog.sources}
            record = _build_record(existing_citekeys)
            existing = catalog.get_by_id(source_id) or next(
                (s for s in catalog.sources if s.identifiers.yok_thesis_no == clean_no),
                None,
            )
            if existing is not None:
                record = merge_source_records_monotonic(
                    existing,
                    record,
                    preserve_existing_identity=True,
                )
            catalog.upsert(record)
            saved_flag = True
    else:
        existing_citekeys = (
            {s.citekey for s in ws.load_catalog().sources} if ws is not None else set()
        )
        record = _build_record(existing_citekeys)

    prov_id: str | None = None
    if ws is not None:
        meta_hash = sha256_bytes(
            json.dumps(
                {
                    "yok_thesis_no": clean_no,
                    "title": clean_title,
                    "year": year_int,
                    "university": clean_university,
                    "thesis_type": norm_type,
                    "pdf_verified": pdf_verified,
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        )
        ev = record_event(
            ws,
            activity_type="human_review",
            tool_name="ri tr-discover yok-import",
            parameters_sha256=meta_hash,
            generated_entity_ids=[record.source_id] if saved_flag else [],
            input_sha256=pdf_sha256,
            llm_involved=False,
            disclosure_category="none",
            human_verified=True,
            summary_note=_scrub_note(
                f"HITL YÖK thesis #{clean_no} ({norm_type}, {year_int}) imported as "
                f"{evidence_tier.value} (pdf_verified={pdf_verified}, saved={saved_flag})."
            )[:480],
        )
        prov_id = ev.prov_id

    return YokImportResult(
        record=record,
        evidence_tier=evidence_tier,
        pdf_verified=pdf_verified,
        pdf_sha256=pdf_sha256,
        saved=saved_flag,
        warnings=warnings,
        provenance_event_id=prov_id,
    )


def _is_forbidden_ip_or_local(hostname: str) -> bool:
    return is_forbidden_host_literal(hostname)


def validate_institutional_oai_url(
    oai_base_url: str,
    *,
    allowed_domains: Sequence[str] | None = None,
) -> str:
    """Validate an institutional/Harman OAI-PMH URL against HTTPS, SSRF, and ADR-010 rules."""
    clean_url = validate_oai_base_url(oai_base_url)
    parts = urllib.parse.urlsplit(clean_url)
    host = (parts.hostname or "").strip().lower().rstrip(".")

    if host in FORBIDDEN_YOK_HOSTS or host.endswith(".tez.yok.gov.tr"):
        raise ValueError(
            f"Blocked URL {clean_url!r}: automated scraping or harvesting against "
            "YÖK Ulusal Tez Merkezi (tez.yok.gov.tr) is permanently banned by ADR-010. "
            "Use 'ri tr-discover yok-plan' and 'ri tr-discover yok-import' instead."
        )

    if _is_forbidden_ip_or_local(host):
        raise ValueError(
            f"Blocked local/private OAI-PMH host {host!r}; only public HTTPS institutional "
            "repositories are allowed."
        )

    raw_allowlist = (
        allowed_domains if allowed_domains is not None else DEFAULT_INSTITUTIONAL_OAI_ALLOWLIST
    )
    allowlist = tuple(d.strip().lower().rstrip(".") for d in raw_allowlist if d.strip())
    allowed = False
    for rule in allowlist:
        if rule.startswith("."):
            if host.endswith(rule) and len(host) > len(rule):
                allowed = True
                break
        elif host == rule or host.endswith(f".{rule}"):
            allowed = True
            break

    if not allowed:
        raise ValueError(
            f"OAI-PMH host {host!r} is not in the institutional/Harman allowlist "
            f"({', '.join(allowlist)})."
        )
    return clean_url


def harvest_institutional_oai(
    oai_base_url: str,
    *,
    from_date: str | None = None,
    until_date: str | None = None,
    set_spec: str | None = None,
    max_pages: int = 5,
    ws: Workspace | None = None,
    save: bool = False,
    http: AcademicHttpClient | None = None,
    pacer: OaiPacer | None = None,
    allowed_domains: Sequence[str] | None = None,
) -> OaiHarvestResult:
    """Harvest open university institutional repositories or ULAKBİM Harman via OAI-PMH v2.0."""
    validated_url = validate_institutional_oai_url(
        oai_base_url,
        allowed_domains=allowed_domains,
    )
    return harvest_oai_pmh(
        validated_url,
        from_date=from_date,
        until_date=until_date,
        set_spec=set_spec,
        max_pages=max_pages,
        authority="harman_oai",
        tool_name="ri tr-discover harman-oai",
        extra_tags=["harman_oai", "institutional_repo"],
        ws=ws,
        save=save,
        http=http,
        pacer=pacer,
        url_validator=lambda hop: validate_institutional_oai_url(
            hop, allowed_domains=allowed_domains
        ),
    )
