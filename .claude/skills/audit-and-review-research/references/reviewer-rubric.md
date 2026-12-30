# 3-Persona Adversarial Peer-Review Panel & Meta-Editor Rubric

Simulate a rigorous, zero-politeness-inflation grant panel or journal peer review by splitting evaluation across **three isolated adversarial personas in parallel** (`method-reviewer` role in read-only CLI mode), followed by a **Meta-Editor Synthesis** that resolves conflicts and outputs a concrete Prioritized Revision Plan.

## 1. Three Parallel Adversarial Personas (Isolated Host Subagents)

Launch all three personas concurrently with read-only access to the workspace deliverables, `knowledge/` stores, and `ri check` JSON outputs (NEVER feed persuasive drafting chat history):

| Persona | Core Adversarial Mandate | Primary Artifacts & Signals Inspected |
| :--- | :--- | :--- |
| **Persona A — Methodology & Statistics Skeptic** | Try to reject on design validity, *a priori* power, controls/baselines, data leakage, test assumptions, missing CIs/effect sizes, prevalence-paradox reliability (`pabak`/`gwet_ac1`), meta-analysis bias/heterogeneity (`ri stats meta`), all 19 forensic `stats-integrity` checks (incl. DEBIT, Bhatia-Davis, group-t, ANCHOR, tortured phrases, duplicate stats, SPRITE/`--exact-sprite`, Carlisle-Stouffer, PORT, `group_f`, `regression_table`, `contingency_2x2`, `z_curve`), INSPECT-SR/RoB/GRADE rigor, or unrealistic Plan B / budget-timeline feasibility. | Methods section, `RESEARCH_PLAN.md`, `analysis/`, `ri stats` & `ri stats meta` outputs, `ri check stats-integrity`, `ri appraisal list\|grade`, `ri screen stats`, `knowledge/evidence.jsonl` (`method_detail`, `sample_info`), Work Packages / Plan B. |
| **Persona B — Domain Originality & Contribution Referee** | Try to reject on unproved literature gap, incrementalism, single-source Retraction SPOF fragility or `UNRESOLVED_TRANSITIVE_CONFLICT` frustrated triangles, one-sided synthesis (`ONE_SIDED_SYNTHESIS`, `CITATION_POLARITY_CONFLICT`), missing counter-evidence or Turkish/international anchor studies, non-falsifiable RQs, method-to-result disconnects, or vague broader impact promises. | Introduction/Related Work, `knowledge/synthesis_graph.json`, `ri synthesis analyze`, `knowledge/citation_contexts.jsonl`, `ri check living-watch`, `sources/catalog.json`, RQs/Hypotheses vs. Results/Discussion, Outputs/Impact. |
| **Persona C — Evidence, Ethics & Semantic Critique Skeptic** | Treat `ri check writing` regex lint as a floor ONLY; hunt **Semantic Manuscript Critique** defects (correlation-vs-causation slips, spin/overclaim, buried limitations, journal/jury tone mismatch), `HIJACKED_JOURNAL_SUSPECTED` clone-domain alerts, `METHOD_BORROWED_WITHOUT_FULLTEXT`, `L1`/`L2`/`L3` overreach, Layer B entailment gaps, synthetic leaks, IRB/Etik Kurul & KVKK gaps, RAISE 2025/2026 / ICMJE 2026 / GAIDeT / TÜBİTAK ÜYZ disclosure, and Domain Pack rules. | Full manuscript, `knowledge/claims.jsonl`, `ri verify catalog --offline`, `ri check all`, `ri check claim-drift`, `ri check consistency`, `ri check writing`, `ri check privacy`, `outputs/ai-disclosure.md`, `ri pack check`. |

Each persona returns a compact structured report:
- Deterministic CLI exit codes verified
- Top 3–5 concrete weaknesses (`CRITICAL` / `MAJOR` / `MINOR`) citing exact section/line/`claim_id`/`evidence_id`
- Recommended score (`1–5`) on its assigned criteria + minimal verifiable fix per defect

## 2. Evaluation Dimensions & Weights

| Criterion | Generic Academic Weight | TÜBİTAK 2209-A Weight (`rules/2209a-2026.json`) | Lead Persona |
| :--- | :---: | :---: | :--- |
| **1. Scientific Quality & Originality** | 35% | 35% | Persona B + Persona C |
| **2. Methodology & Rigor** | 25% | 25% | Persona A |
| **3. Feasibility & Project Management** | 20% | 20% | Persona A + Persona C |
| **4. Broader Impact & Outputs** | 20% | 20% | Persona B |

## 3. Scoring Scale (Per Criterion: 1–5)

- **5 — Excellent:** Ready for funding/acceptance; minor copy-edits at most.
- **4 — Good:** Solid design with small, clearly addressable clarifications.
- **3 — Borderline:** Notable methodological, semantic-grounding, or feasibility gaps creating real rejection risk.
- **2 — Weak:** Major structural defects (unproved gap, unmeasurable thresholds, missing controls, severe causal overclaim or spin).
- **1 — Reject:** Fundamental scientific, ethical, integrity (`CG1`–`CG5` fail), or eligibility failure.

## 4. Meta-Editor Synthesis Deliverable (Required Output Format)

The lead agent acts as **Meta-Editor** to synthesize Personas A, B, and C:

1. **Overall Decision:** `ACCEPT / FUNDABLE`, `MAJOR REVISION REQUIRED`, or `HIGH REJECTION RISK` (any failing `CG1`–`CG5` gate forces at least `MAJOR REVISION REQUIRED` / `BLOCKED`).
2. **Unified Criterion Score Table:** Criterion, weight, reconciled score (`1–5`), weighted contribution, and concise evidence-grounded rationale (flagging any persona disagreement resolved via CLI exit codes or `evidence_id`).
3. **Top 5 Highest Rejection Risks (Ranked P0 -> P4):**
   - Exact location (section / line / `claim_id` / table) & originating persona(s)
   - Concrete reason a skeptical panelist/referee will penalize or desk-reject
   - Minimal verifiable fix
4. **Prioritized Revision Plan:**
   - **P0 — Mandatory Blockers (Fix Before Anything Else):** Failing gates (`CG1`–`CG5`), `CONTRADICTED`/`OVERREACH` claims, causal/spin errors, ethics/KVKK or Pack rule failures.
   - **P1 — Major Scientific & Semantic Revisions:** Sample/power justification, baseline/control gaps, contradiction/limitation integration, method-to-result alignment.
   - **P2 — Polish & Venue Tone:** Table/figure formatting, prose tightening, final `ri check writing <manuscript.md> --strict` + `ri check all --strict` verification.
5. **Likely Panel / Referee Questions (3–5 sharp questions)** for the research team to rehearse before advisor review or submission.
