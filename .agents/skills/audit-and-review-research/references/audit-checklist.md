# Final Pre-Submission Scientific Audit Checklist

## Part A — Deterministic Machine Floor (Must All Pass `exit_code == 0`)

- [ ] `ri check gates --strict --json`: All 5 gates (`CG1`..`CG5`) report `passed`.
- [ ] `ri verify catalog --strict --json`: Zero `RETRACTED_BLOCKED`, zero `UNVERIFIED_BLOCKED`, zero unresolved `metadata_conflict`.
- [ ] `ri check consistency --json`: Zero cross-document numeric mismatches across semantically mapped sections, zero uncataloged citations, zero unused catalog items in final bibliography, zero `TBD`/`TODO`/`XXX` placeholders, zero `SENTETİK`/`synthetic_demo` leaks in `outputs/`.
- [ ] `ri check writing <doc.md> --strict --json`: Mechanical regex floor clean (`tr` or `en`, zero banned hype/filler patterns). *(Floor ONLY — does NOT substitute for Part B semantic critique!)*
- [ ] `ri check report <doc.docx> --json`: Zero empty required sections, intact `SEQ` figure/table numbering, matching captions and in-text cross-references.
- [ ] `ri check privacy --json`: Zero API keys, Bearer tokens, raw emails, TCKN/PII, or raw prompt dumps in `logs/provenance.jsonl`, `outputs/`, or `.research/cache/`.

## Part B — Semantic Manuscript Critique & Logical Chain Audit (What Regex & Scanners Miss)

1. **Correlation-vs-Causation Integrity:** Every observational, cross-sectional, or correlational claim uses associative phrasing (*"associated with" / "ilişkilidir"*), never causal verbs (*"causes" / "proves" / "kanıtlamaktadır"*).
2. **Zero Spin / Overclaim:** Primary outcomes (including null/negative results) are reported upfront with CIs; exploratory subgroups and small-`N` pilots are explicitly bounded; no unbounded *"world-first"* claims.
3. **Method-to-Result & Goal-to-Outcome Alignment:** Every RQ/objective maps 1:1 to a pre-specified method, statistical test, work package, measurable success criterion, and (in final reports) measured outcome — keeping prospective proposal tense strictly separate from completed result tense.
4. **Limitations & Contradictions Visibility:** Author-stated limitations, hidden methodological flaws from `knowledge/evidence.jsonl` (`kind: "limitation"`), study contradictions (`knowledge/synthesis_graph.json`), and `L2`/`L3` tier bounds are stated plainly in Methods/Discussion.
5. **Tier Honesty (`L1`/`L2`/`L3`):** No `L2_ABSTRACT_ONLY` or `L3_METADATA_CITED` source is cited as if its full experimental protocol, subgroups, or tables had been inspected.
6. **Journal / Jury Tone & Committee Readiness:** Register fits the target venue/panel (e.g., TÜBİTAK 2209-A vs. IMRaD journal); IRB/Etik Kurul status, KVKK anonymization, institutional permissions, signature blocks, and AI/ÜYZ disclosure (`outputs/ai-disclosure.md`) match `logs/open-questions.md`.
