"""Structured critical appraisal & GRADE certainty schemas (``sources/appraisal.jsonl``, v2.0.0).

Supports deterministic study-level critical appraisal & trustworthiness checks across four
canonical instruments:

- **Cochrane RoB 2** (Sterne et al., 2019, *BMJ* 366:l4898) — 5 domains
- **ROBINS-I v2** (Sterne et al., 2016; ROBINS-I V2 Nov 2024) — 7 domains
- **QUADAS-2** (Whiting et al., 2011, *Ann. Intern. Med.* 155:529–536) — 4 RoB + 3 applicability
- **Cochrane INSPECT-SR** (Wilkinson et al., 2025/2026, *BMJ*) — 4 trustworthiness domains

and outcome-level **GRADE Evidence Certainty** (Guyatt et al., 2011; Schünemann et al., 2019)
with 5 downgrade domains, 3 upgrade domains, and bilingual TR/EN certainty badges.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_intel.schemas.common import SCHEMA_VERSION, IsoDatetime, utc_now_iso

AppraisalTool = Literal["rob2", "robins_i_v2", "quadas2", "inspect_sr"]

Rob2Judgment = Literal["low", "some_concerns", "high"]
RobinsIJudgment = Literal["low", "moderate", "serious", "critical", "no_information"]
Quadas2Judgment = Literal["low", "unclear", "high"]
InspectSrJudgment = Literal["low_concerns", "some_concerns", "serious_concerns", "not_applicable"]
AppraisalJudgment = Literal[
    "low",
    "some_concerns",
    "moderate",
    "unclear",
    "high",
    "serious",
    "critical",
    "no_information",
    "low_concerns",
    "serious_concerns",
    "not_applicable",
]

DomainCategory = Literal["risk_of_bias", "applicability", "trustworthiness"]
SignalingAnswer = Literal[
    "yes",
    "probably_yes",
    "probably_no",
    "no",
    "no_information",
    "not_applicable",
]
AssessorKind = Literal["human", "llm_assisted", "consensus"]

GradeCertaintyLevel = Literal["high", "moderate", "low", "very_low"]
GradeStudyDesign = Literal["rct", "observational", "robins_i_v2"]
GradeDowngradeDomain = Literal[
    "risk_of_bias",
    "inconsistency",
    "indirectness",
    "imprecision",
    "publication_bias",
]
GradeUpgradeDomain = Literal[
    "large_effect",
    "dose_response",
    "residual_confounding",
]
GradeDomainName = Literal[
    "risk_of_bias",
    "inconsistency",
    "indirectness",
    "imprecision",
    "publication_bias",
    "large_effect",
    "dose_response",
    "residual_confounding",
]
GradeAdjustment = Literal[-2, -1, 0, 1, 2]

APPRAISAL_ID_PATTERN = r"^apr-[a-z0-9_-]{8,80}$"
SOURCE_ID_PATTERN = r"^src-[a-z0-9_-]{4,64}$"
ASSESSOR_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$"

# Canonical domain specs: (domain_id, slug, label_en, label_tr)
ROB2_DOMAINS: tuple[tuple[str, str, str, str], ...] = (
    ("D1", "randomization", "Randomization process", "Randomizasyon süreci"),
    (
        "D2",
        "deviations",
        "Deviations from intended interventions",
        "Amaçlanan müdahalelerden sapmalar",
    ),
    ("D3", "missing_data", "Missing outcome data", "Eksik sonuç verisi"),
    ("D4", "measurement", "Measurement of the outcome", "Sonucun ölçümü"),
    ("D5", "selection_reported", "Selection of the reported result", "Bildirilen sonucun seçimi"),
)

ROBINS_I_V2_DOMAINS: tuple[tuple[str, str, str, str], ...] = (
    (
        "D1",
        "confounding",
        "Bias due to confounding",
        "Karıştırıcı değişkenlerden kaynaklı yanlılık",
    ),
    (
        "D2",
        "classification",
        "Bias in classification of interventions",
        "Müdahalelerin sınıflandırılmasında yanlılık",
    ),
    (
        "D3",
        "selection",
        "Bias in selection of participants",
        "Katılımcı seçiminde yanlılık",
    ),
    (
        "D4",
        "deviations",
        "Bias due to deviations from intended interventions",
        "Amaçlanan müdahalelerden sapmalardan kaynaklı yanlılık",
    ),
    ("D5", "missing_data", "Bias due to missing data", "Eksik veriden kaynaklı yanlılık"),
    (
        "D6",
        "measurement",
        "Bias in measurement of outcomes",
        "Sonuçların ölçümünde yanlılık",
    ),
    (
        "D7",
        "selection_reported",
        "Bias in selection of the reported result",
        "Bildirilen sonucun seçiminde yanlılık",
    ),
)

QUADAS2_ROB_DOMAINS: tuple[tuple[str, str, str, str], ...] = (
    ("D1", "patient_selection", "Patient selection", "Hasta seçimi"),
    ("D2", "index_test", "Index test", "İndeks test"),
    ("D3", "reference_standard", "Reference standard", "Referans standart"),
    ("D4", "flow_and_timing", "Flow and timing", "Akış ve zamanlama"),
)

QUADAS2_APPLICABILITY_DOMAINS: tuple[tuple[str, str, str, str], ...] = (
    (
        "A1",
        "patient_selection_applicability",
        "Patient selection (applicability)",
        "Hasta seçimi (uygulanabilirlik)",
    ),
    (
        "A2",
        "index_test_applicability",
        "Index test (applicability)",
        "İndeks test (uygulanabilirlik)",
    ),
    (
        "A3",
        "reference_standard_applicability",
        "Reference standard (applicability)",
        "Referans standart (uygulanabilirlik)",
    ),
)

INSPECT_SR_DOMAINS: tuple[tuple[str, str, str, str], ...] = (
    (
        "D1",
        "post_publication_notices",
        "Post-publication notices",
        "Yayın sonrası bildirimler",
    ),
    (
        "D2",
        "study_governance_and_conduct",
        "Study conduct, governance and transparency",
        "Çalışma yürütülmesi, yönetişim ve şeffaflık",
    ),
    (
        "D3",
        "text_and_figures",
        "Text and figures",
        "Metin ve şekiller",
    ),
    (
        "D4",
        "study_results",
        "Study results",
        "Çalışma sonuçları",
    ),
)

TOOL_DOMAINS: dict[AppraisalTool, tuple[tuple[str, str, str, str], ...]] = {
    "rob2": ROB2_DOMAINS,
    "robins_i_v2": ROBINS_I_V2_DOMAINS,
    "quadas2": QUADAS2_ROB_DOMAINS,
    "inspect_sr": INSPECT_SR_DOMAINS,
}

TOOL_ALLOWED_JUDGMENTS: dict[AppraisalTool, tuple[str, ...]] = {
    "rob2": ("low", "some_concerns", "high"),
    "robins_i_v2": ("low", "moderate", "serious", "critical", "no_information"),
    "quadas2": ("low", "unclear", "high"),
    "inspect_sr": ("low_concerns", "some_concerns", "serious_concerns", "not_applicable"),
}

GRADE_DOWNGRADE_DOMAINS: tuple[GradeDowngradeDomain, ...] = (
    "risk_of_bias",
    "inconsistency",
    "indirectness",
    "imprecision",
    "publication_bias",
)

GRADE_UPGRADE_DOMAINS: tuple[GradeUpgradeDomain, ...] = (
    "large_effect",
    "dose_response",
    "residual_confounding",
)

GRADE_SCORE_TO_LEVEL: dict[int, GradeCertaintyLevel] = {
    1: "very_low",
    2: "low",
    3: "moderate",
    4: "high",
}

GRADE_LEVEL_TO_SCORE: dict[GradeCertaintyLevel, int] = {
    level: score for score, level in GRADE_SCORE_TO_LEVEL.items()
}


class DomainJudgment(BaseModel):
    """Single domain-level risk-of-bias, applicability, or trustworthiness judgment."""

    model_config = ConfigDict(extra="forbid")

    domain_id: str = Field(..., min_length=2, max_length=32)
    domain_name: str = Field(..., min_length=1, max_length=160)
    category: DomainCategory = "risk_of_bias"
    judgment: AppraisalJudgment
    rationale: str | None = Field(default=None, max_length=2000)
    signaling_questions: dict[str, SignalingAnswer] = Field(default_factory=dict)


class StudyAppraisalRecord(BaseModel):
    """Canonical study-level critical appraisal record persisted in ``sources/appraisal.jsonl``."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    appraisal_id: str = Field(..., pattern=APPRAISAL_ID_PATTERN)
    source_id: str = Field(..., pattern=SOURCE_ID_PATTERN)
    study_label: str | None = Field(default=None, max_length=160)
    tool: AppraisalTool
    outcome: str | None = Field(default=None, max_length=240)
    domains: list[DomainJudgment] = Field(..., min_length=4, max_length=7)
    applicability_domains: list[DomainJudgment] = Field(default_factory=list, max_length=3)
    substantially_lower_confidence: bool = False
    computed_overall_judgment: AppraisalJudgment
    overall_judgment: AppraisalJudgment
    overall_applicability: Quadas2Judgment | None = None
    override_rationale: str | None = Field(default=None, max_length=1000)
    assessor_id: str = Field(default="lead-researcher", pattern=ASSESSOR_ID_PATTERN)
    assessor_kind: AssessorKind = "human"
    notes: str | None = Field(default=None, max_length=2000)
    appraised_at: IsoDatetime = Field(default_factory=utc_now_iso)
    provenance_event_id: str | None = None

    @model_validator(mode="after")
    def _validate_tool_contract(self) -> StudyAppraisalRecord:
        allowed = set(TOOL_ALLOWED_JUDGMENTS[self.tool])
        expected_ids = [spec[0] for spec in TOOL_DOMAINS[self.tool]]

        seen_ids = [d.domain_id for d in self.domains]
        if len(seen_ids) != len(set(seen_ids)):
            raise ValueError(
                f"Duplicate domain_id entries found for tool '{self.tool}': {seen_ids}"
            )
        if set(seen_ids) != set(expected_ids):
            raise ValueError(
                f"Tool '{self.tool}' requires exact domain IDs {expected_ids}; got {seen_ids}."
            )

        allowed_dom_categories = (
            {"risk_of_bias", "trustworthiness"} if self.tool == "inspect_sr" else {"risk_of_bias"}
        )
        for dom in self.domains:
            if dom.category not in allowed_dom_categories:
                expected_cat = (
                    "'trustworthiness' or 'risk_of_bias'"
                    if self.tool == "inspect_sr"
                    else "'risk_of_bias'"
                )
                raise ValueError(
                    f"Domain '{dom.domain_id}' in domains[] must have category={expected_cat}."
                )
            if dom.judgment not in allowed:
                raise ValueError(
                    f"Judgment {dom.judgment!r} is invalid for tool '{self.tool}' "
                    f"(allowed: {sorted(allowed)})."
                )

        if self.computed_overall_judgment not in allowed:
            raise ValueError(
                f"computed_overall_judgment {self.computed_overall_judgment!r} is invalid for "
                f"tool '{self.tool}'."
            )
        if self.overall_judgment not in allowed:
            raise ValueError(
                f"overall_judgment {self.overall_judgment!r} is invalid for tool '{self.tool}'."
            )

        if self.overall_judgment != self.computed_overall_judgment and not (
            self.override_rationale and self.override_rationale.strip()
        ):
            raise ValueError(
                "Overriding computed_overall_judgment requires a non-empty override_rationale."
            )

        if self.tool == "quadas2":
            if self.applicability_domains:
                expected_app = [spec[0] for spec in QUADAS2_APPLICABILITY_DOMAINS]
                seen_app = [d.domain_id for d in self.applicability_domains]
                if len(seen_app) != len(set(seen_app)) or set(seen_app) != set(expected_app):
                    raise ValueError(
                        f"QUADAS-2 applicability_domains must contain exact IDs {expected_app}; "
                        f"got {seen_app}."
                    )
                for app_dom in self.applicability_domains:
                    if app_dom.category != "applicability":
                        raise ValueError(
                            f"Applicability domain '{app_dom.domain_id}' must have "
                            "category='applicability'."
                        )
                    if app_dom.judgment not in allowed:
                        raise ValueError(
                            f"Applicability judgment {app_dom.judgment!r} is invalid for QUADAS-2."
                        )
                if self.overall_applicability is None:
                    raise ValueError(
                        "overall_applicability is required when applicability_domains are present."
                    )
                # Normalize applicability domain order A1..A3
                order_app = {did: idx for idx, did in enumerate(expected_app)}
                self.applicability_domains = sorted(
                    self.applicability_domains, key=lambda d: order_app[d.domain_id]
                )
            elif self.overall_applicability is not None:
                raise ValueError(
                    "overall_applicability cannot be set when applicability_domains is empty."
                )
        else:
            if self.applicability_domains:
                raise ValueError(
                    f"applicability_domains is only valid for tool='quadas2', not '{self.tool}'."
                )
            if self.overall_applicability is not None:
                raise ValueError(
                    f"overall_applicability is only valid for tool='quadas2', not '{self.tool}'."
                )

        # Normalize domain ordering to D1..Dk
        order_map = {did: idx for idx, did in enumerate(expected_ids)}
        self.domains = sorted(self.domains, key=lambda d: order_map[d.domain_id])
        return self


class GradeDomainAssessment(BaseModel):
    """Single GRADE downgrade or upgrade domain assessment."""

    model_config = ConfigDict(extra="forbid")

    domain: GradeDomainName
    direction: Literal["downgrade", "upgrade"]
    adjustment: GradeAdjustment = 0
    applied_adjustment: GradeAdjustment = 0
    auto_seeded: bool = False
    rationale: str | None = Field(default=None, max_length=1000)
    metrics: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_direction_and_bounds(self) -> GradeDomainAssessment:
        if self.domain in GRADE_DOWNGRADE_DOMAINS:
            if self.direction != "downgrade":
                raise ValueError(f"GRADE domain '{self.domain}' must have direction='downgrade'.")
            if self.adjustment not in (-2, -1, 0) or self.applied_adjustment not in (-2, -1, 0):
                raise ValueError(
                    f"GRADE downgrade domain '{self.domain}' adjustments must be in {{0, -1, -2}}."
                )
        elif self.domain in GRADE_UPGRADE_DOMAINS:
            if self.direction != "upgrade":
                raise ValueError(f"GRADE domain '{self.domain}' must have direction='upgrade'.")
            if self.adjustment not in (0, 1, 2) or self.applied_adjustment not in (0, 1, 2):
                raise ValueError(
                    f"GRADE upgrade domain '{self.domain}' adjustments must be in {{0, +1, +2}}."
                )
        return self


class GradeOutcomeCertainty(BaseModel):
    """Outcome-level GRADE certainty of evidence rating (high | moderate | low | very_low)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    outcome_id: str = Field(..., min_length=1, max_length=80)
    outcome_name: str = Field(..., min_length=1, max_length=240)
    study_design: GradeStudyDesign = "rct"
    n_studies: int = Field(default=0, ge=0)
    n_participants: int | None = Field(default=None, ge=0)
    source_ids: list[str] = Field(default_factory=list)
    effect_summary: str | None = Field(default=None, max_length=240)
    starting_certainty: GradeCertaintyLevel
    starting_score: int = Field(..., ge=1, le=4)
    downgrades: list[GradeDomainAssessment] = Field(..., min_length=5, max_length=5)
    upgrades: list[GradeDomainAssessment] = Field(..., min_length=3, max_length=3)
    allow_upgrade_with_downgrades: bool = False
    upgrades_suppressed: bool = False
    total_downgrade: int = Field(..., le=0)
    total_upgrade_applied: int = Field(..., ge=0)
    raw_score: int
    final_score: int = Field(..., ge=1, le=4)
    final_certainty: GradeCertaintyLevel
    badge_en: str = Field(..., min_length=1)
    badge_tr: str = Field(..., min_length=1)
    footnotes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    evaluated_at: IsoDatetime = Field(default_factory=utc_now_iso)

    @model_validator(mode="after")
    def _validate_grade_consistency(self) -> GradeOutcomeCertainty:
        if GRADE_SCORE_TO_LEVEL[self.starting_score] != self.starting_certainty:
            raise ValueError(
                f"starting_score ({self.starting_score}) does not match "
                f"starting_certainty ({self.starting_certainty!r})."
            )
        if GRADE_SCORE_TO_LEVEL[self.final_score] != self.final_certainty:
            raise ValueError(
                f"final_score ({self.final_score}) does not match "
                f"final_certainty ({self.final_certainty!r})."
            )
        down_names = [d.domain for d in self.downgrades]
        if set(down_names) != set(GRADE_DOWNGRADE_DOMAINS):
            raise ValueError(
                f"downgrades must cover exact domains {list(GRADE_DOWNGRADE_DOMAINS)}; "
                f"got {down_names}."
            )
        up_names = [u.domain for u in self.upgrades]
        if set(up_names) != set(GRADE_UPGRADE_DOMAINS):
            raise ValueError(
                f"upgrades must cover exact domains {list(GRADE_UPGRADE_DOMAINS)}; got {up_names}."
            )
        expected_clamped = max(1, min(4, self.raw_score))
        if self.final_score != expected_clamped:
            raise ValueError(
                f"final_score ({self.final_score}) must equal clamped raw_score "
                f"({expected_clamped})."
            )
        return self


class AppraisalSummary(BaseModel):
    """Aggregate critical appraisal summary across recorded studies."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0.0"] = SCHEMA_VERSION
    tool: AppraisalTool | None = None
    total_records: int = Field(default=0, ge=0)
    unique_sources: int = Field(default=0, ge=0)
    source_ids: list[str] = Field(default_factory=list)
    tool_counts: dict[str, int] = Field(default_factory=dict)
    overall_counts: dict[str, int] = Field(default_factory=dict)
    overall_percentages: dict[str, float] = Field(default_factory=dict)
    domain_counts: dict[str, dict[str, int]] = Field(default_factory=dict)
    applicability_counts: dict[str, dict[str, int]] = Field(default_factory=dict)
    high_risk_share: float = Field(default=0.0, ge=0.0, le=1.0)


__all__ = [
    "APPRAISAL_ID_PATTERN",
    "ASSESSOR_ID_PATTERN",
    "GRADE_DOWNGRADE_DOMAINS",
    "GRADE_LEVEL_TO_SCORE",
    "GRADE_SCORE_TO_LEVEL",
    "GRADE_UPGRADE_DOMAINS",
    "INSPECT_SR_DOMAINS",
    "QUADAS2_APPLICABILITY_DOMAINS",
    "QUADAS2_ROB_DOMAINS",
    "ROB2_DOMAINS",
    "ROBINS_I_V2_DOMAINS",
    "SOURCE_ID_PATTERN",
    "TOOL_ALLOWED_JUDGMENTS",
    "TOOL_DOMAINS",
    "AppraisalJudgment",
    "AppraisalSummary",
    "AppraisalTool",
    "AssessorKind",
    "DomainCategory",
    "DomainJudgment",
    "GradeAdjustment",
    "GradeCertaintyLevel",
    "GradeDomainAssessment",
    "GradeDomainName",
    "GradeDowngradeDomain",
    "GradeOutcomeCertainty",
    "GradeStudyDesign",
    "GradeUpgradeDomain",
    "InspectSrJudgment",
    "Quadas2Judgment",
    "Rob2Judgment",
    "RobinsIJudgment",
    "SignalingAnswer",
    "StudyAppraisalRecord",
]
