# Scientific Accuracy Benchmarks (`research-intel`)

> Generated directly by `ri eval benchmark --format markdown` — 100% offline, zero-LLM, deterministic measurements against published mathematical oracles and labeled bilingual TR/EN ground-truth corpora.

## Run Metadata

| Field | Value |
| :--- | :--- |
| **Engine Version** | `2.3.0` |
| **Schema Version** | `2.0.0` |
| **Python Runtime** | `3.12.16` |
| **Suite Filter** | `all` |
| **Dataset SHA-256** | `2ca5797fa7f89b19668abf80cf1ce465e31612ac06201df1f32b1cb1483488f0` |
| **Total Duration** | `2681.47 ms` |
| **Overall Status** | **PASS** (`7/7` suites passed) |

## Summary Scorecard

| Suite | Benchmark | Measured Result | Threshold | Status | Time (ms) |
| :--- | :--- | :--- | :--- | :---: | ---: |
| `metafor` | Meta-Analysis vs R metafor (Colditz BCG, 13 RCTs) | max_abs_error=2.64e-05 <= 5e-05 (116 oracle checks across REML/DL/PM/SJ) | max_err <= 5e-05 | **PASS** | 251.55 |
| `dedup` | ASySD Offline Deduplication (30 TR+EN Records) | P=1.0000 R=1.0000 F1=1.0000 (FP=0, distinct_DOI_merges=0) | P/R/F1 >= 0.95, 0 DOI merges | **PASS** | 24.04 |
| `forensics` | Forensic Statistical Integrity (statcheck + GRIM + SPRITE + Tortured) | P=1.0000 R=1.0000 F1=1.0000 (clean_text_FP=0, TP=25/25) | F1 >= 0.90, clean FP = 0 | **PASS** | 32.90 |
| `screening` | Leak-Free SAFE Priority Screening (40-Paper TR+EN Pool) | WSS@95=0.7000 Recall@50%=1.0000 (slot_leakage=0) | WSS@95 >= 0.25, R@50% >= 0.90, 0 leaks | **PASS** | 1413.42 |
| `pdf` | Synthetic 2-Col + Booktabs + Prompt-Injection PDF | order=1.00 table_cells=1.00 anchors=1.00 hidden_leaks=0 | order/cells/anchors = 1.00, 0 leaks | **PASS** | 102.45 |
| `retrieval` | Bilingual TR/EN SQLite FTS5 Retrieval (19 Docs, 15 Queries) | Recall@10=1.0000 MRR=0.9333 nDCG@10=0.9591 (retracted_leaks=0) | R@10 >= 0.95, MRR/nDCG >= 0.90, 0 ret | **PASS** | 198.22 |
| `drift` | Zero-LLM Claim-Drift Detection (16 TR+EN Pairs) | P=1.0000 R=1.0000 F1=1.0000 (TP=8/8, FP=0) | P >= 0.95, R >= 0.90, F1 >= 0.92, FP = 0 | **PASS** | 137.31 |

## Per-Suite Details & Methodology

### `metafor` — Meta-Analysis vs R metafor (Colditz BCG, 13 RCTs) (PASS)

- **Methodology:** Colditz et al. (1994, JAMA) 13-RCT BCG Vaccine dataset evaluated on both `log_rr` and `log_or` across all four heterogeneity estimators (`reml`, `dl`, `pm`, `sj`) with modified Knapp-Hartung CIs, Viechtbauer Q-profile CIs, and IntHout prediction intervals against published R `metafor` (`escalc` + `rma(..., test='knha')`) values.
- **Dataset SHA-256 (prefix):** `70b5f858ff1a9621`
- **Measured Metrics:** `{"studies_count": 13, "measures": ["log_rr", "log_or"], "estimators": ["reml", "dl", "pm", "sj"], "comparisons_count": 116, "max_abs_error": 2.635e-05, "worst_field": "log_rr.reml.fe_se", "per_estimator_max_error": {"reml": 2.635e-05, "dl": 2.635e-05, "pm": 2.635e-05, "sj": 2.635e-05}}`

### `dedup` — ASySD Offline Deduplication (30 TR+EN Records) (PASS)

- **Methodology:** 30-record bilingual TR+EN offline corpus comprising 10 true duplicate pairs (DOI case variants, punctuation/dash variants, Turkish diacritic folding, Preprint-VoR links, arXiv DOI, PMID, author initials) and 10 adversarial hard non-duplicates (distinct-DOI trap with identical metadata, Part 1/Part 2, and Erratum hard vetoes).
- **Dataset SHA-256 (prefix):** `49bf710b04003a69`
- **Measured Metrics:** `{"records_count": 30, "gold_duplicate_pairs": 10, "predicted_pairs": 10, "tp": 10, "fp": 0, "fn": 0, "precision": 1.0, "recall": 1.0, "f1": 1.0, "false_merges": 0, "distinct_doi_false_merges": 0, "hard_vetoes_passed": true}`

### `forensics` — Forensic Statistical Integrity (statcheck + GRIM + SPRITE + Tortured) (PASS)

- **Methodology:** 50 labeled positive/negative forensic cases across `statcheck` (16 TR+EN APA items), `grim` (8 integer-mean cases), `sprite` (6 bounded distributions, seed=42), and `tortured_phrases` (20 TR+EN paragraphs), plus 2 clean bilingual manuscript scans.
- **Dataset SHA-256 (prefix):** `09b1154e65ffc756`
- **Measured Metrics:** `{"labeled_cases": 50, "tp": 25, "fp": 0, "fn": 0, "precision": 1.0, "recall": 1.0, "f1": 1.0, "clean_text_fp": 0, "by_detector": {"statcheck": {"tp": 8, "fp": 0, "fn": 0, "f1": 1.0}, "grim": {"tp": 4, "fp": 0, "fn": 0, "f1": 1.0}, "sprite": {"tp": 3, "fp": 0, "fn": 0, "f1": 1.0}, "tortured_phrases": {"tp": 10, "fp": 0, "fn": 0, "f1": 1.0}, "clean_manuscript_scan": {"docs_checked": 2, "fp": 0}}}`

### `screening` — Leak-Free SAFE Priority Screening (40-Paper TR+EN Pool) (PASS)

- **Methodology:** 40-paper bilingual TR+EN corpus (10 ICU sepsis ML relevant interleaved with 30 engineering/agriculture/education distractors). Evaluates sequential SAFE active ranking (`WSS@95`, `Recall@50%`) and proves bit-for-bit bidirectional Slot A <-> Slot B isolation across twin sandboxes.
- **Dataset SHA-256 (prefix):** `ffad21025724be41`
- **Measured Metrics:** `{"pool_size": 40, "relevant_count": 10, "screened_to_95_recall": 10, "wss_95": 0.7, "recall_at_50": 1.0, "slot_leakage_violations": 0, "stopping_hypergeom_p_at_25": 0.5}`

### `pdf` — Synthetic 2-Col + Booktabs + Prompt-Injection PDF (PASS)

- **Methodology:** Deterministic 2-page positioned PDF 1.4 testing XY-Cut++ interleaved 2-column reading order, 3-line vertical-rule-free Booktabs table recovery (20 cells), 3-vector prompt-injection stripping (white-on-white, 0.4pt micro-font, Tr=3) with dark-banner positive control, and 6 verbatim `anchor_quote` spans.
- **Dataset SHA-256 (prefix):** `6e83f18c72a2abb3`
- **Measured Metrics:** `{"pages_count": 2, "layout_mode_page1": "xycut_multicolumn", "reading_order_accuracy": 1.0, "table_strategy": "booktabs", "table_caption_matched": true, "table_cells_matched": 20, "table_cells_total": 20, "table_cell_accuracy": 1.0, "hidden_text_leaks": 0, "attack_vectors_detected": 3, "positive_control_preserved": true, "anchor_accuracy": 1.0}`

### `retrieval` — Bilingual TR/EN SQLite FTS5 Retrieval (19 Docs, 15 Queries) (PASS)

- **Methodology:** 18 verified bilingual sources (12 inflected Turkish + 6 English across 9 topics) plus 1 keyword-stuffed `RETRACTED_BLOCKED` guard queried via 15 TR-ASCII, TR-Unicode, and EN queries; scored with macro-averaged `Recall@10`, `MRR`, and binary `nDCG@10`.
- **Dataset SHA-256 (prefix):** `e6e0fa8b5fd3c023`
- **Measured Metrics:** `{"verified_docs": 18, "retracted_guards": 1, "queries_count": 15, "recall_at_10": 1.0, "mrr": 0.9333, "ndcg_at_10": 0.9591, "tr_ascii_recall_at_10": 1.0, "tr_unicode_recall_at_10": 1.0, "en_recall_at_10": 1.0, "retracted_leaks": 0}`

### `drift` — Zero-LLM Claim-Drift Detection (16 TR+EN Pairs) (PASS)

- **Methodology:** 16 labeled bilingual TR+EN draft-vs-claim pairs (8 faithful paraphrases including rounded values and hedged L2 citations vs 8 drifted sentences covering numeric drift, EN/TR causal modality escalation, dropped scope caveats, and EN/TR L2 tier overclaim).
- **Dataset SHA-256 (prefix):** `ce85b21f00742485`
- **Measured Metrics:** `{"pairs_count": 16, "tp": 8, "fp": 0, "fn": 0, "precision": 1.0, "recall": 1.0, "f1": 1.0}`

## Reproducibility

All 7 suites execute deterministically offline with zero external network calls, zero LLM API calls, and isolated temporary sandboxes cleaned up on exit. `dataset_sha256` fingerprints every golden study, oracle reference, labeled sentence pair, and synthetic PDF byte stream.

```bash
# Run all 7 suites with strict CI gate exit code (exit 4 on any threshold failure)
ri eval benchmark --suite all --strict --json

# Regenerate this Markdown report directly from live measurements
ri eval benchmark --format markdown --out docs/BENCHMARKS.md --strict
```
