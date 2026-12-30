# TÜBİTAK 2209-A Domain Pack (`tubitak-2209a`)

Declarative Domain Pack for **TÜBİTAK 2209-A Üniversite Öğrencileri Araştırma Projeleri Destekleme Programı** (proposal drafting, TYBS submission verification, official call-rule watching, and T07 final report generation).

- **Pack ID:** `tubitak-2209a` · **Supported Locales:** `["tr"]`
- **Default Rules:** `rules/2209a-2026.json` + `rules/writing-overrides.json`
- **AI Disclosure Policy:** `tubitak-uyz` (`TÜBİTAK Üretken Yapay Zekâ Rehberi v04 (T05)`)
- **Pack Skills:** `tubitak-2209a-prepare-proposal`, `tubitak-2209a-prepare-final-report`, `tubitak-2209a-sync-call-rules`

## Workflow Stages (`linear`)

| Stage ID | Title | Required Capability Gates |
| :--- | :--- | :--- |
| `scoping` | Proje Kapsamı ve Uygunluk | `CG1_WORKSPACE_VALID` |
| `discovery` | Literatür Taraması ve Doğrulama | `CG1`..`CG2` |
| `proposal` | Araştırma Önerisi Taslağı | `CG1`..`CG3` |
| `tybs-check` | TYBS Biçim ve Kural Denetimi | `CG1`..`CG3`, `CG5_PACK_VALIDATED` |
| `advisor-review` | Akademik Danışman İncelemesi | `CG1`..`CG5` |
| `execution` | Proje Yürütme ve Analiz | `CG1`..`CG4` |
| `final-report` | T07 Resmî Sonuç Raporu | `CG1`..`CG5` |

## Active Call Rules Summary (`rules/2209a-2026.json`)

> Always verify active call thresholds directly from `rules/<year>.json` and `ri pack watch tubitak-2209a --json` before every call period.

- **Duration & Budget (2026):** `<= 12` months; `<= 12.000 TL` across 4 eligible items (`Makine Teçhizat`, `Hizmet Alımı`, `Sarf Malzemesi`, `Ulaşım`). Conference travel, publication fees, patents, accommodation, and per diem are excluded; IBAN must belong to the student PI.
- **TYBS Structure & Limits (2026):** Title `<= 495` chars; Abstract `25–450` words spanning all 4 axes (scientific quality, method, project management, broader impact); Keywords `3–5` (comma-separated); Sections `1.1`, `1.2`, `2.` `>= 350` chars each; References `<= 32.000` chars with mandatory DOIs where available.
- **Work Plan & Brand Ban:** Section `3.1` contribution weights must sum to `100%`; standalone forbidden steps (`literatür tarama`, `sonuç rapor`, `sonuçların paylaşım`, `malzeme alım`) are blocked; commercial brand promotion (`brand_ban`) is blocked outside bibliography venue names.
- **Evaluation Weights (T02):** Scientific quality `35%`, Method `25%`, Project management `20%`, Broader impact `20%` (+1 bonus point when verified special-needs team member declaration applies).

## Bundled Templates & T07 Hash Lock

| Template | Scaffolded Path (`--with-templates`) | Purpose & Integrity Lock |
| :--- | :--- | :--- |
| `templates/proposal.md` | `outputs/drafts/proposal.md` | Full advisor-review research proposal skeleton (mapped semantically to TYBS) |
| `templates/tybs-application.md` | `outputs/drafts/tybs-application.md` | Paste-ready TYBS sections (`Özet`, `1.1`, `1.2`, `2.`, `3.1`, `3.2`, `3.3`, `4.`, `5.`, `6.`, `Kaynakça`) |
| `templates/official-report-template.docx` | `outputs/templates/official-report-template.docx` | Official **T07** final report DOCX — **SHA-256 locked (`8401F2AE6E0E8D08`, full `8401f2ae6e0e8d081bf0122ee3a7660d8763d5285a78af8c5e258c73dc3aaf7b`)**; never alter template structure |

### Helper Permission Templates (`templates/permissions/*.md`)

The pack also ships 4 optional Turkish ethics/permission templates under `templates/permissions/` (not auto-copied by `--with-templates` so non-human-subject projects stay clean). Copy any needed skeleton manually when your study involves human participants, external institutions, or third-party datasets under **KVKK (6698 sayılı Kanun)**:

- `templates/permissions/process.md` — 8-step permission workflow, neutral communication phrases, privacy storage rules, and institutional ethics checklist.
- `templates/permissions/invitation-email.md` — Neutral, voluntary academic research invitation email skeleton.
- `templates/permissions/permission-request.md` — Written institutional / data-owner access and scope permission form.
- `templates/permissions/consent-form.md` — Informed consent form skeleton for human participants.

## Bundled Checklists

- [`checklists/requirements-checklist.md`](checklists/requirements-checklist.md) — Application (`A1`–`A31`) and Final Report (`B1`–`B9`) compliance table.
- [`checklists/tubitak-sources.md`](checklists/tubitak-sources.md) — Official TÜBİTAK document registry (`T01`–`T09`) with SHA-256 verification hashes.
- [`checklists/tybs-screens.md`](checklists/tybs-screens.md) — Step-by-step TYBS portal field & rich-text editor guide.
- [`checklists/writing-guide.md`](checklists/writing-guide.md) — Section-by-section reviewer expectations and weak-to-strong examples.

## Quickstart & Verification Commands

```bash
# 1. Initialize Turkish 2209-A workspace with proposal, TYBS, and T07 templates
ri init my-2209a --pack tubitak-2209a --locale tr --with-templates --json

# 2. Verify official TÜBİTAK call documents for SHA-256 updates
ri pack watch tubitak-2209a --json

# 3. Discover and verify Turkish + international sources
ri tr-discover trdizin "araştırma konusu" --save --json
ri verify catalog --strict --json

# 4. Audit writing quality, TYBS rules, citations, and ÜYZ disclosure
ri check writing outputs/drafts/proposal.md --locale tr --strict --json
ri pack check --stage tybs --strict --json
ri export citations --style tubitak --json
ri export ai-disclosure --format tubitak-uyz --json

# 5. Export and validate T07 Final Report using the locked official DOCX template
ri export docx outputs/drafts/final-report.md outputs/final-report.docx --template outputs/templates/official-report-template.docx --style tubitak --locale tr --json
ri check report outputs/final-report.docx --json
ri pack check --stage final-report --strict --json

# 6. Run full pre-submission deterministic gate suite
ri check all --strict --json
```
