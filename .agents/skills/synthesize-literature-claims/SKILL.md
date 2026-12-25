---
name: synthesize-literature-claims
description: Pull fast top-40 candidate evidence via `ri index query` / `ri search`, execute cross-lingual (TR↔EN) semantic reranking, build and analyze an Argument & Contradiction Knowledge Graph (`ri synthesis validate` / `ri synthesis render` / `ri synthesis analyze` — Brandes centrality, Support PageRank, `contested_index`, Retraction SPOF blast radius), register atomic claims (`ri claim add`), and cross-check 4-class citation polarity via `fast`-tier `semantic-auditor` (`ri audit prepare-citation-context` / `ri audit record-citation-context`). Use when writing a literature synthesis, mapping contradictions, or proving gaps.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.3.0"
  gates: "CG3_EVIDENCE_LINKED,CG4_CLAIMS_AUDITED"
---

# Synthesize Literature, Analyze Graph Vulnerability & Audit Citation Polarity

Combine **Layer 0** incremental lexical BM25 recall, graph validation/analytics, and 5-hop living surveillance (`ri index query`, `ri claim add`, `ri synthesis validate`, `ri synthesis analyze`, `ri check living-watch`), **Layer 1** isolated `fast`-tier 4-class citation-polarity cross-checking (`semantic-auditor`), and **Layer 2** cross-lingual semantic reranking & contradiction synthesis — delivering high-rigor synthesis with **zero vector DB overhead**.

## When to Use

- Synthesizing 3+ verified studies from `knowledge/evidence.jsonl` into thematic comparisons, contradiction explanations, and evidence-backed research gaps.
- Retrieving semantically relevant evidence across Turkish and English concepts without heavy embedding pipelines.
- Persisting and structurally auditing a fail-closed, ID-verified Argument & Contradiction Graph (`knowledge/synthesis_graph.json`), Markdown Contradiction Matrix + Mermaid diagram, and quantitative graph analytics (`ri synthesis analyze`: Brandes betweenness centrality, Support PageRank, `contested_index`, frustrated signed triangles, and proactive Retraction SPOF blast-radius leaderboard).
- Auditing prose citation polarity (`supporting` | `contrasting` | `method_borrowed` | `background`) against `knowledge/synthesis_graph.json` and registering atomic `ClaimRecord` entries (`knowledge/claims.jsonl`).

## Step-by-Step Procedure

1. **Pull Wide Top-40 Candidates & Run Host-Agent Semantic Reranking (Zero Vector DB):**
   Retrieve a broad fast lexical candidate pool using deterministic Turkish-folded BM25 (`ri index query` auto-rebuilds `.research/index.db`) or in-memory search (`ri search`):
   ```powershell
   ri index query "<concept or method>" --kind evidence --limit 40 --json
   ri search "<turkish or english synonym>" --kind evidence --limit 40 --json
   ```
   - For bilingual workspaces (`locale: "tr"`), run paired Turkish and English lexical queries and union the candidate `evidence_id` pool (plus `ri evidence list --json` when total units <= 80).
   - **Host-Agent Semantic Reranking Pass:** Inspect the top-40 compact hits (`evidence_id`, `source_id`, `evidence_tier`, `kind`, `verbatim_quote`, `structured_values`) and rerank semantically against the active Research Question — bridging TR↔EN conceptual equivalents (e.g., *yapı geçerliği* <-> *construct validity*, *alan kayması* <-> *domain shift*), promoting high-`rcs_relevance_score` `L1_FULLTEXT_SPAN` units and `kind: "limitation"` caveats, and dropping lexical false positives.
   - *(Optional scale note: `--extra semantic` `sqlite-vec` hybrid RRF exists only for corpora exceeding >2,000 docs; Host-Agent reranking over top-40 FTS5 hits is faster, cross-lingual, and zero-dependency for standard studies.)*

2. **Cluster by Theme & Build the Argument & Contradiction Graph (Layer 2 Synthesis):**
   Organize reranked evidence by thematic axis (never paper-by-paper summaries) and explicitly map relationships between claims/evidence units:
   - **`SUPPORTS`:** Independent replication or convergent direction across studies.
   - **`CONTRADICTS`:** Opposing effect direction, null vs. significant finding, or conflicting benchmark ranking — MUST explain **why** the studies disagree using a concrete `difference_axis` (`sample`, `method`, `instrument`, `geography`, `time_period`, `definition`, or `other`).
   - **`QUALIFIES`:** Boundary condition, moderator, subgroup constraint, or hidden methodological flaw (`kind: "limitation"`) that narrows a claim's scope.
   - **`EXTENDS`:** Generalizes or adapts a prior method/finding to a new task, population, or language.
   - **Evidence-Backed Research Gaps:** Formulate prioritized gaps (`high` / `medium` / `low`) strictly linked to real `supporting_evidence_ids` — never write unsupported *"not enough studies exist"* filler.

3. **Register Atomic Claims Linked to Verified Evidence (`knowledge/claims.jsonl`):**
   Write UTF-8 JSON to `.research/tmp/claims_batch.json` where every `ClaimRecord` states one falsifiable proposition, cites >=1 existing `evidence_id` (orphan claims fail closed!), and respects tier ceilings (`L2_ABSTRACT_ONLY` -> abstract scope only; `L3_METADATA_CITED` -> bibliographic attribution only). Commit deterministically:
   ```powershell
   ri claim add --input .research/tmp/claims_batch.json --json
   ri claim list --unverified --json
   ```

4. **Validate, Persist, Render & Analyze the Synthesis Graph + Check Living Impact (Layer 0):**
   Write `.research/tmp/synthesis_graph.json` linking verified `claim_id` / `evidence_id` nodes (`themes`, `edges`, `gaps`) and run the fail-closed Python graph validator, Markdown/Mermaid renderer, structural graph analytics, and 5-hop living surveillance check:
   ```powershell
   ri synthesis validate --input .research/tmp/synthesis_graph.json --out knowledge/synthesis/contradiction-matrix.md --json
   ri synthesis render --out knowledge/synthesis/contradiction-matrix.md --locale bilingual --json
   ri synthesis analyze --top 10 --json
   ri check living-watch --json
   ```
   - Layer 0 verifies EVERY referenced `evidence_id` and `claim_id` against `knowledge/evidence.jsonl` and `knowledge/claims.jsonl`, saves `knowledge/synthesis_graph.json`, and writes the Contradiction & Gap Report + HTML-free Mermaid `flowchart LR` diagram.
   - `ri synthesis analyze [--input FILE] [--stdin] [--top N]` computes deterministic pure-Python graph analytics over the persisted (or ad-hoc) graph: **Brandes Betweenness Centrality** (undirected bridge & directed flow bottlenecks), **Support PageRank** (power iteration over `SUPPORTS`/`EXTENDS` edges), **`contested_index`** (global & node-level `CONTRADICTS` ratio plus signed-graph frustrated-triangle warnings `UNRESOLVED_TRANSITIVE_CONFLICT` when `A -> B -> C` while `A CONTRADICTS C`), and a proactive **Retraction SPOF Blast-Radius Leaderboard** simulating single-source retraction through `evidence -> claims -> SUPPORTS/EXTENDS` chains.
   - Confirm via `ri check living-watch --json` that no graph edge, theme, or gap rests on a newly retracted/corrupted source, and strengthen high-blast-radius SPOF claims with independent verified sources before manuscript handoff.

5. **Cross-Check Citation Polarity via `fast`-Tier `semantic-auditor` & OpenScholar Self-Feedback:**
   Once synthesis prose is drafted, verify that in-text citation framing matches `knowledge/synthesis_graph.json`:
   ```powershell
   ri audit prepare-citation-context --json
   ```
   - Delegate the SHA-256 tamper-sealed packet (`.research/citation_context/<batch_id>.json`, wrapping `±1` sentence windows in `<untrusted_source_excerpt>`) to an isolated **`fast`-tier `semantic-auditor` subagent** (`haiku` / `flash` / `low` reasoning effort) to assign 4-class labels (`supporting` | `contrasting` | `method_borrowed` | `background`) in `.research/citation_context/<batch_id>.labels.json`, then commit deterministically:
     ```powershell
     ri audit record-citation-context --input .research/citation_context/<batch_id>.labels.json --strict --json
     ```
   - Remediate `ONE_SIDED_SYNTHESIS` (when `knowledge/synthesis_graph.json` contains `CONTRADICTS` edges without any `contrasting` citations in prose), `CITATION_POLARITY_CONFLICT` (`exit_code=4` under `--strict` when a contradicting study is cited as `supporting`), and `METHOD_BORROWED_WITHOUT_FULLTEXT` on `L2`/`L3` sources.
   - Finish with one **OpenScholar Self-Feedback Pass** (counter-evidence fairness, causal-vs-associative verb calibration, 100% claim/catalog attribution), then hand claims off to **`audit-and-review-research`** (`CG4_CLAIMS_AUDITED`) and thematic sections to **`write-and-publish-manuscript`**.

## Fail-Closed Guardrails

- **Zero orphan claims, zero fabricated graph IDs & zero polarity spin:** `ri claim add`, `ri synthesis validate`, `ri synthesis analyze`, and `ri audit record-citation-context --strict` fail closed on unknown IDs, retracted references, tampered packets, or `CITATION_POLARITY_CONFLICT`.
- **Reconcile Transitive Conflicts & SPOF Fragility:** Address `UNRESOLVED_TRANSITIVE_CONFLICT` frustrated triangles from `ri synthesis analyze` with explicit `QUALIFIES` scope caveats and flag single-source Retraction SPOF bottlenecks before peer review.
- **Zero overreach from `L2`/`L3`:** Never extrapolate methodological protocols (`method_borrowed`), causal effects, or subgroup parameters from `L2_ABSTRACT_ONLY` or `L3_METADATA_CITED` entries.
- **No "first/unique" exaggeration:** Replace *"world's first"* with bounded phrasing (*"within the reviewed corpus (N=...)"* / *"incelenen literatür kapsamında"*).

## Progressive Disclosure

Read `references/synthesis-patterns.md` for the Host-Agent Semantic Reranking rubric, contradiction `difference_axis` taxonomy, `SynthesisGraph` JSON schema example, gap-argument templates (TR/EN), and OpenScholar self-feedback criteria.
