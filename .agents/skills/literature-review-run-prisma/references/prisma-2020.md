# PRISMA 2020, RAISE (2025/2026) & Cochrane/Campbell/JBI/CEE 2025 Reference Guide

> Declarative rule source: `packs/literature-review/rules/prisma-2020.json`

## 1. Dual-Branch PRISMA 2020 Flow Arithmetic Invariants

`validate_prisma_review` and `ri export prisma-flow` enforce exact integer accounting across `sources/search_log.jsonl` (`database_register` vs. `other_methods` branches), `sources/screening.jsonl`, `workspace.json` (`pack_config.prisma`), and Markdown PRISMA flow tables:

| Equation | Formula | Common Failure Mode |
| :--- | :--- | :--- |
| Deduplication | `records_identified - duplicates_removed - other_removed_before_screening - records_awaiting_screening == records_screened` | Forgetting pre-screening removals or leaving unscreened records (`records_awaiting_screening > 0` in `--strict`) |
| Title/Abstract Screening | `records_screened - records_excluded_title_abstract == reports_sought` | Leaving `conflict_pending` items unresolved without `--auto-advance-uncertain` |
| Full-Text Retrieval | `reports_sought - reports_not_retrieved - reports_awaiting_assessment == reports_assessed` | Omitting paywalled/unavailable PDFs (`full_text_not_retrieved`) |
| Full-Text Eligibility | `reports_assessed - reports_excluded_fulltext == reports_included` (`studies_included <= sum(branch reports_included)`) | Mismatch between narrative included count and synthesis table |
| Exclusion Reason Closure | `sum(exclusion_reasons.values()) == reports_excluded_fulltext` | Assigning multiple reasons to one report without primary-reason hierarchy |

## 2. Example `workspace.json` `pack_config.prisma` Payload & Agreement Reporting (`ri screen stats`)

Pass this exact structure to `ri config set --input .research/tmp/prisma_patch.json --json` (outer `pack_config` key is required by `WorkspaceConfig` with `extra="forbid"`):

```json
{
  "pack_config": {
    "prisma": {
      "records_identified": 420,
      "duplicates_removed": 110,
      "other_removed_before_screening": 0,
      "records_screened": 310,
      "records_excluded_title_abstract": 255,
      "reports_sought": 55,
      "reports_not_retrieved": 5,
      "reports_assessed": 50,
      "reports_excluded_fulltext": 32,
      "studies_included": 18,
      "exclusion_reasons": {
        "wrong_population_sample": 12,
        "wrong_intervention_phenomenon": 11,
        "wrong_outcome_evaluation": 9
      }
    }
  }
}
```

- Always report **observed agreement (`p_o`)**, **Cohen's kappa**, **PABAK** (with Prevalence Index `PI` and Bias Index `BI`), and **Gwet's AC1 (95% CI)** from `ri screen stats --json` in the Methods/Results screening reliability paragraph — especially when `KAPPA_PREVALENCE_PARADOX_WARNING` fires due to low inclusion prevalence.

## 3. Canonical 12-Code `ExclusionReasonCode` Taxonomy (`ri screen`)

Every `"exclude"` vote or tie-break in `sources/screening.jsonl` MUST specify exactly **one primary `ExclusionReasonCode`** in deterministic priority order:

1. `retracted_or_corrupted` — Retracted, withdrawn, or corrupted record
2. `duplicate_record` — Secondary duplicate report detected during screening
3. `wrong_language` — Language outside declared protocol eligibility
4. `wrong_publication_type` — Editorial, abstract-only conference note, or non-eligible format
5. `full_text_not_retrieved` — Full text unretrievable after documented search
6. `wrong_population_sample` — Population, dataset, or domain outside PICO/SPIDER scope
7. `wrong_intervention_phenomenon` — Intervention, method, exposure, or phenomenon out of scope
8. `wrong_comparator` — Missing or ineligible baseline/control comparator
9. `wrong_study_design_research_type` — Study design outside protocol criteria
10. `wrong_setting_or_timeframe` — Geographic/institutional setting or date window ineligible
11. `wrong_outcome_evaluation` — Target outcomes/metrics missing or unextractable
12. `other_specified` — Protocol-defined exclusion with explicit `rationale`

## 4. Isolated Dual-Screener & Human Tie-Break Payloads (`ri screen`)

### 4.1 `ScreeningRubric` (`.research/tmp/screening_rubric.json` -> `ri screen init-rubric`)

```json
{
  "rubric_id": "slr-pico-v1",
  "rubric_version": "1.0.0",
  "framework": "PICO",
  "research_question": "Does intervention X improve outcome Y compared with Z in population P?",
  "criteria": [
    {
      "criterion_id": "pop-p",
      "element": "Population",
      "include": "Undergraduate STEM cohorts in accredited universities",
      "exclude": "K-12 or non-academic corporate training samples",
      "exclusion_reason_code": "wrong_population_sample"
    }
  ],
  "auto_advance_uncertain_title_abstract": false,
  "human_verification_sample_rate": 0.10
}
```

### 4.2 `ScreeningVotePayload` (`.research/screening/<batch_id>-a.votes.json` -> `ri screen record`)

```json
{
  "batch_id": "scr-ta-0123456789ab",
  "slot": "a",
  "batch_sha256": "<64-hex-from-packet>",
  "screener_id": "prisma-screener-slot-a",
  "screener_kind": "llm_model",
  "model_id": "claude-haiku-4-5",
  "votes": [
    {
      "source_id": "src-smith2024",
      "decision": "include",
      "confidence": 0.92,
      "rationale": "Meets PICO population and outcome criteria."
    },
    {
      "source_id": "src-doe2023",
      "decision": "exclude",
      "exclusion_reason": "wrong_population_sample",
      "confidence": 0.96,
      "rationale": "Evaluates K-12 pupils rather than university students."
    }
  ]
}
```

### 4.3 Mandatory Human Tie-Break & `agreed_exclude` Spot-Checks (`.research/tmp/resolutions.json` -> `ri screen resolve`)

`resolver_kind` MUST be `"human"` (RAISE 2025/2026 & Cochrane/Campbell/JBI/CEE 2025 Joint Position Statement; non-human tie-breaks fail closed with `exit_code=4`):

```json
{
  "resolutions": [
    {
      "source_id": "src-kaya2024",
      "stage": "title_abstract",
      "final_decision": "include",
      "resolver_kind": "human",
      "resolver_id": "lead-researcher-bk",
      "rationale": "Mixed sample includes separable university subgroup; advance to full_text."
    }
  ]
}
```

### 4.4 Leak-Free SAFE Priority Screening (`--prioritize`), Unbiased Calibration (`--random-sample`) & Advisory Stopping Telemetry (`--target-recall`)

```powershell
ri screen prepare --stage title_abstract --slot a --prioritize --ranker auto --json
ri screen prepare --stage title_abstract --slot b --prioritize --ranker auto --json
ri screen prepare --stage title_abstract --slot a --random-sample 20 --json
ri screen prepare --stage title_abstract --slot b --random-sample 20 --json
ri screen stats --target-recall 0.95 --json
```

- **3-Stage SAFE Active-Learning Schedule (`--ranker auto|cnb|logreg|rubric`):**
  1. *Phase 1 (Cold Start, `rubric`):* Bilingual TR/EN TF-IDF cosine similarity against the locked `sources/screening_rubric.json` eligibility text.
  2. *Phase 2 (`cnb`):* Dynamic-balanced Complement Naive Bayes once initial finalized includes/excludes exist.
  3. *Phase 3 (`logreg`):* Class-balanced L2 Logistic Regression once `>=10` finalized includes and `>=50` finalized consensus decisions exist.
- **0% Cross-Slot Leakage & Unbiased Prevalence Calibration (`--random-sample K`):** `--prioritize` trains strictly on finalized consensus over the non-blocked stage pool with deterministic `source_id` tie-breaking, so Slot `a` and Slot `b` receive identical prioritized batches without leaking unfinalized sibling votes. `--random-sample K` draws `K` deterministic, slot-invariant uniform-random calibration records so `ri screen stats` computes an unbiased prevalence estimate free from active-learning upward selection bias.
- **Strictly Advisory Stopping Telemetry (`ri screen stats --target-recall 0.95 --json`):** Reports the SAFE 4-criterion readiness tracker (`min_screened_pct`, `consecutive_irrelevant`, `model_switched`, `key_papers_found`) and the **Callaghan & Müller-Hansen conservative hypergeometric stopping p-value** for target recall `R` (default `0.95`). Stopping telemetry NEVER auto-excludes unscreened records; any early stopping requires documented human protocol approval under RAISE (2025/2026) and Cochrane/Campbell/JBI/CEE 2025 guidance.

### 4.5 Full-Text Pre-Ingestion, `agreed_exclude` Spot-Checks & Localized Flow Export

- **Ingest OA Full Texts Before Full-Text Screening:** Download and ingest open-access PDFs/JATS XML (`ri ingest pdf` / `ri ingest jats`) for all records advancing from `title_abstract` BEFORE invoking `ri screen prepare --stage full_text --slot a` and `--slot b` so full-text screeners see verified `full_text_available: true` status and real full-text documents.
- **Human Spot-Check on `agreed_exclude` Records:** Audit a random sample of unanimous dual-screener exclusions (`human_verification_sample_rate`, typically 5–10%); if any study was falsely excluded, override it transparently via `ri screen resolve` with `resolver_kind: "human"` and explicit rationale.
- **Localized PRISMA 2020 Flow Labels (`--locale auto|tr|en`):** Pass `--locale auto` (default: uses `workspace.json` `locale`), `--locale tr`, or `--locale en` to `ri export prisma-flow` to generate clean Turkish or English box labels in both HTML-free Mermaid and Okabe-Ito SVG.

## 5. Trustworthiness (`INSPECT-SR`), Critical Appraisal (RoB 2 / ROBINS-I v2 / QUADAS-2) & GRADE Certainty (`ri appraisal`)

Record study-level trustworthiness and critical appraisals into `sources/appraisal.jsonl` (verified against `sources/catalog.json`; fails closed on unknown or blocked `source_id`), generate Okabe-Ito 4-file Traffic-Light & Summary Bar plots, and compute outcome-level GRADE certainty (with optional `--auto-ois`) + bilingual Summary-of-Findings (SoF) Markdown tables:

```powershell
ri appraisal record --tool inspect_sr --source-id <source_id> --auto-seed --json
ri appraisal record --input .research/tmp/appraisals.json --json
ri appraisal list --tool rob2 --json
ri appraisal plot --tool rob2 --locale en --traffic-light-out outputs/figures/rob2_traffic --summary-out outputs/figures/rob2_summary --json
ri appraisal grade --input .research/tmp/grade.json --auto-ois --sof-out outputs/tables/grade-sof.md --locale en --out analysis/grade.json --json
```

### 5.1 Supported Instruments & Domain IDs

| `--tool` | Domains (`domain_id`) | Valid `judgment` Values |
| :--- | :--- | :--- |
| `rob2` (Cochrane RoB 2) | `D1` Randomization · `D2` Deviations · `D3` Missing data · `D4` Measurement · `D5` Reported result | `low`, `some_concerns`, `high` |
| `robins_i_v2` (ROBINS-I v2) | `D1` Confounding · `D2` Classification · `D3` Selection · `D4` Deviations · `D5` Missing data · `D6` Measurement · `D7` Reported result | `low`, `moderate`, `serious`, `critical`, `no_information` |
| `quadas2` (QUADAS-2) | RoB `D1`..`D4` (Patient selection, Index test, Reference standard, Flow/timing) + Applicability `A1`..`A3` | `low`, `unclear`, `high` |
| `inspect_sr` (INSPECT-SR) | Trustworthiness `D1` Post-publication notices · `D2` Study conduct, governance & transparency · `D3` Text and figures · `D4` Study results (supports `--auto-seed` from retraction, hijacked-journal, and forensic signals) | `low_concerns`, `some_concerns`, `serious_concerns`, `not_applicable` |

### 5.2 Example `StudyAppraisalRecord` Payload (`ri appraisal record --input ...`)

```json
{
  "records": [
    {
      "appraisal_id": "apr-smith2024-rob2",
      "source_id": "src-smith2024",
      "study_label": "Smith et al. (2024)",
      "tool": "rob2",
      "outcome": "Primary clinical score at 12 weeks",
      "domains": [
        {"domain_id": "D1", "domain_name": "Randomization process", "judgment": "low"},
        {"domain_id": "D2", "domain_name": "Deviations from intended interventions", "judgment": "low"},
        {"domain_id": "D3", "domain_name": "Missing outcome data", "judgment": "some_concerns"},
        {"domain_id": "D4", "domain_name": "Measurement of the outcome", "judgment": "low"},
        {"domain_id": "D5", "domain_name": "Selection of the reported result", "judgment": "low"}
      ],
      "assessor_id": "reviewer-bk",
      "assessor_kind": "human"
    }
  ]
}
```

### 5.3 Example GRADE Certainty Payload (`ri appraisal grade --input ...`)

`ri appraisal grade` starts `rct` / `robins_i_v2` at `high` (4) and `observational` at `low` (2), evaluates 5 downgrade domains (`risk_of_bias`, `inconsistency`, `indirectness`, `imprecision`, `publication_bias`) and 3 upgrade domains (`large_effect`, `dose_response`, `residual_confounding`), supports auto-seeding from `sources/appraisal.jsonl` and `ri stats meta`, and renders bilingual (`--locale tr|en`) GRADE SoF tables (`HIGH`/`YÜKSEK` .. `VERY_LOW`/`ÇOK DÜŞÜK`):

```json
{
  "outcomes": [
    {
      "outcome_id": "out-primary-score",
      "outcome_name": "Symptom reduction at 12 weeks",
      "study_design": "rct",
      "n_studies": 6,
      "n_participants": 480,
      "source_ids": ["src-smith2024"],
      "effect_summary": "SMD = -0.42 (95% CI [-0.65, -0.19])",
      "downgrades": {
        "inconsistency": {
          "adjustment": -1,
          "rationale": "Moderate heterogeneity (I^2 = 58%)."
        }
      },
      "upgrades": {}
    }
  ]
}
```

## 6. Bilingual Section Mapping (`en` / `tr`)

| Canonical Role | Accepted English Headings | Accepted Turkish Headings |
| :--- | :--- | :--- |
| `abstract` | Abstract, Structured Abstract | Özet, Yapılandırılmış Özet |
| `introduction` | Introduction, Background, Rationale | Giriş, Gerekçe |
| `methods` | Methods, Methodology, Review Methods | Yöntem, Gereç ve Yöntem |
| `results` | Results, Study Selection, Findings | Bulgular, Çalışma Seçimi |
| `discussion` | Discussion, Limitations | Tartışma, Tartışma ve Sınırlılıklar |
| `references` | References, Bibliography | Kaynakça, Kaynaklar |
