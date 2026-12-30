# Grant Proposal Submission Readiness Checklist

> Reference rubric for `grant-proposal` pack (`CG5_PACK_VALIDATED`). Leave **Status** blank until verified by the PI and `ri pack check --strict --json`.

| # | Check Item | Requirement | Automated / Skill Check | Status |
| :--- | :--- | :--- | :--- | :---: |
| G1 | Executive Summary / Abstract | 50-400 words covering problem, objectives, methodology, management, and impact | `ri pack check --strict --json` | |
| G2 | SMART Objectives & Gap | Measurable, testable objectives tied to verified state-of-the-art literature with clean prose | `grant-proposal-prepare-application` skill, `ri check writing <md> --strict --json` | |
| G3 | Methodology Feasibility & Rigor | Design, variables, power/sample rationale, validation metrics, and pilot statistics consistent | `ri pack check --stage methodology --strict --json`, `ri check stats-integrity --strict --json` | |
| G4 | Work Package Closure | >= 2 work packages, duration within funder `max_months`, weights sum strictly to 100% | `ri pack check --stage budget-timeline --strict --json` | |
| G5 | Risk & Contingency Matrix | Every high-impact risk paired with a Plan B preserving core project objectives | `ri pack check --stage budget-timeline --strict --json` | |
| G6 | Budget Arithmetic & Cap | Budget table items sum strictly to Total, match `pack_config.budget`, <= `max_amount`, zero excluded items | `ri config show --json`, `ri pack check --stage budget-timeline --strict --json` | |
| G7 | Broader Impact Realism | Concrete, verifiable scientific and societal/economic outputs without guaranteed publication promises | `ri pack check --strict --json` | |
| G8 | Source Verification & Living Watch (`CG2`) | Zero `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED` citations; catalog DOIs complete; living watch clean | `ri verify catalog --strict --json`, `ri check living-watch --strict --json`, `ri check gates --gate CG2_SOURCES_VERIFIED --strict --json` | |
| G9 | Evidence, Claim Entailment & Drift (`CG3`, `CG4`) | Claims pass Layer B entailment; pilot findings cleanly separated from planned outcomes; zero claim drift | `ri check gates --gate CG3_EVIDENCE_LINKED --gate CG4_CLAIMS_AUDITED --strict --json`, `ri check claim-drift --strict --json` | |
| G10 | Ethics, Privacy & Data Management | IRB/ethics plan, privacy/KVKK/GDPR safeguards, and data archiving plan documented with zero PII leaks | `grant-proposal-prepare-application` skill, `ri check privacy --json` | |
| G11 | AI Disclosure | Provenance-backed AI disclosure prepared in funder-compliant format | `ri export ai-disclosure --format generic --json` | |
| G12 | Full Pre-Submission Gate (`CG5`) | End-to-end deterministic audit suite green before funder portal lock | `ri check all --stage submission-ready --strict --json` | |
| G13 | Institutional Sign-Off | Co-PI commitments, host institution letters, and vendor quotes attached before portal lock | Manual / PI | |
