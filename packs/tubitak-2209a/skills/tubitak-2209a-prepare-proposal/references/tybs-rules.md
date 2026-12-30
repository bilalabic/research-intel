# TÜBİTAK 2209-A TYBS Rules and Semantic Section Mapping Reference

> Always read authoritative numeric values for the active call year from `packs/tubitak-2209a/rules/2209a-<year>.json`. The values below summarize the 2026 baseline (`T01`–`T06`).

## Automated TYBS Validation Checks (`ri pack check --stage tybs --strict`)

| Check | Rule Basis | 2026 Baseline | Failure Consequence |
| :--- | :--- | :--- | :--- |
| **Language** | `T02 §4.2.1`, `§5.1.2` | Turkish proposal required | Pre-screening elimination |
| **Title Length & Brand Ban** | TYBS + `T02 §4.1.8` | `<= 495` chars; zero commercial/product brand names in **Başlık** and body | Pack check block (`exit=4`) |
| **Abstract Word Count** | `T03` | `25–450` words covering all 4 evaluation axes | Pack check block (`exit=4`) |
| **Keywords** | TYBS | `3–5` comma-separated specific terms | Pack check block (`exit=4`) |
| **Minimum Section Chars** | `T03`, `T02 §5.1.2` | `1.1`, `1.2`, `2.` each `>= 350` characters | Pre-screening elimination |
| **Work Plan (`3.1`)** | `T03`, TYBS | Contribution sum `== 100%`; zero forbidden steps; duration `<= 12` months | Pack check block (`exit=4`) |
| **References (`Kaynaklar`)** | `T03`, `T06`, TYBS | `<= 32,000` chars; 100% citation-to-reference match; DOI required whenever catalog record has a DOI (both TÜBİTAK and APA formats) | Pack check / `CG2` block (`exit=4`) |
| **Evaluation Weights** | `T02 §5.2.1` | Scientific Quality 35%, Method 25%, Management 20%, Broader Impact 20% (+1 bonus verified special needs) | Reviewer rubric alignment |

## Semantic Proposal <-> TYBS Section Equivalence Map

Cross-document numeric consistency (`ri check consistency`) maps sections semantically by role (never by raw section numbers):

| Semantic Role | Detailed `proposal.md` | TYBS `tybs-application.md` |
| :--- | :--- | :--- |
| Abstract | `Özet` | `Özet` |
| Importance & Literature Gap | `1.1`, `1.2`, `2.` (Literatür) | `1.1` |
| Objectives | `3.` (Amaç ve Hedefler) | `1.2` |
| Methodology | `4.` (Yöntem) | `2.` |
| Work Plan | `5.1` | `3.1` |
| Risk & Plan B | `5.3` | `3.2` |
| Research Infrastructure | `5.4` | `3.3` |
| Broader Impact | `7.` | `4.` |

## TYBS Rich-Text Transfer Steps (`T03`)

1. Insert images exclusively with **Resim Yükle** (`.jpg`, `.jpeg`, `.png`); do not paste raw image blobs.
2. Insert tables with the **Tablo** toolbar button and adjust column widths via table/cell properties.
3. Insert special math/logic symbols (`<`, `>`, `~`, Greek, integrals) via **Özel karakter** (or upload clean equation screenshots via **Resim Yükle**).
4. Paste plain text carefully, review **ÜYZ Kaynakça Taahhütnamesi** (and confirm ÜYZ disclosure field placement with advisor/BİDEB per `rules.ai_disclosure.note`), click **Proje Önerisini Önizle**, inspect every page, submit student approval, and verify **Danışman Onayı** completes well before the active call's official deadline and cutoff time in `packs/tubitak-2209a/rules/2209a-<year>.json` (`rules.timeline`).
