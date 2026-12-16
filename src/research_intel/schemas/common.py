"""Shared constants, enums, type aliases, and CLI envelope models (schema v2.0.0)."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)

SCHEMA_VERSION: Literal["2.0.0"] = "2.0.0"

SHA256_PATTERN = r"^[a-f0-9]{64}$"
KEBAB_ID_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
SEMVER_PATTERN = r"^[0-9]+\.[0-9]+\.[0-9]+$"
ORCID_PATTERN = r"^[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]$"
DOI_PATTERN = r"^10\.[0-9]{4,9}/\S+$"

Locale = Literal["tr", "en"]
SkillDistributionMode = Literal["global", "local"]


def utc_now() -> datetime:
    """Return current UTC-aware datetime."""
    return datetime.now(UTC)


def utc_now_iso() -> str:
    """Return current UTC timestamp in canonical RFC 3339 Z format."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _validate_iso_datetime(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if not isinstance(value, str):
        raise ValueError("Expected ISO-8601 UTC datetime string")
    text = value.strip()
    if not text or ("T" not in text and "t" not in text and " " not in text):
        raise ValueError(f"Expected full ISO-8601 date-time string, got {value!r}")
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


IsoDatetime = Annotated[str, BeforeValidator(_validate_iso_datetime)]
Sha256Hex = Annotated[str, StringConstraints(pattern=SHA256_PATTERN)]
KebabId = Annotated[str, StringConstraints(pattern=KEBAB_ID_PATTERN, min_length=2, max_length=64)]


class ExitCode(IntEnum):
    """Standard deterministic CLI exit codes (v2.0 contract)."""

    OK = 0
    ERROR = 1
    USAGE_ERROR = 2
    TRANSIENT_ERROR = 3
    GATE_BLOCKED = 4


class EvidenceTier(StrEnum):
    """Tiered evidence levels (ADR-009): L1/L2/L3 verified + two fail-closed blocks."""

    L1_FULLTEXT_SPAN = "L1_FULLTEXT_SPAN"
    L2_ABSTRACT_ONLY = "L2_ABSTRACT_ONLY"
    L3_METADATA_CITED = "L3_METADATA_CITED"
    UNVERIFIED_BLOCKED = "UNVERIFIED_BLOCKED"
    RETRACTED_BLOCKED = "RETRACTED_BLOCKED"


VERIFIED_EVIDENCE_TIERS: frozenset[EvidenceTier] = frozenset(
    {
        EvidenceTier.L1_FULLTEXT_SPAN,
        EvidenceTier.L2_ABSTRACT_ONLY,
        EvidenceTier.L3_METADATA_CITED,
    }
)


def _ensure_verified_tier(tier: EvidenceTier) -> EvidenceTier:
    if tier not in VERIFIED_EVIDENCE_TIERS:
        raise ValueError(
            f"Blocked evidence_tier {tier.value!r} cannot be used for verified evidence or claims; "
            "expected L1_FULLTEXT_SPAN, L2_ABSTRACT_ONLY, or L3_METADATA_CITED."
        )
    return tier


VerifiedEvidenceTier = Annotated[EvidenceTier, AfterValidator(_ensure_verified_tier)]


class VerificationStatus(StrEnum):
    """Layer A multi-source verification outcomes."""

    VERIFIED = "verified"
    PARTIAL = "partial"
    CONFLICT = "conflict"
    UNVERIFIED = "unverified"
    NOT_FOUND = "not_found"
    NETWORK_UNAVAILABLE = "network_unavailable"
    TRANSIENT_ERROR = "transient_error"
    RETRACTED_BLOCKED = "retracted_blocked"
    MANUAL_HITL_VERIFIED = "manual_hitl_verified"


class EntailmentVerdict(StrEnum):
    """Layer B isolated entailment verdicts."""

    SUPPORTED = "SUPPORTED"
    PARTIALLY_SUPPORTED = "PARTIALLY_SUPPORTED"
    OVERREACH = "OVERREACH"
    UNSUPPORTED_NEI = "UNSUPPORTED_NEI"
    CONTRADICTED = "CONTRADICTED"


class CapabilityGateId(StrEnum):
    """Five non-linear, domain-independent core capability gates (CG1..CG5)."""

    CG1_WORKSPACE_VALID = "CG1_WORKSPACE_VALID"
    CG2_SOURCES_VERIFIED = "CG2_SOURCES_VERIFIED"
    CG3_EVIDENCE_LINKED = "CG3_EVIDENCE_LINKED"
    CG4_CLAIMS_AUDITED = "CG4_CLAIMS_AUDITED"
    CG5_PACK_VALIDATED = "CG5_PACK_VALIDATED"


class GateState(StrEnum):
    """Status of an individual capability gate (serializes to schema v2.0 lowercase values)."""

    PASS = "passed"
    FAIL = "failed"
    PENDING = "pending"
    WAIVED_WITH_HUMAN_APPROVAL = "waived_with_human_approval"

    @classmethod
    def _missing_(cls, value: object) -> GateState | None:
        if isinstance(value, str):
            normalized = value.strip().lower()
            aliases = {
                "pass": cls.PASS,
                "passed": cls.PASS,
                "fail": cls.FAIL,
                "failed": cls.FAIL,
                "pending": cls.PENDING,
                "stale": cls.PENDING,
                "waived_with_human_approval": cls.WAIVED_WITH_HUMAN_APPROVAL,
            }
            return aliases.get(normalized)
        return None


class CliMessage(BaseModel):
    """Structured warning or error item inside a CLI envelope."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)
    source_id: str | None = None
    remediation: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class CliEnvelope(BaseModel):
    """Canonical JSON output contract for every ``ri`` CLI command."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    command: str = Field(..., min_length=1)
    ok: bool
    exit_code: int
    workspace_id: str | None = None
    locale: Locale | None = None
    capability_gates: dict[str, str] | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    warnings: list[CliMessage] = Field(default_factory=list)
    errors: list[CliMessage] = Field(default_factory=list)
    provenance_event_id: str | None = None
    telemetry: dict[str, Any] = Field(default_factory=dict)
