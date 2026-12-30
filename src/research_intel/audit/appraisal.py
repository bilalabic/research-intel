"""Deterministic critical appraisal (RoB 2, ROBINS-I v2, QUADAS-2) & GRADE certainty engine.

Zero LLM API calls, zero external dependencies beyond Python stdlib and Pydantic, and
fail-closed persistence into ``sources/appraisal.jsonl`` with hash-chained
``ProvenanceEvent(activity_type="appraisal_audit")`` logging.

Methodological references:
    RoB 2          Sterne et al. (2019), BMJ 366:l4898
    ROBINS-I v2    Sterne et al. (2016), BMJ 355:i4919; ROBINS-I V2 (Nov 2024)
    QUADAS-2       Whiting et al. (2011), Ann. Intern. Med. 155:529-536
    GRADE          Guyatt et al. (2011), J. Clin. Epidemiol. 64:383-394;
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
from typing import Any, Literal, cast

from research_intel.core.errors import IntegrityBlockedError, UsageOrSchemaError
from research_intel.core.io_utils import read_jsonl, sha256_bytes, workspace_file_lock
from research_intel.core.provenance import generate_prov_id, record_event
from research_intel.core.workspace import Workspace
from research_intel.schemas.appraisal import (
    GRADE_DOWNGRADE_DOMAINS,
    GRADE_LEVEL_TO_SCORE,
    GRADE_SCORE_TO_LEVEL,
    GRADE_UPGRADE_DOMAINS,
    QUADAS2_APPLICABILITY_DOMAINS,
    TOOL_ALLOWED_JUDGMENTS,
    TOOL_DOMAINS,
    AppraisalJudgment,
    AppraisalSummary,
    AppraisalTool,
    DomainJudgment,
    GradeAdjustment,
    GradeCertaintyLevel,
    GradeDomainAssessment,
    GradeOutcomeCertainty,
    GradeStudyDesign,
    Quadas2Judgment,
    Rob2Judgment,
    RobinsIJudgment,
    SignalingAnswer,
    StudyAppraisalRecord,
)
from research_intel.schemas.common import VERIFIED_EVIDENCE_TIERS, EvidenceTier, Locale

APPRAISAL_LEDGER_FILENAME = "appraisal.jsonl"

_HIGH_RISK_JUDGMENTS: frozenset[str] = frozenset({"high", "serious", "critical"})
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
    prefix = {"rob2": "rob2", "robins_i_v2": "robins", "quadas2": "q2"}[tool]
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
    }[tool]
    return id_map, aliases


def _parse_domain_entries(
    raw_domains: Any,
    *,
    tool: AppraisalTool,
    category: Literal["risk_of_bias", "applicability"],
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
        entry_cat = str(obj.get("category") or category).strip().lower()

        target_cat: Literal["risk_of_bias", "applicability"] = category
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

        judgment_str = _norm_key(str(raw_judgment))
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
    if raw_tool not in ("rob2", "robins_i_v2", "quadas2"):
        raise AppraisalError(
            f"Unsupported appraisal tool {raw_dict.get('tool')!r}; "
            "expected 'rob2', 'robins_i_v2', or 'quadas2'.",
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
        category="risk_of_bias",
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
        final_overall = cast(AppraisalJudgment, _norm_key(str(supplied_overall)))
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
# Fail-Closed Workspace Ledger Storage & Summary
# ---------------------------------------------------------------------------


def record_appraisal(
    ws: Workspace,
    payload: Mapping[str, Any] | StudyAppraisalRecord,
) -> dict[str, Any]:
    """Verify source eligibility (fail-closed), persist to ``sources/appraisal.jsonl``, log PROV.

    Fails closed with :class:`AppraisalBlockedError` (exit code 4) if:
    - ``source_id`` is missing from ``sources/catalog.json``;
    - source is ``RETRACTED_BLOCKED`` / ``blocked_retracted`` / ``retracted``;
    - source is ``UNVERIFIED_BLOCKED`` / ``blocked_unverified`` or not in verified evidence tiers.
    """
    raw_source_id = (
        payload.source_id
        if isinstance(payload, StudyAppraisalRecord)
        else (payload.get("source_id") if isinstance(payload, Mapping) else None)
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

    if (
        src.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        or src.lifecycle_status == "blocked_retracted"
        or src.verification.retraction_status == "retracted"
    ):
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

    if (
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
    record, advisories = build_study_appraisal(payload, default_study_label=default_label)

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
                ois=ois,
                mid=mid,
            )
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
    "appraisal_ledger_path",
    "build_study_appraisal",
    "compute_quadas2_overall",
    "compute_rob2_overall",
    "compute_robins_i_v2_overall",
    "evaluate_grade_certainty",
    "evaluate_rob2_domain_signaling",
    "generate_appraisal_id",
    "load_appraisals",
    "record_appraisal",
    "render_sof_markdown",
    "summarize_appraisals",
]
