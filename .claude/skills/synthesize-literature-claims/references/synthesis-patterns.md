# Literature Synthesis Patterns and Claim Calibration Guide

## Thematic Synthesis vs. Annotated Bibliography

- **Weak (avoid):** "Author A (2022) did X and found Y. Author B (2023) did Z and found W."
- **Strong (thematic):** "Prior evaluations of X converge on strong laboratory accuracy (Author A, 2022; Author B, 2023), yet both relied on single-institution samples (N < 80) and left field robustness untested — directly motivating this study's multi-site design."

## Four Rigorous Gap-Argument Patterns

1. **Methodological / Validity Gap:** Prior studies measured construct X via self-report or biased splits; our design introduces objective measurement / paired McNemar evaluation / leakage-free validation.
2. **Contextual / Population Gap:** Existing benchmarks evaluated language/domain A (e.g., English clinical texts); transferability to Turkish or resource-constrained settings remains empirically unquantified.
3. **Contradiction Resolution Gap:** Study A (`L1`) and Study B (`L1`) report opposing effect directions under different thresholds/protocols; our controlled comparison isolates the moderating factor.
4. **Reproducibility / Evidence-Quality Gap:** Prior work omitted confidence intervals, uncertainty quantification, or open protocols; our study provides reproducible code, CIs, and pre-specified success criteria.

## Claim Calibration by Study Design & Evidence Tier

| Evidence Characteristic | Appropriate Phrasing (EN / TR) | Overreach to Avoid |
| :--- | :--- | :--- |
| Observational / cross-sectional (`L1`) | *associated with*, *correlated with* / *ilişkilidir*, *birlikte görülmektedir* | *proves*, *causes* / *kanıtlamaktadır*, *neden olmaktadır* |
| Randomized / controlled experiment (`L1`) | *reduced X by Y% (95% CI ...)* / *X'i %Y oranında azaltmıştır (%95 GA ...)* | Extrapolating beyond tested population/conditions |
| Small-sample / pilot (`L1`) | *preliminary evidence suggests* / *ön bulgular ... işaret etmektedir* | *definitively demonstrates* / *kesin olarak göstermektedir* |
| Abstract-only (`L2_ABSTRACT_ONLY`) | *reported in abstract that ...* / *özet bulgusuna göre ...* | Citing subgroup parameters or instrumentation not in abstract |
| Metadata-cited (`L3_METADATA_CITED`) | *documented in / introduced by ...* / *... tarafından tanımlanmıştır* | Summarizing uninspected empirical results as if full text were read |

## OpenScholar Self-Feedback Checklist (Single Pass)

1. Does every paragraph synthesize >=2 sources or explicitly contrast a single anchor study with a clear reason?
2. Is at least one methodological limitation or counter-finding integrated per theme?
3. Can every numeric figure in `knowledge/synthesis/` be traced to an `evidence_id` and `source_id`?
4. Are all claims registered in `knowledge/claims.jsonl` ready for `ri audit prepare-entailment`?
