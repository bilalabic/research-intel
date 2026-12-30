---
name: tubitak-2209a-prepare-final-report
description: Prepare and audit the official TÜBİTAK 2209-A Final Report with preserved T07 DOCX (`8401F2AE6E0E8D08`), mapping objectives to measured results, verifying invoices/inventory/ÜYZ disclosure, and running pre-upload checks (`ri pack check --stage final_report --strict`).
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: pack
  pack_id: tubitak-2209a
  version: "2.3.0"
  gates: "CG4_CLAIMS_AUDITED,CG5_PACK_VALIDATED"
---

# Prepare TÜBİTAK 2209-A Official Final Report (T07)

Produce a complete, honest, advisor-ready TÜBİTAK 2209-A Final Report grounded in measured project outcomes while preserving the official T07 Word template structure intact (`CG5_PACK_VALIDATED`).

## When to Use

- A supported 2209-A project has completed its experimental/analytical work and needs the official T07 Final Report DOCX + PDF.
- Mapping original proposal objectives and success criteria 1:1 against actual project achievements (including partial or unmet goals).
- Checking mandatory post-award rules: expenditure invoices, university inventory registration (`demirbaş envanter kayıt belgesi`), TÜBİTAK support/logo acknowledgement, ÜYZ disclosure, and advisor sign-off.

## Step-by-Step Procedure

1. **Verify Upstream Evidence, Claims, and Zero Synthetic Data (`CG2`..`CG4`):**
   ```powershell
   ri status --json
   ri check gates --strict --json
   ```
   Confirm that NO synthetic/demo numbers (`SENTETİK`, `mock-data.json`, `synthetic_demo`) exist anywhere in real Results tables, prose, or figures. Delegate missing analyses/figures to `analyze-and-visualize-data` and Turkish academic prose revision to `write-and-publish-manuscript`.
2. **Build the Objective-to-Outcome Traceability Table:**
   - Pull every objective and WP success criterion from the approved proposal.
   - Pair each item with: planned threshold, actual measured outcome (with exact `N`, 95% CI / test statistics from `analysis/`), achievement status (`Reached` / `Partially Reached` / `Not Reached — Plan B Applied`), and honest explanation of deviations or limitations.
3. **Populate the Five Mandatory T07 Sections (Preserving Official Cover & Signature Tables):**
   - **GENEL BİLGİLER:** Project title, coordinator, partners, academic advisor, start–end dates (matching official BİDEB record).
   - **1. Giriş:** Concise problem context, verified literature positioning, objectives, and scope.
   - **2. Rapor Dönemlerinde Yapılan Çalışmalar:** Chronological/WP-structured execution of methods, datasets/experiments, tools, deviations/Plan B activations, tables, and 300-dpi Okabe-Ito figures.
   - **3. Sonuç:** Clear evaluation of achieved outcomes against every objective, explicit limitations, and future work — never hiding null or negative findings.
   - **4. Çıktılar:** Concrete outputs (code repositories, datasets, papers/conference submissions, prototypes) explicitly verifying **TÜBİTAK support acknowledgement and logo usage** (`T02 §6.6`).
   - **5. Harcama Kalemleri:** Exact planned vs. realized spending by the 4 budget categories, verifying official named invoices (`T02 §6.2`) and flagging mandatory **Üniversite Demirbaş Envanter Kayıt Belgesi** if any durable equipment was purchased (`T02 §6.8`).
4. **Generate Official T07 DOCX, PDF, and AI Disclosure:**
   ```powershell
   ri export docx outputs/drafts/final-report.md outputs/final/2209a-final-report.docx --template packs/tubitak-2209a/templates/official-report-template.docx --style tubitak --locale tr --json
   ri export pdf outputs/final/2209a-final-report.docx outputs/final/2209a-final-report.pdf --json
   ri export ai-disclosure --format tubitak-uyz --out outputs/final/uyz-beyani.md --json
   ```
5. **Run Fail-Closed Final Report & Pack Checks:**
   ```powershell
   ri check report outputs/final/2209a-final-report.docx --json
   ri pack check --stage final_report --strict --json
   ri check all --strict --json
   ri check privacy --json
   ```
   `ri check all --strict --json` verifies CG1..CG5, privacy, consistency, writing, forensic `stats-integrity`, `claim-drift`, offline `living-watch`, and SHA-256 `provenance-chain`. Hand off to `audit-and-review-research` for final Layer B entailment and advisor-readiness review. Confirm T07 template SHA-256 verification (`8401F2AE6E0E8D08` on base template), zero empty required sections, zero placeholders, intact `SEQ` numbering, and visually inspect the rendered PDF page by page before submitting to the academic advisor for BİDEB upload and approval.

## Fail-Closed Guardrails

- **Deadline Sanction (`T02 §6.12/§6.13`):** Failing to upload the Final Report to BİDEB before support end date (or rejected revisions) can cause project cancellation/revocation; start review weeks ahead.
- **No Unbacked Claims or Hidden Null Results:** Report real measured results honestly; negative/null findings with sound methodology are scientifically valid.
- **Invoice & Inventory Compliance:** Remind the team to retain original named invoices and attach the university inventory record (`demirbaş`) whenever equipment was purchased.

## Progressive Disclosure

Read `references/t07-template.md` for the exact T07 section layout, mandatory post-award monitoring rules (`T02 §6`), and final pre-upload checklist.
