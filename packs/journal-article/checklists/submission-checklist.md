# Journal Article Submission & Revision Checklist

> Reference rubric for `journal-article` pack (`CG5_PACK_VALIDATED`). Leave **Status** blank until verified before submission or resubmission.

| # | Check Item | Requirement | Automated / Skill Check | Status |
| :--- | :--- | :--- | :--- | :---: |
| J1 | Style Profile Configured | `pack_config.style_profile` is one of `apa7`, `ieee`, `vancouver` | `validate_imrad_article` | |
| J2 | Abstract Word Limit | Abstract length strictly within profile limits (APA7/IEEE: 50-250; Vancouver: 50-300) | `validate_imrad_article` | |
| J3 | Keywords Count | Keywords count matches profile bounds (APA7/IEEE: 3-6; Vancouver: 3-10) | `validate_imrad_article` | |
| J4 | Core IMRaD Structure | Introduction, Methods, Results, Discussion, and References present and substantive | `validate_imrad_article` | |
| J5 | Citation Style Consistency | Citations match profile (`[1]` IEEE, author-year APA7, numeric Vancouver) with 1:1 reference mapping | `validate_imrad_article` | |
| J6 | DOI & Source Verification (`CG2`) | Every cited work is verified (zero retracted/unverified) and catalog DOIs are printed | `ri check gates --gate CG2_SOURCES_VERIFIED` | |
| J7 | Ethics Statement | IRB/Ethics Committee approval number, consent procedure, or explicit exemption included | `validate_imrad_article` | |
| J8 | Data & Code Availability | Persistent repository link/DOI or controlled-access statement included | `validate_imrad_article` | |
| J9 | AI Usage Disclosure | Journal-compliant AI disclosure generated (`ieee`, `elsevier`, or `generic`) | `ri export ai-disclosure --format ieee` | |
| J10 | Evidence & Claim Audit (`CG3`, `CG4`) | Zero overclaimed assertions, zero synthetic demo leaks, verified cross-section numbers | `ri check gates --gate CG3_EVIDENCE_LINKED --gate CG4_CLAIMS_AUDITED` | |
| J11 | Blind Review Hygiene | Author names/affiliations scrubbed if target venue uses double-blind review | `journal-article-prepare-manuscript` | |
| J12 | Response to Reviewers (`revise-and-resubmit`) | Every editor and reviewer comment answered with exact manuscript location and zero placeholders | `validate_imrad_article` | |
