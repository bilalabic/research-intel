---
name: synthesize-literature-claims
description: Retrieve evidence via `ri index query` / `ri search`, rerank TR↔EN, validate/analyze Argument & Contradiction Graphs (`ri synthesis analyze`, SPOF), register atomic claims, and audit 4-class citation polarity (`semantic-auditor`). Use for literature synthesis or gap proofs.
license: MIT
compatibility: Works on Claude Code, OpenAI Codex, and Google Antigravity with uv and Python >=3.11.
metadata:
  layer: core
  version: "2.3.0"
  gates: "CG3_EVIDENCE_LINKED,CG4_CLAIMS_AUDITED"
---

# Synthesize Literature, Analyze Graph Vulnerability & Audit Citation Polarity

Combine **Layer 0** incremental lexical BM25 / hybrid semantic recall, graph validation/analytics, and 5-hop living surveillance (`ri index query`, `ri claim add`, `ri synthesis validate`, `ri synthesis analyze`, `ri check living-watch`), **Layer 1** isolated `fast`-tier 4-class citation-polarity cross-checking (`semantic-auditor`), and **Layer 2** cross-lingual semantic reranking & contradiction synthesis.

## When to Use

- Synthesizing 3+ verified studies from `knowledge/evidence.jsonl` into thematic comparisons, contradiction explanations, and evidence-backed research gaps.
- Retrieving semantically relevant evidence across Turkish and English concepts via lexical BM25, Tier S0 pure-NumPy LSA, or pluggable `Model2Vec`/`FastEmbed` hybrid RRF.
- Persisting and auditing a fail-closed Argument & Contradiction Graph (`knowledge/synthesis_graph.json`), Contradiction Matrix + Mermaid diagram, and quantitative graph/SPOF analytics (`ri synthesis analyze`).
- Auditing prose citation polarity (`supporting` | `contrasting` | `method_borrowed` | `background`) against `knowledge/synthesis_graph.json` and registering atomic `ClaimRecord` entries (`knowledge/claims.jsonl`).

## Step-by-Step Procedure

1. **Pull Wide Top-40 Candidates (Lexical + Optional Semantic) & Run Host-Agent Reranking:**
   Retrieve a broad candidate pool via Turkish-folded SQLite FTS5 BM25 (`ri index query` auto-rebuilds `.research/index.db`) or in-memory search (`ri search`):
   ```powershell
   ri index query "<concept or method>" --kind evidence --limit 40 --json
   ri index query "<concept or method>" --kind all --semantic --tier L1_FULLTEXT_SPAN --limit 40 --json
   ri search "<turkish or english synonym>" --kind evidence --limit 40 --json
   ```
   - **Hybrid Semantic Retrieval (`--semantic`):** Supports zero-dependency Tier S0 pure-NumPy `TruncatedSvdLsaEmbedder` (`.research/lsa_model.npz`) out of the box, plus optional pluggable `Model2VecEmbedder` (`minishlab/potion-multilingual-128M`) or `FastEmbedEmbedder` (`intfloat/multilingual-e5-small`) indexing internal `kind="passage"` chunks alongside `evidence`/`claim`/`source` records with `--tier` and `--include-excluded` filters (details in `references/synthesis-patterns.md`).
   - **Bilingual & Host-Agent Reranking Pass:** For `locale: "tr"`, run paired Turkish and English queries and union candidates (or `ri evidence list --json` when total units <= 80). Rerank top-40 compact hits against `RESEARCH_PLAN.md` RQs — bridging TR↔EN equivalents (*yapı geçerliği* <-> *construct validity*, *alan kayması* <-> *domain shift*), promoting high-`rcs_relevance_score` `L1_FULLTEXT_SPAN` units and `kind: "limitation"` caveats, and dropping false positives.

2. **Cluster by Theme & Build the Argument & Contradiction Graph (Layer 2 Synthesis):**
   Organize reranked evidence by thematic axis (never paper-by-paper summaries) and map explicit relations:
   - **`SUPPORTS`:** Independent replication or convergent direction across studies.
   - **`CONTRADICTS`:** Opposing effect direction, null vs. significant finding, or conflicting ranking — MUST explain **why** studies disagree using a canonical `difference_axis` (`sample`, `method`, `instrument`, `geography`, `time_period`, `definition`, or `other`).
   - **`QUALIFIES`:** Boundary condition, moderator, subgroup constraint, or hidden methodological flaw (`kind: "limitation"`) narrowing a claim's scope.
   - **`EXTENDS`:** Generalizes or adapts a prior method/finding to a new task, population, or language.
   - **Evidence-Backed Research Gaps:** Formulate prioritized gaps (`high` / `medium` / `low`) strictly linked to real `supporting_evidence_ids` — never write unsupported *"not enough studies exist"* filler.

3. **Register Atomic Claims Linked to Verified Evidence (`knowledge/claims.jsonl`):**
   Write UTF-8 JSON to `.research/tmp/claims_batch.json` where every `ClaimRecord` states one falsifiable proposition, cites >=1 existing `evidence_id` (orphan claims fail closed!), and respects tier ceilings (`L2_ABSTRACT_ONLY` -> abstract scope only; `L3_METADATA_CITED` -> bibliographic attribution only). Commit deterministically:
   ```powershell
   ri claim add --input .research/tmp/claims_batch.json --json
   ri claim list --unverified --json
   ```

4. **Validate, Persist, Render & Analyze the Synthesis Graph + Check Living Impact (Layer 0):**
   Write `.research/tmp/synthesis_graph.json` linking verified `claim_id` / `evidence_id` nodes (`themes`, `edges`, `gaps`) and run validation, rendering, structural analytics, and 5-hop living surveillance:
   ```powershell
   ri synthesis validate --input .research/tmp/synthesis_graph.json --out knowledge/synthesis/contradiction-matrix.md --json
   ri synthesis render --out knowledge/synthesis/contradiction-matrix.md --locale bilingual --json
   ri synthesis analyze --top 10 --json
   ri check living-watch --json
   ```
   - Layer 0 verifies EVERY `evidence_id` and `claim_id`, persists `knowledge/synthesis_graph.json`, renders the Contradiction & Gap Report + HTML-free Mermaid `flowchart LR`, and computes **Brandes Betweenness Centrality**, **Support PageRank**, **`contested_index`**, frustrated-triangle warnings (`UNRESOLVED_TRANSITIVE_CONFLICT`), and the **Retraction SPOF Blast-Radius Leaderboard** (formulas and interpretation in `references/synthesis-patterns.md`).
   - Confirm via `ri check living-watch --json` that no graph edge, theme, or gap rests on a retracted/corrupted source, and reinforce high-blast-radius SPOF claims with independent verified sources before manuscript handoff.

5. **Cross-Check Citation Polarity via `fast`-Tier `semantic-auditor` & OpenScholar Self-Feedback:**
   Once synthesis prose is drafted, verify that in-text citation framing matches `knowledge/synthesis_graph.json`:
   ```powershell
   ri audit prepare-citation-context --json
   ```
   - Delegate the SHA-256 tamper-sealed packet (`.research/citation_context/<batch_id>.json`, wrapping `±1` sentence windows in `<untrusted_source_excerpt>`) to an isolated **`fast`-tier `semantic-auditor` subagent** (per canonical tier mapping in `AGENTS.md`) to write `.research/citation_context/<batch_id>.labels.json` (`supporting` | `contrasting` | `method_borrowed` | `background`), then commit sequentially from the lead coordinator:
     ```powershell
     ri audit record-citation-context --input .research/citation_context/<batch_id>.labels.json --strict --json
     ```
   - Remediate `ONE_SIDED_SYNTHESIS`, `CITATION_POLARITY_CONFLICT` (`exit_code=4` under `--strict`), and `METHOD_BORROWED_WITHOUT_FULLTEXT` on `L2`/`L3` sources.
   - Finish with one **OpenScholar Self-Feedback Pass** (counter-evidence fairness, causal-vs-associative verb calibration, 100% claim/catalog attribution), then hand claims off to **`audit-and-review-research`** (`CG4_CLAIMS_AUDITED`) and thematic sections to **`write-and-publish-manuscript`**.

## Fail-Closed Guardrails

- **Zero orphan claims, zero fabricated graph IDs & zero polarity spin:** `ri claim add`, `ri synthesis validate`, `ri synthesis analyze`, and `ri audit record-citation-context --strict` fail closed on unknown IDs, retracted references, tampered packets, or `CITATION_POLARITY_CONFLICT`.
- **Reconcile Transitive Conflicts & SPOF Fragility:** Address `UNRESOLVED_TRANSITIVE_CONFLICT` frustrated triangles from `ri synthesis analyze` with explicit `QUALIFIES` scope caveats and flag single-source Retraction SPOF bottlenecks before peer review.
- **Zero overreach from `L2`/`L3`:** Never extrapolate methodological protocols (`method_borrowed`), causal effects, or subgroup parameters from `L2_ABSTRACT_ONLY` or `L3_METADATA_CITED` entries.
- **No "first/unique" exaggeration:** Replace *"world's first"* with bounded phrasing (*"within the reviewed corpus (N=...)"* / *"incelenen literatür kapsamında"*).

## Progressive Disclosure

Read `references/synthesis-patterns.md` for Layer 0 lexical/semantic retrieval (`TruncatedSvdLsaEmbedder`, `Model2VecEmbedder`, `FastEmbedEmbedder`, `kind="passage"`), Host-Agent Semantic Reranking rubric, contradiction `difference_axis` taxonomy, `SynthesisGraph` JSON schema, `ri synthesis analyze` metrics (Brandes/PageRank/SPOF), 4-class citation context rules, gap templates (TR/EN), and OpenScholar self-feedback criteria.
