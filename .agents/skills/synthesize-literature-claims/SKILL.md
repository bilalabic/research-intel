---
name: synthesize-literature-claims
description: Pull fast top-40 candidate evidence via `ri index query` / `ri search`, execute Host-Agent cross-lingual (TR↔EN) semantic reranking with zero vector DB overhead, build an Argument & Contradiction Knowledge Graph (`SUPPORTS`/`CONTRADICTS`/`QUALIFIES`/`EXTENDS` + evidence-backed gaps persisted via `ri synthesis validate` / `ri synthesis render`), and register atomic evidence-linked claims (`ri claim add`) ready for Layer B entailment. Use when writing a literature synthesis, mapping study contradictions, or proving prior-work gaps.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.0.0"
  gates: "CG3_EVIDENCE_LINKED,CG4_CLAIMS_AUDITED"
---

# Synthesize Literature, Rerank Semantically & Map Contradictions

Combine fast deterministic lexical candidate recall (`ri index query` / `ri search`) with **Host-Agent Cross-Lingual Semantic Reranking**, **Argument & Contradiction Mapping** (`ri synthesis validate` / `ri synthesis render`), and atomic evidence-linked `ClaimRecord` registration (`ri claim add`) — delivering deep cognitive synthesis with **zero vector DB overhead**.

## When to Use

- Synthesizing 3+ verified studies from `knowledge/evidence.jsonl` into thematic comparisons, contradiction explanations, and evidence-backed research gaps.
- Retrieving semantically relevant evidence across Turkish and English concepts without installing heavy embedding pipelines.
- Persisting a fail-closed, ID-verified Argument & Contradiction Graph (`knowledge/synthesis_graph.json`) and Markdown Contradiction Matrix + Mermaid diagram.
- Registering atomic `ClaimRecord` entries (`knowledge/claims.jsonl`) with zero orphan claims prior to Layer B entailment auditing.

## Step-by-Step Procedure

1. **Pull Wide Top-40 Candidates & Run Host-Agent Semantic Reranking (Zero Vector DB):**
   Retrieve a broad fast lexical candidate pool using deterministic Turkish-folded BM25 (`ri index query` auto-rebuilds `.research/index.db`) or in-memory search (`ri search`):
   ```powershell
   uv run ri index query "<concept or method>" --kind evidence --limit 40 --json
   uv run ri search "<turkish or english synonym>" --kind evidence --limit 40 --json
   ```
   - For bilingual workspaces (`locale: "tr"`), run paired Turkish and English lexical queries and union the candidate `evidence_id` pool (plus `uv run ri evidence list --json` when total units <= 80).
   - **Host-Agent Semantic Reranking Pass:** Inspect the top-40 compact hits (`evidence_id`, `source_id`, `evidence_tier`, `kind`, `verbatim_quote`, `structured_values`) and rerank them semantically against the active Research Question — bridging TR↔EN conceptual equivalents (e.g., *yapı geçerliği* <-> *construct validity*, *alan kayması* <-> *domain shift*), promoting high-`rcs_relevance_score` `L1_FULLTEXT_SPAN` units and `kind: "limitation"` caveats, and dropping lexical false positives.
   - *(Optional scale note: `--extra semantic` `sqlite-vec` hybrid RRF exists only for corpora exceeding >2,000 docs; Host-Agent reranking over top-40 FTS5 hits is faster, cross-lingual, and zero-dependency for standard studies.)*

2. **Cluster by Theme & Build the Argument & Contradiction Graph:**
   Organize reranked evidence by thematic axis (never paper-by-paper summaries) and explicitly map relationships between claims/evidence units:
   - **`SUPPORTS`:** Independent replication or convergent direction across studies.
   - **`CONTRADICTS`:** Opposing effect direction, null vs. significant finding, or conflicting benchmark ranking — MUST explain **why** the studies disagree using a concrete `difference_axis` (`sample`, `method`, `instrument`, `geography`, `time_period`, `definition`, or `other`).
   - **`QUALIFIES`:** Boundary condition, moderator, subgroup constraint, or hidden methodological flaw (`kind: "limitation"`) that narrows a claim's scope.
   - **`EXTENDS`:** Generalizes or adapts a prior method/finding to a new task, population, or language.
   - **Evidence-Backed Research Gaps:** Formulate prioritized gaps (`high` / `medium` / `low`) strictly linked to real `supporting_evidence_ids` — never write unsupported *"not enough studies exist"* filler.

3. **Register Atomic Claims Linked to Verified Evidence (`knowledge/claims.jsonl`):**
   Write UTF-8 JSON to `.research/tmp/claims_batch.json` where every `ClaimRecord` states one falsifiable proposition, cites >=1 existing `evidence_id` (orphan claims fail closed!), and respects tier ceilings (`L2_ABSTRACT_ONLY` -> abstract scope only; `L3_METADATA_CITED` -> bibliographic attribution only). Commit deterministically:
   ```powershell
   uv run ri claim add --input .research/tmp/claims_batch.json --json
   uv run ri claim list --unverified --json
   ```

4. **Validate, Persist & Render the Synthesis Graph Deterministically:**
   Write `.research/tmp/synthesis_graph.json` linking verified `claim_id` / `evidence_id` nodes (`themes`, `edges`, `gaps`) and run the fail-closed Python graph validator & Markdown/Mermaid renderer:
   ```powershell
   uv run ri synthesis validate --input .research/tmp/synthesis_graph.json --out knowledge/synthesis/contradiction-matrix.md --json
   uv run ri synthesis render --out knowledge/synthesis/contradiction-matrix.md --locale bilingual --json
   ```
   - Layer 1 deterministically verifies EVERY referenced `evidence_id` and `claim_id` against `knowledge/evidence.jsonl` and `knowledge/claims.jsonl` (failing closed on any fabricated or missing ID!), saves `knowledge/synthesis_graph.json`, logs a scrubbed `ProvenanceEvent`, and writes the Contradiction & Gap Report + HTML-free Mermaid `flowchart LR` diagram.

5. **Run One OpenScholar Self-Feedback Pass & Hand Off to Layer B (`CG4`):**
   Audit `knowledge/synthesis/<topic>.md` and `contradiction-matrix.md`:
   - *Coverage:* Are counter-evidence, `CONTRADICTS`/`QUALIFIES` edges, and hidden methodological flaws represented fairly?
   - *Calibration:* Do verbs match study design (`associated with / ilişkili` vs. `reduced / azalttı`) and evidence tier (`L1`/`L2`/`L3`)?
   - *Attribution:* Does every factual claim trace to `knowledge/claims.jsonl` and `sources/catalog.json`?
   Hand off all newly registered claims immediately to **`audit-and-review-research`** (`ri audit prepare-entailment` -> isolated `evidence-verifier` -> `ri audit record-entailment`) to satisfy `CG4_CLAIMS_AUDITED`, and verified thematic sections to **`write-and-publish-manuscript`**.

## Fail-Closed Guardrails

- **Zero orphan claims & zero fabricated graph IDs:** Both `ri claim add` and `ri synthesis validate` reject unknown/fabricated `evidence_id` or `claim_id` values fail-closed.
- **Zero overreach from `L2`/`L3`:** Never extrapolate methodological protocols, causal effects, or subgroup parameters from `L2_ABSTRACT_ONLY` or `L3_METADATA_CITED` entries.
- **No "first/unique" exaggeration:** Replace *"world's first"* with bounded phrasing (*"within the reviewed corpus (N=...)"* / *"incelenen literatür kapsamında"*).

## Progressive Disclosure

Read `references/synthesis-patterns.md` for the Host-Agent Semantic Reranking rubric, contradiction `difference_axis` taxonomy, `SynthesisGraph` JSON schema example, gap-argument templates (TR/EN), and OpenScholar self-feedback criteria.
