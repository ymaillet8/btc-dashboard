#!/usr/bin/env python3
"""
BTC Bottom Watch — data engine.

Pulls from four free sources and rebuilds dashboard.html from
dashboard_template.html:

  1. BGeometrics API (needs a free key) — 10 calls/run, using the FULL
     confirmed free-tier allowance (10 req/hour, 15 req/day per your own
     account page — not the 8/hour originally assumed). Zero buffer left;
     see the note above BG_METRICS below. Covers: MVRV Z-Score, Realized
     Price, Puell Multiple, Reserve Risk, Thermocap Multiple, LTH-SOPR,
     Pi Cycle Bottom, % Supply in Loss, VDD Multiplier, aSOPR.
  2. CoinGecko public API — no key, no signup. Covers: Mayer Multiple and
     Drawdown magnitude (both computed from 200+ days of price history),
     plus display-only rotation context (BTC dominance, ETH/BTC, TOTAL2).
  3. Blockchain.com charts/stats API — no key, no signup. Covers:
     Price vs. Production Cost and Miner Capitulation Index (Hash Ribbons
     proxy), and feeds into NVT Golden Cross.
  4. Alternative.me — no key. Fear & Greed Index.

Plus one calendar-only calculation needing no API at all: the 1064/364-day
cycle rhythm.

Environment variable (GitHub Actions secret):
  BGEOMETRICS_API_KEY   required -> https://portal.bgeometrics.com/register

HONESTY NOTE ON BGEOMETRICS: their interactive docs are JavaScript-rendered,
so I could not verify the exact endpoint slugs from outside a logged-in
session. Each is tried once (no retries, to protect the 8/hour quota) and
falls back to "CHECK" on failure rather than breaking the run. See the
Action log for exactly which ones succeeded.

HONESTY NOTE ON PRODUCTION COST: this is a self-computed estimate, not a
licensed feed. It uses two disclosed, editable assumptions — average fleet
efficiency (J/TH) and electricity cost ($/kWh) — documented in the
ASSUMPTIONS block below. Treat it as directional, the same way you would
JPMorgan's or Checkonchain's own production-cost models, which rely on
similar assumptions.

HONESTY NOTE ON NVT GOLDEN CROSS AND MINER CAPITULATION: both are
reconstructions of the standard published methodology using raw free data,
not a licensed "Golden Cross" or "Miner Capitulation Index" feed from
LookIntoBitcoin/CryptoQuant. Labeled "(approx.)" on the dashboard.

HONESTY NOTE ON ACTIVE ADDRESSES POWER-LAW DEVIATION: a self-computed
regression (OLS on log(active addresses) vs. log(days since genesis)),
grounded in Santostasi's own stated methodology that price, hash rate, and
active addresses are all power laws of each other and of time. Sourced from
BGeometrics' own Active Addresses chart data file, NOT the metered
v1/active-addresses REST endpoint -- verified directly in the API
Playground that the free tier caps historical range queries on that
endpoint to the last 4 years, and confirmed on real data that a 4-year-only
window breaks the regression (produces a negative slope). See the longer
note above fetch_active_addresses_full_history() below.
"""
import calendar
import json
import math
import os
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone, date, timedelta

# ---------------------------------------------------------------------------
# Disclosed assumptions for the self-computed Production Cost estimate.
# Adjust these as your own research updates — they're the two inputs that
# actually drive the number, everything else comes from live network data.
# ---------------------------------------------------------------------------
ASSUMED_FLEET_EFFICIENCY_J_PER_TH = 20.0   # blended fleet efficiency, Joules per TH/s
ASSUMED_ELECTRICITY_COST_USD_PER_KWH = 0.05  # blended global miner electricity cost

BG_KEY = os.environ.get("BGEOMETRICS_API_KEY", "")
BG_BASE = "https://api.bitcoin-data.com/v1"

# ---------------------------------------------------------------------------
# Last-known-good value cache. Real production trackers fall back to the
# last successful reading (clearly labeled as such) when a live fetch
# fails — e.g. during today's BGeometrics rate-limit exhaustion — instead
# of just going blank. This file gets committed alongside dashboard.html
# by the workflow, so it persists between daily runs.
# ---------------------------------------------------------------------------
CACHE_FILE = "last_known_good.json"
CACHE_MAX_AGE_DAYS = 5  # older than this, a stale fallback isn't shown at all


def load_cache():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_cache(cache):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2)
    except Exception as e:
        print(f"  ! failed to save cache file: {e}")


def cache_lookup(cache, key):
    """Returns (value, date_str) if a usable (not-too-old) cached value
    exists for this key, else (None, None)."""
    entry = cache.get(key)
    if not entry:
        return None, None
    try:
        cached_date = datetime.fromisoformat(entry["date"])
        age_days = (datetime.now(timezone.utc) - cached_date).days
        if age_days > CACHE_MAX_AGE_DAYS:
            return None, None
        return entry["value"], entry["date"][:10]
    except (KeyError, ValueError, TypeError):
        return None, None


def cache_store(cache, key, value, data_date=None):
    """data_date: the data provider's OWN date stamp for this reading (e.g. BGeometrics'
    "d"), kept next to the fetch timestamp so the page can show how old the data really is.
    Optional and purely informational; nothing keys off it."""
    if value is not None:
        entry = {"value": value, "date": datetime.now(timezone.utc).isoformat()}
        if data_date:
            entry["data_date"] = data_date
        cache[key] = entry


def cache_data_date(cache, key):
    """The stored provider data date for a cached reading, or None."""
    entry = cache.get(key)
    return entry.get("data_date") if isinstance(entry, dict) else None


# ---------------------------------------------------------------------------
# "Data as of" -- how old is each BGeometrics-sourced reading, really? Presentation only:
# nothing here feeds history_append, thresholds, weights, tiers or the verdict.
# ---------------------------------------------------------------------------
AS_OF_WARN_DAYS = 2        # N > this -> warning style + banner

# Tokens whose AS_OF is inherited from another token's fetch (derived readings).
AS_OF_INHERITS = {"SUPPLY_LOSS": "SUPPLY_PROFIT", "ASOPR_EST": "SOPR", "MVRV_MOMENTUM": "MVRV_Z"}
# Every BGeometrics-sourced reading shown in a table (fetched or derived).
AS_OF_TOKENS = ("MVRV_Z", "REALIZED_PRICE", "PUELL", "RESERVE_RISK", "LTH_SOPR", "THERMOCAP", "NRPL",
                "SUPPLY_PROFIT", "SOPR", "SUPPLY_LOSS", "ASOPR_EST", "MVRV_MOMENTUM",
                "ACTIVE_ADDR_DEV", "PI_CYCLE_TOP")


def run_date_utc():
    return datetime.now(timezone.utc).date()


def parse_data_date(value):
    """'YYYY-MM-DD' (or an ISO datetime string) -> date; None if missing/unparseable."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def data_age_days(data_date, run_date=None):
    """Age N = run date (UTC) minus the provider's data date, in whole days. None when the
    stamp is missing/unparseable (never guessed)."""
    d = parse_data_date(data_date)
    if d is None:
        return None
    return ((run_date or run_date_utc()) - d).days


def asof_caption_html(values, token, run_date=None):
    """Small caption under a reading: 'as of YYYY-MM-DD (N days old)'. Warning style when
    N > AS_OF_WARN_DAYS. Empty for tokens with no BGeometrics provenance and for BG tokens
    with no reading."""
    key = f"{token}_AS_OF"
    if key not in values or values.get(token) is None:
        return ""
    stamp = values.get(key)
    n = data_age_days(stamp, run_date)
    if n is None:
        return '<div class="asof asof-warn">as of unknown (no date stamp)</div>'
    unit = "day" if n == 1 else "days"
    cls = "asof asof-warn" if n > AS_OF_WARN_DAYS else "asof"
    src = " &middot; Coin Metrics-derived" if values.get(f"{token}_SRC") == "CM" else ""
    return f'<div class="{cls}">as of {parse_data_date(stamp).isoformat()} ({n} {unit} old){src}</div>'


def data_age_banner_html(values, run_date=None):
    """One banner when ANY BGeometrics series is more than AS_OF_WARN_DAYS old."""
    ages = []
    for tok in AS_OF_TOKENS:
        if values.get(tok) is None or f"{tok}_AS_OF" not in values:
            continue
        n = data_age_days(values.get(f"{tok}_AS_OF"), run_date)
        if n is not None and n > AS_OF_WARN_DAYS:
            ages.append(n)
    if not ages:
        return ""
    lo, hi = min(ages), max(ages)
    days = f"{hi}" if lo == hi else f"{lo}-{hi}"
    return (
        '<div class="master" style="border-color:#4a3a14; margin-bottom:20px;">'
        '<div class="master-top"><div><div class="master-label" style="color:var(--amber);">DATA FRESHNESS NOTICE</div>'
        f'<div class="master-name">On-chain data from the free BGeometrics tier is {days} days delayed; '
        'affected readings are marked.</div></div></div></div>'
    )


# ---------------------------------------------------------------------------
# Rolling-history percentile thresholds. Grounded in real research, not
# invented: a fixed historical-cycle-analog number (e.g. "NRPL <= -800,000
# BTC, per 2018/2022") is anchored to a smaller, structurally different
# network — Bitcoin's realized cap and on-chain activity have grown since,
# so an absolute threshold from a prior cycle isn't the same statistical
# statement today. A peer-reviewed paper (Grobys et al., Research in
# International Business and Finance, 2026) confirms there's no
# universally accepted rule for these thresholds in the first place, and a
# documented model ("Bitcoin Barometer," validated blind against 16
# historical cycle events at 94% accuracy) uses percentile scoring against
# an indicator's OWN historical distribution specifically to avoid
# anchoring to an earlier market structure. This does the same thing,
# self-normalizing rather than using a fixed number, using the same daily
# cache this dashboard already builds — zero extra API cost.
#
# Honest limitation, stated plainly: this starts with zero history and
# needs real time to become meaningful. MIN_HISTORY_DAYS below is the
# bootstrap gate — below that many accumulated daily points, the
# indicator stays excluded (N/A) exactly as before, rather than trusting
# a percentile computed from too few observations.
HISTORY_MAX_LEN = 200       # cap stored history length (keeps the cache file small)
MIN_HISTORY_DAYS = 90       # minimum accumulated points before trusting a computed percentile
PERCENTILE_CUTOFF = 10      # bottom 10th percentile of trailing history = buy-favorable

# Per-key override for HISTORY_MAX_LEN, checked by history_append() below.
# MVRV_Z needs its own longer cap: get_adaptive_mvrv_threshold() requires
# 365 accumulated points before its bootstrap gate opens and reads a
# 730-day trailing window once it has -- against the generic 200-point
# cap, that gate could NEVER be satisfied (every history array would be
# truncated to 200 long before reaching 365), a real bug caught by running
# the walk-forward backtest before shipping this, not a hypothetical.
# Every other indicator's cap is untouched at the generic 200 -- this is
# scoped to MVRV_Z only, so nothing else's rolling-percentile window
# changes. (730 hardcoded here, matching MVRV_ADAPTIVE_WINDOW_DAYS defined
# further down -- can't reference that constant yet at this point in the
# file, so keep the two in sync if either ever changes.)
HISTORY_MAX_LEN_OVERRIDES = {"MVRV_Z": 730, "MVRV_Z_CM": 730}


def history_append(cache, key, value, date=None):
    """Append today's value to this token's rolling history, trimmed to
    HISTORY_MAX_LEN. Separate from cache_store()'s single last-known-good
    value — this list is what percentile thresholds get computed from.

    Tracks the calendar day (UTC) of the last append per key. A second call
    on the same day (e.g. a manual workflow_dispatch rerun after the
    scheduled run already fetched today) replaces that day's entry instead
    of adding a duplicate — otherwise the rolling n count, and therefore
    MIN_HISTORY_DAYS gating, would be inflated by reruns rather than
    reflecting genuine distinct days.

    `date` lets callers that replay historical days (e.g.
    backtest_indicators.py's walk-forward loops, which call this many times
    within one real wall-clock run to simulate one call per past day)
    supply the simulated day explicitly, instead of every call collapsing
    onto the real "today".

    Also maintains a `dates` list parallel to `values` (same length, same
    trim), so later consumers can tell which calendar day any given history
    point belongs to -- needed by anything that has to line this
    indicator's history up against another dated series (e.g. the MVRV-Z/
    price divergence detector) rather than just feed it into a
    position-agnostic percentile/stdev calculation. Entries appended before
    this field existed won't have a matching date unless backfilled by
    hand -- `dates` can be shorter than `values` in that case, so callers
    must index from the end, never assume equal length going backward."""
    if value is None:
        return
    hist_key = f"{key}__history"
    entry = cache.get(hist_key, {"values": [], "dates": [], "last_date": None})
    entry.setdefault("dates", [])
    try:
        fvalue = float(value)
    except (TypeError, ValueError):
        return
    day = date.isoformat() if date is not None else datetime.now(timezone.utc).date().isoformat()
    if entry.get("last_date") == day and entry["values"]:
        entry["values"][-1] = fvalue
        if entry["dates"]:
            entry["dates"][-1] = day
    else:
        entry["values"].append(fvalue)
        entry["dates"].append(day)
        entry["last_date"] = day
    max_len = HISTORY_MAX_LEN_OVERRIDES.get(key, HISTORY_MAX_LEN)
    entry["values"] = entry["values"][-max_len:]
    entry["dates"] = entry["dates"][-max_len:]
    cache[hist_key] = entry


# ---------------------------------------------------------------------------
# Persistent weighted-verdict history — cache["VERDICT_HISTORY"], a plain
# list of {date, cycle_bottom_pct, momentum_shift_pct, cycle_top_pct,
# source} dicts, one per calendar day, that main() appends its own genuine
# VERDICT_PCT/VERDICT_PCT_MOM/VERDICT_PCT_TOP to on every real run. Feeds
# build_verdict_trend_html()'s monthly SVG chart.
# ---------------------------------------------------------------------------
def verdict_history_append(cache, entry_date, cycle_bottom_pct, momentum_shift_pct, cycle_top_pct, source="live", data_source=None):
    """Appends one day's three weighted-verdict percentages to
    cache["VERDICT_HISTORY"]. Same same-day-replace dedup discipline as
    history_append() above (a second call for the same calendar day
    replaces that day's entry instead of adding a duplicate — e.g. a
    manual workflow_dispatch rerun on a day the scheduled run already
    covered) — the identical PATTERN, deliberately not the same function,
    since VERDICT_HISTORY's shape (one dict per day, three percentages +
    provenance) doesn't fit history_append()'s parallel values/dates-lists
    shape (one float per day, single series).

    `cycle_bottom_pct`/`momentum_shift_pct`/`cycle_top_pct` accept a real
    float, or None if that table had insufficient data to produce a
    verdict that day (mirrors VERDICT_PCT's own "—" fallback) — never
    fabricated. `source` is "live" for a genuine daily run's own real
    VERDICT_PCT/_TOP/_MOM values, or "backtest_seed" for the one-time
    historical backfill from backtest_indicators.py's walk-forward daily
    matrix — kept as real provenance in the stored data even though the
    chart itself doesn't visually distinguish the two."""
    history = cache.setdefault("VERDICT_HISTORY", [])
    day = entry_date.isoformat() if hasattr(entry_date, "isoformat") else str(entry_date)
    entry = {
        "date": day, "cycle_bottom_pct": cycle_bottom_pct,
        "momentum_shift_pct": momentum_shift_pct, "cycle_top_pct": cycle_top_pct,
        "source": source,
    }
    if data_source:       # optional provenance marker on NEW rows only (e.g. "cm-2026-11"); old rows untouched
        entry["data_source"] = data_source
    if history and history[-1].get("date") == day:
        history[-1] = entry
    else:
        history.append(entry)


def compute_percentile(values, pct):
    """Simple, dependency-free percentile (linear interpolation between
    closest ranks) — avoids requiring numpy for one calculation."""
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * (pct / 100)
    f, c = int(k), min(int(k) + 1, len(s) - 1)
    if f == c:
        return s[f]
    return s[f] + (s[c] - s[f]) * (k - f)


def rolling_threshold(cache, key, percentile=PERCENTILE_CUTOFF):
    """Returns (threshold, n_points) if enough history has accumulated to
    trust a computed percentile, else (None, n_points) so callers can show
    honest accumulation progress even before the gate is met. `percentile`
    defaults to PERCENTILE_CUTOFF (10 — bottom-favorable) for every
    existing Table 1 caller, unchanged; Table 3's top-side callers
    (MVRV Z-Score, Puell, Thermocap) pass percentile=100-PERCENTILE_CUTOFF
    to get the top decile of the SAME trailing history instead — same
    function, same cache, just which tail of the distribution counts."""
    hist_key = f"{key}__history"
    values = cache.get(hist_key, {}).get("values", [])
    n = len(values)
    if n < MIN_HISTORY_DAYS:
        return None, n
    return compute_percentile(values, percentile), n


# MVRV Z-Score's fixed ≤0.0 bottom threshold has the same problem the
# rolling-percentile system above was built to solve for Thermocap/NRPL:
# Bitcoin's structural volatility has compressed every cycle (peak-to-
# trough drawdowns -93% in 2011 -> -77% in 2015 -> -84% in 2018 -> -77% in
# 2022's first leg -> -54% overall by the 2022 low), and there are only 3
# real historical cycle bottoms (2015/2018/2022) to anchor a new fixed
# replacement number -- too few data points to justify inventing one, the
# same reasoning that kept Thermocap/NRPL off a fixed constant. Adaptive
# instead: bottom-tail percentile of MVRV_Z's own trailing history, same
# cache/mechanism as rolling_threshold() above, just with its own longer
# window (2 years, vs. the 200-point HISTORY_MAX_LEN cap other indicators
# use) and its own longer bootstrap gate (365 days, not MIN_HISTORY_DAYS's
# 90) -- a self-referential percentile computed from under a year of daily
# points is too noisy to trust as a real "5-10th percentile of 2 years"
# claim, so MVRV_Z falls back to the original fixed 0.0 threshold below
# that, exactly like get_effective_sigma()'s own partial-sample handling.
#
# HONEST LIMITATION: unlike Active Addresses Power-Law Deviation (which
# bootstraps instantly from BGeometrics' own unmetered full-history chart
# JSON file), no equivalent unmetered bulk-history source exists for MVRV
# Z-Score -- checked directly (charts.bgeometrics.com/files/mvrv_zscore*.
# json and variants all 404; the chart page itself is JS-rendered, so no
# static data reference could be found either). So this has no bootstrap
# shortcut: starting from the ~4 days of history accumulated as of this
# writing, it stays on the fixed 0.0 fallback for roughly the next year.
# That's the bootstrap-safety design working as intended, not a bug.
MVRV_ADAPTIVE_WINDOW_DAYS = 730     # trailing 2 years
MVRV_ADAPTIVE_MIN_DAYS = 365        # 1 year minimum before trusting the percentile
MVRV_ADAPTIVE_PERCENTILE = 7.5      # midpoint of the requested 5th-10th percentile range


def get_adaptive_mvrv_threshold(cache, percentile=MVRV_ADAPTIVE_PERCENTILE,
                                 window_days=MVRV_ADAPTIVE_WINDOW_DAYS, hist_token="MVRV_Z"):
    """Returns (threshold, n_points): the `percentile`-th percentile of
    MVRV_Z's own trailing `window_days` of history, or (None, n_points) if
    fewer than MVRV_ADAPTIVE_MIN_DAYS points have accumulated yet -- same
    bootstrap-safety shape as rolling_threshold()/get_effective_sigma(), so
    callers can show honest accumulation progress ("N/365 days") instead of
    a fabricated early threshold. Reads the same MVRV_Z__history cache the
    generic BG_METRICS loop already populates every run -- zero extra API
    cost, identical in spirit to the Thermocap/NRPL rolling-percentile
    system, just its own window/gate per the reasoning above."""
    values = cache.get(f"{hist_token}__history", {}).get("values", [])
    n = len(values)
    if n < MVRV_ADAPTIVE_MIN_DAYS:
        return None, n
    return compute_percentile(values[-window_days:], percentile), n


# Table 2 (Momentum Shift) — MVRV Momentum. Two independently-corroborated
# sources treat "price/ratio vs. its own trailing moving average" as a
# genuine momentum (not level) read -- the same "own trailing history,
# self-normalizing" philosophy already used above for the adaptive MVRV
# bottom threshold, just measuring deceleration instead of cheapness. A
# full year is needed before a "365-day average" claim is honest -- below
# that gate this returns (None, n) so callers show real accumulation
# progress instead of an early, noisy average, same bootstrap-safety shape
# as get_adaptive_mvrv_threshold() above and the Thermocap/NRPL rolling-
# percentile system on Table 1.
MVRV_MOMENTUM_WINDOW_DAYS = 365
MVRV_MOMENTUM_MIN_DAYS = 365


def get_mvrv_momentum_ma(cache, window_days=MVRV_MOMENTUM_WINDOW_DAYS,
                          min_days=MVRV_MOMENTUM_MIN_DAYS, hist_token="MVRV_Z"):
    """Returns (trailing_365d_average, n_points), or (None, n_points) below
    the bootstrap gate. Reads the exact same "MVRV_Z__history" cache Table
    1/3 already populate every run -- zero extra API cost, zero new
    history series. Plain arithmetic mean (not a percentile) is the right
    tool here: this measures where today sits relative to its own recent
    trend, not where it ranks in a distribution."""
    values = cache.get(f"{hist_token}__history", {}).get("values", [])
    n = len(values)
    if n < min_days:
        return None, n
    window = values[-window_days:]
    return sum(window) / len(window), n


# MVRV Momentum's rate-of-change gate -- added after Finding 2 (real-data
# investigation, Aug 2026) confirmed the level condition above (Z below its
# own 365d MA) fires CONTINUOUSLY through an extended bear/bottom regime,
# long after the actual deceleration event it's meant to catch has passed:
# a 312-day streak (Oct 2025-Aug 2026) even though Z-Score sat flat with no
# further decline from March 2026 onward. Table 2's own stated job is a
# LEADING signal "while price is still rising" -- a reading that's simply
# LOW relative to a slow trailing average is a different regime than one
# that's actively decelerating, and the level condition alone can't tell
# them apart. This adds a second, independent condition: is Z-Score's own
# SHORT-TERM trend still falling, not just its absolute level low.
#
# Deliberately a trailing SHORT_WINDOW-day average today vs. the same
# SHORT_WINDOW-day average LOOKBACK_DAYS ago -- not a bare single-day
# point-to-point comparison. Empirically tested against real MVRV Z-Score
# data (June 2022-Aug 2026) before picking these two numbers: a raw
# point-to-point comparison is noisy enough to flicker on/off inside a
# genuinely flat regime (MVRV_Z itself wanders ~0.2-0.8 with no real trend
# for months at a time). Averaging on both ends cancels day-to-day noise
# while staying short enough to track a real multi-week shift. Of the
# window/lookback pairs tested, 10-day short average / 30-day lookback gave
# the cleanest separation: ~84% of days fire during the confirmed real
# deceleration event (Nov 2025-Feb 2026) vs. ~37% during the flat bottom
# period that followed (Mar-Aug 2026) -- down from the OLD level-only
# formula's ~100% in both, which is the actual bug being fixed. 30 days
# was the starting-point lookback and held up; shorter lookbacks
# (14-21d) gave a smaller gap between the two regimes, longer ones (45-90d)
# let the comparison point drift back into the still-elevated pre-flattening
# period and made March-August fire MORE often, not less -- so 30d was the
# empirical sweet spot, not an arbitrary pick.
MVRV_MOMENTUM_TREND_SHORT_WINDOW_DAYS = 10
MVRV_MOMENTUM_TREND_LOOKBACK_DAYS = 30


def get_mvrv_momentum_trend(cache, short_window=MVRV_MOMENTUM_TREND_SHORT_WINDOW_DAYS,
                             lookback_days=MVRV_MOMENTUM_TREND_LOOKBACK_DAYS, hist_token="MVRV_Z"):
    """Returns (is_falling, today_avg, past_avg, n_points), or
    (None, None, None, n_points) below the bootstrap gate (needs
    short_window + lookback_days of accumulated history -- always
    satisfied well before get_mvrv_momentum_ma()'s own 365-day gate opens,
    so this never becomes the binding constraint in practice). Reads the
    same "MVRV_Z__history" cache -- zero extra API cost, zero new series."""
    values = cache.get(f"{hist_token}__history", {}).get("values", [])
    n = len(values)
    min_needed = short_window + lookback_days
    if n < min_needed:
        return None, None, None, n
    today_avg = sum(values[-short_window:]) / short_window
    past_segment = values[-(short_window + lookback_days):-lookback_days]
    past_avg = sum(past_segment) / len(past_segment)
    return today_avg < past_avg, today_avg, past_avg, n


def classify_mvrv_momentum(cache, mvrv_val, hist_token="MVRV_Z"):
    """Table 2's real MVRV Momentum status -- fires (buy-favorable) only
    when BOTH hold: (a) current MVRV Z-Score sits below its own trailing
    365-day MA (get_mvrv_momentum_ma(), the original level condition,
    UNCHANGED), AND (b) MVRV Z-Score's own short-term trend is still
    genuinely falling (get_mvrv_momentum_trend(), new -- see that
    function's own docstring for the Finding 2 reasoning and the empirical
    window choice). (a) alone is necessary but not sufficient.

    Single shared function so main() and backtest_indicators.py's
    walk-forward reconstruction can't drift from each other -- both call
    this, neither reimplements the AND-gate separately.

    Returns (label, css, ma, ma_n, today_avg, past_avg). today_avg/
    past_avg are None whenever the trend condition was never evaluated
    (level condition already failed, or missing inputs) -- callers use
    them only for target/context text, never for the buy-favorable
    decision itself (that's fully captured in the returned css)."""
    ma, ma_n = get_mvrv_momentum_ma(cache, hist_token=hist_token)
    if ma is None or mvrv_val is None:
        return None, None, ma, ma_n, None, None
    level_label, level_css = status_pill(mvrv_val, "low", ma, cache=cache, token=hist_token)
    if level_css not in ("st-strong-buy", "st-buy", "st-near"):
        return level_label, level_css, ma, ma_n, None, None
    is_falling, today_avg, past_avg, trend_n = get_mvrv_momentum_trend(cache, hist_token=hist_token)
    if is_falling is None:
        needed = MVRV_MOMENTUM_TREND_SHORT_WINDOW_DAYS + MVRV_MOMENTUM_TREND_LOOKBACK_DAYS
        return f"BUILDING TREND HISTORY ({trend_n}/{needed} days)", "st-mid", ma, ma_n, None, None
    if is_falling:
        return level_label, level_css, ma, ma_n, today_avg, past_avg
    return (f"BELOW MA, NOT DECELERATING ({round(today_avg, 2)} vs {round(past_avg, 2)} "
            f"{MVRV_MOMENTUM_TREND_LOOKBACK_DAYS}d ago)", "st-no", ma, ma_n, today_avg, past_avg)


# ---------------------------------------------------------------------------
# "Near-threshold" leeway. Real research behind this, not a guess: the
# credible sources for exactly this problem (TradingView's own documented
# Bollinger Bands methodology, an arXiv paper on hysteresis threshold
# choice) size a tolerance band using the indicator's OWN measured
# statistical scale — not a flat percentage applied to everything alike
# (too blunt: a slow-moving indicator and a jumpy one get treated
# identically), and not a hand-picked band per indicator (too subjective —
# that's a guess wearing precision as a costume). This uses each
# indicator's real trailing standard deviation, computed from the same
# rolling-history cache already built for the percentile thresholds.
NEAR_STDEV_MIN_DAYS = 20     # fewer points needed than a percentile (MIN_HISTORY_DAYS=90) —
                             # a standard deviation estimate stabilizes faster than a reliable tail percentile
NEAR_STDEV_PARTIAL_MIN_DAYS = 3   # floor below which even a real stdev is too noisy to trust at all
NEAR_BAND_STDEV_FRACTION = 0.25   # width of the "near" zone, in units of the indicator's own trailing sigma
NEAR_BAND_BOOTSTRAP_PCT = 0.03    # provisional flat 3% fallback only until real sigma exists

# 2 sigma is real quant convention for "statistically uncommon" (~95th
# percentile under normal assumptions), not 1 sigma, which the same
# sources (SpotGamma, NinjaTrader, an open quant-strategies repo) note is
# ordinary day-to-day movement. Used to distinguish a reading that just
# crossed its threshold from one that blew through it.
STRONG_BUY_STDEV_FRACTION = 2.0


def compute_stdev(values):
    """Population standard deviation, dependency-free (no numpy)."""
    if not values or len(values) < 2:
        return None
    mean = sum(values) / len(values)
    variance = sum((x - mean) ** 2 for x in values) / len(values)
    return variance ** 0.5


# Leeway (near-threshold band + STRONG BUY tier) sigma window. Every other indicator's array is already
# capped at HISTORY_MAX_LEN (200) points, so its sigma is a ~200-day measure. The Coin Metrics MVRV Z array is
# kept at 730 points (Table 3's percentile window and the shadow adaptive windows need them), so its leeway
# sigma is explicitly limited to the last HISTORY_MAX_LEN points to match every other indicator; the 730-day
# sigma was ~4x wider (0.90 vs 0.21) and would have widened the BORDERLINE band to +0.225 on a fixed 0.0 line.
# Puell's CM array is already 200 points. Only affects these keys; Table 3 and the shadow windows read the
# full arrays and are untouched.
LEEWAY_WINDOW_OVERRIDES = {"MVRV_Z_CM": HISTORY_MAX_LEN, "PUELL_CM": HISTORY_MAX_LEN}


def get_effective_sigma(cache, token, threshold):
    """Shared sigma source for both the leeway band and the strong-buy
    tier, so the two stay consistent rather than each having its own
    definition of "normal" for the same indicator. Real trailing stdev
    once >=20 days of history exist. Below that, a zero/None-threshold
    indicator (MVRV Z-Score, MACD) can't use the flat-percentage bootstrap
    below at all -- 3% of zero is meaningless -- so it used to stay fully
    dormant (no leeway whatsoever) until 20 days accumulated. That's a
    real gap: a real, if noisier, stdev is computable from as few as 3
    points and is still a genuine measurement, not a guess. So a
    zero/None-threshold indicator with 3-19 days of history now gets that
    partial-sample stdev, clearly labeled as lower-confidence. A
    non-zero-threshold indicator in that same 3-19 day range is
    unaffected -- it already had a real (if provisional) band via the 3%
    bootstrap below, and that path is untouched. Returns (None, None) only
    when truly nothing defensible can be built yet (zero/None threshold,
    fewer than 3 days)."""
    hist_key = f"{token}__history"
    values = cache.get(hist_key, {}).get("values", [])
    cap = LEEWAY_WINDOW_OVERRIDES.get(token)
    if cap:
        values = values[-cap:]
    n = len(values)
    if n >= NEAR_STDEV_MIN_DAYS:
        sigma = compute_stdev(values)
        if sigma:
            return sigma, f"n={n}"
    if threshold in (0, None) and n >= NEAR_STDEV_PARTIAL_MIN_DAYS:
        sigma = compute_stdev(values)
        if sigma:
            return sigma, f"provisional, n={n} (partial sample)"
    if threshold not in (0, None):
        return abs(threshold) * NEAR_BAND_BOOTSTRAP_PCT, "provisional 3%-of-threshold estimate"
    return None, None


def near_threshold_band(cache, token, threshold):
    """Returns (band_width, source_label) — how far past the threshold a
    reading can sit and still count as "near." Prefers a real trailing
    standard deviation once enough history exists; falls back to a small,
    clearly-labeled flat percentage before then. Returns (None, None) if
    no defensible band can be computed yet (e.g. a zero threshold with too
    little history — 3% of zero is meaningless, so no leeway is granted
    rather than fabricating one). Built on get_effective_sigma() so the
    two share one definition of "how much this indicator naturally
    wobbles" -- any real-stdev case (full n>=20 OR the partial 3-19-day
    sample) scales it to a tighter band (NEAR_BAND_STDEV_FRACTION of
    sigma), since both are genuine measurements just at different
    confidence; the bootstrap case is already the right-sized band as-is
    (no further scaling), matching this function's pre-existing behavior
    exactly."""
    sigma, source = get_effective_sigma(cache, token, threshold)
    if sigma is None:
        return None, None
    if source.startswith("n=") or source.startswith("provisional, n="):
        return sigma * NEAR_BAND_STDEV_FRACTION, f"\u00b1{NEAR_BAND_STDEV_FRACTION}\u03c3 ({source})"
    return sigma, "provisional 3%"


def consecutive_buy_days(cache, token, direction, threshold):
    """How many of the most recent daily readings in this token's own
    rolling history were buy-favorable (crossed the threshold outright, or
    sat inside its near-threshold leeway band), counting back from today
    until the first day that wasn't. A second, independent signal shown
    next to today's status -- doesn't feed the tier system, WEIGHT_MAP, or
    the weighted verdict at all, just visible context. Uses today's
    threshold/band against every historical point rather than
    reconstructing each day's now-lost threshold, the same simplification
    the rest of this leeway system already makes."""
    hist_key = f"{token}__history"
    values = cache.get(hist_key, {}).get("values", [])
    if not values or direction not in ("low", "high") or threshold is None:
        return None
    band, _ = near_threshold_band(cache, token, threshold)
    count = 0
    for v in reversed(values):
        if direction == "low":
            favorable = v <= threshold or (band is not None and v <= threshold + band)
        else:
            favorable = v >= threshold or (band is not None and v >= threshold - band)
        if not favorable:
            break
        count += 1
    return count


def state_streak(cache, key, target_state, current_state, date=None):
    """Consecutive-calendar-day counter for a CATEGORICAL state (e.g. Hash
    Ribbons' CAPITULATION/RECOVERING/BUY SIGNAL), for indicators
    consecutive_buy_days() can't handle -- that function compares numeric
    history against a threshold, but Miner Capitulation's state isn't a
    number crossing a line, it's a label. Stores {"count": N, "last_date":
    ...} under f"{key}__streak" in cache, incrementing once per new
    calendar day `current_state == target_state` holds, resetting to 0
    otherwise -- same same-day-guard shape as history_append() (a same-day
    rerun doesn't double-count), and the same `date` override for
    backtest_indicators.py's simulated-day replay. Returns the count AFTER
    this call's update."""
    stream_key = f"{key}__streak"
    entry = cache.get(stream_key, {"count": 0, "last_date": None})
    day = date.isoformat() if date is not None else datetime.now(timezone.utc).date().isoformat()
    if entry.get("last_date") == day:
        pass  # same-day rerun: leave the count as whatever it already is today
    elif current_state == target_state:
        entry["count"] = entry.get("count", 0) + 1
        entry["last_date"] = day
    else:
        entry["count"] = 0
        entry["last_date"] = day
    cache[stream_key] = entry
    return entry["count"]

# token -> (endpoint slug [best guess, unverified], direction, threshold)
BG_METRICS = {
    "MVRV_Z":        ("mvrv-zscore",      "low",  0.0),
    "REALIZED_PRICE": ("realized-price",  None,   None),
    "PUELL":         ("puell-multiple",   "low",  0.5),
    "RESERVE_RISK":  ("reserve-risk",     "low",  0.002),
    "THERMOCAP":     ("thermocap-multiple", "low", None),
    "LTH_SOPR":      ("lth-sopr",         "low",  1.0),
    # Pi Cycle removed (v18): confirmed via BGeometrics' own chart page
    # description (charts.bgeometrics.com/pi_cycle.html) that this feed is
    # the Top-only variant (111-day vs 350-day SMA), not the genuine Bottom
    # variant (150-day EMA vs 471-day SMA x0.745, a completely different
    # calculation). A top-only signal has no use case on a dashboard built
    # specifically to call bottoms. The real Bottom variant would require
    # ~500+ days of price history to self-compute, more than CoinGecko's
    # free tier reliably supports — a possible future addition, not
    # implemented here.
    "NRPL":          ("nrpl-btc",         "low",  None),   # Net Realized P&L in BTC — confirmed-real slug (seen directly in your BGeometrics account's own API usage examples), not a guess like the metric it replaced
    "SUPPLY_PROFIT": ("supply-profit", None,   None),    # confirmed-real slug (BGeometrics API Playground/docs, Aug 2026) — % Supply in Loss = 100 - this, computed in main()
    "SOPR":          ("sopr",             None,   None),    # raw fetch only — used to derive an aSOPR estimate below, not shown directly
}
# v9: swapped VDD (an unconfirmed slug guess that was always context-only
# anyway) for NRPL-BTC, a metric this whole addition is grounded in: your
# uploaded forecaster-track-record report specifically recommends "realized-
# loss magnitude" as a confirmation signal for a genuine bottom (2022 flushed
# ~1.2M BTC in realized losses; mid-2026 had only ~187k — watch that gap
# close). NRPL (net realized profit/loss) is the closest confirmed-available
# proxy: deeply negative NRPL means realized losses are dominating realized
# profits, i.e. capitulation. It's the net figure, not the pure gross-loss
# figure the report cites, but it's built from the same underlying data and
# moves the same direction. No widely-cited fixed "buy" threshold exists for
# this specific metric, so it stays context-only (displayed, not scored in
# the verdict tally) rather than inventing a number — same honest treatment
# as Thermocap.
# This is 10 of 10 confirmed free hourly requests — zero spare again, a
# deliberate tradeoff (see chat) rather than an oversight. A manual re-run
# within the same hour will 429; wait ~an hour or use tomorrow's scheduled
# run. Drop a metric here if this becomes a real annoyance during testing.

# aSOPR estimation constant — see compute_asopr_estimate() below for the
# reasoning. Adjustable if better data on the dilution share ever surfaces.
ASOPR_DILUTION_SHARE = 0.30

# HONESTY UPDATE (Aug 2, 2026): a prior version of this file concluded Pi
# Cycle, VDD, and Supply in Loss were absent from BGeometrics entirely.
# That was based on an incomplete view of their metric list. Their full
# site navigation confirms chart pages exist for all three:
#   charts.bgeometrics.com/pi_cycle.html
#   charts.bgeometrics.com/vdd.html
#   charts.bgeometrics.com/supply_in_profit.html
# The API slugs above are inferred from those chart filenames, following
# the same underscore-to-hyphen pattern confirmed correct for the 6
# metrics that already work — but NOT independently verified against live
# API docs (still JS-rendered, still can't access them directly). If any
# of these three show "CHECK", check the Action log and this may need a
# slug tweak — same graceful fallback as always, nothing breaks.
# NOTE ON PI CYCLE: their nav lists it simply as "Pi Cycle" under a Price
# category, not "Pi Cycle Bottom" specifically. It's possible this is the
# more famous Pi Cycle TOP indicator rather than the bottom variant your
# ranking called for. If the reading looks like a top-signal instead of a
# bottom-signal once live, that's why — let me know and I'll investigate.
# aSOPR still confirmed absent — checked against BGeometrics' complete
# metric list (SOPR, NRPL, NUPL, Realized P&L Ratio all present; no
# adjusted/aSOPR variant anywhere) — stays manual, this one really is gone.
# This uses 9 of the confirmed 10/hour free-tier requests, leaving 1 as a
# real safety buffer — enough for one manual re-run within the same hour
# without hitting a 429.

# Known cycle anchor dates for the 1064/364-day rhythm check (UTC dates).
# Update PRIOR_BOTTOM/PRIOR_TOP if your own model's anchors change.
CYCLE_ANCHORS = {
    "last_cycle_top": date(2025, 10, 6),       # ~ATH October 2025
    "projected_bottom_offset_days": 386,        # per your existing 364-day-family model
}
ALL_TIME_HIGH_USD = 126296  # update if a new ATH prints


def _get_json(url, headers=None, timeout=15):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "btc-dashboard-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


# ---------------------------------------------------------------------------
# Coin Metrics Community data -- PRIMARY (scoring) source for MVRV Z-Score, Puell Multiple and
# Realized Price. Why: since ~11 Sep 2026 the free BGeometrics tier serves these three ~7 days late;
# Coin Metrics is ~1 day behind (yesterday's complete UTC day). Keyless, CC BY-NC 4.0.
# Coin Metrics' free tier has no CapRealUSD, so: realized cap = market cap / MVRV;
# Z = (market cap - realized cap) / expanding population std of market cap (BGeometrics' own
# definition, window unstated; expanding reproduces their 2026 values); realized price = realized
# cap / supply; Puell = daily issuance USD / mean of trailing 365 days incl. today.
#
# Source separation: the CM values live in their OWN history arrays (MVRV_Z_CM__history, PUELL_CM__history,
# REALIZED_PRICE_CM__history), rebuilt every run from the freshly fetched series with true data dates.
# They are never mixed with the BGeometrics arrays (MVRV_Z__history keeps accumulating the BG
# cross-check value; PUELL__history / REALIZED_PRICE__history are frozen). No fallback to BGeometrics
# for scoring in either direction: if Coin Metrics fails, the cached CM reading is shown as STALE and
# excluded from the verdict like any other STALE reading.
# ---------------------------------------------------------------------------
CM_BASE = "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
CM_METRICS = ("CapMVRVCur", "CapMrktCurUSD", "IssTotUSD", "SplyCur")
CM_MAX_PAGES = 6                 # budget: at most ~6 requests per run
CM_PAGE_GAP_SECONDS = 0.7        # free tier: 10 requests / 6 seconds
CM_MAX_AGE_DAYS = 3              # latest row older than this -> unavailable (stale)
CM_TOKENS = ("MVRV_Z", "PUELL", "REALIZED_PRICE")
# scoring token -> its Coin Metrics history/cache key base (history key = f"{base}__history")
CM_HIST_TOKENS = {"MVRV_Z": "MVRV_Z_CM", "PUELL": "PUELL_CM", "REALIZED_PRICE": "REALIZED_PRICE_CM"}
CM_ATTRIBUTION = (
    'Coin Metrics Community Data is the primary scoring source for MVRV Z-Score, '
    'Puell Multiple, and Realized Price. Licensed '
    '<a href="https://creativecommons.org/licenses/by-nc/4.0/" target="_blank">CC BY-NC 4.0</a>'
    ' (non-commercial; source: coinmetrics.io). Values shown are derived and modified by this dashboard.'
)

# Feature flags, both OFF. While False:
#  - the adaptive MVRV threshold never affects scoring or tranches (fixed <= 0.0 stays in force) even
#    though >= 365 days of Coin Metrics history now exist; it is computed and logged in SHADOW only;
#  - MVRV Momentum is not part of WEIGHT_MAP_MOMENTUM (display only, labelled shadow / not scored).
# Turning either on is a deliberate, separate decision (see README, Known limitations).
MVRV_ADAPTIVE_THRESHOLD_ACTIVE = False
MVRV_MOMENTUM_LIVE = False

# Cycle Top (Table 3) MVRV Z-Score threshold ceiling. PROVISIONAL, tuned to the Oct 2025 top: Coin Metrics Z
# peaked at 2.53 on 6 Oct 2025 (BTC close high ~$124.8K). The rolling 90th percentile of the 730-point Coin
# Metrics array was 2.71 on 14 Nov 2026 (the Nov 2024 - Feb 2025 peak sits inside that window), which would
# have missed that top, so the threshold is min(percentile, this ceiling). Revisit once a final window
# decision for the top-side percentile is made. Applies to the MVRV Z-Score Cycle Top row only.
MVRV_Z_TOP_THRESHOLD_CEILING = 1.5


def cap_top_threshold(token, threshold):
    """Cycle Top threshold after the provisional MVRV Z ceiling (identity for every other token / None)."""
    if token == "MVRV_Z" and threshold is not None:
        return min(threshold, MVRV_Z_TOP_THRESHOLD_CEILING)
    return threshold
# Marker on NEW VERDICT_HISTORY rows only: scoring inputs for MVRV Z / Puell / Realized Price switched from
# BGeometrics (~7 days old) to Coin Metrics (~1 day old) on this date. Old rows are never rewritten.
CM_SOURCE_BREAK_MARKER = "cm-2026-11"
SHADOW_WINDOWS = (("730", 730), ("1460", 1460), ("full", None))
SHADOW_LOG_MAX = 400


def cm_hist_token(token):
    """History-array key base for a scoring token (Coin Metrics key for the three migrated tokens)."""
    return CM_HIST_TOKENS.get(token, token)


def fetch_coinmetrics_rows():
    """Paged daily BTC history for CM_METRICS. Raises on any failure (caller degrades)."""
    url = f"{CM_BASE}?assets=btc&metrics={','.join(CM_METRICS)}&frequency=1d&page_size=10000"
    rows = []
    for page in range(CM_MAX_PAGES):
        data = _get_json(url, headers={"User-Agent": "btc-dashboard-bot/1.0"}, timeout=30)
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ValueError("malformed Coin Metrics response")
        rows.extend(data["data"])
        url = data.get("next_page_url")
        if not url:
            return rows
        time.sleep(CM_PAGE_GAP_SECONDS)
    raise ValueError("Coin Metrics history exceeded page budget")


def derive_coinmetrics_series(rows, run_date=None):
    """rows -> {"MVRV_Z": {date: z}, "PUELL": {date: p}, "REALIZED_PRICE": {date: rp}, "latest": date}.
    Raises ValueError('reason') on malformed rows, a missing metric, a stale latest row (older than
    CM_MAX_AGE_DAYS) or too little history."""
    run_date = run_date or run_date_utc()
    recs = []
    for r in rows:
        try:
            d = date.fromisoformat(str(r["time"])[:10])
            recs.append((d, {k: (float(r[k]) if r.get(k) not in (None, "") else None) for k in CM_METRICS}))
        except (KeyError, TypeError, ValueError):
            raise ValueError("malformed Coin Metrics row")
    recs.sort(key=lambda t: t[0])
    if not recs:
        raise ValueError("no rows")
    latest = recs[-1][0]
    age = (run_date - latest).days
    if age > CM_MAX_AGE_DAYS:
        raise ValueError(f"stale: latest row {latest} is {age} days old")
    n = sx = sx2 = 0.0
    z, rp = {}, {}
    for d, m in recs:
        mc, mv, sp = m["CapMrktCurUSD"], m["CapMVRVCur"], m["SplyCur"]
        if mc is None or not mv or not sp:
            continue
        n += 1
        sx += mc
        sx2 += mc * mc
        if n < 30:
            continue
        sd = math.sqrt(max((sx2 - sx * sx / n) / n, 0.0))
        if not sd:
            continue
        rc = mc / mv
        z[d] = (mc - rc) / sd
        rp[d] = rc / sp
    iss = {d: m["IssTotUSD"] for d, m in recs if m["IssTotUSD"] is not None}
    isd = sorted(iss)
    puell = {}
    run = 0.0
    for i, d in enumerate(isd):
        run += iss[d]
        if i >= 365:
            run -= iss[isd[i - 365]]
        if i >= 364 and (d - isd[i - 364]).days == 364:
            puell[d] = iss[d] / (run / 365)
    for name, ser in (("MVRV/market cap/supply", z), ("issuance", puell)):
        if latest not in ser:
            raise ValueError(f"latest row {latest} lacks {name} (missing metric or history)")
    if len(z) < MVRV_ADAPTIVE_MIN_DAYS:
        raise ValueError(f"short history: {len(z)} days of Z")
    return {"MVRV_Z": z, "PUELL": puell, "REALIZED_PRICE": rp, "latest": latest}


def derive_coinmetrics_crosscheck(rows, run_date=None):
    """Latest-day view of derive_coinmetrics_series(): {token: (value, 'YYYY-MM-DD')}."""
    ser = derive_coinmetrics_series(rows, run_date)
    d = ser["latest"].isoformat()
    return {"MVRV_Z": (round(ser["MVRV_Z"][ser["latest"]], 3), d),
            "PUELL": (round(ser["PUELL"][ser["latest"]], 3), d),
            "REALIZED_PRICE": (round(ser["REALIZED_PRICE"][ser["latest"]]), d)}


def rebuild_cm_history(cache, hist_token, series, round_to=6):
    """(Re)build cache[f"{hist_token}__history"] from a {date: value} series with TRUE data dates, trimmed
    to the length existing consumers expect. No run-date dedup, no accumulation: the array is a pure
    function of the freshly fetched series."""
    max_len = HISTORY_MAX_LEN_OVERRIDES.get(hist_token, HISTORY_MAX_LEN)
    items = sorted(series.items())[-max_len:]
    cache[f"{hist_token}__history"] = {
        "values": [round(float(v), round_to) for _, v in items],
        "dates": [d.isoformat() for d, _ in items],
        "last_date": items[-1][0].isoformat() if items else None,
        "source": "coinmetrics",
    }


def shadow_adaptive_thresholds(z_series, as_of, percentile=None):
    """Walk-forward adaptive MVRV thresholds (trailing data up to as_of only) for each SHADOW_WINDOWS
    window at the adaptive percentile. None per window while < MVRV_ADAPTIVE_MIN_DAYS points exist."""
    percentile = MVRV_ADAPTIVE_PERCENTILE if percentile is None else percentile
    vals = [z_series[d] for d in sorted(z_series) if d <= as_of]
    out = {}
    for label, win in SHADOW_WINDOWS:
        if len(vals) < MVRV_ADAPTIVE_MIN_DAYS:
            out[label] = None
        else:
            out[label] = compute_percentile(vals if win is None else vals[-win:], percentile)
    return out


_TIER_SHORT = {"st-strong-buy": "STRONG BUY", "st-buy": "BUY ZONE", "st-near": "BORDERLINE", "st-no": "NOT YET"}


def cm_scoring_inputs(values, cache, run_date=None):
    """Fetch Coin Metrics and set the PRIMARY scoring readings for MVRV Z, Puell and Realized Price.
    Never raises. On failure uses the cached CM reading labelled STALE (data date shown) and never
    falls back to BGeometrics."""
    series = None
    try:
        series = derive_coinmetrics_series(fetch_coinmetrics_rows(), run_date)
        values["CM_STATE"] = "ok"
    except Exception as e:                                   # timeout, 429, bad JSON, stale, short history ...
        values["CM_STATE"] = "unavailable"
        print(f"  Coin Metrics unavailable ({e}); using cached Coin Metrics readings, labelled STALE")
    values["CM_ATTRIBUTION"] = f'<div class="manual-line">Source: {CM_ATTRIBUTION}</div>' if series else ""
    specs = {"MVRV_Z": ("low", 0.0, 4), "PUELL": ("low", 0.5, 4), "REALIZED_PRICE": (None, None, 2)}
    for token, (direction, threshold, nd) in specs.items():
        ht = cm_hist_token(token)
        values[f"{token}_SRC"] = "CM"
        if series:
            latest = series["latest"]
            ser = series[token]
            val = round(ser[latest], nd)
            rebuild_cm_history(cache, ht, ser)
            cache_store(cache, ht, val, data_date=latest.isoformat())
            values[token] = val
            values[f"{token}_AS_OF"] = latest.isoformat()
            if direction is not None:
                label, css = status_pill(val, direction, threshold, cache=cache, token=ht)
            else:
                label, css = "CHECK", "st-mid"          # Realized Price status is set from spot in main()
        else:
            cached_val, cached_date = cache_lookup(cache, ht)
            if cached_val is not None:
                values[token] = cached_val
                values[f"{token}_AS_OF"] = cache_data_date(cache, ht)
                label, css = f"STALE ({cached_date})", "st-mid"
            else:
                values[token] = None
                values[f"{token}_AS_OF"] = None
                label, css = "CHECK", "st-mid"
        values[f"{token}_STATUS_LABEL"] = label
        values[f"{token}_STATUS_CLASS"] = css
        values[f"{token}_TARGET"] = target_for(token)
        print(f"  {token} (Coin Metrics, {values.get(token + '_AS_OF')}): {values[token]} -> {label}")
    # SHADOW adaptive thresholds (never scored)
    values["MVRV_Z_SHADOW"] = None
    values["MVRV_Z_SHADOW_CAPTION"] = ""
    if series:
        z_now = series["MVRV_Z"][series["latest"]]
        thr = shadow_adaptive_thresholds(series["MVRV_Z"], series["latest"])
        stat = {}
        for k, t in thr.items():
            if t is None:
                stat[k] = None
            else:
                stat[k] = _TIER_SHORT.get(status_pill(z_now, "low", t, cache=cache, token="MVRV_Z_CM")[1], "NOT YET")
        values["MVRV_Z_SHADOW"] = {"z": round(z_now, 4), "thresholds": {k: (None if v is None else round(v, 4)) for k, v in thr.items()},
                                   "statuses": stat, "data_date": series["latest"].isoformat()}
        if thr.get("1460") is not None:
            tip = "shadow, not scored. " + "; ".join(f"{k}d: {thr[k]:.2f} -> {stat[k].lower()}" if k != "full" else f"full: {thr[k]:.2f} -> {stat[k].lower()}" for k in thr if thr[k] is not None)
            values["MVRV_Z_SHADOW_CAPTION"] = (f'<div class="xcheck" title="{tip}">adaptive, shadow, not scored: '
                                               f'1460d = {thr["1460"]:.2f} -> {stat["1460"].lower()}</div>')
    return series


def record_shadow_log(cache, values, run_date=None):
    """Append (or same-day replace) one SHADOW_LOG entry: date, Z, shadow thresholds, would-be statuses and
    the MVRV Momentum would-be status. Observation only; nothing reads this to score."""
    sh = values.get("MVRV_Z_SHADOW")
    if not sh:
        return
    day = (run_date or run_date_utc()).isoformat()
    entry = {"date": day, "data_date": sh["data_date"], "mvrv_z": sh["z"], "thresholds": sh["thresholds"],
             "statuses": sh["statuses"],
             "momentum_would_be": values.get("MVRV_MOMENTUM_SHADOW_LABEL")}
    log = cache.setdefault("SHADOW_LOG", [])
    if log and log[-1].get("date") == day:
        log[-1] = entry
    else:
        log.append(entry)
    del log[:-SHADOW_LOG_MAX]


def crosscheck_caption_html(values, token):
    """Table 1 secondary captions under the MVRV Z reading: the BGeometrics background cross-check
    (informational) and the adaptive-threshold shadow line. Empty for every other token."""
    if token != "MVRV_Z":
        return ""
    bg = values.get("MVRV_Z_BG")
    if bg is None:
        out = '<div class="xcheck">BGeometrics cross-check unavailable</div>'
    else:
        stamp = values.get("MVRV_Z_BG_AS_OF")
        n = data_age_days(stamp)
        when = f"as of {parse_data_date(stamp).isoformat()} ({n} {'day' if n == 1 else 'days'} old)" if n is not None else "as of unknown"
        try:
            shown = f"{float(bg):.2f}"
        except (TypeError, ValueError):
            shown = str(bg)
        out = (f'<div class="xcheck">BGeometrics cross-check ({when}): {shown} '
               f'<span class="xcheck-tag">informational, not scored</span></div>')
    return out + (values.get("MVRV_Z_SHADOW_CAPTION") or "")


# ---------------------------------------------------------------------------
# 1. BGeometrics — 8 calls, safely under the 8/hour free cap
# ---------------------------------------------------------------------------
def _log_bg_rate_limit(slug, headers):
    """Log BGeometrics' rate-limit headers, if present, for whichever call
    just ran (success or failure) -- closes the observability gap where we
    could only ever see a 429 after the fact, never how close to it a
    healthy run was cutting things."""
    remaining_hour = headers.get("X-RateLimit-Remaining-Hour")
    remaining_day = headers.get("X-RateLimit-Remaining-Day")
    reset_hour = headers.get("X-RateLimit-Reset-Hour")
    if remaining_hour is not None or remaining_day is not None:
        print(f"    [{slug}] rate limit: {remaining_hour}/hour remaining, "
              f"{remaining_day}/day remaining, hour resets in {reset_hour}s")


def _bg_entry_data_date(entry):
    """The provider's own date stamp for a BGeometrics row: "d" (or "date"); falls back to
    unixTs (00:00 UTC of the stamped day). None when the row carries no usable stamp."""
    if not isinstance(entry, dict):
        return None
    for k in ("d", "date"):
        got = parse_data_date(entry.get(k))
        if got:
            return got.isoformat()
    for k in ("unixTs", "unixts", "unix_ts"):
        ts = entry.get(k)
        try:
            return datetime.fromtimestamp(float(ts), tz=timezone.utc).date().isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            continue
    return None


def fetch_bg_latest(slug):
    """Fetch and unwrap the latest value for one metric. Returns (value, data_date):
    data_date is the API row's own date stamp ("YYYY-MM-DD") or None when absent.

    Confirmed real response shape (per your live dashboard, Aug 2, 2026):
        [{"d": "2026-08-01", "unixTs": 1785542400, "mvrvZscore": 0.3471}]
    i.e. a list containing one dict, where the actual metric lives under a
    camelCase key that varies per indicator (mvrvZscore, realizedPrice,
    puellMultiple, etc.) alongside metadata keys (d, unixTs). This pulls
    the first value that isn't one of the known metadata keys, so it works
    regardless of the exact field name for any given metric.
    """
    url = f"{BG_BASE}/{slug}"
    METADATA_KEYS = {"d", "date", "unixts", "unix_ts", "timestamp", "time"}
    req = urllib.request.Request(url, headers={
        "User-Agent": "btc-dashboard-bot/1.0",
        "Authorization": f"Bearer {BG_KEY}",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            _log_bg_rate_limit(slug, resp.headers)
            data = json.loads(resp.read().decode())

        entry = None
        if isinstance(data, list) and data:
            last = data[-1]
            if isinstance(last, dict):
                entry = last
            else:
                return last, None  # bare value at the end of a plain list: no stamp available
        elif isinstance(data, dict):
            if "value" in data:
                return data["value"], _bg_entry_data_date(data)
            d = data.get("data")
            if isinstance(d, list) and d:
                last = d[-1]
                entry = last if isinstance(last, dict) else None
                if entry is None:
                    return last, None
            elif isinstance(d, dict):
                entry = d
            else:
                entry = data  # the top-level dict itself may be the entry

        if entry:
            for key, val in entry.items():
                if key.lower() not in METADATA_KEYS:
                    return val, _bg_entry_data_date(entry)
    except urllib.error.HTTPError as e:
        _log_bg_rate_limit(slug, e.headers)
        print(f"  ! {slug}: HTTP {e.code} — {e.reason}")
    except Exception as e:
        print(f"  ! {slug}: failed — {e}")
    return None, None


# ---------------------------------------------------------------------------
# 1a-top. Pi Cycle Top — genuinely new for the Cycle Top table (Table 3).
# The "pi-cycle" slug was removed from BG_METRICS entirely in v18 after
# confirming (via BGeometrics' own chart page) it's the TOP-only variant
# (111-day SMA vs. 350-day SMA x2), not the Bottom variant this dashboard
# needed at the time -- useless there, but exactly the real, standard,
# published Pi Cycle TOP formula needed here. Re-confirmed live before
# writing this: the endpoint still works, unauthenticated, same free tier
# (https://coincodex.com/bitcoin-pi-cycle-top-indicator/ for the public
# formula). Returns three raw fields per day (piSma111, piSma350x2,
# piSignal) -- richer than the single-value shape fetch_bg_latest() expects,
# so this needs its own small fetch rather than reusing that generic
# parser. The crossed/not-crossed state is computed here directly from the
# two raw SMA values rather than trusted from BGeometrics' own piSignal
# field: piSignal was 0 for the entire available ~4-year window when this
# was researched (no real crossover happened in that window -- the last
# one was April 2021), so its exact semantics couldn't be independently
# verified against a known historical crossover before shipping.
# ---------------------------------------------------------------------------
def fetch_pi_cycle_latest():
    """Latest day's (piSma111, piSma350x2, data_date) from BGeometrics' pi-cycle feed,
    or (None, None, None) on any fetch/parse failure. data_date = the row's own stamp or None."""
    url = f"{BG_BASE}/pi-cycle"
    try:
        data = _get_json(url, headers={
            "User-Agent": "btc-dashboard-bot/1.0",
            "Authorization": f"Bearer {BG_KEY}",
        })
        if isinstance(data, list) and data:
            last = data[-1]
            if isinstance(last, dict):
                sma111 = last.get("piSma111")
                sma350x2 = last.get("piSma350x2")
                if sma111 is not None and sma350x2 is not None:
                    return float(sma111), float(sma350x2), _bg_entry_data_date(last)
    except urllib.error.HTTPError as e:
        print(f"  ! pi-cycle: HTTP {e.code} — {e.reason}")
    except Exception as e:
        print(f"  ! pi-cycle: failed — {e}")
    return None, None, None


# ---------------------------------------------------------------------------
# 1b. Active Addresses Power-Law Deviation — self-computed, sourced from
#     BGeometrics but NOT via the metered v1/active-addresses REST endpoint.
#
#     Grounded in Santostasi's own stated methodology: Bitcoin's price,
#     hash rate, and active addresses are "all power laws of each other and
#     of time," and his fuller model builds a separate Price-vs-Active-
#     Addresses power law alongside the well-known Price-vs-Time one. This
#     measures that same relationship from the addresses side: how far
#     current network adoption sits below (or above) its own long-run
#     power-law trend against days since genesis.
#
#     HONESTY NOTE ON THE DATA SOURCE (verified directly in the BGeometrics
#     API Playground, Aug 2026, before writing any of this): the v1/active-
#     addresses REST endpoint genuinely supports startday/endday range
#     queries -- but the Playground's own Usage Guidelines state the free
#     tier caps historical range queries to the last 4 years. That cap
#     isn't just a smaller dataset -- fitting this regression on real data
#     confirmed it actively breaks the method: the last-4-years-only window
#     gives a NEGATIVE slope (implying active addresses shrink over time),
#     failing the basic sanity check that network adoption has grown, not
#     shrunk, since genesis. The full genesis-to-now history (fit on the
#     same real data) gives a sane positive slope (~2.5) with R^2 ~0.83.
#     So this pulls full history from the same static JSON file that feeds
#     BGeometrics' own public Active Addresses chart
#     (charts.bgeometrics.com/address_active_dark.html) instead -- genuinely
#     their data, just via the unmetered file their own chart frontend
#     reads, rather than the 10/hour-capped REST API. Bonus: this adds zero
#     calls against that budget, so BG_METRICS' existing 9-of-10 usage
#     (one spare call already reserved) is untouched.
# ---------------------------------------------------------------------------
GENESIS_DATE = date(2009, 1, 3)
ACTIVE_ADDR_CHART_JSON_URL = "https://charts.bgeometrics.com/files/addresses_active.json"


def days_since_genesis_for(d):
    return (d - GENESIS_DATE).days


def fit_power_law(xy_pairs):
    """Closed-form OLS fit of log(y) = intercept + slope*log(x) -- pure
    Python, no numpy. slope = covariance(x,y)/variance(x) (population
    covariance/variance, consistent with compute_stdev() elsewhere in this
    file). Returns (slope, intercept, r_squared), or (None, None, None) if
    there isn't enough usable data to fit."""
    pts = [(x, y) for x, y in xy_pairs if x and x > 0 and y and y > 0]
    if len(pts) < 30:
        return None, None, None
    xs = [math.log(x) for x, _ in pts]
    ys = [math.log(y) for _, y in pts]
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    covariance = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / n
    variance_x = sum((x - mean_x) ** 2 for x in xs) / n
    if variance_x == 0:
        return None, None, None
    slope = covariance / variance_x
    intercept = mean_y - slope * mean_x
    ss_res = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys))
    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    r_squared = (1 - ss_res / ss_tot) if ss_tot else None
    return slope, intercept, r_squared


def predict_power_law(slope, intercept, days):
    return math.exp(intercept + slope * math.log(days))


def fetch_active_addresses_full_history():
    """Full genesis-to-now (days_since_genesis, active_addresses, date)
    history, straight from BGeometrics' own chart data file -- see the
    HONESTY NOTE above for why this is used instead of the metered REST
    endpoint.

    UNDOCUMENTED-FILE RISK: unlike v1/active-addresses, this JSON file is
    not a versioned, documented API contract -- it's whatever BGeometrics'
    own chart frontend happens to fetch today (currently a bare
    [[unix_ms, value], ...] array). It could silently change shape, move,
    or disappear with no deprecation notice, unlike a real API endpoint.
    So this function trusts nothing about the response: a non-list top
    level, or any entry that doesn't parse as an ordered [ts, value] pair,
    is treated as a parse failure, never as data. A fetch exception OR an
    unexpected shape both return [] the same way -- the caller (main())
    can't tell them apart, which is intentional: both should degrade to
    the last-known-good cached value (labeled STALE) or, on a true
    first-ever failure, an honest N/A -- never a loud crash, and never
    silently-wrong numbers computed from garbage input.
    """
    try:
        raw = _get_json(ACTIVE_ADDR_CHART_JSON_URL)
    except Exception as e:
        print(f"  ! active-addresses full history fetch failed: {e}")
        return []
    if not isinstance(raw, list):
        print(f"  ! active-addresses full history: unexpected top-level shape "
              f"({type(raw).__name__}, expected a list) -- the file may have changed "
              f"format; treating this as a failed fetch rather than guessing at the data")
        return []
    points = []
    for entry in raw:
        try:
            ts_ms, val = entry[0], entry[1]
            if val is None or val <= 0:
                continue
            d = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).date()
            points.append((days_since_genesis_for(d), float(val), d))
        except (TypeError, ValueError, IndexError, KeyError):
            continue
    points.sort(key=lambda p: p[0])
    return points


def seed_active_addr_dev_history(cache, points, slope, intercept):
    """One-time bootstrap: seed the rolling-history cache (the same one
    rolling_threshold() reads for the percentile threshold) with a
    deviation value for every historical day in the fetched full-history
    series, computed under today's regression fit -- so this indicator can
    have a real percentile threshold from the very first run instead of a
    90-day wait, per the same rolling-percentile infrastructure Thermocap
    and NRPL already use. Only runs once: if history has already
    accumulated for this token (from a prior seed or organic daily
    appends), this is a no-op -- normal single-value-per-day
    history_append() takes over from there, identical to every other
    leeway-enabled indicator. Returns the number of days seeded (0 if it
    was a no-op or nothing usable was computed)."""
    hist_key = "ACTIVE_ADDR_DEV__history"
    if cache.get(hist_key, {}).get("values"):
        return 0
    deviations = []
    for days, val, _ in points:
        predicted = predict_power_law(slope, intercept, days)
        if predicted:
            deviations.append(round((val - predicted) / predicted * 100, 4))
    deviations = deviations[-HISTORY_MAX_LEN:]
    if deviations:
        cache[hist_key] = {"values": deviations}
    return len(deviations)


# ---------------------------------------------------------------------------
# 2. CoinGecko — Mayer Multiple + Drawdown magnitude
# ---------------------------------------------------------------------------
def fetch_coingecko_history(days=210):
    """Returns [(date, price), ...] ascending -- dated, unlike the bare
    float list this used to return. Callers that only need the values
    (Mayer/Drawdown/RSI/MACD/Bollinger/NVT/Miner-Cap -- none of which care
    which calendar day a given price belongs to) strip the date with
    `[p for _, p in dated]`. Kept dated at the source instead of adding a
    second fetch, since the MVRV-Z/price divergence detector needs real
    dates to line price local-minima up against MVRV_Z's own dated history
    -- this is the same CoinGecko response, same one API call, just no
    longer throwing the timestamp half away."""
    url = f"https://api.coingecko.com/api/v3/coins/bitcoin/market_chart?vs_currency=usd&days={days}&interval=daily"
    try:
        data = _get_json(url)
        prices = data.get("prices", [])  # [[ms_timestamp, price], ...]
        return [(datetime.fromtimestamp(p[0] / 1000, tz=timezone.utc).date(), p[1]) for p in prices if p[1]]
    except Exception as e:
        print(f"  ! coingecko history failed: {e}")
        return []


def compute_mayer_and_drawdown(price_history):
    if len(price_history) < 30:
        return None, None
    current = price_history[-1]
    window = price_history[-200:] if len(price_history) >= 200 else price_history
    ma200 = sum(window) / len(window)
    mayer = round(current / ma200, 3) if ma200 else None
    drawdown = round(((current - ALL_TIME_HIGH_USD) / ALL_TIME_HIGH_USD) * 100, 1)
    return mayer, drawdown


def resample_weekly(daily_prices):
    """Every 7th day, counted backward from today, to approximate weekly
    closes without needing a separate weekly data feed."""
    reversed_prices = daily_prices[::-1]
    weekly_reversed = reversed_prices[::7]
    return weekly_reversed[::-1]


def _ema_series(values, period):
    """Simplified EMA (seeds from the first value rather than waiting for a
    full-period SMA) — standard, slightly faster-converging approach, fine
    given ~48 weekly points feeding into this."""
    if not values:
        return []
    k = 2 / (period + 1)
    ema = [values[0]]
    for v in values[1:]:
        ema.append(v * k + ema[-1] * (1 - k))
    return ema


def compute_weekly_rsi(price_history, period=14):
    """Standard RSI (Wilder-style average gain/loss), computed on weekly
    closes rather than daily — matches how this indicator is actually used
    for macro cycle calls (per your Grok research, weekly RSI is what
    flagged the Dec 2022 bottom, not daily)."""
    weekly = resample_weekly(price_history)
    if len(weekly) < period + 1:
        return None
    deltas = [weekly[i] - weekly[i - 1] for i in range(1, len(weekly))]
    gains = [d if d > 0 else 0 for d in deltas]
    losses = [-d if d < 0 else 0 for d in deltas]
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 1)


def compute_weekly_macd(price_history, fast=12, slow=26, signal=9):
    """Standard MACD (12/26/9 EMA), computed on weekly closes. Returns
    (histogram, just_crossed_bullish)."""
    weekly = resample_weekly(price_history)
    if len(weekly) < slow + signal:
        return None, False
    ema_fast = _ema_series(weekly, fast)
    ema_slow = _ema_series(weekly, slow)
    macd_line = [f - s for f, s in zip(ema_fast, ema_slow)]
    signal_line = _ema_series(macd_line, signal)
    histogram = macd_line[-1] - signal_line[-1]
    prev_histogram = macd_line[-2] - signal_line[-2] if len(macd_line) > 1 else histogram
    just_crossed_bullish = prev_histogram <= 0 and histogram > 0
    return round(histogram, 1), just_crossed_bullish


def compute_weekly_macd_histogram_series(price_history, fast=12, slow=26, signal=9, lookback=3):
    """Table 2 (Momentum Shift) helper -- the trailing `lookback` weekly
    histogram values (most recent last), for the "Two-Bar Fade" slope
    check below. Same weekly-resampled EMA machinery as
    compute_weekly_macd() above (zero new data, zero new fetch), just
    exposing more of the already-computed histogram series instead of
    collapsing it to a single latest-vs-previous delta. Returns None if
    there isn't enough weekly history to fill the requested window."""
    weekly = resample_weekly(price_history)
    if len(weekly) < slow + signal + lookback - 1:
        return None
    ema_fast = _ema_series(weekly, fast)
    ema_slow = _ema_series(weekly, slow)
    macd_line = [f - s for f, s in zip(ema_fast, ema_slow)]
    signal_line = _ema_series(macd_line, signal)
    histogram = [m - s for m, s in zip(macd_line, signal_line)]
    return [round(h, 2) for h in histogram[-lookback:]]


def compute_bollinger(price_history, period=20, num_std=2):
    """Standard Bollinger Bands (20-period, 2 std dev), on weekly closes.
    Returns %B: 0 = touching lower band, 1 = touching upper band."""
    weekly = resample_weekly(price_history)
    if len(weekly) < period:
        return None
    window = weekly[-period:]
    ma = sum(window) / period
    variance = sum((x - ma) ** 2 for x in window) / period
    std = variance ** 0.5
    upper, lower = ma + num_std * std, ma - num_std * std
    if upper == lower:
        return None
    current = weekly[-1]
    percent_b = (current - lower) / (upper - lower)
    return round(percent_b, 3)


# ---------------------------------------------------------------------------
# 3. Blockchain.com — Production Cost + Miner Capitulation + NVT Golden Cross
# ---------------------------------------------------------------------------
def fetch_blockchain_stats():
    try:
        return _get_json("https://api.blockchain.info/stats")
    except Exception as e:
        print(f"  ! blockchain.info stats failed: {e}")
        return {}


def fetch_blockchain_chart(chart_name, days=100):
    url = f"https://api.blockchain.info/charts/{chart_name}?timespan={days}days&format=json&cors=true"
    try:
        data = _get_json(url)
        return [pt["y"] for pt in data.get("values", []) if pt.get("y") is not None]
    except Exception as e:
        print(f"  ! blockchain.info chart {chart_name} failed: {e}")
        return []


def compute_production_cost(stats):
    """Electricity-only production cost estimate. Two assumptions, both
    grounded in cited sources rather than picked arbitrarily:

    - Electricity cost ($0.05/kWh): this is Cambridge University's CBECI
      model's own stated assumption for global average miner electricity
      cost (ccaf.io/cbnsi/cbeci/methodology) — the most rigorous public
      academic source available.
    - Fleet efficiency (20 J/TH): sits in the middle of the range cited
      across current (2026) sources — newest-generation ASICs run near
      15 J/TH, while network-wide blended estimates (including older,
      still-active hardware) run as high as 28 J/TH. 20 J/TH is a
      reasonable current blended-fleet midpoint, adjustable at the top of
      this file.

    IMPORTANT SCOPE NOTE: this is an electricity-only estimate. It will
    read LOWER than headline "all-in" bank estimates like JPMorgan's
    (~$78,000 as of mid-2026), which also bake in hardware depreciation
    and corporate overhead on top of electricity. Both are legitimate;
    they're answering slightly different questions. Don't be alarmed if
    this number and a bank's headline number disagree — that's expected,
    not a bug.
    """
    try:
        # blockchain.info's "hash_rate" field is reported in GH/s; convert to TH/s
        hash_rate_th = stats["hash_rate"] / 1000.0
        minutes_between = stats.get("minutes_between_blocks", 10)
        n_blocks = stats.get("n_blocks_total", 0)
        halvings = n_blocks // 210000
        block_reward = 50 / (2 ** halvings)
        blocks_per_day = 1440 / minutes_between if minutes_between else 144
        daily_btc_issued = blocks_per_day * block_reward

        power_watts = hash_rate_th * ASSUMED_FLEET_EFFICIENCY_J_PER_TH
        daily_kwh = power_watts * 24 / 1000
        daily_cost_usd = daily_kwh * ASSUMED_ELECTRICITY_COST_USD_PER_KWH

        if daily_btc_issued == 0:
            return None, None
        cost_per_btc = daily_cost_usd / daily_btc_issued
        market_price = stats.get("market_price_usd")
        pct_vs_cost = round(((market_price - cost_per_btc) / cost_per_btc) * 100, 1) if market_price else None
        return round(cost_per_btc), pct_vs_cost
    except Exception as e:
        print(f"  ! production cost calc failed: {e}")
        return None, None


def compute_miner_capitulation(hashrate_history, price_history):
    """Full Hash Ribbons methodology (Charles Edwards, Capriole Investments,
    2019 — capriole.com/hash-ribbons-bitcoin-bottoms). Two parts, matching
    the original design exactly rather than a single simplified percentage:

    1. Hash rate state: 30-day SMA vs. 60-day SMA of network hashrate.
       - 30d crosses BELOW 60d -> capitulation begins
       - 30d crosses back ABOVE 60d -> capitulation ends / recovery
    2. Price momentum confirmation (Edwards' own recommended addition):
       10-day SMA vs. 20-day SMA of price. The full "buy signal" only
       fires when hash rate has just recovered above its 60d SMA AND
       price's 10d SMA is above its 20d SMA — capitulation alone isn't
       the signal, recovery + positive price momentum together is.

    Returns (state_label, hashrate_deviation_pct).
    """
    if len(hashrate_history) < 60:
        return None, None
    hr_ma30 = sum(hashrate_history[-30:]) / 30
    hr_ma60 = sum(hashrate_history[-60:]) / 60
    if hr_ma60 == 0:
        return None, None
    hr_deviation_pct = round(((hr_ma30 - hr_ma60) / hr_ma60) * 100, 2)
    hashrate_recovering = hr_ma30 > hr_ma60

    price_confirmed = False
    if len(price_history) >= 20:
        price_ma10 = sum(price_history[-10:]) / 10
        price_ma20 = sum(price_history[-20:]) / 20
        price_confirmed = price_ma10 > price_ma20

    if not hashrate_recovering:
        state = "CAPITULATION"
    elif hashrate_recovering and price_confirmed:
        state = "BUY SIGNAL"
    else:
        state = "RECOVERING"
    return state, hr_deviation_pct


def compute_nvt_golden_cross(price_history, tx_volume_history, approx_supply=19_900_000):
    """Exact published CryptoQuant formula (userguide.cryptoquant.com/
    cryptoquant-metrics/network/nvt-golden-cross), not an approximation of it:

        NVT = Market Cap / Transaction Volume
        NVT_diff = NVT(10-day MA) - NVT(30-day MA)
        NVT_GC = NVT_diff / (300-day moving standard deviation of NVT_diff)

    Interpretation per CryptoQuant: > 2.2 = overpriced (short/top signal),
    < -1.6 = underpriced (long/bottom signal).

    Needs a long history (300+30 days minimum) to compute the rolling
    standard deviation properly — this is why the CoinGecko/Blockchain.com
    fetches request ~340 days rather than 60.
    """
    n = min(len(price_history), len(tx_volume_history))
    if n < 330:
        print(f"  ! only {n} days of history available, need 330+ for a proper NVT_GC — skipping")
        return None

    prices = price_history[-n:]
    volumes = tx_volume_history[-n:]
    nvt_series = [(p * approx_supply) / v for p, v in zip(prices, volumes) if v]
    if len(nvt_series) < 330:
        return None

    # Build the daily NVT_diff series (10d MA - 30d MA) for the last 300+ days
    nvt_diff_series = []
    for i in range(30, len(nvt_series)):
        window = nvt_series[: i + 1]
        ma10 = sum(window[-10:]) / 10
        ma30 = sum(window[-30:]) / 30
        nvt_diff_series.append(ma10 - ma30)

    if len(nvt_diff_series) < 300:
        return None

    recent_diffs = nvt_diff_series[-300:]
    mean_diff = sum(recent_diffs) / len(recent_diffs)
    variance = sum((x - mean_diff) ** 2 for x in recent_diffs) / len(recent_diffs)
    std_dev = variance ** 0.5
    if std_dev == 0:
        return None

    latest_diff = nvt_diff_series[-1]
    return round(latest_diff / std_dev, 2)


# ---------------------------------------------------------------------------
# 4. Alternative.me — Fear & Greed
# ---------------------------------------------------------------------------
def fetch_fear_greed():
    try:
        data = _get_json("https://api.alternative.me/fng/?limit=1&format=json")
        entry = data["data"][0]
        return entry["value"], entry["value_classification"]
    except Exception as e:
        print(f"  ! fear & greed failed: {e}")
        return None, None


# ---------------------------------------------------------------------------
# 4b. Polymarket Gamma API — live Bitcoin prediction-market odds, bucketed
#     into your requested horizons. Free, keyless, a totally separate
#     service from BGeometrics — zero impact on that 10/hour budget.
#
#     Per your uploaded forecaster-track-record report: prediction markets
#     are "the only source with demonstrated multi-month calibration" for
#     Bitcoin specifically, but they are NOT a forecast — just the crowd's
#     current probability, prone to overconfidence right at a threshold.
#     This section is deliberately NOT scored in the weighted verdict below
#     — it's shown as its own context section, exactly as the report
#     recommends using it.
# ---------------------------------------------------------------------------
POLYMARKET_BASE = "https://gamma-api.polymarket.com"

# Target horizons in days, and a matching-window tolerance so we don't force
# a bad match if nothing genuinely close exists for a given bucket.
HORIZONS = {
    "WEEKLY":    (7,   4),    # target 7 days, accept anything within +-4
    "BIWEEKLY":  (14,  5),
    "MONTHLY":   (30,  10),
    "QUARTERLY": (90,  25),
    "YEARLY":    (365, 60),
}
MIN_VOLUME_USD = 25_000  # ignore illiquid/noise markets below this

# Short-interval "will BTC be up or down in the next 15m/1h/4h" markets are
# created continuously (Polymarket spins up a fresh one every interval) and
# their end dates never land anywhere near our weekly-through-yearly
# horizons anyway — but on an unsorted page they can make up the bulk of
# the events returned, crowding out the much rarer longer-dated markets we
# actually want. Filtered out by slug pattern before any horizon matching.
_SHORT_INTERVAL_SLUG_MARKERS = ("-updown-", "-up-or-down-", "up-or-down-in-the-next")


def _is_short_interval_market(title, slug):
    haystack = f"{title} {slug}".lower()
    return any(marker in haystack for marker in _SHORT_INTERVAL_SLUG_MARKERS)


def fetch_polymarket_btc_events():
    """Filtered client-side for Bitcoin/BTC markets — the Gamma API has no
    free-text search that works reliably against this event list (a ?q=
    param is silently ignored on /events), so this is the correct
    approach, not a shortcut.

    HONESTY NOTE (fixed after the dashboard shipped 100% "no liquid market
    found" for every horizon, then re-verified before this fix shipped —
    the first diagnosis of this bug was partly wrong and worth being
    upfront about):

    A prior fix attempt claimed "order=volume was wrong, Polymarket's docs
    use order=volume24hr." That claim doesn't hold up: Polymarket's own
    official GitHub examples repo (github.com/Polymarket/agent-skills)
    documents the valid /events sort values as volume_24hr, volume,
    liquidity, start_date, end_date, competitive, closed_time — meaning
    "volume" alone was already a valid, real sort value the whole time,
    and "volume24hr" (no underscore) isn't in that documented list at all.
    So that specific "fix" likely wouldn't have changed anything.

    The actual, verified fix: Polymarket has an official Crypto category
    tag (tag_id=21, confirmed via Polymarket's own safe-wallet-integration
    GitHub repo) that lets the API filter server-side for crypto-relevant
    events, instead of scanning hundreds of generic events (most of which
    are sports/politics/etc, not crypto) and hoping enough Bitcoin ones
    turn up in a fixed-size page. Combined with the confirmed-real
    short-interval slug pattern "btc-updown-{interval}-{timestamp}"
    (Grokipedia's Gamma API writeup, cross-referenced against Polymarket's
    own API guide) for filtering those out before matching, this should
    reliably surface the actual weekly/monthly/quarterly/yearly markets
    regardless of whatever the API's default/sort ordering happens to be —
    since the matching logic below scans every returned candidate itself
    rather than trusting page order, sort-parameter correctness was never
    actually load-bearing for this function's correctness in the first
    place.

    Uses the documented keyset pagination endpoint (confirmed via
    docs.polymarket.com's own OpenAPI spec, including the exact
    next_cursor/after_cursor field names used below) with the tag_id=21
    filter, paging through multiple batches for full coverage. Falls back
    to the legacy flat /events endpoint (also tag_id=21-filtered) if the
    keyset endpoint's shape ever changes — belt and suspenders rather than
    a single fragile assumption.

    Returns (events, fetch_succeeded). fetch_succeeded=False means every
    fetch attempt failed (network error, bad response shape) — distinct
    from a successful request that just happened to find zero BTC events,
    which is a legitimate (if unlikely) outcome, not a failure to fall
    back from."""
    MAX_PAGES = 6
    PAGE_LIMIT = 100
    CRYPTO_TAG_ID = 21  # confirmed via Polymarket/safe-wallet-integration (github.com/Polymarket)
    all_events = []
    cursor = None
    fetched_any_page = False

    for _ in range(MAX_PAGES):
        url = f"{POLYMARKET_BASE}/events/keyset?active=true&closed=false&tag_id={CRYPTO_TAG_ID}&limit={PAGE_LIMIT}"
        if cursor:
            url += f"&after_cursor={cursor}"
        try:
            data = _get_json(url, headers={"User-Agent": "btc-dashboard-bot/1.0"})
        except Exception as e:
            print(f"  ! Polymarket keyset fetch failed: {e}")
            break

        fetched_any_page = True
        page_events = data.get("events") if isinstance(data, dict) else None
        if page_events is None:
            print("  ! Polymarket keyset response missing 'events', stopping pagination")
            break

        all_events.extend(page_events)
        cursor = data.get("next_cursor")
        if not cursor or not page_events:
            break

    if not fetched_any_page or not all_events:
        # Fall back to the legacy flat endpoint, same tag_id filter —
        # kept only as a safety net, not the primary path. Deliberately
        # omits the order param: it's not load-bearing for correctness
        # here (see docstring), and its exact valid spelling is genuinely
        # ambiguous across Polymarket's own documentation.
        legacy_url = f"{POLYMARKET_BASE}/events?active=true&closed=false&tag_id={CRYPTO_TAG_ID}&limit=300"
        try:
            data = _get_json(legacy_url, headers={"User-Agent": "btc-dashboard-bot/1.0"})
            if isinstance(data, list):
                all_events = data
            else:
                print("  ! Polymarket legacy fallback returned an unexpected shape too")
                return [], False
        except Exception as e:
            print(f"  ! Polymarket legacy fallback also failed: {e}")
            return [], (fetched_any_page and not all_events)  # honest: True only if we got a valid-but-empty page

    btc_events = []
    for event in all_events:
        title = (event.get("title") or event.get("question") or "")
        slug = event.get("slug") or ""
        haystack = f"{title} {slug}".lower()
        if "bitcoin" not in haystack and "btc" not in haystack:
            continue
        if _is_short_interval_market(title, slug):
            continue
        btc_events.append(event)

    print(f"  Polymarket: scanned {len(all_events)} events across pagination, "
          f"kept {len(btc_events)} non-short-interval BTC/Bitcoin events")
    return btc_events, True


def _parse_json_field(raw):
    """outcomes/outcomePrices arrive as JSON-encoded STRINGS, not native
    arrays or lists — a documented Gamma API quirk. Decode defensively."""
    if raw is None:
        return None
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _extract_markets(events):
    """Flatten events -> individual markets, pulling the fields we need and
    parsing the JSON-string-encoded ones, skipping anything malformed."""
    markets = []
    for event in events:
        for m in event.get("markets", []) or []:
            question = m.get("question") or event.get("title") or "Untitled market"
            end_date_str = m.get("endDate") or event.get("endDate")
            if not end_date_str:
                continue
            try:
                end_date = datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
            except ValueError:
                continue

            outcomes = _parse_json_field(m.get("outcomes")) or ["Yes", "No"]
            prices = _parse_json_field(m.get("outcomePrices"))
            if not prices or len(prices) < 2:
                continue
            try:
                yes_price = float(prices[0])
            except (TypeError, ValueError):
                continue

            volume = m.get("volume") or event.get("volume") or 0
            try:
                volume = float(volume)
            except (TypeError, ValueError):
                volume = 0.0
            if volume < MIN_VOLUME_USD:
                continue

            markets.append({
                "question": question,
                "yes_label": outcomes[0] if len(outcomes) > 0 else "Yes",
                "yes_pct": round(yes_price * 100, 1),
                "end_date": end_date,
                "volume": volume,
                "slug": m.get("slug") or event.get("slug") or "",
            })
    return markets


def build_polymarket_buckets(cache=None):
    """For each target horizon, find the BTC market whose expiry is closest
    to that many days out, within the tolerance window, above the volume
    floor. Returns a dict of template-ready values — every bucket that has
    no reasonable match is explicitly None, not a forced bad guess.

    If the fetch itself failed (network error, bad response), falls back
    to cached bucket results from a prior successful run where available,
    clearly labeled as stale. A legitimate "no close market this horizon"
    result on a successful fetch is NOT treated as a failure — that's an
    honest, current, non-error outcome and shouldn't be overridden with
    old cached data."""
    if cache is None:
        cache = {}
    events, fetch_ok = fetch_polymarket_btc_events()
    markets = _extract_markets(events)
    now = datetime.now(timezone.utc)

    result = {}
    for horizon, (target_days, tolerance) in HORIZONS.items():
        best = None
        best_diff = None
        for m in markets:
            days_out = (m["end_date"] - now).days
            if days_out < 0:
                continue
            diff = abs(days_out - target_days)
            if diff > tolerance:
                continue
            # Prefer the closest match; break ties by higher volume
            if best is None or diff < best_diff or (diff == best_diff and m["volume"] > best["volume"]):
                best = m
                best_diff = diff

        prefix = f"POLY_{horizon}"
        cache_key = f"poly_{horizon.lower()}"
        if best:
            result[f"{prefix}_QUESTION"] = best["question"]
            result[f"{prefix}_YES_LABEL"] = best["yes_label"]
            result[f"{prefix}_YES_PCT"] = best["yes_pct"]
            result[f"{prefix}_DATE"] = best["end_date"].strftime("%Y-%m-%d")
            result[f"{prefix}_VOLUME"] = f"{best['volume']:,.0f}"
            result[f"{prefix}_FOUND"] = True
            cache_store(cache, cache_key, {
                "question": best["question"], "yes_label": best["yes_label"],
                "yes_pct": best["yes_pct"], "date": best["end_date"].strftime("%Y-%m-%d"),
                "volume": f"{best['volume']:,.0f}",
            })
        elif not fetch_ok:
            cached_val, cached_date = cache_lookup(cache, cache_key)
            if cached_val:
                result[f"{prefix}_QUESTION"] = f"{cached_val['question']} (STALE — cached {cached_date})"
                result[f"{prefix}_YES_LABEL"] = cached_val["yes_label"]
                result[f"{prefix}_YES_PCT"] = cached_val["yes_pct"]
                result[f"{prefix}_DATE"] = cached_val["date"]
                result[f"{prefix}_VOLUME"] = cached_val["volume"]
                result[f"{prefix}_FOUND"] = True
                print(f"  {horizon}: live fetch failed, using cached market from {cached_date}")
            else:
                result[f"{prefix}_QUESTION"] = "Polymarket fetch failed and no cached fallback available"
                result[f"{prefix}_YES_LABEL"] = "—"
                result[f"{prefix}_YES_PCT"] = "—"
                result[f"{prefix}_DATE"] = "—"
                result[f"{prefix}_VOLUME"] = "—"
                result[f"{prefix}_FOUND"] = False
        else:
            # Fetch succeeded, genuinely no close-enough market — honest, not an error
            result[f"{prefix}_QUESTION"] = "No liquid BTC market found near this horizon"
            result[f"{prefix}_YES_LABEL"] = "—"
            result[f"{prefix}_YES_PCT"] = "—"
            result[f"{prefix}_DATE"] = "—"
            result[f"{prefix}_VOLUME"] = "—"
            result[f"{prefix}_FOUND"] = False

    return result


# ---------------------------------------------------------------------------
# 5. Cycle rhythm — pure calendar math, no API
# ---------------------------------------------------------------------------
def compute_cycle_rhythm():
    today = datetime.now(timezone.utc).date()
    days_since_top = (today - CYCLE_ANCHORS["last_cycle_top"]).days
    projected = CYCLE_ANCHORS["last_cycle_top"]
    from datetime import timedelta
    projected_bottom = CYCLE_ANCHORS["last_cycle_top"] + timedelta(
        days=CYCLE_ANCHORS["projected_bottom_offset_days"]
    )
    days_to_projected = (projected_bottom - today).days
    return days_since_top, projected_bottom.isoformat(), days_to_projected


def compute_asopr_estimate(sopr_val):
    """Model an aSOPR estimate from plain SOPR, grounded in Glassnode's own
    documented mechanism rather than treating SOPR as a bare substitute.

    Glassnode's aSOPR docs state that UTXOs under 1 hour old consistently
    represent 20-40% of daily on-chain volume, trade at approximately
    breakeven (ratio ~1.0), and "dilute" the aggregate SOPR toward 1 —
    which is exactly why aSOPR (which excludes them) reads as "more
    responsive, and generally of greater magnitude than the equivalent
    SOPR." That's a solvable relationship, not just a vague correlation:

        SOPR ≈ (dilution_share × 1.0) + (1 − dilution_share) × aSOPR
        => aSOPR ≈ (SOPR − dilution_share) / (1 − dilution_share)

    Using the midpoint of Glassnode's stated 20-40% range (30%) as the
    dilution share. Verified against the documented behavior before
    shipping: breakeven maps to breakeven, and deviations from 1.0 get
    consistently amplified (~1.43x at 30% dilution) in the correct
    direction — matching the "more responsive, greater magnitude"
    description exactly, not just directionally.

    This is a modeled estimate, not a licensed feed — labeled as such on
    the dashboard. The true metric requires per-UTXO lifespan data that
    no free source provides.
    """
    if sopr_val is None:
        return None
    try:
        s = float(sopr_val)
        return round((s - ASOPR_DILUTION_SHARE) / (1 - ASOPR_DILUTION_SHARE), 4)
    except (TypeError, ValueError):
        return None


def _distance_note(v, threshold, direction):
    """How far a non-buy-favorable reading sits from its threshold, as a
    percentage where the threshold is meaningfully non-zero, or an
    absolute distance for a zero threshold (a % of zero is meaningless)."""
    if threshold == 0:
        gap = abs(v - threshold)
        return f" ({round(gap, 3)} away from threshold)"
    pct_away = abs((v - threshold) / threshold) * 100
    return f" ({round(pct_away, 1)}% away from threshold)"


def status_pill(value, direction, threshold, cache=None, token=None):
    """direction='low': buy-favorable at or below threshold. direction='high':
    buy-favorable at or above threshold. Four tiers when cache+token are
    supplied: a reading that crossed by >=STRONG_BUY_STDEV_FRACTION sigma
    (via get_effective_sigma()) is st-strong-buy -- a real buy signal,
    just a stronger one, counted identically to st-buy everywhere. A
    reading just outside the threshold, within near_threshold_band(),
    still counts as buy-favorable but is labeled and styled distinctly
    (st-near, "BORDERLINE BUY") so it's never mistaken for a clean,
    fully-crossed reading -- but it IS a real buy signal, not a maybe.
    Omit cache/token for the old, exact-only two-tier behavior."""
    if value is None or direction is None or threshold is None:
        return "CHECK", "st-mid"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "CHECK", "st-mid"

    if direction == "low":
        if v <= threshold:
            if cache is not None and token is not None:
                sigma, source = get_effective_sigma(cache, token, threshold)
                if sigma and (threshold - v) >= STRONG_BUY_STDEV_FRACTION * sigma:
                    return f"STRONG BUY ({STRONG_BUY_STDEV_FRACTION}σ+, {source})", "st-strong-buy"
            return "BUY ZONE", "st-buy"
        if cache is not None and token is not None:
            band, source = near_threshold_band(cache, token, threshold)
            if band is not None and v <= threshold + band:
                return f"BORDERLINE BUY ({source})", "st-near"
        return f"NOT YET{_distance_note(v, threshold, direction)}", "st-no"

    if direction == "high":
        if v >= threshold:
            if cache is not None and token is not None:
                sigma, source = get_effective_sigma(cache, token, threshold)
                if sigma and (v - threshold) >= STRONG_BUY_STDEV_FRACTION * sigma:
                    return f"STRONG BUY ({STRONG_BUY_STDEV_FRACTION}σ+, {source})", "st-strong-buy"
            return "ELEVATED", "st-buy"
        if cache is not None and token is not None:
            band, source = near_threshold_band(cache, token, threshold)
            if band is not None and v >= threshold - band:
                return f"BORDERLINE BUY ({source})", "st-near"
        return f"NORMAL{_distance_note(v, threshold, direction)}", "st-no"

    return "CHECK", "st-mid"


# ---------------------------------------------------------------------------
# 6. Verdict synthesis — mechanical, transparent aggregation across every
#    indicator this run actually produced a real (non-CHECK) reading for.
#    NOT a prediction — a weighted tally of the same rows shown above,
#    using the weights from your own ranked list. See the disclaimer this
#    function always attaches.
# ---------------------------------------------------------------------------
WEIGHT_MAP = {
    # Tier 1 — highest-ranked, closest in spirit to Power Law (weight 3)
    "MVRV_Z": 3, "PUELL": 3,
    # NOTE: Price vs. Realized Price is intentionally NOT in this dict.
    # It's mathematically the un-normalized precursor to MVRV Z-Score
    # (spot/realized price IS the raw MVRV ratio; the Z-score is that same
    # ratio standardized against its own volatility) — scoring both would
    # double-count one underlying signal. Still fetched, still displayed
    # with its own real BUY ZONE/NOT YET status, just excluded from the
    # weighted verdict tally.
    "RESERVE_RISK": 2.5,
    # Tier 2 — solid on-chain (weight 2)
    # NOTE: Thermocap and Pi Cycle are also intentionally NOT in this dict
    # (moved out in v15) — they never actually score (no defensible fixed
    # threshold exists for either), so leaving them in WEIGHT_MAP was
    # inconsistent: it inflated the total weight pool's denominator with
    # weight that could never be earned. Same treatment as NRPL, Drawdown,
    # and Cycle Rhythm now — displayed, ranked, explicitly N/A on weight.
    # LTH-SOPR vs aSOPR redundancy, evaluated (v18): both are SOPR-family
    # profit/loss-realization ratios, but cover genuinely different holder
    # cohorts (LTH-SOPR = long-term holders only; aSOPR = the full holder
    # base, minus <1hr noise) — not the same-ratio-twice case that Realized
    # Price/MVRV Z-Score was. Full removal of either would lose real,
    # non-duplicate information (different cohorts often move at different
    # times — LTH-SOPR tends to lag as long-term holders capitulate last).
    # But there IS a real, moderate overlap (all-holder SOPR mathematically
    # contains long-term-holder activity as a blended-in subset), and
    # aSOPR carries additional uncertainty as a modeled estimate rather
    # than a directly-measured feed. Net verdict: discount, don't remove.
    "LTH_SOPR": 2, "NVT_GC": 2, "ASOPR_EST": 1.5,
    "PROD_COST": 2.5,
    # Tier 3 — behavioral/technical (weight 1.5)
    "MINER_CAP": 1.5,
    # Tier 4 — sentiment/blunt technicals (weight 1)
    # Note: Mayer, RSI, and Bollinger are mutually correlated (all derived
    # from the same underlying price series, just different windows) —
    # flagged honestly, but left unchanged since further discounting an
    # already-minimal weight has little practical effect and risks false
    # precision rather than reflecting a real finding.
    "SUPPLY_LOSS": 1, "MAYER": 1, "RSI": 1, "FNG": 1, "BOLLINGER": 1,
    # MACD discounted from 1.5 to 1.0 (evidence-based, not a redundancy/
    # confidence-tier discount like aSOPR's above): backtest_indicators.py
    # found a near-coin-flip 46.7% success rate at 365 days and a negative
    # average return at 90 days (-11.5%) across 20 real firing events —
    # weak enough forward performance to warrant a real discount, not just
    # a "different holder cohort" or "not yet fully validated" caveat.
    # NVT Golden Cross and Active Addresses also showed mixed backtest
    # results but are left untouched for now — under observation, not
    # adjusted yet.
    "MACD": 1.0,
}

# ---------------------------------------------------------------------------
# WEIGHT_MAP_TOP — Table 3's own, genuinely separate weight pool for the
# Cycle TOP table. Deliberately NOT merged with WEIGHT_MAP: Table 1 and
# Table 3 must each be able to independently report "my phase is active"
# (e.g. Table 1 at 40% bottom-confluence while Table 3 sits at 10%
# top-confluence is a perfectly normal, meaningful mid-cycle reading —
# a shared pool would make that unrepresentable). For indicators whose
# RAW VALUE is shared with Table 1 (MVRV Z-Score, Puell, Reserve Risk,
# Thermocap, RSI, Bollinger %B, Mayer, Fear & Greed, NVT Golden Cross),
# the underlying fetch/compute happens exactly once in main() and the SAME
# rolling-history cache key (e.g. "MVRV_Z__history") is reused for both
# tables' sigma/leeway calculations -- only the comparison direction and
# threshold differ. Starts EMPTY: Phase 2 builds every indicator as
# real-but-unweighted first (DISPLAYABLE_BUT_UNWEIGHTED_TOP /
# NO_SIGNAL_STATUS_TOP below), exactly the discipline the Realized Price/
# Drawdown lesson established on Table 1 -- a real status has to exist and
# be tested before it goes anywhere near a weight.
#
# PHASE 3 — tier-confidence weight assignment. Same three-tier framework
# already established for Table 1 (Tier 1 mathematically-derived, Tier 2
# established-but-less-certain, Tier 3 novel/unproven), applied fresh here
# rather than assuming a token's bottom-table tier carries over:
#
#   MVRV_Z, PUELL (1.5 each once bootstrapped): NOT weighted the same as
#   Thermocap/NRPL's underlying metric quality would suggest on its own --
#   deliberately matched to Thermocap/NRPL's own Tier-3 weight (1.5)
#   instead. Reasoning (revised after review): the percentile mechanism has
#   ZERO validating data in either direction for a top-side call, since no
#   full cycle top exists inside the available ~4-year BGeometrics window --
#   that's a stronger case for starting conservative than a thin-but-real
#   evidence base (like MACD's evidence-based discount) would be. There's
#   no principled reason a top-side percentile mechanism deserves more
#   initial trust than the bottom-side one did before ITS OWN track record
#   existed (Thermocap/NRPL started at 1.5, not higher). NOT static entries
#   below -- like Thermocap/NRPL on Table 1, these join WEIGHT_MAP_TOP
#   conditionally at runtime in main(), only once their percentile
#   threshold actually has enough history (n>=90) to be real. A static
#   entry here would let them count toward the weight pool and percentage
#   share while still showing "BUILDING HISTORY" with no real signal --
#   exactly the bug class Thermocap/NRPL's own conditional-join pattern
#   exists to prevent.
#
#   RESERVE_RISK (1.5): a real, published top threshold exists (>0.02), but
#   single-sourced at Medium confidence per Phase 1 -- discounted well below
#   its Tier-1 bottom-table weight (2.5) for that citation gap specifically.
#
#   THERMOCAP (1.0): weakest Phase 1 citation of the set (32x-64x range
#   across just the two 2021 tops alone -- no defensible single number even
#   as a reference point, unlike NRPL/Thermocap's bottom-table ~4x). Same
#   percentile mechanism as MVRV_Z/Puell above (also a conditional runtime
#   join, not a static entry, for the same bootstrap-honesty reason), but
#   the underlying concept's top-side citation is markedly weaker -- floor
#   tier once it does join, one notch below MVRV_Z/Puell's 1.5.
#
#   NVT_GC (2.0): exact same published CryptoQuant formula as Table 1's
#   NVT_GC (also weight 2.0 there). Originally discounted to 1.5 to price
#   around a real gap -- the >2.2 boolean wasn't routed through
#   status_pill(), so it had none of the leeway/sigma/strong-signal tiering
#   every other Table 3 indicator gets. Checked whether that gap could be
#   fixed directly instead of priced around: it could, straightforwardly --
#   status_pill(nvt_gc_val, "high", 2.2, cache=cache, token="NVT_GC") uses
#   the exact same shared "NVT_GC__history" cache/token as every other
#   Table 3 indicator, no new machinery needed. (This is NOT the same as
#   Table 1's own hardcoded OVERPRICED branch, which is deliberately kept
#   OUT of status_pill() for a different reason -- that call's leeway is
#   calibrated for Table 1's buy-side -1.6 case, and running an overpriced
#   reading through it would attach buy-favorable-flavored "BORDERLINE BUY"
#   language to a bottom-focused table's high reading. Table 3's >2.2,
#   direction="high" IS the actual comparison this table cares about, so
#   routing it through status_pill() here is correct, not a repeat of that
#   mistake.) With the actual gap resolved rather than priced around, full
#   weight (2.0) is now justified on the same basis as Table 1's NVT_GC:
#   same formula, same data, same leeway machinery, same confidence.
#
#   RSI, BOLLINGER, MAYER (1.0 each): same "generic, mutually-correlated,
#   all derived from the same underlying price series" reasoning Table 1
#   already applies to this exact trio at its own floor tier (weight 1) --
#   applied symmetrically here despite Mayer's individually strong Trace-
#   Mayer citation, for consistency with that established precedent.
#
#   FNG (1.0): matches Table 1's own "genuine contrarian signal, but weak
#   standalone trigger" floor-tier treatment of Fear & Greed.
#
#   PI_CYCLE_TOP: NOT included -- stays fully display-only. Per Phase 1,
#   BGeometrics' own piSignal field could not be independently verified
#   against a known historical crossover (zero crossovers occurred in the
#   ~4-year available window), this dashboard computes the crossed/not-
#   crossed state itself rather than trusting that field, and the metric
#   has zero track record in this specific implementation (previously
#   removed from the bottom table entirely). Per your own instruction --
#   "Pi Cycle Top... start at Tier 3 or display-only" -- this is the more
#   conservative of those two options, chosen deliberately given the
#   unverified-field and zero-track-record combination.
# ---------------------------------------------------------------------------
WEIGHT_MAP_TOP = {
    "RESERVE_RISK": 1.5, "NVT_GC": 2.0,
    "RSI": 1.0, "BOLLINGER": 1.0, "MAYER": 1.0, "FNG": 1.0,
    # MVRV_Z, PUELL, THERMOCAP deliberately absent here -- see the comment
    # block above. They join at runtime in main() only once their rolling-
    # percentile threshold has real history (n>=90), at weight 1.5, 1.5,
    # and 1.0 respectively.
}

# ---------------------------------------------------------------------------
# WEIGHT_MAP_MOMENTUM -- Table 2's own weight pool, "Momentum Shift Rank &
# Weight." Genuinely separate from both WEIGHT_MAP (level/threshold calls)
# and WEIGHT_MAP_TOP (top-side confluence): every indicator here is a
# LEADING deceleration signal that fires while price is still rising, before
# either a bottom-confirmation (Table 1) or top-confirmation (Table 3)
# signal has any reason to. Never summed with either other pool -- see the
# Phase 1 redundancy-check notes (commit message) for why that would be a
# real problem if it were, and why it isn't one held in separate pools.
#
# WEIGHT ASSIGNMENT (tier-confidence framework, same as every other table):
#   RSI_DIVERGENCE (1.5): real, citable methodology -- classic bearish
#   price/RSI divergence via swing-high pivot detection, the same class of
#   pattern-match already proven honest on Table 1's MVRV-Z/price divergence
#   card. Matched to Thermocap/NRPL's own Tier-3 starting weight.
#
#   MACD_SLOPE (1.0): the "Two-Bar Fade" (still-positive but shrinking
#   histogram) is a repeated trading heuristic, not an academic standard or
#   a citable published methodology the way RSI Divergence's pivot detection
#   is -- deliberately weighted BELOW RSI Divergence rather than treated as
#   an equal-confidence sibling, one notch down at Table 1's own MACD/floor
#   tier.
#
#   MVRV_MOMENTUM: NOT a static entry here -- exactly the Thermocap/NRPL
#   bootstrap pattern. Its own trailing-365-day-average construction has
#   zero meaning below a full year of accumulated MVRV_Z history, so it
#   joins WEIGHT_MAP_MOMENTUM conditionally at runtime in main() (at 1.5,
#   matching Thermocap/NRPL's own Tier-3 weight), only once real. Until
#   then it's real-but-unweighted, same discipline as every other bootstrap
#   case on this dashboard -- a status has to exist and be tested before it
#   goes anywhere near a weight.
# ---------------------------------------------------------------------------
WEIGHT_MAP_MOMENTUM = {
    "RSI_DIVERGENCE": 1.5,
    "MACD_SLOPE": 1.0,
    # MVRV_MOMENTUM deliberately absent -- see the comment block above. Joins
    # at runtime in main() only once its 365-day bootstrap gate is real.
}

DISPLAY_NAMES = {
    "MVRV_Z": "MVRV Z-Score", "REALIZED_PRICE": "Price vs. Realized Price",
    "PUELL": "Puell Multiple", "RESERVE_RISK": "Reserve Risk",
    "THERMOCAP": "Thermocap Multiple", "LTH_SOPR": "LTH-SOPR",
    "PROD_COST": "Production Cost", "NVT_GC": "NVT Golden Cross",
    "NRPL": "NRPL (Net Realized P&L)",
    "SUPPLY_LOSS": "% Supply in Loss", "ASOPR_EST": "aSOPR (modeled)",
    "MINER_CAP": "Miner Capitulation", "MACD": "MACD (weekly)",
    "MAYER": "Mayer Multiple", "RSI": "Weekly RSI", "FNG": "Fear & Greed",
    "BOLLINGER": "Bollinger %B", "CYCLE_RHYTHM": "1064/364-Day Cycle Rhythm",
    "DRAWDOWN": "Drawdown Magnitude",
    "ACTIVE_ADDR_DEV": "Active Addresses Power-Law Deviation",
    "PI_CYCLE_TOP": "Pi Cycle Top",
    "RSI_DIVERGENCE": "RSI Divergence (bearish)",
    "MACD_SLOPE": "MACD Histogram Slope",
    "MVRV_MOMENTUM": "MVRV Momentum (vs. 365d MA)",
}

# Short subtitle shown right after an indicator's name, before its tooltip
# icon — ported verbatim from the old §1/§2 tables. Omitted wherever
# DISPLAY_NAMES already states the same qualifier (e.g. aSOPR's name
# already says "(modeled)"; MACD's and Cycle Rhythm's names already carry
# their own interval/day-count), so nothing gets stated twice.
NAME_CAVEAT = {
    "REALIZED_PRICE": "shown, not scored",
    "PROD_COST": "electricity-only",
    "DRAWDOWN": "not scored",
    "MINER_CAP": "Hash Ribbons",
    "MACD": "12/26/9",
    "RSI": "14-period",
    "BOLLINGER": "20-week, 2σ",
    "CYCLE_RHYTHM": "not scored",
}

# Hover-tooltip methodology text for every tracked indicator — ported
# verbatim (byte-for-byte, programmatically extracted rather than
# retyped) from the old §1/§2 tables, so the merged table loses none of
# that explanatory content. Single source of truth: the table-building
# function below is the only place this ever gets read.
TOOLTIP_TEXT = {
    "MVRV_Z": 'Market cap vs. realized cap, standardized against its own historical volatility. The most refined member of the "price vs. cost basis" family — highest weight on this board.',
    "REALIZED_PRICE": 'Average cost basis of every coin. <strong>Not counted in the weighted verdict</strong> — mathematically the un-normalized version of MVRV Z-Score (spot ÷ realized price IS the MVRV ratio), so scoring both would double-count one signal.',
    "PUELL": 'Daily miner issuance value vs. its 365-day average. Ties valuation to real mining economics — genuinely independent from the on-chain price-ratio cluster above.',
    "RESERVE_RISK": 'Price relative to long-term holder conviction (accumulated coin-days vs. price). Thinner public track record than MVRV/Puell, hence a discounted weight.',
    "LTH_SOPR": 'Long-term holders spending at profit (&gt;1) or loss (&lt;1). A behavioral confirmation signal — tends to lag the actual low rather than lead it. No free source fresher than the BGeometrics free tier was found (Nov 2026); readings can be up to ~7 days old, see the age caption.',
    "THERMOCAP": 'Market cap vs. cumulative miner revenue ever paid. No globally-agreed fixed threshold exists, so this computes its own: the bottom 10th percentile of its own trailing daily history, once at least 90 days have accumulated. Self-normalizing rather than anchored to an older market — see README for the research behind this. Scored at reduced (Tier 3) weight until then.',
    "NRPL": 'Net Realized P&amp;L in BTC — realized profit minus realized loss; deeply negative means capitulation dominates. No fixed published threshold exists, so this computes its own: the bottom 10th percentile of its own trailing daily history, once at least 90 days have accumulated. Self-normalizing rather than anchored to an older, smaller network — see README. Scored at reduced (Tier 3) weight until then. No free source fresher than the BGeometrics free tier was found (Nov 2026); readings can be up to ~7 days old, see the age caption.',
    "SUPPLY_LOSS": 'Share of circulating BTC below cost basis (derived: 100 − Supply in Profit). The metric this whole project started from.',
    "ASOPR_EST": 'SOPR with the ~1.0-ratio "under 1hr" volume mathematically de-diluted out — derived from Glassnode\'s own published mechanism, not a raw substitute for the real metric. No free source fresher than the BGeometrics free tier was found (Nov 2026); readings can be up to ~7 days old, see the age caption.',
    "PROD_COST": 'Live hashrate/difficulty × Cambridge CBECI\'s $0.05/kWh assumption + 20 J/TH blended efficiency. Reads lower than "all-in" bank headlines (e.g. JPMorgan\'s ~$78K), which add hardware depreciation — different scope, not a contradiction.',
    "MAYER": 'Price ÷ 200-day moving average. Simple, blunt, generic across any asset — lowest weight tier for that reason.',
    "DRAWDOWN": "% below all-time high ($126,296, Oct 2025). Buy-favorable at or beyond -77% (the shallow edge of the past-cycle-bottom analog range). <strong>Not weighted</strong> — an analog-based threshold, not a mathematically-derived one, so it gets a real live status but no scoring weight.",
    "MINER_CAP": "Charles Edwards' full original methodology: 30d/60d hashrate MA cross for capitulation/recovery, confirmed by 10d/20d price MA momentum for the real buy signal — not just the raw hashrate spread.",
    "NVT_GC": 'Exact CryptoQuant formula: 10d/30d MA spread of Market Cap ÷ Tx Volume, standardized as a z-score against its own 300-day volatility. &gt;2.2 overpriced, &lt;−1.6 bottom zone.',
    "FNG": 'Composite sentiment score. Genuine contrarian signal, but can sit at extremes for months — good color, weak standalone trigger.',
    "MACD": 'Trend-following crossover — a bullish histogram flip has historically flagged major reversals, including Dec 2022.',
    "RSI": 'Classic oversold oscillator — generic across any asset, can stay pinned for months in a strong downtrend.',
    "BOLLINGER": 'Where price sits in its volatility envelope — 0 = touching lower band. Volatility context, not a valuation signal.',
    "CYCLE_RHYTHM": 'Calendar-only projection. <strong>Not counted</strong> — a date, not a threshold. Already broke once on the last cycle leg (376–381 vs. claimed 364 days).',
    "ACTIVE_ADDR_DEV": 'Santostasi\'s own model states Bitcoin\'s price, hash rate, and active addresses are "all power laws of each other and of time" — this fits active addresses to its own power-law trend (OLS regression of log(addresses) vs. log(days since genesis), R&sup2; ≈ 0.83 on the full genesis-to-now fit) and measures how far today sits below that trend. Sourced from BGeometrics\' own chart data file, not their versioned API — an unofficial source, flagged as such deliberately. No fixed published threshold exists, so like Thermocap/NRPL this computes its own: the bottom 10th percentile of its own trailing daily history. Scored at reduced (Tier 3) weight — a genuinely novel construction with no track record against past cycle bottoms yet.',
    "RSI_DIVERGENCE": 'Price makes a higher high while weekly RSI makes a lower high — momentum deceleration during a still-rising market, the classic leading bearish-divergence pattern. Pivot/swing-high detection (14-day left/right lookback over a trailing 180-day window), matched against the same weekly RSI history Table 1/3 already compute — zero new data. A pattern match, not a threshold crossing, so it reports DETECTED/NOT DETECTED rather than a leeway band, the same honest-state discipline as Table 1\'s own MVRV-Z/price divergence card.',
    "MACD_SLOPE": 'The "Two-Bar Fade" convention: MACD histogram still positive, but shrinking for 2 consecutive weekly bars after its most recent peak — a fading bullish push, not yet a bearish cross. A repeated trading heuristic, not an academic standard (unlike RSI Divergence\'s citable pivot methodology), hence the lower of Table 2\'s two starting weights. Same weekly 12/26/9 MACD already computed for Table 1, just exposing more of its own histogram series.',
    "MVRV_MOMENTUM": 'Current MVRV Z-Score vs. its own trailing 365-day moving average — a rate-of-change read on the same ratio Table 1 scores as a raw level, catching deceleration even while the absolute level still looks elevated. Needs a full year of accumulated daily history before a "365-day average" claim is honest — wired in now so it starts accumulating, same bootstrap-honesty pattern as Thermocap/NRPL.',
}

# Table 3 (Cycle Top) tooltip text -- a separate dict, not reused entries in
# TOOLTIP_TEXT above, because several tokens are shared between both tables
# by raw value (MVRV Z-Score, Puell, Reserve Risk, Thermocap, RSI, Bollinger
# %B, Mayer, Fear & Greed, NVT Golden Cross) but need TOP-framed methodology
# text, not the bottom-framed text already shown on Table 1 for the same
# token. Research + sourcing for every threshold referenced here is in the
# Phase 1 research (see conversation/commit message), not re-derived here.
TOOLTIP_TEXT_TOP = {
    "PI_CYCLE_TOP": 'The real, published Pi Cycle TOP indicator (Philip Swift): 111-day SMA crossing above 2x the 350-day SMA has historically flagged Bitcoin cycle tops within days, across three separate cycles (2013, 2017, 2021). A crossover event, not a continuous magnitude -- shown as a real CROSSED/NOT CROSSED state with % distance as context, not a leeway band.',
    "MVRV_Z": 'Same market-cap-vs-realized-cap ratio as Table 1, standardized against its own volatility -- but its peak value has declined every cycle (9.4 in Dec 2017, 7.3 in Apr 2021, only 6.4 in Nov 2021\'s final top), so a single fixed top threshold would risk quietly becoming uncrossable. Uses the same rolling-percentile system as Thermocap/NRPL instead: the top 10th percentile of its own trailing history, self-adjusting as the trend continues.',
    "PUELL": 'Same miner-issuance ratio as Table 1 -- but its historically-cited top threshold has also declined every cycle (>8 in 2013, >5 in 2017, ~4 more recently). Same rolling-percentile treatment as MVRV Z-Score above, for the same reason.',
    "RESERVE_RISK": 'Same long-term-holder-conviction ratio as Table 1. A real published top-side ("sell zone") threshold exists at >0.02, corroborated by the metric\'s own creator\'s framework (Hans Hauge, via Bitcoin Magazine/Glassnode) for the underlying concept, though the specific 0.02 number itself is single-sourced (Medium confidence, flagged as such) -- historically associated with the 2013, 2017, and early-2021 peaks.',
    "THERMOCAP": 'Same market-cap-vs-cumulative-miner-revenue ratio as Table 1. No credible single fixed top threshold exists -- researched values ranged 32x-64x across just the two 2021 tops alone (2x variance within the same cycle), too wide to cite as one number. Same rolling-percentile system as the bottom table\'s own Thermocap treatment.',
    "RSI": 'Same weekly RSI as Table 1 (14-period). Overbought is researched specifically for the WEEKLY timeframe, not the generic daily-chart 70: weekly RSI above 80 triggered near the 2017, 2021, and early-2025 tops.',
    "BOLLINGER": 'Same %B (20-week, 2σ) as Table 1. 0.8 is the independently-confirmed standard overbought convention (StockCharts ChartSchool), not just an assumed mirror of the bottom table\'s 0.2.',
    "MAYER": 'Same price ÷ 200-day MA ratio as Table 1. >2.4 is Trace Mayer\'s own historically-backtested overheated threshold (the metric\'s creator) -- occurring in under 5% of trading days, marking the 2013/2017/2021 tops.',
    "FNG": 'Same composite sentiment score as Table 1. ≥75 is alternative.me\'s own published "Extreme Greed" band boundary.',
    "NVT_GC": 'Same exact CryptoQuant formula as Table 1, compared against the &gt;2.2 "overpriced" threshold instead of Table 1\'s &lt;−1.6. Fully routed through the same leeway/sigma system as every other Table 3 indicator (STRONG TOP SIGNAL / TOP-FAVORABLE / APPROACHING TOP / NORMAL) -- unlike Table 1\'s own hardcoded OVERPRICED branch, which is deliberately kept out of that system since its leeway is calibrated for Table 1\'s buy-side reading instead.',
}

# (url_or_None, link_text) for every tracked indicator's Source column.
# Every URL here is one already verified and shipped in a prior version's
# §1/§2 tables (v14 independently re-verified six of these against real
# indexed search results) — none of these are new/invented for this
# merge, per the same "reuse, don't reinvent" bar as that verification.
SOURCE_URL = {
    "MVRV_Z": ("https://charts.bgeometrics.com/mvrv.html", "view"),
    "REALIZED_PRICE": ("https://charts.bgeometrics.com/realized_price_g.html", "view"),
    "PUELL": ("https://charts.bgeometrics.com/puell_multiple.html", "view"),
    "RESERVE_RISK": ("https://charts.bgeometrics.com/reserve_risk.html", "view"),
    "LTH_SOPR": ("https://charts.bgeometrics.com/lth_sopr.html", "view"),
    "THERMOCAP": ("https://charts.bitbo.io/thermocap-multiple/", "view"),
    "NRPL": ("https://charts.bgeometrics.com/nrpl.html", "view"),
    "SUPPLY_LOSS": ("https://charts.bgeometrics.com/supply_in_profit.html", "view"),
    "ASOPR_EST": (None, "formula, see README"),
    "PROD_COST": ("https://ccaf.io/cbnsi/cbeci/methodology", "methodology"),
    "MAYER": ("https://www.coingecko.com/en/coins/bitcoin", "data"),
    "DRAWDOWN": ("https://www.coingecko.com/en/coins/bitcoin", "data"),
    "MINER_CAP": ("https://capriole.com/hash-ribbons-bitcoin-bottoms/", "method"),
    "NVT_GC": ("https://userguide.cryptoquant.com/cryptoquant-metrics/network/nvt-golden-cross", "method"),
    "FNG": ("https://alternative.me/crypto/fear-and-greed-index/", "view"),
    "MACD": ("https://www.coingecko.com/en/coins/bitcoin", "data"),
    "RSI": ("https://www.coingecko.com/en/coins/bitcoin", "data"),
    "BOLLINGER": ("https://www.coingecko.com/en/coins/bitcoin", "data"),
    "CYCLE_RHYTHM": (None, "pure date math"),
    "ACTIVE_ADDR_DEV": ("https://charts.bgeometrics.com/address_active_dark.html", "view"),
    "PI_CYCLE_TOP": ("https://coincodex.com/bitcoin-pi-cycle-top-indicator/", "method"),
    "RSI_DIVERGENCE": ("https://www.coingecko.com/en/coins/bitcoin", "data"),
    "MACD_SLOPE": ("https://www.coingecko.com/en/coins/bitcoin", "data"),
    "MVRV_MOMENTUM": ("https://charts.bgeometrics.com/mvrv.html", "view"),
}

# Per-token reading-cell formatters, ported verbatim from the richer
# display formatting §1/§2 used to apply (dollar/percent signs, two-line
# state+detail displays) — without this, the merged table would silently
# regress to a plainer reading than the tables it's replacing. Tokens not
# listed here show their bare value (str(values.get(token))), matching
# what §4 already did for the tokens that never had special formatting.
READING_FORMATTERS = {
    "REALIZED_PRICE": lambda v: f"${v.get('REALIZED_PRICE', '—')}",
    "SUPPLY_LOSS": lambda v: f"{v.get('SUPPLY_LOSS', '—')}%",
    "PROD_COST": lambda v: f"${v.get('PROD_COST', '—')}<br><span class=\"caveat\">({v.get('PROD_COST_PCT', '—')}% vs. spot)</span>",
    "DRAWDOWN": lambda v: f"{v.get('DRAWDOWN', '—')}%",
    "MINER_CAP": lambda v: f"{v.get('MINER_CAP_STATE', '—')}<br><span class=\"caveat\">({v.get('MINER_CAP', '—')}% spread)</span>",
    "FNG": lambda v: f"{v.get('FNG', '—')} ({v.get('FNG_LABEL', '—')})",
    "MACD": lambda v: f"{v.get('MACD', '—')}<br><span class=\"caveat\">cross: {v.get('MACD_CROSSED', '—')}</span>",
    "CYCLE_RHYTHM": lambda v: f"{v.get('DAYS_SINCE_TOP', '—')}d since top",
    "ACTIVE_ADDR_DEV": lambda v: f"{v.get('ACTIVE_ADDR_DEV', '—')}%",
    "PI_CYCLE_TOP": lambda v: f"{v.get('PI_CYCLE_TOP_STATE', '—')}<br><span class=\"caveat\">({v.get('PI_CYCLE_TOP', '—')}% away)</span>",
}


# ---------------------------------------------------------------------------
# Target values — the number each indicator needs to reach to flip to a buy
# signal. Wherever a real numeric threshold already drives status_pill()
# above, that SAME number is reused here verbatim (single source of truth —
# never a second, possibly-drifting copy). For the four indicators that have
# never had a scored threshold (Thermocap, Pi Cycle, NRPL, Drawdown), these
# are new additions, each sourced as follows:
#
#   THERMOCAP  (Market Cap / Thermocap ratio): checkonchain/Bitcoin Magazine
#   Pro historical charts put every past cycle bottom in the ~1-4x range,
#   with each successive cycle's floor landing lower as the denominator
#   (cumulative miner revenue) grows faster than any single drawdown can
#   compress it. "<= 4" is a round, conservative read of that historical
#   band — illustrative, not a fixed threshold anyone formally publishes.
#
#   PI_CYCLE: the real Pi Cycle Bottom indicator (Philip Swift) is a
#   crossover — 471-day SMA x 0.745 falling below the 150-day SMA — not a
#   level a single number can cross. No target number is defensible; the
#   dashboard says so rather than inventing one.
#
#   NRPL (Net Realized P&L, BTC): your own uploaded forecaster-track-record
#   research cites 2022's bottom flushing ~1.2M BTC in realized losses, and
#   2018's flushed roughly 800K BTC (Glassnode's Week 30 2022 review of both
#   cycles). Using the SMALLER of the two prior cycle bottoms as the more
#   conservative anchor: target <= -800,000 BTC. A historical-analog
#   estimate, not a published fixed threshold — flagged as such on the page.
#
#   DRAWDOWN MAGNITUDE: past major BTC drawdowns bottomed around -83% (Nov
#   2018) and -77% (Nov 2022), each measured peak-to-trough on daily closes
#   (widely cited, e.g. via CoinGecko/Glassnode cycle retrospectives).
#   Shown as a descriptive historical range, explicitly not scored.
# ---------------------------------------------------------------------------
TARGET_LABELS = {
    "MVRV_Z":        "\u2264 0.0",
    "PUELL":         "\u2264 0.5",
    "RESERVE_RISK":  "\u2264 0.002",
    "LTH_SOPR":      "\u2264 1.0",
    "ASOPR_EST":     "\u2264 1.0",
    "SUPPLY_LOSS":   "\u2265 50%",
    "MAYER":         "\u2264 1.0",
    "NVT_GC":        "< \u22121.6 (z-score)",
    "FNG":           "\u2264 20 (Extreme Fear)",
    "MACD":          "histogram crosses \u2265 0",
    "RSI":           "\u2264 30 (oversold)",
    "BOLLINGER":     "\u2264 0.2 (near lower band)",
    "THERMOCAP":     "\u2264 ~4x (2018/19 & 2022 bottom analog, Glassnode-sourced \u2014 reference only, live percentile is the real threshold once active)",
    "NRPL":          "No citable historical bottom value found (checked directly) \u2014 live percentile is the only real threshold, no illustrative fallback",
    "DRAWDOWN":      "\u2264 \u221277% (shallow edge of the \u221277% to \u221283% cycle-bottom analog range; analog-based, not weighted)",
    "MINER_CAP":     "Hash Ribbons \u201cBUY SIGNAL\u201d state (recovery + price MA confirmed)",
    "ACTIVE_ADDR_DEV": "No citable historical bottom value found (novel construction) \u2014 live percentile is the only real threshold, no illustrative fallback",
}


def target_for(token):
    return TARGET_LABELS.get(token, "\u2014")


# Table 3 (Cycle Top) target labels. MVRV Z-Score, Puell Multiple, and
# Thermocap Multiple are deliberately NOT here -- per Phase 1's decision,
# all three use the live rolling-percentile system (same as Thermocap/NRPL
# on Table 1), so their target string is dynamic and set directly in
# main(), not a static entry here.
TARGET_LABELS_TOP = {
    "RESERVE_RISK":  "\u2265 0.02 (sell zone \u2014 single-sourced, Medium confidence)",
    "RSI":           "\u2265 80 (overbought, weekly timeframe)",
    "BOLLINGER":     "\u2265 0.8 (near upper band)",
    "MAYER":         "\u2265 2.4 (Trace Mayer's own backtested overheated threshold)",
    "FNG":           "\u2265 75 (Extreme Greed, alternative.me's own band)",
    "NVT_GC":        "> 2.2 (z-score, OVERPRICED)",
    "PI_CYCLE_TOP":  "111-day SMA crosses above 2x 350-day SMA",
}


def target_for_top(token):
    return TARGET_LABELS_TOP.get(token, "\u2014")


# Table 2 (Momentum Shift) target labels. MVRV_MOMENTUM is deliberately NOT
# here -- same reasoning as MVRV_Z/PUELL/THERMOCAP on Table 3: its target is
# the live 365-day trailing average, a dynamic number set directly in
# main() once real, not a static string. RSI_DIVERGENCE and MACD_SLOPE
# ARE static here -- unlike a percentile bootstrap, a pattern-match target
# doesn't change shape as history accumulates, only whether it's currently
# true.
#
# "Two-Bar Fade" = 2 consecutive weekly histogram declines after the most
# recent peak, all while still positive -- 3 total trailing bars checked.
MACD_FADE_BARS = 3

TARGET_LABELS_MOMENTUM = {
    "RSI_DIVERGENCE": "No bearish price/RSI divergence (pivot-based pattern match, not a level \u2014 live once 2+ swing highs exist)",
    "MACD_SLOPE": f"Histogram not fading \u2014 no {MACD_FADE_BARS - 1}+ consecutive weekly declines while still positive",
}


def target_for_momentum(token):
    return TARGET_LABELS_MOMENTUM.get(token, "\u2014")


# Full rank order, matching the original ranked analysis from early in this
# project (Power Law first, everything else in the same priority order
# established then) — this is the single reference used to build the rank
# table below, so a token's position here IS its rank, whether or not it
# actually carries scoreable weight.
# The pool of every indicator this dashboard tracks. Order here is now
# ONLY a fallback/tiebreak reference — actual displayed rank is derived
# from real weight below, not maintained as a hand-written list. That's
# the fix for a real bug: the old hand-written order drifted out of sync
# with the weights after multiple rounds of genuine reweighting (Prod
# Cost's upgrade, aSOPR's discount), producing ranks that didn't match
# what the weights actually said. A derived rank can't drift again.
_ALL_TRACKED_TOKENS = [
    "MVRV_Z", "REALIZED_PRICE", "PUELL", "RESERVE_RISK", "THERMOCAP",
    "LTH_SOPR", "PROD_COST", "NRPL", "ACTIVE_ADDR_DEV", "ASOPR_EST", "NVT_GC",
    "MINER_CAP", "MACD", "SUPPLY_LOSS", "MAYER", "RSI", "FNG", "BOLLINGER",
    "DRAWDOWN", "CYCLE_RHYTHM",
]


def get_master_rank_order():
    """Scored indicators sorted strictly by actual current weight,
    heaviest first (ties broken by the original conceptual order, purely
    for stable/deterministic output). Indicators with no current weight
    (N/A) are appended after ALL scored ones, in their original
    conceptual order — they have no number to sort by, but this
    guarantees they can never rank above a genuinely weighted indicator,
    which is exactly the bug this replaces. Called fresh each run rather
    than cached, since WEIGHT_MAP can change at runtime (Thermocap/NRPL
    conditionally join it once their 90-day bootstrap completes)."""
    tiebreak = {t: i for i, t in enumerate(_ALL_TRACKED_TOKENS)}
    scored = [t for t in _ALL_TRACKED_TOKENS if t in WEIGHT_MAP]
    unscored = [t for t in _ALL_TRACKED_TOKENS if t not in WEIGHT_MAP]
    scored.sort(key=lambda t: (-WEIGHT_MAP[t], tiebreak[t]))
    return scored + unscored


# Table 3 (Cycle Top) pool of tracked tokens -- fallback/tiebreak reference
# only, same discipline as _ALL_TRACKED_TOKENS above: actual rank is always
# derived from real WEIGHT_MAP_TOP weight, never hand-maintained. Several
# token names here are identical to Table 1's (MVRV_Z, PUELL, RESERVE_RISK,
# THERMOCAP, RSI, BOLLINGER, MAYER, FNG, NVT_GC) -- that's intentional and
# safe: they share the same rolling-history cache key for sigma/leeway, but
# every RESULT (status label/class/target) this table reads is stored under
# its own "_TOP"-suffixed values key, so nothing collides with Table 1's
# own stored results for the same token.
_ALL_TRACKED_TOKENS_TOP = [
    "PI_CYCLE_TOP", "MVRV_Z", "PUELL", "THERMOCAP", "RESERVE_RISK",
    "RSI", "BOLLINGER", "MAYER", "FNG", "NVT_GC",
]


def get_master_rank_order_top():
    """Table 3's own rank-order function -- structurally identical to
    get_master_rank_order() above (same sort-by-real-weight-first logic,
    same never-hand-written-order discipline), just reading WEIGHT_MAP_TOP
    and _ALL_TRACKED_TOKENS_TOP instead. A hand-written order already cost
    Table 1 a dedicated bug fix once; this is built correctly from day one
    rather than copy-pasting that mistake into a second table."""
    tiebreak = {t: i for i, t in enumerate(_ALL_TRACKED_TOKENS_TOP)}
    scored = [t for t in _ALL_TRACKED_TOKENS_TOP if t in WEIGHT_MAP_TOP]
    unscored = [t for t in _ALL_TRACKED_TOKENS_TOP if t not in WEIGHT_MAP_TOP]
    scored.sort(key=lambda t: (-WEIGHT_MAP_TOP[t], tiebreak[t]))
    return scored + unscored


# Table 2 (Momentum Shift) pool of tracked tokens -- fallback/tiebreak
# reference only, same discipline as the other two tables' own lists.
# RSI_DIVERGENCE listed first (strongest citation, per WEIGHT_MAP_MOMENTUM's
# own comment), then MVRV_MOMENTUM (ties RSI_DIVERGENCE's weight once
# bootstrapped), then MACD_SLOPE last (weakest citation, lowest weight
# regardless of tiebreak).
_ALL_TRACKED_TOKENS_MOMENTUM = ["RSI_DIVERGENCE", "MVRV_MOMENTUM", "MACD_SLOPE"]


def get_master_rank_order_momentum():
    """Table 2's own rank-order function -- structurally identical to
    get_master_rank_order()/get_master_rank_order_top() above (same
    sort-by-real-weight-first logic, same never-hand-written-order
    discipline), just reading WEIGHT_MAP_MOMENTUM and
    _ALL_TRACKED_TOKENS_MOMENTUM instead."""
    tiebreak = {t: i for i, t in enumerate(_ALL_TRACKED_TOKENS_MOMENTUM)}
    scored = [t for t in _ALL_TRACKED_TOKENS_MOMENTUM if t in WEIGHT_MAP_MOMENTUM]
    unscored = [t for t in _ALL_TRACKED_TOKENS_MOMENTUM if t not in WEIGHT_MAP_MOMENTUM]
    scored.sort(key=lambda t: (-WEIGHT_MAP_MOMENTUM[t], tiebreak[t]))
    return scored + unscored


# Short, one-line reasons for every indicator that can never contribute a
# scored vote — shown as a bullet under its row instead of a percentage.
EXCLUSION_REASONS = {
    "REALIZED_PRICE": "Redundant — same core ratio as MVRV Z-Score, just un-normalized",
    "THERMOCAP": "Building a rolling percentile threshold from live data — joins scoring once enough history accumulates",
    "NRPL": "Building a rolling percentile threshold from live data — joins scoring once enough history accumulates",
    "ACTIVE_ADDR_DEV": "Building a rolling percentile threshold from live data — joins scoring once enough history accumulates",
    "DRAWDOWN": "Analog-based threshold (past cycle-bottom range), not a mathematically-derived one — shown live, not weighted",
    "CYCLE_RHYTHM": "A calendar date, not a threshold — nothing to score",
}

# Two genuinely different reasons a token can be excluded from WEIGHT_MAP,
# which must not be visually conflated (that conflation was the bug this
# fixes): some tokens have a real, live-computed buy/not-yet signal that's
# just not being weighted (redundancy or lower analog-confidence); others
# have no number to compare against at all right now. DISPLAYABLE_BUT_
# UNWEIGHTED tokens get their real STATUS_LABEL/STATUS_CLASS shown, same
# as a weighted row would; anything else excluded falls back to
# NO_SIGNAL_STATUS (a token-specific label) or, failing that, "NOT SCORED".
DISPLAYABLE_BUT_UNWEIGHTED = {"REALIZED_PRICE", "DRAWDOWN"}

NO_SIGNAL_STATUS = {
    "THERMOCAP": ("BUILDING HISTORY", "st-mid"),
    "NRPL": ("BUILDING HISTORY", "st-mid"),
    "ACTIVE_ADDR_DEV": ("BUILDING HISTORY", "st-mid"),
    "CYCLE_RHYTHM": ("NOT A THRESHOLD", "st-mid"),
}

# Table 3 (Cycle Top) equivalents. Phase 2 -- display-only, no weight yet --
# so EVERY tracked token here shows its real, currently-computed status
# regardless of WEIGHT_MAP_TOP membership (which stays empty through this
# phase); main() is responsible for storing either a genuine status_pill()
# result or the literal "BUILDING HISTORY" state directly under each
# token's "_TOP_STATUS_LABEL"/"_TOP_STATUS_CLASS" keys, so nothing here
# needs a WEIGHT_MAP_TOP-membership-gated fallback the way Table 1's
# Thermocap/NRPL do.
DISPLAYABLE_BUT_UNWEIGHTED_TOP = {
    "PI_CYCLE_TOP", "MVRV_Z", "PUELL", "RESERVE_RISK", "THERMOCAP",
    "RSI", "BOLLINGER", "MAYER", "FNG", "NVT_GC",
}

# Only actually shown for tokens NOT currently in WEIGHT_MAP_TOP: PI_CYCLE_
# TOP (never weighted, see WEIGHT_MAP_TOP's own comment) and MVRV_Z/PUELL/
# THERMOCAP while their rolling-percentile bootstrap (n>=90) is still in
# progress -- once real, main() adds them to WEIGHT_MAP_TOP at runtime and
# these entries stop applying to them. The other six Table 3 tokens are
# static WEIGHT_MAP_TOP entries from the moment the process starts, so
# their reasons here are dead code kept only for completeness/safety.
EXCLUSION_REASONS_TOP = {
    "PI_CYCLE_TOP": "Crossover event with an unverified upstream signal field and zero track record in this implementation — display-only by deliberate choice, not a bootstrap-in-progress case",
    "MVRV_Z": "Rolling percentile threshold (own peak value has declined every cycle — see Phase 1 research) — joins WEIGHT_MAP_TOP at weight 1.5 once n>=90",
    "PUELL": "Rolling percentile threshold (same declining-per-cycle pattern as MVRV Z-Score) — joins WEIGHT_MAP_TOP at weight 1.5 once n>=90",
    "THERMOCAP": "Rolling percentile threshold (no credible single fixed top number — see Phase 1 research) — joins WEIGHT_MAP_TOP at weight 1.0 once n>=90",
}

# Table 2 (Momentum Shift) equivalents. Only MVRV_MOMENTUM needs these --
# RSI_DIVERGENCE and MACD_SLOPE are static WEIGHT_MAP_MOMENTUM entries from
# the moment the process starts (real pattern-match status shown regardless,
# same as any other weighted indicator), so they never hit either dict
# below; kept out entirely rather than added as dead-code entries.
DISPLAYABLE_BUT_UNWEIGHTED_MOMENTUM = {"MVRV_MOMENTUM"}

NO_SIGNAL_STATUS_MOMENTUM = {
    "MVRV_MOMENTUM": ("BUILDING HISTORY", "st-mid"),
}

EXCLUSION_REASONS_MOMENTUM = {
    "MVRV_MOMENTUM": "Own trailing 365-day moving average needs a full year of accumulated MVRV Z-Score history before it's a meaningful comparison — joins WEIGHT_MAP_MOMENTUM at weight 1.5 once n>=365",
}


# Direction/threshold source for the consecutive-buy-days annotation,
# shown only next to the top 7 by weight. PROD_COST is deliberately
# excluded: its own rolling history stores the THRESHOLD side (cost/BTC),
# not the value actually compared against it (spot price) -- no daily
# spot-price history is cached anywhere, so there's no honest way to
# reconstruct its past daily status from existing data. Fabricating one
# from mismatched series would be worse than just not showing a count.
CONSECUTIVE_DAYS_EXCLUDED = {"PROD_COST"}


def _consecutive_days_direction_threshold(token, cache):
    if token in BG_METRICS:
        direction, threshold = BG_METRICS[token][1], BG_METRICS[token][2]
        return direction, threshold
    if token == "NVT_GC":
        return "low", -1.6
    if token == "ACTIVE_ADDR_DEV":
        threshold, _n = rolling_threshold(cache, "ACTIVE_ADDR_DEV")
        return "low", threshold
    return None, None


def build_full_weighted_breakdown(values, cache):
    """The single master table: Power Law at rank 1 (veto power, not a
    percentage), then every tracked indicator via get_master_rank_order()
    below it. This is the only place that generates a row of HTML for any
    indicator -- name, tooltip, anchor icon, reading, weight-share (or N/A
    plus a one-line reason for indicators that can never score), target,
    today's status, and a hyperlinked source all come from the Python
    dicts above (TOOLTIP_TEXT, SOURCE_URL, READING_FORMATTERS, NAME_CAVEAT,
    DISPLAY_NAMES, TARGET_LABELS-derived values), not from any hand-written
    HTML row in the template. Returns a ready-to-insert HTML string, since
    the day-to-day status mix changes every run.

    The top 7 by weight additionally get a small consecutive-buy-days
    annotation next to their status pill -- an independent, visible second
    signal (not fed back into scoring or the tier system at all)."""
    rows = []
    top7 = set(get_master_rank_order()[:7])

    # Rank 1 — Power Law, always first, never part of the weight pool.
    rows.append(
        '<tr class="rank-veto"><td class="rank-num">1</td>'
        '<td class="ind-name">Santostasi Power Law</td>'
        '<td class="reading">\u2014</td>'
        '<td class="reading">VETO</td>'
        '<td class="target">Lower band touch (manual)</td>'
        '<td><span class="status-pill" style="background:rgba(96,165,250,.15); color:var(--blue);">MASTER SIGNAL</span></td>'
        '<td class="ind-source">manual</td></tr>'
    )

    for i, token in enumerate(get_master_rank_order(), start=2):
        name = DISPLAY_NAMES.get(token, token)
        target = values.get(f"{token}_TARGET", "—")
        formatter = READING_FORMATTERS.get(token)
        if formatter:
            reading_val = formatter(values)
        else:
            reading_val = values.get(token)
            reading_val = "\u2014" if reading_val is None else reading_val
        reading_val = f"{reading_val}{asof_caption_html(values, token)}{crosscheck_caption_html(values, token)}"

        caveat = NAME_CAVEAT.get(token, "")
        caveat_html = f' <span class="caveat">{caveat}</span>' if caveat else ""
        tooltip_text = TOOLTIP_TEXT.get(token, "")
        tooltip_html = (
            f' <span class="tip-wrap"><span class="tip-icon" tabindex="0">i</span>'
            f'<span class="tip-content">{tooltip_text}</span></span>'
        ) if tooltip_text else ""
        is_weighted = token in WEIGHT_MAP
        anchor_html = ' <span class="anchor-icon">⚓</span>' if is_weighted else ""
        name_cell = f"{name}{caveat_html}{tooltip_html}{anchor_html}"

        src_url, src_label = SOURCE_URL.get(token, (None, "—"))
        source_html = f'<a href="{src_url}" target="_blank">{src_label}</a>' if src_url else src_label

        show_real_status = is_weighted or token in DISPLAYABLE_BUT_UNWEIGHTED
        if show_real_status:
            css = values.get(f"{token}_STATUS_CLASS")
            label = values.get(f"{token}_STATUS_LABEL", "CHECK")
            if css == "st-strong-buy":
                status_text, status_css = "STRONG BUY", "st-strong-buy"
            elif css == "st-buy":
                status_text, status_css = "BUY-FAVORABLE", "st-buy"
            elif css == "st-near":
                status_text, status_css = "BORDERLINE BUY", "st-near"
            elif css == "st-watch":
                status_text, status_css = label, "st-watch"
            elif css == "st-no":
                status_text, status_css = label, "st-no"
            elif label and label.startswith("STALE"):
                status_text, status_css = label, "st-mid"
            elif token == "NVT_GC" and label and label != "CHECK":
                # NVT's real computed label (e.g. its own OVERPRICED case,
                # or any future non-buy st-mid state) should reach the
                # page as-is instead of being flattened to the generic
                # placeholder below -- that placeholder is only accurate
                # when there's genuinely no reading (CHECK/None).
                status_text, status_css = label, "st-mid"
            else:
                status_text, status_css = "NO READING TODAY", "st-mid"
        elif token in NO_SIGNAL_STATUS:
            status_text, status_css = NO_SIGNAL_STATUS[token]
        else:
            status_text, status_css = "NOT SCORED", "st-mid"

        days_html = ""
        if token in top7 and token not in CONSECUTIVE_DAYS_EXCLUDED:
            days_direction, days_threshold = _consecutive_days_direction_threshold(token, cache)
            days = consecutive_buy_days(cache, token, days_direction, days_threshold)
            if days:
                unit = "day" if days == 1 else "days"
                days_html = f' <span class="caveat">{days} {unit}</span>'

        if is_weighted:
            weight = WEIGHT_MAP[token]
            pct_of_total = round((weight / sum(WEIGHT_MAP.values())) * 100, 1)
            weight_display = f"{pct_of_total}%"
            rows.append(
                f'<tr><td class="rank-num">{i}</td><td class="ind-name">{name_cell}</td>'
                f'<td class="reading">{reading_val}</td>'
                f'<td class="reading">{weight_display}</td>'
                f'<td class="target">{target}</td>'
                f'<td><span class="status-pill {status_css}">{status_text}</span>{days_html}</td>'
                f'<td class="ind-source">{source_html}</td></tr>'
            )
        else:
            reason = EXCLUSION_REASONS.get(token, "Not currently scored")
            rows.append(
                f'<tr class="rank-na"><td class="rank-num">{i}</td>'
                f'<td class="ind-name">{name_cell}<div class="na-reason">{reason}</div></td>'
                f'<td class="reading">{reading_val}</td>'
                f'<td class="reading">N/A</td>'
                f'<td class="target">{target}</td>'
                f'<td><span class="status-pill {status_css}">{status_text}</span></td>'
                f'<td class="ind-source">{source_html}</td></tr>'
            )
    return "\n".join(rows)


# Table 3 (Cycle Top) status-css -> display-text mapping. Deliberately NOT
# reusing build_full_weighted_breakdown()'s own st-buy/st-strong-buy/st-near
# -> "BUY-FAVORABLE"/"STRONG BUY"/"BORDERLINE BUY" text: status_pill()'s
# underlying leeway/sigma/tier LOGIC is direction-agnostic and fully reused
# (same function, same css classes, same colors), but "BUY" wording on a
# cycle-TOP table describing an overheated/sell-favorable reading would be
# actively backwards. Only the label TEXT differs here; st-no already comes
# back from status_pill() as "NORMAL{distance}" for direction="high", which
# reads correctly on a top table with no override needed.
_TOP_STATUS_TEXT = {
    "st-strong-buy": "STRONG TOP SIGNAL",
    "st-buy": "TOP-FAVORABLE",
    "st-near": "APPROACHING TOP",
}


def build_full_weighted_breakdown_top(values, cache):
    """Table 3's own master table -- structurally identical to
    build_full_weighted_breakdown() above (same per-row assembly from the
    same kind of Python dicts, just the _TOP-suffixed ones), with its own
    rank order (get_master_rank_order_top()), own weight pool
    (WEIGHT_MAP_TOP), and its own top-appropriate status wording via
    _TOP_STATUS_TEXT above. No Power Law veto row here -- Power Law is a
    bottom-calling model with no published top-side analog, so it isn't
    duplicated onto this table. No consecutive-days annotation either --
    that's a top-7-by-weight feature and WEIGHT_MAP_TOP is still empty
    (Phase 2)."""
    rows = []
    for i, token in enumerate(get_master_rank_order_top(), start=1):
        name = DISPLAY_NAMES.get(token, token)
        target = values.get(f"{token}_TOP_TARGET", "—")
        formatter = READING_FORMATTERS.get(token)
        if formatter:
            reading_val = formatter(values)
        else:
            reading_val = values.get(token)
            reading_val = "—" if reading_val is None else reading_val
        reading_val = f"{reading_val}{asof_caption_html(values, token)}"

        caveat = NAME_CAVEAT.get(token, "")
        caveat_html = f' <span class="caveat">{caveat}</span>' if caveat else ""
        tooltip_text = TOOLTIP_TEXT_TOP.get(token, "")
        tooltip_html = (
            f' <span class="tip-wrap"><span class="tip-icon" tabindex="0">i</span>'
            f'<span class="tip-content">{tooltip_text}</span></span>'
        ) if tooltip_text else ""
        is_weighted = token in WEIGHT_MAP_TOP
        anchor_html = ' <span class="anchor-icon">⚓</span>' if is_weighted else ""
        name_cell = f"{name}{caveat_html}{tooltip_html}{anchor_html}"

        src_url, src_label = SOURCE_URL.get(token, (None, "—"))
        source_html = f'<a href="{src_url}" target="_blank">{src_label}</a>' if src_url else src_label

        show_real_status = is_weighted or token in DISPLAYABLE_BUT_UNWEIGHTED_TOP
        if show_real_status:
            css = values.get(f"{token}_TOP_STATUS_CLASS")
            label = values.get(f"{token}_TOP_STATUS_LABEL", "CHECK")
            if css in _TOP_STATUS_TEXT:
                status_text, status_css = _TOP_STATUS_TEXT[css], css
            elif css == "st-watch":
                status_text, status_css = label, "st-watch"
            elif css == "st-no":
                status_text, status_css = label, "st-no"
            elif css == "st-mid" and label and label != "CHECK":
                # Real, non-generic st-mid state (e.g. Pi Cycle's own
                # NOT CROSSED / BUILDING HISTORY text) reaches the page
                # as-is, same discipline as the NVT_GC fix on Table 1.
                status_text, status_css = label, "st-mid"
            else:
                status_text, status_css = "NO READING TODAY", "st-mid"
        elif token in EXCLUSION_REASONS_TOP:
            status_text, status_css = "NOT YET SCORED", "st-mid"
        else:
            status_text, status_css = "NOT SCORED", "st-mid"

        if is_weighted:
            weight = WEIGHT_MAP_TOP[token]
            pct_of_total = round((weight / sum(WEIGHT_MAP_TOP.values())) * 100, 1)
            weight_display = f"{pct_of_total}%"
            rows.append(
                f'<tr><td class="rank-num">{i}</td><td class="ind-name">{name_cell}</td>'
                f'<td class="reading">{reading_val}</td>'
                f'<td class="reading">{weight_display}</td>'
                f'<td class="target">{target}</td>'
                f'<td><span class="status-pill {status_css}">{status_text}</span></td>'
                f'<td class="ind-source">{source_html}</td></tr>'
            )
        else:
            reason = EXCLUSION_REASONS_TOP.get(token, "Not currently scored")
            rows.append(
                f'<tr class="rank-na"><td class="rank-num">{i}</td>'
                f'<td class="ind-name">{name_cell}<div class="na-reason">{reason}</div></td>'
                f'<td class="reading">{reading_val}</td>'
                f'<td class="reading">N/A</td>'
                f'<td class="target">{target}</td>'
                f'<td><span class="status-pill {status_css}">{status_text}</span></td>'
                f'<td class="ind-source">{source_html}</td></tr>'
            )
    return "\n".join(rows)


# Colors: st-strong-buy/st-buy/st-near get their own color (a fired slice
# reads as fired at a glance); everything else (st-no/st-mid/st-watch)
# falls back to muted grey -- deliberately not enumerated per-class,
# since "not currently fired" should look the same regardless of why.
PIE_COLOR_MAP = {"st-strong-buy": "#5eae82", "st-buy": "#7dcea0", "st-near": "#8fb4d6"}
PIE_GREY = "#3d4654"


def build_weight_pie_svg(values):
    """Inline SVG (no JS charting library, this is a static HTML page) --
    one slice per currently-weighted indicator, sized by its share of the
    total weight pool, colored by whether it's fired today. Unweighted
    indicators (Realized Price, Thermocap pre-bootstrap, etc.) have no
    meaningful weight share and get no slice.

    Slice boundaries are computed from a running WEIGHT total divided by
    the grand total at each step -- not by repeatedly adding pre-divided
    fractional degrees -- so floating-point rounding can't accumulate
    across slices. Since the final running total always equals the grand
    total exactly (same float value divided by itself is exactly 1.0 in
    IEEE754), the last slice's end angle is always exactly 360.0, closing
    the circle with no gap or overlap regardless of how many slices
    precede it or how their individual fractions round."""
    slices = [(DISPLAY_NAMES.get(t, t), w, values.get(f"{t}_STATUS_CLASS", "st-mid"))
              for t, w in WEIGHT_MAP.items()]
    total = sum(w for _, w, _ in slices)
    cx, cy, r = 150, 150, 120
    fired_count = sum(1 for _, _, css in slices if css in ("st-strong-buy", "st-buy", "st-near"))

    paths = []
    cum_weight = 0.0
    angle = 0.0
    for label, weight, css in slices:
        cum_weight += weight
        start = angle
        end = (cum_weight / total) * 360
        angle = end
        large_arc = 1 if (end - start) > 180 else 0
        sx = cx + r * math.sin(math.radians(start)); sy = cy - r * math.cos(math.radians(start))
        ex = cx + r * math.sin(math.radians(end)); ey = cy - r * math.cos(math.radians(end))
        color = PIE_COLOR_MAP.get(css, PIE_GREY)
        frac = weight / total
        paths.append(
            f'<path d="M{cx},{cy} L{sx:.2f},{sy:.2f} A{r},{r} 0 {large_arc},1 {ex:.2f},{ey:.2f} Z" '
            f'fill="{color}"><title>{label}: {round(frac * 100, 1)}%</title></path>'
        )
    center_text = (
        f'<text x="{cx}" y="{cy}" text-anchor="middle" dominant-baseline="middle" '
        f'fill="white" font-size="20">{fired_count}/{len(slices)} fired</text>'
    )
    return f'<svg viewBox="0 0 300 300" width="260" height="260">{"".join(paths)}{center_text}</svg>'


# ---------------------------------------------------------------------------
# Persistent weighted-verdict trend chart — a full-history continuous SVG
# (every day from the earliest VERDICT_HISTORY entry through the latest)
# plus one self-contained SVG line-chart panel per calendar month, wrapped
# in a click-through Previous/Next navigator. The page's JavaScript stays
# deliberately minimal: monthly show/hide, and scrolling the full-history
# chart to the latest day on load. New months get their own panel
# automatically the first time an entry for that month appears in
# VERDICT_HISTORY — nothing here is hardcoded to June/July.
# ---------------------------------------------------------------------------
VERDICT_TREND_COLORS = {"cycle_bottom_pct": "#7dcea0", "momentum_shift_pct": "#8fb4d6", "cycle_top_pct": "#e08a8a"}
VERDICT_TREND_LABELS = {"cycle_bottom_pct": "Cycle Bottom", "momentum_shift_pct": "Momentum Shift", "cycle_top_pct": "Cycle Top"}
VERDICT_TREND_SERIES = ("cycle_bottom_pct", "momentum_shift_pct", "cycle_top_pct")
# Staggered per-series marker radius (drawn in VERDICT_TREND_SERIES order,
# so a later series' marker sits ON TOP of an earlier one at the same
# pixel) -- deliberately NOT a flat radius. When two series tie on the
# exact same value (e.g. Momentum Shift and Cycle Top both reading 0.0%,
# a real recurring case), a flat radius would let the later-drawn circle
# fully hide the earlier one. Bigger-drawn-first means a tied earlier
# series' color still shows as a visible ring around the smaller one on
# top -- a genuine concentric-rings display, not just a bigger dot. Also
# larger across the board than the original flat 2.4 (a lone point in an
# otherwise-empty month was too easy to mistake for nothing there).
VERDICT_TREND_MARKER_RADIUS = {"cycle_bottom_pct": 5.0, "momentum_shift_pct": 3.8, "cycle_top_pct": 2.8}
VERDICT_TREND_MARKER_STROKE = "#10141a"  # matches --bg -- same cutout-ring technique build_weight_pie_svg() already uses (stroke:var(--bg)) to keep adjacent/overlapping shapes visually separated
VERDICT_TREND_GRID = "#2a313c"
VERDICT_TREND_AXIS = "#7b8696"
_MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August",
                "September", "October", "November", "December")
_MONTH_SHORT = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _verdict_trend_month_svg(year, month, day_values):
    """One month's complete, self-contained chart: 0-100% y-axis with
    gridlines, day-of-month x-axis (1..days_in_month, whatever that month
    actually has), three polylines (one per VERDICT_TREND_SERIES) built as
    an SVG <path> so a day with no reading (None — insufficient data, not
    fabricated) breaks the line into separate segments (a moveto) instead
    of interpolating across the gap or crashing."""
    days_in_month = calendar.monthrange(year, month)[1]
    width, height = 700, 300
    left, right, top, bottom = 46, 16, 18, 34
    plot_w, plot_h = width - left - right, height - top - bottom

    def x_of(day):
        if days_in_month <= 1:
            return left + plot_w / 2
        return left + (day - 1) / (days_in_month - 1) * plot_w

    def y_of(pct):
        return top + (100 - pct) / 100 * plot_h

    svg = [f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
           f'aria-label="Weighted verdict trend, {_MONTH_NAMES[month-1]} {year}">']

    # Gridlines + y-axis labels (0/25/50/75/100%)
    for pct in (0, 25, 50, 75, 100):
        gy = y_of(pct)
        svg.append(f'<line x1="{left}" y1="{gy:.1f}" x2="{width-right}" y2="{gy:.1f}" '
                    f'stroke="{VERDICT_TREND_GRID}" stroke-width="1"/>')
        svg.append(f'<text x="{left-8}" y="{gy+4:.1f}" text-anchor="end" font-size="10" fill="{VERDICT_TREND_AXIS}">{pct}%</text>')

    # X-axis day ticks: day 1, every 5th day, and the last day of the month
    tick_days = sorted(set([1] + list(range(5, days_in_month, 5)) + [days_in_month]))
    for d in tick_days:
        tx = x_of(d)
        svg.append(f'<text x="{tx:.1f}" y="{height-bottom+16}" text-anchor="middle" font-size="10" '
                    f'fill="{VERDICT_TREND_AXIS}">{d}</text>')
    svg.append(f'<line x1="{left}" y1="{height-bottom:.1f}" x2="{width-right}" y2="{height-bottom:.1f}" '
                f'stroke="{VERDICT_TREND_GRID}" stroke-width="1"/>')

    # Three series: broken-path line + small markers at each real reading.
    # Markers use a staggered radius + a thin background-colored stroke
    # (VERDICT_TREND_MARKER_RADIUS/_STROKE above) so two series tied on the
    # exact same value stay visually distinguishable as concentric rings,
    # rather than the later-drawn one fully hiding the earlier one.
    for series_key in VERDICT_TREND_SERIES:
        color = VERDICT_TREND_COLORS[series_key]
        radius = VERDICT_TREND_MARKER_RADIUS[series_key]
        d_parts, markers = [], []
        pen_down = False
        for day in range(1, days_in_month + 1):
            v = day_values.get(day, {}).get(series_key)
            if v is None:
                pen_down = False
                continue
            px, py = x_of(day), y_of(v)
            d_parts.append(f"{'L' if pen_down else 'M'} {px:.1f} {py:.1f}")
            markers.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{radius}" fill="{color}" '
                            f'stroke="{VERDICT_TREND_MARKER_STROKE}" stroke-width="1"><title>'
                            f'{_MONTH_NAMES[month-1]} {day}: {VERDICT_TREND_LABELS[series_key]} {v}%</title></circle>')
            pen_down = True
        if d_parts:
            svg.append(f'<path d="{" ".join(d_parts)}" fill="none" stroke="{color}" stroke-width="2" '
                        f'stroke-linejoin="round" stroke-linecap="round"/>')
        svg.extend(markers)

    svg.append("</svg>")
    return "".join(svg)


def _verdict_history_rows(history):
    """Parse VERDICT_HISTORY into chronological (date, series-dict) rows.
    Malformed dates are skipped rather than guessed."""
    rows = []
    for entry in sorted(history, key=lambda e: e.get("date", "")):
        d_str = entry.get("date")
        if not d_str:
            continue
        try:
            y, m, day = int(d_str[0:4]), int(d_str[5:7]), int(d_str[8:10])
            dt = date(y, m, day)
        except (ValueError, IndexError):
            continue
        rows.append((dt, {k: entry.get(k) for k in VERDICT_TREND_SERIES}))
    return rows


def _format_chart_date(dt):
    return f"{dt.day} {_MONTH_SHORT[dt.month - 1]} {dt.year}"


def _verdict_trend_full_svg(rows):
    """One continuous chart covering every stored verdict day. Width grows
    with the series so the SVG stays readable inside a horizontal scroller
    instead of compressing months into a single viewport. Daily markers
    are omitted here (they collide once the series is longer than a
    month); the latest point of each series is marked so 'now' is obvious.
    A missing reading still breaks the line rather than interpolating."""
    n = len(rows)
    px_per_day = 9
    # Y-axis labels live in a separate sticky SVG, so the scrolling plot
    # only needs a small left pad. Gridlines stay on this SVG.
    left, right, top, bottom = 10, 28, 22, 52
    plot_w = max(680, max(n - 1, 1) * px_per_day)
    width, height = left + plot_w + right, 348
    plot_h = height - top - bottom

    def x_of(i):
        if n <= 1:
            return left + plot_w / 2
        return left + i / (n - 1) * plot_w

    def y_of(pct):
        return top + (100 - pct) / 100 * plot_h

    start_label = _format_chart_date(rows[0][0])
    end_label = _format_chart_date(rows[-1][0])
    svg = [f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
           f'aria-label="Full weighted verdict history from {start_label} to {end_label}">']

    for pct in (0, 25, 50, 75, 100):
        gy = y_of(pct)
        svg.append(f'<line x1="{left}" y1="{gy:.1f}" x2="{width - right}" y2="{gy:.1f}" '
                    f'stroke="{VERDICT_TREND_GRID}" stroke-width="1"/>')

    # Month boundaries + first-of-month labels, plus explicit start/end dates.
    labeled = set()
    for i, (dt, _vals) in enumerate(rows):
        if dt.day == 1 or i == 0:
            tx = x_of(i)
            svg.append(f'<line x1="{tx:.1f}" y1="{top}" x2="{tx:.1f}" y2="{height - bottom}" '
                        f'stroke="{VERDICT_TREND_GRID}" stroke-width="1" stroke-dasharray="3 4"/>')
            label = f"1 {_MONTH_SHORT[dt.month - 1]}" if dt.day == 1 else _format_chart_date(dt)
            svg.append(f'<text x="{tx:.1f}" y="{height - bottom + 18}" text-anchor="middle" font-size="11" '
                        f'fill="{VERDICT_TREND_AXIS}">{label}</text>')
            labeled.add(i)
    if (n - 1) not in labeled:
        tx = x_of(n - 1)
        svg.append(f'<text x="{tx:.1f}" y="{height - bottom + 18}" text-anchor="end" font-size="11" '
                    f'fill="{VERDICT_TREND_AXIS}">{end_label}</text>')
    svg.append(f'<line x1="{left}" y1="{height - bottom:.1f}" x2="{width - right}" y2="{height - bottom:.1f}" '
                f'stroke="{VERDICT_TREND_GRID}" stroke-width="1"/>')
    svg.append(f'<text x="{left}" y="{height - 10}" text-anchor="start" font-size="11" '
                f'fill="{VERDICT_TREND_AXIS}">Start · {start_label}</text>')
    svg.append(f'<text x="{width - right}" y="{height - 10}" text-anchor="end" font-size="11" '
                f'fill="{VERDICT_TREND_AXIS}">Latest · {end_label}</text>')

    for series_key in VERDICT_TREND_SERIES:
        color = VERDICT_TREND_COLORS[series_key]
        radius = VERDICT_TREND_MARKER_RADIUS[series_key]
        d_parts = []
        pen_down = False
        last_point = None
        for i, (dt, vals) in enumerate(rows):
            v = vals.get(series_key)
            if v is None:
                pen_down = False
                continue
            px, py = x_of(i), y_of(v)
            d_parts.append(f"{'L' if pen_down else 'M'} {px:.1f} {py:.1f}")
            last_point = (px, py, dt, v)
            pen_down = True
        if d_parts:
            svg.append(f'<path d="{" ".join(d_parts)}" fill="none" stroke="{color}" stroke-width="2.2" '
                        f'stroke-linejoin="round" stroke-linecap="round"/>')
        if last_point:
            px, py, dt, v = last_point
            svg.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{radius}" fill="{color}" '
                f'stroke="{VERDICT_TREND_MARKER_STROKE}" stroke-width="1"><title>'
                f'{_format_chart_date(dt)}: {VERDICT_TREND_LABELS[series_key]} {v}%</title></circle>'
            )

    svg.append("</svg>")
    return "".join(svg)


def _verdict_trend_yaxis_svg(height=348, top=22, bottom=52):
    """Fixed 0-100% labels that stay visible while the full-history plot
    scrolls. Heights match _verdict_trend_full_svg()."""
    width = 44
    plot_h = height - top - bottom

    def y_of(pct):
        return top + (100 - pct) / 100 * plot_h

    svg = [f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" aria-hidden="true">']
    for pct in (0, 25, 50, 75, 100):
        gy = y_of(pct)
        svg.append(f'<text x="{width - 6}" y="{gy + 4:.1f}" text-anchor="end" font-size="11" '
                    f'fill="{VERDICT_TREND_AXIS}">{pct}%</text>')
    svg.append("</svg>")
    return "".join(svg)


def build_verdict_trend_html(cache):
    """Renders the full-history continuous chart, then the monthly
    click-through panels as a quick-jump. Defaults the monthly view to
    the MOST RECENT month with data. The full-history scroller is set to
    show the latest days on load; earlier history is reached by scrolling
    left. JavaScript stays minimal: monthly show/hide, and one scroll-to-
    end on the full-history container."""
    history = cache.get("VERDICT_HISTORY", [])
    rows = _verdict_history_rows(history)
    if not rows:
        return '<div class="verdict-trend-empty">No verdict history accumulated yet — this fills in day by day.</div>'

    months = {}  # "YYYY-MM" -> {day_of_month: {series_key: pct}}
    for dt, vals in rows:
        month_key = f"{dt.year:04d}-{dt.month:02d}"
        months.setdefault(month_key, {})[dt.day] = vals

    month_keys = sorted(months.keys())  # chronological, earliest first
    panels = []
    for i, month_key in enumerate(month_keys):
        y, m = int(month_key[0:4]), int(month_key[5:7])
        svg = _verdict_trend_month_svg(y, m, months[month_key])
        display = "block" if i == len(month_keys) - 1 else "none"  # default: most recent month
        panels.append(
            f'<div class="verdict-month-panel" id="verdict-panel-{i}" style="display:{display};" '
            f'data-label="{_MONTH_NAMES[m-1]} {y}">{svg}</div>'
        )

    legend = "".join(
        f'<span class="verdict-legend-item"><span class="verdict-legend-dot" '
        f'style="background:{VERDICT_TREND_COLORS[k]};"></span>{VERDICT_TREND_LABELS[k]}</span>'
        for k in VERDICT_TREND_SERIES
    )
    last_i = len(month_keys) - 1
    initial_label = f"{_MONTH_NAMES[int(month_keys[-1][5:7])-1]} {month_keys[-1][0:4]}"
    start_label = _format_chart_date(rows[0][0])
    end_label = _format_chart_date(rows[-1][0])
    full_svg = _verdict_trend_full_svg(rows)
    yaxis_svg = _verdict_trend_yaxis_svg()

    return f'''<div class="verdict-trend">
      <div class="verdict-full">
        <div class="verdict-full-head">
          <div>
            <div class="verdict-full-kicker">Full history</div>
            <div class="verdict-full-title">Weighted verdict since inception</div>
          </div>
          <div class="verdict-full-range">{start_label} → {end_label} · {len(rows)} days</div>
        </div>
        <p class="verdict-full-hint">Scroll sideways to move from the latest reading back to {start_label}. Month markers sit on the first of each month.</p>
        <div class="verdict-full-chart">
          <div class="verdict-full-yaxis">{yaxis_svg}</div>
          <div class="verdict-full-scroll" id="verdict-full-scroll" tabindex="0" role="region" aria-label="Scrollable full verdict history from {start_label} to {end_label}">
            {full_svg}
          </div>
        </div>
        <div class="verdict-legend">{legend}</div>
      </div>
      <div class="verdict-month-jump">
        <div class="verdict-month-jump-label">Jump by month</div>
        <div class="verdict-nav">
          <button type="button" id="verdict-prev" onclick="verdictTrendNav(-1)" {"disabled" if last_i <= 0 else ""}>◀ Prev</button>
          <span class="verdict-month-label" id="verdict-month-label">{initial_label}</span>
          <button type="button" id="verdict-next" onclick="verdictTrendNav(1)" disabled>Next ▶</button>
        </div>
        <div class="verdict-panels">{"".join(panels)}</div>
        <div class="verdict-legend">{legend}</div>
      </div>
      <script>
        var verdictTrendIndex = {last_i};
        var verdictTrendCount = {len(month_keys)};
        function verdictTrendShow(i) {{
          for (var j = 0; j < verdictTrendCount; j++) {{
            var panel = document.getElementById('verdict-panel-' + j);
            if (panel) {{ panel.style.display = (j === i) ? 'block' : 'none'; }}
          }}
          var current = document.getElementById('verdict-panel-' + i);
          document.getElementById('verdict-month-label').textContent = current ? current.getAttribute('data-label') : '';
          document.getElementById('verdict-prev').disabled = (i <= 0);
          document.getElementById('verdict-next').disabled = (i >= verdictTrendCount - 1);
        }}
        function verdictTrendNav(delta) {{
          var next = verdictTrendIndex + delta;
          if (next < 0 || next >= verdictTrendCount) return;
          verdictTrendIndex = next;
          verdictTrendShow(verdictTrendIndex);
        }}
        (function () {{
          var scroller = document.getElementById('verdict-full-scroll');
          if (scroller) {{ scroller.scrollLeft = scroller.scrollWidth; }}
        }})();
      </script>
    </div>'''


def build_weight_pie_svg_top(values):
    """Table 3's own pie chart -- same slice-boundary math as
    build_weight_pie_svg() above (same running-total approach, same
    floating-point-safe closure), reading WEIGHT_MAP_TOP and the
    "_TOP_STATUS_CLASS"-suffixed values instead. WEIGHT_MAP_TOP is still
    empty through Phase 2, so this explicitly handles the zero-weight case
    (the original function never needed to, since WEIGHT_MAP always has
    real entries) rather than dividing by zero."""
    slices = [(DISPLAY_NAMES.get(t, t), w, values.get(f"{t}_TOP_STATUS_CLASS", "st-mid"))
              for t, w in WEIGHT_MAP_TOP.items()]
    total = sum(w for _, w, _ in slices)
    if not total:
        return ('<svg viewBox="0 0 300 300" width="260" height="260">'
                '<circle cx="150" cy="150" r="120" fill="#3a4150"/>'
                '<text x="150" y="150" text-anchor="middle" dominant-baseline="middle" '
                'fill="white" font-size="16">No weighted indicators yet</text></svg>')
    cx, cy, r = 150, 150, 120
    fired_count = sum(1 for _, _, css in slices if css in ("st-strong-buy", "st-buy", "st-near"))

    paths = []
    cum_weight = 0.0
    angle = 0.0
    for label, weight, css in slices:
        cum_weight += weight
        start = angle
        end = (cum_weight / total) * 360
        angle = end
        large_arc = 1 if (end - start) > 180 else 0
        sx = cx + r * math.sin(math.radians(start)); sy = cy - r * math.cos(math.radians(start))
        ex = cx + r * math.sin(math.radians(end)); ey = cy - r * math.cos(math.radians(end))
        color = PIE_COLOR_MAP.get(css, PIE_GREY)
        frac = weight / total
        paths.append(
            f'<path d="M{cx},{cy} L{sx:.2f},{sy:.2f} A{r},{r} 0 {large_arc},1 {ex:.2f},{ey:.2f} Z" '
            f'fill="{color}"><title>{label}: {round(frac * 100, 1)}%</title></path>'
        )
    center_text = (
        f'<text x="{cx}" y="{cy}" text-anchor="middle" dominant-baseline="middle" '
        f'fill="white" font-size="20">{fired_count}/{len(slices)} fired</text>'
    )
    return f'<svg viewBox="0 0 300 300" width="260" height="260">{"".join(paths)}{center_text}</svg>'


# Matches the two live-indicator table sections in the template exactly —
# used only for the summary counts below, not for scoring itself.
CORE_TOKENS = ("MVRV_Z", "REALIZED_PRICE", "PUELL", "RESERVE_RISK", "THERMOCAP",
               "LTH_SOPR", "NRPL", "SUPPLY_LOSS", "ASOPR_EST")
SELF_COMPUTED_TOKENS = ("PROD_COST", "MAYER", "DRAWDOWN", "MINER_CAP", "NVT_GC",
                         "FNG", "MACD", "RSI", "BOLLINGER", "CYCLE_RHYTHM",
                         "ACTIVE_ADDR_DEV")


def _count_bucket(values, tokens):
    """(buy_count, scored_count, pct) for a group of tokens — only counts
    ones currently carrying real weight (in WEIGHT_MAP), matching the
    "weighted indicators" framing this box is meant to report on. A
    near-threshold reading (st-near) counts as buy-favorable here too,
    same treatment as the main verdict."""
    scored = [t for t in tokens if t in WEIGHT_MAP]
    buy = [t for t in scored if values.get(f"{t}_STATUS_CLASS") in ("st-strong-buy", "st-buy", "st-near")]
    n_scored = len(scored)
    n_buy = len(buy)
    pct = round((n_buy / n_scored) * 100, 1) if n_scored else 0.0
    return n_buy, n_scored, pct


def _render_summary_box(cells, main_pct_display, main_label):
    """Shared .summary-box > .summary-row > .summary-cell outer markup for
    both signal summary boxes -- presentational layer only. Cell count and
    values are entirely the caller's call (4 fractions for Bottom via
    _count_bucket(), 2 for Top via _count_bucket_top()); this only removes
    the duplicated HTML shape between the two, not the genuinely separate
    weight-pool data logic feeding them."""
    cell_html = "".join(
        f'''
        <div class="summary-cell">
          <div class="summary-frac">{frac}</div>
          <div class="summary-label">{label}</div>
          <div class="summary-pct">{pct}%</div>
        </div>'''
        for frac, label, pct in cells
    )
    return f'''<div class="summary-box">
      <div class="summary-row">{cell_html}
        <div class="summary-cell summary-cell-main">
          <div class="summary-pct-main">{main_pct_display}</div>
          <div class="summary-label">{main_label}</div>
        </div>
      </div>
    </div>'''


def build_signal_summary_html(values):
    """Three fractions (core / self-computed / all weighted indicators)
    plus the actual weight-adjusted percentage, in one compact box. The
    weighted percentage is the one that actually drives the verdict —
    deliberately shown larger than the three simple counts, which are
    context, not the headline number."""
    core_buy, core_total, core_pct = _count_bucket(values, CORE_TOKENS)
    self_buy, self_total, self_pct = _count_bucket(values, SELF_COMPUTED_TOKENS)
    all_buy, all_total, all_pct = _count_bucket(values, CORE_TOKENS + SELF_COMPUTED_TOKENS)
    weighted_pct = values.get("VERDICT_PCT")
    weighted_pct_display = f"{weighted_pct}%" if weighted_pct is not None else "—"

    cells = [
        (f"{core_buy}/{core_total}", "Core indicators signaling bottom", core_pct),
        (f"{self_buy}/{self_total}", "Self-computed indicators signaling bottom", self_pct),
        (f"{all_buy}/{all_total}", "All weighted indicators signaling bottom", all_pct),
    ]
    return _render_summary_box(cells, weighted_pct_display, "⚓ Actual weighted percentage ⚓")


def _count_bucket_top(values, tokens):
    """Table 3 equivalent of _count_bucket() -- reads WEIGHT_MAP_TOP and
    "_TOP_STATUS_CLASS" instead."""
    scored = [t for t in tokens if t in WEIGHT_MAP_TOP]
    buy = [t for t in scored if values.get(f"{t}_TOP_STATUS_CLASS") in ("st-strong-buy", "st-buy", "st-near")]
    n_scored = len(scored)
    n_buy = len(buy)
    pct = round((n_buy / n_scored) * 100, 1) if n_scored else 0.0
    return n_buy, n_scored, pct


def build_signal_summary_html_top(values):
    """Table 3's own summary box -- simpler than build_signal_summary_html()
    above by design: Table 3 has ~10 indicators total, not the ~20 Table 1
    has, so a Core/Self-computed split would be an arbitrary categorical
    line with nothing real behind it. One fraction (all weighted
    indicators) plus the main weighted percentage is proportionate to the
    actual indicator count. Shares _render_summary_box() with Table 1's
    box -- same outer HTML shape, deliberately fewer cells."""
    all_buy, all_total, all_pct = _count_bucket_top(values, tuple(WEIGHT_MAP_TOP.keys()))
    weighted_pct = values.get("VERDICT_PCT_TOP")
    weighted_pct_display = f"{weighted_pct}%" if weighted_pct is not None else "—"

    cells = [(f"{all_buy}/{all_total}", "All weighted indicators signaling top", all_pct)]
    return _render_summary_box(cells, weighted_pct_display, "⚠️ Actual weighted percentage ⚠️")


def build_verdict(values):
    scored, excluded_names, buy_names = [], [], []
    for token, weight in WEIGHT_MAP.items():
        css = values.get(f"{token}_STATUS_CLASS")
        name = DISPLAY_NAMES.get(token, token)
        if css in ("st-strong-buy", "st-buy"):
            # A strong-buy reading (crossed by >=2 sigma) counts exactly
            # like a normal buy-favorable one here -- it's a real signal,
            # just a stronger one, not a separate scoring tier.
            scored.append((token, weight, True))
            buy_names.append(name)
        elif css == "st-near":
            # Near-threshold leeway (BORDERLINE BUY): counts as
            # buy-favorable per your own call, but visibly marked so it's
            # never confused with a clean, fully-crossed reading.
            scored.append((token, weight, True))
            buy_names.append(f"{name} (borderline)")
        elif css == "st-no":
            scored.append((token, weight, False))
        else:
            excluded_names.append(name)  # st-mid or missing = CHECK/context this run, excluded from scoring

    total_weight = sum(w for _, w, _ in scored)
    buy_weight = sum(w for _, w, buy in scored if buy)
    pct = round((buy_weight / total_weight) * 100, 1) if total_weight else None
    buy_count = sum(1 for _, _, buy in scored if buy)
    total_count = len(scored)

    if pct is None:
        headline = "Insufficient data this run"
        body = ("Not enough indicators returned usable readings to synthesize a verdict this run — "
                "check the Action log for what failed.")
    elif pct < 25:
        headline = "Minimal confluence"
        body = ("Few of the weighted indicators are in buy-favorable territory right now. Historically, "
                "a reading this low has preceded further consolidation or continued decline rather than an "
                "imminent bottom. The higher-probability read for the next few weeks is more of the same — "
                "not urgency.")
    elif pct < 50:
        headline = "Partial confluence — early accumulation zone"
        body = ("A meaningful minority of indicators are buy-favorable, concentrated more in the technical/"
                "sentiment tier than the core on-chain valuation tier. In 2018 and 2022, this stage typically "
                "preceded the actual low by anywhere from several weeks to a few months. Reads as 'still "
                "forming,' not confirmed.")
    elif pct < 75:
        headline = "Strong confluence forming"
        body = ("A majority of tracked indicators, including some in the core on-chain tier, are now aligned. "
                "In prior cycles, this level of confluence has shown up within roughly one to three months of "
                "the eventual cycle low. This has historically been a zone where gradual accumulation — not "
                "waiting for perfect confirmation — outperformed sitting in cash. The master signal below "
                "still has final say.")
    else:
        headline = "Near-maximal confluence"
        body = ("Almost every tracked indicator is aligned — a configuration that has historically coincided "
                "with, or shortly preceded, the actual cycle low in 2015, 2018, and 2022. About as strong a "
                "secondary-signal picture as this framework produces.")

    return {
        "VERDICT_PCT": pct if pct is not None else "—",
        "VERDICT_COUNT": f"{buy_count}/{total_count}",
        "VERDICT_HEADLINE": headline,
        "VERDICT_BODY": body,
        "VERDICT_BUY_LIST": ", ".join(buy_names) if buy_names else "none this run",
        "VERDICT_EXCLUDED_COUNT": len(excluded_names),
        "VERDICT_EXCLUDED_LIST": ", ".join(excluded_names) if excluded_names else "none",
    }


# ---------------------------------------------------------------------------
# Capital Deployment Tranches -- a read-only, additive display feature. Does
# NOT feed WEIGHT_MAP, get_master_rank_order(), or the weighted verdict
# above; purely a second lens on the same underlying indicators, sequenced
# by the observed 2015/2018/2022 firing order: Reserve Risk and LTH-SOPR
# (long-term-holder-conviction signals) tend to turn first, MVRV Z-Score and
# Puell (core valuation-vs-issuance signals) confirm next, and Hash Ribbons'
# recovery (miners capitulating, then turning back up) has historically
# been the last, most-confirming signal of the group -- hence "early
# movers" -> "core confirmers" -> "all clear."
#
# PERSISTENCE: a single favorable day is noise as often as it's signal --
# requiring 5 consecutive calendar days before a component counts toward
# CONFIRMED avoids flagging a tranche live on a one-day wobble. Reuses
# consecutive_buy_days() (already built for Reserve Risk/LTH-SOPR's "X
# days" annotation) for the three numeric threshold-crossing components;
# Hash Ribbons' categorical state needs state_streak() instead (see its own
# docstring for why consecutive_buy_days() doesn't apply there).
TRANCHE_PERSISTENCE_DAYS = 5


def _component_state(days):
    """Tri-state classification for one component's persistence day-count --
    'confirmed' (>=TRANCHE_PERSISTENCE_DAYS consecutive days), 'flashing'
    (1 to TRANCHE_PERSISTENCE_DAYS-1), or 'not-yet' (0). Shared by every
    consumer of _compute_tranche_data() below (the detailed §2 panel AND
    the checklist widget) so they can never disagree about what state a
    given day-count represents."""
    if days >= TRANCHE_PERSISTENCE_DAYS:
        return "confirmed"
    if days >= 1:
        return "flashing"
    return "not-yet"


def _compute_tranche_data(values, cache):
    """Single source of truth for every tranche component's persistence
    day-count -- computed once here, consumed by BOTH build_tranche_status()
    (the detailed §2 panel) and build_tranche_checklist_html() (the compact
    checklist widget), so the two displays are structurally incapable of
    drifting out of sync with each other; neither re-derives a day-count
    the other already computed.

    Returns [{"name": ..., "components": [(label, days), ...]}, ...], one
    dict per tranche, in order."""
    # Tranche 1 — Early Movers: Reserve Risk + LTH-SOPR, both already
    # numeric threshold-crossing indicators in BG_METRICS.
    rr_dir, rr_thr = BG_METRICS["RESERVE_RISK"][1], BG_METRICS["RESERVE_RISK"][2]
    lth_dir, lth_thr = BG_METRICS["LTH_SOPR"][1], BG_METRICS["LTH_SOPR"][2]
    rr_days = (consecutive_buy_days(cache, "RESERVE_RISK", rr_dir, rr_thr) or 0) if rr_thr is not None else 0
    lth_days = (consecutive_buy_days(cache, "LTH_SOPR", lth_dir, lth_thr) or 0) if lth_thr is not None else 0

    # Tranche 2 — Core Confirmers: MVRV Z-Score (adaptive threshold if it's
    # live yet, else the same fixed 0.0 fallback the rest of the page is
    # using today — always the SAME threshold actually in effect, not a
    # second, disconnected copy of the logic) + Puell Multiple.
    mvrv_thr = None
    if MVRV_ADAPTIVE_THRESHOLD_ACTIVE:
        mvrv_thr, _mvrv_n = get_adaptive_mvrv_threshold(cache, hist_token=cm_hist_token("MVRV_Z"))
    if mvrv_thr is None:
        mvrv_thr = BG_METRICS["MVRV_Z"][2]
    puell_dir, puell_thr = BG_METRICS["PUELL"][1], BG_METRICS["PUELL"][2]
    mvrv_days = (consecutive_buy_days(cache, cm_hist_token("MVRV_Z"), "low", mvrv_thr) or 0) if mvrv_thr is not None else 0
    puell_days = (consecutive_buy_days(cache, cm_hist_token("PUELL"), puell_dir, puell_thr) or 0) if puell_thr is not None else 0

    # Tranche 3 — All Clear: Hash Ribbons flipping from CAPITULATION to its
    # recovery/BUY SIGNAL state. Categorical, not threshold-based, so this
    # reads the day-streak state_streak() already maintained in main() (via
    # cache["MINER_CAP__streak"]) rather than consecutive_buy_days().
    mc_days = cache.get("MINER_CAP__streak", {}).get("count", 0)

    return [
        {"name": "Tranche 1 (~20-25% allocation) — Early Movers",
         "components": [("Reserve Risk", rr_days), ("LTH-SOPR", lth_days)]},
        {"name": "Tranche 2 (~35-40% allocation) — Core Confirmers",
         "components": [("MVRV Z-Score", mvrv_days), ("Puell Multiple", puell_days)]},
        {"name": "Tranche 3 (remainder) — All Clear",
         "components": [("Hash Ribbons recovery", mc_days)]},
    ]


def _tranche_verdict(component_days):
    """Given each component's day-count, the tranche-level status: CONFIRMED
    only when every component has independently held for
    TRANCHE_PERSISTENCE_DAYS+ days; PARTIAL when at least one component is
    favorable today (persisted or still flashing) but not all of them are
    confirmed; NOT YET when nothing is firing at all."""
    confirmed = sum(1 for d in component_days if d >= TRANCHE_PERSISTENCE_DAYS)
    firing = sum(1 for d in component_days if d >= 1)
    if confirmed == len(component_days) and confirmed > 0:
        return "✅ CONFIRMED", "tranche-confirmed"
    if firing >= 1:
        return "⚠️ PARTIAL", "tranche-partial"
    return "⛔ NOT YET", "tranche-not-yet"


def _component_label_text(label, days):
    """Detailed-panel text for one component, e.g. 'Reserve Risk ✓' /
    'LTH-SOPR 🟡 flashing (day 2/5)' / 'Puell Multiple not yet' -- text
    form of the same tri-state _component_state() classifies."""
    state = _component_state(days)
    if state == "confirmed":
        return f"{label} ✓"
    if state == "flashing":
        return f"{label} \U0001f7e1 flashing (day {days}/{TRANCHE_PERSISTENCE_DAYS})"
    return f"{label} not yet"


def build_tranche_status(values, cache, tranche_data=None):
    """Returns ready-to-insert HTML for {{TRANCHE_STATUS_HTML}} -- three
    rows, cheat-sheet style, each showing the tranche verdict plus which
    component(s) are firing. See the module comment above for the
    early-movers/core-confirmers/all-clear rationale and the persistence
    rule. `tranche_data` lets a caller that already computed
    _compute_tranche_data() (e.g. main(), so it can also feed
    build_tranche_checklist_html() from the exact same data) pass it
    straight through instead of this function recomputing it."""
    if tranche_data is None:
        tranche_data = _compute_tranche_data(values, cache)

    mc_state = values.get("MINER_CAP_STATE", "CHECK")
    rows = []
    for i, tranche in enumerate(tranche_data):
        component_days = [days for _, days in tranche["components"]]
        verdict, css = _tranche_verdict(component_days)
        if i == 2:
            # Tranche 3's single component keeps its own richer wording
            # (matching the original pre-checklist text exactly) rather
            # than the generic "{label} ✓" / "not yet" phrasing the other
            # two tranches use -- still deriving purely from `days`, the
            # same shared day-count, not a second computation.
            label, days = tranche["components"][0]
            state = _component_state(days)
            if state == "confirmed":
                components_text = f"Hash Ribbons ✓ BUY SIGNAL confirmed ({days}d)"
            elif state == "flashing":
                components_text = f"Hash Ribbons \U0001f7e1 flashing (day {days}/{TRANCHE_PERSISTENCE_DAYS})"
            else:
                components_text = f"Hash Ribbons: {mc_state.lower()}"
        else:
            components_text = ", ".join(_component_label_text(label, days) for label, days in tranche["components"])
        rows.append((tranche["name"], verdict, css, components_text))

    row_html = "\n".join(
        f'<div class="tranche-row {css}"><div class="tranche-name">{name}</div>'
        f'<div class="tranche-verdict">{verdict}</div>'
        f'<div class="tranche-components">{components}</div></div>'
        for name, verdict, css, components in rows
    )
    return row_html


# Unicode box glyphs for the checklist widget: BALLOT BOX WITH CHECK (☑),
# CIRCLE WITH RIGHT HALF BLACK (◑, used as a "half-filled" stand-in for the
# flashing/in-progress state), plain BALLOT BOX (☐).
_CHECKLIST_GLYPH = {"confirmed": "☑", "flashing": "◑", "not-yet": "☐"}


def build_tranche_checklist_html(tranche_data):
    """Compact to-do-list-style widget for {{TRANCHE_CHECKLIST_HTML}} -- a
    3-second-glance view of the exact same tranche_data
    _compute_tranche_data() produces for the fuller §2 panel (single source
    of truth, see that function's docstring; this never re-derives a
    day-count). Each component gets its own checkbox (checked/flashing/
    unchecked per _component_state()); each tranche's own parent checkbox
    is checked only when EVERY one of its components is individually
    checked -- derived here from the children's states, never a separate
    stored flag. No explanatory copy -- that's what the §2 panel and README
    are for."""
    blocks = []
    for tranche in tranche_data:
        child_states = [_component_state(days) for _, days in tranche["components"]]
        if all(s == "confirmed" for s in child_states):
            parent_state = "confirmed"
        elif any(s in ("confirmed", "flashing") for s in child_states):
            parent_state = "flashing"
        else:
            parent_state = "not-yet"

        children_html = "\n".join(
            f'<div class="check-row check-child state-{state}">'
            f'<span class="checkbox state-{state}">{_CHECKLIST_GLYPH[state]}</span>'
            f'<span class="check-label">{label}</span></div>'
            for (label, _days), state in zip(tranche["components"], child_states)
        )
        blocks.append(
            f'<div class="checklist-tranche">'
            f'<div class="check-row check-parent state-{parent_state}">'
            f'<span class="checkbox state-{parent_state}">{_CHECKLIST_GLYPH[parent_state]}</span>'
            f'<span class="check-label">{tranche["name"]}</span></div>'
            f'{children_html}'
            f'</div>'
        )
    return f'<div class="tranche-checklist">{"".join(blocks)}</div>'


# ---------------------------------------------------------------------------
# MVRV-Z / Price bullish divergence -- a confirming/context signal, NOT a
# weighted indicator (never added to WEIGHT_MAP, _ALL_TRACKED_TOKENS, or
# either pie chart, per spec). Detects a classic bullish-divergence setup:
# price makes a LOWER low than its prior swing low, but MVRV Z-Score makes a
# HIGHER low -- i.e. the price washout isn't matched by an equally deep
# on-chain capitulation. NOTE: this pattern is NOT verified against the
# Nov 2022 bottom. Z recomputed from Coin Metrics data (MVRV and market cap,
# expanding-window sigma) was -0.25 at the 18 Jun 2022 price low ($19,014) and
# -0.36 at the 9 Nov 2022 low ($15,758): a LOWER Z low, not a higher one. The
# earlier "-1.36 vs -2.53" figures could not be reproduced from any source.
#
# Local-minimum definition: standard swing-low detection -- a day counts as
# a local minimum if its price is the lowest value in the +/-swing_window
# days around it (needs the full window on both sides to count, so the most
# recent `swing_window` days can never themselves qualify -- avoids calling
# "still falling" a bottom). Adjacent minima within swing_window days of
# each other are collapsed into one (keeping the lower price) so a multi-
# day flat bottom doesn't get counted as several separate swing lows.
MVRV_DIVERGENCE_LOOKBACK_DAYS = 180
MVRV_DIVERGENCE_SWING_WINDOW = 14
MVRV_DIVERGENCE_DATE_TOLERANCE_DAYS = 3  # how far a price minimum's date may sit from the
                                          # nearest available MVRV_Z__history date and still be
                                          # treated as "the Z-Score for that day" rather than N/A


def _find_local_price_minima(dated_price_history, lookback_days, swing_window):
    if not dated_price_history:
        return []
    series = sorted(dated_price_history, key=lambda t: t[0])
    cutoff = series[-1][0] - timedelta(days=lookback_days)
    window = [(d, p) for d, p in series if d >= cutoff]
    raw_minima = []
    for i in range(swing_window, len(window) - swing_window):
        d, p = window[i]
        sub_prices = [pp for _, pp in window[i - swing_window: i + swing_window + 1]]
        if p == min(sub_prices):
            raw_minima.append((d, p))
    # Collapse adjacent minima within swing_window days of each other --
    # a flat multi-day bottom shouldn't count as multiple distinct swing lows.
    minima = []
    for d, p in raw_minima:
        if minima and (d - minima[-1][0]).days <= swing_window:
            if p < minima[-1][1]:
                minima[-1] = (d, p)
        else:
            minima.append((d, p))
    return minima


def _nearest_dated_history_value(dates, values, target_date, tolerance_days):
    """Nearest cache["X__history"]["dates"]/["values"] entry to target_date,
    or None if the closest available point is further than tolerance_days
    away -- returning a distant point silently mislabeled as "the value for
    this day" would be worse than honestly reporting no match."""
    best_idx, best_diff = None, None
    for i, d_str in enumerate(dates):
        try:
            d = date.fromisoformat(d_str)
        except (TypeError, ValueError):
            continue
        diff = abs((d - target_date).days)
        if best_diff is None or diff < best_diff:
            best_idx, best_diff = i, diff
    if best_idx is None or best_diff > tolerance_days:
        return None
    return values[best_idx]


def detect_mvrv_price_divergence(cache, dated_price_history,
                                  lookback_days=MVRV_DIVERGENCE_LOOKBACK_DAYS,
                                  swing_window=MVRV_DIVERGENCE_SWING_WINDOW, hist_token="MVRV_Z"):
    """Returns a dict describing the divergence check -- always includes
    "available" (bool); when True, also "divergence" (bool) and "point1"/
    "point2" (each (date, price, z_score)); when False, "reason" (str)
    explaining honestly why no call could be made yet, plus "point1"/
    "point2" filled in wherever they WERE identifiable (e.g. minima found
    but no matching Z-Score history), so the eventual display can show
    partial progress rather than a bare N/A."""
    minima = _find_local_price_minima(dated_price_history, lookback_days, swing_window)
    if len(minima) < 2:
        return {
            "available": False,
            "reason": f"only {len(minima)} local price minima identified in the trailing "
                      f"{lookback_days}d (need 2) — {'not enough price history yet' if not dated_price_history else 'market has not made a clear swing low pattern yet'}",
            "point1": None, "point2": None,
        }
    first_min, second_min = minima[-2], minima[-1]

    mvrv_hist = cache.get(f"{hist_token}__history", {})
    mvrv_dates, mvrv_values = mvrv_hist.get("dates", []), mvrv_hist.get("values", [])
    z1 = _nearest_dated_history_value(mvrv_dates, mvrv_values, first_min[0], MVRV_DIVERGENCE_DATE_TOLERANCE_DAYS)
    z2 = _nearest_dated_history_value(mvrv_dates, mvrv_values, second_min[0], MVRV_DIVERGENCE_DATE_TOLERANCE_DAYS)
    point1 = (first_min[0], first_min[1], z1)
    point2 = (second_min[0], second_min[1], z2)

    if z1 is None or z2 is None:
        return {
            "available": False,
            "reason": f"MVRV Z-Score's own dated history is too sparse to match against these two price "
                      f"minima ({len(mvrv_dates)}d of dated Z-Score history available; need a point within "
                      f"{MVRV_DIVERGENCE_DATE_TOLERANCE_DAYS}d of both {first_min[0]} and {second_min[0]})",
            "point1": point1, "point2": point2,
        }

    divergence = second_min[1] < first_min[1] and z2 > z1
    return {"available": True, "divergence": divergence, "point1": point1, "point2": point2}


def build_divergence_card_html(result):
    """Pattern Signals card HTML for {{DIVERGENCE_CARD_HTML}}, rendered
    inline at the bottom of §1 (Cycle Bottom) below the last table row --
    status, the two comparison points (date/price/Z-score), one-line
    explainer. Never touches WEIGHT_MAP or either pie chart -- context
    only, per spec."""
    explainer = ("Price making a lower low while MVRV Z-Score makes a higher low is a classic bullish-"
                 "divergence setup — the price washout not matched by equally deep on-chain capitulation. "
                 "It is not a verified bottom signal: around the 2022 lows, Z recomputed from Coin Metrics "
                 "data was about -0.25 at the June 2022 price low and -0.36 at the Nov 2022 low, a lower "
                 "Z low rather than a higher one.")

    def _point_html(label, point):
        if point is None:
            return f'<div class="divergence-point"><strong>{label}:</strong> —</div>'
        d, p, z = point
        z_str = f"{z:.2f}" if z is not None else "N/A (no matching Z-Score history)"
        return (f'<div class="divergence-point"><strong>{label}:</strong> {d.isoformat()} '
                f'— price ${p:,.0f}, MVRV Z-Score {z_str}</div>')

    if not result["available"]:
        status_html = '<span class="status-pill st-mid">N/A</span>'
        body = f'<div class="divergence-reason">{result["reason"]}</div>'
    elif result["divergence"]:
        status_html = '<span class="status-pill st-buy">DIVERGENCE DETECTED</span>'
        body = ""
    else:
        status_html = '<span class="status-pill st-mid">No divergence</span>'
        body = ""

    points_html = _point_html("Point 1 (earlier low)", result["point1"]) + \
                  _point_html("Point 2 (more recent low)", result["point2"])

    return (
        f'<div class="pattern-card">'
        f'<div class="pattern-card-status">{status_html}</div>'
        f'{body}{points_html}'
        f'<div class="pattern-card-explainer">{explainer}</div>'
        f'</div>'
    )


# ---------------------------------------------------------------------------
# TABLE 2 (Momentum Shift) — pattern-detection machinery for RSI Divergence
# and MACD Histogram Slope. Both are threshold-free "detected / not
# detected" pattern matches (a shape check, not a level comparison), the
# same category of problem the MVRV-Z/price divergence card above already
# solved once -- modeled directly on that same detect_*() /
# _find_local_price_minima() shape rather than reinventing it.
# ---------------------------------------------------------------------------
RSI_DIVERGENCE_LOOKBACK_DAYS = 180
RSI_DIVERGENCE_SWING_WINDOW = 14
RSI_DIVERGENCE_DATE_TOLERANCE_DAYS = 3


def _find_local_price_maxima(dated_price_history, lookback_days, swing_window):
    """Mirror image of _find_local_price_minima() above -- same trailing-
    window/swing-window pivot detection and same adjacent-peak collapse
    logic, just keeping the higher of two nearby maxima instead of the
    lower of two nearby minima. A price swing HIGH is what a bearish RSI
    divergence needs to compare against (RSI Divergence looks for price
    making a HIGHER high while RSI makes a LOWER high), the opposite
    pairing from the bottom-table card's swing LOWS."""
    if not dated_price_history:
        return []
    series = sorted(dated_price_history, key=lambda t: t[0])
    cutoff = series[-1][0] - timedelta(days=lookback_days)
    window = [(d, p) for d, p in series if d >= cutoff]
    raw_maxima = []
    for i in range(swing_window, len(window) - swing_window):
        d, p = window[i]
        sub_prices = [pp for _, pp in window[i - swing_window: i + swing_window + 1]]
        if p == max(sub_prices):
            raw_maxima.append((d, p))
    maxima = []
    for d, p in raw_maxima:
        if maxima and (d - maxima[-1][0]).days <= swing_window:
            if p > maxima[-1][1]:
                maxima[-1] = (d, p)
        else:
            maxima.append((d, p))
    return maxima


def detect_rsi_divergence(cache, dated_price_history,
                           lookback_days=RSI_DIVERGENCE_LOOKBACK_DAYS,
                           swing_window=RSI_DIVERGENCE_SWING_WINDOW):
    """Bearish RSI divergence: price makes a higher high while weekly RSI
    makes a lower high -- momentum deceleration while price is STILL
    RISING, exactly Table 2's job. Returns a dict shaped like
    detect_mvrv_price_divergence() above -- always "available" (bool);
    when True, also "detected" (bool) and "point1"/"point2" (each (date,
    price, rsi)); when False, "reason" (str) plus whatever points WERE
    identifiable, so the row can show real accumulation progress instead
    of a bare N/A."""
    maxima = _find_local_price_maxima(dated_price_history, lookback_days, swing_window)
    if len(maxima) < 2:
        return {
            "available": False,
            "reason": f"only {len(maxima)} local price maxima identified in the trailing "
                      f"{lookback_days}d (need 2) — {'not enough price history yet' if not dated_price_history else 'market has not made a clear swing high pattern yet'}",
            "point1": None, "point2": None,
        }
    first_max, second_max = maxima[-2], maxima[-1]

    rsi_hist = cache.get("RSI__history", {})
    rsi_dates, rsi_values = rsi_hist.get("dates", []), rsi_hist.get("values", [])
    r1 = _nearest_dated_history_value(rsi_dates, rsi_values, first_max[0], RSI_DIVERGENCE_DATE_TOLERANCE_DAYS)
    r2 = _nearest_dated_history_value(rsi_dates, rsi_values, second_max[0], RSI_DIVERGENCE_DATE_TOLERANCE_DAYS)
    point1 = (first_max[0], first_max[1], r1)
    point2 = (second_max[0], second_max[1], r2)

    if r1 is None or r2 is None:
        return {
            "available": False,
            "reason": f"Weekly RSI's own dated history is too sparse to match against these two price "
                      f"maxima ({len(rsi_dates)}d of dated RSI history available; need a point within "
                      f"{RSI_DIVERGENCE_DATE_TOLERANCE_DAYS}d of both {first_max[0]} and {second_max[0]})",
            "point1": point1, "point2": point2,
        }

    detected = second_max[1] > first_max[1] and r2 < r1
    return {"available": True, "detected": detected, "point1": point1, "point2": point2}


def detect_macd_histogram_fade(price_history, bars=MACD_FADE_BARS):
    """"Two-Bar Fade": weekly MACD histogram still positive across the full
    trailing `bars` window, but strictly decreasing bar-over-bar within it
    -- a fading bullish push, not yet a bearish cross. Returns a dict
    shaped like detect_rsi_divergence() above ("available"/"detected"/
    "reason"/"series") for the same honest-accumulation-progress reason.
    Reuses compute_weekly_macd_histogram_series() -- same price_history
    Table 1's own MACD already computed from, zero new fetch."""
    series = compute_weekly_macd_histogram_series(price_history, lookback=bars)
    if series is None or len(series) < bars:
        got = 0 if series is None else len(series)
        return {
            "available": False,
            "reason": f"only {got} weekly MACD histogram points available (need {bars} weekly closes "
                      f"of MACD/signal-line history)",
            "series": series,
        }
    if not all(h > 0 for h in series):
        return {"available": True, "detected": False, "series": series}
    fading = all(series[i] < series[i - 1] for i in range(1, len(series)))
    return {"available": True, "detected": fading, "series": series}


# Ordinal ranking of build_verdict()'s five fixed VERDICT_HEADLINE strings,
# used ONLY to compare tiers the verdict already decided -- not a new
# pct threshold, just naming the ordering those five fixed categories
# already imply.
_INDICATOR_TIER_RANK = {
    "Insufficient data this run": 0,
    "Minimal confluence": 1,
    "Partial confluence — early accumulation zone": 2,
    "Strong confluence forming": 3,
    "Near-maximal confluence": 4,
}


def build_discussion_extended_html(verdict, tranche_data, divergence_result):
    """§5 Discussion synthesis -- layers the tranche picture and the
    divergence picture on top of the indicator picture already summarized
    by `verdict` (build_verdict()'s return value), then one hedged
    synthesis paragraph combining all three. Deliberately reuses
    `tranche_data` exactly as produced by _compute_tranche_data() (the
    same object build_tranche_status() and build_tranche_checklist_html()
    consume) and `divergence_result` exactly as produced by
    detect_mvrv_price_divergence() (the same object
    build_divergence_card_html() consumes) -- both passed in by the
    caller rather than recomputed here, so this can never drift out of
    sync with the §1 table, the §2 panel/checklist, or the divergence
    card. Introduces no new thresholds: the indicator tier below is just
    an ordinal ranking of build_verdict()'s own five fixed headline
    strings, and the tranche verdict comes straight from the shared
    _tranche_verdict() helper."""
    # --- Step 2: tranche picture ---
    tranche_verdicts = []  # (short_name, verdict_text) per tranche, in order
    for tranche in tranche_data:
        component_days = [days for _, days in tranche["components"]]
        verdict_text, _css = _tranche_verdict(component_days)
        prefix = tranche["name"].split("(")[0].strip()          # "Tranche 1"
        suffix = tranche["name"].split("—")[-1].strip()          # "Early Movers"
        tranche_verdicts.append((f"{prefix} ({suffix})", verdict_text))

    tranche_summary = " · ".join(f"<strong>{name}</strong>: {v}" for name, v in tranche_verdicts)
    early_confirmed = "CONFIRMED" in tranche_verdicts[0][1]
    core_confirmed = "CONFIRMED" in tranche_verdicts[1][1]
    allclear_confirmed = "CONFIRMED" in tranche_verdicts[2][1]
    tranche_lean = core_confirmed or allclear_confirmed

    tranche_para = (
        f'<strong>2. Tranche picture:</strong> {tranche_summary}. Early movers confirming first is the '
        f'expected, normal firing order on its own — historically not a strong signal by itself. Core '
        f'confirmers (MVRV Z-Score, Puell Multiple) confirming is the later, historically stronger signal '
        f'worth paying more attention to.'
    )

    # --- Step 3: divergence picture ---
    divergence_available = bool(divergence_result.get("available"))
    divergence_detected = divergence_available and bool(divergence_result.get("divergence"))
    if not divergence_available:
        divergence_para = (
            '<strong>3. Divergence picture:</strong> Not enough data yet to confirm this pattern.'
        )
    elif divergence_detected:
        divergence_para = (
            '<strong>3. Divergence picture:</strong> A bullish MVRV-Z / price divergence has been detected — '
            'price made a lower low while MVRV Z-Score made a higher low, a classic bullish-divergence '
            'setup (not verified against the 2022 lows).'
        )
    else:
        divergence_para = (
            '<strong>3. Divergence picture:</strong> No divergence currently detected between price and '
            'MVRV Z-Score.'
        )

    # --- Step 4: synthesis -- explicitly hedged, never a declarative
    # "we are at the bottom" claim, never a date or price target. An
    # honest "the picture is mixed" is a valid and preferred output when
    # the three layers don't agree. ---
    headline = verdict.get("VERDICT_HEADLINE", "Insufficient data this run")
    indicator_tier = _INDICATOR_TIER_RANK.get(headline, 0)
    indicator_lean = indicator_tier >= 3  # "Strong confluence forming" or "Near-maximal confluence"

    if indicator_tier == 0:
        synthesis = (
            "There isn't enough usable data this run to synthesize a picture — too few indicators returned "
            "readings to say anything meaningful about where this sits."
        )
    else:
        layers = [
            ("indicator confluence", indicator_lean),
            ("tranche confirmation", tranche_lean),
            ("the MVRV-Z/price divergence pattern", divergence_detected),
        ]
        aligned = [label for label, ok in layers if ok]
        not_aligned = [label for label, ok in layers if not ok]

        def _join_and(items):
            if len(items) == 1:
                return items[0]
            if len(items) == 2:
                return f"{items[0]} and {items[1]}"
            return ", ".join(items[:-1]) + f", and {items[-1]}"

        if len(aligned) == 3:
            synthesis = (
                f"All three layers here — {_join_and(aligned)} — are currently aligned. Taken together, this "
                "pattern is most consistent with being at or very near a cycle low, though that's a read on "
                "the pattern, not a prediction of what happens next or when."
            )
        elif len(aligned) == 0:
            synthesis = (
                f"None of the three layers here — {_join_and([label for label, _ in layers])} — currently "
                "support a bottom read. Taken together, this looks more consistent with continued "
                "consolidation or decline than an emerging low."
            )
        else:
            aligned_verb = "leans" if len(aligned) == 1 else "lean"
            not_aligned_verb = "does" if len(not_aligned) == 1 else "do"
            synthesis = (
                f"{_join_and(aligned)} currently {aligned_verb} toward a bottom, while {_join_and(not_aligned)} "
                f"{not_aligned_verb} not. Taken together, the picture is mixed right now — this isn't a clean "
                "read in either direction, and forcing one wouldn't be honest."
            )

        if not divergence_available:
            synthesis += (
                " (Not enough data yet to confirm this pattern — so this leans more heavily on the "
                "indicator and tranche layers above.)"
            )

    synthesis_para = f'<strong>4. Synthesis:</strong> {synthesis}'

    return f'{tranche_para}\n      <br><br>\n      {divergence_para}\n      <br><br>\n      {synthesis_para}'


def build_verdict_top(values):
    """Table 3's own verdict -- same mechanical weighted-tally structure as
    build_verdict() above (same st-strong-buy/st-buy/st-near/st-no
    classification, same "excluded this run" bucket for st-mid/missing),
    reading WEIGHT_MAP_TOP and "_TOP_STATUS_CLASS" instead. Copy is
    reframed for top/euphoria confluence rather than bottom/accumulation
    language -- these are different claims about different market phases,
    not a reworded mirror. With WEIGHT_MAP_TOP still empty (Phase 2),
    total_weight is always 0 here, so this always returns the
    "Insufficient data" case honestly -- exactly as it should until Phase 3
    adds real weights."""
    scored, excluded_names, top_names = [], [], []
    for token, weight in WEIGHT_MAP_TOP.items():
        css = values.get(f"{token}_TOP_STATUS_CLASS")
        name = DISPLAY_NAMES.get(token, token)
        if css in ("st-strong-buy", "st-buy"):
            scored.append((token, weight, True))
            top_names.append(name)
        elif css == "st-near":
            scored.append((token, weight, True))
            top_names.append(f"{name} (approaching)")
        elif css == "st-no":
            scored.append((token, weight, False))
        else:
            excluded_names.append(name)

    total_weight = sum(w for _, w, _ in scored)
    top_weight = sum(w for _, w, top in scored if top)
    pct = round((top_weight / total_weight) * 100, 1) if total_weight else None
    top_count = sum(1 for _, _, top in scored if top)
    total_count = len(scored)

    if pct is None:
        headline = "Insufficient data this run"
        body = ("Not enough Table 3 indicators currently carry real weight to synthesize a top-side verdict "
                "yet — Phase 3 hasn't assigned weights. Individual indicator statuses above are still real and "
                "live; this synthesis line just doesn't exist until weights do.")
    elif pct < 25:
        headline = "Minimal top confluence"
        body = ("Few of the weighted indicators are in overheated/top-favorable territory right now. "
                "Historically, a reading this low has not coincided with a cycle top.")
    elif pct < 50:
        headline = "Partial top confluence — early euphoria signs"
        body = ("A meaningful minority of indicators are flashing overheated. In prior cycles, this stage has "
                "preceded the actual top by weeks to months, not confirmed it.")
    elif pct < 75:
        headline = "Strong top confluence forming"
        body = ("A majority of tracked top-side indicators are now aligned toward euphoria/overheated "
                "territory. Historically a zone worth taking seriously, though not by itself a confirmed top.")
    else:
        headline = "Near-maximal top confluence"
        body = ("Almost every tracked top-side indicator is aligned toward euphoria — the configuration that "
                "has historically clustered around, or shortly preceded, past cycle tops.")

    return {
        "VERDICT_PCT_TOP": pct if pct is not None else "—",
        "VERDICT_COUNT_TOP": f"{top_count}/{total_count}",
        "VERDICT_HEADLINE_TOP": headline,
        "VERDICT_BODY_TOP": body,
        "VERDICT_TOP_LIST_TOP": ", ".join(top_names) if top_names else "none this run",
        "VERDICT_EXCLUDED_COUNT_TOP": len(excluded_names),
        "VERDICT_EXCLUDED_LIST_TOP": ", ".join(excluded_names) if excluded_names else "none",
    }


# ---------------------------------------------------------------------------
# TABLE 2 — Momentum Shift Rank & Weight. A third, genuinely separate weight
# pool from both WEIGHT_MAP and WEIGHT_MAP_TOP -- structurally identical
# build/pie/summary/verdict machinery to Table 3's own (same shape,
# deliberately not reused directly: each table needs to independently read
# its own weight pool and its own "_MOM"-suffixed values keys, exactly the
# reason Table 3's functions weren't reused for Table 1 either). No Power
# Law veto row (no published analog) and no consecutive-buy-days annotation
# (a top-7-by-weight feature; Table 2 only ever has 3 tracked indicators).
# ---------------------------------------------------------------------------

# Same reuse-the-css-class, relabel-the-text convention as Table 3's own
# _TOP_STATUS_TEXT -- status_pill()'s tier logic is direction-agnostic, only
# the label wording changes per table. Only MVRV_MOMENTUM ever produces
# st-strong-buy/st-near (it's the only Table 2 token routed through
# status_pill() itself); RSI_DIVERGENCE/MACD_SLOPE set st-buy/st-no directly
# from their own detected/not-detected pattern match, so they only ever
# land on the st-buy row of this mapping.
_MOM_STATUS_TEXT = {
    "st-strong-buy": "STRONG MOMENTUM SHIFT",
    "st-buy": "MOMENTUM SHIFT DETECTED",
    "st-near": "APPROACHING SHIFT",
}


def build_full_weighted_breakdown_momentum(values, cache):
    """Table 2's own master table -- structurally identical to
    build_full_weighted_breakdown_top() (same per-row assembly, same kind
    of Python dicts, same real-st-mid-label-passes-through-verbatim
    exception for a token's own "BUILDING HISTORY"/insufficient-data text),
    with its own rank order (get_master_rank_order_momentum()) and weight
    pool (WEIGHT_MAP_MOMENTUM)."""
    rows = []
    for i, token in enumerate(get_master_rank_order_momentum(), start=1):
        name = DISPLAY_NAMES.get(token, token)
        target = values.get(f"{token}_MOM_TARGET", "—")
        formatter = READING_FORMATTERS.get(token)
        if formatter:
            reading_val = formatter(values)
        else:
            reading_val = values.get(token)
            reading_val = "—" if reading_val is None else reading_val
        reading_val = f"{reading_val}{asof_caption_html(values, token)}"

        caveat = NAME_CAVEAT.get(token, "")
        caveat_html = f' <span class="caveat">{caveat}</span>' if caveat else ""
        tooltip_text = TOOLTIP_TEXT.get(token, "")
        tooltip_html = (
            f' <span class="tip-wrap"><span class="tip-icon" tabindex="0">i</span>'
            f'<span class="tip-content">{tooltip_text}</span></span>'
        ) if tooltip_text else ""
        is_weighted = token in WEIGHT_MAP_MOMENTUM
        anchor_html = ' <span class="anchor-icon">⚓</span>' if is_weighted else ""
        name_cell = f"{name}{caveat_html}{tooltip_html}{anchor_html}"

        src_url, src_label = SOURCE_URL.get(token, (None, "—"))
        source_html = f'<a href="{src_url}" target="_blank">{src_label}</a>' if src_url else src_label

        show_real_status = is_weighted or token in DISPLAYABLE_BUT_UNWEIGHTED_MOMENTUM
        if show_real_status:
            css = values.get(f"{token}_MOM_STATUS_CLASS")
            label = values.get(f"{token}_MOM_STATUS_LABEL", "CHECK")
            if css in _MOM_STATUS_TEXT:
                status_text, status_css = _MOM_STATUS_TEXT[css], css
            elif css == "st-no":
                status_text, status_css = label, "st-no"
            elif css == "st-mid" and label and label != "CHECK":
                # Real, non-generic st-mid state (e.g. "BUILDING HISTORY",
                # or a pattern detector's own "insufficient swing data"
                # text) reaches the page as-is, same discipline as the
                # NVT_GC/PI_CYCLE_TOP exception on Tables 1/3.
                status_text, status_css = label, "st-mid"
            else:
                status_text, status_css = "NO READING TODAY", "st-mid"
        elif token in EXCLUSION_REASONS_MOMENTUM:
            status_text, status_css = "NOT YET SCORED", "st-mid"
        else:
            status_text, status_css = "NOT SCORED", "st-mid"

        if is_weighted:
            weight = WEIGHT_MAP_MOMENTUM[token]
            pct_of_total = round((weight / sum(WEIGHT_MAP_MOMENTUM.values())) * 100, 1)
            weight_display = f"{pct_of_total}%"
            rows.append(
                f'<tr><td class="rank-num">{i}</td><td class="ind-name">{name_cell}</td>'
                f'<td class="reading">{reading_val}</td>'
                f'<td class="reading">{weight_display}</td>'
                f'<td class="target">{target}</td>'
                f'<td><span class="status-pill {status_css}">{status_text}</span></td>'
                f'<td class="ind-source">{source_html}</td></tr>'
            )
        else:
            reason = EXCLUSION_REASONS_MOMENTUM.get(token, "Not currently scored")
            rows.append(
                f'<tr class="rank-na"><td class="rank-num">{i}</td>'
                f'<td class="ind-name">{name_cell}<div class="na-reason">{reason}</div></td>'
                f'<td class="reading">{reading_val}</td>'
                f'<td class="reading">N/A</td>'
                f'<td class="target">{target}</td>'
                f'<td><span class="status-pill {status_css}">{status_text}</span></td>'
                f'<td class="ind-source">{source_html}</td></tr>'
            )
    return "\n".join(rows)


def build_weight_pie_svg_momentum(values):
    """Table 2's own pie chart -- same slice-boundary math as
    build_weight_pie_svg()/build_weight_pie_svg_top() above, reading
    WEIGHT_MAP_MOMENTUM and the "_MOM_STATUS_CLASS"-suffixed values
    instead. Handles the zero-weight case defensively like Table 3's own
    (not currently reachable -- RSI_DIVERGENCE+MACD_SLOPE are always
    statically weighted -- but free, and matches the established pattern)."""
    slices = [(DISPLAY_NAMES.get(t, t), w, values.get(f"{t}_MOM_STATUS_CLASS", "st-mid"))
              for t, w in WEIGHT_MAP_MOMENTUM.items()]
    total = sum(w for _, w, _ in slices)
    if not total:
        return ('<svg viewBox="0 0 300 300" width="260" height="260">'
                '<circle cx="150" cy="150" r="120" fill="#3a4150"/>'
                '<text x="150" y="150" text-anchor="middle" dominant-baseline="middle" '
                'fill="white" font-size="16">No weighted indicators yet</text></svg>')
    cx, cy, r = 150, 150, 120
    fired_count = sum(1 for _, _, css in slices if css in ("st-strong-buy", "st-buy", "st-near"))

    paths = []
    cum_weight = 0.0
    angle = 0.0
    for label, weight, css in slices:
        cum_weight += weight
        start = angle
        end = (cum_weight / total) * 360
        angle = end
        large_arc = 1 if (end - start) > 180 else 0
        sx = cx + r * math.sin(math.radians(start)); sy = cy - r * math.cos(math.radians(start))
        ex = cx + r * math.sin(math.radians(end)); ey = cy - r * math.cos(math.radians(end))
        color = PIE_COLOR_MAP.get(css, PIE_GREY)
        frac = weight / total
        paths.append(
            f'<path d="M{cx},{cy} L{sx:.2f},{sy:.2f} A{r},{r} 0 {large_arc},1 {ex:.2f},{ey:.2f} Z" '
            f'fill="{color}"><title>{label}: {round(frac * 100, 1)}%</title></path>'
        )
    center_text = (
        f'<text x="{cx}" y="{cy}" text-anchor="middle" dominant-baseline="middle" '
        f'fill="white" font-size="20">{fired_count}/{len(slices)} fired</text>'
    )
    return f'<svg viewBox="0 0 300 300" width="260" height="260">{"".join(paths)}{center_text}</svg>'


def _count_bucket_momentum(values, tokens):
    """Table 2 equivalent of _count_bucket()/_count_bucket_top() -- reads
    WEIGHT_MAP_MOMENTUM and "_MOM_STATUS_CLASS" instead."""
    scored = [t for t in tokens if t in WEIGHT_MAP_MOMENTUM]
    buy = [t for t in scored if values.get(f"{t}_MOM_STATUS_CLASS") in ("st-strong-buy", "st-buy", "st-near")]
    n_scored = len(scored)
    n_buy = len(buy)
    pct = round((n_buy / n_scored) * 100, 1) if n_scored else 0.0
    return n_buy, n_scored, pct


def build_signal_summary_html_momentum(values):
    """Table 2's own summary box -- same proportionate shape as Table 3's
    (build_signal_summary_html_top()): one fraction (all weighted
    indicators) plus the main weighted percentage, via the shared
    _render_summary_box() helper. Table 2 has only 3 tracked indicators
    total, even less basis for a Core/Self-computed-style split than
    Table 3's ~10 had."""
    all_buy, all_total, all_pct = _count_bucket_momentum(values, tuple(WEIGHT_MAP_MOMENTUM.keys()))
    weighted_pct = values.get("VERDICT_PCT_MOM")
    weighted_pct_display = f"{weighted_pct}%" if weighted_pct is not None else "—"

    cells = [(f"{all_buy}/{all_total}", "All weighted indicators signaling a momentum shift", all_pct)]
    return _render_summary_box(cells, weighted_pct_display, "⚡ Actual weighted percentage ⚡")


def build_verdict_momentum(values):
    """Table 2's own verdict -- same mechanical weighted-tally structure as
    build_verdict()/build_verdict_top() above, reading WEIGHT_MAP_MOMENTUM
    and "_MOM_STATUS_CLASS" instead. Copy is reframed for momentum
    deceleration during a still-bullish leg -- deliberately NOT "top" or
    "bottom" language, since firing here is a leading warning that
    momentum is fading, not a claim that either phase has actually
    turned."""
    scored, excluded_names, shift_names = [], [], []
    for token, weight in WEIGHT_MAP_MOMENTUM.items():
        css = values.get(f"{token}_MOM_STATUS_CLASS")
        name = DISPLAY_NAMES.get(token, token)
        if css in ("st-strong-buy", "st-buy"):
            scored.append((token, weight, True))
            shift_names.append(name)
        elif css == "st-near":
            scored.append((token, weight, True))
            shift_names.append(f"{name} (approaching)")
        elif css == "st-no":
            scored.append((token, weight, False))
        else:
            excluded_names.append(name)

    total_weight = sum(w for _, w, _ in scored)
    shift_weight = sum(w for _, w, shift in scored if shift)
    pct = round((shift_weight / total_weight) * 100, 1) if total_weight else None
    shift_count = sum(1 for _, _, shift in scored if shift)
    total_count = len(scored)

    if pct is None:
        headline = "Insufficient data this run"
        body = ("Not enough Table 2 indicators returned a usable reading to synthesize a momentum-shift "
                "verdict this run — check the Action log for what failed.")
    elif pct < 25:
        headline = "Minimal momentum-shift confluence"
        body = ("Few of the weighted indicators are currently flashing deceleration. The underlying trend's "
                "momentum looks intact for now — this is a leading/early-warning board, so a low reading here "
                "is the expected default state, not a gap in coverage.")
    elif pct < 50:
        headline = "Partial momentum-shift confluence — early deceleration signs"
        body = ("A meaningful minority of indicators are showing the underlying trend losing steam even while "
                "price itself may still be rising. Historically this kind of early divergence has shown up "
                "weeks to months before either a confirmed top (Table 3) or a real trend break — a heads-up, "
                "not a call.")
    elif pct < 75:
        headline = "Strong momentum-shift confluence forming"
        body = ("A majority of tracked momentum indicators are aligned toward deceleration. Worth real "
                "attention, but this board has no veto power and no published track record of its own yet — "
                "it's a leading signal about the CURRENT leg's momentum, not a top or bottom call.")
    else:
        headline = "Near-maximal momentum-shift confluence"
        body = ("Nearly every tracked momentum indicator is aligned toward deceleration — the strongest "
                "reading this board produces. Still not a top or bottom call by itself: it says the current "
                "bullish push is fading, not that a reversal has been confirmed.")

    return {
        "VERDICT_PCT_MOM": pct if pct is not None else "—",
        "VERDICT_COUNT_MOM": f"{shift_count}/{total_count}",
        "VERDICT_HEADLINE_MOM": headline,
        "VERDICT_BODY_MOM": body,
        "VERDICT_SHIFT_LIST_MOM": ", ".join(shift_names) if shift_names else "none this run",
        "VERDICT_EXCLUDED_COUNT_MOM": len(excluded_names),
        "VERDICT_EXCLUDED_LIST_MOM": ", ".join(excluded_names) if excluded_names else "none",
    }


# ---------------------------------------------------------------------------
# Relative Strength / Rotation Context — DISPLAY ONLY.
# Never scored, never fed into WEIGHT_MAP or any weighted verdict.
# CoinGecko free endpoints:
#   /api/v3/global -> BTC dominance + total market cap (TOTAL2 derived)
#   /api/v3/coins/ethereum/market_chart?vs_currency=btc&days=180
# BTC.D and TOTAL2 have no free historical series on these endpoints, so
# those sparklines accumulate one point per daily run in last_known_good.json.
# A failed fetch falls back to the last cached reading and never raises.
# ---------------------------------------------------------------------------
ROTATION_HISTORY_MAX = 180
ROTATION_CACHE_CURRENT = {
    "BTC_DOMINANCE": "BTC_DOMINANCE",
    "ETH_BTC": "ETH_BTC",
    "TOTAL2": "TOTAL2",
    "TOTAL_MCAP": "TOTAL_MCAP",
}


def _rotation_history_append(cache, key, day, value, max_len=ROTATION_HISTORY_MAX):
    """Append one dated point to cache[key] = {dates, values}. Same-day
    reruns replace that day's point. Oldest points drop past max_len."""
    if value is None:
        return
    day_s = day.isoformat() if hasattr(day, "isoformat") else str(day)
    hist = cache.setdefault(key, {"dates": [], "values": []})
    dates, values = hist.setdefault("dates", []), hist.setdefault("values", [])
    if dates and dates[-1] == day_s:
        values[-1] = value
    else:
        dates.append(day_s)
        values.append(value)
    if len(dates) > max_len:
        hist["dates"] = dates[-max_len:]
        hist["values"] = values[-max_len:]


def _rotation_history_points(cache, key):
    hist = cache.get(key) or {}
    dates, values = hist.get("dates") or [], hist.get("values") or []
    points = []
    for d, v in zip(dates, values):
        try:
            points.append((d, float(v)))
        except (TypeError, ValueError):
            continue
    return points


def fetch_coingecko_global():
    """Current BTC dominance and total crypto market cap. Returns None on failure."""
    try:
        payload = _get_json("https://api.coingecko.com/api/v3/global")
        data = payload.get("data") or {}
        btc_d = (data.get("market_cap_percentage") or {}).get("btc")
        total = (data.get("total_market_cap") or {}).get("usd")
        if btc_d is None or total is None:
            print("  ! coingecko global missing btc dominance or total market cap")
            return None
        btc_d = float(btc_d)
        total = float(total)
        return {
            "btc_dominance": btc_d,
            "total_mcap": total,
            "total2": total * (1.0 - btc_d / 100.0),
        }
    except Exception as e:
        print(f"  ! coingecko global failed: {e}")
        return None


def fetch_eth_btc_history(days=180):
    """Daily ETH/BTC closes. Returns [] on failure."""
    url = (
        "https://api.coingecko.com/api/v3/coins/ethereum/market_chart"
        f"?vs_currency=btc&days={days}&interval=daily"
    )
    try:
        data = _get_json(url)
        prices = data.get("prices") or []
        rows = []
        for ts, px in prices:
            if px:
                rows.append((datetime.fromtimestamp(ts / 1000, tz=timezone.utc).date(), float(px)))
        return rows
    except Exception as e:
        print(f"  ! coingecko ETH/BTC history failed: {e}")
        return []


def _sparkline_svg(points, color, width=320, height=72):
    """Tiny display-only sparkline. Needs at least two points."""
    vals = [v for _d, v in points if v is not None]
    if len(vals) < 2:
        return '<div class="rotation-spark-empty">Sparkline fills in as daily history accumulates.</div>'
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    left, right, top, bottom = 4, 4, 6, 6
    plot_w, plot_h = width - left - right, height - top - bottom
    coords = []
    n = len(vals)
    for i, v in enumerate(vals):
        x = left + (i / (n - 1)) * plot_w
        y = top + (1 - (v - lo) / span) * plot_h
        coords.append(f"{x:.1f},{y:.1f}")
    last_x, last_y = coords[-1].split(",")
    return (
        f'<svg class="rotation-spark" viewBox="0 0 {width} {height}" width="100%" height="{height}" '
        f'role="img" aria-label="Trend sparkline">'
        f'<polyline fill="none" stroke="{color}" stroke-width="2" stroke-linejoin="round" '
        f'stroke-linecap="round" points="{" ".join(coords)}"/>'
        f'<circle cx="{last_x}" cy="{last_y}" r="3" fill="{color}"/>'
        f"</svg>"
    )


def _rotation_trend_phrase(points, lookback=30):
    if len(points) < 2:
        return "not enough history yet for a trend"
    latest = points[-1][1]
    earlier = points[0][1]
    if len(points) > lookback:
        earlier = points[-lookback][1]
        window = f"last {lookback} stored days"
    else:
        window = f"across {len(points)} stored days"
    if earlier == 0:
        return f"latest reading available {window}"
    change = (latest - earlier) / abs(earlier) * 100
    if abs(change) < 1.0:
        direction = "little changed"
    elif change > 0:
        direction = "higher"
    else:
        direction = "lower"
    return f"{direction} {window} ({change:+.1f}%)"


def _fmt_usd_compact(value):
    if value is None:
        return "—"
    abs_v = abs(value)
    if abs_v >= 1e12:
        return f"${value / 1e12:.2f}T"
    if abs_v >= 1e9:
        return f"${value / 1e9:.1f}B"
    if abs_v >= 1e6:
        return f"${value / 1e6:.1f}M"
    return f"${value:,.0f}"


def _rotation_reading(cache, key, live_value, formatter):
    """Prefer the live value; otherwise a still-fresh cached reading."""
    if live_value is not None:
        cache_store(cache, key, live_value, data_date=run_date_utc().isoformat())
        return live_value, "live", run_date_utc().isoformat()
    cached, cached_date = cache_lookup(cache, key)
    if cached is not None:
        return cached, "stale", cached_date
    return None, "missing", None


def build_rotation_context_html(cache):
    """Fetch rotation context, persist history, and render the display-only
    panels. Never raises: a CoinGecko miss becomes a cached or unavailable
    card, and the rest of the dashboard still builds."""
    today = run_date_utc()
    time.sleep(1.2)  # stay polite after the earlier CoinGecko price-history call
    global_row = fetch_coingecko_global()
    time.sleep(1.2)
    eth_hist = fetch_eth_btc_history(days=180)

    live_btc_d = global_row["btc_dominance"] if global_row else None
    live_total2 = global_row["total2"] if global_row else None
    live_total = global_row["total_mcap"] if global_row else None
    live_eth = eth_hist[-1][1] if eth_hist else None

    btc_d, btc_state, btc_date = _rotation_reading(cache, "BTC_DOMINANCE", live_btc_d, None)
    total2, total2_state, total2_date = _rotation_reading(cache, "TOTAL2", live_total2, None)
    total_mcap, _total_state, _total_date = _rotation_reading(cache, "TOTAL_MCAP", live_total, None)
    eth_btc, eth_state, eth_date = _rotation_reading(cache, "ETH_BTC", live_eth, None)

    if live_btc_d is not None:
        _rotation_history_append(cache, "BTC_DOMINANCE__history", today, round(live_btc_d, 4))
    if live_total2 is not None:
        _rotation_history_append(cache, "TOTAL2__history", today, round(live_total2, 2))
    if eth_hist:
        cache["ETH_BTC__history"] = {
            "dates": [d.isoformat() for d, _v in eth_hist][-ROTATION_HISTORY_MAX:],
            "values": [round(v, 8) for _d, v in eth_hist][-ROTATION_HISTORY_MAX:],
        }
    elif live_eth is not None:
        _rotation_history_append(cache, "ETH_BTC__history", today, live_eth)

    btc_points = _rotation_history_points(cache, "BTC_DOMINANCE__history")
    total2_points = _rotation_history_points(cache, "TOTAL2__history")
    eth_points = _rotation_history_points(cache, "ETH_BTC__history")

    def state_caption(state, date_s):
        if state == "live":
            return f"as of {date_s} · CoinGecko"
        if state == "stale":
            return f"STALE · cached {date_s}"
        return "unavailable this run"

    def card(title, value_html, state, date_s, points, color, note):
        return f'''<article class="rotation-card">
          <div class="rotation-kicker">{title}</div>
          <div class="rotation-value">{value_html}</div>
          <div class="rotation-meta">{state_caption(state, date_s)} · {_rotation_trend_phrase(points)}</div>
          {_sparkline_svg(points, color)}
          <p class="rotation-note">{note}</p>
        </article>'''

    btc_value = f"{btc_d:.2f}%" if isinstance(btc_d, (int, float)) else "—"
    eth_value = f"{eth_btc:.5f}" if isinstance(eth_btc, (int, float)) else "—"
    total2_value = _fmt_usd_compact(total2) if isinstance(total2, (int, float)) else "—"

    cards = [
        card(
            "Bitcoin dominance (BTC.D)",
            btc_value, btc_state, btc_date, btc_points, "#8fb4d6",
            "Share of total crypto market cap. CoinGecko’s free global endpoint gives the current reading only, so this sparkline grows by one point per daily run.",
        ),
        card(
            "ETH/BTC relative strength",
            eth_value, eth_state, eth_date, eth_points, "#7dcea0",
            "Ether priced in bitcoin. History comes from CoinGecko’s free ETH market chart versus BTC, last 180 days when the fetch succeeds.",
        ),
        card(
            "TOTAL2 · altcoin market cap ex-BTC",
            total2_value, total2_state, total2_date, total2_points, "#d4b483",
            "Derived as total crypto market cap × (1 − BTC.D). This TOTAL2 figure still includes stablecoins. History accumulates daily from this derivation.",
        ),
    ]

    note = _altseason_context_note(btc_points, eth_points, btc_d, eth_btc)
    total_line = (
        f"Total crypto market cap this reading: {_fmt_usd_compact(total_mcap)}."
        if isinstance(total_mcap, (int, float)) else
        "Total crypto market cap was unavailable this run."
    )
    print(f"  BTC.D={btc_value} ({btc_state}); ETH/BTC={eth_value} ({eth_state}); TOTAL2={total2_value} ({total2_state})")
    return f'''<div class="rotation-wrap">
      <p class="rotation-banner"><strong>Display / context only.</strong> These panels are not scored into any weighted verdict and are not buy or sell signals.</p>
      <div class="rotation-grid">{"".join(cards)}</div>
      <div class="rotation-context">
        <div class="rotation-kicker">Altseason context note</div>
        <p>{note}</p>
        <p class="rotation-note">{total_line} Source: CoinGecko free public API. If a fetch fails, the last cached reading is shown when it is still fresh.</p>
      </div>
    </div>'''


def _altseason_context_note(btc_points, eth_points, btc_d, eth_btc):
    """Honest synthesis from BTC.D and ETH/BTC. No fabricated index."""
    if btc_d is None and eth_btc is None:
        return ("Rotation context is unavailable this run. No altseason label is inferred from missing data.")
    bits = []
    if isinstance(btc_d, (int, float)):
        bits.append(f"Bitcoin dominance is {btc_d:.2f}%")
    if isinstance(eth_btc, (int, float)):
        bits.append(f"ETH/BTC is {eth_btc:.5f}")
    lead = "; ".join(bits) + "." if bits else ""

    btc_trend = _rotation_trend_phrase(btc_points)
    eth_trend = _rotation_trend_phrase(eth_points)
    if len(btc_points) < 8 or len(eth_points) < 8:
        return (
            f"{lead} BTC.D history is still short, so this note stays descriptive rather than naming an altseason. "
            f"BTC.D trend: {btc_trend}. ETH/BTC trend: {eth_trend}. This is context, not a signal."
        )

    btc_down = btc_points[-1][1] < btc_points[-min(30, len(btc_points))][1]
    eth_up = eth_points[-1][1] > eth_points[-min(30, len(eth_points))][1]
    if btc_down and eth_up:
        tone = "BTC.D is lower than a month ago while ETH/BTC is higher — a rotation away from bitcoin dominance is visible in these two series."
    elif (not btc_down) and (not eth_up):
        tone = "BTC.D is not lower than a month ago and ETH/BTC is not higher — these two series are not showing a broad alt rotation."
    else:
        tone = "BTC.D and ETH/BTC are moving in mixed directions, so the rotation picture is mixed."
    return f"{lead} {tone} BTC.D trend: {btc_trend}. ETH/BTC trend: {eth_trend}. This is context, not a signal."


def main():
    values = {}
    cache = load_cache()
    print(f"Loaded cache with {len(cache)} previously-known values")

    if not BG_KEY:
        print(f"! BGEOMETRICS_API_KEY not set — those {len(BG_METRICS)} rows will show CHECK.")

    print("Fetching Coin Metrics Community data (primary source for MVRV Z, Puell, Realized Price; keyless)...")
    cm_scoring_inputs(values, cache)

    n_bg = len([t for t in BG_METRICS if t not in CM_HIST_TOKENS or t == "MVRV_Z"])
    print(f"Fetching {n_bg} indicators from BGeometrics (Puell and Realized Price are scored from Coin Metrics instead)...")
    for token, (slug, direction, threshold) in BG_METRICS.items():
        if token in CM_HIST_TOKENS and token != "MVRV_Z":
            print(f"  {token}: scored from Coin Metrics; BGeometrics fetch skipped (its old history array stays frozen)")
            continue
        val, data_date = fetch_bg_latest(slug)
        if token == "MVRV_Z":
            # Background cross-check ONLY: keeps feeding the BG-sourced MVRV_Z__history array, shown as a
            # secondary caption. Never read for scoring, never mixed into the Coin Metrics arrays.
            if val is not None:
                cache_store(cache, token, val, data_date=data_date)
                try:
                    history_append(cache, token, float(val))
                except (TypeError, ValueError):
                    pass
                values["MVRV_Z_BG"], values["MVRV_Z_BG_AS_OF"] = val, data_date
            else:
                cached_val, _cd = cache_lookup(cache, token)
                values["MVRV_Z_BG"], values["MVRV_Z_BG_AS_OF"] = cached_val, cache_data_date(cache, token)
            print(f"  MVRV_Z BGeometrics cross-check ({slug}): {values['MVRV_Z_BG']} (as of {values['MVRV_Z_BG_AS_OF']}); not scored")
            continue
        if val is not None:
            cache_store(cache, token, val, data_date=data_date)
            values[f"{token}_AS_OF"] = data_date
            try:
                history_append(cache, token, float(val))
            except (TypeError, ValueError):
                pass
            values[token] = val
            label, css = status_pill(val, direction, threshold, cache=cache, token=token)
        else:
            cached_val, cached_date = cache_lookup(cache, token)
            if cached_val is not None:
                values[token] = cached_val
                values[f"{token}_AS_OF"] = cache_data_date(cache, token)
                label, css = f"STALE ({cached_date})", "st-mid"
                print(f"  {token}: live fetch failed, using cached value from {cached_date}")
            else:
                values[token] = None
                label, css = "CHECK", "st-mid"
        values[f"{token}_STATUS_LABEL"] = label
        values[f"{token}_STATUS_CLASS"] = css
        values[f"{token}_TARGET"] = target_for(token)
        print(f"  {token} ({slug}): {values[token]} -> {label}")

    # Active Addresses Power-Law Deviation — see the HONESTY NOTE above
    # fetch_active_addresses_full_history() for why this pulls BGeometrics'
    # own chart data file rather than the metered REST endpoint. Computed
    # here, before the PERCENTILE_ELIGIBLE loop below, so it can join that
    # same generic rolling-percentile/WEIGHT_MAP machinery Thermocap and
    # NRPL already use — no separate mechanism needed.
    print("Fetching full Active Addresses history (BGeometrics chart data, unmetered)...")
    aa_points = fetch_active_addresses_full_history()
    if aa_points:
        aa_slope, aa_intercept, aa_r2 = fit_power_law([(d, v) for d, v, _ in aa_points])
        if aa_slope is not None:
            today_days, today_val, today_date = aa_points[-1]
            today_pred = predict_power_law(aa_slope, aa_intercept, today_days)
            aa_deviation = round((today_val - today_pred) / today_pred * 100, 2) if today_pred else None
            print(f"  Power-law fit: slope={aa_slope:.4f} intercept={aa_intercept:.4f} "
                  f"R2={aa_r2:.4f} (n={len(aa_points)} days, {aa_points[0][2]} -> {today_date})")
            print(f"  Today ({today_date}): active_addresses={today_val:.0f}, "
                  f"predicted={today_pred:.0f}, deviation={aa_deviation}%")
            seeded_n = seed_active_addr_dev_history(cache, aa_points, aa_slope, aa_intercept)
            if seeded_n:
                print(f"  Seeded rolling-history cache with {seeded_n} historical daily deviations")
            values["ACTIVE_ADDR_DEV"] = aa_deviation
            values["ACTIVE_ADDR_DEV_AS_OF"] = str(today_date)[:10]
            if aa_deviation is not None:
                cache_store(cache, "ACTIVE_ADDR_DEV", aa_deviation, data_date=str(today_date)[:10])
                if not seeded_n:
                    # History already existed (post-bootstrap) — normal
                    # single-value-per-day append, identical to every other
                    # leeway-enabled indicator. Skipped on the seeding run
                    # itself so today's value isn't double-counted on top
                    # of the bulk seed, which already includes it.
                    history_append(cache, "ACTIVE_ADDR_DEV", aa_deviation)
        else:
            print("  ! not enough usable points to fit a power law — ACTIVE_ADDR_DEV staying N/A")
            values["ACTIVE_ADDR_DEV"] = None
    else:
        cached_val, cached_date = cache_lookup(cache, "ACTIVE_ADDR_DEV")
        if cached_val is not None:
            values["ACTIVE_ADDR_DEV"] = cached_val
            values["ACTIVE_ADDR_DEV_AS_OF"] = cache_data_date(cache, "ACTIVE_ADDR_DEV")
            values["ACTIVE_ADDR_DEV_STATUS_LABEL"] = f"STALE ({cached_date})"
            values["ACTIVE_ADDR_DEV_STATUS_CLASS"] = "st-mid"
            print(f"  ACTIVE_ADDR_DEV: live fetch failed, using cached value from {cached_date}")
        else:
            values["ACTIVE_ADDR_DEV"] = None
            print("  ACTIVE_ADDR_DEV: live fetch failed and no cached fallback available")

    # Rolling-percentile thresholds for Thermocap, NRPL, and Active
    # Addresses Power-Law Deviation — see the long comment above
    # rolling_threshold() for the research this is grounded in. Researched
    # historical-cycle reference values (2018/19 & 2022 bottoms) shown
    # alongside the accumulation progress below, purely as comparison
    # context — never used as the live scoring threshold, and honestly
    # reported where no citable number exists.
    HISTORICAL_REFERENCE = {
        "THERMOCAP": "~4x at 2018/19 & 2022 bottoms (Glassnode-sourced)",
        "NRPL": "no citable historical bottom value found (checked directly)",
        "ACTIVE_ADDR_DEV": "no citable historical bottom value found (novel construction, checked directly)",
    }
    PERCENTILE_ELIGIBLE = ("THERMOCAP", "NRPL", "ACTIVE_ADDR_DEV")
    for token in PERCENTILE_ELIGIBLE:
        fresh_val = values.get(token)
        # History is already recorded generically in the BG_METRICS loop
        # above (for every token, on every genuinely fresh fetch) — no
        # need to append it again here, that would double-count today's
        # value in the distribution.

        threshold, n_points = rolling_threshold(cache, token)
        if threshold is not None and fresh_val is not None:
            label, css = status_pill(fresh_val, "low", threshold, cache=cache, token=token)
            values[f"{token}_STATUS_LABEL"] = label
            values[f"{token}_STATUS_CLASS"] = css
            values[f"{token}_TARGET"] = f"\u2264 {round(threshold, 2)} (live, {PERCENTILE_CUTOFF}th pct. of trailing {n_points}d)"
            WEIGHT_MAP[token] = 1.5  # Tier 3: real and self-computed, but not yet full-cycle-validated
            print(f"  {token}: rolling {PERCENTILE_CUTOFF}th percentile threshold = {round(threshold, 2)} (n={n_points}) -> {label}")
        else:
            ref = HISTORICAL_REFERENCE.get(token, "")
            values[f"{token}_TARGET"] = f"N/A \u2014 building history ({n_points}/{MIN_HISTORY_DAYS} days). Reference: {ref}"
            print(f"  {token}: only {n_points}/{MIN_HISTORY_DAYS} days of history accumulated, staying N/A")

    # MVRV Z-Score: adaptive bottom-tail percentile threshold, replacing the
    # fixed <=0.0 the BG_METRICS loop above already scored it against --
    # see the long comment above get_adaptive_mvrv_threshold() for why.
    # WEIGHT_MAP["MVRV_Z"] is untouched (still 3, set once at module load)
    # -- only the comparison threshold varies day to day, same pattern
    # PROD_COST already uses; this never changes get_master_rank_order()'s
    # output. Below the 365-day gate, the BG_METRICS loop's own fixed-0.0
    # result (status/target already set above) is left completely alone --
    # this block only overrides when the adaptive number is actually real.
    mvrv_n = len(cache.get(f"{cm_hist_token('MVRV_Z')}__history", {}).get("values", []))
    mvrv_threshold = None
    if MVRV_ADAPTIVE_THRESHOLD_ACTIVE:
        mvrv_threshold, mvrv_n = get_adaptive_mvrv_threshold(cache, hist_token=cm_hist_token("MVRV_Z"))
    mvrv_val = values.get("MVRV_Z")
    if mvrv_threshold is not None and mvrv_val is not None and not str(values.get("MVRV_Z_STATUS_LABEL", "")).startswith("STALE"):
        label, css = status_pill(mvrv_val, "low", mvrv_threshold, cache=cache, token=cm_hist_token("MVRV_Z"))
        values["MVRV_Z_STATUS_LABEL"] = label
        values["MVRV_Z_STATUS_CLASS"] = css
        values["MVRV_Z_TARGET"] = (
            f"\u2264 {round(mvrv_threshold, 2)} (live, {MVRV_ADAPTIVE_PERCENTILE}th pct. "
            f"of trailing {mvrv_n}d, capped {MVRV_ADAPTIVE_WINDOW_DAYS}d)"
        )
        print(f"  MVRV_Z: adaptive {MVRV_ADAPTIVE_PERCENTILE}th percentile threshold = "
              f"{round(mvrv_threshold, 2)} (n={mvrv_n}) -> {label}")
    else:
        values["MVRV_Z_TARGET"] = (
            f"{target_for('MVRV_Z')} (fixed; adaptive threshold runs in shadow only, not scored)"
            if not MVRV_ADAPTIVE_THRESHOLD_ACTIVE else
            f"{target_for('MVRV_Z')} (fixed \u2014 building adaptive history, {mvrv_n}/{MVRV_ADAPTIVE_MIN_DAYS} days)"
        )
        print(f"  MVRV_Z: fixed 0.0 threshold in force (MVRV_ADAPTIVE_THRESHOLD_ACTIVE={MVRV_ADAPTIVE_THRESHOLD_ACTIVE}, "
              f"n={mvrv_n} Coin Metrics days); adaptive thresholds logged in shadow")

    # Supply in Loss = 100 - % Supply in Profit (BGeometrics only exposes
    # the profit side under this slug; the loss framing is the one your
    # original ranking used, and the one this whole project started from).
    # supply-profit returns a raw BTC count, not a percentage (confirmed
    # via BGeometrics' own docs, Aug 2026), so it has to be divided by
    # circulating supply first. Circulating supply comes from a dedicated
    # Blockchain.com /stats call here (totalbc, in satoshis) rather than
    # reusing the one fetched later in main() for Production Cost, since
    # reordering the whole function isn't worth it for one shared number.
    # If the underlying Supply-in-Profit value came from cache (stale),
    # this derived figure inherits that staleness rather than looking
    # freshly computed.
    supply_profit_val = values.get("SUPPLY_PROFIT")
    supply_profit_is_stale = values.get("SUPPLY_PROFIT_STATUS_LABEL", "").startswith("STALE")
    supply_loss_val = None
    if supply_profit_val is not None:
        circulating_stats = fetch_blockchain_stats()
        circulating_btc = circulating_stats.get("totalbc")
        if circulating_btc:
            try:
                percent_in_profit = (float(supply_profit_val) / (circulating_btc / 1e8)) * 100
                supply_loss_val = round(100 - percent_in_profit, 2)
            except (TypeError, ValueError, ZeroDivisionError):
                supply_loss_val = None
        else:
            print("  ! circulating supply (totalbc) unavailable — SUPPLY_LOSS staying N/A")
    values["SUPPLY_LOSS"] = supply_loss_val
    values["SUPPLY_LOSS_AS_OF"] = values.get("SUPPLY_PROFIT_AS_OF")
    if supply_profit_is_stale:
        cached_date = values["SUPPLY_PROFIT_STATUS_LABEL"].split("(")[1].rstrip(")")
        label, css = f"STALE ({cached_date})", "st-mid"
    else:
        if supply_loss_val is not None:
            history_append(cache, "SUPPLY_LOSS", supply_loss_val)
        label, css = status_pill(supply_loss_val, "high", 50.0, cache=cache, token="SUPPLY_LOSS")
    values["SUPPLY_LOSS_STATUS_LABEL"], values["SUPPLY_LOSS_STATUS_CLASS"] = label, css
    values["SUPPLY_LOSS_TARGET"] = target_for("SUPPLY_LOSS")
    print(f"  SUPPLY_LOSS (derived from SUPPLY_PROFIT): {supply_loss_val} -> {label}")

    # aSOPR estimate, derived from the same SOPR fetch — see
    # compute_asopr_estimate() for the reasoning behind the formula.
    # Same staleness-propagation logic as above.
    sopr_is_stale = values.get("SOPR_STATUS_LABEL", "").startswith("STALE")
    asopr_est = compute_asopr_estimate(values.get("SOPR"))
    values["ASOPR_EST"] = asopr_est
    values["ASOPR_EST_AS_OF"] = values.get("SOPR_AS_OF")
    if sopr_is_stale:
        cached_date = values["SOPR_STATUS_LABEL"].split("(")[1].rstrip(")")
        label, css = f"STALE ({cached_date})", "st-mid"
    else:
        if asopr_est is not None:
            history_append(cache, "ASOPR_EST", asopr_est)
        label, css = status_pill(asopr_est, "low", 1.0, cache=cache, token="ASOPR_EST")
    values["ASOPR_EST_STATUS_LABEL"], values["ASOPR_EST_STATUS_CLASS"] = label, css
    values["ASOPR_EST_TARGET"] = target_for("ASOPR_EST")
    print(f"  ASOPR_EST (modeled from SOPR={values.get('SOPR')}): {asopr_est} -> {label}")

    print("Fetching price history from CoinGecko (340 days, needed for NVT Golden Cross)...")
    price_history_dated = fetch_coingecko_history(days=340)
    price_history = [p for _, p in price_history_dated]
    spot_price = price_history[-1] if price_history else None

    # Realized Price: buy-favorable when spot trades below the realized-
    # price cost basis. Routed through status_pill() (not a hand-rolled
    # binary check) so it gets the same near-threshold leeway and
    # distance-from-threshold reporting every other scored indicator
    # gets — still excluded from WEIGHT_MAP (redundant with MVRV Z-Score),
    # this only changes what status gets displayed, not scoring.
    # Skip the fresh comparison if the realized-price figure itself is a
    # stale cache fallback — don't compare today's live spot price against
    # a days-old cost-basis snapshot and present it with fresh confidence.
    #
    # Deliberately NOT using cache/token="REALIZED_PRICE" for the leeway
    # calc: that history key (populated above, in the generic BG_METRICS
    # loop) tracks the realized-price FEED itself -- the threshold side of
    # this comparison, not the value actually being compared (spot price).
    # The realized-price feed moves by single-digit-dollars/day; spot price
    # moves by hundreds to thousands. Feeding the former into a sigma meant
    # to characterize the latter would eventually produce a wildly
    # miscalibrated band/strong-buy trigger once real n>=20 history
    # accumulates there (today it's masked by the flat 3% bootstrap, since
    # n<20, but that's a matter of days away). REALIZED_PRICE_GAP is a
    # separate history series tracking the actual compared value (spot
    # price) instead, so its sigma measures what it's supposed to.
    realized_price_val = values.get("REALIZED_PRICE")
    realized_price_is_stale = values.get("REALIZED_PRICE_STATUS_LABEL", "").startswith("STALE")
    if realized_price_is_stale:
        rp_label, rp_css = values["REALIZED_PRICE_STATUS_LABEL"], "st-mid"
    elif realized_price_val is not None and spot_price is not None:
        try:
            rp = float(realized_price_val)
            history_append(cache, "REALIZED_PRICE_GAP", spot_price)
            rp_label, rp_css = status_pill(spot_price, "low", rp, cache=cache, token="REALIZED_PRICE_GAP")
        except (TypeError, ValueError):
            rp_label, rp_css = "CHECK", "st-mid"
    else:
        rp_label, rp_css = "CHECK", "st-mid"
    values["REALIZED_PRICE_STATUS_LABEL"], values["REALIZED_PRICE_STATUS_CLASS"] = rp_label, rp_css
    # The target IS the reading itself — buy-favorable triggers when spot
    # price falls below this cost-basis figure, so there's no separate
    # number to compute; just relabel it as the threshold it already is.
    if realized_price_val is not None:
        try:
            values["REALIZED_PRICE_TARGET"] = f"Spot < ${float(realized_price_val):,.0f}"
        except (TypeError, ValueError):
            values["REALIZED_PRICE_TARGET"] = "Spot below realized price"
    else:
        values["REALIZED_PRICE_TARGET"] = "Spot below realized price"

    mayer, drawdown = compute_mayer_and_drawdown(price_history)
    values["MAYER"] = mayer
    values["DRAWDOWN"] = drawdown
    if mayer is not None:
        history_append(cache, "MAYER", mayer)
    label, css = status_pill(mayer, "low", 1.0, cache=cache, token="MAYER")
    values["MAYER_STATUS_LABEL"], values["MAYER_STATUS_CLASS"] = label, css
    values["MAYER_TARGET"] = target_for("MAYER")

    # Drawdown Magnitude: buy-favorable at or beyond -77% from ATH -- the
    # shallow edge of the existing "-77% to -83%" historical-analog range
    # (anything beyond -77% is still inside that analog zone). Routed
    # through status_pill() for the same near-threshold leeway every other
    # scored indicator gets. Still excluded from WEIGHT_MAP -- this is an
    # analog-based signal, not a mathematically-derived threshold, and
    # shouldn't carry the same confidence as one that is.
    if drawdown is not None:
        history_append(cache, "DRAWDOWN", drawdown)
    dd_label, dd_css = status_pill(drawdown, "low", -77.0, cache=cache, token="DRAWDOWN")
    values["DRAWDOWN_STATUS_LABEL"], values["DRAWDOWN_STATUS_CLASS"] = dd_label, dd_css
    values["DRAWDOWN_TARGET"] = target_for("DRAWDOWN")
    print(f"  Mayer Multiple: {mayer} | Drawdown from ATH: {drawdown}%")

    print("Computing weekly RSI, MACD, and Bollinger %B from the same price history...")
    rsi = compute_weekly_rsi(price_history)
    values["RSI"] = rsi
    if rsi is not None:
        history_append(cache, "RSI", rsi)
    label, css = status_pill(rsi, "low", 30.0, cache=cache, token="RSI")
    values["RSI_STATUS_LABEL"], values["RSI_STATUS_CLASS"] = label, css
    values["RSI_TARGET"] = target_for("RSI")

    macd_hist, macd_crossed = compute_weekly_macd(price_history)
    values["MACD"] = macd_hist
    values["MACD_CROSSED"] = "Yes — fresh this week" if macd_crossed else "No"
    if macd_hist is not None:
        history_append(cache, "MACD", macd_hist)
    label, css = status_pill(macd_hist, "high", 0.0, cache=cache, token="MACD")
    values["MACD_STATUS_LABEL"], values["MACD_STATUS_CLASS"] = label, css
    values["MACD_TARGET"] = target_for("MACD")

    bollinger_pb = compute_bollinger(price_history)
    values["BOLLINGER"] = bollinger_pb
    if bollinger_pb is not None:
        history_append(cache, "BOLLINGER", bollinger_pb)
    label, css = status_pill(bollinger_pb, "low", 0.2, cache=cache, token="BOLLINGER")
    values["BOLLINGER_STATUS_LABEL"], values["BOLLINGER_STATUS_CLASS"] = label, css
    values["BOLLINGER_TARGET"] = target_for("BOLLINGER")
    print(f"  RSI: {rsi} | MACD histogram: {macd_hist} (crossed: {macd_crossed}) | Bollinger %B: {bollinger_pb}")

    print("Fetching network stats from Blockchain.com...")
    stats = fetch_blockchain_stats()
    cost_per_btc, pct_vs_cost = compute_production_cost(stats)
    values["PROD_COST"] = cost_per_btc
    values["PROD_COST_PCT"] = pct_vs_cost
    # Routed through status_pill() against the actual dollar values (spot
    # vs. cost_per_btc), not the pre-computed pct_vs_cost against a zero
    # threshold -- a zero threshold would fall into the same dormant-
    # leeway trap MVRV Z-Score and MACD currently have (bootstrap-3%-of-
    # zero is meaningless, so no leeway until real sigma accumulates).
    # Gets the same near-threshold leeway and strong-buy tier every other
    # scored indicator gets; still the same WEIGHT_MAP entry/weight as
    # before -- this is a status-computation fix only, not a scoring one.
    if cost_per_btc is not None:
        history_append(cache, "PROD_COST", cost_per_btc)
    if cost_per_btc is not None and spot_price is not None:
        prod_status, prod_css = status_pill(spot_price, "low", cost_per_btc, cache=cache, token="PROD_COST")
    else:
        prod_status, prod_css = "CHECK", "st-mid"
    values["PROD_COST_STATUS_LABEL"], values["PROD_COST_STATUS_CLASS"] = prod_status, prod_css
    # Same self-referential logic as Realized Price: buy-favorable triggers
    # when spot falls below this estimated production-cost figure.
    if cost_per_btc is not None:
        try:
            values["PROD_COST_TARGET"] = f"Spot < ${float(cost_per_btc):,.0f}"
        except (TypeError, ValueError):
            values["PROD_COST_TARGET"] = "Spot below production cost"
    else:
        values["PROD_COST_TARGET"] = "Spot below production cost"
    print(f"  Est. production cost (electricity-only): ${cost_per_btc} ({pct_vs_cost}% vs. spot)")

    hashrate_hist = fetch_blockchain_chart("hash-rate", days=100)
    mc_state, hr_deviation = compute_miner_capitulation(hashrate_hist, price_history)
    values["MINER_CAP"] = hr_deviation
    values["MINER_CAP_STATE"] = mc_state or "CHECK"
    # Only the full Edwards "BUY SIGNAL" (recovery + price momentum) counts as
    # a positive trigger — capitulation is a precursor/warning state that has
    # historically PRECEDED bottoms, not the bottom-confirmation itself. Per
    # Edwards' own methodology, mid-capitulation is not yet a buy; the buy is
    # the recovery that follows. Kept as a distinct "watch" state (same blue
    # used for near-threshold leeway) rather than flat neutral, since it IS
    # meaningfully different from "no data" — just not a confirmed trigger.
    mc_label_map = {
        "BUY SIGNAL": ("BUY", "st-buy"),
        "CAPITULATION": ("CAPITULATION — watching for hashrate to turn up (30d MA to cross back above 60d MA)", "st-watch"),
        "RECOVERING": ("RECOVERING — watching for price momentum to confirm (10d MA to cross above 20d MA)", "st-watch"),
    }
    mc_label, mc_css = mc_label_map.get(mc_state, ("CHECK", "st-mid"))
    values["MINER_CAP_STATUS_LABEL"] = mc_label
    values["MINER_CAP_STATUS_CLASS"] = mc_css
    values["MINER_CAP_TARGET"] = target_for("MINER_CAP")
    print(f"  Miner Capitulation (Hash Ribbons): {mc_state}, hashrate MA deviation {hr_deviation}%")

    # Tranche 3's persistence gate needs a day-streak counter for this
    # categorical state -- see state_streak() for why consecutive_buy_days()
    # (built for numeric threshold crossings) doesn't apply here.
    mc_buy_streak = state_streak(cache, "MINER_CAP", "BUY SIGNAL", mc_state or "CHECK")

    print("Fetching transaction volume history from Blockchain.com (340 days)...")
    tx_vol_hist = fetch_blockchain_chart("estimated-transaction-volume-usd", days=340)
    nvt_gc = compute_nvt_golden_cross(price_history, tx_vol_hist)
    values["NVT_GC"] = nvt_gc
    history_append(cache, "NVT_GC", nvt_gc)
    # OVERPRICED stays a hardcoded top-only case -- not relevant to a
    # bottom-focused dashboard, so it never goes through status_pill()'s
    # buy-side leeway machinery. The buy-side determination (formerly a
    # hardcoded "< -1.6" check) is now routed through status_pill() like
    # every other indicator, so NVT gets the same STRONG BUY / BUY /
    # BORDERLINE BUY / NOT YET four-tier system instead of a flat
    # threshold and a hand-rolled "NEUTRAL" label.
    if nvt_gc is None:
        nvt_label, nvt_css = "CHECK", "st-mid"
    elif nvt_gc > 2.2:
        nvt_label, nvt_css = "OVERPRICED", "st-no"
    else:
        nvt_label, nvt_css = status_pill(nvt_gc, "low", -1.6, cache=cache, token="NVT_GC")
    values["NVT_GC_STATUS_LABEL"], values["NVT_GC_STATUS_CLASS"] = nvt_label, nvt_css
    values["NVT_GC_TARGET"] = target_for("NVT_GC")
    print(f"  NVT Golden Cross (z-score): {nvt_gc} -> {nvt_label}")

    print("Fetching Fear & Greed from Alternative.me...")
    fng_val, fng_label = fetch_fear_greed()
    values["FNG"] = fng_val
    values["FNG_LABEL"] = fng_label
    if fng_val is not None:
        try:
            history_append(cache, "FNG", float(fng_val))
        except (TypeError, ValueError):
            pass
    label, css = status_pill(fng_val, "low", 20.0, cache=cache, token="FNG")
    values["FNG_STATUS_LABEL"], values["FNG_STATUS_CLASS"] = label, css
    values["FNG_TARGET"] = target_for("FNG")
    print(f"  Fear & Greed: {fng_val} ({fng_label})")

    print("Fetching Polymarket Bitcoin prediction markets (weekly/biweekly/monthly/quarterly/yearly)...")
    poly_values = build_polymarket_buckets(cache)
    values.update(poly_values)
    for horizon in HORIZONS:
        found = poly_values.get(f"POLY_{horizon}_FOUND")
        pct = poly_values.get(f"POLY_{horizon}_YES_PCT")
        print(f"  {horizon}: {'found' if found else 'no match in window'} -> {pct}")

    print("Computing cycle rhythm...")
    days_since_top, projected_bottom, days_to_projected = compute_cycle_rhythm()
    values["DAYS_SINCE_TOP"] = days_since_top
    values["PROJECTED_BOTTOM"] = projected_bottom
    values["DAYS_TO_PROJECTED"] = days_to_projected
    values["CYCLE_RHYTHM_TARGET"] = "N/A — date, not a level"
    print(f"  {days_since_top} days since last cycle top, projected bottom {projected_bottom} ({days_to_projected} days away)")

    values["LAST_UPDATED"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Overall staleness banner: count how many BGeometrics metrics are
    # running on cached (not live) data this run. A couple is normal
    # noise (a single wrong slug guess); a lot signals something bigger
    # (quota exhaustion, an outage) worth flagging prominently rather
    # than making you notice it by scanning every row yourself.
    stale_count = sum(
        1 for token in BG_METRICS
        if values.get(f"{token}_STATUS_LABEL", "").startswith("STALE")
    )
    if stale_count >= 4:
        values["STALENESS_BANNER"] = (
            f'<div class="master" style="border-color:#4a3a14; margin-bottom:20px;">'
            f'<div class="master-top"><div><div class="master-label" style="color:var(--amber);">DATA FRESHNESS NOTICE</div>'
            f'<div class="master-name">{stale_count} of {len(BG_METRICS)} BGeometrics indicators are showing cached, '
            f'not live, data this run</div></div></div>'
            f'<div class="master-note">Likely cause: the free-tier hourly request quota was exhausted before this run '
            f'(check the Action log for HTTP 429 errors). This is expected to self-correct on tomorrow\'s scheduled run. '
            f'Cached values are clearly labeled "STALE (date)" in the table below and are excluded from the weighted verdict.</div>'
            f'</div>'
        )
    else:
        values["STALENESS_BANNER"] = ""

    print("Building weighted verdict synthesis...")
    values["FULL_WEIGHTED_BREAKDOWN_ROWS"] = build_full_weighted_breakdown(values, cache)
    values["WEIGHT_PIE_SVG"] = build_weight_pie_svg(values)
    values["TOTAL_TRACKED_COUNT"] = len(_ALL_TRACKED_TOKENS) + 1  # +1 for Power Law, always rank 1
    verdict = build_verdict(values)
    values.update(verdict)
    # Anchor icon (⚓) next to every indicator currently carrying real
    # weight is computed per-row directly inside build_full_weighted_
    # breakdown() above, from the same WEIGHT_MAP membership check the
    # row's weight/status logic already uses.
    values["SIGNAL_SUMMARY_BOX"] = build_signal_summary_html(values)
    print(f"  Verdict: {verdict['VERDICT_HEADLINE']} ({verdict['VERDICT_PCT']}%, {verdict['VERDICT_COUNT']} weighted-buy)")

    print("Building Capital Deployment Tranches...")
    tranche_data = _compute_tranche_data(values, cache)
    values["TRANCHE_CHECKLIST_HTML"] = build_tranche_checklist_html(tranche_data)
    values["TRANCHE_STATUS_HTML"] = build_tranche_status(values, cache, tranche_data=tranche_data)

    print("Checking MVRV-Z / price divergence pattern...")
    divergence_result = detect_mvrv_price_divergence(cache, price_history_dated, hist_token=cm_hist_token("MVRV_Z"))
    values["DIVERGENCE_CARD_HTML"] = build_divergence_card_html(divergence_result)
    print(f"  Divergence: {'available, ' + ('DETECTED' if divergence_result.get('divergence') else 'no divergence') if divergence_result['available'] else 'N/A — ' + divergence_result['reason']}")

    values["DISCUSSION_EXTENDED_HTML"] = build_discussion_extended_html(verdict, tranche_data, divergence_result)

    # -----------------------------------------------------------------
    # TABLE 2 — Momentum Shift Rank & Weight. Genuinely separate weight
    # pool (WEIGHT_MAP_MOMENTUM) from both Table 1 and Table 3 -- catches
    # deceleration DURING the bullish leg (a leading signal), before either
    # a bottom-confirmation (Table 1) or top-confirmation (Table 3) signal
    # has any reason to fire. Zero new data: RSI Divergence and MVRV
    # Momentum reuse the exact same dated history caches ("RSI__history",
    # "MVRV_Z__history") Table 1/3 already populate every run; MACD
    # Histogram Slope reuses the exact same price_history already fetched
    # for Table 1's own weekly MACD. See the Phase 1 redundancy-check notes
    # (commit message) for why none of the three double-count an existing
    # Table 1/3 claim.
    # -----------------------------------------------------------------
    print("Computing Table 2 (Momentum Shift) indicators...")

    print("  Checking RSI bearish divergence (price higher high / RSI lower high)...")
    rsi_div_result = detect_rsi_divergence(cache, price_history_dated)
    if rsi_div_result["available"]:
        p1, p2 = rsi_div_result["point1"], rsi_div_result["point2"]
        values["RSI_DIVERGENCE"] = (
            f"{p1[0].isoformat()} ${p1[1]:,.0f}/RSI {p1[2]:.1f} → "
            f"{p2[0].isoformat()} ${p2[1]:,.0f}/RSI {p2[2]:.1f}"
        )
        if rsi_div_result["detected"]:
            values["RSI_DIVERGENCE_MOM_STATUS_LABEL"] = "BEARISH DIVERGENCE"
            values["RSI_DIVERGENCE_MOM_STATUS_CLASS"] = "st-buy"
        else:
            values["RSI_DIVERGENCE_MOM_STATUS_LABEL"] = "NO DIVERGENCE"
            values["RSI_DIVERGENCE_MOM_STATUS_CLASS"] = "st-no"
    else:
        values["RSI_DIVERGENCE"] = rsi_div_result["reason"]
        values["RSI_DIVERGENCE_MOM_STATUS_LABEL"] = "BUILDING HISTORY"
        values["RSI_DIVERGENCE_MOM_STATUS_CLASS"] = "st-mid"
    values["RSI_DIVERGENCE_MOM_TARGET"] = target_for_momentum("RSI_DIVERGENCE")
    print(f"    RSI Divergence: {values['RSI_DIVERGENCE_MOM_STATUS_LABEL']}")

    print("  Checking MACD histogram slope (Two-Bar Fade: still positive, shrinking)...")
    macd_fade_result = detect_macd_histogram_fade(price_history)
    if macd_fade_result["available"]:
        values["MACD_SLOPE"] = " → ".join(f"{h:.2f}" for h in macd_fade_result["series"])
        if macd_fade_result["detected"]:
            values["MACD_SLOPE_MOM_STATUS_LABEL"] = "TWO-BAR FADE"
            values["MACD_SLOPE_MOM_STATUS_CLASS"] = "st-buy"
        else:
            values["MACD_SLOPE_MOM_STATUS_LABEL"] = "NO FADE"
            values["MACD_SLOPE_MOM_STATUS_CLASS"] = "st-no"
    else:
        values["MACD_SLOPE"] = macd_fade_result["reason"]
        values["MACD_SLOPE_MOM_STATUS_LABEL"] = "BUILDING HISTORY"
        values["MACD_SLOPE_MOM_STATUS_CLASS"] = "st-mid"
    values["MACD_SLOPE_MOM_TARGET"] = target_for_momentum("MACD_SLOPE")
    print(f"    MACD Histogram Slope: {values['MACD_SLOPE_MOM_STATUS_LABEL']}")

    print("  Checking MVRV Momentum (current Z-Score vs. own trailing 365d MA, AND still falling short-term)...")
    mvrv_val_for_mom = values.get("MVRV_Z")
    label, css, mvrv_mom_ma, mvrv_mom_n, mvrv_mom_today_avg, mvrv_mom_past_avg = \
        classify_mvrv_momentum(cache, mvrv_val_for_mom, hist_token=cm_hist_token("MVRV_Z"))
    if mvrv_mom_ma is not None and mvrv_val_for_mom is not None:
        values["MVRV_MOMENTUM"] = mvrv_val_for_mom
        values["MVRV_MOMENTUM_AS_OF"] = values.get("MVRV_Z_AS_OF")
        values["MVRV_MOMENTUM_SHADOW_LABEL"] = label
        if MVRV_MOMENTUM_LIVE:
            values["MVRV_MOMENTUM_MOM_STATUS_LABEL"] = label
            values["MVRV_MOMENTUM_MOM_STATUS_CLASS"] = css
        else:
            values["MVRV_MOMENTUM_MOM_STATUS_LABEL"] = f"SHADOW, NOT SCORED (would read: {str(label).lower()})"
            values["MVRV_MOMENTUM_MOM_STATUS_CLASS"] = "st-mid"
        trend_note = (
            f", AND falling vs. {MVRV_MOMENTUM_TREND_LOOKBACK_DAYS}d ago "
            f"({round(mvrv_mom_today_avg, 2)} vs {round(mvrv_mom_past_avg, 2)}, "
            f"{MVRV_MOMENTUM_TREND_SHORT_WINDOW_DAYS}d avg)"
            if mvrv_mom_today_avg is not None else
            " (short-term trend also required to fire, not just level)"
        )
        values["MVRV_MOMENTUM_MOM_TARGET"] = (
            f"≤ {round(mvrv_mom_ma, 2)} (own trailing {MVRV_MOMENTUM_WINDOW_DAYS}d MA, live, n={mvrv_mom_n}){trend_note}"
            if MVRV_MOMENTUM_LIVE else
            f"shadow, not scored: ≤ {round(mvrv_mom_ma, 2)} (own trailing {MVRV_MOMENTUM_WINDOW_DAYS}d MA, n={mvrv_mom_n}){trend_note}"
        )
        if MVRV_MOMENTUM_LIVE:
            WEIGHT_MAP_MOMENTUM["MVRV_MOMENTUM"] = 1.5  # Tier 3, same as Thermocap/NRPL's own bootstrap weight
        print(f"    MVRV Momentum: Z={mvrv_val_for_mom} vs 365d MA={round(mvrv_mom_ma, 2)} (n={mvrv_mom_n}) -> {label}")
    else:
        values["MVRV_MOMENTUM"] = mvrv_val_for_mom
        values["MVRV_MOMENTUM_AS_OF"] = values.get("MVRV_Z_AS_OF")
        values["MVRV_MOMENTUM_MOM_STATUS_LABEL"] = "BUILDING HISTORY"
        values["MVRV_MOMENTUM_MOM_STATUS_CLASS"] = "st-mid"
        values["MVRV_MOMENTUM_MOM_TARGET"] = f"N/A — building history ({mvrv_mom_n}/{MVRV_MOMENTUM_MIN_DAYS} days)"
        print(f"    MVRV Momentum: only {mvrv_mom_n}/{MVRV_MOMENTUM_MIN_DAYS} days of history accumulated, staying N/A")

    record_shadow_log(cache, values)
    print("Building Table 2 (Momentum Shift) verdict synthesis...")
    values["FULL_WEIGHTED_BREAKDOWN_ROWS_MOM"] = build_full_weighted_breakdown_momentum(values, cache)
    values["WEIGHT_PIE_SVG_MOM"] = build_weight_pie_svg_momentum(values)
    values["TOTAL_TRACKED_COUNT_MOM"] = len(_ALL_TRACKED_TOKENS_MOMENTUM)
    verdict_mom = build_verdict_momentum(values)
    values.update(verdict_mom)
    values["SIGNAL_SUMMARY_BOX_MOM"] = build_signal_summary_html_momentum(values)
    print(f"  Table 2 Verdict: {verdict_mom['VERDICT_HEADLINE_MOM']} ({verdict_mom['VERDICT_PCT_MOM']}%, {verdict_mom['VERDICT_COUNT_MOM']} weighted-shift)")

    # -----------------------------------------------------------------
    # TABLE 3 — Cycle Top Rank & Weight. Phase 2: every indicator computes
    # and stores a REAL status under its own "_TOP"-suffixed values keys;
    # WEIGHT_MAP_TOP stays empty (Phase 3's job). Genuinely separate weight
    # pool, rank order, verdict, summary box, and pie chart from Table 1 --
    # see WEIGHT_MAP_TOP's own comment for why a shared pool would defeat
    # the point. Indicators whose raw value is shared with Table 1 reuse
    # the exact same rolling-history cache key (e.g. "MVRV_Z__history") --
    # no new fetch, no duplicated history, just a different comparison
    # direction/threshold against the same underlying data.
    # -----------------------------------------------------------------
    print("Computing Table 3 (Cycle Top) indicators...")

    print("  Fetching Pi Cycle Top (BGeometrics pi-cycle, genuinely new)...")
    pi_sma111, pi_sma350x2, pi_data_date = fetch_pi_cycle_latest()
    values["PI_CYCLE_TOP_AS_OF"] = pi_data_date
    if pi_sma111 is not None and pi_sma350x2 is not None and pi_sma350x2:
        pi_pct_away = round((pi_sma350x2 - pi_sma111) / pi_sma350x2 * 100, 2)
        pi_crossed = pi_sma111 >= pi_sma350x2
        values["PI_CYCLE_TOP"] = pi_pct_away
        if pi_crossed:
            values["PI_CYCLE_TOP_STATE"] = "CROSSED"
            values["PI_CYCLE_TOP_TOP_STATUS_LABEL"] = "CROSSED — 111d SMA above 2x 350d SMA"
            values["PI_CYCLE_TOP_TOP_STATUS_CLASS"] = "st-strong-buy"
        elif pi_pct_away <= 5:
            # "Approaching" band: a disclosed judgment call (not a
            # researched/published number like the crossover formula
            # itself), purely for display bucketing -- does not feed
            # WEIGHT_MAP_TOP scoring at all in Phase 2.
            values["PI_CYCLE_TOP_STATE"] = "APPROACHING"
            values["PI_CYCLE_TOP_TOP_STATUS_LABEL"] = f"APPROACHING — {pi_pct_away}% away from crossing"
            values["PI_CYCLE_TOP_TOP_STATUS_CLASS"] = "st-near"
        else:
            values["PI_CYCLE_TOP_STATE"] = "NOT CROSSED"
            values["PI_CYCLE_TOP_TOP_STATUS_LABEL"] = f"NOT CROSSED — {pi_pct_away}% away"
            values["PI_CYCLE_TOP_TOP_STATUS_CLASS"] = "st-no"
    else:
        values["PI_CYCLE_TOP"] = None
        values["PI_CYCLE_TOP_STATE"] = "CHECK"
        values["PI_CYCLE_TOP_TOP_STATUS_LABEL"] = "CHECK"
        values["PI_CYCLE_TOP_TOP_STATUS_CLASS"] = "st-mid"
    values["PI_CYCLE_TOP_TOP_TARGET"] = target_for_top("PI_CYCLE_TOP")
    print(f"    Pi Cycle Top: 111d={pi_sma111}, 350dx2={pi_sma350x2} -> {values['PI_CYCLE_TOP_STATE']}")

    # MVRV Z-Score, Puell, Thermocap: rolling TOP-decile percentile of the
    # SAME trailing history Table 1 already built for these tokens (Phase 1
    # decision -- their historically-cited fixed top thresholds decline
    # every cycle, so a self-adjusting percentile is used instead, exactly
    # like Thermocap/NRPL's bottom-table treatment). Each conditionally
    # JOINS WEIGHT_MAP_TOP here, only once threshold is real (n>=90) --
    # never a static entry (see WEIGHT_MAP_TOP's own comment for why).
    TOP_PERCENTILE_WEIGHTS = {"MVRV_Z": 1.5, "PUELL": 1.5, "THERMOCAP": 1.0}
    for token, join_weight in TOP_PERCENTILE_WEIGHTS.items():
        fresh_val = values.get(token)
        threshold, n_points = rolling_threshold(cache, cm_hist_token(token), percentile=100 - PERCENTILE_CUTOFF)
        threshold = cap_top_threshold(token, threshold)
        if threshold is not None and fresh_val is not None and not str(values.get(f"{token}_STATUS_LABEL", "")).startswith("STALE"):
            label, css = status_pill(fresh_val, "high", threshold, cache=cache, token=cm_hist_token(token))
            values[f"{token}_TOP_STATUS_LABEL"] = label
            values[f"{token}_TOP_STATUS_CLASS"] = css
            values[f"{token}_TOP_TARGET"] = f"≥ {round(threshold, 2)} (live, {100 - PERCENTILE_CUTOFF}th pct. of trailing {n_points}d)"
            WEIGHT_MAP_TOP[token] = join_weight
            print(f"    {token} (top): rolling {100 - PERCENTILE_CUTOFF}th percentile threshold = {round(threshold, 2)} (n={n_points}) -> {label}")
        else:
            values[f"{token}_TOP_STATUS_LABEL"] = "BUILDING HISTORY"
            values[f"{token}_TOP_STATUS_CLASS"] = "st-mid"
            values[f"{token}_TOP_TARGET"] = f"N/A — building history ({n_points}/{MIN_HISTORY_DAYS} days)"
            print(f"    {token} (top): only {n_points}/{MIN_HISTORY_DAYS} days of history accumulated, staying N/A")

    # Reserve Risk: fixed threshold (0.02, single-sourced/Medium confidence
    # per Phase 1), same shared cache/token as Table 1's Reserve Risk.
    reserve_risk_val = values.get("RESERVE_RISK")
    label, css = status_pill(reserve_risk_val, "high", 0.02, cache=cache, token="RESERVE_RISK")
    values["RESERVE_RISK_TOP_STATUS_LABEL"], values["RESERVE_RISK_TOP_STATUS_CLASS"] = label, css
    values["RESERVE_RISK_TOP_TARGET"] = target_for_top("RESERVE_RISK")

    # RSI (weekly, threshold=80 not the generic daily 70), Bollinger %B
    # (0.8), Mayer Multiple (2.4) — all fixed, researched thresholds, same
    # shared cache/token as their Table 1 counterparts.
    for token, threshold in (("RSI", 80.0), ("BOLLINGER", 0.8), ("MAYER", 2.4)):
        val = values.get(token)
        label, css = status_pill(val, "high", threshold, cache=cache, token=token)
        values[f"{token}_TOP_STATUS_LABEL"], values[f"{token}_TOP_STATUS_CLASS"] = label, css
        values[f"{token}_TOP_TARGET"] = target_for_top(token)

    # Fear & Greed: Extreme Greed at >=75 (alternative.me's own published
    # band boundary), same shared cache/token as Table 1's Fear & Greed.
    fng_val = values.get("FNG")
    label, css = status_pill(fng_val, "high", 75.0, cache=cache, token="FNG")
    values["FNG_TOP_STATUS_LABEL"], values["FNG_TOP_STATUS_CLASS"] = label, css
    values["FNG_TOP_TARGET"] = target_for_top("FNG")

    # NVT Golden Cross: >2.2 is fully wired through status_pill() here,
    # unlike Table 1's own hardcoded OVERPRICED branch. Those are two
    # different situations, not an inconsistency: on Table 1, OVERPRICED
    # is explicitly kept OUT of status_pill() because that call's leeway
    # machinery is calibrated for the BUY-side (-1.6) case -- running the
    # overpriced reading through it would attach buy-favorable-flavored
    # "BORDERLINE BUY" language to a bottom-focused table's high reading,
    # which is backwards. Here on Table 3, ">2.2, direction=high" IS the
    # actual comparison this table cares about, so routing it through
    # status_pill() is the correct, direct fix -- same shared "NVT_GC__
    # history" cache/token as every other Table 3 indicator, same pattern
    # as Reserve Risk/RSI/Bollinger/Mayer/FNG above. Gets the real four-
    # tier system (STRONG TOP SIGNAL / TOP-FAVORABLE / APPROACHING TOP /
    # NORMAL) instead of a flat boolean.
    nvt_gc_val = values.get("NVT_GC")
    label, css = status_pill(nvt_gc_val, "high", 2.2, cache=cache, token="NVT_GC")
    values["NVT_GC_TOP_STATUS_LABEL"], values["NVT_GC_TOP_STATUS_CLASS"] = label, css
    values["NVT_GC_TOP_TARGET"] = target_for_top("NVT_GC")

    print("Building Table 3 (Cycle Top) verdict synthesis...")
    values["FULL_WEIGHTED_BREAKDOWN_ROWS_TOP"] = build_full_weighted_breakdown_top(values, cache)
    values["WEIGHT_PIE_SVG_TOP"] = build_weight_pie_svg_top(values)
    values["TOTAL_TRACKED_COUNT_TOP"] = len(_ALL_TRACKED_TOKENS_TOP)
    verdict_top = build_verdict_top(values)
    values.update(verdict_top)
    values["SIGNAL_SUMMARY_BOX_TOP"] = build_signal_summary_html_top(values)
    print(f"  Table 3 Verdict: {verdict_top['VERDICT_HEADLINE_TOP']} ({verdict_top['VERDICT_PCT_TOP']}%, {verdict_top['VERDICT_COUNT_TOP']} weighted-top)")

    # Persistent weighted-verdict history -- append today's three genuine
    # live percentages (never a reconstruction) using the exact same
    # same-day-replace dedup discipline history_append() uses everywhere
    # else. VERDICT_PCT/_MOM/_TOP are each either a real float or the
    # string "—" (build_verdict()'s own "insufficient data" fallback) --
    # normalized to None here rather than storing the placeholder string.
    def _numeric_or_none(v):
        return v if isinstance(v, (int, float)) else None
    print("Appending today's weighted verdicts to the persistent VERDICT_HISTORY trend...")
    verdict_history_append(
        cache, datetime.now(timezone.utc).date(),
        _numeric_or_none(verdict.get("VERDICT_PCT")),
        _numeric_or_none(verdict_mom.get("VERDICT_PCT_MOM")),
        _numeric_or_none(verdict_top.get("VERDICT_PCT_TOP")),
        source="live",
        data_source=CM_SOURCE_BREAK_MARKER,
    )
    values["VERDICT_TREND_HTML"] = build_verdict_trend_html(cache)
    print(f"  VERDICT_HISTORY now has {len(cache.get('VERDICT_HISTORY', []))} days of accumulated data")

    print("Fetching display-only rotation context from CoinGecko (BTC.D, ETH/BTC, TOTAL2)...")
    values["ROTATION_CONTEXT_HTML"] = build_rotation_context_html(cache)

    values["DATA_AGE_BANNER"] = data_age_banner_html(values)

    with open("dashboard_template.html", "r", encoding="utf-8") as f:
        html = f.read()

    for key, val in values.items():
        token = "{{" + key + "}}"
        html = html.replace(token, "—" if val is None else str(val))

    with open("dashboard.html", "w", encoding="utf-8") as f:
        f.write(html)

    save_cache(cache)
    print(f"Saved cache with {len(cache)} entries")
    print("Wrote dashboard.html")


if __name__ == "__main__":
    main()
