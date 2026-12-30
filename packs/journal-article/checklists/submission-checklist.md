# Journal Article Submission & Revision Checklist

> Reference rubric for `journal-article` pack (`CG5_PACK_VALIDATED`). Leave **Status** blank until verified before submission or resubmission with `ri pack check --strict --json`.

| # | Check Item | Requirement | Automated / Skill Check | Status |
| :--- | :--- | :--- | :--- | :---: |
| J1 | Style Profile Configured | `pack_config.style_profile` is one of `apa7`, `ieee`, `vancouver` | `ri config show --json`, `ri config set --input <style-config.json> --json`, `ri pack check --strict --json` | |
| J2 | Abstract Word Limit | Abstract length strictly within profile limits (APA7/IEEE: 50-250; Vancouver: 50-300) | `ri pack check --strict --json` | |
| J3 | Keywords Count | Keywords count matches profile bounds (APA7/IEEE: 3-6; Vancouver: 3-10) | `ri pack check --strict --json` | |
| J4 | Core IMRaD Structure & Prose | Introduction, Methods, Results, Discussion, and References substantive with clean academic prose | `ri pack check --strict --json`, `ri check writing <md> --strict --json` | |
| J5 | Citation Style Consistency | Citations match profile (`[1]` IEEE, author-year APA7, numeric Vancouver) with 1:1 reference mapping | `ri pack check --strict --json`, `ri export bib --json` | |
| J6 | DOI, Source Verification & Living Watch (`CG2`) | Every cited work verified (zero retracted/unverified), catalog DOIs printed, post-verification living watch clean | `ri verify catalog --strict --json`, `ri check living-watch --strict --json`, `ri check gates --gate CG2_SOURCES_VERIFIED --strict --json` | |
| J7 | Ethics & Privacy Statement | IRB/Ethics Committee approval number, consent procedure, or explicit exemption included with zero PII leaks | `ri pack check --strict --json`, `ri check privacy --json` | |
| J8 | Data & Code Availability | Persistent repository link/DOI or controlled-access statement included | `ri pack check --strict --json` | |
| J9 | AI Usage Disclosure | Journal-compliant AI disclosure generated (`ieee`, `elsevier`, or `generic`) | `ri export ai-disclosure --format ieee --json` | |
| J10 | Statistical Integrity Audit | All reported statistics pass forensic checks (`statcheck`, GRIM/A-GRIMMER, DEBIT, Bhatia-Davis, SPRITE, PORT) | `ri check stats-integrity --strict --json` | |
| J11 | Evidence, Claim Entailment & Drift (`CG3`, `CG4`) | Zero overclaimed assertions, zero synthetic demo leaks, verified cross-section numbers and claim-drift clean | `ri check gates --gate CG3_EVIDENCE_LINKED --gate CG4_CLAIMS_AUDITED --strict --json`, `ri check claim-drift --strict --json` | |
| J12 | Blind Review Hygiene | Author names/affiliations scrubbed if target venue uses double-blind review | `journal-article-prepare-manuscript` skill, `ri check privacy --json` | |
| J13 | Response to Reviewers (`revise-and-resubmit`) | Every editor and reviewer comment answered with exact manuscript location and zero placeholders | `ri pack check --stage revise-and-resubmit --strict --json` | |
| J14 | Full Pre-Submission Gate (`CG5`) | End-to-end deterministic audit suite green before journal upload | `ri check all --strict --json` | |
