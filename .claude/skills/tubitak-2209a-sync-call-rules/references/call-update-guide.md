# TÜBİTAK 2209-A Annual Call Update & SHA-256 Audit Guide

## Official Document Watchlist (`T01`–`T07`, Allowlisted `tubitak.gov.tr`)

| ID | Official Document | Format | Key Rules Verified |
| :---: | :--- | :---: | :--- |
| **`T01`** | 2209-A Program Page | HTML | Call dates, budget/duration caps, IBAN rule, excluded expenses, final report obligations |
| **`T02`** | Annual Call Announcement (`Çağrı Duyurusu`) | PDF (SHA-256) | Eligibility (`§4.1`), language (`§4.2`), pre-screening (`§5.1`), evaluation weights (`§5.2`), ethics (`§5.3`), monitoring/invoices/inventory (`§6`), ÜYZ (`§8`) |
| **`T03`** | Application Content Info Note (`Başvuru İçeriği Bilgi Notu`) | PDF (SHA-256) | Abstract word bounds & 4 axes, section minimum chars (`1.1`, `1.2`, `2.`), section content items, WP forbidden steps & 100% contribution, TYBS input buttons |
| **`T05`** | Generative AI Guide (`Üretken Yapay Zekâ Rehberi`) | PDF (SHA-256) | Significant-use declaration threshold, disclosure elements (`§1.2.2`), verification duty, AYEK prohibitions, confidentiality/KVKK |
| **`T06`** | Bibliographic Formatting (`Bibliyografik Verilerin Düzenlenmesi`) | HTML | Reference formatting and DOI requirements |
| **`T07`** | Official Final Report Template (`Sonuç Raporu Formatı`) | DOCX (SHA-256) | Official cover, `GENEL BİLGİLER`, 5 numbered headings, signature block |

## Field-by-Field Verification Checklist for `rules/2209a-<year>.json`

1. **`year` & `checked_on`:** Exact call year integer and ISO date `YYYY-MM-DD` of verification.
2. **`timeline`:** `application_open`, `application_deadline`, `advisor_approval_deadline`, `institution_esign` window.
3. **`budget`:** `max_tl`, `items` (4 categories), `excluded_items`, `iban` rule.
4. **`duration`, `partners`, `advisor`:** Max project months, max student partners, advisor concurrent project cap.
5. **`title`, `keywords`, `abstract`, `section_min_chars`, `references`:** Verify against both `T03` and live TYBS screens (label screen-only observations clearly in `source`).
6. **`work_plan` & `brand_ban`:** Contribution sum (`100`), forbidden steps list, `T02 §4.1.8` brand-ban scope (including `Başlık`).
7. **`evaluation`, `eligibility`, `pre_screening`, `monitoring`, `ethics`, `ai_use`, `ai_disclosure`:** Confirm section references (`§`) match the updated PDF numbering.
8. **Post-Update Smoke Check:** Run `ri pack validate tubitak-2209a --require-skills --json` and `ri pack check --strict --json` (plus `ri check gates --strict --json`) to confirm zero schema, manifest, or validator regressions.
