# Academic English Style, IMRaD Cohesion & Semantic Critique Guide (`locale: "en"`)

## 1. Three-Tier Writing & Provenance Quality Gate (Layer 0 Floor + Layer 1 Semantic Triage + Layer 2 Critique)

Writing quality is audited across **three coordinated layers**: **Layer 0** deterministic checks (`ri check writing <file.md> --lang en --strict --json`, `ri check claim-drift`, `ri check stats-integrity`) form a fast mechanical floor only — passing regex lint NEVER certifies scientific writing quality; **Layer 1** isolated `fast`-tier `semantic-auditor` triages drift packets and 4-class citation contexts; and **Layer 2** executes the Host Agent's **5-Axis Semantic Manuscript Critique**:

| Semantic Failure Mode | Typical Defect Missed by Regex Lint | Required Remediation |
| :--- | :--- | :--- |
| **1. Correlation-vs-Causation Slip** | Cross-sectional or observational results phrased as *"X drives Y"*, *"X improves Y"*, or *"proves effectiveness"* | Calibrate epistemic verbs to design: *"associated with"*, *"correlated with"*, *"predicted"*; reserve causal verbs for randomized/controlled designs |
| **2. Spin & Overclaim** | Burying a null primary endpoint while hyping an exploratory subgroup; extrapolating a small-`N` pilot; citing `L2_ABSTRACT_ONLY` / `L3_METADATA_CITED` as inspected full text | Report primary outcomes with 95% CIs upfront; bound novelty claims (*"within the reviewed corpus (N=...)"*) and respect `L1`/`L2`/`L3` tier ceilings |
| **3. Method-to-Result Gap** | Metrics, subgroups, or tests appear in Results without prior specification in Methods, or an RQ/hypothesis in Introduction vanishes in Results/Discussion | Verify a strict 1:1 traceability map: RQ/Hypothesis -> Methods protocol -> Results table/CI -> Discussion conclusion |
| **4. Missing or Buried Limitations** | Omitting single-site bias, sample-size/power limits, unadjusted confounders, data-split caveats, or `L2` abstract-only citations | Dedicate an explicit, candid **Limitations** subsection in Discussion before concluding implications |
| **5. Journal / Jury Tone Calibration** | Promotional hype, colloquial contractions, defensive qualifiers, or mixing proposal future tense with completed past tense | Maintain concise, verifiable register matched to target venue/funder; keep prospective objectives (future/present) distinct from measured results (past) |

## 2. Mechanical Floor Patterns (`writing-en.json`)

- **Promotional hype:** Remove *"groundbreaking"*, *"unprecedented"*, *"revolutionary"*, *"world-first"*, or unqualified *"novel"* unless backed by bounded corpus evidence.
- **Vague fillers:** Replace *"various methods"*, *"appropriate statistical tests"*, *"promising results"* with exact instrument names, test names (e.g., Wilson CI, paired McNemar, Holm-Bonferroni), sample sizes, and confidence intervals.

## 3. Numbers, Units, and Statistical Notation

- Use period decimal separators (`0.87`, `p = 0.012`), trailing percent signs (`95% CI [0.81, 0.92]`), and SI units with non-breaking spaces (`12 ms`, `300 dpi`).
- Report exact p-values to three decimal places (or `p < 0.001`) alongside effect sizes, uncertainty intervals, and sample counts (`n = ...`).

## 4. IMRaD Structural Cohesion

- **Introduction:** Context -> Verified thematic/contradiction synthesis -> Evidence-backed gap -> Falsifiable RQs/hypotheses -> Bounded contribution.
- **Methods:** Reproducible protocol (design, participants/data, instruments/baselines, variables, pre-specified statistical tests, ethics/random seeds).
- **Results:** Objective quantitative/qualitative findings tied to numbered tables/figures without speculative commentary.
- **Discussion:** Interpretation calibrated by evidence tier (`L1`/`L2`/`L3`), explicit **Limitations**, comparison with contradicting/supporting literature, and realistic implications.
- **Citation Hygiene:** Run `ri check writing <file.md> --lang en --strict --json` and verify 1:1 citation-to-catalog parity before DOCX/PDF export.
