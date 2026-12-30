# Thesis Defense Readiness Checklist

> Reference rubric for `thesis` pack (`CG5_PACK_VALIDATED`). Complete every row before committee submission and defense scheduling, verifying via `ri pack check --stage defense-ready --strict --json`.

| # | Requirement | Verification Criteria | Automated / Skill Check | Status |
| :--- | :--- | :--- | :--- | :---: |
| T1 | Bilingual Abstracts (`Özet` + `Abstract`) | Both Turkish `Özet` and English `Abstract` present, 50-350 words each, non-identical text, numeric parity | `ri pack check --strict --json`, `ri check consistency --json` | |
| T2 | Bilingual Keywords | 3-6 Turkish and English keywords aligned with YÖK / institute index terms | `ri pack check --strict --json` | |
| T3 | Core Chapter Completeness | Stage-aware chapters (Introduction, Literature Review, Methodology, Findings, Discussion & Conclusion, References) complete | `ri pack check --stage defense-ready --strict --json` | |
| T4 | Research Question & Prose Alignment | Every research question/hypothesis in Chapter 1 maps cleanly to a method in Chapter 3 and a finding in Chapter 4 | `thesis-prepare-dissertation` skill, `ri check writing <md> --strict --json` | |
| T5 | Ethics, Privacy & Originality Declaration | Institutional Ethics Committee approval/exemption ID, KVKK compliance, and originality statement included | `ri pack check --stage defense-ready --strict --json`, `ri check privacy --json` | |
| T6 | Similarity / Plagiarism Report | Institutional similarity check completed within institute threshold before jury distribution | Manual / Institute system | |
| T7 | Source Verification & Living Watch (`CG2`) | Zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED` entries; post-verification retraction/VoR watch clean | `ri verify catalog --strict --json`, `ri check living-watch --strict --json`, `ri check gates --gate CG2_SOURCES_VERIFIED --strict --json` | |
| T8 | Evidence Anchoring (`CG3`) | All key literature claims anchored with explicit `L1`/`L2`/`L3` tier honesty | `ri check gates --gate CG3_EVIDENCE_LINKED --strict --json` | |
| T9 | Statistical Integrity, Claim Entailment & Drift (`CG4`) | Layer B entailment passed, forensic stats integrity verified, zero synthetic leaks, zero claim drift across TR/EN abstracts and chapters | `ri check stats-integrity --strict --json`, `ri check claim-drift --strict --json`, `ri check gates --gate CG4_CLAIMS_AUDITED --strict --json` | |
| T10 | Citation & DOI Completeness | 1:1 in-text citation to reference match with catalog DOIs and zero placeholders (`TBD`/`TODO`) | `ri pack check --strict --json`, `ri export bib --json` | |
| T11 | AI Usage Disclosure | Transparent provenance-backed AI disclosure matching institutional guidelines | `ri export ai-disclosure --format generic --json` | |
| T12 | Full Pre-Defense Gate (`CG5`) | End-to-end deterministic audit suite green before jury distribution | `ri check all --stage defense-ready --strict --json` | |
| T13 | Advisor & Committee Sign-Off | Advisor approval, jury copies delivered on schedule, defense slides verified against final numbers | Manual / Advisor | |
