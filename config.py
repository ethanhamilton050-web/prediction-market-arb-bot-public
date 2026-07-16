"""Load configuration from .env.

Mirrors the existing sportsbook bot's config pattern (python-dotenv, module-level
constants) but adds the prediction-market knobs: Kalshi/Polymarket auth, the
tax-strategy gate (memory/default-tax-strategy.md), and execution safety toggles.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).parent
load_dotenv(PROJECT_ROOT / ".env")


def _get(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _get_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, str(default)).strip().lower()
    return raw in ("1", "true", "yes", "on")


def _get_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        return default


def _get_int(name: str, default: int) -> int:
    """Like _get_float but for ints. A malformed value falls back to `default` rather
    than raising at module import — which would crash EVERY entrypoint on a typo'd .env."""
    try:
        return int(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        return default


# ---- Strategy / tax ----
OPERATOR_TAX_MODE = _get("OPERATOR_TAX_MODE", "single_only")
OPERATOR_STATE = _get("OPERATOR_STATE", "NJ").upper()

# ---- Execution safety ----
EXECUTION_ENABLED = _get_bool("EXECUTION_ENABLED", False)
MAX_STAKE_USD = _get_float("MAX_STAKE_USD", 25.0)
PER_ARB_RISK_PCT = _get_float("PER_ARB_RISK_PCT", 5.0)
BANKROLL_USD = _get_float("BANKROLL_USD", 1000.0)
BAILOUT_BUDGET_PCT = _get_float("BAILOUT_BUDGET_PCT", 0.5)
MIN_EDGE_SINGLE_BUCKET = _get_float("MIN_EDGE_SINGLE_BUCKET", 0.015)
MIN_EDGE_CROSS_BUCKET = _get_float("MIN_EDGE_CROSS_BUCKET", 0.03)

# ---- Duration-aware edge floor ----
# Capital locked in a far-out arb earns its edge slowly, and far-out "edges" are usually
# stale/phantom quotes — so require a BIGGER edge the further out a market expires. Each
# tier is "<=N days : min net edge"; the last tier uses 'inf' for everything beyond. A
# 3-day 1.2% arb passes; a 90-day 1.5% arb no longer does. Retune via env without code
# edits, e.g. DURATION_EDGE_TIERS="3:0.01,7:0.02,14:0.03,30:0.04,inf:0.06".
def _parse_duration_tiers(raw: str, *, tail: float | None = None) -> list[tuple[float, float]]:
    """Parse 'days:value,...' into a sorted [(max_days, value)] list. inf -> float('inf').
    `tail` is the catch-all value appended when the string lacks an inf tier (defaults to
    MIN_EDGE_SINGLE_BUCKET, the edge-floor use; pass a seconds value for the price-tier use)."""
    tiers: list[tuple[float, float]] = []
    for part in raw.split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        days_s, val_s = part.split(":", 1)
        days_s = days_s.strip().lower()
        days = float("inf") if days_s in ("inf", "infinity", "*") else float(days_s)
        try:
            tiers.append((days, float(val_s)))
        except ValueError:
            continue
    tiers.sort(key=lambda t: t[0])
    if not tiers or tiers[-1][0] != float("inf"):
        # Always have a catch-all so a far-out value never falls through.
        tiers.append((float("inf"), MIN_EDGE_SINGLE_BUCKET if tail is None else tail))
    return tiers


DURATION_EDGE_TIERS = _parse_duration_tiers(
    _get("DURATION_EDGE_TIERS", "3:0.01,7:0.02,14:0.03,30:0.04,inf:0.06")
)
# Hard drop: ignore any arb expiring more than this many days out, regardless of edge.
# 0 = disabled (rely on the sliding floor alone).
MAX_DAYS_TO_EXPIRY = _get_float("MAX_DAYS_TO_EXPIRY", 0.0)

# ---- Kalshi ----
KALSHI_ENV = _get("KALSHI_ENV", "demo")                    # demo | prod
KALSHI_API_KEY_ID = _get("KALSHI_API_KEY_ID")
# Discovery scope. True = scan the WHOLE open Kalshi catalog (every category), not
# just discovery.DEFAULT_SERIES. Widens what the bot SEES; build_pair_plan still
# gates what it actually pairs/alerts on a ForecastEx match, so this is safe.
KALSHI_DISCOVER_ALL = _get_bool("KALSHI_DISCOVER_ALL", True)
# Runaway-pull guard, not a coverage target: discover_all_open pages the WHOLE open
# Kalshi catalog and stops here. Raised 20k -> 100k so a normal-size catalog (Kalshi
# lists tens of thousands of mostly-sports markets) is seen in full; discover_all_open
# logs if it still hits this with pages left. Cost is ~1 page/1000 markets at a 0.2s
# pause (~20s for 100k). Wider visibility never widens what we trade — build_pair_plan
# + the verifier still gate pairing/alerting on a real ForecastEx strike match.
KALSHI_DISCOVER_MAX_MARKETS = _get_int("KALSHI_DISCOVER_MAX_MARKETS", 100000)
KALSHI_PRIVATE_KEY_PATH = PROJECT_ROOT / _get(
    "KALSHI_PRIVATE_KEY_PATH", "secrets/kalshi_private_key.pem"
)

KALSHI_REST = {
    "demo": "https://external-api.demo.kalshi.co/trade-api/v2",
    "prod": "https://external-api.kalshi.com/trade-api/v2",
}
KALSHI_WS = {
    "demo": "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2",
    "prod": "wss://external-api-ws.kalshi.com/trade-api/ws/v2",
}

# ---- Polymarket ----
# Read path (polymarket_clob.py) hits public Gamma/CLOB endpoints — no creds.
# Trading creds (a wallet private key for EIP-712 signing) arrive with the
# py-clob-client execution path; not configured yet.

# ---- ForecastEx (via IBKR TWS/Gateway socket API, using ib_async) ----
IBKR_TWS_HOST = _get("IBKR_TWS_HOST", "127.0.0.1")
IBKR_TWS_PORT = _get_int("IBKR_TWS_PORT", 4002)   # 4002=Gateway paper, 4001=Gateway live, 7497=TWS paper, 7496=TWS live
IBKR_CLIENT_ID = _get_int("IBKR_CLIENT_ID", 1)
FORECASTEX_ENABLED = _get_bool("FORECASTEX_ENABLED", False)
# Auto-enumerate the live ForecastEx catalog (reqMatchingSymbols on FORECASTX) instead
# of relying solely on the hand-curated discovery.FORECASTEX_CATALOG. Curated keywords
# stay authoritative; auto-discovery only ADDS symbols the curated list doesn't cover,
# so more ForecastEx products become matchable without a code edit. Falls back to the
# curated catalog when the Gateway is down. Requires FORECASTEX_ENABLED + a live client.
FORECASTEX_AUTODISCOVER = _get_bool("FORECASTEX_AUTODISCOVER", True)
# Seed search terms for that enumeration (IBKR has no "list everything" call, so we
# probe terms and keep the FORECASTX-listed hits). Override via a comma-separated env
# var to widen coverage as ForecastEx adds product categories.
FORECASTEX_SEARCH_TERMS = [
    t.strip() for t in _get(
        "FORECASTEX_SEARCH_TERMS",
        # Macro / econ (the confirmed core)
        "CPI,inflation,FOMC,FED,rate,payroll,jobs,unemployment,GDP,recession,treasury,"
        "yield,oil,WTI,brent,gas,gasoline,temperature,climate,jobless,claims,initial claims,"
        "debt,deficit,retail sales,housing,building permits,corporate profits,consumer sentiment,"
        # Equity indices (ForecastEx natively lists US 500 / Nasdaq-100 / Dow)
        "S&P,SP500,nasdaq,dow,russell,equity,index,"
        # Elections — candidate races, not just chamber control
        "house,senate,president,approval,election,governor,gubernatorial,nominee,primary,"
        "majority,control,senate race,"
        # Crypto — probe whether ForecastEx lists these NATIVELY (operator reports crypto on
        # the IBKR portal; auto-discovery keeps only FORECASTX-listed hits, so a Kalshi-routed
        # crypto market won't be added here — see probe_forecastex.py).
        "bitcoin,btc,ethereum,eth,crypto",
    ).split(",") if t.strip()
]

# ---- Alerts / storage ----
DISCORD_WEBHOOK_URL = _get("DISCORD_WEBHOOK_URL")              # default/fallback channel
DISCORD_WEBHOOK_ALERTS = _get("DISCORD_WEBHOOK_ALERTS") or DISCORD_WEBHOOK_URL
DISCORD_WEBHOOK_FILLS = _get("DISCORD_WEBHOOK_FILLS")

# ---- Discord bidirectional bot / approval layer (discord_bot.py) ----
DISCORD_BOT_TOKEN = _get("DISCORD_BOT_TOKEN")
# Numeric channel id the bot posts approval cards into (NOT the webhook URL).
DISCORD_CHANNEL_COMMANDS_ID = _get("DISCORD_CHANNEL_COMMANDS")
# Allow-list: only this Discord user id may approve/reject or run operator commands.
DISCORD_OPERATOR_USER_ID = _get("DISCORD_OPERATOR_USER_ID")

# Autonomy + guardrails. AUTONOMOUS_MODE off => every validated arb needs a manual
# click. On => arbs that clear ALL guardrails auto-execute; ones that don't still
# fall back to a manual approval card. Guardrails apply in BOTH modes.
AUTONOMOUS_MODE = _get_bool("AUTONOMOUS_MODE", False)
MIN_EDGE_AUTONOMOUS = _get_float("MIN_EDGE_AUTONOMOUS", 0.03)   # min net edge to auto-fire
DAILY_LOSS_STOP_USD = _get_float("DAILY_LOSS_STOP_USD", 500.0)  # halt after this much realized loss/day
APPROVAL_TIMEOUT_SEC = _get_int("APPROVAL_TIMEOUT_SEC", 300)  # auto-expire an unanswered card
SCAN_INTERVAL_SEC = _get_int("SCAN_INTERVAL_SEC", 60)         # detection loop cadence under the bot
# Ingest speed: fetch the discovered pairs' Kalshi order books concurrently (bounded) rather
# than one at a time, so a pass scales ~flat as more pairs are added instead of linearly.
# Kept safely under Kalshi's ~20 ops/sec read budget (the client token bucket still queues
# above this). ForecastEx/IBKR stays effectively serial (pacing) + uses a batch/TTL cache.
INGEST_KALSHI_CONCURRENCY = _get_int("INGEST_KALSHI_CONCURRENCY", 8)
# Short-lived in-memory cache (seconds) for ForecastEx order books, keyed by
# (symbol, strike, month, flip). Lets pairs that share a contract — and the verifier's
# same-pass double-look — reuse a just-fetched quote instead of re-handshaking the Gateway.
# Must stay well under the trade horizon so we never act on a stale price. 0 disables.
FORECASTEX_QUOTE_TTL_SEC = _get_float("FORECASTEX_QUOTE_TTL_SEC", 5.0)
# Cap the verifier double-look to the K highest-edge survivors per pass (0 = re-look all).
# The rest degrade to REVIEW (math-only), which is still alertable — this bounds per-pass
# re-fetch cost when a wide scan surfaces many candidates at once.
RELOOK_TOP_K = _get_int("RELOOK_TOP_K", 0)
# Ignore snapshots older than this in live detection, so a venue we've stopped
# ingesting (e.g. Polymarket with no API key) can't have stale quotes paired with
# live ones into a phantom arb. Set to 0 to disable (e.g. when scanning seed data).
SNAPSHOT_MAX_AGE_SEC = _get_int("SNAPSHOT_MAX_AGE_SEC", 600)
# Legacy coarse cap: suppress alerts for "arbs" with a gross edge above this. Default 0
# (DISABLED) — the verifier's implied-prob agreement / set-edge plausibility caps now reject
# data-mismatch phantoms with full context, so a blanket hard cut here would also silently
# drop genuine high-edge dislocations (which do occur on thin prediction-market books). Set
# >0 only if you want the old pre-verifier coarse cut back. Detected arbs are logged either way.
MAX_GROSS_EDGE_ALERT = _get_float("MAX_GROSS_EDGE_ALERT", 0.0)

# ---- Accuracy filter (verifier.py): "just math + double-looking" ----
# A detected arb only alerts if it passes BOTH a pure-math plausibility gate and a
# live double-look re-fetch. These knobs tune the math gate.
#
# ARB_MAX_PLAUSIBLE_EDGE: the two legs of a real arb price the SAME probability, so
#   their implied probabilities (p_yes and 1 - p_no) should nearly agree — i.e. the
#   gross edge should be small. A large gap means the legs aren't the same proposition
#   (mismatched strike / stale quote / crossed book). Reject above this. (0 disables.)
ARB_MAX_PLAUSIBLE_EDGE = _get_float("ARB_MAX_PLAUSIBLE_EDGE", 0.10)
# ARB_MIN_LEG_PRICE / ARB_MAX_LEG_PRICE: a leg quoted at ~0 or ~1 is almost always a
#   stale or illiquid print (the classic $0.02 phantom leg), not a real two-sided
#   market. Require each leg's price inside this band.
ARB_MIN_LEG_PRICE = _get_float("ARB_MIN_LEG_PRICE", 0.02)
ARB_MAX_LEG_PRICE = _get_float("ARB_MAX_LEG_PRICE", 0.98)
# ARB_MIN_DEPTH_CONTRACTS: both legs must show at least this much visible size, or the
#   "edge" isn't actually capturable. None/0 size always fails. 0 disables the check.
ARB_MIN_DEPTH_CONTRACTS = _get_float("ARB_MIN_DEPTH_CONTRACTS", 1.0)
# ARB_MAX_SAME_MARKET_ASK_SUM: a genuine two-sided market's yes_ask + no_ask is only
#   slightly above $1 (the bid-ask spread); asks always sum to >= 1. When the sum is far
#   ABOVE 1, the book is stale/illiquid and the synthesized ask (1 - opposite bid) isn't a
#   real tradeable price — pairing off it makes the bot reference a cost that won't match
#   the live market (the "dropdown shows different prices" symptom). Drop any single market
#   quoting BOTH sides above this sum before it can seed an arb. Raise it if it drops real
#   thin markets; 0 disables.
ARB_MAX_SAME_MARKET_ASK_SUM = _get_float("ARB_MAX_SAME_MARKET_ASK_SUM", 1.10)
# ARB_MAX_PLAUSIBLE_EDGE_MULTILEG: the multi-leg analogue of ARB_MAX_PLAUSIBLE_EDGE. A
#   multi-leg arb (a replicated range or a complete mutually-exclusive set) has no single
#   pair of implied probabilities to compare, so instead we cap the WHOLE-set edge: a real
#   complete-set edge is a few percent; a 30%+ "edge" across N legs is a stale/crossed book,
#   not money. Separately tunable from the 2-leg cap because an N-leg set's noise floor
#   differs (more legs => more room for one stale print to inflate the sum). 0 disables.
ARB_MAX_PLAUSIBLE_EDGE_MULTILEG = _get_float("ARB_MAX_PLAUSIBLE_EDGE_MULTILEG", 0.10)

# Double-look: before alerting, re-fetch each leg's live order book and recompute the
# edge from fresh, independent quotes. Only an arb that still holds on the re-look is
# "confirmed". Catches the stale-snapshot phantom that a single read can't.
DOUBLE_LOOK_ENABLED = _get_bool("DOUBLE_LOOK_ENABLED", True)
# Max allowed drift (in edge, as a fraction) between the original and re-fetched edge.
DOUBLE_LOOK_TOLERANCE = _get_float("DOUBLE_LOOK_TOLERANCE", 0.01)

# ---- Intra-Kalshi complete-set (Dutch-book) engine (complete_set.py) ----
# A Kalshi EVENT often groups a full mutually-exclusive, collectively-exhaustive set of
# outcomes (BTC price-bucket ladders, multi-candidate races). Exactly one resolves YES, so
# buying one YES of every outcome guarantees a $1 payout: if the summed YES asks are below
# $1 (minus per-leg fees + a slippage buffer) that gap is locked profit. This is a WITHIN-
# Kalshi arb that needs no second venue — it reaches crypto/elections ForecastEx never lists.
# DETECTION-ONLY like everything else: event_matcher.gate() blocks any trade (an N-leg set
# needs an N-market approved record, which won't exist), and EXECUTION_ENABLED stays false.
ENABLE_COMPLETE_SET = _get_bool("ENABLE_COMPLETE_SET", True)
# Kalshi series tickers to enumerate for complete-set scanning (comma-separated). Empty =>
# scan every open event (slower). BTC/ETH price ladders + election races live here.
COMPLETE_SET_SERIES = [t.strip() for t in _get(
    "COMPLETE_SET_SERIES",
    "KXBTCD,KXBTC,KXETHD,KXETH,KXBTCRANGE,KXETHRANGE",
).split(",") if t.strip()]
# Slippage cushion above the per-leg fees: an N-leg set is filled non-atomically (no basket
# order), so require the gross set edge to clear this much before it's worth surfacing.
COMPLETE_SET_BUFFER = _get_float("COMPLETE_SET_BUFFER", 0.01)
# Max nested markets to scan per complete-set event (a runaway ladder guard). 0 = no cap.
COMPLETE_SET_MAX_LEGS = _get_int("COMPLETE_SET_MAX_LEGS", 64)
# When COMPLETE_SET_SERIES is empty (scan-every-open-event mode), cap how many events one
# pass enumerates so a full-catalog sweep can't run unbounded. Non-MES events are cheap
# (skipped before any orderbook fetch); only genuine sets pay the per-leg fetch cost.
COMPLETE_SET_MAX_EVENTS = _get_int("COMPLETE_SET_MAX_EVENTS", 5000)
# Focus the complete-set scan on SHORT-DATED sets: skip any event whose earliest close is
# more than this many days out (checked BEFORE the per-leg orderbook fetch). Drops sports
# FUTURES (Super Bowl host, etc.) and keeps same-day games; pairs with the category filter
# below. 0 = no horizon. Raise it to expand into longer-dated sets.
COMPLETE_SET_MAX_DAYS = _get_float("COMPLETE_SET_MAX_DAYS", 0.0)
# Restrict the scan to these Kalshi event categories (comma-separated, exact names from the
# /events `category` field: Crypto, Sports, Elections, Economics, Politics, ...). This is
# what actually expresses "crypto + sports, not politics/macro" — the date horizon alone
# can't, since imminent primary races are ALSO short-dated. Empty = every category. Kalshi
# ignores a server-side category param, so this is filtered client-side per event.
COMPLETE_SET_CATEGORIES = [t.strip() for t in _get("COMPLETE_SET_CATEGORIES", "").split(",") if t.strip()]
# Two-tier scan: how often (seconds) to refresh the watchlist of short-dated sets by
# re-enumerating the catalog. The watchlist (what's expiring soon) changes slowly, so this
# runs infrequently; pricing those sets runs every pass. 15 min catches intraday listings
# (same-day games, next daily crypto ladder) without enumerating the whole catalog each pass.
COMPLETE_SET_DISCOVERY_SEC = _get_int("COMPLETE_SET_DISCOVERY_SEC", 900)
# Dynamic pricing cadence: each watched set is re-priced more often the closer it is to
# expiry (that's when fleeting arbs appear). 'days:seconds' tiers — e.g. a set closing within
# ~30 min (0.02d) is re-priced every 3s, within 6h (0.25d) every 10s, within a day every 30s,
# else every 2 min. Bounded by Kalshi's ~20 read/sec limit, so far/bulk sets are sipped to
# leave budget for the hot ones. Loop base tick = COMPLETE_SET_TICK_SEC (<= the fastest tier).
COMPLETE_SET_PRICE_TIERS = _parse_duration_tiers(
    _get("COMPLETE_SET_PRICE_TIERS", "0.02:3,0.25:10,1:30,inf:120"), tail=120.0)
COMPLETE_SET_TICK_SEC = _get_float("COMPLETE_SET_TICK_SEC", 3.0)


def price_interval_for(days_to_expiry: float | None) -> float:
    """Seconds between re-prices for a set this many days from expiry (nearer = faster).
    Undated sets get the slowest tier — no point spending budget on something dateless."""
    if days_to_expiry is None:
        return COMPLETE_SET_PRICE_TIERS[-1][1]
    for max_days, interval in COMPLETE_SET_PRICE_TIERS:
        if days_to_expiry <= max_days:
            return interval
    return COMPLETE_SET_PRICE_TIERS[-1][1]

# ---- Range-bucket replication (range_replication.py) ----
# A Kalshi 'between [lower, upper)' range bucket can't be hedged by a single ForecastEx
# leg, but its COMPLEMENT is two buy-only ladder legs (P@lower below + C@upper above). Buy
# the Kalshi bucket-YES + both complement legs and exactly one region always pays $1 — a
# 3-leg arb when the summed cost < $1. Lets the dense middle-of-ladder buckets (CPI bands,
# Fed bps) pair instead of being dropped. Needs ForecastEx to list BOTH boundary strikes
# (the scanner skips the pair when it doesn't). Detection-only like everything else.
ENABLE_RANGE_REPLICATION = _get_bool("ENABLE_RANGE_REPLICATION", True)

# Strike-matched pairing: ingest the discovered Kalshi-bucket <-> ForecastEx-strike
# plan (data/discovered_markets.json) instead of the stale whole-ladder event_map.
# This is what makes each alert's two legs the SAME proposition. Falls back to the
# event_map automatically when the discovery file is absent.
USE_DISCOVERED_PAIRS = _get_bool("USE_DISCOVERED_PAIRS", True)
DISCOVERED_PAIRS_PATH = PROJECT_ROOT / _get("DISCOVERED_PAIRS_PATH", "data/discovered_markets.json")

# alert_type -> channel routing. Execution outcomes land in #fills; arb detections,
# spec changes, and info/error land in #alerts. The #commands webhook is send-only
# and reserved for the future bidirectional bot, so nothing auto-routes there.
_FILLS_ALERT_TYPES = frozenset({"settled", "bailout", "unhedged"})

DATABASE_PATH = PROJECT_ROOT / _get("DATABASE_PATH", "data/predmarket.db")


def webhook_for(alert_type: str) -> str:
    """Return the webhook URL an alert of this type should post to."""
    if alert_type in _FILLS_ALERT_TYPES and DISCORD_WEBHOOK_FILLS:
        return DISCORD_WEBHOOK_FILLS
    return DISCORD_WEBHOOK_ALERTS or DISCORD_WEBHOOK_URL

# ---- Paths ----
APPROVED_PAIRS_DIR = PROJECT_ROOT / "safety" / "approved-pairs"
SPEC_SNAPSHOTS_DIR = PROJECT_ROOT / "safety" / "spec-snapshots"


def min_edge_for_bucket(tax_bucket: str) -> float:
    """Minimum gross edge floor for a given tax bucket (sizing rule 4, hedge-bailout.md)."""
    return MIN_EDGE_CROSS_BUCKET if tax_bucket == "cross_bucket" else MIN_EDGE_SINGLE_BUCKET


def tier_index_for(days_to_expiry: float | None) -> int:
    """Index of the DURATION_EDGE_TIERS bucket a market falls in (0 = nearest-term).

    Used to rank arbs near-term-first. Unknown expiry (None) sorts AFTER every dated
    tier, so a far-out/dateless arb never outranks a concrete near-term one.
    """
    if days_to_expiry is None:
        return len(DURATION_EDGE_TIERS)
    for i, (max_days, _floor) in enumerate(DURATION_EDGE_TIERS):
        if days_to_expiry <= max_days:
            return i
    return len(DURATION_EDGE_TIERS) - 1


def duration_floor(days_to_expiry: float | None) -> float:
    """The sliding min-net-edge floor for a market this many days from expiry.

    Unknown expiry falls back to the flat MIN_EDGE_SINGLE_BUCKET, so dateless events
    behave exactly as before this feature existed.
    """
    if days_to_expiry is None:
        return MIN_EDGE_SINGLE_BUCKET
    for max_days, floor in DURATION_EDGE_TIERS:
        if days_to_expiry <= max_days:
            return floor
    return DURATION_EDGE_TIERS[-1][1]


def min_edge_for(tax_bucket: str, days_to_expiry: float | None) -> float:
    """Effective min net edge for an arb this many days from expiry.

    For a single-bucket arb the duration tier IS the floor — it deliberately drops BELOW
    the flat MIN_EDGE_SINGLE_BUCKET for near-term markets (so a small short-dated edge is
    allowed) and rises well above it far out. A cross-bucket (sportsbook) arb keeps its
    higher MIN_EDGE_CROSS_BUCKET premium as a hard minimum on top of the duration tier.
    """
    floor = duration_floor(days_to_expiry)
    if tax_bucket == "cross_bucket":
        return max(floor, MIN_EDGE_CROSS_BUCKET)
    return floor


def cross_bucket_allowed(gross_edge: float) -> bool:
    """Whether cross-bucket auto-execute is permitted at this edge under OPERATOR_TAX_MODE.

    See memory/default-tax-strategy.md. Default single_only blocks all cross-bucket.
    """
    if OPERATOR_TAX_MODE == "cross_ok_2pct_floor":
        return gross_edge >= 0.02
    if OPERATOR_TAX_MODE == "cross_ok_3pct_floor":
        return gross_edge >= 0.03
    return False  # single_only (default)


def missing_required() -> list[str]:
    """Required env for the *current* mode. Detection-only needs almost nothing."""
    missing = []
    if not DISCORD_WEBHOOK_ALERTS:
        missing.append("DISCORD_WEBHOOK_ALERTS")
    if EXECUTION_ENABLED:
        if not KALSHI_API_KEY_ID:
            missing.append("KALSHI_API_KEY_ID")
    return missing


def config_summary() -> dict:
    return {
        "tax_mode": OPERATOR_TAX_MODE,
        "state": OPERATOR_STATE,
        "execution_enabled": EXECUTION_ENABLED,
        "kalshi_env": KALSHI_ENV,
        "max_stake_usd": MAX_STAKE_USD,
        "bankroll_usd": BANKROLL_USD,
    }
