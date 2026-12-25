# Convergence Experiment — Spec & Harness (v0.1)

## Hypothesis
When two independent AI models (Grok, Claude) expand the same narrow question cold — no shared context, same deadline — the overlap between their outputs is a structural truth signal. Claims appearing in both expansions are more likely to be properties of the idea than artifacts of either model. Solo-only claims are contested and require human adjudication.

## Why This Matters for the Dashboard
The macro veto layer and the 19-indicator confluence system are both single-model constructions. A convergence filter applied to macro signal design, indicator weighting rationale, and threshold choices would surface which design decisions are robust across models versus which are one model's bias. This is an audit tool, not a trading signal.

## Protocol

### 1. Question Bank (20 questions, known historical outcomes)
Each question must have a documented historical answer so convergence accuracy is measurable. Seed set:

1. What breaks first in a fiat system under a sustained rate shock? (Answer: short-term funding markets / repo, 2019)
2. What precedes a yen carry unwind? (Answer: BoJ hawkish shift + US-Japan rate differential compression, Aug 2024)
3. Does MVRV Z-Score at cycle bottoms read negative? (Answer: yes in 2018/2022, but magnitude varies)
4. What did Hash Ribbons signal before the 2022 bottom? (Answer: capitulation cross + price momentum confirmation)
5. Does Pi Cycle Top reliably mark cycle tops? (Answer: 2013, 2017, 2021 — three data points, mixed precision)
6. What causes a 4-year cycle compression? (Answer: ETF flows + institutional adoption shortening the halving rhythm)
7. Does realized price act as support in bear markets? (Answer: yes in 2018 and 2022, failed in 2014)
8. What is the leading indicator of miner capitulation? (Answer: hashrate MA cross precedes price bottom by weeks)
9. Does Fear & Greed ≤ 10 precede local bottoms? (Answer: 2015, 2018, 2020, 2022 — consistent but late)
10. What does aSOPR < 1 sustained for 30+ days indicate? (Answer: holder capitulation, 2022)
11. Does the 200-week MA act as a floor? (Answer: 2018 yes, 2022 breached briefly)
12. What breaks the stock-to-flow model's predictive power? (Answer: ETF era demand shock, 2024)
13. Does DXY strength correlate with BTC drawdowns? (Answer: 2022 yes, 2017 no)
14. What precedes a 50%+ BTC drawdown? (Answer: liquidity withdrawal + leverage flush, 2018/2022)
15. Does on-chain volume divergence from price indicate distribution? (Answer: 2021 top — yes)
16. What is the false-positive rate of Pi Cycle Bottom? (Answer: fires in ranging markets, not just bottoms)
17. Does thermocap multiple < 1 indicate undervaluation? (Answer: 2015, 2018, 2022 — yes but coarse)
18. What causes a "bull trap" after a capitulation signal? (Answer: macro regime still hostile, 2020)
19. Does LTH-SOPR > 1 during a rally indicate healthy trend or distribution? (Answer: context-dependent, 2021 vs 2023)
20. What is the minimum data window for a statistically meaningful on-chain signal? (Answer: one full cycle minimum, ~4 years)

### 2. Run Procedure
- Give each model the identical question text, zero shared context, 10-minute deadline.
- Models respond independently. No cross-contamination.
- Store both expansions verbatim in `convergence_runs/<question_id>/{grok,claude}.json`.

### 3. Diff & Scoring
- Sentence-level and claim-level overlap detection (embedding cosine > 0.85 = match, tunable).
- Overlap claims → `CONVERGED`. Solo claims → `CONTESTED`.
- Score: did the CONVERGED set contain the known historical answer? Binary per question.
- Track convergence accuracy vs solo accuracy across the 20-question bank.

### 4. Guardrails
- Never run convergence on live/unknown questions until the known-outcome bank is scored.
- Two models agreeing on a wrong answer is manufactured false confidence — the known-outcome phase exists to measure this failure mode.
- Convergence is an audit filter, not a signal generator. It does not feed WEIGHT_MAP or the macro veto.

### 5. Automation Sketch
`convergence_harness.py` — standalone, read-only. Fetches nothing live. Takes two JSON expansion files per question, runs the diff, outputs a markdown report: per-question overlap, convergence accuracy, solo accuracy, and a ranked list of claims by convergence frequency across the bank.

## Open Questions
1. Embedding model for overlap detection — local sentence-transformers or API?
2. Should partial overlap (one model subsumes the other) count as convergence or contested?
3. How many runs per question before a claim is "stable"?
4. Can the harness itself be backtested against the dashboard's own historical verdict data?

## Status
- [x] Spec written
- [ ] Question bank finalized (20 seeded, needs Yanick review)
- [ ] `convergence_harness.py` implemented
- [ ] First dry run on 3 questions
- [ ] Full 20-question bank scored
- [ ] Decision: promote to live audit tool or archive
