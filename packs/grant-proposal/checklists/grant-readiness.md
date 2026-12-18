# Grant Proposal Submission Readiness Checklist

> Reference rubric for `grant-proposal` pack (`CG5_PACK_VALIDATED`). Leave **Status** blank until verified by the PI and `ri pack check --strict`.

| # | Check Item | Requirement | Automated / Skill Check | Status |
| :--- | :--- | :--- | :--- | :---: |
| G1 | Executive Summary / Abstract | 50-400 words covering problem, objectives, methodology, management, and impact | `validate_grant_proposal` | |
| G2 | SMART Objectives & Gap | Measurable, testable objectives tied to verified state-of-the-art literature | `grant-proposal-prepare-application` | |
| G3 | Methodology Feasibility | Design, variables, power/sample rationale, validation metrics, and reproducibility specified | `validate_grant_proposal` | |
| G4 | Work Package Closure | >= 2 work packages, duration within funder `max_months`, weights sum strictly to 100% | `validate_grant_proposal` | |
| G5 | Risk & Contingency Matrix | Every high-impact risk paired with a Plan B preserving core project objectives | `validate_grant_proposal` | |
| G6 | Budget Arithmetic & Cap | Budget table items sum strictly to Total, match `pack_config.budget`, <= `max_amount`, zero excluded items | `validate_grant_proposal` | |
| G7 | Broader Impact Realism | Concrete, verifiable scientific and societal/economic outputs without guaranteed publication promises | `validate_grant_proposal` | |
| G8 | Source Verification (`CG2`) | Zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED` citations; catalog DOIs complete | `ri check gates --gate CG2_SOURCES_VERIFIED` | |
| G9 | Evidence & Claim Audit (`CG3`, `CG4`) | Claims pass Layer B entailment; pilot findings clearly separated from planned outcomes | `ri check gates --gate CG3_EVIDENCE_LINKED --gate CG4_CLAIMS_AUDITED` | |
| G10 | Ethics & Data Management | IRB/ethics plan, privacy/KVKK/GDPR safeguards, and data archiving plan documented | `grant-proposal-prepare-application` | |
| G11 | AI Disclosure | Provenance-backed AI disclosure prepared in funder-compliant format | `ri export ai-disclosure --format generic` | |
| G12 | Institutional Sign-Off | Co-PI commitments, host institution letters, and vendor quotes attached before portal lock | Manual / PI | |
