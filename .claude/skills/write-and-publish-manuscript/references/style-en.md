# Academic English Style and IMRaD Reference (`locale: "en"`)

## Core Academic English Principles

1. **Precision and Claim Calibration:**
   - Match epistemic verbs to study design: observational studies *indicate*, *are associated with*, or *suggest*; randomized/controlled experiments *reduce*, *increase*, or *improve* under specified conditions.
   - Distinguish prospective study objectives (present/future tense) from empirical findings (past tense) and established knowledge (present tense).
2. **Eliminate Promotional Hype and Vague Fillers (`writing-en.json`):**
   - Remove promotional claims: *"groundbreaking"*, *"unprecedented"*, *"revolutionary"*, *"world-first"*, *"novel"* without explicit comparison against verified prior work.
   - Replace vague placeholders (*"various methods"*, *"appropriate statistical tests"*, *"promising results"*) with exact instrument names, test names, sample sizes, and confidence intervals.
3. **Numbers, Units, and Statistical Notation:**
   - Use period decimal separators (`0.87`, `p = 0.012`), trailing percent signs (`95% CI [0.81, 0.92]`), and SI units with non-breaking spaces (`12 ms`, `300 dpi`).
   - Report exact p-values to three decimal places (or `p < 0.001`) alongside effect sizes and sample counts (`n = ...`).
4. **IMRaD Cohesion and Conciseness:**
   - **Introduction:** Context -> Verified prior work synthesis -> Specific gap -> Research questions/hypotheses -> Concrete contribution.
   - **Methods:** Reproducible protocol (design, participants/data, instruments/baselines, variables, pre-specified statistical tests, ethics/random seeds).
   - **Results:** Objective quantitative/qualitative findings tied to tables/figures without speculative commentary.
   - **Discussion:** Interpretation bounded by evidence tier (`L1`/`L2`/`L3`), explicit **Limitations**, comparison with prior literature, and realistic implications.
5. **Citation Hygiene:**
   - Run `uv run ri check writing <file.md> --lang en --strict --json` and verify 1:1 citation-to-catalog parity before export.
