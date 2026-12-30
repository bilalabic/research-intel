# 60-Second Guide: Zero-Python Declarative Custom Domain Packs

Create a custom Domain Pack for your lab, thesis committee, journal, or internal funding template **purely in JSON** — with zero custom Python execution, full ReDoS safety, and fail-closed `ri pack check --strict` integration into `CG5_PACK_VALIDATED`.

---

## 1. Where Custom Packs Live & Discovery Precedence

`research-intel` discovers Domain Packs deterministically from highest to lowest precedence (first matching `pack_id` wins; symlinks are forbidden everywhere):

1. **Workspace-local:** `<workspace>/.research/packs/<pack_id>/` *(highest priority — project-specific rules)*
2. **User-global:** `~/.research-intel/packs/<pack_id>/` *(shared across all your local workspaces)*
3. **Environment override (`RESEARCH_INTEL_PACKS_DIR`) / Built-in `packs/`:** If `RESEARCH_INTEL_PACKS_DIR` is set, it overrides the default built-in `packs/` root; otherwise bundled built-in packs (`tubitak-2209a`, `literature-review`, `journal-article`, `thesis`, `grant-proposal`) are used.

---

## 2. Create Your Pack in 60 Seconds

### Step 1 — Write `rules/my-rules.json`

Create `<workspace>/.research/packs/my-lab-pack/rules/my-rules.json`:

```json
{
  "document_candidates": [
    "outputs/drafts/lab-report.md"
  ],
  "require_document": true,
  "require_document_stages": ["final"],
  "required_sections": [
    {
      "id": "abstract",
      "aliases": ["abstract", "ozet"],
      "min_words": 50,
      "max_words": 300,
      "severity": "error"
    },
    {
      "id": "methods",
      "aliases": ["methods", "methodology", "yontem"],
      "min_chars": 200,
      "severity": "error"
    },
    {
      "id": "results",
      "aliases": ["results", "bulgular"],
      "min_words": 80,
      "stages": ["final"],
      "severity": "error"
    }
  ],
  "word_bounds": {
    "document": {
      "min_words": 300,
      "max_words": 6000,
      "stages": ["final"]
    },
    "abstract": {
      "aliases": ["abstract", "ozet"],
      "min_words": 50,
      "max_words": 300
    }
  },
  "forbidden_patterns": [
    {
      "id": "no-todo",
      "pattern": "\\b(?:TODO|TBD|FIXME)\\b",
      "message": "Unresolved TODO/TBD markers are forbidden in submission drafts.",
      "severity": "error"
    },
    {
      "id": "no-unapproved-brand",
      "pattern": "\\bChatGPT\\b",
      "case_insensitive": true,
      "section": "methods",
      "message": "Use generic methodology terms instead of consumer product names in Methods.",
      "severity": "warning"
    }
  ],
  "required_patterns": [
    {
      "id": "ethics-protocol-id",
      "pattern": "IRB-\\d{4}-\\d{2,4}",
      "min_matches": 1,
      "stages": ["final"],
      "message": "Final lab reports must cite an IRB approval code (e.g., IRB-2026-042)."
    }
  ],
  "placeholders": [
    "INSERT_VALUE",
    "XXXX"
  ],
  "table_checks": [
    {
      "id": "work-package-weights",
      "section": "schedule",
      "section_aliases": ["work plan", "calisma takvimi"],
      "required": true,
      "min_rows": 2,
      "required_columns": [["work package", "wp", "is paketi"], ["weight", "katki", "%"]],
      "non_empty_columns": [["work package", "wp", "is paketi"]],
      "sum_column": ["weight", "katki", "%"],
      "sum_target": 100.0,
      "sum_tolerance": 0.01,
      "stages": ["final"]
    },
    {
      "id": "budget-reconciliation",
      "section": "budget",
      "section_aliases": ["butce"],
      "required": false,
      "min_rows": 1,
      "required_columns": [["item", "kalem"], ["cost", "tutar"]],
      "sum_column": ["cost", "tutar"],
      "sum_equals_total_row": true,
      "total_row_labels": ["total", "toplam", "genel toplam"]
    }
  ],
  "min_verified_sources": {
    "count": 5,
    "l1_min": 2,
    "require_doi": true,
    "reject_blocked": true,
    "stages": ["final"]
  }
}
```

### Step 2 — Compute the SHA-256 of `rules/my-rules.json`

```bash
# Linux / macOS
sha256sum .research/packs/my-lab-pack/rules/my-rules.json

# Windows PowerShell
(Get-FileHash .research/packs/my-lab-pack/rules/my-rules.json -Algorithm SHA256).Hash.ToLower()
```

### Step 3 — Write `pack.json`

Create `<workspace>/.research/packs/my-lab-pack/pack.json` (paste your real 64-hex SHA-256 into `rules_catalog[0].sha256`).

> **Required Entry Point:** Custom declarative packs MUST declare `"entry_point": "research_intel.packs.declarative:validate_declarative_pack"`. Arbitrary user Python entry points are rejected fail-closed (`ALLOWED_VALIDATOR_ENTRY_POINTS`).

```json
{
  "schema_version": "2.0.0",
  "pack_id": "my-lab-pack",
  "display_name": "My Lab Report Pack",
  "version": "1.0.0",
  "engine_compat": ">=2.3.0",
  "supported_locales": ["en", "tr"],
  "default_rules": "rules/my-rules.json",
  "rules_catalog": [
    {
      "id": "my-rules",
      "path": "rules/my-rules.json",
      "sha256": "<64-hex-sha256-of-rules/my-rules.json>"
    }
  ],
  "workflow_stages": {
    "mode": "linear",
    "stages": [
      {
        "id": "draft",
        "title": "Working Draft",
        "required_capability_gates": ["CG1_WORKSPACE_VALID"]
      },
      {
        "id": "final",
        "title": "Final Submission",
        "required_capability_gates": [
          "CG1_WORKSPACE_VALID",
          "CG2_SOURCES_VERIFIED",
          "CG5_PACK_VALIDATED"
        ]
      }
    ]
  },
  "validators": [
    {
      "id": "declarative-rules",
      "entry_point": "research_intel.packs.declarative:validate_declarative_pack",
      "gate": "CG5_PACK_VALIDATED",
      "fail_closed": true
    }
  ],
  "disclosure_policy": {
    "required": true,
    "default_format": "generic"
  }
}
```

### Step 4 — Validate, Enable & Check

```bash
# 1. Confirm discovery and precedence
ri pack list --workspace ./my-study --json

# 2. Validate pack.json against specs/schemas/pack.schema.json + SHA-256 + allowlisted entry point
ri pack validate my-lab-pack --workspace ./my-study --json

# 3. Enable the custom pack in workspace.json
ri pack enable my-lab-pack --workspace ./my-study --json

# 4. Run fail-closed declarative checks for a stage
ri pack check --stage final --strict --workspace ./my-study --json
```

---

## 3. Declarative Rule Blocks Reference (`DeclarativePackRules`)

All rule blocks are validated strictly by Pydantic (`src/research_intel/packs/declarative.py`). HTML comments (`<!-- ... -->`) and fenced code blocks are automatically stripped before word/pattern scanning so code snippets never trigger false positives.

| Rule Block | Type | What It Checks |
| :--- | :--- | :--- |
| `document_candidates` | `list[str]` | Ordered workspace-relative Markdown paths to inspect (falls back to `outputs/drafts/*.md` or `outputs/*.md`, skipping generated reports) |
| `require_document` / `require_document_stages` | `bool` / `list[str]` | Fails closed when no candidate draft document exists (optionally restricted to specific stages) |
| `required_sections` | `list[object]` | Turkish/English folded heading matching with `aliases`, child subsection aggregation, `min_chars`, `max_chars`, `min_words`, `max_words`, `stages`, `severity` (`error` \| `warning`) |
| `word_bounds` | `object` | Whole-document (`"document"`) and/or per-section (`"sections"` or top-level section keys) `min_words` / `max_words` bounds |
| `forbidden_patterns` | `list[str \| object]` | ReDoS-bounded regex patterns disallowed in prose (`pattern`, `case_insensitive`, `section`, `section_aliases`, `max_matches`, `stages`, `message`, `severity`) |
| `required_patterns` | `list[str \| object]` | ReDoS-bounded regex patterns that must match at least `min_matches` times (e.g., ethics/IRB IDs, grant codes, data availability statements) |
| `placeholders` | `list[str]` | Literal placeholder tokens (e.g., `"TBD"`, `"INSERT_VALUE"`) forbidden outside comments and code fences |
| `table_checks` | `list[object]` | Pipe-table validation inside a section: `required`, `min_rows`, `max_rows`, word-bounded `required_columns` & `non_empty_columns` (supporting TR/EN alias lists), locale-aware numeric `sum_column` against `sum_target` (`± sum_tolerance`), or `sum_equals_total_row` against `total_row_labels` |
| `min_verified_sources` | `int \| object` | Audits `sources/catalog.json` for minimum verified `count`, minimum `L1_FULLTEXT_SPAN` count (`l1_min`), `require_doi`, and `reject_blocked` (blocks `UNVERIFIED_BLOCKED` / `RETRACTED_BLOCKED`) |

---

## 4. Built-In Security & ReDoS Limits

To ensure untrusted or complex JSON packs can never cause denial-of-service or path escape:

- **Zero user Python execution:** Only `ALLOWED_VALIDATOR_ENTRY_POINTS` are importable (`research_intel.packs.declarative:validate_declarative_pack` for custom packs).
- **Zero symlinks:** Symlinked pack directories, `pack.json`, `rules/*.json`, or workspace `.research/packs/` fail closed (`PathEscapeError`).
- **Static ReDoS Rejection (`compile_safe_regex`):** Rejects patterns `> 256` chars, nesting `> 8`, brace repeats `> 200`, `> 2` unbounded quantifiers, consecutive unbounded quantifiers, nested quantified groups, quantified alternations, and regex backreferences.
- **Schema Verification:** `pack.json` is validated strictly against [`specs/schemas/pack.schema.json`](../../specs/schemas/pack.schema.json) (`extra="forbid"`).
