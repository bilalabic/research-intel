# PRISMA 2020 Compliance Checklist

> Reference rubric for `literature-review` pack (`CG5_PACK_VALIDATED`, aligned with PRISMA 2020, RAISE 2025/2026, and Cochrane/Campbell/JBI/CEE 2025). Leave **Status** blank until verified by the review team and `ri pack check --strict --json`.

| # | PRISMA 2020 Item | Requirement | Automated / Skill Check | Status |
| :--- | :--- | :--- | :--- | :---: |
| P1 | Title & Structured Abstract | Identifies report as a systematic review; structured abstract within 50-350 words | `ri pack check --strict --json` | |
| P2 | Rationale & Objectives | Explicit research gap and structured review question (PICO/SPIDER/PCC) | `literature-review-run-prisma` skill | |
| P3 | Protocol & Registration | Pre-specified protocol (`review-protocol.md`) and registration ID (or explicit non-registration note) | `ri pack check --stage protocol --strict --json` | |
| P4 | Eligibility Criteria | Clear inclusion and exclusion criteria codified in a deterministic screening rubric | `ri screen init-rubric --input <rubric.json> --json`, `ri pack check --strict --json` | |
| P5 | Information Sources & Search | All databases, last search date, and reproducible Boolean search strings reported | `ri discover search "<query>" --save --json`, `ri pack check --strict --json` | |
| P6 | Deduplication & Dual Screening | Isolated dual screening (`slot a`/`slot b`), optional SAFE prioritization, stopping telemetry, and exact `identified - duplicates - other == screened` match | `ri screen prepare --stage title_abstract --slot a --prioritize --json`, `ri screen record --input <decisions.json> --json`, `ri screen stats --stage title_abstract --target-recall 0.95 --json` | |
| P7 | Full-Text Retrieval & PRISMA Flow | Mandatory human tie-breaks and exact flow arithmetic (`screened - excluded_ta == sought`, `sought - not_retrieved == assessed`, `assessed - excluded_ft == included`) | `ri screen prepare --stage full_text --slot a --json`, `ri screen resolve --input <tiebreak.json> --json`, `ri export prisma-flow --format both --strict --json` | |
| P8 | Full-Text Exclusion Reasons | Exclusion reason counts sum strictly to `reports_excluded_fulltext` | `ri pack check --strict --json`, `ri export prisma-flow --format json --strict --json` | |
| P9 | Source Verification & Integrity (`CG2`) | Zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED` studies; Hijacked Journal advisory reviewed | `ri verify catalog --strict --json`, `ri check gates --gate CG2_SOURCES_VERIFIED --strict --json` | |
| P10 | Evidence Anchoring (`CG3`) | Extracted findings preserve `L1_FULLTEXT_SPAN` vs `L2_ABSTRACT_ONLY` vs `L3_METADATA_CITED` tiers | `ri check gates --gate CG3_EVIDENCE_LINKED --strict --json` | |
| P11 | Risk of Bias & GRADE Appraisal | Validated quality/bias appraisal (RoB 2, ROBINS-I v2, or QUADAS-2) and GRADE SoF certainty ratings reported per outcome | `ri appraisal record --input <appraisal.json> --json`, `ri appraisal list --json`, `ri appraisal grade --input <grade.json> --json`, `ri appraisal plot --traffic-light-out <out.png> --json` | |
| P12 | Quantitative Synthesis & Statistical Integrity | Reproducible meta-analysis (if pooled) and forensic statistical verification (`statcheck`, GRIM/DEBIT/SPRITE/PORT) clean | `ri stats meta --input <meta.json> --measure auto --estimator reml --ci mkh --json`, `ri check stats-integrity --strict --json` | |
| P13 | Claim Entailment & Drift (`CG4`) | Synthesis claims pass Layer B isolated entailment and zero-LLM claim-drift checks without overreach | `ri check gates --gate CG4_CLAIMS_AUDITED --strict --json`, `ri check claim-drift --strict --json` | |
| P14 | Living Surveillance | Post-verification 5-hop watch confirms zero new retractions, EoCs, or stale preprints among included studies | `ri check living-watch --strict --json` | |
| P15 | Limitations, Privacy & AI Disclosure | Evidence limitations, funding, COI, data availability, privacy hygiene, and AI disclosure included | `ri export ai-disclosure --format generic --json`, `ri check privacy --json` | |
| P16 | Citation, DOI Hygiene & Final Gate (`CG5`) | 1:1 in-text citation to reference list match, catalog DOIs included, zero placeholders, full suite green | `ri pack check --strict --json`, `ri check all --strict --json` | |
