# Thesis Defense Readiness Checklist

> Reference rubric for `thesis` pack (`CG5_PACK_VALIDATED`). Complete every row before committee submission and defense scheduling.

| # | Requirement | Verification Criteria | Automated / Skill Check | Status |
| :--- | :--- | :--- | :--- | :---: |
| T1 | Bilingual Abstracts (`Özet` + `Abstract`) | Both Turkish `Özet` and English `Abstract` present, 50-350 words each, non-identical text, numeric parity | `validate_thesis_workspace` | |
| T2 | Bilingual Keywords | 3-6 Turkish and English keywords aligned with YÖK / institute index terms | `thesis-prepare-dissertation` | |
| T3 | Core Chapter Completeness | Introduction, Literature Review, Methodology, Findings, Discussion & Conclusion, and References complete | `validate_thesis_workspace` | |
| T4 | Research Question Alignment | Every research question/hypothesis in Chapter 1 maps cleanly to a method in Chapter 3 and a finding in Chapter 4 | `thesis-prepare-dissertation` | |
| T5 | Ethics & Originality Declaration | Institutional Ethics Committee approval/exemption ID, KVKK compliance, and originality statement included | `validate_thesis_workspace` | |
| T6 | Similarity / Plagiarism Report | Institutional similarity check completed within institute threshold before jury distribution | Manual / Institute system | |
| T7 | Source Verification (`CG2`) | Zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED` entries in `sources/catalog.json` | `ri audit gates --gates CG2_SOURCES_VERIFIED` | |
| T8 | Evidence Anchoring (`CG3`) | All key literature claims anchored with explicit `L1`/`L2`/`L3` tier honesty | `ri audit gates --gates CG3_EVIDENCE_LINKED` | |
| T9 | Claim Entailment & Consistency (`CG4`) | Layer B entailment passed, zero synthetic leaks, consistent numbers across TR/EN abstracts and chapters | `ri audit gates --gates CG4_CLAIMS_AUDITED` | |
| T10 | Citation & DOI Completeness | 1:1 in-text citation to reference match with catalog DOIs and zero placeholders (`TBD`/`TODO`) | `validate_thesis_workspace` | |
| T11 | AI Usage Disclosure | Transparent provenance-backed AI disclosure matching institutional guidelines | `ri export ai-disclosure --format generic` | |
| T12 | Advisor & Committee Sign-Off | Advisor approval, jury copies delivered on schedule, defense slides verified against final numbers | Manual / Advisor | |
