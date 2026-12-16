# Academic Search Providers and Reproducible Query Guide

## Zero-Key Day-1 Built-In Providers (`ri discover`)

| Provider | API Key Required? | Strengths | Notes & Budget Discipline |
| :--- | :---: | :--- | :--- |
| **Crossref Polite** | No (`mailto` recommended) | Authoritative DOI registry, `update-to` retractions, `is-preprint-of` VoR links | Reliable metadata authority for publisher DOIs |
| **Europe PMC** | No | Biomedical/life sciences, open JATS XML full-text availability flags | Feeds Tier 0 JATS XML ingestion (`ri ingest jats`) |
| **arXiv** | No | CS/Physics/Math/Stats preprints, CC0 metadata | Respects 3-second pacing; always check VoR upgrade in verification |
| **OpenAlex** | Optional (`OPENALEX_API_KEY` Bearer header) | Broad cross-disciplinary index, citation graph for snowballing, `is_retracted` flag | Uses `per_page=100` and selective fields; gracefully degrades to Crossref/Europe PMC/arXiv when keyless |

## Regional & Local Metadata Import (`ri discover import`)

For databases that require manual portal search or browser export (Turkish & paywalled corpora):

- **YÖK Ulusal Tez Merkezi:** Export or record thesis metadata (thesis no, author, year, university, title, advisor) into a UTF-8 JSON/BibTeX file and run `ri discover import --input <file>`. Verify via official YÖK record and mark honestly as `L3_METADATA_CITED` unless full text PDF is downloaded and ingested.
- **DergiPark & TR Dizin:** Export BibTeX/RIS records from search results and import with `ri discover import --input <file>`, then run `ri verify catalog --json` to reconcile DOIs against Crossref/OpenAlex.
- **Printed Books / Legislation / Standards:** Import structured metadata (ISBN, publisher, edition, official gazette number) and complete user attestation during `verify-academic-sources`.

## Query Structuring Best Practices

1. **Boolean Concept Matrix:** Combine synonyms inside a concept with `OR`, combine concepts with `AND`.
2. **Bilingual Coverage (`locale: "tr"`):** Run parallel Turkish and English searches; Turkish terminology often differs from literal translations (e.g., *ölçek uyarlama*, *yapı geçerliği*, *yordayıcı geçerlik*).
3. **Grey Literature & Preprints:** Include arXiv / preprints during discovery for recency, but always inspect for peer-reviewed Version of Record (VoR) upgrades during verification.
4. **Effort Scaling:**
   - Focused study (5–15 core papers): 2–3 targeted queries + 1 snowball round.
   - Systematic synthesis (25–60 papers): Multi-provider queries + forward/backward snowballing + explicit screening log.
