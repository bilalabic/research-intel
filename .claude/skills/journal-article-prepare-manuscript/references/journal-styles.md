# Journal Style Profiles Reference (`apa7`, `ieee`, `vancouver`)

> Declarative rule source: `packs/journal-article/rules/imrad-styles.json`

## 1. Style Profile Comparison

| Profile Key | Standard | Citation Style | Abstract Limit | Keywords | Default AI Disclosure |
| :--- | :--- | :--- | :---: | :---: | :--- |
| `apa7` | APA 7th Edition | Author-year `(Smith, 2024)` | 50-250 words | 3-6 | `generic` |
| `ieee` | IEEE Transactions / Conf. | Numeric bracket `[1]`, `[1]-[3]` | 50-250 words | 3-6 | `ieee` |
| `vancouver` | Vancouver / ICMJE | Numeric `[1]` or `(1)` | 50-300 words | 3-10 | `generic` |

## 2. Example `workspace.json` Configuration

```json
{
  "pack_config": {
    "style_profile": "ieee",
    "documents": {
      "manuscript": "outputs/drafts/imrad-manuscript.md",
      "response_to_reviewers": "outputs/drafts/response-to-reviewers.md"
    }
  }
}
```

## 3. Mandatory Declarations Checked by `validate_imrad_article`

Both declarations are fail-closed (`severity: error`) and may appear either as dedicated Markdown headings (e.g., `## Ethics Statement`, `## Data Availability`) or as labeled bullets under `## Declarations` / `## Beyanlar`:

1. **Ethics / Ethical Approval (`ethics`):** IRB/ethics board approval reference and informed consent status, or explicit exemption rationale (e.g., secondary analysis of public anonymized data).
2. **Data Availability (`data_availability`):** Persistent repository identifier (Zenodo/OSF/GitHub release DOI) for data and analysis code, or justified controlled-access conditions.
3. **AI Disclosure (`ai_disclosure`, warning in default mode / error in `--strict`):** Generated deterministically from `logs/provenance.jsonl` via `ri export ai-disclosure --format ieee|elsevier|generic`.

## 4. Revise-and-Resubmit Best Practices

- Quote every reviewer comment verbatim and assign stable IDs (`E1`, `R1.1`, `R2.1`).
- State clearly whether each comment was accepted, partially adapted, or respectfully declined with evidence.
- Record the exact revised section/table/page location for every edit and re-run `CG2`..`CG5` whenever new references or analyses are introduced.
