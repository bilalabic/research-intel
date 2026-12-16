# Grant Work Packages, Budget Caps, and Risk Matrix Reference

> Declarative rule source: `packs/grant-proposal/rules/grant-generic.json`

## 1. Funder-Configurable `workspace.json` `pack_config` Example

```json
{
  "pack_config": {
    "max_months": 24,
    "budget": {
      "max_amount": 150000,
      "total": 142500,
      "items": {
        "Personnel": 85000,
        "Equipment and Compute": 32500,
        "Consumables and Data": 15000,
        "Dissemination and Travel": 10000
      },
      "excluded_items": [
        "entertainment",
        "unjustified overhead"
      ]
    }
  }
}
```

## 2. Deterministic Validation Checks (`validate_grant_proposal`)

| Check | Rule | Failure Condition |
| :--- | :--- | :--- |
| Work Package Count | `min_work_packages >= 2` | Fewer than 2 non-summary rows in Work Packages table |
| Weight Closure | `sum(weights) == 100%` | Work-package percentage weights do not total 100% |
| Timeline Cap | `max_month <= max_months` | Schedule exceeds `pack_config.max_months` (default 36) |
| Budget Table Sum | `sum(line_items) == Total` | Line items fail to sum to the declared `Total` / `Toplam` row |
| Config Parity | `table_total == config_total` | Markdown budget table diverges from `pack_config.budget.total` |
| Funder Cap | `total <= max_amount` | Budget exceeds `pack_config.budget.max_amount` |
| Excluded Items | Zero positive excluded items | Non-zero amount in any excluded category |

## 3. High-Signal Risk Matrix Guidelines

- Specify **failure trigger** (quantitative threshold), **impact severity**, and **Plan B fallback** that still delivers the primary scientific objectives.
- Avoid generic filler risks (e.g., "schedule delay -> work harder"); tie every risk to a specific Work Package (`WP1`, `WP2`, `WP3`).
