# Tiered Evidence Model and Layer A Verification Rules (ADR-009)

## Five Canonical Evidence Tiers

| Tier | Gate Status | Permitted Usage | Prohibited Usage |
| :--- | :---: | :--- | :--- |
| **`L1_FULLTEXT_SPAN`** | Verified | Full methodological, statistical, and verbatim-quoted claims backed by `anchor_verified=True` `SourceSpan` (`page_no` + `charspan` or JATS `xpath`) | Claims contradicting the anchored excerpt or hiding limitations |
| **`L2_ABSTRACT_ONLY`** | Verified | High-level topical positioning and results explicitly stated in the verified abstract (`full_text_read=False`) | Deep methodological details, exact subgroup stats, or causal generalizations absent from abstract (flagged `OVERREACH` in Layer B) |
| **`L3_METADATA_CITED`** | Verified (with `UserAttestation` when offline/paywalled) | Bibliographic citation of verified paywalled papers, printed books, standards, legislation, or pending YÖK theses (`span_verified=False`) | Presenting uninspected text as read full-text evidence or extracting fabricated quotes |
| **`UNVERIFIED_BLOCKED`** | **Blocked (`exit=4`)** | None — must be resolved, corrected, or removed from active catalog | Citing in evidence, claims, drafts, or bibliographies |
| **`RETRACTED_BLOCKED`** | **Blocked (`exit=4`)** | None, unless explicit `--allow-retracted-as-subject` for meta-research on retractions | Citing as valid supporting scientific evidence |

## Layer A Reconciliation & Error Semantics

1. **Multi-Source Agreement:** Title (Turkish-folded via `fold_tr` + similarity check), authors, publication year, and venue are reconciled across Crossref, OpenAlex, Europe PMC, and `doi.org`. Unresolved discrepancies produce `metadata_conflict` requiring human review.
2. **404 vs. Transient Network Errors:**
   - Definite `404` / non-resolving DOI -> `NOT_FOUND` / `UNVERIFIED_BLOCKED` (`exit_code=4`).
   - Timeout, DNS failure, HTTP `429`, HTTP `5xx` -> `TRANSIENT_ERROR` (`exit_code=3`). Retry later; never fabricate a verification result or mislabel as `CONFLICT`.
3. **Preprint-to-VoR Resolution:** When Crossref `is-preprint-of` / `has-preprint` or OpenAlex links an arXiv/bioRxiv/medRxiv preprint to a published peer-reviewed article (`vor_doi`), a `VOR_AVAILABLE` warning is emitted. Upgrade to the peer-reviewed VoR unless the preprint version itself is specifically under study.
4. **Offline Retraction Watch Cache:** Cached at `.research/cache/retraction_watch.csv` (Crossref GitLab Retraction Watch dataset, with proper attribution). Cross-checked alongside Crossref `update-to` and OpenAlex `is_retracted`.
5. **User Attestation (`L3_METADATA_CITED`):** For legitimate non-DOI works (printed textbooks, laws/regulations, institutional reports, paywalled papers verified via university access), record explicit `UserAttestation` metadata (method, date, physical/portal identifier) rather than faking API verification.
