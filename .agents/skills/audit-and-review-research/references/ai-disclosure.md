# Multi-Standard AI / ÜYZ Compliance and Disclosure Reference

All AI-assisted research events are logged as flat, privacy-scrubbed W3C PROV-O events in `logs/provenance.jsonl` (zero secrets, emails, TCKN, or raw prompt dumps) and exported deterministically via:

```powershell
ri export ai-disclosure --format <tubitak-uyz|ieee|elsevier|generic|raise-2025> --out outputs/ai-disclosure.md --json
```

## Supported Disclosure Standards

| Format Flag | Target Standard | Required Elements |
| :--- | :--- | :--- |
| **`tubitak-uyz`** | TÜBİTAK Üretken Yapay Zekâ Rehberi v04 (`T05 §1.2.2`, `T02 §8.4-8.5`) | Tool name & version, project stage/section, nature of significant use (drafting, code, analysis, visuals), explicit verification & sole applicant responsibility statement, non-disclosure of confidential/KVKK data. Pure spelling/grammar editing sits below threshold. Note TYBS portal field verification with advisor/BİDEB. |
| **`ieee`** | IEEE Publication Services & Products Board AI Policy | Disclosure in Methods/Acknowledgements of AI-generated text, figures, or code; human authors retain full accountability; AI systems are never listed as co-authors. |
| **`elsevier`** | Elsevier Generative AI & AI-Assisted Technologies Policy | Dedicated *Declaration of Generative AI and AI-Assisted Technologies in the Writing Process* statement specifying tool/service, purpose, and human review/editing oversight; prohibits AI-generated/altered primary scientific figures except when part of research method. |
| **`generic`** | **ICMJE 2026 / GAIDeT** (Generative AI Delegation Taxonomy) / COPE | Transparent role-mapped table of AI tools, exact versions, delegated research tasks (search framing, dual screening, extraction, synthesis, code/stats, language editing), human verification & tie-break sign-off (`human_verified`), and data-privacy compliance. |
| **`raise-2025`** | **RAISE 2025/2026** (Responsible Use of AI in Evidence Synthesis) & Cochrane/Campbell/JBI/CEE 2025 | Stage-by-stage systematic-review AI transparency ledger: screening/extraction model IDs, human-in-the-loop verification & tie-break (`resolver_kind: "human"`), active-learning prioritization + `--random-sample` calibration disclosure, and fail-closed integrity audit trails. |

## Absolute Prohibitions (Across All Standards & AYEK)

1. **Fabrication & Falsification:** Never use generative AI to invent, alter, or extrapolate empirical measurements, survey responses, or statistical results (AYEK Art. 9/1-a, 9/1-b).
2. **Plagiarism & Unverified References:** Never paste unverified LLM-generated references or unattributed third-party prose (AYEK Art. 9/1-c; enforced via `CG2_SOURCES_VERIFIED` and `CG4_CLAIMS_AUDITED`).
3. **Confidential / KVKK Data Leakage:** Never upload personal, clinical, unpublished third-party, or confidential institutional datasets to external generative AI tools (`ri check privacy`).
4. **Authorship & Accountability:** AI tools cannot be listed as authors; the human research team (and advisor where applicable) bears 100% scientific and ethical responsibility for every word, equation, figure, and citation.
