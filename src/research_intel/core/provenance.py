"""Lean flat PROV-O provenance logger, JSON-LD exporter, and multi-format AI disclosure."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from research_intel import __version__
from research_intel.core.io_utils import (
    read_jsonl,
    read_text_utf8,
    sha256_bytes,
    workspace_file_lock,
)
from research_intel.core.security import redact_secrets
from research_intel.core.workspace import Workspace
from research_intel.schemas.common import ExitCode
from research_intel.schemas.pack import DisclosureFormat
from research_intel.schemas.provenance import (
    ActivityType,
    AgentKind,
    DisclosureCategory,
    HostPlatform,
    ProvenanceEvent,
)

GENESIS_CHAIN_SHA256: str = "0" * 64
_SHA256_HEX_RE = re.compile(r"^[a-f0-9]{64}$")

_DISCLOSURE_LABELS_TR: dict[str, str] = {
    "literature_search_assist": "Literatür tarama ve anahtar kelime desteği",
    "summarization_assist": "Kaynak özetleme ve yapısal sentez desteği",
    "language_editing": "Akademik dil ve yazım düzenlemesi",
    "code_analysis_assist": "Veri analizi ve kod geliştirme desteği",
    "critical_review_simulation": "Eleştirel değerlendirme ve hakem simülasyonu",
    "formatting_assist": "Biçimlendirme ve şablon uyarlama desteği",
}

_DISCLOSURE_LABELS_EN: dict[str, str] = {
    "literature_search_assist": "Literature discovery and query formulation assistance",
    "summarization_assist": "Source summarization and structured synthesis assistance",
    "language_editing": "Academic language editing and proofreading",
    "code_analysis_assist": "Data analysis and software scripting assistance",
    "critical_review_simulation": "Critical review and reviewer simulation",
    "formatting_assist": "Document formatting and template alignment",
}


def generate_prov_id() -> str:
    """Generate a unique schema-compliant ``prov-*`` event identifier."""
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    token = secrets.token_hex(4)
    return f"prov-{stamp}-{token}"


def compute_event_chain_sha256(
    event: ProvenanceEvent | Mapping[str, Any],
    *,
    chain_prev_sha256: str | None = None,
) -> str:
    """Compute canonical SHA-256 over ``chain_prev_sha256`` + event payload (no event hash)."""
    ev = event if isinstance(event, ProvenanceEvent) else ProvenanceEvent.model_validate(event)
    payload = ev.model_dump(mode="json", by_alias=True)
    if chain_prev_sha256 is not None:
        payload["chain_prev_sha256"] = chain_prev_sha256
    payload.pop("chain_event_sha256", None)
    raw = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return sha256_bytes(raw.encode("utf-8"))


def _read_tail_chain_sha256(path: Path) -> tuple[str, bool]:
    """O(1) backward tail-seek returning ``(prev_chain_sha256, needs_leading_newline)``."""
    if not path.is_file():
        return GENESIS_CHAIN_SHA256, False
    size = path.stat().st_size
    if size == 0:
        return GENESIS_CHAIN_SHA256, False

    with path.open("rb") as fh:
        fh.seek(size - 1)
        needs_leading_newline = fh.read(1) != b"\n"

        # Step 1: skip any trailing blank lines / whitespace from EOF.
        end = size
        while end > 0:
            start = max(0, end - 4096)
            fh.seek(start)
            buf = fh.read(end - start)
            stripped = buf.rstrip(b" \t\r\n")
            if stripped:
                end = start + len(stripped)
                break
            end = start
        if end == 0:
            return GENESIS_CHAIN_SHA256, needs_leading_newline

        # Step 2: scan backwards in growing chunks to the newline before the last non-empty line.
        chunk_size = 4096
        pos = end
        chunks: list[bytes] = []
        while pos > 0:
            read_start = max(0, pos - chunk_size)
            fh.seek(read_start)
            piece = fh.read(pos - read_start)
            nl = piece.rfind(b"\n")
            if nl != -1:
                chunks.append(piece[nl + 1 :])
                break
            chunks.append(piece)
            pos = read_start
            chunk_size = min(chunk_size * 2, 1024 * 1024)
        chunks.reverse()
        last_line_bytes = b"".join(chunks).lstrip(b"\xef\xbb\xbf").strip()

    if not last_line_bytes:
        return GENESIS_CHAIN_SHA256, needs_leading_newline

    try:
        last_obj = json.loads(last_line_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"Cannot append to provenance chain: tail line in {path} is malformed ({exc})."
        ) from exc

    if not isinstance(last_obj, dict):
        raise ValueError(
            f"Cannot append to provenance chain: tail line in {path} is not a JSON object."
        )

    tail_event_sha = last_obj.get("chain_event_sha256")
    tail_prev_sha = last_obj.get("chain_prev_sha256")
    if tail_event_sha is None:
        if tail_prev_sha is not None:
            raise ValueError(
                f"Cannot append to provenance chain: tail event in {path} has "
                "chain_prev_sha256 without chain_event_sha256."
            )
        # Pre-v2.3 legacy unchained log: start the cryptographic chain cleanly at genesis.
        return GENESIS_CHAIN_SHA256, needs_leading_newline

    if not isinstance(tail_event_sha, str) or not _SHA256_HEX_RE.fullmatch(tail_event_sha):
        raise ValueError(
            f"Cannot append to provenance chain: invalid tail chain_event_sha256 in {path}."
        )
    return tail_event_sha, needs_leading_newline


def _coerce_event(item: ProvenanceEvent | Mapping[str, Any]) -> ProvenanceEvent:
    if isinstance(item, ProvenanceEvent):
        return item
    data = dict(item)
    data.setdefault("prov_id", generate_prov_id())
    data.setdefault("tool_version", __version__)
    data.setdefault("agent_kind", "deterministic_tool")
    data.setdefault("agent_id", "ri-cli")
    data.setdefault("host_platform", "cli_local")
    data.setdefault("llm_involved", False)
    data.setdefault("disclosure_category", "none")
    data.setdefault("human_verified", False)
    return ProvenanceEvent.model_validate(data)


def record_events_batch(
    workspace: Workspace,
    events: Sequence[ProvenanceEvent | Mapping[str, Any]],
) -> list[ProvenanceEvent]:
    """Validate, hash-chain, and atomically append a batch of provenance events under lock."""
    if not events:
        return []
    validated = [_coerce_event(item) for item in events]
    target = workspace.provenance_path
    target.parent.mkdir(parents=True, exist_ok=True)

    with workspace_file_lock(target):
        prev_sha, needs_leading_newline = _read_tail_chain_sha256(target)
        chained_events: list[ProvenanceEvent] = []
        serialized_lines: list[str] = []

        for ev in validated:
            ev_with_prev = ev.model_copy(
                update={"chain_prev_sha256": prev_sha, "chain_event_sha256": None}
            )
            ev_sha = compute_event_chain_sha256(ev_with_prev)
            chained = ev_with_prev.model_copy(update={"chain_event_sha256": ev_sha})
            chained_events.append(chained)
            serialized_lines.append(
                json.dumps(
                    chained.model_dump(mode="json", by_alias=True),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            )
            prev_sha = ev_sha

        prefix = "\n" if needs_leading_newline else ""
        payload_text = prefix + "\n".join(serialized_lines) + "\n"
        with target.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(payload_text)
            fh.flush()
            os.fsync(fh.fileno())

    return chained_events


def record_event(
    workspace: Workspace,
    *,
    activity_type: ActivityType,
    tool_name: str,
    agent_kind: AgentKind = "deterministic_tool",
    agent_id: str = "ri-cli",
    llm_involved: bool = False,
    disclosure_category: DisclosureCategory = "none",
    human_verified: bool = False,
    tool_version: str = __version__,
    used_entity_ids: list[str] | None = None,
    generated_entity_ids: list[str] | None = None,
    was_derived_from: list[str] | None = None,
    parameters_sha256: str | None = None,
    input_sha256: str | None = None,
    output_sha256: str | None = None,
    host_platform: HostPlatform | None = "cli_local",
    model_id: str | None = None,
    summary_note: str | None = None,
    prov_id: str | None = None,
) -> ProvenanceEvent:
    """Validate (including privacy/secret scrubbing), hash-chain, and append a provenance event."""
    event = ProvenanceEvent(
        prov_id=prov_id or generate_prov_id(),
        activity_type=activity_type,
        tool_name=tool_name,
        tool_version=tool_version,
        parameters_sha256=parameters_sha256,
        agent_kind=agent_kind,
        agent_id=agent_id,
        host_platform=host_platform,
        model_id=model_id,
        used_entity_ids=list(used_entity_ids or []),
        generated_entity_ids=list(generated_entity_ids or []),
        was_derived_from=list(was_derived_from or []),
        input_sha256=input_sha256,
        output_sha256=output_sha256,
        llm_involved=llm_involved,
        disclosure_category=disclosure_category,
        human_verified=human_verified,
        summary_note=summary_note,
    )
    return record_events_batch(workspace, [event])[0]


def verify_provenance_chain(workspace: Workspace) -> dict[str, Any]:
    """Verify the SHA-256 cryptographic hash chain of ``logs/provenance.jsonl``.

    Backward-compatible with pre-v2.3 legacy unchained prefix lines while failing closed
    (``ok=False``, ``exit_code=4``) on any tampered, deleted, reordered, half-chained,
    malformed, or post-chain unchained event.
    """
    prov_path = workspace.provenance_path
    if not prov_path.is_file():
        return {
            "ok": True,
            "exit_code": int(ExitCode.OK),
            "events_total": 0,
            "chained_events": 0,
            "legacy_unchained_events": 0,
            "head_sha256": None,
            "errors": [],
            "warnings": [],
        }

    with workspace_file_lock(prov_path):
        lines = read_text_utf8(prov_path).splitlines()

    events_total = 0
    chained_events = 0
    legacy_unchained_events = 0
    chain_started = False
    expected_prev: str = GENESIS_CHAIN_SHA256
    head_sha256: str | None = None
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        events_total += 1

        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            errors.append(
                {
                    "code": "PROVENANCE_CHAIN_MALFORMED_LINE",
                    "line": line_no,
                    "message": (
                        f"Malformed JSON in logs/provenance.jsonl at line {line_no}: {exc.msg}"
                    ),
                    "remediation": (
                        "Restore logs/provenance.jsonl from a verified backup; never hand-edit "
                        "chained provenance records."
                    ),
                }
            )
            continue

        if not isinstance(obj, dict):
            errors.append(
                {
                    "code": "PROVENANCE_CHAIN_MALFORMED_LINE",
                    "line": line_no,
                    "message": f"logs/provenance.jsonl line {line_no} is not a JSON object.",
                    "remediation": "Restore logs/provenance.jsonl from a verified backup.",
                }
            )
            continue

        try:
            ev = ProvenanceEvent.model_validate(obj)
        except ValidationError as exc:
            first_msg = exc.errors(include_url=False)[0].get("msg", "validation failed")
            errors.append(
                {
                    "code": "PROVENANCE_CHAIN_INVALID_EVENT",
                    "line": line_no,
                    "prov_id": obj.get("prov_id") if isinstance(obj.get("prov_id"), str) else None,
                    "message": (
                        f"Invalid ProvenanceEvent at logs/provenance.jsonl:{line_no}: "
                        f"{redact_secrets(str(first_msg))}"
                    ),
                    "remediation": (
                        "Inspect logs/provenance.jsonl for schema corruption or privacy violations."
                    ),
                }
            )
            continue

        prev_sha = ev.chain_prev_sha256
        curr_sha = ev.chain_event_sha256

        if prev_sha is None and curr_sha is None:
            if chain_started:
                errors.append(
                    {
                        "code": "PROVENANCE_CHAIN_UNCHAINED_AFTER_CHAIN",
                        "line": line_no,
                        "prov_id": ev.prov_id,
                        "message": (
                            f"Unchained provenance event '{ev.prov_id}' at line {line_no} "
                            "appears after SHA-256 chaining was already established."
                        ),
                        "remediation": (
                            "Investigate unauthorized or non-kernel appends to "
                            "logs/provenance.jsonl."
                        ),
                    }
                )
            else:
                legacy_unchained_events += 1
            continue

        if prev_sha is None or curr_sha is None:
            chain_started = True
            errors.append(
                {
                    "code": "PROVENANCE_CHAIN_PARTIAL_FIELDS",
                    "line": line_no,
                    "prov_id": ev.prov_id,
                    "message": (
                        f"Provenance event '{ev.prov_id}' at line {line_no} has incomplete "
                        "hash-chain fields (both chain_prev_sha256 and chain_event_sha256 "
                        "are required)."
                    ),
                    "remediation": (
                        "Restore logs/provenance.jsonl from an untampered checkpoint."
                    ),
                }
            )
            if curr_sha is not None:
                expected_prev = curr_sha
                head_sha256 = curr_sha
            continue

        chain_started = True
        chained_events += 1

        if not hmac.compare_digest(prev_sha, expected_prev):
            errors.append(
                {
                    "code": "PROVENANCE_CHAIN_BROKEN_LINK",
                    "line": line_no,
                    "prov_id": ev.prov_id,
                    "expected_prev_sha256": expected_prev,
                    "actual_prev_sha256": prev_sha,
                    "message": (
                        f"Broken provenance hash-chain link at line {line_no} ('{ev.prov_id}'): "
                        "chain_prev_sha256 does not match the preceding event's digest "
                        "(possible deletion, insertion, or reordering)."
                    ),
                    "remediation": (
                        "Audit logs/provenance.jsonl for deleted, inserted, or reordered records."
                    ),
                }
            )

        recomputed_sha = compute_event_chain_sha256(ev)
        if not hmac.compare_digest(recomputed_sha, curr_sha):
            errors.append(
                {
                    "code": "PROVENANCE_CHAIN_HASH_MISMATCH",
                    "line": line_no,
                    "prov_id": ev.prov_id,
                    "expected_event_sha256": recomputed_sha,
                    "recorded_event_sha256": curr_sha,
                    "message": (
                        f"Tampered provenance event at line {line_no} ('{ev.prov_id}'): "
                        "recorded chain_event_sha256 does not match canonical payload hash."
                    ),
                    "remediation": (
                        "Investigate retroactive modification of logs/provenance.jsonl and "
                        "restore from a verified archive."
                    ),
                }
            )

        expected_prev = curr_sha
        head_sha256 = curr_sha

    ok = len(errors) == 0
    return {
        "ok": ok,
        "exit_code": int(ExitCode.OK if ok else ExitCode.GATE_BLOCKED),
        "events_total": events_total,
        "chained_events": chained_events,
        "legacy_unchained_events": legacy_unchained_events,
        "head_sha256": head_sha256,
        "errors": errors,
        "warnings": warnings,
    }


def load_events(workspace: Workspace) -> list[ProvenanceEvent]:
    """Load and validate all events from ``logs/provenance.jsonl``."""
    return [ProvenanceEvent.model_validate(row) for row in read_jsonl(workspace.provenance_path)]


def _merge_jsonld_ref(
    node: dict[str, Any],
    key: str,
    ref_iri: str,
    *,
    prefer_scalar: bool = False,
) -> None:
    """Attach ``{"@id": ref_iri}`` to ``node[key]`` without creating duplicate references."""
    ref_obj = {"@id": ref_iri}
    existing = node.get(key)
    if existing is None:
        node[key] = ref_obj if prefer_scalar else [ref_obj]
        return
    if isinstance(existing, dict):
        if existing.get("@id") == ref_iri:
            return
        node[key] = [existing, ref_obj]
        return
    if isinstance(existing, list):
        if not any(isinstance(item, dict) and item.get("@id") == ref_iri for item in existing):
            existing.append(ref_obj)


def export_prov_jsonld(workspace: Workspace) -> dict[str, Any]:
    """Export ``logs/provenance.jsonl`` as a W3C PROV-O JSON-LD graph with unique ``@id`` nodes."""
    events = load_events(workspace)
    graph: list[dict[str, Any]] = []
    agent_nodes: dict[str, dict[str, Any]] = {}
    activity_nodes: dict[str, dict[str, Any]] = {}
    entity_nodes: dict[str, dict[str, Any]] = {}

    def _get_or_create_entity(eid: str) -> dict[str, Any]:
        ent_iri = f"urn:ri:entity:{eid}"
        node = entity_nodes.get(ent_iri)
        if node is None:
            node = {"@id": ent_iri, "@type": "prov:Entity", "ri:entityId": eid}
            entity_nodes[ent_iri] = node
            graph.append(node)
        return node

    for ev in events:
        agent_iri = f"urn:ri:agent:{ev.agent_id}"
        if agent_iri not in agent_nodes:
            agent_node: dict[str, Any] = {
                "@id": agent_iri,
                "@type": "prov:Agent",
                "ri:agentKind": ev.agent_kind,
                "ri:agentId": ev.agent_id,
            }
            if ev.host_platform:
                agent_node["ri:hostPlatform"] = ev.host_platform
            if ev.model_id:
                agent_node["ri:modelId"] = ev.model_id
            agent_nodes[agent_iri] = agent_node
            graph.append(agent_node)

        activity_iri = f"urn:ri:activity:{ev.prov_id}"
        if activity_iri not in activity_nodes:
            activity_node: dict[str, Any] = {
                "@id": activity_iri,
                "@type": "prov:Activity",
                "ri:activityType": ev.activity_type,
                "ri:toolName": ev.tool_name,
                "ri:toolVersion": ev.tool_version,
                "prov:endedAtTime": {"@value": ev.timestamp, "@type": "xsd:dateTime"},
                "prov:wasAssociatedWith": {"@id": agent_iri},
                "ri:llmInvolved": ev.llm_involved,
                "ri:disclosureCategory": ev.disclosure_category,
                "ri:humanVerified": ev.human_verified,
                "ri:privacyScrubbed": ev.privacy_scrubbed,
            }
            if ev.used_entity_ids:
                activity_node["prov:used"] = [
                    {"@id": f"urn:ri:entity:{eid}"}
                    for eid in dict.fromkeys(ev.used_entity_ids)
                ]
            if ev.summary_note:
                activity_node["ri:summaryNote"] = ev.summary_note
            if ev.parameters_sha256:
                activity_node["ri:parametersSha256"] = ev.parameters_sha256
            if ev.input_sha256:
                activity_node["ri:inputSha256"] = ev.input_sha256
            if ev.output_sha256:
                activity_node["ri:outputSha256"] = ev.output_sha256
            if ev.chain_prev_sha256:
                activity_node["ri:chainPrevSha256"] = ev.chain_prev_sha256
            if ev.chain_event_sha256:
                activity_node["ri:chainEventSha256"] = ev.chain_event_sha256
            activity_nodes[activity_iri] = activity_node
            graph.append(activity_node)

        for eid in ev.used_entity_ids:
            _get_or_create_entity(eid)

        for eid in ev.generated_entity_ids:
            ent_node = _get_or_create_entity(eid)
            _merge_jsonld_ref(ent_node, "prov:wasGeneratedBy", activity_iri, prefer_scalar=True)
            for src_id in ev.was_derived_from:
                _merge_jsonld_ref(
                    ent_node,
                    "prov:wasDerivedFrom",
                    f"urn:ri:entity:{src_id}",
                    prefer_scalar=False,
                )

    return {
        "@context": {
            "prov": "http://www.w3.org/ns/prov#",
            "ri": "https://research-intel.local/ns/v2#",
            "xsd": "http://www.w3.org/2001/XMLSchema#",
        },
        "@graph": graph,
    }


def _summarize_llm_events(events: list[ProvenanceEvent]) -> dict[str, Any]:
    llm_events = [ev for ev in events if ev.llm_involved]
    models = sorted({ev.model_id for ev in llm_events if ev.model_id})
    platforms = sorted({ev.host_platform for ev in llm_events if ev.host_platform})
    categories: dict[str, int] = defaultdict(int)
    for ev in llm_events:
        categories[ev.disclosure_category] += 1
    unverified_count = sum(1 for ev in llm_events if not ev.human_verified)
    return {
        "total_events": len(events),
        "llm_events": llm_events,
        "llm_count": len(llm_events),
        "models": models,
        "platforms": platforms,
        "categories": dict(sorted(categories.items())),
        "unverified_count": unverified_count,
    }


def export_ai_disclosure(
    workspace: Workspace,
    fmt: DisclosureFormat = "generic",
) -> str:
    """Render an AI/ÜYZ usage disclosure statement from ``logs/provenance.jsonl``."""
    valid_formats: set[str] = {"tubitak-uyz", "ieee", "elsevier", "generic"}
    if fmt not in valid_formats:
        raise ValueError(
            f"Unsupported AI disclosure format {fmt!r}; expected one of {sorted(valid_formats)}"
        )

    config = workspace.load_config()
    events = load_events(workspace)
    summary = _summarize_llm_events(events)

    models_str = ", ".join(summary["models"]) if summary["models"] else "Belirtilmedi / None"
    models_en = ", ".join(summary["models"]) if summary["models"] else "None"
    platforms_str = ", ".join(summary["platforms"]) if summary["platforms"] else "cli_local"

    if fmt == "tubitak-uyz":
        lines = [
            "# Üretken Yapay Zekâ (ÜYZ) Kullanım Beyanı (TÜBİTAK ÜYZ Rehberi)",
            "",
            f"- **Proje / Çalışma Alanı:** {config.title} (`{config.workspace_id}`)",
            (
                f"- **Toplam Köken Kaydı:** {summary['total_events']} "
                f"(ÜYZ içeren: {summary['llm_count']})"
            ),
        ]
        if summary["llm_count"] == 0:
            lines.extend(
                [
                    "",
                    "Bu çalışmanın hazırlanması ve raporlanması sürecinde üretken yapay zekâ "
                    "araçları kullanılmamıştır. Tüm deterministik veri/kaynak işlemleri "
                    "`logs/provenance.jsonl` köken defterinde kayıtlıdır.",
                ]
            )
        else:
            cat_lines = [
                f"  - {_DISCLOSURE_LABELS_TR.get(cat, cat)} (`{cat}`): {cnt} işlem"
                for cat, cnt in summary["categories"].items()
            ]
            lines.extend(
                [
                    f"- **Kullanılan Model(ler):** {models_str}",
                    f"- **Çalışma Ortamı / Platform:** {platforms_str}",
                    "- **Kullanım Kapsamı:**",
                    *cat_lines,
                    "",
                    "ÜYZ araçları hiçbir bilimsel veri, deneysel ölçüm veya akademik kaynak "
                    "uydurmak amacıyla kullanılmamıştır. Tüm kaynaklar deterministik olarak "
                    "doğrulanmış; metin, analiz ve sonuçların bilimsel sorumluluğu tamamen "
                    "araştırmacı ekibe aittir.",
                ]
            )
            if summary["unverified_count"] > 0:
                lines.extend(
                    [
                        "",
                        f"> **UYARI:** {summary['unverified_count']} adet ÜYZ destekli kayıt "
                        "henüz `human_verified=true` olarak onaylanmamıştır; teslim öncesi "
                        "insan denetimi tamamlanmalıdır.",
                    ]
                )
        return "\n".join(lines) + "\n"

    if fmt == "ieee":
        lines = [
            "## Disclosure of AI-Assisted Technologies (IEEE Style)",
            "",
            f"Project: **{config.title}** (`{config.workspace_id}`).",
            "",
        ]
        if summary["llm_count"] == 0:
            lines.append(
                "No generative AI or AI-assisted technologies were used in the preparation "
                "of this work, as recorded in `logs/provenance.jsonl`."
            )
        else:
            cats = ", ".join(
                f"{_DISCLOSURE_LABELS_EN.get(cat, cat)} ({cnt})"
                for cat, cnt in summary["categories"].items()
            )
            lines.append(
                f"During the preparation of this work, the authors used {models_en} "
                f"(platform: {platforms_str}) for the following documented activities: {cats}. "
                "All bibliographic references and quantitative findings were verified via "
                "deterministic provenance checks, and the authors assume full responsibility "
                "for the accuracy and integrity of the final content."
            )
            if summary["unverified_count"] > 0:
                lines.extend(
                    [
                        "",
                        f"WARNING: {summary['unverified_count']} AI-assisted provenance event(s) "
                        "are pending human verification (`human_verified=false`).",
                    ]
                )
        return "\n".join(lines) + "\n"

    if fmt == "elsevier":
        lines = [
            "## Declaration of Generative AI and AI-Assisted Technologies in the Writing Process",
            "",
        ]
        if summary["llm_count"] == 0:
            lines.append(
                f"During the preparation of \"{config.title}\", the authors did not use "
                "generative AI or AI-assisted technologies."
            )
        else:
            cats = "; ".join(
                f"{_DISCLOSURE_LABELS_EN.get(cat, cat)} ({cnt} event(s))"
                for cat, cnt in summary["categories"].items()
            )
            lines.append(
                f"During the preparation of this work, the authors used {models_en} in order to "
                f"support: {cats}. After using this tool/service, the authors reviewed and edited "
                "the content as needed and take full responsibility for the content of the "
                "publication."
            )
            if summary["unverified_count"] > 0:
                lines.extend(
                    [
                        "",
                        f"Note: {summary['unverified_count']} event(s) still require explicit "
                        "human verification before submission.",
                    ]
                )
        return "\n".join(lines) + "\n"

    # generic (locale-aware)
    if config.locale == "tr":
        lines = [
            "# Yapay Zekâ Kullanım Şeffaflık Özeti",
            "",
            f"- **Çalışma Alanı:** {config.title} (`{config.workspace_id}`)",
            f"- **Toplam Olay:** {summary['total_events']}",
            f"- **ÜYZ İçeren Olay:** {summary['llm_count']}",
            f"- **Modeller:** {models_str}",
            f"- **İnsan Onayı Bekleyen ÜYZ Olayı:** {summary['unverified_count']}",
        ]
        for cat, cnt in summary["categories"].items():
            lines.append(f"- **{_DISCLOSURE_LABELS_TR.get(cat, cat)}:** {cnt}")
        return "\n".join(lines) + "\n"

    lines = [
        "# AI Usage Transparency Summary",
        "",
        f"- **Workspace:** {config.title} (`{config.workspace_id}`)",
        f"- **Total Provenance Events:** {summary['total_events']}",
        f"- **LLM-Involved Events:** {summary['llm_count']}",
        f"- **Models:** {models_en}",
        f"- **Pending Human Verification:** {summary['unverified_count']}",
    ]
    for cat, cnt in summary["categories"].items():
        lines.append(f"- **{_DISCLOSURE_LABELS_EN.get(cat, cat)}:** {cnt}")
    return "\n".join(lines) + "\n"


__all__ = [
    "GENESIS_CHAIN_SHA256",
    "compute_event_chain_sha256",
    "export_ai_disclosure",
    "export_prov_jsonld",
    "generate_prov_id",
    "load_events",
    "record_event",
    "record_events_batch",
    "verify_provenance_chain",
]

