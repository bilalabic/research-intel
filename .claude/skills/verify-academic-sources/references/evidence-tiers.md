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
5. **Offline Hijacked Journal Guard (`HIJACKED_JOURNAL_SUSPECTED`):** Runs deterministically during both `ri verify source` and `ri verify catalog` (including `--offline`) with zero network calls. Matches candidate URLs/domains against the curated built-in Retraction Watch Hijacked Journal Checker database plus an optional workspace-local `.research/cache/hijacked_journals.csv` overlay, protected by a legitimate-publisher domain safeguard (preventing false positives on authentic publisher hosts). Matched records emit an **advisory** `HIJACKED_JOURNAL_SUSPECTED` warning naming the matched clone domain — audit the authentic ISSN/publisher DOI and replace compromised URLs before extraction or citation.
6. **User Attestation (`L3_METADATA_CITED`):** For legitimate non-DOI works (printed textbooks, laws/regulations, institutional reports, paywalled papers verified via university access), record explicit `UserAttestation` metadata (method, date, physical/portal identifier) rather than faking API verification.

## Post-Verification Living Surveillance & 5-Hop Impact Tracing

Run `ri check living-watch --sync-retractions --strict --json` (default `--offline`; pass `--online` for live registry re-checks, `--all-flagged` to audit persisting notices, and `--report-md outputs/living-watch.md` for a PRISMA-LSR surveillance report).

### Delta Codes & Fail-Closed Policy

| Delta Code | Severity | Default Exit | `--strict` Exit | Required Action |
| :--- | :---: | :---: | :---: | :--- |
| `RETRACTED_NEW` / `RETRACTED_UNRESOLVED` | `CRITICAL` | **`exit=4`** | **`exit=4`** | Remove/replace source and drop dependent evidence/claims (unless `allow_retracted_as_subject=true`) |
| `EOC_NEW` | `HIGH` | `exit=0` (WARN) | **`exit=4`** | Disclose expression of concern or replace with corroborated `L1` evidence |
| `VOR_PUBLISHED` | `MEDIUM` | `exit=0` (WARN) | **`exit=4`** | Upgrade preprint to published peer-reviewed `superseded_by_doi` and re-anchor changed spans |
| `CORRECTION_NEW` | `MEDIUM` | `exit=0` (WARN) | `exit=0` (WARN) | Re-verify all `CLAIM_REVERIFY_NUMBERS` statistics/quotes against the corrigendum/erratum |
| `REINSTATED` / `FLAGGED_PERSISTING` | `INFO` / varies | `exit=0` | `exit=0` | Audit trail update (`--all-flagged` lists persisting flagged sources) |

### Deterministic 5-Hop Trace Chain

1. **Hop 1 (`sources/catalog.json` vs. `state/living_watch_snapshot.json`):** PII-free status delta (stores only `source_id`, `doi`, statuses, and dates — zero author names, titles, or emails).
2. **Hop 2 (`knowledge/evidence.jsonl`):** Flags every `EvidenceUnit` anchored to affected `source_id` records.
3. **Hop 3 (`knowledge/claims.jsonl`):** Classifies each dependent claim as `CLAIM_COLLAPSED` (zero remaining clean evidence), `CLAIM_DEGRADED` (lost partial corroboration), or `CLAIM_REVERIFY_NUMBERS` (source issued `CORRECTION_NEW` or `VOR_PUBLISHED`).
4. **Hop 4 (`knowledge/synthesis_graph.json`):** Identifies impacted `SUPPORTS`/`CONTRADICTS`/`QUALIFIES`/`EXTENDS` edges, themes, and research gaps.
5. **Hop 5 (`outputs/**/*.md`):** Reports exact file path, enclosing Markdown section heading, 1-based line number, and concrete remediation (`<!-- clm:... -->`, `@citekey`, author-year, or DOI match).
