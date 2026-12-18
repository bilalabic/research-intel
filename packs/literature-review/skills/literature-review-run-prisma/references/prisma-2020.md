# PRISMA 2020 Reference Guide

> Declarative rule source: `packs/literature-review/rules/prisma-2020.json`

## 1. PRISMA 2020 Flow Arithmetic Invariants

`validate_prisma_review` enforces exact integer accounting across both `workspace.json` (`pack_config.prisma`) and any Markdown PRISMA flow table:

| Equation | Formula | Common Failure Mode |
| :--- | :--- | :--- |
| Deduplication | `records_identified - duplicates_removed - other_removed_before_screening == records_screened` | Forgetting to log automation/other pre-screening removals |
| Title/Abstract Screening | `records_screened - records_excluded_title_abstract == reports_sought` | Double-counting uncertain records or missing exclusion tally |
| Full-Text Retrieval | `reports_sought - reports_not_retrieved == reports_assessed` | Omitting paywalled/unavailable PDFs from `reports_not_retrieved` |
| Full-Text Eligibility | `reports_assessed - reports_excluded_fulltext == studies_included` | Mismatch between narrative included count and synthesis table |
| Exclusion Reason Closure | `sum(exclusion_reasons.values()) == reports_excluded_fulltext` | Assigning multiple reasons to one report without primary-reason hierarchy |

## 2. Example `workspace.json` `pack_config.prisma` Payload

Pass this exact structure to `ri config set --input <patch.json> --json` (outer `pack_config` key is required by `WorkspaceConfig` with `extra="forbid"`):

```json
{
  "pack_config": {
    "prisma": {
      "records_identified": 420,
      "duplicates_removed": 110,
      "records_screened": 310,
      "records_excluded_title_abstract": 255,
      "reports_sought": 55,
      "reports_not_retrieved": 5,
      "reports_assessed": 50,
      "reports_excluded_fulltext": 32,
      "studies_included": 18,
      "exclusion_reasons": {
        "wrong_population": 12,
        "wrong_intervention": 11,
        "insufficient_outcome_data": 9
      }
    }
  }
}
```

## 3. Recommended Full-Text Exclusion Hierarchy

Assign exactly **one primary exclusion reason** per excluded report using a deterministic priority order declared in the protocol:

1. Retracted or duplicate study report (`duplicate_or_retracted`)
2. Out-of-scope publication type (`wrong_publication_type`)
3. Wrong population or domain (`wrong_population`)
4. Wrong intervention, method, or exposure (`wrong_intervention`)
5. Wrong study design (`wrong_design`)
6. Missing or unextractable outcomes (`insufficient_outcome_data`)

## 4. Bilingual Section Mapping (`en` / `tr`)

| Canonical Role | Accepted English Headings | Accepted Turkish Headings |
| :--- | :--- | :--- |
| `abstract` | Abstract, Structured Abstract | Özet, Yapılandırılmış Özet |
| `introduction` | Introduction, Background, Rationale | Giriş, Gerekçe |
| `methods` | Methods, Methodology, Review Methods | Yöntem, Gereç ve Yöntem |
| `results` | Results, Study Selection, Findings | Bulgular, Çalışma Seçimi |
| `discussion` | Discussion, Limitations | Tartışma, Tartışma ve Sınırlılıklar |
| `references` | References, Bibliography | Kaynakça, Kaynaklar |
