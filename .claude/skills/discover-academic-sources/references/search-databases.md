# Academic Search Providers, STORM Lenses & Bilingual Query Guide

## 1. STORM Multi-Perspective Query Matrix (3–5 Competing Lenses)

Before querying, build 3–5 complementary query angles so literature discovery actively tests — rather than confirms — the working hypothesis:

| Lens | Core Question | Typical Query Modifiers (EN / TR) | Target CLI |
| :--- | :--- | :--- | :--- |
| **1. Domain Specialist** | What are the canonical definitions, mechanisms, and state-of-the-art studies? | Exact construct, benchmark, MeSH/subject heading, review/meta-analysis | `ri discover search`, `ri tr-discover trdizin` |
| **2. Methodology Skeptic** | How is the construct validly measured, controlled, and statistically tested? | `"validity"`, `"reliability"`, `"confounding"`, `"power analysis"`, `"baseline"` / `"geçerlik"`, `"güvenirlik"`, `"kontrol grubu"`, `"ölçek uyarlama"` | `ri discover search`, `ri discover snowball <source_id> --direction references` |
| **3. Counter-Evidence Hunter** | Where did this intervention/model fail, show null effects, or introduce bias? | `"null"`, `"no significant"`, `"replication failure"`, `"bias"`, `"limitations"`, `"adverse"` / `"anlamlı fark bulunmamış"`, `"sınırlılık"`, `"yanlılık"`, `"eleştiri"` | `ri discover search`, `ri discover snowball <source_id> --direction cited_by` |
| **4. TR / Local Context** | What Turkish populations, scales, theses, or local regulations exist? | Turkish idioms (not word-for-word translations), `"Türkiye"`, local scale names | `ri tr-discover trdizin`, `ri tr-discover dergipark-oai`, `ri tr-discover yok-plan`, `ri tr-discover harman-oai` |
| **5. Adjacent / Transfer *(opt.)*** | How does a neighboring discipline solve the same structural bottleneck? | Cross-domain analog terms, transfer/deployment constraints | `ri discover search "<query>" --providers openalex,crossref` |

## 2. Bilingual TR↔EN Synonym & Term-Mapping Table

Turkish academic literature frequently uses standardized idioms rather than literal English translations. Always build a project-specific row before running Round 1:

| Concept Block | English Terms (`OR` group) | Turkish Academic Equivalents (`OR` group) | Pitfall to Avoid |
| :--- | :--- | :--- | :--- |
| **Validity & Reliability** | `construct validity`, `predictive validity`, `internal consistency`, `Cronbach's alpha`, `inter-rater reliability` | `yapı geçerliği`, `yordayıcı geçerlik`, `iç tutarlılık`, `Cronbach alfa`, `değerlendiriciler arası uyum` | Literal *"inşa geçerliği"* misses TR psychometric papers |
| **Scale Adaptation** | `scale adaptation`, `cross-cultural validation`, `psychometric properties` | `ölçek uyarlama`, `kültürlerarası geçerlik`, `psikometrik özellikler`, `geçerlik ve güvenirlik çalışması` | Searching only *"ölçek adaptasyonu"* misses DergiPark classics |
| **Causal / Design** | `randomized controlled trial`, `quasi-experimental`, `longitudinal`, `cross-sectional` | `randomize kontrollü çalışma`, `yarı deneysel`, `boylamsal`, `kesitsel` | Confusing `kesitsel` (observational) with causal impact |
| **ML / NLP Evaluation** | `precision`, `recall`, `F1-score`, `calibration`, `data leakage`, `generalization` | `kesinlik`, `duyarlılık` / `hatırlama`, `F1 skoru`, `kalibrasyon`, `veri sızıntısı`, `genellenebilirlik` | Using only `doğruluk` (accuracy) misses imbalanced-class metrics |
| **Bias & Limitations** | `selection bias`, `confounding`, `publication bias`, `attrition`, `domain shift` | `seçim yanlılığı`, `karıştırıcı değişken`, `yayın yanlılığı`, `örneklem kaybı`, `alan kayması` | Searching only *"hata"* misses methodological critiques |
| **Systematic Synthesis** | `systematic review`, `meta-analysis`, `scoping review`, `PRISMA` | `sistematik derleme`, `meta-analiz`, `kapsam derlemesi`, `PRISMA` | Omitting hyphenated vs. unhyphenated (`meta analiz` / `meta-analiz`) |

## 3. OpenScholar 2nd-Round Iterative Gap Search Checklist

After Round 1 discovery + `ri verify catalog --json`, inspect the verified titles/abstracts and execute a focused Round 2 search whenever ANY gap below is detected:

1. **Counter-Evidence Gap:** Fewer than 2 studies report null, mixed, or unfavorable findings -> run Lens 3 queries and forward-snowball critiques of the top anchor paper.
2. **Temporal Gap:** No peer-reviewed works from the last 2–3 years -> run `ri discover snowball <anchor_id> --direction cited_by --save --json` and date-bounded `ri tr-discover dergipark-oai --base-url <url> --from-date <YYYY-MM-DD> --save --json`.
3. **Methodological Anchor Gap:** Core statistical test, instrument, or dataset lacks a primary validation citation -> run `ri discover snowball <anchor_id> --direction references --save --json`.
4. **Regional / Bilingual Gap (`locale: "tr"`):** International works are covered but Turkish adaptation/baseline studies are absent -> run `ri tr-discover trdizin`, `yok-plan`, and `harman-oai`.
5. **Preprint VoR Gap:** Verified catalog flags `VOR_AVAILABLE` on an arXiv preprint -> reconcile and cite the peer-reviewed Version of Record before extraction.

## 4. Built-In International Providers, Transport Hardening & HTTP Cache (`ri discover`)

| Provider | API Key Required? | Strengths | Notes & Budget Discipline |
| :--- | :---: | :--- | :--- |
| **Crossref Polite** | No (`CROSSREF_MAILTO` optional) | Authoritative DOI registry, `update-to` retractions, `is-preprint-of` VoR links | Primary metadata authority for publisher DOIs |
| **Europe PMC** | No | Biomedical/life sciences, open JATS XML full-text availability flags | Feeds Tier 0 JATS XML ingestion (`ri ingest jats`) |
| **arXiv** | No | CS/Physics/Math/Stats preprints, CC0 metadata | Respects 3-second pacing; always check VoR upgrade |
| **OpenAlex** | Optional (`OPENALEX_API_KEY` Bearer header) | Broad cross-disciplinary index, citation graph (`snowball`), `is_retracted`, hosted **GROBID TEI-XML** (`has_content.grobid_xml` -> `content.openalex.org/works/<id>.grobid-xml`) | Selective field projection (`per_page=100`); check query budget via `estimate_openalex_query_cost`; degrades cleanly when keyless |
| **OpenCitations Index v2** | No (CC0 open data) | Automatic zero-key citation snowball fallback (`references` & `cited_by` via `api.opencitations.net/index/v2/`) | Triggers automatically when OpenAlex is keyless or returns zero edges (`OPENCITATIONS_FALLBACK_USED`) |

- **SSRF & Transport Hardening (`PinnedPublicTransport`):** All remote HTTP calls resolve DNS once, reject loopback/private/link-local IPs, pin sockets to verified public IPs (preventing DNS rebinding), and keep `OPENALEX_API_KEY` / `S2_API_KEY` strictly in headers (never URLs or cache files).
- **ETag/304 & Bounded LRU HTTP Cache (`ri cache`):** `.research/cache/*.json` supports conditional `If-None-Match` / `304 Not Modified` refresh, `1h` negative caching for definite `404`/`410` responses, and bounded LRU eviction. Inspect or clean via `ri cache status --json` and `ri cache prune --older-than-days 7 --max-mb 100 --dry-run --json`.

## 5. Turkish Ecosystem & Semantic Scholar Connectors (`ri tr-discover`)

| Command | Mode / Safeguard | Best Use |
| :--- | :--- | :--- |
| `ri tr-discover trdizin "<q>" --save --json` | Official JSON API, `>=2s` pacing, fail-closed `403`/`429` circuit breaker | Live Turkish peer-reviewed journal search |
| `ri tr-discover trdizin-import --input <f.csv\|xlsx> --save --json` | Offline deterministic import (`L3_METADATA_CITED` until reconciled) | Fallback when TR Dizin API rate-limits or for large portal exports |
| `ri tr-discover dergipark-oai --base-url <https://...> --save --json` | Official OAI-PMH v2.0 (`oai_dc`, zero HTML scraping, `--max-pages` bounded) | Targeted Turkish journal harvesting by date range (`--from-date`) |
| `ri tr-discover yok-plan "<topic>" --out <plan.md> --json` | Strict HITL search plan & metadata template (ZERO CAPTCHA bypass) | Planning manual YÖK Ulusal Tez Merkezi searches |
| `ri tr-discover yok-import --input <thesis.json> --save --json` | Imports attested thesis metadata + verifies local PDF SHA-256 if attached | Recording manually retrieved YÖK theses honestly |
| `ri tr-discover harman-oai --base-url <https://...> --save --json` | Allowlisted institutional repository / ULAKBİM Harman OAI-PMH v2.0 | University open archives and Turkish institutional repositories |
| `ri tr-discover s2-batch --input <ids.json> --save --json` | `POST /graph/v1/paper/batch` via `S2_API_KEY` (`x-api-key` header) | Enriching verified DOIs/IDs with abstracts and citation counts |

For books, legislation, standards, or library portal exports (`.bib` / `.ris` / `.json`), use `ri discover import --input <file> --reason <reason> --json` and reconcile via `ri verify catalog --json`.

## 6. Effort Scaling & Stopping Discipline

- **Focused empirical study / 2209-A proposal (10–25 core sources):** 3–4 STORM lenses in Round 1 + 1 snowball round + 1 targeted OpenScholar Round-2 gap search.
- **Systematic / PRISMA synthesis (30–80+ sources):** Full 4–5 STORM lenses + parallel TR/EN synonym matrices + bidirectional snowballing + explicit screening log (`literature-review-run-prisma`).
