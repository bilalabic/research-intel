# Final Pre-Submission Scientific Audit Checklist

## Part A — Deterministic Machine Checks (Must All Pass `exit_code == 0`)

- [ ] `ri check gates --strict --json`: All 5 gates (`CG1`..`CG5`) report `passed`.
- [ ] `ri verify catalog --strict --json`: Zero `RETRACTED_BLOCKED`, zero `UNVERIFIED_BLOCKED`, zero unresolved `metadata_conflict`.
- [ ] `ri check consistency --json`: Zero cross-document numeric mismatches across semantically mapped sections, zero uncataloged citations, zero unused catalog items in final bibliography, zero `TBD`/`TODO`/`XXX` placeholders, zero `SENTETİK`/`synthetic_demo` leaks in `outputs/`.
- [ ] `ri check writing <doc.md> --strict --json`: Language-appropriate academic style (`tr` or `en`), zero hype/promotional buzzwords.
- [ ] `ri check report <doc.docx> --json`: Zero empty required sections, intact `SEQ` figure/table numbering, matching captions and in-text cross-references.
- [ ] `ri check privacy --json`: Zero API keys, Bearer tokens, raw emails, TCKN/PII, or raw prompt dumps in `logs/provenance.jsonl`, `outputs/`, or `.research/cache/`.

## Part B — Human/Logical Chain Audit (What Automated Scanners Miss)

1. **Goal vs. Result Separation:** Proposals use prospective phrasing (*"will evaluate" / "değerlendirilecektir"*); final reports clearly distinguish planned targets from actual measured outcomes (including unmet targets or partial results).
2. **Limitations Visibility:** Study limitations (sample size, single-center bias, `L2_ABSTRACT_ONLY` citations, hardware constraints, measurement error) are stated plainly in Methods/Discussion, never buried or deleted.
3. **Method-Timeline-Budget-Output Chain:** Every objective maps to a concrete method, a work package with measurable success criteria, justified budget items (if any), and an expected output — zero orphaned objectives or unjustified resources.
4. **Tier Honesty (`L1`/`L2`/`L3`):** No `L2_ABSTRACT_ONLY` or `L3_METADATA_CITED` source is cited as if its full experimental protocol or tables had been inspected.
5. **Advisor / Committee Requirements:** Ethics approval/exemption status, institutional permissions, signature blocks, and required acknowledgements are verified against `logs/open-questions.md`.
