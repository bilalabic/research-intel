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

### 4.4 Full-Text Pre-Ingestion, `agreed_exclude` Spot-Checks & Localized Flow Export

- **Ingest OA Full Texts Before Full-Text Screening:** Download and ingest open-access PDFs/JATS XML (`ri ingest pdf` / `ri ingest jats`) for all records advancing from `title_abstract` BEFORE invoking `ri screen prepare --stage full_text --slot a` and `--slot b` so full-text screeners see verified `full_text_available: true` status and real full-text documents.
- **Human Spot-Check on `agreed_exclude` Records:** Audit a random sample of unanimous dual-screener exclusions (`human_verification_sample_rate`, typically 5–10%); if any study was falsely excluded, override it transparently via `ri screen resolve` with `resolver_kind: "human"` and explicit rationale.
- **Localized PRISMA 2020 Flow Labels (`--locale auto|tr|en`):** Pass `--locale auto` (default: uses `workspace.json` `locale`), `--locale tr`, or `--locale en` to `ri export prisma-flow` to generate clean Turkish or English box labels in both HTML-free Mermaid and Okabe-Ito SVG.

## 5. Bilingual Section Mapping (`en` / `tr`)

| Canonical Role | Accepted English Headings | Accepted Turkish Headings |
| :--- | :--- | :--- |
| `abstract` | Abstract, Structured Abstract | Özet, Yapılandırılmış Özet |
| `introduction` | Introduction, Background, Rationale | Giriş, Gerekçe |
| `methods` | Methods, Methodology, Review Methods | Yöntem, Gereç ve Yöntem |
| `results` | Results, Study Selection, Findings | Bulgular, Çalışma Seçimi |
| `discussion` | Discussion, Limitations | Tartışma, Tartışma ve Sınırlılıklar |
| `references` | References, Bibliography | Kaynakça, Kaynaklar |
