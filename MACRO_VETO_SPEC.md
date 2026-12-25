# Macro Veto Layer — Spec (v0.1)

## Purpose
The dashboard is a bottom-detection machine. It reads on-chain and technical confluence but has zero awareness of macro regime risk — the exact risk that can flush BTC 30% in a week regardless of what MVRV reads. This layer adds a **veto/annotation** system that sits above WEIGHT_MAP and never modifies indicator math.

## Design Principles
1. **Read-only overlay.** The veto never changes indicator values, thresholds, or WEIGHT_MAP. It annotates the final verdict with a regime flag.
2. **Three severity tiers:**
   - `GREEN` — no macro stress. Verdict renders normally.
   - `AMBER` — elevated stress. Verdict renders with a warning banner; tranche deployment pauses recommended.
   - `RED` — acute stress (e.g., BoJ hike + yen snap + DXY spike same week). Verdict overridden to `CHECK` regardless of confluence; dry-powder limit orders stay armed but no market buys.
3. **No look-ahead.** All macro inputs use data available at the time of the daily run, same as indicator lag handling.

## Signal Sources (all free, keyless where possible)

### 1. Bank of Japan Policy (weight 3)
- Source: BOJ statements + Reuters/Nikkei English headlines via RSS or a free news API.
- Trigger AMBER: any hike or hawkish shift in forward guidance.
- Trigger RED: hike + JGB 10y yield > 1.0% in the same 5-day window.
- Cache: `macro_cache.json` → `boj` key, rolling 30 days.

### 2. Yen Carry Unwind (weight 3)
- Source: USD/JPY daily close (CoinGecko-style FX or Stooq free CSV).
- Trigger AMBER: 5-day USD/JPY move > +3% (yen strengthening = carry unwind).
- Trigger RED: 5-day move > +5% OR daily range > 4%.
- Rationale: the August 2024 event erased ~12% of the Nikkei in a day via exactly this channel.

### 3. Dollar Index (weight 2)
- Source: Stooq free DXY CSV or Investing.com scrape-free endpoint.
- Trigger AMBER: 10-day DXY rise > 2%.
- Trigger RED: 10-day rise > 4% concurrent with AMBER yen signal.

### 4. Global Liquidity Proxy (weight 2)
- Source: Fed balance sheet (FRED free API, series WALCL) + ECB weekly.
- Trigger AMBER: 4-week decline in combined Fed+ECB balance sheet.
- Trigger RED: concurrent decline + RED yen signal.

### 5. BTC-Nasdaq Correlation (weight 1.5)
- Source: CoinGecko BTC + Stooq NQ (Nasdaq 100 futures).
- 30-day rolling correlation. Trigger AMBER when > 0.7 (BTC trading as tech risk).
- This is the bridge signal: when BTC correlates hard with equities, macro risk transmits directly.

## Veto Logic (pseudocode)

```
regime = GREEN
score = 0
for signal in [BOJ, YEN, DXY, LIQUIDITY, CORR]:
    score += signal.severity * signal.weight
if score >= 8: regime = RED
elif score >= 4: regime = AMBER

if regime == RED:
    verdict = "CHECK — macro veto active"
    banner = "On-chain confluence ignored. Dry powder only."
elif regime == AMBER:
    verdict unchanged but annotated
    banner = "Elevated macro stress. Tranche 1 only."
```

## Integration Points
- `update_dashboard.py`: new `compute_macro_veto()` function called in `main()` after indicator synthesis, before verdict render.
- `dashboard_template.html`: new banner section between master banner and weighted verdict.
- `WEIGHT_MAP`: untouched. Veto is orthogonal.
- `last_known_good.json`: new `macro_veto` key alongside `VERDICT_HISTORY`.
- Backtest: `backtest_indicators.py` gains `--macro-matrix` flag mirroring `--daily-matrix`, using Stooq/FRED history for walk-forward validation.

## Open Questions for Claude + Grok joint pass
1. Stooq vs FRED for DXY — which has cleaner daily CSV access without keys?
2. Should the RED veto also cancel pending limit-order deployment, or just flag it?
3. How many historical BoJ-hike events exist in the BGeometrics/Stooq window to validate the veto's false-positive rate?
4. Does the 5-day persistence rule from §5 tranches apply to macro signals too, or is macro faster-moving by nature?

## Status
- [ ] Spec reviewed by both Claude and Grok
- [ ] `compute_macro_veto()` implemented in update_dashboard.py
- [ ] Template banner added
- [ ] Backtest matrix mode added
- [ ] First live run with veto active
- [ ] False-positive audit against Aug 2024 event
