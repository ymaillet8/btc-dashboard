# Macro Veto Layer — Addendum Spec (v0.2: RSS News-Sentiment Crisis Layer)

> **Scope.** Additive only. v0.2 ships **after** the v0.1 core five (BoJ, yen carry, DXY, global liquidity, BTC-Nasdaq correlation) and does not modify `MACRO_VETO_SPEC.md`, `WEIGHT_MAP`, indicator math, or v0.1 thresholds (AMBER `score >= 4`, RED `score >= 8`). Spec only — no implementation in this commit.
> **Sequencing.** Do not start v0.2 implementation until v0.1 is live and its false-positive audit (Aug 2024) is done.

## Governance Header

**3-Question Evaluation Layer**
- **What it needs:** ~4–6 h implementation + ~1 h/week review for 90 days; **$0 CAD** (free, keyless RSS); prerequisites: v0.1 `compute_macro_veto()` shipped, a persisted headline archive (`macro_news_archive.json`, ~90 days), stdlib XML parsing.
- **What success looks like (first 90 days live):** ≤ **1** news-only AMBER day per 30 days that is not corroborated by ≥1 v0.1 signal within ±3 days; archive coverage ≥ **6 of 7** days in every rolling window; **0** changes to v0.1-only output when v0.2 is disabled.
- **Kill / scale:** **Kill** (set `enable_v02_news=False`) if news-only AMBER fires on > 3 uncorroborated days in any 30-day window, if archive coverage < 6/7 days for 2 consecutive weeks, or if the Google News proxy returns non-200/non-RSS on > 20% of daily runs in a week. **Scale** (keep weight 2, consider backtest inclusion) if after 90 days false-positive count is within target and the layer flagged ≥ 1 stress episode the core five missed or flagged late.

**Sovereignty North-Star Check**
- **Single-provider dependency — flagged first:** Neither Reuters nor AP currently serves a directly fetchable public RSS feed (verified below). Both primary sources are reached **only through Google News RSS**, so one Google endpoint, ranking policy, 100-item cap, or terms change can silence both wires at once. Bing News RSS is a partial second proxy (12–14 items, includes summaries) but is also a third-party aggregator. Mitigation: failure degrades to **pure v0.1** (contribution 0), never to a stale or guessed news score.
- **Terms dependency:** the Google News RSS `<copyright>` states the feed is "solely for the purpose of rendering Google News results within a personal feed reader for personal, non-commercial use." Fine for a personal dashboard; a sovereignty/continuity risk if the dashboard is ever published or commercialized.
- **Framing bias:** Reuters/AP are institutional wires; headline framing reflects their editorial incentives. Keyword density measures *coverage intensity*, not ground truth.
- **Condition 1 (wealth no institution can freeze):** neutral — read-only annotation, no custody or account change. **Condition 2 (off-grid resilience):** slightly negative — adds an internet/Google dependency to the daily run; contained because failure falls back to v0.1. **Condition 3 (income independence):** neutral.

**Family Anchor Check:** Neutral — no spend, no account, no family-communication dependency; only risk is a false AMBER delaying a planned BTC tranche, bounded by the guardrails in §5.

---

## 1. Verified RSS Source URLs

Live-checked **Dec 25, 2026 (~01:40 UTC-7)**. Only URLs returning HTTP 200 with valid `<rss>` and real `<item>` headlines are listed as usable.

| Role | URL | Result |
|---|---|---|
| **Primary — Reuters** | `https://news.google.com/rss/search?q=site:reuters.com+when:1d&hl=en-US&gl=US&ceid=US:en` | **200**, `application/xml`, `<rss>`, **100 items**, 100/100 `<source>` = Reuters; span ~Dec 24 08:43 → Dec 25 08:17 UTC |
| **Primary — AP** | `https://news.google.com/rss/search?q=site:apnews.com+when:1d&hl=en-US&gl=US&ceid=US:en` | **200**, `application/xml`, `<rss>`, **100 items**, 100/100 `<source>` = AP News; span ~Dec 24 10:50 → Dec 25 08:29 UTC |
| Supplement — Reuters World | `https://news.google.com/rss/search?q=site:reuters.com/world+when:1d&hl=en-US&gl=US&ceid=US:en` | **200**, **56 items**, all Reuters; full ~24 h (under the cap) |
| Supplement — Reuters Business | `https://news.google.com/rss/search?q=site:reuters.com/business+when:1d&hl=en-US&gl=US&ceid=US:en` | **200**, **27 items**, all Reuters; full ~24 h |
| Fallback — Reuters via Bing | `https://www.bing.com/news/search?q=site%3Areuters.com&format=rss` | **200**, `<rss>`, **12 items**, all Reuters; has `<description>` summaries |
| Fallback — AP via Bing | `https://www.bing.com/news/search?q=site%3Aapnews.com&format=rss` | **200**, `<rss>`, **12 items**, all "Associated Press News"; has summaries |

Also 200 with 100 items: the same Google queries with `when:7d` and with no `when:` (US edition). `when:7d` does **not** deliver 7 days for Reuters (100-item cap reached after ~3 days), which is why the window is built from a stored archive.

**Dead / unusable (do not use):**
- `https://feeds.reuters.com/reuters/topNews`, `https://feeds.reuters.com/Reuters/worldNews` — legacy feeds discontinued (2020); connection failed / hostname did not resolve.
- `https://www.reuters.com/arc/outboundfeeds/rss/?outputType=xml` — **404**. Reuters sitemaps — **401**.
- `https://apnews.com/rss`, `/index.rss`, `/hub/ap-top-news?output=rss`, `/hub/world-news?output=rss`, `hosted2.ap.org` atom — **403** (bot challenge page, no XML).
- `https://news.google.com/rss/search?q=site:apnews.com/hub/world-news+when:7d...` — 200 but **0 items**; `site:apnews.com/hub/business` — **429** once during testing (rate limit).

**Observed quirks to handle**
- Google items carry **headline only** (description repeats the headline + source); no article summary. Score the title.
- Titles end with ` - Reuters` / ` - AP News`; strip before hashing/matching.
- Item order is **not strictly chronological**; always filter by `pubDate`.
- Occasional non-article pages (e.g. "… | Stock Price & Latest News - Reuters"); drop titles containing `| Stock Price`.
- Links are Google redirect URLs; dedupe on normalized title, not link.
- Box `curl` got **503** from Google News while a separate HTTP client got 200 — send a normal browser User-Agent and treat 503/429 as a retryable failure.

**Polling & parsing**
- Poll once per daily run (workflow cron 13:00 UTC): both primaries + both Reuters supplements. Merge into the archive; keep items with `pubDate` in the last 90 days.
- Require HTTP 200, parseable XML, root `<rss>`, and ≥ 10 items whose `<source>` matches the expected wire; otherwise mark that source failed.
- **Fallback order:** Google primary → Bing fallback for that wire → if both wires fail, `v02_news.status = "unavailable"`, contribution 0.
- **Coverage rule:** a day counts as covered if ≥ 1 successful poll stored items for it. If < 6 of the last 7 days are covered, status = `"thin"`, contribution 0.
- **Staleness:** if the newest archived item is > 36 h older than the run time, status = `"stale"`, contribution 0. Never carry a previous news severity forward past 48 h.

## 2. Keyword Taxonomy

Case-insensitive, word-boundary phrase matching on the cleaned headline. A headline counts as a **crisis hit** if it matches ≥ 1 term and no exclusion.

**`war`**
`invasion`, `invades`, `airstrike`, `air strike`, `missile strike`, `missile attack`, `shelling`, `declares war`, `war escalates`, `offensive`, `ground offensive`, `troops deployed`, `mobilization`, `nuclear threat`, `nuclear strike`, `ceasefire collapses`, `ceasefire violated`, `drone attack`, `bombing`, `killed in strike`

**`geopolitical`**
`sanctions`, `new sanctions`, `escalation`, `escalates`, `military buildup`, `airspace violation`, `airspace`, `shoots down`, `blockade`, `coup`, `martial law`, `state of emergency`, `civil unrest`, `riots`, `violent protests`, `terror attack`, `terrorist attack`, `expels diplomats`, `embassy attack`, `strait of hormuz`, `taiwan strait`

**`financial`**
`sovereign default`, `debt default`, `defaults on`, `currency crisis`, `currency collapse`, `devaluation`, `capital controls`, `bond selloff`, `bond rout`, `yields surge`, `market crash`, `stocks plunge`, `circuit breaker`, `flash crash`, `contagion`, `liquidity crunch`, `margin calls`, `carry trade unwind`, `emergency rate`, `IMF bailout`

**`banking`**
`bank run`, `bank failure`, `bank collapse`, `bank fails`, `deposit freeze`, `withdrawals frozen`, `banking crisis`, `bank bailout`, `bank insolvency`, `credit crunch`, `emergency liquidity`, `lender of last resort`, `systemically important`, `contagion fears`

**Exclusions (negative filter)** — discard the match if the headline contains: `price war`, `bidding war`, `trade war of words`, `war of words`, `culture war`, `streaming war`, `talent war`, `word war`, `by default`, `default settings`, `default browser`, `bank shot`, `river bank`, `food bank`, `blood bank`, `power couple`. Also drop sports/entertainment headlines via source section is not available, so rely on phrase exclusions. `trade war` alone is **not** a crisis term (too common in routine tariff coverage); only `trade war escalates` counts, under `geopolitical`.

A headline may hit multiple categories; it is still **one** story (see per-story cap).

## 3. Scoring Formula & Thresholds

**Window.** Rolling 7 days ending at the run timestamp. Only items with `pubDate <= run time` (no look-ahead), drawn from the archive.

**Dedup / clustering.** Normalize title (lowercase, strip source suffix, strip punctuation). Cluster items whose normalized titles are identical or have token Jaccard similarity ≥ **0.6**, across Reuters + AP and across days. Each cluster = one story, timestamped by its earliest `pubDate`.

**Daily and window measures**
```
stories_d        = deduped clusters on UTC day d
crisis_d         = clusters on day d that are crisis hits (after exclusions)
ratio_d          = crisis_d / max(stories_d, 1)

ratio_7d         = sum(crisis_d over last 7 days) / sum(stories_d over last 7 days)
baseline         = median(ratio_d over the 90 days BEFORE the 7-day window)   # excludes current window
spike            = ratio_7d / max(baseline, 0.02)
elevated_days    = count of days in window with ratio_d >= 1.5 * baseline AND crisis_d >= 3
cats_systemic    = {financial, banking} hit by >= 2 distinct clusters in window
cats_conflict    = {war, geopolitical} hit by >= 2 distinct clusters in window
```

**Severity (0 / 1 / 2)**
```
severity = 0
if spike >= 1.5 and elevated_days >= 2:
    severity = 1                                   # elevated, sustained
if spike >= 2.0 and elevated_days >= 3 and cats_systemic and cats_conflict:
    severity = 2                                   # crisis: systemic finance/banking + conflict overlap, multi-day
news_contribution = severity * 2                   # weight 2
```

**Bootstrap.** Until the archive holds ≥ 30 baseline days, `baseline` is unavailable → severity capped at 0 (log ratios only). No independent AMBER during bootstrap.

**Threshold math against v0.1** (`score >= 4` AMBER, `score >= 8` RED):

| News state | Contribution | Alone (core = 0) | Stacked |
|---|---|---|---|
| severity 0 | 0 | GREEN | no change |
| severity 1 | +2 | GREEN (2 < 4) — cannot move regime alone | core 2 → 4 AMBER; core 6 → 8 RED |
| severity 2 | +4 | **AMBER (4 ≥ 4)** — independent AMBER | core ≥ 4 (already AMBER) → ≥ 8 **RED** |

- **Independent AMBER: yes**, only at severity 2 (systemic + sustained). Max news contribution is 4, so **news alone can never force RED** (< 8). Intended: a crude headline layer annotates and can escalate an existing AMBER, but cannot by itself override the verdict to `CHECK`.
- **Contribute to RED: yes**, when stacked with core score ≥ 4 at severity 2, or core score ≥ 6 at severity 1.

**Severity-encoding assumption.** v0.1 writes `signal.severity * signal.weight` but never defines numeric severity. This addendum assumes severity ∈ {0, 1, 2} = clear / AMBER-level / RED-level trigger. If v0.1 is implemented with binary severity {0, 1}, then weight 2 gives at most +2 and **cannot** independently reach AMBER. In that case v0.2 must add its contribution as a fixed addend of **0 / 2 / 4**, not change its weight or any v0.1 threshold. Flag for the joint review.

## 4. Hook into `compute_macro_veto()` Without Changing v0.1 Logic

- New helper, separate from v0.1 signal code:
  `fetch_news_crisis_signal(archive_path="macro_news_archive.json", now=None) -> dict`
  returns `{status, severity, contribution, ratio_7d, baseline, spike, elevated_days, categories, stories_7d, sources_ok, newest_item_utc}`.
- `compute_macro_veto()` gains one optional keyword, default off:
  `compute_macro_veto(..., enable_v02_news: bool = False)`.
  - `False` → byte-for-byte v0.1 score and regime.
  - `True` → after the v0.1 loop: `score += news_contribution` **only if** `status == "ok"`; then apply the **unchanged** v0.1 thresholds.
- Call site in `main()`: same place v0.1 calls `compute_macro_veto()`; the flag is read from env `MACRO_V02_NEWS` (default `0`).
- `last_known_good.json`: add `macro_veto.v02_news` sub-key with the helper's return dict. Existing `macro_veto` fields keep their v0.1 meaning; optionally add `macro_veto.score_v01` so the core-only score stays auditable.
- Banner: optional suffix only, e.g. `News stress: elevated`; no new banner tier.
- Failure, disabled, `thin`, `stale`, `unavailable`, or bootstrap → contribution 0 → pure v0.1 result.
- No BGeometrics calls; v0.2 adds **0** to the BGeometrics quota.
- Backtest: Google News RSS has no historical archive, so `--macro-matrix` cannot replay v0.2 until the live archive is ≥ 90 days old. Any later replay must use only items with `pubDate <= D`, per the no-look-ahead rule in `backtest_indicators.py`.

## 5. False-Positive Risk Analysis & Mitigations

**Why one terror attack must not spam AMBER.** A single attack produces a burst of near-identical Reuters/AP updates and follow-ups for 1–3 days. Raw keyword counts would spike, and the story stays inside the 7-day window for a week. Under this spec:
1. **Headline deduplication** collapses syndicated and updated copies into one cluster (normalized-title hash + Jaccard ≥ 0.6 across both wires).
2. **Per-story cap:** each cluster counts once, no matter how many copies or updates.
3. **Density, not counts:** `ratio_7d` divides by total stories, so a burst that also raises total volume moves the ratio less.
4. **Baseline normalization:** spike is measured against the prior 90-day median, with a 0.02 floor.
5. **Multi-day requirement:** severity 1 needs ≥ 2 elevated days; severity 2 needs ≥ 3.
6. **Systemic-contagion requirement:** severity 2 — the only state that can independently cause AMBER — requires both a financial/banking category and a war/geopolitical category, each with ≥ 2 distinct clusters. An isolated attack with no financial/banking stress caps at severity 1 = +2, which leaves a GREEN core at GREEN.
7. **Persistence / cooldown:** severity 1 is added only if it holds on 2 consecutive daily runs. The same cluster cannot re-trigger after leaving the window.

**Other risks**
- **Google ranking bias:** feeds are capped at 100 and not chronological; crisis stories may be over-represented. Supplements (World, Business) under the cap reduce this; archive merging across days helps.
- **Slow-burn coverage:** ongoing wars (e.g. current Ukraine ceasefire-violation headlines) raise the baseline itself; baseline normalization prevents permanent AMBER.
- **Keyword drift / metaphor noise:** exclusions list; review monthly.
- **Proxy outage or terms change:** contribution 0, pure v0.1.

**Interaction with existing rules**
- **5-day tranche persistence:** not applied. Macro is faster-moving (v0.1 open question 4); v0.2 uses its own 2-run persistence for severity 1 only.
- **BGeometrics quota / ~7-day on-chain lag:** unaffected. News items are hours old at the daily run, so v0.2 is **fresher** than the lagged on-chain indicators; it does not create a worse staleness problem. The guard is the opposite direction: stale/thin news is zeroed rather than allowed to override.
- **No look-ahead:** window uses `pubDate <= run time`; baseline uses only days before the window.

## Open Questions
1. Confirm v0.1 numeric severity encoding ({0,1} vs {0,1,2}) before implementation.
2. Is Google News RSS acceptable given its personal-feed-reader terms, or should a paid/licensed wire feed be priced later?
3. Should severity 1 (+2) be allowed to push an existing AMBER (core 6) to RED, or should news be barred from causing RED? Proposed: allowed, logged separately via `score_v01`.

## Status
- [ ] Addendum reviewed by both Claude and Grok
- [ ] v0.1 shipped first
- [ ] `fetch_news_crisis_signal()` implemented behind `enable_v02_news=False`
- [ ] 30-day archive bootstrap complete
- [ ] 90-day false-positive audit
