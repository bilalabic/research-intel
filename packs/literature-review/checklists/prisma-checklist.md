# PRISMA 2020 Compliance Checklist

> Reference rubric for `literature-review` pack (`CG5_PACK_VALIDATED`). Leave **Status** blank until verified by the review team and `ri pack check`.

| # | PRISMA 2020 Item | Requirement | Automated / Skill Check | Status |
| :--- | :--- | :--- | :--- | :---: |
| P1 | Title & Structured Abstract | Identifies report as a systematic review; structured abstract within 50-350 words | `validate_prisma_review` | |
| P2 | Rationale & Objectives | Explicit research gap and structured review question (PICO/SPIDER/PCC) | `literature-review-run-prisma` | |
| P3 | Protocol & Registration | Pre-specified protocol (`review-protocol.md`) and registration ID (or explicit non-registration note) | `literature-review-run-prisma` | |
| P4 | Eligibility Criteria | Clear inclusion and exclusion criteria applied consistently across screening | `validate_prisma_review` | |
| P5 | Information Sources & Search | All databases, last search date, and reproducible Boolean search strings reported | `validate_prisma_review` | |
| P6 | Deduplication & Selection | Exact arithmetic match: `identified - duplicates - other == screened` | `validate_prisma_review` | |
| P7 | Full-Text Retrieval & Exclusions | Exact arithmetic match: `screened - excluded_ta == sought`, `sought - not_retrieved == assessed`, `assessed - excluded_ft == included` | `validate_prisma_review` | |
| P8 | Full-Text Exclusion Reasons | Exclusion reason counts sum strictly to `reports_excluded_fulltext` | `validate_prisma_review` | |
| P9 | Source Verification (`CG2`) | Zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED` studies in included catalog | `ri audit gates --gates CG2_SOURCES_VERIFIED` | |
| P10 | Evidence Anchoring (`CG3`) | Extracted findings preserve `L1_FULLTEXT_SPAN` vs `L2_ABSTRACT_ONLY` vs `L3_METADATA_CITED` tiers | `ri audit gates --gates CG3_EVIDENCE_LINKED` | |
| P11 | Risk of Bias Appraisal | Validated quality/bias appraisal tool applied and reported per included study | `validate_prisma_review` | |
| P12 | Claim-Evidence Entailment (`CG4`) | Synthesis claims pass Layer B isolated entailment without overreach | `ri audit gates --gates CG4_CLAIMS_AUDITED` | |
| P13 | Limitations & Transparency | Evidence limitations, review process biases, funding, COI, data availability, and AI disclosure included | `ri export ai-disclosure --format generic` | |
| P14 | Citation & DOI Hygiene | 1:1 in-text citation to reference list match, catalog DOIs included, zero placeholders | `validate_prisma_review` | |
