---
name: tubitak-2209a-prepare-proposal
description: Draft, refine, budget, schedule, and validate a TÜBİTAK 2209-A research proposal and TYBS submission using active call rules (`packs/tubitak-2209a/rules/`), semantic Proposal-to-TYBS section mapping, 4-item budget/100% work-package rules, brand-ban & dual TÜBİTAK/APA DOI checks (`ri pack check --stage tybs --strict`). Use when writing a 2209-A proposal, preparing budget/timeline, or validating TYBS transfer.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: pack
  pack_id: tubitak-2209a
  version: "2.0.0"
  gates: "CG5_PACK_VALIDATED"
---

# Prepare and Validate TÜBİTAK 2209-A Proposal & TYBS Submission

Guide a student research team through drafting a TÜBİTAK 2209-A proposal, building a rule-compliant work plan and budget, mapping sections cleanly into TYBS, and passing every fail-closed Domain Pack validation check (`CG5_PACK_VALIDATED`).

## When to Use

- Writing the 2209-A research proposal section by section (`Özet`, `1.1`, `1.2`, `2.`, `3.1`, `3.2`, `3.3`, `4.`, `5.`, `6.`, `Kaynakça`).
- Building or checking the Work Plan (Çalışma Takvimi) and Budget (Bütçe) against the active call JSON rules.
- Transferring `outputs/drafts/proposal.md` into `outputs/tybs/tybs-application.md` and running pre-submission TYBS format checks.

## Step-by-Step Procedure

1. **Confirm Active Pack, Locale (`tr`), and Call Rules:**
   ```powershell
   uv run ri status --json
   uv run ri pack validate tubitak-2209a --json
   ```
   Read numeric limits (budget cap, duration cap, abstract word bounds, minimum section characters, deadlines, banned brands) strictly from `packs/tubitak-2209a/rules/2209a-<year>.json` — never hardcode prior-year limits from memory.
2. **Verify Eligibility & Upstream Capability Gates (`CG1`..`CG4`):**
   - Confirm student eligibility (associate/undergraduate enrollment in Türkiye; non-Open Education / non-Prep class; current ARBİS record; no active/duplicate 2209-A/2209-B; advisor `<= 5` projects, full-time, current YÖKSİS/ARBİS).
   - Ensure `CG2_SOURCES_VERIFIED` and `CG4_CLAIMS_AUDITED` pass so every literature citation is verified and DOI-complete before writing.
3. **Draft Proposal Sections with Referee Focus (`outputs/drafts/proposal.md`):**
   - **Başlık (Title):** Clear, jargon-free, `<= rules.title.max_chars`, ZERO commercial brand/company/product names (`T02 §4.1.8`).
   - **Özet & Anahtar Kelimeler:** Covers all 4 panel axes (scientific quality, method, project management, broader impact), within word bounds (`25–450` words in 2026), `3–5` comma-separated keywords, exact Turkish/English numeric parity if bilingual abstract is prepared.
   - **1.1 Özgün Değer & 1.2 Amaç/Hedefler (`>= 350` chars each):** Literature-cited gap, RQ/hypotheses, 12th Development Plan / 2030 SanTek priority alignment where genuine, SMART measurable goals.
   - **2. Yöntem (`>= 350` chars):** Design, dependent/independent variables, statistical methods, pilot feasibility (if any, never overstated), tied directly to work packages.
4. **Build Compliant Work Plan (`3.1`), Risk/Plan B (`3.2`), Facilities (`3.3`), Impact (`4.`), and Budget:**
   - **3.1 Çalışma Takvimi:** Duration `<= rules.duration.max_months`, total success-criterion contribution `== 100%`, ZERO forbidden standalone steps (`literatür tarama`, `sonuç raporu`, `sonuçların paylaşımı`, `malzeme alımı`). Every WP has concrete intermediate deliverable, responsible person(s), and measurable criterion.
   - **3.2 Risk / B Planı:** Concrete fallback that achieves core objectives without drifting from primary goals.
   - **3.3 Araştırma Olanakları:** Only verified institutional infrastructure/equipment + exact usage purpose.
   - **4. Yaygın Etki:** Categorized strictly under `Bilimsel/Akademik`, `Ekonomik/Ticari/Sosyal`, `Yeni Proje` with realistic, measurable indicators.
   - **Bütçe (TYBS Budget Screen Only):** Within `rules.budget.max_tl` (`12.000 TL` in 2026), strictly inside the 4 allowed items (`Makine Teçhizat`, `Hizmet Alımı`, `Sarf Malzemesi`, `Ulaşım`), ZERO excluded items (conference registration, publication fee, patent, accommodation, daily per diem/meals), student coordinator IBAN only, VAT-included quotes tied to specific work packages.
5. **Convert to TYBS Format & Run Fail-Closed Pack Validation:**
   ```powershell
   uv run ri check writing outputs/tybs/tybs-application.md --lang tr --strict --json
   uv run ri check consistency --docs outputs/drafts/proposal.md outputs/tybs/tybs-application.md --json
   uv run ri pack check --stage tybs --strict --json
   uv run ri export ai-disclosure --format tubitak-uyz --out outputs/tybs/uyz-beyani.md --json
   ```
   Confirm zero brand-ban hits (including Title), dual TÜBİTAK/APA DOI completeness, 1:1 citation-reference match, and zero semantic cross-doc numeric mismatches (`section_equivalence_map`).
6. **Complete TYBS Portal Entry & Advisor Approval Checklist:**
   Guide the student through TYBS rich-text entry (`Resim Yükle`, `Tablo`, `Özel karakter`, `Proje Önerisini Önizle`), ÜYZ Kaynakça Taahhütnamesi, and advisor approval well before the shared deadline.

## Fail-Closed Guardrails

- **Pre-Screening Elimination Prevention (`T02 §5.1`):** Non-Turkish proposal, missed advisor deadline, missing section minimum character count, or unapproved ethics requirement eliminates the application before scientific review.
- **Zero Fabricated Prices or Quotes:** Never invent proforma prices or equipment specifications; mark pending quotes in `logs/open-questions.md`.
- **Never Edit Rules Manually Without Verification:** To change call-year numbers, run `tubitak-2209a-sync-call-rules`.

## Progressive Disclosure

- TYBS field limits, semantic section mapping, and portal transfer steps: `references/tybs-rules.md`
- 4-item budget rules, excluded expenses, and work-package 100% validation: `references/budget-timeline.md`
