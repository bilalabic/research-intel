# Literature Synthesis Patterns, Semantic Reranking & Contradiction Graph Guide

## 1. Host-Agent Semantic Reranking Protocol (Top-40 Fast Recall -> Precision Rank)

Instead of deploying a vector database or embedding service for `<2,000`-record workspaces, split retrieval cleanly between Layer 1 recall and Layer 2 cognition:

1. **Broad Lexical Recall (Layer 1 — Zero Latency):**
   - Run `uv run ri index query "<query>" --kind evidence --limit 40 --json` (or `ri search "<query>" --kind evidence --limit 40 --json`).
   - For bilingual (`tr`/`en`) studies, run one Turkish query and one English query per concept block so neither language is blind to the other.
2. **Semantic Reranking Criteria (Layer 2 — Host Agent):**
   Score each candidate in the top-40 pool along four axes and retain the top 8–15 highest-value units per theme:
   - **Cross-Lingual Conceptual Fit:** Match TR↔EN meaning even when surface stems differ (*karıştırıcı değişken* <-> *confounding variable*, *duyarlılık* <-> *recall/sensitivity*).
   - **Evidence Tier Priority:** Prefer verified `L1_FULLTEXT_SPAN` over `L2_ABSTRACT_ONLY`, and never let `L3_METADATA_CITED` outweigh empirical `L1` units.
   - **RCS Signal Density:** Prioritize units with high `structured_values.rcs_relevance_score` (`>=7`), explicit effect sizes/CIs, and `kind: "limitation"` caveats.
   - **Dialectical Diversity:** Explicitly retain contradicting, null-result, and methodological-flaw units alongside supporting findings.

## 2. Argument & Contradiction Mapping (`difference_axis` Taxonomy)

Every `CONTRADICTS` or `QUALIFIES` edge in `knowledge/synthesis_graph.json` MUST explain **why** studies diverge using one canonical `difference_axis`:

| `difference_axis` | Diagnostic Question Explaining Disagreement | Example Explanation |
| :--- | :--- | :--- |
| `sample` | Do sample size `N`, age/clinical severity, or recruitment bias differ? | Study A tested urban tertiary clinic (`N=42`); Study B tested multi-site community cohort (`N=610`). |
| `method` | Do study design, randomization, train/test split, or confounder controls differ? | Study A used random patient-overlapping splits (leakage); Study B enforced patient-grouped external holdout. |
| `instrument` | Do measurement scales, thresholds, or outcome definitions differ? | Study A used self-report Likert scale; Study B used clinician-blinded behavioral score. |
| `geography` | Do healthcare/educational system, language, or socio-cultural context differ? | High English benchmark accuracy dropped under agglutinative Turkish morphology. |
| `time_period` | Do data collection years, pre/post-policy shifts, or model generations differ? | Pre-2022 baseline results diverged after post-2024 protocol updates. |
| `definition` | Do the authors operationalize the target construct differently? | Study A defined dropout at 30 days; Study B defined dropout at 6 months. |
| `other` | Explicit boundary condition outside the six standard axes (state clearly in `reason`). | Hardware/compute constraint or regulatory restriction. |

## 3. Canonical `SynthesisGraph` JSON Payload (`python -m research_intel.knowledge.synthesis_graph`)

Write `.research/tmp/synthesis_graph.json` (UTF-8, pure LF) referencing ONLY real `claim_id` / `evidence_id` entries already stored in `knowledge/claims.jsonl` and `knowledge/evidence.jsonl`:

```json
{
  "schema_version": "2.0.0",
  "themes": [
    {
      "theme_id": "th-generalization",
      "title": "External Generalization vs. Single-Center Benchmarks",
      "summary": "High in-domain scores degrade sharply under multi-site or Turkish transfer."
    }
  ],
  "edges": [
    {
      "edge_id": "edge-01",
      "from_id": "clm-lee2024-01",
      "to_id": "clm-smith2024-01",
      "relation": "CONTRADICTS",
      "reason": "Lee (2024) found no statistically significant gain under multi-site external holdout, contradicting Smith (2024)'s single-center gain.",
      "difference_axis": "sample",
      "evidence_ids": ["ev-lee2024-01", "ev-smith2024-01", "ev-smith2024-02"]
    },
    {
      "edge_id": "edge-02",
      "from_id": "ev-smith2024-02",
      "to_id": "clm-smith2024-01",
      "relation": "QUALIFIES",
      "reason": "Single-center university recruitment restricts external validity of Smith (2024).",
      "difference_axis": "geography",
      "evidence_ids": ["ev-smith2024-02"]
    }
  ],
  "gaps": [
    {
      "gap_id": "gap-01",
      "statement": "No verified L1 study evaluates patient-grouped external generalization on Turkish clinical cohorts with pre-specified 95% Wilson CIs.",
      "supporting_evidence_ids": ["ev-lee2024-01", "ev-smith2024-02"],
      "priority": "high"
    }
  ]
}
```

Validate, persist (`knowledge/synthesis_graph.json`), and render the Markdown Contradiction Matrix + HTML-free Mermaid diagram:

```powershell
uv run python -m research_intel.knowledge.synthesis_graph --input .research/tmp/synthesis_graph.json --render-md knowledge/synthesis/contradiction-matrix.md --json
```

## 4. Thematic Synthesis & Four Rigorous Gap-Argument Patterns

- **Weak (avoid):** *"Author A (2022) did X and found Y. Author B (2023) did Z and found W."*
- **Strong (thematic + contradiction-aware):** *"Prior evaluations of X report high single-center accuracy (Author A, 2022), yet multi-site replications observe sharp attenuation (Author B, 2024) driven by sample heterogeneity and unadjusted confounders — directly motivating our leakage-free multi-site design."*

1. **Methodological / Validity Gap:** Prior studies relied on self-report or leaky splits; our design introduces objective measurement / paired McNemar evaluation / leakage-free validation.
2. **Contextual / Population Gap:** Existing benchmarks tested English/single-site corpora; transferability to Turkish or resource-constrained settings remains empirically unquantified.
3. **Contradiction Resolution Gap:** Study A (`L1`) and Study B (`L1`) diverge along `sample` or `instrument`; our controlled comparison isolates the moderating variable.
4. **Reproducibility / Evidence-Quality Gap:** Prior work omitted 95% CIs, inter-rater kappa, or open protocols; our study provides reproducible code, CIs, and pre-specified success thresholds.

## 5. Claim Calibration by Study Design & Evidence Tier

| Evidence Characteristic | Appropriate Phrasing (EN / TR) | Overreach to Avoid |
| :--- | :--- | :--- |
| Observational / cross-sectional (`L1`) | *associated with*, *correlated with* / *ilişkilidir*, *birlikte görülmektedir* | *proves*, *causes* / *kanıtlamaktadır*, *neden olmaktadır* |
| Randomized / controlled experiment (`L1`) | *reduced X by Y% (95% CI ...)* / *X'i %Y oranında azaltmıştır (%95 GA ...)* | Extrapolating beyond tested population/conditions |
| Small-sample / pilot (`L1`) | *preliminary evidence suggests* / *ön bulgular ... işaret etmektedir* | *definitively demonstrates* / *kesin olarak göstermektedir* |
| Abstract-only (`L2_ABSTRACT_ONLY`) | *reported in abstract that ...* / *özet bulgusuna göre ...* | Citing subgroup parameters or instrumentation not in abstract |
| Metadata-cited (`L3_METADATA_CITED`) | *documented in / introduced by ...* / *... tarafından tanımlanmıştır* | Summarizing uninspected empirical results as if full text were read |

## 6. OpenScholar Self-Feedback Checklist (Single Pass)

1. Does every synthesis paragraph compare >=2 sources or explicitly qualify a single anchor study with its methodological boundary?
2. Is every `CONTRADICTS` / `QUALIFIES` link backed by a concrete `difference_axis` and real `evidence_ids` verified by `synthesis_graph`?
3. Can every numeric figure in `knowledge/synthesis/` trace back to a verified `evidence_id` and `source_id`?
4. Are all factual synthesis claims registered in `knowledge/claims.jsonl` ready for isolated Layer B entailment (`ri audit prepare-entailment`)?
