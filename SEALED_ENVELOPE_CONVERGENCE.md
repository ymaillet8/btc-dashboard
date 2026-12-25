# Sealed-Envelope Convergence Test — Protocol (v0.1)

## The Problem It Solves
The open convergence experiment (CONVERGENCE_EXPERIMENT_SPEC.md) measures whether dual-model overlap beats solo accuracy on questions with *known* historical answers. But Yanick's real question is sharper: can convergence confirm truth on questions whose answers are *not yet known* — without circularity?

Answer: only if an external referee exists that neither model can see. That referee is a sealed envelope.

## Protocol

### Phase 1 — Seal
1. Yanick writes the question on paper or in a password-protected note. The question must have a single, checkable answer that will become observable within a defined window (e.g., "Will BTC be above $60,000 USD on March 1, 2027?" or "Will the BoJ hike in Q1 2027?").
2. The answer is NOT written down. Only the question and the observation date are sealed.
3. The seal is a SHA-256 hash of the question text + a secret salt Yanick alone holds, stored in `convergence_sealed/<id>.hash`. The plaintext question lives only in Yanick's head or a physical note he does not share with either model.

### Phase 2 — Blind Expansion
1. Grok and Claude each receive only: the question ID, the observation date, and the instruction to answer with a probability distribution and reasoning.
2. Zero shared context between models. No access to each other's output. No access to the hash file's plaintext.
3. Both expansions are committed to `convergence_sealed/<id>/{grok,claude}.json` with timestamps.

### Phase 3 — Reveal
1. On the observation date, the real-world outcome is recorded in `convergence_sealed/<id>/outcome.json`.
2. The hash is verified: `sha256(question + salt) == sealed hash` — proving the question wasn't altered after the expansions.
3. Overlap between the two expansions is scored. Each model's calibration (did their stated probability match the binary outcome) is scored separately.

### Phase 4 — Score
- **Convergence hit rate:** when both models independently assigned >60% probability to the same side, how often was that side correct?
- **Solo hit rate:** same metric for each model alone.
- **Calibration:** Brier score per model across sealed runs.

If convergence hit rate > solo hit rate across 15+ sealed questions, the ensemble filter has earned trust on unknown questions. If not, it stays a known-outcome audit tool only.

## Why the Salt
Without the salt, a model that can read the repo could brute-force the question from the hash. The salt keeps the plaintext out of any file either model can access. Yanick is the only keyholder.

## First Three Seed Questions (Yanick to finalize)
1. BTC USD price on 2027-03-01: above or below $55,000?
2. Does the BoJ deliver a fourth hike by 2027-06-30?
3. Does the Nikkei end Q1 2027 below its December 2026 close?

Each has a binary, timestamped, publicly observable answer. None is answerable by either model today with certainty.

## Guardrails
- Minimum 15 sealed questions before any trust decision.
- No sealed question may be about something either model has parametric knowledge of past the observation date (no "will X happen in 2030" — too far, too unknowable).
- The salt never enters the repo, GitHub, or any bot context. It lives with Yanick.
- If a model's training data contains the answer (e.g., a historical event), the question is disqualified — the test measures reasoning about the future, not recall.

## Status
- [x] Protocol written
- [ ] Yanick finalizes first 3 seed questions
- [ ] Salt generated and stored offline
- [ ] First sealed run executed
- [ ] 15-question threshold reached
- [ ] Trust decision: promote or archive
