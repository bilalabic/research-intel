# Graduate Thesis & Dissertation Standards Reference

> Declarative rule source: `packs/thesis/rules/thesis-structure.json`

## 1. Stage-Aware Chapter Requirements

| Stage | Required Chapters | Ethics Declaration |
| :--- | :--- | :---: |
| `proposal` | Introduction, Methodology, References | Optional (required if `ethics_approval_required=true`) |
| `literature` | Introduction, Literature Review, References | Optional |
| `methodology` | Introduction, Literature Review, Methodology, References | Optional (required if `ethics_approval_required=true`) |
| `findings` | Introduction, Literature Review, Methodology, Findings, References | Optional |
| `writing` | All 6 chapters (`Introduction`..`References`) | Required |
| `defense-ready` | All 6 chapters (`Introduction`..`References`) | Required |

## 2. Bilingual Abstract Rules (`Özet` & `Abstract`)

- **Word Bounds:** `50-350` words for `Özet` and `50-350` words for `Abstract` (compatible with YÖK National Thesis Center and international graduate school limits).
- **Distinctness:** `validate_thesis_workspace` verifies that `Özet` and `Abstract` appear as separate sections with non-identical normalized content.
- **Numeric Parity:** Sample sizes (`N`), effect sizes, confidence intervals, and p-values must match identically across Turkish and English abstracts and Chapter 4 (`Findings`).
- **Opt-Out for Single-Language Institutes:** Set `"pack_config": {"require_bilingual_abstract": false}` in `workspace.json` only when the degree-granting institution does not require dual-language abstracts.

## 3. Bilingual Chapter Heading Aliases

| Canonical Chapter | Accepted English Headings | Accepted Turkish Headings |
| :--- | :--- | :--- |
| `introduction` | Introduction, Problem Statement | Giriş |
| `literature_review` | Literature Review, Theoretical Framework, Related Work | Literatür, Literatür Taraması, Kavramsal/Kuramsal Çerçeve |
| `methodology` | Methodology, Methods, Research Design | Yöntem, Araştırma Yöntemi, Gereç ve Yöntem |
| `findings` | Findings, Results, Empirical Findings | Bulgular, Araştırma Bulguları |
| `discussion_conclusion` | Discussion, Conclusion(s), Discussion and Conclusion | Tartışma, Sonuç, Tartışma ve Sonuç, Sonuç ve Öneriler |
| `references` | References, Bibliography | Kaynakça, Kaynaklar |
