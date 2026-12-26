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
     Drawdown magnitude (both computed from 200+ days of price history).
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
# BTC, per 2018/2022") is anchored to a s