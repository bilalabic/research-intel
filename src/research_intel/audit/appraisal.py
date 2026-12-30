"""Deterministic critical appraisal (RoB 2, ROBINS-I v2, QUADAS-2, INSPECT-SR) & GRADE engine.

Zero LLM API calls, zero external dependencies beyond Python stdlib and Pydantic, and
fail-closed persistence into ``sources/appraisal.jsonl`` with hash-chained
``ProvenanceEvent(activity_type="appraisal_audit")`` logging.

Methodological references:
    RoB 2          Sterne et al. (2019), BMJ 366:l4898
    ROBINS-I v2    Sterne et al. (2016), BMJ 355:i4919; ROBINS-I V2 (Nov 2024)
    QUADAS-2       Whiting et al. (2011), Ann. Intern. Med. 155:529-536
    INSPECT-SR     Wilkinson et al. (2025/2026), BMJ — Trustworthiness Assessment
    GRADE          Guyatt et al. (2011), J. Clin. Epidemiol. 64:383-394 & 64:1283-1293 (OIS);
                   Schunemann et al. (2019), J. Clin. Epidemiol. 111:105-114
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from statistics import NormalDist
from typing import Any, Literal, cast

from research_intel.core.errors import IntegrityBlockedError, UsageOrSchemaError
from research_intel.core.io_utils import read_json, read_jsonl, sha256_bytes, workspace_file_lock
from research_intel.core.provenance import generate_prov_id, record_event
from research_intel.core.security import PathEscapeError, resolve_safe_path
from research_intel.core.workspace import Workspace
from research_intel.schemas.appraisal import (
    GRADE_DOWNGRADE_DOMAINS,
    GRADE_LEVEL_TO_SCORE,
    GRADE_SCORE_TO_LEVEL,
    GRADE_UPGRADE_DOMAINS,
    INSPECT_SR_DOMAINS,
    QUADAS2_APPLICABILITY_DOMAINS,
    TOOL_ALLOWED_JUDGMENTS,
    TOOL_DOMAINS,
    AppraisalJudgment,
    AppraisalSummary,
    AppraisalTool,
    DomainCategory,
    DomainJudgment,
    GradeAdjustment,
    GradeCertaintyLevel,
    GradeDomainAssessment,
    GradeOutcomeCertainty,
    GradeStudyDesign,
    InspectSrJudgment,
    Quadas2Judgment,
    Rob2Judgment,
    RobinsIJudgment,
    SignalingAnswer,
    StudyAppraisalRecord,
)
from research_intel.schemas.catalog import SourceRecord
from research_intel.schemas.common import VERIFIED_EVIDENCE_TIERS, EvidenceTier, Locale

APPRAISAL_LEDGER_FILENAME = "appraisal.jsonl"

_STD_NORM = NormalDist()
_MAX_SEED_DOC_BYTES = 10 * 1024 * 1024

_HIGH_RISK_JUDGMENTS: frozenset[str] = frozenset(
    {"high", "serious", "critical", "serious_concerns"}
)
_MODERATE_RISK_JUDGMENTS: frozenset[str] = frozenset(
    {"some_concerns", "moderate", "unclear", "no_information"}
)

_GRADE_BADGES_EN: dict[GradeCertaintyLevel, str] = {
    "high": "⊕⊕⊕⊕ High",
    "moderate": "⊕⊕⊕◯ Moderate",
    "low": "⊕⊕◯◯ Low",
    "very_low": "⊕◯◯◯ Very low",
}

_GRADE_BADGES_TR: dict[GradeCertaintyLevel, str] = {
    "high": "⊕⊕⊕⊕ Yüksek",
    "moderate": "⊕⊕⊕◯ Orta",
    "low": "⊕⊕◯◯ Düşük",
    "very_low": "⊕◯◯◯ Çok düşük",
}

_GRADE_DOMAIN_LABELS_EN: dict[str, str] = {
    "risk_of_bias": "Risk of bias",
    "inconsistency": "Inconsistency",
    "indirectness": "Indirectness",
    "imprecision": "Imprecision",
    "publication_bias": "Publication bias",
    "large_effect": "Large effect",
    "dose_response": "Dose-response gradient",
    "residual_confounding": "Plausible residual confounding",
}

_GRADE_DOMAIN_LABELS_TR: dict[str, str] = {
    "risk_of_bias": "Yanlılık riski",
    "inconsistency": "Tutarsızlık",
    "indirectness": "Dolaylılık",
    "imprecision": "Kesinsizlik",
    "publication_bias": "Yayın yanlılığı",
    "large_effect": "Büyük etki",
    "dose_response": "Doz-yanıt eğimi",
    "residual_confounding": "Olası artık karıştırıcı etki",
}

_DESIGN_LABELS_EN: dict[GradeStudyDesign, str] = {
    "rct": "Randomized trials",
    "observational": "Observational studies",
    "robins_i_v2": "Non-randomized (ROBINS-I v2)",
}

_DESIGN_LABELS_TR: dict[GradeStudyDesign, str] = {
    "rct": "Randomize kontrollü çalışmalar",
    "observational": "Gözlemsel çalışmalar",
    "robins_i_v2": "Randomize olmayan (ROBINS-I v2)",
}

_SIGNALING_ALIASES: dict[str, SignalingAnswer] = {
    "y": "yes",
    "yes": "yes",
    "py": "probably_yes",
    "probably_yes": "probably_yes",
    "probably yes": "probably_yes",
    "pn": "probably_no",
    "probably_no": "probably_no",
    "probably no": "probably_no",
    "n": "no",
    "no": "no",
    "ni": "no_information",
    "no_information": "no_information",
    "no information": "no_information",
    "na": "not_applicable",
    "not_applicable": "not_applicable",
    "not applicable": "not_applicable",
}

_ROB2_ALIASES: dict[str, str] = {
    "d1": "D1",
    "randomization": "D1",
    "randomization_process": "D1",
    "randomisation": "D1",
    "d2": "D2",
    "deviations": "D2",
    "deviations_from_intended_interventions": "D2",
    "d3": "D3",
    "missing_data": "D3",
    "missing_outcome_data": "D3",
    "d4": "D4",
    "measurement": "D4",
    "measurement_of_outcome": "D4",
    "measurement_of_the_outcome": "D4",
    "d5": "D5",
    "selection_reported": "D5",
    "selection_of_reported_result": "D5",
    "selection_of_the_reported_result": "D5",
}

_ROBINS_ALIASES: dict[str, str] = {
    "d1": "D1",
    "confounding": "D1",
    "d2": "D2",
    "classification": "D2",
    "classification_of_interventions": "D2",
    "d3": "D3",
    "selection": "D3",
    "selection_of_participants": "D3",
    "d4": "D4",
    "deviations": "D4",
    "deviations_from_intended_interventions": "D4",
    "d5": "D5",
    "missing_data": "D5",
    "d6": "D6",
    "measurement": "D6",
    "measurement_of_outcomes": "D6",
    "d7": "D7",
    "selection_reported": "D7",
    "selection_of_reported_result": "D7",
    "selection_of_the_reported_result": "D7",
}

_QUADAS2_ROB_ALIASES: dict[str, str] = {
    "d1": "D1",
    "patient_selection": "D1",
    "d2": "D2",
    "index_test": "D2",
    "d3": "D3",
    "reference_standard": "D3",
    "d4": "D4",
    "flow_and_timing": "D4",
    "flow_timing": "D4",
}

_QUADAS2_APP_ALIASES: dict[str, str] = {
    "a1": "A1",
    "patient_selection_applicability": "A1",
    "patient_selection": "A1",
    "a2": "A2",
    "index_test_applicability": "A2",
    "index_test": "A2",
    "a3": "A3",
    "reference_standard_applicability": "A3",
    "reference_standard": "A3",
}

_INSPECT_SR_ALIASES: dict[str, str] = {
    "d1": "D1",
    "post_publication_notices": "D1",
    "post_publication": "D1",
    "notices": "D1",
    "d2": "D2",
    "study_governance_and_conduct": "D2",
    "study_conduct_governance": "D2",
    "study_conduct_governance_and_transparency": "D2",
    "governance_and_conduct": "D2",
    "governance": "D2",
    "conduct": "D2",
    "d3": "D3",
    "text_and_figures": "D3",
    "text_figures": "D3",
    "d4": "D4",
    "study_results": "D4",
    "results": "D4",
}

_INSPECT_SR_JUDGMENT_ALIASES: dict[str, InspectSrJudgment] = {
    "low_concerns": "low_concerns",
    "no_concerns": "low_concerns",
    "low": "low_concerns",
    "some_concerns": "some_concerns",
    "moderate_concerns": "some_concerns",
    "moderate": "some_concerns",
    "serious_concerns": "serious_concerns",
    "high_concerns": "serious_concerns",
    "serious": "serious_concerns",
    "high": "serious_concerns",
    "not_applicable": "not_applicable",
    "na": "not_applicable",
    "n_a": "not_applicable",
}


class AppraisalError(UsageOrSchemaError):
    """Schema, validation, or argument error in critical appraisal / GRADE (exit code 2)."""

    default_code: str = "APPRAISAL_ERROR"


class AppraisalBlockedError(IntegrityBlockedError):
    """Fail-closed scientific integrity block in critical appraisal (exit code 4)."""

    default_code: str = "APPRAISAL_BLOCKED"


# ---------------------------------------------------------------------------
# Paths & ID helpers
# ---------------------------------------------------------------------------


def appraisal_ledger_path(ws: Workspace) -> Path:
    """Return ``sources/appraisal.jsonl``."""
    return ws.sources_dir / APPRAISAL_LEDGER_FILENAME


def generate_appraisal_id(tool: AppraisalTool) -> str:
    """Generate a deterministic-pattern ``apr-*`` identifier for an appraisal record."""
    prefix = {
        "rob2": "rob2",
        "robins_i_v2": "robins",
        "quadas2": "q2",
        "inspect_sr": "inspsr",
    }[tool]
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    token = secrets.token_hex(4)
    return f"apr-{prefix}-{stamp}-{token}"


def _norm_key(raw: str) -> str:
    return re.sub(r"[\s-]+", "_", raw.strip().lower())


def _normalize_signaling_answers(
    raw_answers: Mapping[str, Any] | None,
) -> dict[str, SignalingAnswer]:
    if not raw_answers:
        return {}
    out: dict[str, SignalingAnswer] = {}
    for q_key, q_val in raw_answers.items():
        if not isinstance(q_val, str):
            raise AppraisalError(
                f"Signaling answer for '{q_key}' must be a string; got {q_val!r}.",
                code="INVALID_SIGNALING_ANSWER",
            )
        norm = _SIGNALING_ALIASES.get(q_val.strip().lower())
        if norm is None:
            raise AppraisalError(
                f"Unsupported signaling answer {q_val!r} for '{q_key}'.",
                code="INVALID_SIGNALING_ANSWER",
            )
        out[str(q_key).strip()] = norm
    return out


# ---------------------------------------------------------------------------
# Deterministic Critical Appraisal Rollup Algorithms
# ---------------------------------------------------------------------------


def evaluate_rob2_domain_signaling(
    domain_id: str,
    answers: Mapping[str, str],
) -> Rob2Judgment:
    """Derive Cochrane RoB 2 domain judgment deterministically from signaling questions.

    Implements Sterne et al. (2019, *BMJ* 366:l4898) crib-sheet decision trees for
    domains ``D1``..``D5``. Accepts canonical answers (``yes``, ``probably_yes``,
    ``probably_no``, ``no``, ``no_information``, ``not_applicable``) or short codes
    (``Y``, ``PY``, ``PN``, ``N``, ``NI``, ``NA``).
    """
    norm_dom = _ROB2_ALIASES.get(_norm_key(domain_id))
    if norm_dom is None:
        raise AppraisalError(
            f"Unknown RoB 2 domain '{domain_id}'; expected D1..D5.",
            code="UNKNOWN_APPRAISAL_DOMAIN",
        )
    norm_ans = _normalize_signaling_answers(answers)

    def _get(q_num: str) -> SignalingAnswer:
        for candidate in (q_num, f"Q{q_num}", f"q{q_num}", f"S{q_num}"):
            if candidate in norm_ans:
                return norm_ans[candidate]
        return "no_information"

    yes_set = {"yes", "probably_yes"}
    no_set = {"no", "probably_no"}

    if norm_dom == "D1":
        q11, q12, q13 = _get("1.1"), _get("1.2"), _get("1.3")
        if q12 in no_set:
            return "high"
        if q12 == "no_information":
            return "high" if q13 in yes_set else "some_concerns"
        # q12 in yes_set
        if q11 in (yes_set | {"no_information"}) and q13 in (no_set | {"no_information"}):
            return "low"
        if q11 in no_set and q13 in yes_set:
            return "high"
        return "some_concerns"

    if norm_dom == "D2":
        q21, q22, q23 = _get("2.1"), _get("2.2"), _get("2.3")
        q24, q25, q26, q27 = _get("2.4"), _get("2.5"), _get("2.6"), _get("2.7")
        # Part 1: deviations arising from trial context
        if q21 in no_set and q22 in no_set:
            part1: Rob2Judgment = "low"
        elif q23 in no_set:
            part1 = "low"
        elif q23 == "no_information":
            part1 = "some_concerns"
        else:  # q23 in yes_set
            if q24 in no_set or q25 in yes_set:
                part1 = "some_concerns"
            else:
                part1 = "high"

        # Part 2: appropriate ITT analysis
        if q26 in yes_set:
            part2: Rob2Judgment = "low"
        elif q27 in no_set:
            part2 = "some_concerns"
        else:
            part2 = "high"

        rank = {"low": 0, "some_concerns": 1, "high": 2}
        return part1 if rank[part1] >= rank[part2] else part2

    if norm_dom == "D3":
        q31, q32, q33, q34 = _get("3.1"), _get("3.2"), _get("3.3"), _get("3.4")
        if q31 in yes_set or q32 in yes_set or q33 in no_set:
            return "low"
        if q34 in no_set:
            return "some_concerns"
        return "high"

    if norm_dom == "D4":
        q41, q42, q43, q44, q45 = _get("4.1"), _get("4.2"), _get("4.3"), _get("4.4"), _get("4.5")
        if q41 in yes_set or q42 in yes_set:
            return "high"
        if q43 in no_set:
            return "low" if q42 in no_set else "some_concerns"
        if q44 in no_set:
            return "low" if q42 in no_set else "some_concerns"
        if q45 in no_set:
            return "some_concerns"
        return "high"

    # D5: Selection of the reported result
    q51, q52, q53 = _get("5.1"), _get("5.2"), _get("5.3")
    if q52 in yes_set or q53 in yes_set:
        return "high"
    if q51 in yes_set and q52 in no_set and q53 in no_set:
        return "low"
    return "some_concerns"


def compute_rob2_overall(
    judgments: Sequence[str],
    *,
    substantially_lower_confidence: bool = False,
) -> tuple[Rob2Judgment, list[str]]:
    """Compute exact Cochrane RoB 2 overall judgment across all 5 domains.

    Rules (Sterne et al. 2019, Table 2):
    - ``high`` if ANY domain is ``high`` OR (>= 2 domains are ``some_concerns`` AND
      ``substantially_lower_confidence=True``).
    - ``some_concerns`` if >= 1 domain is ``some_concerns`` and none are ``high`` (emits an
      advisory when >= 2 domains raise some concerns without escalation).
    - ``low`` if ALL 5 domains are ``low``.
    """
    allowed = set(TOOL_ALLOWED_JUDGMENTS["rob2"])
    if len(judgments) != 5:
        raise AppraisalError(
            f"Cochrane RoB 2 requires exactly 5 domain judgments; got {len(judgments)}.",
            code="INVALID_DOMAIN_COUNT",
        )
    invalid = [j for j in judgments if j not in allowed]
    if invalid:
        raise AppraisalError(
            f"Invalid RoB 2 judgment(s): {invalid}; allowed: {sorted(allowed)}.",
            code="INVALID_APPRAISAL_JUDGMENT",
        )

    advisories: list[str] = []
    if "high" in judgments:
        return "high", advisories

    concerns_count = sum(1 for j in judgments if j == "some_concerns")
    if concerns_count >= 2:
        if substantially_lower_confidence:
            advisories.append(
                f"Escalated RoB 2 overall judgment to 'high' ({concerns_count} domains rated "
                "'some_concerns' with substantially_lower_confidence=True)."
            )
            return "high", advisories
        advisories.append(
            f"{concerns_count} RoB 2 domains rated 'some_concerns'; per Cochrane RoB 2, "
            "set substantially_lower_confidence=True if these jointly substantially lower "
            "confidence (which escalates overall risk to 'high')."
        )
        return "some_concerns", advisories

    if concerns_count == 1:
        return "some_concerns", advisories

    return "low", advisories


def compute_robins_i_v2_overall(judgments: Sequence[str]) -> RobinsIJudgment:
    """Compute exact ROBINS-I v2 overall judgment across all 7 domains.

    Precedence (Sterne et al. 2016 Table 2; ROBINS-I V2 Nov 2024):
    ``critical`` > ``serious`` > ``no_information`` (if no serious/critical) >
    ``moderate`` > ``low``.
    """
    allowed = set(TOOL_ALLOWED_JUDGMENTS["robins_i_v2"])
    if len(judgments) != 7:
        raise AppraisalError(
            f"ROBINS-I v2 requires exactly 7 domain judgments; got {len(judgments)}.",
            code="INVALID_DOMAIN_COUNT",
        )
    invalid = [j for j in judgments if j not in allowed]
    if invalid:
        raise AppraisalError(
            f"Invalid ROBINS-I v2 judgment(s): {invalid}; allowed: {sorted(allowed)}.",
            code="INVALID_APPRAISAL_JUDGMENT",
        )

    if "critical" in judgments:
        return "critical"
    if "serious" in judgments:
        return "serious"
    if "no_information" in judgments:
        return "no_information"
    if "moderate" in judgments:
        return "moderate"
    return "low"


def _rollup_quadas2_group(
    judgments: Sequence[str], *, expected_len: int, label: str
) -> Quadas2Judgment:
    allowed = set(TOOL_ALLOWED_JUDGMENTS["quadas2"])
    if len(judgments) != expected_len:
        raise AppraisalError(
            f"QUADAS-2 {label} requires exactly {expected_len} domain judgments; "
            f"got {len(judgments)}.",
            code="INVALID_DOMAIN_COUNT",
        )
    invalid = [j for j in judgments if j not in allowed]
    if invalid:
        raise AppraisalError(
            f"Invalid QUADAS-2 {label} judgment(s): {invalid}; allowed: {sorted(allowed)}.",
            code="INVALID_APPRAISAL_JUDGMENT",
        )
    if "high" in judgments:
        return "high"
    if "unclear" in judgments:
        return "unclear"
    return "low"


def compute_quadas2_overall(
    rob_judgments: Sequence[str],
    applicability_judgments: Sequence[str] | None = None,
) -> tuple[Quadas2Judgment, Quadas2Judgment | None]:
    """Compute deterministic QUADAS-2 overall Risk of Bias (4 domains) & Applicability (3)."""
    overall_rob = _rollup_quadas2_group(rob_judgments, expected_len=4, label="risk-of-bias")
    overall_app: Quadas2Judgment | None = None
    if applicability_judgments is not None and len(applicability_judgments) > 0:
        overall_app = _rollup_quadas2_group(
            applicability_judgments, expected_len=3, label="applicability"
        )
    return overall_rob, overall_app


def compute_inspect_sr_overall(
    judgments: Sequence[str],
    *,
    substantially_lower_confidence: bool = False,
) -> tuple[InspectSrJudgment, list[str]]:
    """Compute Cochrane 2026 INSPECT-SR overall trustworthiness across all 4 domains.

    Rules (Wilkinson et al. 2025/2026, *BMJ*):
    - ``serious_concerns`` if ANY domain is ``serious_concerns`` OR (>= 2 domains are
      ``some_concerns`` AND ``substantially_lower_confidence=True``).
    - ``some_concerns`` if >= 1 domain is ``some_concerns`` and none are ``serious_concerns``
      (emits an advisory when >= 2 domains raise some concerns without escalation).
    - ``not_applicable`` if ALL 4 domains are ``not_applicable`` (emits an advisory).
    - ``low_concerns`` otherwise (all assessed domains rated ``low_concerns``).
    """
    allowed = set(TOOL_ALLOWED_JUDGMENTS["inspect_sr"])
    if len(judgments) != 4:
        raise AppraisalError(
            f"Cochrane INSPECT-SR requires exactly 4 domain judgments; got {len(judgments)}.",
            code="INVALID_DOMAIN_COUNT",
        )
    invalid = [j for j in judgments if j not in allowed]
    if invalid:
        raise AppraisalError(
            f"Invalid INSPECT-SR judgment(s): {invalid}; allowed: {sorted(allowed)}.",
            code="INVALID_APPRAISAL_JUDGMENT",
        )

    advisories: list[str] = []
    if "serious_concerns" in judgments:
        return "serious_concerns", advisories

    concerns_count = sum(1 for j in judgments if j == "some_concerns")
    if concerns_count >= 2:
        if substantially_lower_confidence:
            advisories.append(
                f"Escalated INSPECT-SR overall trustworthiness to 'serious_concerns' "
                f"({concerns_count} domains rated 'some_concerns' with "
                "substantially_lower_confidence=True)."
            )
            return "serious_concerns", advisories
        advisories.append(
            f"{concerns_count} INSPECT-SR domains rated 'some_concerns'; set "
            "substantially_lower_confidence=True if these jointly trigger serious "
            "trustworthiness concerns."
        )
        return "some_concerns", advisories

    if concerns_count == 1:
        return "some_concerns", advisories

    if all(j == "not_applicable" for j in judgments):
        advisories.append(
            "All four INSPECT-SR domains are rated 'not_applicable'; obtain full text or "
            "governance documentation before drawing trustworthiness conclusions."
        )
        return "not_applicable", advisories

    return "low_concerns", advisories


# ---------------------------------------------------------------------------
# Flexible Payload Canonicalization -> Strict StudyAppraisalRecord
# ---------------------------------------------------------------------------


def _domain_spec_lookup(
    tool: AppraisalTool,
) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """Return ``(canonical_id -> (slug, label_en), alias -> canonical_id)``."""
    specs = TOOL_DOMAINS[tool]
    id_map = {did: (slug, label_en) for did, slug, label_en, _ in specs}
    aliases = {
        "rob2": _ROB2_ALIASES,
        "robins_i_v2": _ROBINS_ALIASES,
        "quadas2": _QUADAS2_ROB_ALIASES,
        "inspect_sr": _INSPECT_SR_ALIASES,
    }[tool]
    return id_map, aliases


def _normalize_judgment_for_tool(tool: AppraisalTool, raw_judgment: Any) -> str:
    norm = _norm_key(str(raw_judgment))
    if tool == "inspect_sr" and norm in _INSPECT_SR_JUDGMENT_ALIASES:
        return _INSPECT_SR_JUDGMENT_ALIASES[norm]
    return norm


def _parse_domain_entries(
    raw_domains: Any,
    *,
    tool: AppraisalTool,
    category: DomainCategory,
    allow_quadas2_applicability_split: bool = False,
) -> tuple[list[DomainJudgment], list[DomainJudgment]]:
    if category == "applicability":
        id_map = {did: (slug, label_en) for did, slug, label_en, _ in QUADAS2_APPLICABILITY_DOMAINS}
        aliases = _QUADAS2_APP_ALIASES
    else:
        id_map, aliases = _domain_spec_lookup(tool)

    app_id_map = {did: (slug, label_en) for did, slug, label_en, _ in QUADAS2_APPLICABILITY_DOMAINS}

    items: list[tuple[str | None, Any]] = []
    if isinstance(raw_domains, Mapping):
        for k, v in raw_domains.items():
            items.append((str(k), v))
    elif isinstance(raw_domains, list):
        for entry in raw_domains:
            items.append((None, entry))
    else:
        raise AppraisalError(
            f"'{category}' domains must be a JSON object or list; "
            f"got {type(raw_domains).__name__}.",
            code="INVALID_DOMAINS_PAYLOAD",
        )

    rob_out: list[DomainJudgment] = []
    app_out: list[DomainJudgment] = []

    for key_hint, entry in items:
        if isinstance(entry, DomainJudgment):
            obj: dict[str, Any] = entry.model_dump(mode="python")
        elif isinstance(entry, str):
            obj = {"domain_id": key_hint or "", "judgment": entry}
        elif isinstance(entry, Mapping):
            obj = dict(entry)
            if key_hint is not None and not obj.get("domain_id"):
                obj["domain_id"] = key_hint
        else:
            raise AppraisalError(
                f"Each domain entry must be a string or object; got {type(entry).__name__}.",
                code="INVALID_DOMAIN_ENTRY",
            )

        raw_did = str(obj.get("domain_id") or obj.get("domain") or obj.get("id") or "").strip()
        if not raw_did:
            raise AppraisalError(
                "Domain entry is missing 'domain_id'.",
                code="MISSING_DOMAIN_ID",
            )
        norm_did = _norm_key(raw_did)
        default_cat: DomainCategory = (
            "trustworthiness" if tool == "inspect_sr" and category != "applicability" else category
        )
        entry_cat = str(obj.get("category") or default_cat).strip().lower()

        target_cat: DomainCategory = default_cat
        canonical_did: str | None = None
        if (
            allow_quadas2_applicability_split
            and tool == "quadas2"
            and (
                entry_cat == "applicability"
                or norm_did in {"a1", "a2", "a3"}
                or norm_did.endswith("_applicability")
            )
        ):
            canonical_did = _QUADAS2_APP_ALIASES.get(norm_did)
            target_cat = "applicability"
        else:
            canonical_did = aliases.get(norm_did)
            if tool == "inspect_sr" and entry_cat in {"risk_of_bias", "trustworthiness"}:
                target_cat = cast(DomainCategory, entry_cat)

        if canonical_did is None:
            raise AppraisalError(
                f"Unknown domain identifier {raw_did!r} for tool '{tool}' ({target_cat}).",
                code="UNKNOWN_APPRAISAL_DOMAIN",
            )

        default_name = (
            app_id_map[canonical_did][1]
            if target_cat == "applicability"
            else id_map[canonical_did][1]
        )
        domain_name = str(obj.get("domain_name") or default_name).strip() or default_name
        sig_questions = _normalize_signaling_answers(obj.get("signaling_questions"))

        raw_judgment = obj.get("judgment")
        if raw_judgment is None:
            if tool == "rob2" and target_cat == "risk_of_bias" and sig_questions:
                raw_judgment = evaluate_rob2_domain_signaling(canonical_did, sig_questions)
            else:
                raise AppraisalError(
                    f"Domain '{canonical_did}' is missing 'judgment' "
                    "(and no derivable RoB 2 signaling_questions were supplied).",
                    code="MISSING_DOMAIN_JUDGMENT",
                )

        judgment_str = _normalize_judgment_for_tool(tool, raw_judgment)
        allowed_set = set(TOOL_ALLOWED_JUDGMENTS[tool])
        if judgment_str not in allowed_set:
            raise AppraisalError(
                f"Judgment {raw_judgment!r} for domain '{canonical_did}' is invalid for tool "
                f"'{tool}'; allowed: {sorted(allowed_set)}.",
                code="INVALID_APPRAISAL_JUDGMENT",
            )

        dj = DomainJudgment(
            domain_id=canonical_did,
            domain_name=domain_name,
            category=target_cat,
            judgment=cast(AppraisalJudgment, judgment_str),
            rationale=str(obj["rationale"]).strip() if obj.get("rationale") is not None else None,
            signaling_questions=sig_questions,
        )
        if target_cat == "applicability":
            app_out.append(dj)
        else:
            rob_out.append(dj)

    return rob_out, app_out


def build_study_appraisal(
    payload: Mapping[str, Any] | StudyAppraisalRecord,
    *,
    default_study_label: str | None = None,
) -> tuple[StudyAppraisalRecord, list[str]]:
    """Canonicalize & deterministically compute overall risk for a study appraisal payload."""
    if isinstance(payload, StudyAppraisalRecord):
        raw_dict: dict[str, Any] = payload.model_dump(mode="python")
    elif isinstance(payload, Mapping):
        raw_dict = dict(payload)
    else:
        raise AppraisalError(
            "Appraisal payload must be a StudyAppraisalRecord or JSON object.",
            code="INVALID_APPRAISAL_PAYLOAD",
        )

    raw_tool = str(raw_dict.get("tool") or "").strip().lower().replace("-", "_")
    if raw_tool == "inspectsr":
        raw_tool = "inspect_sr"
    if raw_tool not in ("rob2", "robins_i_v2", "quadas2", "inspect_sr"):
        raise AppraisalError(
            f"Unsupported appraisal tool {raw_dict.get('tool')!r}; "
            "expected 'rob2', 'robins_i_v2', 'quadas2', or 'inspect_sr'.",
            code="UNSUPPORTED_APPRAISAL_TOOL",
        )
    tool = cast(AppraisalTool, raw_tool)

    if "domains" not in raw_dict:
        raise AppraisalError(
            "Appraisal payload must include 'domains'.",
            code="MISSING_DOMAINS",
        )

    rob_domains, split_app_domains = _parse_domain_entries(
        raw_dict["domains"],
        tool=tool,
        category="trustworthiness" if tool == "inspect_sr" else "risk_of_bias",
        allow_quadas2_applicability_split=True,
    )

    explicit_app_raw = raw_dict.get("applicability_domains")
    app_domains: list[DomainJudgment] = list(split_app_domains)
    if explicit_app_raw:
        if tool != "quadas2":
            raise AppraisalError(
                f"'applicability_domains' is only valid for tool='quadas2', not '{tool}'.",
                code="INVALID_APPLICABILITY_TOOL",
            )
        _, parsed_app = _parse_domain_entries(
            explicit_app_raw,
            tool=tool,
            category="applicability",
            allow_quadas2_applicability_split=False,
        )
        # Note: _parse_domain_entries returns into app_out when category="applicability"
        app_domains.extend(parsed_app)

    # Sort domains into canonical order before running rollup
    expected_rob_ids = [spec[0] for spec in TOOL_DOMAINS[tool]]
    rob_order = {did: i for i, did in enumerate(expected_rob_ids)}
    if len({d.domain_id for d in rob_domains}) != len(rob_domains):
        raise AppraisalError(
            f"Duplicate domain entries detected for tool '{tool}'.",
            code="DUPLICATE_DOMAIN_ID",
        )
    if {d.domain_id for d in rob_domains} != set(expected_rob_ids):
        missing = [d for d in expected_rob_ids if d not in {x.domain_id for x in rob_domains}]
        raise AppraisalError(
            f"Tool '{tool}' requires all domains {expected_rob_ids}; missing: {missing}.",
            code="MISSING_REQUIRED_DOMAINS",
        )
    rob_domains = sorted(rob_domains, key=lambda d: rob_order[d.domain_id])

    substantially_lower = bool(raw_dict.get("substantially_lower_confidence", False))
    advisories: list[str] = []
    overall_app: Quadas2Judgment | None = None

    if tool == "rob2":
        computed_overall: AppraisalJudgment
        computed_overall, advisories = compute_rob2_overall(
            [d.judgment for d in rob_domains],
            substantially_lower_confidence=substantially_lower,
        )
    elif tool == "robins_i_v2":
        computed_overall = compute_robins_i_v2_overall([d.judgment for d in rob_domains])
    elif tool == "inspect_sr":
        computed_overall, advisories = compute_inspect_sr_overall(
            [d.judgment for d in rob_domains],
            substantially_lower_confidence=substantially_lower,
        )
    else:
        if app_domains:
            expected_app_ids = [spec[0] for spec in QUADAS2_APPLICABILITY_DOMAINS]
            app_order = {did: i for i, did in enumerate(expected_app_ids)}
            if len({d.domain_id for d in app_domains}) != len(app_domains) or {
                d.domain_id for d in app_domains
            } != set(expected_app_ids):
                raise AppraisalError(
                    f"QUADAS-2 applicability_domains must contain exact IDs {expected_app_ids}.",
                    code="INVALID_APPLICABILITY_DOMAINS",
                )
            app_domains = sorted(app_domains, key=lambda d: app_order[d.domain_id])
        computed_overall, overall_app = compute_quadas2_overall(
            [d.judgment for d in rob_domains],
            [d.judgment for d in app_domains] if app_domains else None,
        )

    supplied_overall = raw_dict.get("overall_judgment")
    if supplied_overall is not None:
        norm_overall = _normalize_judgment_for_tool(tool, supplied_overall)
        if norm_overall not in set(TOOL_ALLOWED_JUDGMENTS[tool]):
            raise AppraisalError(
                f"Supplied overall_judgment {supplied_overall!r} is invalid for tool '{tool}'; "
                f"allowed: {sorted(TOOL_ALLOWED_JUDGMENTS[tool])}.",
                code="INVALID_APPRAISAL_JUDGMENT",
            )
        final_overall = cast(AppraisalJudgment, norm_overall)
    else:
        final_overall = computed_overall

    override_rationale = raw_dict.get("override_rationale")
    if final_overall != computed_overall and not (
        isinstance(override_rationale, str) and override_rationale.strip()
    ):
        raise AppraisalError(
            f"Supplied overall_judgment={final_overall!r} differs from deterministic "
            f"{tool} algorithm result {computed_overall!r}; provide non-empty "
            "'override_rationale' to justify an override.",
            code="OVERALL_OVERRIDE_REQUIRES_RATIONALE",
        )

    study_label = raw_dict.get("study_label")
    if study_label is None or not str(study_label).strip():
        study_label = default_study_label

    record_data: dict[str, Any] = {
        "schema_version": raw_dict.get("schema_version", "2.0.0"),
        "appraisal_id": raw_dict.get("appraisal_id") or generate_appraisal_id(tool),
        "source_id": raw_dict.get("source_id"),
        "study_label": str(study_label).strip() if study_label is not None else None,
        "tool": tool,
        "outcome": (
            str(raw_dict["outcome"]).strip() if raw_dict.get("outcome") is not None else None
        ),
        "domains": rob_domains,
        "applicability_domains": app_domains,
        "substantially_lower_confidence": substantially_lower,
        "computed_overall_judgment": computed_overall,
        "overall_judgment": final_overall,
        "overall_applicability": overall_app,
        "override_rationale": (
            str(override_rationale).strip() if override_rationale is not None else None
        ),
        "assessor_id": raw_dict.get("assessor_id") or "lead-researcher",
        "assessor_kind": raw_dict.get("assessor_kind") or "human",
        "notes": str(raw_dict["notes"]).strip() if raw_dict.get("notes") is not None else None,
        "provenance_event_id": raw_dict.get("provenance_event_id"),
    }
    if raw_dict.get("appraised_at") is not None:
        record_data["appraised_at"] = raw_dict["appraised_at"]

    record = StudyAppraisalRecord.model_validate(record_data)
    return record, advisories


# ---------------------------------------------------------------------------
# INSPECT-SR Deterministic Signal Auto-Seeding & Advisory Citation Integrity
# ---------------------------------------------------------------------------


def _load_source_seed_text(ws: Workspace, src: SourceRecord) -> tuple[str, str, list[str]]:
    """Collect local text & document warnings for ``src`` (zero network, bounded bytes)."""
    chunks: list[str] = []
    scopes: list[str] = []
    doc_warnings: list[str] = []

    if src.csl.title:
        chunks.append(src.csl.title)
        scopes.append("title")
    if src.csl.abstract and src.csl.abstract.strip():
        chunks.append(src.csl.abstract.strip())
        scopes.append("abstract")

    tmp_dir = ws.research_dir / "tmp"
    try:
        doc_path = resolve_safe_path(tmp_dir, f"{src.source_id}.doc.json")
    except (ValueError, PathEscapeError):
        doc_path = None
    if doc_path is not None and doc_path.is_file():
        try:
            if doc_path.stat().st_size <= _MAX_SEED_DOC_BYTES:
                raw_doc = read_json(doc_path)
                if isinstance(raw_doc, Mapping):
                    full_text = raw_doc.get("full_text")
                    if isinstance(full_text, str) and full_text.strip():
                        chunks.append(full_text.strip())
                        scopes.append("full_text")
                    elif isinstance(raw_doc.get("sections"), list):
                        sec_texts = [
                            str(sec.get("text") or "").strip()
                            for sec in raw_doc["sections"]
                            if isinstance(sec, Mapping) and str(sec.get("text") or "").strip()
                        ]
                        if sec_texts:
                            chunks.append("\n\n".join(sec_texts))
                            scopes.append("full_text_sections")
                    raw_warns = raw_doc.get("warnings")
                    if isinstance(raw_warns, list):
                        doc_warnings = [str(w) for w in raw_warns if str(w).strip()]
        except (OSError, ValueError):
            pass

    if ws.evidence_path.is_file():
        try:
            ev_quotes = [
                str(row.get("verbatim_quote") or "").strip()
                for row in read_jsonl(ws.evidence_path)
                if isinstance(row, Mapping)
                and row.get("source_id") == src.source_id
                and str(row.get("verbatim_quote") or "").strip()
            ]
            if ev_quotes:
                chunks.append("\n\n".join(ev_quotes))
                scopes.append("evidence_quotes")
        except (OSError, ValueError):
            pass

    combined = "\n\n".join(chunks)
    if len(combined.encode("utf-8")) > _MAX_SEED_DOC_BYTES:
        combined = combined[: _MAX_SEED_DOC_BYTES // 2]
    scope_label = "+".join(scopes) if scopes else "none"
    return combined, scope_label, doc_warnings


def seed_inspect_sr_checks(ws: Workspace, source_id: str) -> dict[str, Any]:
    """Auto-seed Cochrane 2026 INSPECT-SR 4-domain checks from deterministic workspace signals.

    Aggregates zero-LLM offline signals across all four INSPECT-SR domains:
    - **D1 (`post_publication_notices`):** Retraction/EoC/correction status, VoR status, and
      offline Retraction Watch Hijacked Journal domain checks.
    - **D2 (`study_governance_and_conduct`):** Verification tier, peer-review / preprint status,
      metadata reconciliation issues, and author/ORCID/ROR presence.
    - **D3 (`text_and_figures`):** Cabanac et al. (2021) tortured phrases scanner and PDF
      hidden-text / prompt-injection warnings.
    - **D4 (`study_results`):** Deterministic statistical forensics (`statcheck`, GRIM,
      A-GRIMMER, DEBIT, Bhatia-Davis, group-t, ANCHOR, duplicate summary stats,
      Carlisle-Stouffer baseline balance, and PORT correlation PSD).
    """
    from research_intel.audit.forensics_tortured import scan_tortured_phrases
    from research_intel.audit.stats_integrity import (
        SEVERITY_ERROR,
        SEVERITY_WARNING,
        audit_text,
    )
    from research_intel.verify.hijacked_journals import load_hijacked_journal_index

    sid = str(source_id).strip()
    if not sid:
        raise AppraisalError(
            "seed_inspect_sr_checks requires a non-empty 'source_id'.",
            code="MISSING_SOURCE_ID",
        )
    catalog = ws.load_catalog()
    src = catalog.get_by_id(sid)
    if src is None:
        raise AppraisalBlockedError(
            f"Source '{sid}' does not exist in sources/catalog.json.",
            code="APPRAISAL_SOURCE_NOT_FOUND",
            source_id=sid,
            remediation="Verify and save the source first via 'ri verify source' or 'ri discover'.",
        )

    combined_text, text_scope, doc_warnings = _load_source_seed_text(ws, src)
    has_body_text = any(
        part in text_scope for part in ("abstract", "full_text", "evidence_quotes")
    )

    # D1: Post-publication notices (retractions, EoC, corrections, hijacked journal URLs)
    hijacked_idx = load_hijacked_journal_index(ws)
    candidate_urls = [src.csl.URL, src.files.oa_pdf_url]
    hijacked_matches = hijacked_idx.check_urls(candidate_urls)
    hijacked_summary = [
        {
            "url": m.url,
            "matched_host": m.matched_host,
            "hijacked_domain": m.entry.hijacked_domain,
            "hijacked_journal_name": m.entry.hijacked_journal_name,
            "match_type": m.match_type,
        }
        for m in hijacked_matches
    ]

    d1_reasons: list[str] = []
    d1_sig: dict[str, SignalingAnswer] = {}
    d1_judgment: InspectSrJudgment = "low_concerns"

    if (
        src.verification.retraction_status == "retracted"
        or src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        or src.lifecycle_status == "blocked_retracted"
    ):
        d1_judgment = "serious_concerns"
        d1_sig["1.1_retraction_notice"] = "yes"
        reason_detail = (
            f" ({src.verification.retraction_reason})"
            if src.verification.retraction_reason
            else ""
        )
        d1_reasons.append(f"Source is marked RETRACTED{reason_detail}.")
    elif src.verification.retraction_status == "expression_of_concern":
        d1_judgment = "serious_concerns"
        d1_sig["1.2_expression_of_concern"] = "yes"
        d1_reasons.append("Source carries an active Expression of Concern.")
    elif src.verification.retraction_status == "corrected_notice":
        d1_judgment = "some_concerns"
        d1_sig["1.3_correction_notice"] = "yes"
        d1_reasons.append("Source has a post-publication correction notice requiring verification.")
    elif src.verification.retraction_status == "unchecked":
        d1_judgment = "some_concerns"
        d1_sig["1.1_retraction_notice"] = "no_information"
        d1_reasons.append("Retraction status is unchecked; run 'ri verify retractions'.")
    else:
        d1_sig["1.1_retraction_notice"] = "no"

    if hijacked_matches:
        d1_judgment = "serious_concerns"
        d1_sig["1.4_hijacked_journal"] = "yes"
        hosts = ", ".join(m.matched_host for m in hijacked_matches)
        d1_reasons.append(f"Matched offline Hijacked Journal Checker domain(s): {hosts}.")
    else:
        d1_sig["1.4_hijacked_journal"] = "no"

    if src.verification.vor_status == "superseded_by_vor":
        if d1_judgment == "low_concerns":
            d1_judgment = "some_concerns"
        d1_sig["1.5_superseded_preprint"] = "yes"
        d1_reasons.append(
            f"Preprint is superseded by Version of Record "
            f"({src.verification.superseded_by_doi or 'DOI pending'})."
        )

    if not d1_reasons:
        d1_reasons.append(
            "No retraction, expression of concern, correction, or hijacked-journal signal detected."
        )

    # D2: Study conduct, governance and transparency
    d2_reasons: list[str] = []
    d2_sig: dict[str, SignalingAnswer] = {}
    d2_judgment: InspectSrJudgment = "low_concerns"

    if (
        src.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED
        or src.lifecycle_status == "blocked_unverified"
    ):
        d2_judgment = "serious_concerns"
        d2_sig["2.1_bibliographic_verified"] = "no"
        d2_reasons.append("Source is UNVERIFIED_BLOCKED and lacks Layer A reconciliation.")
    else:
        d2_sig["2.1_bibliographic_verified"] = "yes"

    if src.verification.peer_reviewed is False or src.verification.vor_status == "preprint_only":
        if d2_judgment == "low_concerns":
            d2_judgment = "some_concerns"
        d2_sig["2.2_peer_reviewed_vor"] = "no"
        d2_reasons.append("Source is a non-peer-reviewed preprint (vor_status='preprint_only').")
    elif src.verification.peer_reviewed is True:
        d2_sig["2.2_peer_reviewed_vor"] = "yes"
    else:
        d2_sig["2.2_peer_reviewed_vor"] = "no_information"

    if src.verification.issues:
        if d2_judgment == "low_concerns":
            d2_judgment = "some_concerns"
        d2_sig["2.3_verification_discrepancies"] = "yes"
        d2_reasons.append(
            f"{len(src.verification.issues)} bibliographic verification issue(s): "
            + "; ".join(src.verification.issues[:3])
        )
    else:
        d2_sig["2.3_verification_discrepancies"] = "no"

    authors = src.csl.author or []
    orcid_count = sum(
        1 for a in authors if isinstance(a.model_dump(mode="python").get("orcid"), str)
    )
    ror_count = sum(
        1
        for a in authors
        if a.model_dump(mode="python").get("ror") or a.model_dump(mode="python").get("rors")
    )
    if not authors:
        if d2_judgment == "low_concerns":
            d2_judgment = "some_concerns"
        d2_sig["2.4_authorship_metadata"] = "no"
        d2_reasons.append("No structured authors recorded in CSL metadata.")
    else:
        d2_sig["2.4_authorship_metadata"] = "yes"

    if not d2_reasons:
        d2_reasons.append(
            f"Bibliographic provenance verified (tier={src.evidence_tier.value}, "
            f"authors={len(authors)}, orcid={orcid_count}, ror={ror_count})."
        )

    # D3: Text and figures (tortured phrases + PDF hidden-text/injection warnings)
    d3_reasons: list[str] = []
    d3_sig: dict[str, SignalingAnswer] = {}
    d3_judgment: InspectSrJudgment = "low_concerns"

    tortured_findings = scan_tortured_phrases(combined_text, doc=sid) if combined_text else []
    tortured_phrases = [
        str(f.get("details", {}).get("tortured_phrase") or f.get("message", ""))
        for f in tortured_findings
    ]
    if len(tortured_findings) >= 2:
        d3_judgment = "serious_concerns"
        d3_sig["3.1_tortured_phrases"] = "yes"
        d3_reasons.append(
            f"Detected {len(tortured_findings)} paper-mill tortured phrase(s): "
            + ", ".join(tortured_phrases[:5])
        )
    elif len(tortured_findings) == 1:
        d3_judgment = "some_concerns"
        d3_sig["3.1_tortured_phrases"] = "yes"
        d3_reasons.append(f"Detected 1 tortured phrase: {tortured_phrases[0]}.")
    else:
        d3_sig["3.1_tortured_phrases"] = "no"

    suspicious_pdf_warns = [
        w
        for w in doc_warnings
        if any(
            kw in w.lower()
            for kw in ("hidden", "invisible", "prompt", "injection", "white", "tiny", "overlay")
        )
    ]
    if suspicious_pdf_warns:
        if d3_judgment == "low_concerns":
            d3_judgment = "some_concerns"
        d3_sig["3.2_pdf_hidden_text_artifacts"] = "yes"
        d3_reasons.append(
            f"Ingested PDF carried {len(suspicious_pdf_warns)} hidden/suspicious text warning(s)."
        )
    else:
        d3_sig["3.2_pdf_hidden_text_artifacts"] = "no"

    if not d3_reasons:
        d3_reasons.append(
            f"No tortured phrases or suspicious text artifacts detected (scope={text_scope})."
        )

    # D4: Study results (statistical forensics)
    d4_reasons: list[str] = []
    d4_sig: dict[str, SignalingAnswer] = {}
    forensics_errors: list[dict[str, Any]] = []
    forensics_warnings: list[dict[str, Any]] = []
    forensics_codes: list[str] = []

    if has_body_text:
        forensics_report = audit_text(
            combined_text,
            doc=sid,
            checks=(
                "statcheck",
                "grim",
                "grimmer",
                "debit",
                "bhatia_davis",
                "group_t",
                "anchor",
                "duplicate_stats",
                "carlisle_stouffer",
                "port",
            ),
        )
        all_findings = forensics_report.get("findings", [])
        forensics_errors = [f for f in all_findings if f.get("severity") == SEVERITY_ERROR]
        forensics_warnings = [f for f in all_findings if f.get("severity") == SEVERITY_WARNING]
        forensics_codes = sorted(
            {
                str(f.get("code"))
                for f in (*forensics_errors, *forensics_warnings)
                if f.get("code")
            }
        )
        if forensics_errors:
            d4_judgment: InspectSrJudgment = "serious_concerns"
            d4_sig["4.1_statistical_forensics_anomaly"] = "yes"
            d4_reasons.append(
                f"Detected {len(forensics_errors)} ERROR-level statistical integrity finding(s) "
                f"({', '.join(forensics_codes[:6])})."
            )
        elif forensics_warnings:
            d4_judgment = "some_concerns"
            d4_sig["4.1_statistical_forensics_anomaly"] = "probably_yes"
            d4_reasons.append(
                f"Detected {len(forensics_warnings)} WARNING-level statistical integrity "
                f"finding(s) ({', '.join(forensics_codes[:6])})."
            )
        else:
            d4_judgment = "low_concerns"
            d4_sig["4.1_statistical_forensics_anomaly"] = "no"
            d4_reasons.append(
                f"No automated statistical integrity anomalies detected (scope={text_scope})."
            )
    else:
        d4_judgment = "not_applicable"
        d4_sig["4.1_statistical_forensics_anomaly"] = "no_information"
        d4_reasons.append(
            "Only title metadata available (no abstract, full text, or evidence quotes to inspect)."
        )

    domain_specs = {did: label_en for did, _, label_en, _ in INSPECT_SR_DOMAINS}
    seeded_domains: list[dict[str, Any]] = [
        {
            "domain_id": "D1",
            "domain_name": domain_specs["D1"],
            "category": "trustworthiness",
            "judgment": d1_judgment,
            "rationale": " ".join(d1_reasons),
            "signaling_questions": d1_sig,
        },
        {
            "domain_id": "D2",
            "domain_name": domain_specs["D2"],
            "category": "trustworthiness",
            "judgment": d2_judgment,
            "rationale": " ".join(d2_reasons),
            "signaling_questions": d2_sig,
        },
        {
            "domain_id": "D3",
            "domain_name": domain_specs["D3"],
            "category": "trustworthiness",
            "judgment": d3_judgment,
            "rationale": " ".join(d3_reasons),
            "signaling_questions": d3_sig,
        },
        {
            "domain_id": "D4",
            "domain_name": domain_specs["D4"],
            "category": "trustworthiness",
            "judgment": d4_judgment,
            "rationale": " ".join(d4_reasons),
            "signaling_questions": d4_sig,
        },
    ]

    overall_judgment, advisories = compute_inspect_sr_overall(
        [d["judgment"] for d in seeded_domains]
    )
    eligible = (
        src.evidence_tier in VERIFIED_EVIDENCE_TIERS
        and src.lifecycle_status not in {"blocked_retracted", "blocked_unverified"}
        and src.verification.retraction_status != "retracted"
    )
    payload: dict[str, Any] = {
        "source_id": sid,
        "study_label": src.citekey or sid,
        "tool": "inspect_sr",
        "domains": seeded_domains,
        "assessor_id": "inspect-sr-auto-seed",
        "assessor_kind": "consensus",
        "notes": (
            f"Auto-seeded INSPECT-SR signals from workspace metadata/text (scope={text_scope})."
        ),
    }
    return {
        "source_id": sid,
        "citekey": src.citekey,
        "tool": "inspect_sr",
        "eligible_for_synthesis": eligible,
        "domains": seeded_domains,
        "computed_overall_judgment": overall_judgment,
        "overall_judgment": overall_judgment,
        "advisories": advisories,
        "signals": {
            "evidence_tier": src.evidence_tier.value,
            "lifecycle_status": src.lifecycle_status,
            "retraction_status": src.verification.retraction_status,
            "vor_status": src.verification.vor_status,
            "hijacked_journal_matches": hijacked_summary,
            "orcid_author_count": orcid_count,
            "ror_author_count": ror_count,
            "tortured_phrases_count": len(tortured_findings),
            "tortured_phrases": tortured_phrases,
            "pdf_suspicious_warnings": suspicious_pdf_warns,
            "forensics_error_count": len(forensics_errors),
            "forensics_warning_count": len(forensics_warnings),
            "forensics_codes": forensics_codes,
            "text_scope": text_scope,
            "text_chars": len(combined_text),
        },
        "payload": payload,
    }


def _extract_source_author_and_ror_sets(
    item: SourceRecord | Mapping[str, Any],
) -> tuple[str, set[str], set[str], set[str], set[str]]:
    """Return ``(work_id, author_keys, orcids, rors, alias_ids)`` for a source record or dict."""
    alias_ids: set[str] = set()
    raw_authors: list[Any] = []

    if isinstance(item, SourceRecord):
        work_id = item.source_id
        alias_ids.add(item.source_id)
        if item.identifiers.openalex_id:
            alias_ids.add(item.identifiers.openalex_id)
        if item.identifiers.doi:
            alias_ids.add(item.identifiers.doi.lower())
        if item.csl.DOI:
            alias_ids.add(item.csl.DOI.lower())
        raw_authors = [a.model_dump(mode="python") for a in (item.csl.author or [])]
    elif isinstance(item, Mapping):
        work_id = str(
            item.get("source_id")
            or item.get("openalex_id")
            or item.get("doi")
            or item.get("id")
            or "unknown"
        ).strip()
        alias_ids.add(work_id)
        for k in ("source_id", "openalex_id", "id"):
            v = item.get(k)
            if isinstance(v, str) and v.strip():
                alias_ids.add(v.strip())
        for k in ("doi", "DOI"):
            v = item.get(k)
            if isinstance(v, str) and v.strip():
                alias_ids.add(v.strip().lower())
        ids_blk = item.get("identifiers")
        if isinstance(ids_blk, Mapping):
            if isinstance(ids_blk.get("openalex_id"), str) and ids_blk["openalex_id"].strip():
                alias_ids.add(ids_blk["openalex_id"].strip())
            if isinstance(ids_blk.get("doi"), str) and ids_blk["doi"].strip():
                alias_ids.add(ids_blk["doi"].strip().lower())
        csl_blk = item.get("csl")
        if isinstance(csl_blk, Mapping) and isinstance(csl_blk.get("author"), list):
            raw_authors = list(csl_blk["author"])
        elif isinstance(item.get("authors"), list):
            raw_authors = list(item["authors"])
        elif isinstance(item.get("author"), list):
            raw_authors = list(item["author"])
    else:
        return "unknown", set(), set(), set(), set()

    author_keys: set[str] = set()
    orcids: set[str] = set()
    rors: set[str] = set()

    for auth in raw_authors:
        if hasattr(auth, "model_dump"):
            ad = auth.model_dump(mode="python")
        elif isinstance(auth, Mapping):
            ad = dict(auth)
        else:
            continue

        raw_orcid = ad.get("orcid") or ad.get("ORCID")
        if isinstance(raw_orcid, str) and raw_orcid.strip():
            norm_o = raw_orcid.strip()
            if not norm_o.lower().startswith("http"):
                norm_o = f"https://orcid.org/{norm_o.upper()}"
            orcids.add(norm_o)
            author_keys.add(norm_o)
        else:
            fam = str(ad.get("family") or "").strip().lower()
            giv = str(ad.get("given") or "").strip().lower()
            lit = str(ad.get("literal") or "").strip().lower()
            if fam:
                given_init = giv[:1] if giv else ""
                author_keys.add(f"name:{fam},{given_init}")
            elif lit:
                author_keys.add(f"name:{lit}")

        raw_rors: list[Any] = []
        if isinstance(ad.get("rors"), list):
            raw_rors.extend(ad["rors"])
        if isinstance(ad.get("ror"), str):
            raw_rors.append(ad["ror"])
        for r in raw_rors:
            if isinstance(r, str) and r.strip():
                norm_r = r.strip().lower()
                if not norm_r.startswith("http"):
                    norm_r = f"https://ror.org/{norm_r}"
                rors.add(norm_r)

    return work_id, author_keys, orcids, rors, alias_ids


def analyze_citation_integrity(
    sources: Sequence[SourceRecord | Mapping[str, Any]],
    *,
    reference_graph: Mapping[str, Sequence[str]] | None = None,
    author_concentration_threshold: float = 0.40,
    institution_concentration_threshold: float = 0.50,
    self_citation_threshold: float = 0.40,
    min_sources: int = 3,
) -> dict[str, Any]:
    """Pure-deterministic ADVISORY audit of ORCID/ROR concentration & reciprocal/self-citations.

    Strictly ``advisory_only=True`` (never fail-closed). Inspects a corpus of ``SourceRecord``
    entries (or dicts with CSL authors / ORCID / ROR metadata) and an optional citation
    reference graph to flag:
    - Excessive single-author (ORCID or normalized surname) corpus concentration;
    - Excessive single-institution (ROR) corpus concentration;
    - Elevated within-corpus author/institution self-citation rates;
    - Mutual / reciprocal citation pairs (``A -> B`` and ``B -> A``).
    """
    n_sources = len(sources)
    work_authors: dict[str, set[str]] = {}
    work_rors: dict[str, set[str]] = {}
    alias_to_work: dict[str, str] = {}
    inline_refs: dict[str, list[str]] = {}

    author_doc_counts: Counter[str] = Counter()
    ror_doc_counts: Counter[str] = Counter()
    all_orcids: set[str] = set()
    all_rors: set[str] = set()
    sources_with_orcid = 0
    sources_with_ror = 0

    for idx, src in enumerate(sources):
        wid, a_keys, orcids, rors, aliases = _extract_source_author_and_ror_sets(src)
        if wid == "unknown" or wid in work_authors:
            wid = f"{wid}#{idx}"
        work_authors[wid] = a_keys
        work_rors[wid] = rors
        for al in aliases:
            alias_to_work.setdefault(al, wid)
        alias_to_work[wid] = wid

        if orcids:
            sources_with_orcid += 1
            all_orcids.update(orcids)
        if rors:
            sources_with_ror += 1
            all_rors.update(rors)
        for ak in a_keys:
            author_doc_counts[ak] += 1
        for rk in rors:
            ror_doc_counts[rk] += 1

        if isinstance(src, Mapping):
            refs = (
                src.get("referenced_openalex_ids")
                or src.get("referenced_works")
                or src.get("references")
            )
            if isinstance(refs, Sequence) and not isinstance(refs, (str, bytes)):
                inline_refs[wid] = [str(r).strip() for r in refs if str(r).strip()]

    # Build normalized directed within-corpus citation edges
    edges: set[tuple[str, str]] = set()
    merged_refs: dict[str, list[str]] = {k: list(v) for k, v in inline_refs.items()}
    if reference_graph:
        for src_key, targets in reference_graph.items():
            resolved_src = alias_to_work.get(str(src_key).strip()) or alias_to_work.get(
                str(src_key).strip().lower()
            )
            if resolved_src is None:
                continue
            merged_refs.setdefault(resolved_src, []).extend(
                str(t).strip() for t in targets if str(t).strip()
            )

    for u, targets in merged_refs.items():
        for raw_t in targets:
            v = alias_to_work.get(raw_t) or alias_to_work.get(raw_t.lower())
            if v is not None and v != u:
                edges.add((u, v))

    author_self_cites = 0
    inst_self_cites = 0
    for u, v in edges:
        if work_authors.get(u, set()) & work_authors.get(v, set()):
            author_self_cites += 1
        if work_rors.get(u, set()) & work_rors.get(v, set()):
            inst_self_cites += 1

    reciprocal_pairs: list[list[str]] = sorted(
        [u, v] for u, v in edges if u < v and (v, u) in edges
    )

    within_cites = len(edges)
    author_self_rate = (author_self_cites / within_cites) if within_cites > 0 else None
    inst_self_rate = (inst_self_cites / within_cites) if within_cites > 0 else None

    def _hhi(counts: Counter[str]) -> float:
        tot = sum(counts.values())
        if tot <= 0:
            return 0.0
        return round(sum((c / tot) ** 2 for c in counts.values()), 6)

    top_authors: list[dict[str, Any]] = [
        {
            "author_id": aid,
            "source_count": cnt,
            "corpus_share": round(cnt / n_sources, 6) if n_sources > 0 else 0.0,
        }
        for aid, cnt in sorted(author_doc_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    ]
    top_institutions: list[dict[str, Any]] = [
        {
            "ror": rid,
            "source_count": cnt,
            "corpus_share": round(cnt / n_sources, 6) if n_sources > 0 else 0.0,
        }
        for rid, cnt in sorted(ror_doc_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    ]

    max_author_share = top_authors[0]["corpus_share"] if top_authors else 0.0
    max_ror_share = top_institutions[0]["corpus_share"] if top_institutions else 0.0

    advisories: list[dict[str, Any]] = []
    if n_sources >= min_sources:
        for entry in top_authors:
            if (
                entry["source_count"] >= 2
                and float(entry["corpus_share"]) >= author_concentration_threshold
            ):
                advisories.append(
                    {
                        "code": "AUTHOR_CONCENTRATION_ADVISORY",
                        "severity": "ADVISORY",
                        "author_id": entry["author_id"],
                        "source_count": entry["source_count"],
                        "corpus_share": entry["corpus_share"],
                        "message": (
                            f"Author {entry['author_id']} appears in {entry['source_count']}/"
                            f"{n_sources} sources ({float(entry['corpus_share']) * 100:.1f}% >= "
                            f"{author_concentration_threshold * 100:.0f}% threshold); check for "
                            "research-group dominance or overlapping cohorts."
                        ),
                    }
                )
        for entry in top_institutions:
            if (
                entry["source_count"] >= 2
                and float(entry["corpus_share"]) >= institution_concentration_threshold
            ):
                advisories.append(
                    {
                        "code": "INSTITUTION_ROR_CONCENTRATION_ADVISORY",
                        "severity": "ADVISORY",
                        "ror": entry["ror"],
                        "source_count": entry["source_count"],
                        "corpus_share": entry["corpus_share"],
                        "message": (
                            f"Institution {entry['ror']} appears in {entry['source_count']}/"
                            f"{n_sources} sources ({float(entry['corpus_share']) * 100:.1f}% >= "
                            f"{institution_concentration_threshold * 100:.0f}% threshold); verify "
                            "independent external replication."
                        ),
                    }
                )

    if (
        within_cites >= 2
        and author_self_rate is not None
        and author_self_rate >= self_citation_threshold
    ):
        advisories.append(
            {
                "code": "HIGH_SELF_CITATION_RATE_ADVISORY",
                "severity": "ADVISORY",
                "within_corpus_citations": within_cites,
                "author_self_citations": author_self_cites,
                "author_self_citation_rate": round(author_self_rate, 6),
                "message": (
                    f"Elevated within-corpus author self-citation rate: {author_self_cites}/"
                    f"{within_cites} ({author_self_rate * 100:.1f}% >= "
                    f"{self_citation_threshold * 100:.0f}%)."
                ),
            }
        )

    if reciprocal_pairs:
        advisories.append(
            {
                "code": "RECIPROCAL_CITATION_ADVISORY",
                "severity": "ADVISORY",
                "pair_count": len(reciprocal_pairs),
                "pairs": reciprocal_pairs,
                "message": (
                    f"Detected {len(reciprocal_pairs)} reciprocal citation pair(s) (A <-> B) "
                    "within the corpus; verify independence and publication chronology."
                ),
            }
        )

    return {
        "advisory_only": True,
        "total_sources": n_sources,
        "sources_with_orcid": sources_with_orcid,
        "sources_with_ror": sources_with_ror,
        "orcid_coverage": round(sources_with_orcid / n_sources, 6) if n_sources > 0 else 0.0,
        "ror_coverage": round(sources_with_ror / n_sources, 6) if n_sources > 0 else 0.0,
        "unique_orcids": len(all_orcids),
        "unique_rors": len(all_rors),
        "author_concentration": {
            "threshold": author_concentration_threshold,
            "max_share": max_author_share,
            "hhi": _hhi(author_doc_counts),
            "top_authors": top_authors,
        },
        "institution_concentration": {
            "threshold": institution_concentration_threshold,
            "max_share": max_ror_share,
            "hhi": _hhi(ror_doc_counts),
            "top_institutions": top_institutions,
        },
        "self_citation": {
            "within_corpus_citations": within_cites,
            "author_self_citations": author_self_cites,
            "author_self_citation_rate": (
                round(author_self_rate, 6) if author_self_rate is not None else None
            ),
            "institution_self_citations": inst_self_cites,
            "institution_self_citation_rate": (
                round(inst_self_rate, 6) if inst_self_rate is not None else None
            ),
        },
        "reciprocal_citations": reciprocal_pairs,
        "advisories": advisories,
    }


# ---------------------------------------------------------------------------
# Fail-Closed Workspace Ledger Storage & Summary
# ---------------------------------------------------------------------------


def record_appraisal(
    ws: Workspace,
    payload: Mapping[str, Any] | StudyAppraisalRecord,
    *,
    tool: AppraisalTool | None = None,
) -> dict[str, Any]:
    """Verify source eligibility (fail-closed), persist to ``sources/appraisal.jsonl``, log PROV.

    Fails closed with :class:`AppraisalBlockedError` (exit code 4) if:
    - ``source_id`` is missing from ``sources/catalog.json``;
    - source is ``RETRACTED_BLOCKED`` / ``blocked_retracted`` / ``retracted`` (unless
      ``verification.allow_retracted_as_subject=True`` for meta-research);
    - source is ``UNVERIFIED_BLOCKED`` / ``blocked_unverified`` or not in verified evidence tiers.
    """
    effective_payload: Mapping[str, Any] | StudyAppraisalRecord = payload
    if tool is not None:
        norm_arg_tool = str(tool).strip().lower().replace("-", "_")
        if norm_arg_tool == "inspectsr":
            norm_arg_tool = "inspect_sr"
        if isinstance(payload, StudyAppraisalRecord):
            if payload.tool != norm_arg_tool:
                raise AppraisalError(
                    f"Appraisal record tool '{payload.tool}' does not match requested "
                    f"tool='{norm_arg_tool}'.",
                    code="APPRAISAL_TOOL_MISMATCH",
                )
        elif isinstance(payload, Mapping):
            copied = dict(payload)
            existing_raw = copied.get("tool")
            if existing_raw is not None and str(existing_raw).strip():
                existing_norm = str(existing_raw).strip().lower().replace("-", "_")
                if existing_norm == "inspectsr":
                    existing_norm = "inspect_sr"
                if existing_norm != norm_arg_tool:
                    raise AppraisalError(
                        f"Payload tool {existing_raw!r} conflicts with explicit "
                        f"tool={tool!r}.",
                        code="APPRAISAL_TOOL_MISMATCH",
                    )
            copied["tool"] = norm_arg_tool
            effective_payload = copied

    raw_source_id = (
        effective_payload.source_id
        if isinstance(effective_payload, StudyAppraisalRecord)
        else (
            effective_payload.get("source_id")
            if isinstance(effective_payload, Mapping)
            else None
        )
    )
    if not isinstance(raw_source_id, str) or not raw_source_id.strip():
        raise AppraisalError(
            "Appraisal payload requires a valid 'source_id' linked to sources/catalog.json.",
            code="MISSING_SOURCE_ID",
        )
    source_id = raw_source_id.strip()

    catalog = ws.load_catalog()
    src = catalog.get_by_id(source_id)
    if src is None:
        raise AppraisalBlockedError(
            f"Source '{source_id}' does not exist in sources/catalog.json; "
            "critical appraisal must link strictly to a verified catalog source.",
            code="APPRAISAL_SOURCE_NOT_FOUND",
            source_id=source_id,
            remediation="Verify and save the source first via 'ri verify source' or 'ri discover'.",
        )

    retracted_meta_advisory: list[str] = []
    is_retracted = (
        src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        or src.lifecycle_status == "blocked_retracted"
        or src.verification.retraction_status == "retracted"
    )
    if is_retracted:
        if not src.verification.allow_retracted_as_subject:
            raise AppraisalBlockedError(
                f"Source '{source_id}' is RETRACTED_BLOCKED and cannot be appraised for evidence "
                "synthesis.",
                code="APPRAISAL_SOURCE_RETRACTED_BLOCKED",
                source_id=source_id,
                remediation=(
                    "Exclude retracted studies from synthesis and document the retraction in the "
                    "PRISMA flow record."
                ),
            )
        retracted_meta_advisory.append(
            f"Source '{source_id}' is retracted and appraised solely under "
            "allow_retracted_as_subject=True meta-research approval."
        )
    elif (
        src.evidence_tier == EvidenceTier.UNVERIFIED_BLOCKED
        or src.lifecycle_status == "blocked_unverified"
        or src.evidence_tier not in VERIFIED_EVIDENCE_TIERS
    ):
        raise AppraisalBlockedError(
            f"Source '{source_id}' has unverified tier '{src.evidence_tier.value}' "
            f"(lifecycle='{src.lifecycle_status}'); verify the source before appraisal.",
            code="APPRAISAL_SOURCE_UNVERIFIED_BLOCKED",
            source_id=source_id,
            remediation=(
                "Run 'ri verify catalog' or 'ri verify source --save' to verify this source."
            ),
        )

    default_label = src.citekey or source_id
    record, advisories = build_study_appraisal(
        effective_payload, default_study_label=default_label
    )
    advisories = [*retracted_meta_advisory, *advisories]

    prov_id = generate_prov_id()
    persisted = record.model_copy(update={"provenance_event_id": prov_id})
    serialized = json.dumps(
        persisted.model_dump(mode="json", by_alias=True),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    output_sha = sha256_bytes(serialized.encode("utf-8"))

    ledger = appraisal_ledger_path(ws)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with workspace_file_lock(ledger):
        with ledger.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    prov_event = record_event(
        ws,
        prov_id=prov_id,
        activity_type="appraisal_audit",
        tool_name="ri appraisal record",
        agent_kind="human" if persisted.assessor_kind == "human" else "deterministic_tool",
        agent_id=persisted.assessor_id,
        llm_involved=(persisted.assessor_kind == "llm_assisted"),
        disclosure_category=(
            "critical_review_simulation" if persisted.assessor_kind == "llm_assisted" else "none"
        ),
        human_verified=(persisted.assessor_kind in {"human", "consensus"}),
        used_entity_ids=[persisted.source_id],
        generated_entity_ids=[persisted.appraisal_id],
        was_derived_from=[persisted.source_id],
        output_sha256=output_sha,
        summary_note=(
            f"Recorded {persisted.tool} appraisal {persisted.appraisal_id} for "
            f"{persisted.source_id} (overall={persisted.overall_judgment})."
        ),
    )

    return {
        "appraisal": persisted.model_dump(mode="json"),
        "ledger_path": str(ledger),
        "provenance_event_id": prov_event.prov_id,
        "advisories": advisories,
    }


def load_appraisals(
    ws: Workspace,
    *,
    tool: AppraisalTool | None = None,
    latest_only: bool = True,
) -> list[StudyAppraisalRecord]:
    """Load validated :class:`StudyAppraisalRecord` entries from ``sources/appraisal.jsonl``."""
    ledger = appraisal_ledger_path(ws)
    if not ledger.is_file():
        return []
    with workspace_file_lock(ledger):
        raw_rows = read_jsonl(ledger)

    records: list[StudyAppraisalRecord] = [
        StudyAppraisalRecord.model_validate(row) for row in raw_rows
    ]
    if tool is not None:
        records = [r for r in records if r.tool == tool]

    if not latest_only:
        return records

    # Deduplicate keeping the latest ledger entry per (source_id, tool, outcome)
    latest_map: dict[tuple[str, str, str], StudyAppraisalRecord] = {}
    order_keys: list[tuple[str, str, str]] = []
    for rec in records:
        key = (rec.source_id, rec.tool, (rec.outcome or "").strip().lower())
        if key not in latest_map:
            order_keys.append(key)
        latest_map[key] = rec
    return [latest_map[k] for k in order_keys]


def summarize_appraisals(
    records: Sequence[StudyAppraisalRecord],
    *,
    tool: AppraisalTool | None = None,
) -> AppraisalSummary:
    """Aggregate judgment distributions across a collection of appraisal records."""
    filtered = [r for r in records if tool is None or r.tool == tool]
    total = len(filtered)
    source_ids = list(dict.fromkeys(r.source_id for r in filtered))

    tool_counts: dict[str, int] = {
        str(k): v for k, v in sorted(Counter(r.tool for r in filtered).items())
    }
    overall_counter = Counter(r.overall_judgment for r in filtered)
    overall_counts: dict[str, int] = {
        str(k): v for k, v in sorted(overall_counter.items())
    }
    overall_percentages: dict[str, float] = (
        {k: round(100.0 * v / total, 2) for k, v in overall_counts.items()} if total > 0 else {}
    )

    domain_counters: dict[str, Counter[str]] = {}
    app_counters: dict[str, Counter[str]] = {}
    for rec in filtered:
        for d in rec.domains:
            domain_counters.setdefault(d.domain_id, Counter())[d.judgment] += 1
        for a in rec.applicability_domains:
            app_counters.setdefault(a.domain_id, Counter())[a.judgment] += 1

    high_count = sum(1 for r in filtered if r.overall_judgment in _HIGH_RISK_JUDGMENTS)
    high_share = round(high_count / total, 6) if total > 0 else 0.0

    inferred_tool: AppraisalTool | None = tool
    if inferred_tool is None and len(tool_counts) == 1:
        inferred_tool = cast(AppraisalTool, next(iter(tool_counts)))

    return AppraisalSummary(
        tool=inferred_tool,
        total_records=total,
        unique_sources=len(source_ids),
        source_ids=source_ids,
        tool_counts=tool_counts,
        overall_counts=overall_counts,
        overall_percentages=overall_percentages,
        domain_counts={
            did: dict(sorted(cnt.items())) for did, cnt in sorted(domain_counters.items())
        },
        applicability_counts={
            aid: dict(sorted(cnt.items())) for aid, cnt in sorted(app_counters.items())
        },
        high_risk_share=high_share,
    )


# ---------------------------------------------------------------------------
# GRADE Evidence Certainty Engine & Auto-Seeding
# ---------------------------------------------------------------------------


def _require_grade_int(value: Any, name: str, allowed: tuple[int, ...]) -> GradeAdjustment:
    if isinstance(value, bool) or not isinstance(value, int) or value not in allowed:
        raise AppraisalError(
            f"GRADE adjustment for '{name}' must be one of {list(allowed)} (not bool); "
            f"got {value!r}.",
            code="INVALID_GRADE_ADJUSTMENT",
        )
    return cast(GradeAdjustment, value)


def _extract_override(
    mapping: Mapping[str, Any] | None,
    domain: str,
    allowed: tuple[int, ...],
) -> tuple[GradeAdjustment | None, str | None]:
    if not mapping or domain not in mapping or mapping[domain] is None:
        return None, None
    raw = mapping[domain]
    if isinstance(raw, Mapping):
        adj = _require_grade_int(raw.get("adjustment", 0), domain, allowed)
        rat = raw.get("rationale")
        return adj, (str(rat).strip() if rat is not None else None)
    return _require_grade_int(raw, domain, allowed), None


def _coerce_appraisal_records(
    records: Sequence[StudyAppraisalRecord | Mapping[str, Any]] | None,
    source_ids: Sequence[str] | None,
) -> list[StudyAppraisalRecord]:
    if not records:
        return []
    out: list[StudyAppraisalRecord] = []
    for item in records:
        if isinstance(item, StudyAppraisalRecord):
            out.append(item)
        else:
            rec, _ = build_study_appraisal(item)
            out.append(rec)
    if source_ids:
        wanted = set(source_ids)
        out = [r for r in out if r.source_id in wanted]
    return out


def _seed_risk_of_bias(
    appraisals: list[StudyAppraisalRecord],
    meta_result: Mapping[str, Any] | None,
    *,
    baseline_confounding_downgrade: Literal[0, -1, -2],
    study_design: GradeStudyDesign,
) -> tuple[GradeAdjustment, bool, str | None, dict[str, Any]]:
    metrics: dict[str, Any] = {}
    adj: int = 0
    auto_seeded = False
    reasons: list[str] = []

    if appraisals:
        auto_seeded = True
        # Map RE study weights if meta_result studies match source_id or study_label
        weight_by_id: dict[str, float] = {}
        if meta_result and isinstance(meta_result.get("studies"), list):
            for st in meta_result["studies"]:
                if isinstance(st, Mapping):
                    w = st.get("weight_re")
                    if isinstance(w, (int, float)) and not isinstance(w, bool) and w > 0:
                        for key_field in ("source_id", "study_id", "label"):
                            kv = st.get(key_field)
                            if isinstance(kv, str) and kv.strip():
                                weight_by_id[kv.strip()] = float(w)

        weights: list[float] = []
        for rec in appraisals:
            w = weight_by_id.get(rec.source_id) or (
                weight_by_id.get(rec.study_label) if rec.study_label else None
            )
            weights.append(w if w is not None and w > 0.0 else 1.0)
        total_w = sum(weights) or float(len(appraisals))

        high_w = sum(
            w
            for rec, w in zip(appraisals, weights, strict=True)
            if rec.overall_judgment in _HIGH_RISK_JUDGMENTS
        )
        crit_w = sum(
            w
            for rec, w in zip(appraisals, weights, strict=True)
            if rec.overall_judgment == "critical"
        )
        mod_w = sum(
            w
            for rec, w in zip(appraisals, weights, strict=True)
            if rec.overall_judgment in _MODERATE_RISK_JUDGMENTS
        )
        high_share = high_w / total_w
        crit_share = crit_w / total_w
        mod_share = mod_w / total_w

        metrics.update(
            {
                "appraised_studies": len(appraisals),
                "high_or_serious_share": round(high_share, 4),
                "critical_share": round(crit_share, 4),
                "moderate_or_concerns_share": round(mod_share, 4),
                "weighted_by_meta": bool(weight_by_id),
            }
        )

        if high_share >= 0.50 or crit_share >= 0.25:
            adj = -2
            reasons.append(
                f"High/serious risk of bias share is {high_share * 100:.1f}% "
                f"(critical={crit_share * 100:.1f}%, n={len(appraisals)})."
            )
        elif (
            high_share >= 0.25
            or (high_share > 0.0 and (high_share + mod_share) >= 0.50)
            or mod_share >= 0.75
        ):
            adj = -1
            reasons.append(
                f"Notable risk-of-bias burden (high/serious={high_share * 100:.1f}%, "
                f"concerns/moderate={mod_share * 100:.1f}%, n={len(appraisals)})."
            )
        else:
            adj = 0
            reasons.append(
                f"Predominantly low risk of bias (high/serious={high_share * 100:.1f}%, "
                f"n={len(appraisals)})."
            )

    if study_design == "robins_i_v2" and baseline_confounding_downgrade < 0:
        auto_seeded = True
        metrics["robins_baseline_confounding_downgrade"] = int(baseline_confounding_downgrade)
        if baseline_confounding_downgrade < adj:
            adj = int(baseline_confounding_downgrade)
        reasons.append(
            "ROBINS-I v2 baseline residual confounding adjustment "
            f"({baseline_confounding_downgrade})."
        )

    clamped = cast(GradeAdjustment, max(-2, min(0, adj)))
    return clamped, auto_seeded, (" ".join(reasons) if reasons else None), metrics


def _seed_inconsistency(
    meta_result: Mapping[str, Any] | None,
) -> tuple[GradeAdjustment, bool, str | None, dict[str, Any]]:
    if not meta_result:
        return 0, False, None, {}
    het = meta_result.get("heterogeneity")
    if not isinstance(het, Mapping):
        return 0, False, None, {}

    raw_i2_pct = het.get("i2_percent")
    if raw_i2_pct is None and het.get("i2") is not None:
        raw_i2_pct = float(het["i2"]) * 100.0
    if raw_i2_pct is None:
        return 0, False, None, {}

    i2_pct = float(raw_i2_pct)
    tau2_raw = het.get("tau2")
    tau2 = float(tau2_raw) if tau2_raw is not None else (1.0 if i2_pct > 0.0 else 0.0)
    p_q = float(het["p_q"]) if het.get("p_q") is not None else None
    pi = meta_result.get("prediction_interval")
    re_blk = meta_result.get("random_effects")

    pi_crosses_null = False
    pi_width: float | None = None
    re_ci_crosses_null = True
    re_ci_width: float | None = None

    if isinstance(re_blk, Mapping):
        lo_re = re_blk.get("ci_low")
        hi_re = re_blk.get("ci_high")
        if lo_re is not None and hi_re is not None:
            re_lo_f, re_hi_f = float(lo_re), float(hi_re)
            re_ci_width = max(0.0, re_hi_f - re_lo_f)
            re_ci_crosses_null = re_lo_f <= 0.0 <= re_hi_f

    if (
        isinstance(pi, Mapping)
        and pi.get("available")
        and pi.get("low") is not None
        and pi.get("high") is not None
    ):
        pi_lo, pi_hi = float(pi["low"]), float(pi["high"])
        pi_width = max(0.0, pi_hi - pi_lo)
        pi_crosses_null = pi_lo < 0.0 < pi_hi

    # Only treat a wide prediction interval as inconsistency when genuine between-study
    # variance exists (tau^2 > 0 and I^2 >= 25%), avoiding small-k t(df=1) artifacts at tau^2 = 0.
    wide_pi = bool(
        tau2 > 1e-12
        and i2_pct >= 25.0
        and pi_crosses_null
        and not re_ci_crosses_null
        and pi_width is not None
        and re_ci_width is not None
        and re_ci_width > 0.0
        and pi_width > 2.0 * re_ci_width
    )

    metrics: dict[str, Any] = {
        "i2_percent": round(i2_pct, 2),
        "tau2": round(tau2, 6),
        "p_q": round(p_q, 6) if p_q is not None else None,
        "prediction_interval_crosses_null": pi_crosses_null,
        "wide_prediction_interval": wide_pi,
    }

    if i2_pct >= 75.0:
        return (
            -2,
            True,
            f"Very serious heterogeneity detected (I² = {i2_pct:.1f}% >= 75%).",
            metrics,
        )
    if i2_pct >= 50.0:
        detail = " and 95% prediction interval crosses null" if pi_crosses_null else ""
        return (
            -1,
            True,
            f"Substantial heterogeneity detected (I² = {i2_pct:.1f}% >= 50%{detail}).",
            metrics,
        )
    if wide_pi:
        return (
            -1,
            True,
            f"Wide 95% prediction interval crosses null despite I² = {i2_pct:.1f}%.",
            metrics,
        )
    return 0, True, f"Low-to-moderate heterogeneity (I² = {i2_pct:.1f}%).", metrics


def _seed_imprecision(
    meta_result: Mapping[str, Any] | None,
    *,
    n_participants: int | None,
    ois: int | None,
    mid: float | None,
) -> tuple[GradeAdjustment, bool, str | None, dict[str, Any]]:
    if not meta_result and (ois is None or n_participants is None):
        return 0, False, None, {}

    metrics: dict[str, Any] = {}
    re_blk = meta_result.get("random_effects") if isinstance(meta_result, Mapping) else None
    crosses_null = False
    crosses_both_mids = False

    if (
        isinstance(re_blk, Mapping)
        and re_blk.get("ci_low") is not None
        and re_blk.get("ci_high") is not None
    ):
        lo_f = float(re_blk["ci_low"])
        hi_f = float(re_blk["ci_high"])
        crosses_null = lo_f <= 0.0 <= hi_f
        metrics["re_ci_low"] = round(lo_f, 4)
        metrics["re_ci_high"] = round(hi_f, 4)
        metrics["ci_crosses_null"] = crosses_null
        if mid is not None and mid > 0.0:
            crosses_both_mids = lo_f <= -mid and hi_f >= mid
            metrics["mid"] = float(mid)
            metrics["ci_crosses_both_mids"] = crosses_both_mids

    ois_unmet = False
    if ois is not None and n_participants is not None:
        ois_unmet = n_participants < ois
        metrics["n_participants"] = int(n_participants)
        metrics["ois"] = int(ois)
        metrics["ois_unmet"] = ois_unmet

    if crosses_both_mids or (crosses_null and ois_unmet):
        return (
            -2,
            True,
            "Very serious imprecision: pooled 95% CI spans appreciable harm and benefit or "
            "crosses null with OIS unmet.",
            metrics,
        )
    if crosses_null:
        return (
            -1,
            True,
            "Serious imprecision: pooled 95% CI includes the null value (0).",
            metrics,
        )
    if ois_unmet:
        return (
            -1,
            True,
            f"Serious imprecision: total sample size ({n_participants}) is below OIS ({ois}).",
            metrics,
        )
    return 0, True, "Pooled 95% CI excludes null and meets precision criteria.", metrics


def _seed_publication_bias(
    meta_result: Mapping[str, Any] | None,
) -> tuple[GradeAdjustment, bool, str | None, dict[str, Any], list[str]]:
    if not meta_result:
        return 0, False, None, {}, []
    pb = meta_result.get("publication_bias")
    if not isinstance(pb, Mapping):
        return 0, False, None, {}, []

    egger = pb.get("egger")
    if not isinstance(egger, Mapping) or not egger.get("available"):
        return 0, False, None, {}, []

    k_val = int(meta_result.get("k") or len(meta_result.get("studies") or []))
    egger_p = float(egger["p"])
    egger_b0 = float(egger["intercept"]) if egger.get("intercept") is not None else None
    metrics: dict[str, Any] = {
        "k": k_val,
        "egger_p": round(egger_p, 6),
        "egger_intercept": round(egger_b0, 4) if egger_b0 is not None else None,
    }
    warnings: list[str] = []

    if k_val >= 10 and egger_p < 0.10:
        return (
            -1,
            True,
            f"Small-study asymmetry suspected: Egger's regression p = {egger_p:.4f} < 0.10 "
            f"(k = {k_val} >= 10).",
            metrics,
            warnings,
        )
    if k_val < 10 and egger_p < 0.10:
        warnings.append(
            f"Egger's test p = {egger_p:.4f} < 0.10 with k = {k_val} < 10 (underpowered); "
            "not auto-downgraded per Cochrane Handbook §13.3.5.4."
        )
    return (
        0,
        True,
        f"No strong Egger asymmetry signal (p = {egger_p:.4f}, k = {k_val}).",
        metrics,
        warnings,
    )


def _format_effect_from_meta(
    meta_result: Mapping[str, Any], *, locale: Locale = "en"
) -> str | None:
    re_blk = meta_result.get("random_effects")
    if not isinstance(re_blk, Mapping):
        return None
    bt = re_blk.get("back_transformed")
    bt_label = meta_result.get("back_transform_label")
    measure = str(meta_result.get("measure", "generic"))
    ci_lbl = "%95 GA" if locale == "tr" else "95% CI"

    def _f(v: float) -> str:
        s = f"{v:.2f}"
        return s.replace(".", ",") if locale == "tr" else s

    if (
        isinstance(bt, Mapping)
        and bt.get("estimate") is not None
        and bt.get("ci_low") is not None
        and bt.get("ci_high") is not None
    ):
        lbl = str(bt_label or measure)
        return (
            f"{lbl} {_f(float(bt['estimate']))} "
            f"({ci_lbl}: {_f(float(bt['ci_low']))}–{_f(float(bt['ci_high']))})"
        )

    if (
        re_blk.get("estimate") is not None
        and re_blk.get("ci_low") is not None
        and re_blk.get("ci_high") is not None
    ):
        lbl_map = {
            "smd": "SMD",
            "md": "MD",
            "rd": "RD",
            "log_or": "log OR",
            "log_rr": "log RR",
            "fisher_z": "z",
            "generic": "ES",
        }
        lbl = lbl_map.get(measure, measure)
        return (
            f"{lbl} {_f(float(re_blk['estimate']))} "
            f"({ci_lbl}: {_f(float(re_blk['ci_low']))}–{_f(float(re_blk['ci_high']))})"
        )
    return None


def _infer_participants_from_meta(meta_result: Mapping[str, Any] | None) -> int | None:
    if not meta_result or not isinstance(meta_result.get("studies"), list):
        return None
    total = 0
    found = False
    for st in meta_result["studies"]:
        if not isinstance(st, Mapping):
            continue
        n_val = st.get("n")
        if isinstance(n_val, int) and not isinstance(n_val, bool) and n_val > 0:
            total += n_val
            found = True
            continue
        n1 = st.get("n1") if st.get("n1") is not None else st.get("total1")
        n2 = st.get("n2") if st.get("n2") is not None else st.get("total2")
        if (
            isinstance(n1, int)
            and isinstance(n2, int)
            and not isinstance(n1, bool)
            and not isinstance(n2, bool)
        ):
            total += n1 + n2
            found = True
    return total if found else None


def _infer_baseline_risk_from_meta(meta_result: Mapping[str, Any] | None) -> float | None:
    """Infer pooled control-arm baseline event rate ``p0`` from binary meta-analysis studies."""
    if not meta_result or not isinstance(meta_result.get("studies"), list):
        return None
    ctrl_events = 0.0
    ctrl_total = 0.0
    for st in meta_result["studies"]:
        if not isinstance(st, Mapping):
            continue
        ev = (
            st.get("event2")
            if st.get("event2") is not None
            else (st.get("c") if st.get("c") is not None else st.get("events_ctrl"))
        )
        tot = (
            st.get("total2")
            if st.get("total2") is not None
            else (st.get("n2") if st.get("n2") is not None else st.get("n_ctrl"))
        )
        if (
            isinstance(ev, (int, float))
            and isinstance(tot, (int, float))
            and not isinstance(ev, bool)
            and not isinstance(tot, bool)
            and tot > 0
            and 0 <= ev <= tot
        ):
            ctrl_events += float(ev)
            ctrl_total += float(tot)
    if ctrl_total <= 0.0:
        return None
    p0 = ctrl_events / ctrl_total
    return p0 if 0.0 < p0 < 1.0 else None


def compute_grade_ois(
    *,
    meta_result: Mapping[str, Any] | None = None,
    alpha: float = 0.05,
    power: float = 0.80,
    effect_size: float | None = None,
    mid: float | None = None,
    baseline_risk: float | None = None,
    rrr: float | None = None,
    i2_percent: float | None = None,
) -> dict[str, Any]:
    """Compute GRADE Optimal Information Size (OIS) deterministically (Guyatt et al. 2011).

    Supports:
    - **Binary outcomes (two-arm Fleiss/Guyatt OIS):** when ``baseline_risk`` is supplied or
      inferred from binary study arm counts in ``meta_result``, using ``rrr`` (default ``0.25``
      per GRADE Handbook).
    - **Continuous outcomes (two-arm SMD / Cohen's d OIS):** ``2 * ceil(2*(z_a + z_b)^2 / d^2)``
      using ``effect_size`` -> ``mid`` -> pooled ``meta_result`` SMD (if ``|d| >= 0.10``) ->
      default medium-small ``0.30`` fallback.
    - **Correlation (Fisher's z):** when ``meta_result["measure"] == "fisher_z"``.
    - Also reports optional heterogeneity-adjusted Required Information Size (``ris``) using
      ``I^2`` when ``0 < I^2 < 95%``.
    """
    if isinstance(alpha, bool) or not math.isfinite(alpha) or not (0.0 < alpha < 0.5):
        raise AppraisalError(
            "OIS alpha must be a finite number strictly inside (0, 0.5).",
            code="INVALID_OIS_PARAMETERS",
        )
    if isinstance(power, bool) or not math.isfinite(power) or not (0.5 < power < 1.0):
        raise AppraisalError(
            "OIS power must be a finite number strictly inside (0.5, 1.0).",
            code="INVALID_OIS_PARAMETERS",
        )
    if effect_size is not None and (
        isinstance(effect_size, bool)
        or not math.isfinite(float(effect_size))
        or abs(float(effect_size)) <= 0.0
    ):
        raise AppraisalError(
            "OIS effect_size must be a finite non-zero number.",
            code="INVALID_OIS_PARAMETERS",
        )
    if mid is not None and (
        isinstance(mid, bool)
        or not math.isfinite(float(mid))
        or float(mid) <= 0.0
    ):
        raise AppraisalError(
            "OIS mid must be a finite positive number.",
            code="INVALID_OIS_PARAMETERS",
        )
    if baseline_risk is not None and (
        isinstance(baseline_risk, bool)
        or not math.isfinite(float(baseline_risk))
        or not (0.0 < float(baseline_risk) < 1.0)
    ):
        raise AppraisalError(
            "OIS baseline_risk must be a finite probability in (0, 1).",
            code="INVALID_OIS_PARAMETERS",
        )
    if rrr is not None and (
        isinstance(rrr, bool)
        or not math.isfinite(float(rrr))
        or not (0.0 < float(rrr) < 1.0)
    ):
        raise AppraisalError(
            "OIS rrr (relative risk reduction) must be a finite number in (0, 1).",
            code="INVALID_OIS_PARAMETERS",
        )

    z_alpha = float(_STD_NORM.inv_cdf(1.0 - alpha / 2.0))
    z_beta = float(_STD_NORM.inv_cdf(power))

    measure = str(meta_result.get("measure") or "generic").lower() if meta_result else "generic"
    resolved_p0 = (
        float(baseline_risk)
        if baseline_risk is not None
        else _infer_baseline_risk_from_meta(meta_result)
    )

    ois_total: int
    method: str
    assumed_effect: float
    details: dict[str, Any] = {
        "alpha": float(alpha),
        "power": float(power),
        "measure": measure,
    }

    if resolved_p0 is not None and effect_size is None:
        eff_rrr = float(rrr) if rrr is not None else 0.25
        p1 = max(1e-6, min(1.0 - 1e-6, resolved_p0 * (1.0 - eff_rrr)))
        p_bar = 0.5 * (resolved_p0 + p1)
        diff = abs(resolved_p0 - p1)
        num = (
            z_alpha * math.sqrt(2.0 * p_bar * (1.0 - p_bar))
            + z_beta * math.sqrt(resolved_p0 * (1.0 - resolved_p0) + p1 * (1.0 - p1))
        ) ** 2
        n_per_arm = max(1, math.ceil(num / (diff * diff)))
        ois_total = 2 * n_per_arm
        method = "binary_two_proportion"
        assumed_effect = eff_rrr
        details.update(
            {
                "baseline_risk": round(resolved_p0, 6),
                "intervention_risk": round(p1, 6),
                "rrr": round(eff_rrr, 6),
                "n_per_arm": n_per_arm,
            }
        )
    elif measure == "fisher_z" and (effect_size is not None or mid is not None or meta_result):
        re_est = (
            meta_result.get("random_effects", {}).get("estimate")
            if isinstance(meta_result, Mapping)
            and isinstance(meta_result.get("random_effects"), Mapping)
            else None
        )
        raw_z = (
            abs(float(effect_size))
            if effect_size is not None
            else (
                abs(float(mid))
                if mid is not None
                else (
                    abs(float(re_est))
                    if isinstance(re_est, (int, float))
                    and not isinstance(re_est, bool)
                    and abs(float(re_est)) >= 0.05
                    else 0.30
                )
            )
        )
        ois_total = max(4, math.ceil(((z_alpha + z_beta) / raw_z) ** 2) + 3)
        method = "correlation_fisher_z"
        assumed_effect = raw_z
    else:
        re_est = (
            meta_result.get("random_effects", {}).get("estimate")
            if isinstance(meta_result, Mapping)
            and isinstance(meta_result.get("random_effects"), Mapping)
            else None
        )
        if effect_size is not None:
            delta = abs(float(effect_size))
            effect_source = "explicit_effect_size"
        elif mid is not None:
            delta = abs(float(mid))
            effect_source = "mid"
        elif (
            measure in ("smd", "generic")
            and isinstance(re_est, (int, float))
            and not isinstance(re_est, bool)
            and math.isfinite(float(re_est))
            and abs(float(re_est)) >= 0.10
        ):
            delta = abs(float(re_est))
            effect_source = "meta_random_effects_estimate"
        else:
            delta = 0.30
            effect_source = "default_grade_small_moderate_smd"

        n_per_arm = max(1, math.ceil(2.0 * ((z_alpha + z_beta) ** 2) / (delta * delta)))
        ois_total = 2 * n_per_arm
        method = "continuous_smd_two_arm"
        assumed_effect = delta
        details.update({"effect_source": effect_source, "n_per_arm": n_per_arm})

    resolved_i2: float | None = i2_percent
    if resolved_i2 is None and isinstance(meta_result, Mapping):
        het = meta_result.get("heterogeneity")
        if isinstance(het, Mapping):
            raw_i2 = het.get("i2_percent")
            if raw_i2 is None and het.get("i2") is not None:
                raw_i2 = float(het["i2"]) * 100.0
            if isinstance(raw_i2, (int, float)) and not isinstance(raw_i2, bool):
                resolved_i2 = float(raw_i2)

    ris_adjusted: int | None = None
    if resolved_i2 is not None and math.isfinite(resolved_i2) and 0.0 <= resolved_i2 < 95.0:
        frac = resolved_i2 / 100.0
        ris_adjusted = math.ceil(ois_total / (1.0 - frac)) if frac > 0.0 else ois_total

    details.update(
        {
            "ois": ois_total,
            "method": method,
            "assumed_effect": round(assumed_effect, 6),
            "i2_percent": round(resolved_i2, 2) if resolved_i2 is not None else None,
            "heterogeneity_adjusted_ris": ris_adjusted,
        }
    )
    return details


def evaluate_grade_certainty(
    *,
    outcome_name: str,
    outcome_id: str | None = None,
    study_design: str = "rct",
    downgrades: Mapping[str, Any] | None = None,
    upgrades: Mapping[str, Any] | None = None,
    meta_result: Mapping[str, Any] | None = None,
    appraisal_records: Sequence[StudyAppraisalRecord | Mapping[str, Any]] | None = None,
    source_ids: Sequence[str] | None = None,
    n_studies: int | None = None,
    n_participants: int | None = None,
    effect_summary: str | None = None,
    ois: int | None = None,
    mid: float | None = None,
    auto_ois: bool = False,
    ois_alpha: float = 0.05,
    ois_power: float = 0.80,
    ois_effect_size: float | None = None,
    ois_baseline_risk: float | None = None,
    ois_rrr: float | None = None,
    baseline_confounding_downgrade: int = 0,
    allow_upgrade_with_downgrades: bool = False,
    locale: Locale = "en",
) -> GradeOutcomeCertainty:
    """Evaluate outcome-level GRADE Evidence Certainty with optional workspace/meta auto-seeding.

    - Starting score: ``rct`` -> 4 (``high``), ``observational`` -> 2 (``low``),
      ``robins_i_v2`` (alias ``nrsi_robins_i``) -> 4 (``high``) with optional
      ``baseline_confounding_downgrade`` in ``{0, -1, -2}``.
    - 5 downgrade domains (``0 | -1 | -2``), 3 upgrade domains (``0 | +1 | +2``).
    - Upgrades are suppressed whenever ``total_downgrade < 0`` unless
      ``allow_upgrade_with_downgrades=True``.
    - When ``auto_ois=True`` and explicit ``ois`` is omitted, deterministically computes the
      GRADE Optimal Information Size via :func:`compute_grade_ois`.
    - Final score clamped to ``[1..4]`` -> ``very_low | low | moderate | high``.
    """
    clean_name = str(outcome_name).strip()
    if not clean_name:
        raise AppraisalError("GRADE outcome_name must not be empty.", code="MISSING_OUTCOME_NAME")

    norm_design = str(study_design).strip().lower().replace("-", "_")
    if norm_design == "nrsi_robins_i":
        norm_design = "robins_i_v2"
    if norm_design not in ("rct", "observational", "robins_i_v2"):
        raise AppraisalError(
            f"Unsupported GRADE study_design {study_design!r}; "
            "expected 'rct', 'observational', or 'robins_i_v2'.",
            code="INVALID_STUDY_DESIGN",
        )
    resolved_design = cast(GradeStudyDesign, norm_design)

    baseline_adj = _require_grade_int(
        baseline_confounding_downgrade, "baseline_confounding_downgrade", (0, -1, -2)
    )
    if resolved_design != "robins_i_v2" and baseline_adj != 0:
        raise AppraisalError(
            "baseline_confounding_downgrade is only applicable when study_design='robins_i_v2'.",
            code="INVALID_BASELINE_DOWNGRADE",
        )

    if downgrades is not None:
        unknown_d = set(downgrades) - set(GRADE_DOWNGRADE_DOMAINS)
        if unknown_d:
            raise AppraisalError(
                f"Unknown GRADE downgrade domain(s): {sorted(unknown_d)}.",
                code="UNKNOWN_GRADE_DOMAIN",
            )
    if upgrades is not None:
        unknown_u = set(upgrades) - set(GRADE_UPGRADE_DOMAINS)
        if unknown_u:
            raise AppraisalError(
                f"Unknown GRADE upgrade domain(s): {sorted(unknown_u)}.",
                code="UNKNOWN_GRADE_DOMAIN",
            )

    coerced_appraisals = _coerce_appraisal_records(appraisal_records, source_ids)
    resolved_participants = (
        n_participants if n_participants is not None else _infer_participants_from_meta(meta_result)
    )
    resolved_studies = (
        n_studies
        if n_studies is not None
        else (
            int(meta_result["k"])
            if isinstance(meta_result, Mapping) and meta_result.get("k") is not None
            else len(coerced_appraisals)
        )
    )
    if isinstance(resolved_studies, bool) or resolved_studies < 0:
        raise AppraisalError("n_studies must be a non-negative integer.", code="INVALID_N_STUDIES")
    if resolved_participants is not None and (
        isinstance(resolved_participants, bool) or resolved_participants < 0
    ):
        raise AppraisalError(
            "n_participants must be a non-negative integer.", code="INVALID_N_PARTICIPANTS"
        )
    if mid is not None and (
        isinstance(mid, bool) or not math.isfinite(float(mid)) or float(mid) <= 0.0
    ):
        raise AppraisalError("mid must be a finite positive number.", code="INVALID_MID")

    resolved_ois = ois
    auto_ois_details: dict[str, Any] | None = None
    if resolved_ois is None and auto_ois:
        auto_ois_details = compute_grade_ois(
            meta_result=meta_result,
            alpha=ois_alpha,
            power=ois_power,
            effect_size=ois_effect_size,
            mid=mid,
            baseline_risk=ois_baseline_risk,
            rrr=ois_rrr,
        )
        resolved_ois = int(auto_ois_details["ois"])

    starting_certainty: GradeCertaintyLevel = (
        "low" if resolved_design == "observational" else "high"
    )
    starting_score = GRADE_LEVEL_TO_SCORE[starting_certainty]

    warnings_list: list[str] = []
    downgrade_items: list[GradeDomainAssessment] = []

    for dom in GRADE_DOWNGRADE_DOMAINS:
        manual_adj, manual_rat = _extract_override(downgrades, dom, (0, -1, -2))
        if manual_adj is not None:
            downgrade_items.append(
                GradeDomainAssessment(
                    domain=dom,
                    direction="downgrade",
                    adjustment=manual_adj,
                    applied_adjustment=manual_adj,
                    auto_seeded=False,
                    rationale=manual_rat,
                )
            )
            continue

        # Auto-seed from workspace appraisals / meta_result
        if dom == "risk_of_bias":
            s_adj, seeded, s_rat, s_met = _seed_risk_of_bias(
                coerced_appraisals,
                meta_result,
                baseline_confounding_downgrade=cast(Literal[0, -1, -2], baseline_adj),
                study_design=resolved_design,
            )
        elif dom == "inconsistency":
            s_adj, seeded, s_rat, s_met = _seed_inconsistency(meta_result)
        elif dom == "imprecision":
            s_adj, seeded, s_rat, s_met = _seed_imprecision(
                meta_result,
                n_participants=resolved_participants,
                ois=resolved_ois,
                mid=mid,
            )
            if auto_ois_details is not None:
                s_met["ois_auto_computed"] = True
                s_met["ois_details"] = auto_ois_details
        elif dom == "publication_bias":
            s_adj, seeded, s_rat, s_met, pb_warns = _seed_publication_bias(meta_result)
            warnings_list.extend(pb_warns)
        else:
            # indirectness: never auto-downgraded without explicit judgment
            s_adj, seeded, s_rat, s_met = 0, False, None, {}

        downgrade_items.append(
            GradeDomainAssessment(
                domain=dom,
                direction="downgrade",
                adjustment=s_adj,
                applied_adjustment=s_adj,
                auto_seeded=seeded,
                rationale=s_rat,
                metrics=s_met,
            )
        )

    total_downgrade = sum(item.applied_adjustment for item in downgrade_items)

    upgrade_items: list[GradeDomainAssessment] = []
    upgrades_suppressed = False
    for u_dom in GRADE_UPGRADE_DOMAINS:
        u_adj, u_rat = _extract_override(upgrades, u_dom, (0, 1, 2))
        requested: GradeAdjustment = u_adj if u_adj is not None else 0
        applied: GradeAdjustment = requested
        if requested > 0 and total_downgrade < 0 and not allow_upgrade_with_downgrades:
            applied = 0
            upgrades_suppressed = True
        upgrade_items.append(
            GradeDomainAssessment(
                domain=u_dom,
                direction="upgrade",
                adjustment=requested,
                applied_adjustment=applied,
                auto_seeded=False,
                rationale=u_rat,
            )
        )

    if upgrades_suppressed:
        warnings_list.append(
            "GRADE upgrade domain(s) suppressed because >=1 downgrade domain was rated down "
            "(set allow_upgrade_with_downgrades=True to override with explicit rationale)."
        )

    total_upgrade_applied = sum(item.applied_adjustment for item in upgrade_items)
    raw_score = starting_score + total_downgrade + total_upgrade_applied
    final_score = max(1, min(4, raw_score))
    final_certainty = GRADE_SCORE_TO_LEVEL[final_score]

    footnotes: list[str] = []
    for item in downgrade_items:
        if item.applied_adjustment < 0:
            lbl = _GRADE_DOMAIN_LABELS_EN[item.domain]
            rat = item.rationale or "Downgraded based on domain evaluation."
            footnotes.append(f"{lbl} ({item.applied_adjustment}): {rat}")
    for item in upgrade_items:
        if item.applied_adjustment > 0:
            lbl = _GRADE_DOMAIN_LABELS_EN[item.domain]
            rat = item.rationale or "Upgraded based on strong observational evidence criteria."
            footnotes.append(f"{lbl} (+{item.applied_adjustment}): {rat}")
        elif item.adjustment > 0 and item.applied_adjustment == 0:
            lbl = _GRADE_DOMAIN_LABELS_EN[item.domain]
            footnotes.append(
                f"{lbl} (+{item.adjustment} requested, suppressed due to existing downgrades)."
            )

    resolved_effect = effect_summary
    if resolved_effect is None and meta_result:
        resolved_effect = _format_effect_from_meta(meta_result, locale=locale)

    resolved_oid = (
        str(outcome_id).strip()
        if outcome_id and str(outcome_id).strip()
        else re.sub(r"[^a-z0-9]+", "-", clean_name.lower()).strip("-")[:64] or "outcome-1"
    )
    resolved_sids = list(
        dict.fromkeys(list(source_ids or []) + [r.source_id for r in coerced_appraisals])
    )

    return GradeOutcomeCertainty(
        outcome_id=resolved_oid,
        outcome_name=clean_name,
        study_design=resolved_design,
        n_studies=int(resolved_studies),
        n_participants=resolved_participants,
        source_ids=resolved_sids,
        effect_summary=resolved_effect,
        starting_certainty=starting_certainty,
        starting_score=starting_score,
        downgrades=downgrade_items,
        upgrades=upgrade_items,
        allow_upgrade_with_downgrades=bool(allow_upgrade_with_downgrades),
        upgrades_suppressed=upgrades_suppressed,
        total_downgrade=total_downgrade,
        total_upgrade_applied=total_upgrade_applied,
        raw_score=raw_score,
        final_score=final_score,
        final_certainty=final_certainty,
        badge_en=_GRADE_BADGES_EN[final_certainty],
        badge_tr=_GRADE_BADGES_TR[final_certainty],
        footnotes=footnotes,
        warnings=warnings_list,
    )


# ---------------------------------------------------------------------------
# Bilingual TR / EN Summary-of-Findings (SoF) Markdown Renderer
# ---------------------------------------------------------------------------


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()


def _footnote_marker(index: int) -> str:
    """Map 0-based footnote index to letter markers ``a``, ``b``, ..., ``z``, ``aa``..."""
    letters: list[str] = []
    n = index
    while True:
        letters.append(chr(ord("a") + (n % 26)))
        n = n // 26 - 1
        if n < 0:
            break
    return "".join(reversed(letters))


def render_sof_markdown(
    outcomes: GradeOutcomeCertainty | Sequence[GradeOutcomeCertainty],
    *,
    locale: Locale = "en",
    title: str | None = None,
    population: str | None = None,
    intervention: str | None = None,
    comparator: str | None = None,
) -> str:
    """Render a publication-ready bilingual (TR/EN) GRADE Summary of Findings Markdown table."""
    items = [outcomes] if isinstance(outcomes, GradeOutcomeCertainty) else list(outcomes)
    if not items:
        raise AppraisalError(
            "render_sof_markdown requires at least one GradeOutcomeCertainty outcome.",
            code="EMPTY_SOF_OUTCOMES",
        )

    is_tr = str(locale).lower().startswith("tr")
    domain_labels = _GRADE_DOMAIN_LABELS_TR if is_tr else _GRADE_DOMAIN_LABELS_EN
    design_labels = _DESIGN_LABELS_TR if is_tr else _DESIGN_LABELS_EN

    heading = title or (
        "Bulgular Özeti Tablosu (GRADE)" if is_tr else "Summary of Findings (GRADE)"
    )
    lines: list[str] = [f"## {_md_escape(heading)}", ""]

    if population or intervention or comparator:
        if population:
            lbl = "Popülasyon" if is_tr else "Population"
            lines.append(f"- **{lbl}:** {_md_escape(population)}")
        if intervention:
            lbl = "Müdahale" if is_tr else "Intervention"
            lines.append(f"- **{lbl}:** {_md_escape(intervention)}")
        if comparator:
            lbl = "Karşılaştırıcı" if is_tr else "Comparator"
            lines.append(f"- **{lbl}:** {_md_escape(comparator)}")
        lines.append("")

    if is_tr:
        lines.append(
            "| Sonuç Ölçütü | Çalışma (Katılımcı) | Tasarım | Etki Tahmini (%95 GA) | "
            "Kanıt Kesinliği (GRADE) | Açıklamalar / Dipnotlar |"
        )
    else:
        lines.append(
            "| Outcome | Studies (Participants) | Design | Effect Estimate (95% CI) | "
            "Certainty (GRADE) | Footnotes / Comments |"
        )
    lines.append("| :--- | :---: | :--- | :--- | :---: | :--- |")

    footnote_entries: list[tuple[str, str]] = []
    fn_idx = 0

    for oc in items:
        row_markers: list[str] = []
        for d in oc.downgrades:
            if d.applied_adjustment < 0:
                marker = _footnote_marker(fn_idx)
                fn_idx += 1
                row_markers.append(f"[{marker}]")
                d_lbl = domain_labels[d.domain]
                rat = d.rationale or (
                    "Alan değerlendirmesi nedeniyle kanıt düzeyi düşürüldü."
                    if is_tr
                    else "Downgraded based on domain assessment."
                )
                footnote_entries.append(
                    (marker, f"**{oc.outcome_name}** — {d_lbl} ({d.applied_adjustment}): {rat}")
                )

        for u in oc.upgrades:
            if u.applied_adjustment > 0:
                marker = _footnote_marker(fn_idx)
                fn_idx += 1
                row_markers.append(f"[{marker}]")
                u_lbl = domain_labels[u.domain]
                rat = u.rationale or (
                    "Güçlü gözlemsel kanıt ölçütü nedeniyle kanıt düzeyi yükseltildi."
                    if is_tr
                    else "Upgraded based on GRADE upgrading criteria."
                )
                footnote_entries.append(
                    (marker, f"**{oc.outcome_name}** — {u_lbl} (+{u.applied_adjustment}): {rat}")
                )
            elif u.adjustment > 0 and u.applied_adjustment == 0:
                marker = _footnote_marker(fn_idx)
                fn_idx += 1
                row_markers.append(f"[{marker}]")
                u_lbl = domain_labels[u.domain]
                supp_msg = (
                    (
                        f"{u_lbl} (+{u.adjustment} talep edildi ancak düşüş alanları "
                        "bulunduğundan uygulanmadı)."
                    )
                    if is_tr
                    else (
                        f"{u_lbl} (+{u.adjustment} requested but suppressed due to "
                        "active downgrades)."
                    )
                )
                footnote_entries.append((marker, f"**{oc.outcome_name}** — {supp_msg}"))

        studies_cell = (
            f"{oc.n_studies} ({oc.n_participants})"
            if oc.n_participants is not None
            else f"{oc.n_studies}"
        )
        design_cell = design_labels[oc.study_design]
        effect_cell = (
            _md_escape(oc.effect_summary) if oc.effect_summary else ("—" if is_tr else "—")
        )
        badge = oc.badge_tr if is_tr else oc.badge_en
        marker_str = " ".join(row_markers)
        cert_cell = f"{badge} {marker_str}".strip()
        if row_markers:
            comment_cell = (
                f"Dipnotlar: {', '.join(row_markers)}" if is_tr else f"See {', '.join(row_markers)}"
            )
        else:
            comment_cell = (
                "Düşüş veya yükseltme uygulanmadı."
                if is_tr
                else "No downgrades or upgrades applied."
            )

        lines.append(
            f"| {_md_escape(oc.outcome_name)} | {studies_cell} | {_md_escape(design_cell)} | "
            f"{effect_cell} | {cert_cell} | {_md_escape(comment_cell)} |"
        )

    lines.append("")
    if footnote_entries:
        lines.append("### Dipnotlar" if is_tr else "### Footnotes")
        lines.append("")
        for marker, desc in footnote_entries:
            lines.append(f"- **[{marker}]** {desc}")
        lines.append("")

    if is_tr:
        lines.extend(
            [
                "### GRADE Kanıt Kesinliği Düzeyleri",
                "",
                (
                    "- **⊕⊕⊕⊕ Yüksek:** Gerçek etkinin tahmin edilen etkiye yakın olduğuna "
                    "güçlü güven."
                ),
                (
                    "- **⊕⊕⊕◯ Orta:** Gerçek etkinin tahmine yakın olması olası ancak önemli "
                    "ölçüde farklı olabilir."
                ),
                "- **⊕⊕◯◯ Düşük:** Gerçek etki tahmin edilenden önemli ölçüde farklı olabilir.",
                "- **⊕◯◯◯ Çok düşük:** Etki tahminine güven çok sınırlıdır.",
            ]
        )
    else:
        lines.extend(
            [
                "### GRADE Certainty of Evidence Grades",
                "",
                "- **⊕⊕⊕⊕ High:** High confidence that the true effect lies close to the estimate.",
                (
                    "- **⊕⊕⊕◯ Moderate:** Moderate confidence; the true effect is likely close "
                    "but may be substantially different."
                ),
                (
                    "- **⊕⊕◯◯ Low:** Limited confidence; the true effect may be substantially "
                    "different from the estimate."
                ),
                "- **⊕◯◯◯ Very low:** Very little confidence in the effect estimate.",
            ]
        )

    return "\n".join(lines) + "\n"


__all__ = [
    "APPRAISAL_LEDGER_FILENAME",
    "AppraisalBlockedError",
    "AppraisalError",
    "analyze_citation_integrity",
    "appraisal_ledger_path",
    "build_study_appraisal",
    "compute_grade_ois",
    "compute_inspect_sr_overall",
    "compute_quadas2_overall",
    "compute_rob2_overall",
    "compute_robins_i_v2_overall",
    "evaluate_grade_certainty",
    "evaluate_rob2_domain_signaling",
    "generate_appraisal_id",
    "load_appraisals",
    "record_appraisal",
    "render_sof_markdown",
    "seed_inspect_sr_checks",
    "summarize_appraisals",
]
