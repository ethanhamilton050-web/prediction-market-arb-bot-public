"""Auto-discovery of tradeable events from Kalshi (prod), with ForecastEx matches.

Replaces the hand-maintained data/event_map.json, which went stale (its tickers —
KXFEDDECISION-26JUL, controlh-2026 … — 404 on prod) and structurally can't model
Kalshi's real markets: a single real-world event (event_ticker, e.g. KXCPIYOY-26JUL)
is a LADDER of per-threshold binary markets (KXCPIYOY-26JUL-T5.0, -T4.9, …), each its
own YES/NO. The old map assumed one ticker per event, which is why detection paired
unrelated strikes into phantom arbs.

What this does
--------------
1. List open Kalshi markets across a set of econ/political series (prod).
2. Group them by `event_ticker` into KalshiEvent ladders, capturing each bucket's
   strike (floor/cap/type) + best YES/NO ask so the scanner can later match a bucket
   to the equivalent ForecastEx strike.
3. Suggest the ForecastEx counterpart for each event by keyword (the ForecastEx
   catalog is small and known; matching that side is the binding constraint).

The PURE helpers (parse_market, group_by_event, series_of, suggest_forecastex) take
plain dicts and are unit-tested without a network. `discover_kalshi` is the live
async fetch. Discovery only PROPOSES events; trading still requires an approved-pair
record (event_matcher.gate) — nothing here authorizes a trade.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import boundaries
import config

# Kalshi series worth scanning for cross-venue (ForecastEx) pairs. Extend freely;
# series with no ForecastEx counterpart simply yield suggested_forecastex=None.
DEFAULT_SERIES = [
    "KXFEDDECISION",  # Fed rate decision (ladder of bps buckets)
    "KXCPIYOY",       # CPI YoY (ladder of % thresholds)
    "KXHOUSE",        # House control
    "KXSENATE",       # Senate control
    "KXU3",           # Unemployment rate
    "KXGDP",          # GDP
    "KXPAYROLLS",     # Nonfarm payrolls
    # Added for wider guaranteed coverage. KALSHI_DISCOVER_ALL already scans the whole
    # open catalog; these just ensure these series are seen even if the full-catalog cap
    # is hit. Tickers are best-effort — a non-existent series is skipped, not fatal
    # (discover_kalshi swallows a failing series).
    "KXICSA",         # Initial jobless claims
    "KXRECSS",        # US recession
    "KXPRESAPPROVE",  # Presidential approval
    "KXWTI",          # WTI crude oil
    "KXGAS",          # US gas price
    "KX10YYIELD",     # 10Y treasury yield
]

# ForecastEx catalog (symbol -> match keywords). The ForecastEx product set is small
# and stable; confirmed symbols come from event_map notes / connect_test.py runs.
# A Kalshi event matches a ForecastEx symbol when its title contains all the symbol's
# keywords (lowercased). Add rows here as ForecastEx products are confirmed.
FORECASTEX_CATALOG = {
    # CONFIRMED (live CPIY/Fed runs + event_map notes):
    "FFDEC": ["fed", "rate"],          # Fed Decision
    "CPIY": ["cpi", "inflation"],      # US CPI Yearly
    "HORC": ["house", "control"],      # US House Control
    "SENM": ["senate"],                # US Senate Majority
    # CANDIDATE / UNCONFIRMED — symbols below are best-guess matches. They are SAFE to
    # list: resolve_yes_no()/verify_pairs.py emit nothing when a symbol or strike doesn't
    # actually resolve on the live Gateway, so a wrong guess simply produces no pair. When
    # FORECASTEX_AUTODISCOVER is on, live enumeration fills in real symbols this list
    # misses. Confirm a row (move it up) once a live run shows a strike match.
    "UNR": ["unemployment", "rate"],       # UNCONFIRMED (NFP had no clean FX product)
    "GDP": ["gdp"],                        # UNCONFIRMED — US GDP growth
    "JOBL": ["jobless", "claims"],         # UNCONFIRMED — initial jobless claims
    "RECS": ["recession"],                 # UNCONFIRMED — US recession
    "PAPP": ["president", "approval"],     # UNCONFIRMED — presidential approval
    "WTI": ["oil"],                        # UNCONFIRMED — crude oil / WTI
    "GAS": ["gas"],                        # UNCONFIRMED — gasoline price
    "T10Y": ["treasury", "yield"],         # UNCONFIRMED — 10Y treasury yield
    "DEBT": ["debt", "ceiling"],           # UNCONFIRMED — debt ceiling
    # EQUITY INDEX — ForecastEx's 2026 markets page lists US 500 (E-mini S&P 500), US Tech
    # 100 (Nasdaq-100), US 30 (Dow). Symbols are best-guess; a live discover_symbols /
    # verify_pairs run confirms the real FORECASTX symbol (autodiscover fills it in). These
    # let Kalshi S&P/Nasdaq/Dow threshold markets pair cross-venue — broad NEW variety that
    # has nothing to do with government data.
    "FES": ["s&p"],                        # US 500 / E-mini S&P 500
    "USTECH100": ["nasdaq"],               # US Tech 100 / Nasdaq-100
    "USDOW": ["dow"],                      # US 30 / Dow
    # CRYPTO — UNCONFIRMED. The operator sees crypto on the IBKR/ForecastEx screen; IF those
    # are native FORECASTX contracts these rows pair them with Kalshi's BTC/ETH markets. If
    # they're only Kalshi shown through the IBKR portal, they resolve to nothing here (safe,
    # like every other unconfirmed row) and the intra-Kalshi complete_set engine covers them
    # instead. Run probe_forecastex.py on the host to confirm the real symbol / settle this.
    "BTC": ["bitcoin"],                    # UNCONFIRMED — Bitcoin price
    "ETH": ["ethereum"],                   # UNCONFIRMED — Ethereum price
}


@dataclass
class KalshiBucket:
    ticker: str
    event_ticker: str
    series_ticker: str
    title: str
    sub_title: str               # yes_sub_title, e.g. "Above 5.0%"
    strike_type: str             # greater | less | between | unknown
    floor_strike: float | None
    cap_strike: float | None
    yes_ask: float | None        # best YES ask in dollars
    no_ask: float | None         # best NO ask in dollars
    status: str
    close_time: str | None = None  # ISO-8601 market close; drives the duration-aware edge floor


@dataclass
class KalshiEvent:
    event_ticker: str
    series_ticker: str
    title: str
    buckets: list[KalshiBucket] = field(default_factory=list)
    suggested_forecastex: str | None = None


def series_of(ticker: str) -> str:
    """Series ticker is the segment before the first '-' (KXCPIYOY-26JUL-T5.0 -> KXCPIYOY)."""
    return ticker.split("-", 1)[0]


_MONTH_ABBR = {
    "JAN": "01", "FEB": "02", "MAR": "03", "APR": "04", "MAY": "05", "JUN": "06",
    "JUL": "07", "AUG": "08", "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12",
}


def forecastex_month_of(ticker: str) -> str | None:
    """ForecastEx reference-month token (MMYY) from a Kalshi event ticker, or None (pure).

    Kalshi dates a monthly event in its ticker as YYMON (KXCPIYOY-26AUG -> '26AUG',
    KXFEDDECISION-26JUL -> '26JUL'). ForecastEx encodes the same reference month as the
    MMYY token in a leg's localSymbol (CPIY_0826_3.0_YES = Aug 2026). This converts the
    former to the latter ('26AUG' -> '0826') so the resolver can pin the right month and
    stop pairing a Kalshi Aug bucket against ForecastEx's Dec contract at the same strike.
    Returns None when no YYMON segment is present (binary events like House/Senate control
    have a single expiry and need no month filter).
    """
    for seg in ticker.split("-"):
        if len(seg) == 5 and seg[:2].isdigit() and seg[2:].upper() in _MONTH_ABBR:
            return _MONTH_ABBR[seg[2:].upper()] + seg[:2]
    return None


def _f(value) -> float | None:
    """Best-effort float; '' / None / bad -> None."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_market(m: dict) -> KalshiBucket:
    """Normalize a Kalshi /markets entry into a KalshiBucket (pure)."""
    ticker = m.get("ticker", "")
    event_ticker = m.get("event_ticker") or ticker.rsplit("-", 1)[0]
    return KalshiBucket(
        ticker=ticker,
        event_ticker=event_ticker,
        series_ticker=m.get("series_ticker") or series_of(ticker),
        title=m.get("title", ""),
        sub_title=m.get("yes_sub_title") or m.get("subtitle") or "",
        strike_type=m.get("strike_type") or "unknown",
        floor_strike=_f(m.get("floor_strike")),
        cap_strike=_f(m.get("cap_strike")),
        yes_ask=_f(m.get("yes_ask_dollars")),
        no_ask=_f(m.get("no_ask_dollars")),
        status=m.get("status", ""),
        # Kalshi /markets returns close_time (ISO-8601); fall back to the expiration
        # fields if a series omits it. None when the payload carries no timestamp.
        close_time=(m.get("close_time") or m.get("expected_expiration_time")
                    or m.get("expiration_time") or None),
    )


def suggest_forecastex(title: str, catalog: dict | None = None) -> str | None:
    """Suggest a ForecastEx symbol whose keywords all appear in the event title."""
    catalog = catalog if catalog is not None else FORECASTEX_CATALOG
    low = title.lower()
    best = None
    for symbol, keywords in catalog.items():
        if keywords and all(kw in low for kw in keywords):
            # Prefer the most specific match (most keywords); break ties on symbol name
            # so the result is deterministic regardless of catalog/dict order (two
            # symbols can share a keyword, e.g. "rate" in both FFDEC and UNR).
            if best is None or len(keywords) > best[1] or (
                    len(keywords) == best[1] and symbol < best[0]):
                best = (symbol, len(keywords))
    return best[0] if best else None


# Generic tokens that carry no matching signal — too common to distinguish one
# ForecastEx product from another. Kept deliberately small; over-stripping risks an
# empty keyword set (which would match every event), so build_forecastex_catalog drops
# any auto-derived entry that ends up empty.
_KEYWORD_STOPWORDS = frozenset({
    "the", "and", "for", "of", "to", "in", "on", "us", "usa", "united", "states",
    "index", "monthly", "yearly", "annual", "report", "data", "value", "level",
    "above", "below", "over", "under", "vs",
})


def keywords_from_description(text: str, *, max_keywords: int = 4) -> list[str]:
    """Derive lowercase match keywords from a ForecastEx product description (pure).

    Lets auto-discovered products become matchable without hand-editing the catalog:
    tokenize on non-alphanumerics, lowercase, drop short tokens (< 3 chars) and generic
    stopwords, and keep up to `max_keywords` distinct tokens in first-seen order.
    Returns [] when nothing meaningful remains — the caller then SKIPS the product
    rather than registering an empty keyword set that would match every event.
    """
    import re
    out: list[str] = []
    for tok in re.split(r"[^a-z0-9]+", (text or "").lower()):
        if len(tok) < 3 or tok in _KEYWORD_STOPWORDS:
            continue
        if tok not in out:
            out.append(tok)
        if len(out) >= max_keywords:
            break
    return out


def build_forecastex_catalog(products, curated: dict | None = None) -> dict:
    """Merge auto-discovered ForecastEx products into the curated keyword catalog (pure).

    Curated entries are AUTHORITATIVE — their hand-tuned keywords always win, so
    enabling auto-discovery can never loosen or break an existing, verified pairing.
    Auto-discovered products only ADD symbols the curated catalog doesn't already
    cover, with keywords derived from their description (falling back to the symbol
    itself). A product whose description yields no usable keywords is skipped. Returns
    symbol -> keywords.
    """
    curated = dict(FORECASTEX_CATALOG if curated is None else curated)
    out = dict(curated)
    for p in products or []:
        sym = (p.get("symbol") or "").strip()
        if not sym or sym in out:
            continue
        kws = keywords_from_description(p.get("description") or sym)
        if kws:
            out[sym] = kws
    return out


async def discover_forecastex_catalog(fx_client, *, search_terms: list[str] | None = None,
                                      curated: dict | None = None) -> dict:
    """Live: enumerate ForecastEx products and merge them into the keyword catalog.

    Returns the curated catalog UNCHANGED when the client yields nothing (Gateway down,
    no market-data subscription, or enumeration error) — so discovery degrades to
    exactly its prior behaviour instead of failing. Logs which symbols auto-discovery
    added so the operator can promote good ones into FORECASTEX_CATALOG with tuned
    keywords.
    """
    base = dict(FORECASTEX_CATALOG if curated is None else curated)
    try:
        products = await fx_client.discover_symbols(search_terms=search_terms)
    except Exception as e:  # noqa: BLE001 — fall back to curated; never abort discovery
        print(f"discover_forecastex_catalog: enumeration failed: {type(e).__name__}: {e}")
        return base
    catalog = build_forecastex_catalog(products, curated=base)
    added = sorted(set(catalog) - set(base))
    if added:
        print(f"ForecastEx auto-discovery added {len(added)} symbol(s) to the catalog: "
              f"{', '.join(added)}")
    return catalog


def group_by_event(markets: list[dict], catalog: dict | None = None) -> list[KalshiEvent]:
    """Group raw Kalshi market dicts into KalshiEvent ladders (pure)."""
    events: dict[str, KalshiEvent] = {}
    for m in markets:
        b = parse_market(m)
        ev = events.get(b.event_ticker)
        if ev is None:
            ev = KalshiEvent(event_ticker=b.event_ticker, series_ticker=b.series_ticker,
                             title=b.title)
            events[b.event_ticker] = ev
        ev.buckets.append(b)
    for ev in events.values():
        ev.buckets.sort(key=lambda x: (x.floor_strike if x.floor_strike is not None else 0, x.ticker))
        ev.suggested_forecastex = suggest_forecastex(ev.title, catalog)
    return sorted(events.values(), key=lambda e: e.event_ticker)


@dataclass
class PairCandidate:
    """A concrete, strike-matched cross-venue pairing proposal (not yet authorized)."""
    canonical_event: str
    kalshi_ticker: str
    forecastex_symbol: str
    forecastex_strike: float
    strike_type: str
    kalshi_yes_ask: float | None
    kalshi_no_ask: float | None
    forecastex_month: str | None = None   # MMYY reference-month token; pins the FX expiry
    close_time: str | None = None         # ISO-8601 Kalshi close; drives the duration floor
    fx_side: str = "same"                 # 'same' (Above) | 'flip' (Below); see build_pair_plan
    # Pairing shape. 'single_leg' is the proven 1-bucket <-> 1-strike pair. 'range_replication'
    # is a Kalshi 'between' bucket hedged by TWO ForecastEx ladder legs (P@lower + C@upper);
    # lower/upper carry the bucket bounds for that 3-leg build.
    pair_kind: str = "single_leg"
    lower_strike: float | None = None
    upper_strike: float | None = None

    def as_dict(self) -> dict:
        return {
            "canonical_event": self.canonical_event,
            "kalshi_ticker": self.kalshi_ticker,
            "forecastex_symbol": self.forecastex_symbol,
            "forecastex_strike": self.forecastex_strike,
            "strike_type": self.strike_type,
            "kalshi_yes_ask": self.kalshi_yes_ask,
            "kalshi_no_ask": self.kalshi_no_ask,
            "forecastex_month": self.forecastex_month,
            "close_time": self.close_time,
            "fx_side": self.fx_side,
            "pair_kind": self.pair_kind,
            "lower_strike": self.lower_strike,
            "upper_strike": self.upper_strike,
        }


def build_pair_plan(events: list[KalshiEvent]) -> list[PairCandidate]:
    """Turn discovered Kalshi ladders into concrete strike-matched pair candidates.

    Emits a candidate only when the event has a suggested ForecastEx symbol and a
    bucket carries a usable threshold strike. Two bucket shapes are paired:

      * 'Above X' (strike_type 'greater', floor_strike): Kalshi YES = "above X" aligns
        directly with ForecastEx C ("above X") — fx_side='same'. The historical, proven
        shape.
      * 'Below X' (strike_type 'less', cap_strike): Kalshi YES = "below X" is the SAME
        proposition as ForecastEx P ("below X"), so the ForecastEx legs must be
        side-FLIPPED (YES<->NO) to form a real cross-venue hedge — fx_side='flip'. The
        flip is carried on the leg's fx_market_id so ingest AND the verifier's re-look
        resolve identically (forecastex_api.get_orderbook(..., flip=True)).

    'between' buckets are skipped: a range needs a call-spread of two ForecastEx legs,
    which ForecastEx (buy-only, no shorting) can't replicate — deferred.

    SAFETY: a 'flip' (Below) pair is a NEW pairing shape. It is surfaced for DETECTION
    only; event_matcher.gate() still blocks any live trade until the pair passes
    safety/market-pairing-procedure.md. place_order() does not yet flip its side mapping.
    """
    out: list[PairCandidate] = []
    for ev in events:
        if not ev.suggested_forecastex:
            continue
        # Drop a cross-venue pair whose two sides settle on DIFFERENT underlyings — the
        # Fed trap, where Kalshi reads the target-range UPPER BOUND and ForecastEx reads
        # the MIDPOINT, so the same strike number is a different real threshold and the
        # legs can never hedge. Unknown conventions are NOT dropped here (returns False);
        # the verifier still downgrades those to REVIEW so nothing unverified auto-CONFIRMS.
        if boundaries.plan_pair_incompatible(ev.series_ticker, ev.suggested_forecastex):
            continue
        month = forecastex_month_of(ev.event_ticker)
        for b in ev.buckets:
            if b.strike_type == "greater" and b.floor_strike is not None:
                strike, fx_side = b.floor_strike, "same"
            elif b.strike_type == "less" and b.cap_strike is not None:
                strike, fx_side = b.cap_strike, "flip"
            elif (config.ENABLE_RANGE_REPLICATION and b.strike_type == "between"
                  and b.floor_strike is not None and b.cap_strike is not None):
                # 'between [lower, upper)' range bucket -> a 3-leg buy-only replication
                # (Kalshi bucket-YES + ForecastEx P@lower + C@upper). The scanner builds
                # the hedge; it skips the pair if ForecastEx lacks either boundary strike.
                sub = b.sub_title or f"{b.floor_strike}-{b.cap_strike}"
                out.append(PairCandidate(
                    canonical_event=f"{ev.event_ticker} — {sub}",
                    kalshi_ticker=b.ticker,
                    forecastex_symbol=ev.suggested_forecastex,
                    forecastex_strike=b.floor_strike,   # primary; both bounds carried below
                    strike_type="between",
                    kalshi_yes_ask=b.yes_ask,
                    kalshi_no_ask=b.no_ask,
                    forecastex_month=month,
                    close_time=b.close_time,
                    fx_side="same",
                    pair_kind="range_replication",
                    lower_strike=b.floor_strike,
                    upper_strike=b.cap_strike,
                ))
                continue
            else:
                continue  # unknown / missing strike (or range replication disabled)
            sub = b.sub_title or f"{strike}"
            out.append(PairCandidate(
                canonical_event=f"{ev.event_ticker} — {sub}",
                kalshi_ticker=b.ticker,
                forecastex_symbol=ev.suggested_forecastex,
                forecastex_strike=strike,
                strike_type=b.strike_type,
                kalshi_yes_ask=b.yes_ask,
                kalshi_no_ask=b.no_ask,
                forecastex_month=month,
                close_time=b.close_time,
                fx_side=fx_side,
            ))
    return out


async def discover_kalshi(client, series_tickers: list[str] | None = None, *,
                          status: str = "open", per_series_limit: int = 200,
                          pause_sec: float = 0.2, catalog: dict | None = None) -> list[KalshiEvent]:
    """Fetch open markets for each series and group them into KalshiEvent ladders.

    client: an entered KalshiClient (env='prod' for the real markets).
    Paginates each series via the API cursor. A failing series is skipped, not fatal.
    """
    series_tickers = series_tickers if series_tickers is not None else DEFAULT_SERIES
    raw: list[dict] = []
    for series in series_tickers:
        cursor = None
        fetched = 0
        while fetched < per_series_limit:
            try:
                page = await client.list_markets(
                    limit=min(1000, per_series_limit - fetched), status=status,
                    series_ticker=series, cursor=cursor,
                )
            except Exception as e:  # noqa: BLE001 — one bad series shouldn't abort discovery
                print(f"discover: series {series} failed: {type(e).__name__}: {e}")
                break
            markets = page.get("markets", [])
            raw.extend(markets)
            fetched += len(markets)
            cursor = page.get("cursor")
            # Was a latent bug: the cursor was read but never passed back, so only
            # the first page of each series was ever fetched. Now threaded above.
            # Hard-stop on the per-series cap too (the API may overshoot `limit`).
            if fetched >= per_series_limit or not markets or not cursor:
                break
            await asyncio.sleep(pause_sec)  # be gentle on the rate limiter
        await asyncio.sleep(pause_sec)
    return group_by_event(raw, catalog)


async def discover_all_open(client, *, status: str = "open", max_markets: int = 20000,
                            page_limit: int = 1000, pause_sec: float = 0.2,
                            catalog: dict | None = None) -> list[KalshiEvent]:
    """Fetch EVERY open Kalshi market (no series filter) and group into ladders.

    This is the "see all of Kalshi" path: instead of the hand-picked DEFAULT_SERIES,
    it pages the whole open catalog via the API cursor, so discovery covers every
    category Kalshi lists (politics, econ, climate, crypto, …), not just the few
    that already have a ForecastEx counterpart. build_pair_plan still only emits
    *pairable* candidates (ForecastEx match + 'Above X' strike), so widening what we
    SEE never widens what we trade — it just stops the catalog from being the blocker
    as the ForecastEx/second-venue side grows.

    max_markets bounds a runaway pull (Kalshi lists thousands of markets); reaching it
    is logged so coverage is never silently truncated.
    """
    raw: list[dict] = []
    cursor = None
    while len(raw) < max_markets:
        page = await client.list_markets(
            limit=min(page_limit, max_markets - len(raw)), status=status, cursor=cursor,
        )
        markets = page.get("markets", [])
        raw.extend(markets)
        cursor = page.get("cursor")
        if len(raw) >= max_markets:
            # Hard cap: a page can return more than we asked for; never exceed it.
            if cursor:
                print(f"discover_all_open: hit max_markets={max_markets} with more pages "
                      f"left — raise KALSHI_DISCOVER_MAX_MARKETS to cover the rest.")
            raw = raw[:max_markets]
            break
        if not markets or not cursor:
            break
        await asyncio.sleep(pause_sec)
    return group_by_event(raw, catalog)


def _merge_events(*event_lists: list[KalshiEvent]) -> list[KalshiEvent]:
    """Union KalshiEvent lists by event_ticker (dedupe buckets by ticker).

    Earlier lists win on identity; later lists only contribute new events/buckets and
    fill in a missing ForecastEx suggestion.
    """
    by_ticker: dict[str, KalshiEvent] = {}
    for events in event_lists:
        for ev in events:
            cur = by_ticker.get(ev.event_ticker)
            if cur is None:
                by_ticker[ev.event_ticker] = ev
                continue
            seen = {b.ticker for b in cur.buckets}
            for b in ev.buckets:
                if b.ticker not in seen:
                    cur.buckets.append(b)
                    seen.add(b.ticker)
            if not cur.suggested_forecastex and ev.suggested_forecastex:
                cur.suggested_forecastex = ev.suggested_forecastex
    return sorted(by_ticker.values(), key=lambda e: e.event_ticker)


async def discover(client, *, catalog: dict | None = None) -> list[KalshiEvent]:
    """The discovery the live bot + verify_pairs use.

    ALWAYS scans the ForecastEx-matchable series (DEFAULT_SERIES) so pairing never
    breaks. When config.KALSHI_DISCOVER_ALL is set it ALSO scans the whole open
    catalog (for visibility + to catch matches outside the shortlist), merged so
    Kalshi's huge sports catalog can never crowd the matchable econ/political ladders
    out of the cap. (A flat all-markets scan alone returned 16k events but 0 pairable
    candidates — the sports ladders ate the cap before CPI/Fed/House/Senate.)

    `catalog` overrides the ForecastEx keyword catalog used to suggest counterparts —
    pass the output of discover_forecastex_catalog() to match Kalshi against the live
    ForecastEx product set, or None to use the curated FORECASTEX_CATALOG. Widening
    the catalog widens what we SEE as matchable; build_pair_plan + verifier still gate
    what actually pairs/alerts.
    """
    series_events = await discover_kalshi(client, catalog=catalog)
    if not config.KALSHI_DISCOVER_ALL:
        return series_events
    all_events = await discover_all_open(
        client, max_markets=config.KALSHI_DISCOVER_MAX_MARKETS, catalog=catalog)
    return _merge_events(series_events, all_events)


async def resolve_catalog(forecastex_client=None) -> dict | None:
    """Pick the ForecastEx catalog for a discovery run (curated, or live-augmented).

    Returns None (→ discover() uses the curated FORECASTEX_CATALOG) unless
    config.FORECASTEX_AUTODISCOVER is on AND a live ForecastEx client is supplied, in
    which case it enumerates the live catalog and returns the curated∪discovered union.
    Centralizes the decision so verify_pairs, the live bot, and _demo stay consistent.
    """
    if not (config.FORECASTEX_AUTODISCOVER and forecastex_client is not None):
        return None
    return await discover_forecastex_catalog(
        forecastex_client, search_terms=config.FORECASTEX_SEARCH_TERMS)


ARTIFACT_PATH = config.PROJECT_ROOT / "data" / "discovered_markets.json"


def _write_artifact(events: list[KalshiEvent], plan: list[PairCandidate], path=ARTIFACT_PATH) -> None:
    import json
    total_markets = sum(len(ev.buckets) for ev in events)
    matched = [ev for ev in events if ev.suggested_forecastex]
    payload = {
        # Record that we scanned the whole catalog without persisting every raw event:
        # the full open catalog is ~16k events / 20MB of mostly-sports the bot can't
        # arb. We keep the totals here and only persist the ForecastEx-matched ladders.
        "catalog": {
            "total_events_seen": len(events),
            "total_markets_seen": total_markets,
            "forecastex_matched_events": len(matched),
        },
        "events": [
            {"event_ticker": ev.event_ticker, "series_ticker": ev.series_ticker,
             "title": ev.title, "suggested_forecastex": ev.suggested_forecastex,
             "buckets": [b.__dict__ for b in ev.buckets]}
            for ev in matched
        ],
        "pair_plan": [c.as_dict() for c in plan],
    }
    # Write atomically: dump to a sibling temp file then os.replace() onto the target,
    # so an interrupted write never leaves a half-written (corrupt) artifact that a
    # reader (ingest.pairs_from_discovery) would choke on.
    import os
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


async def _demo(write: bool = True) -> None:
    """Live discovery against prod: print events + pair plan, and write the artifact.

    Uses the full open-catalog scan when config.KALSHI_DISCOVER_ALL is set (the
    "see all of Kalshi" mode), else the hand-picked DEFAULT_SERIES.
    """
    from kalshi_api import KalshiClient
    mode = "ALL open markets + matchable series" if config.KALSHI_DISCOVER_ALL else f"{len(DEFAULT_SERIES)} hand-picked series"
    print(f"scanning {mode}…")
    # Open ForecastEx (host-only) to enumerate the live catalog when autodiscover is on;
    # falls back to the curated catalog if the Gateway is unreachable.
    fx = None
    if config.FORECASTEX_AUTODISCOVER and config.FORECASTEX_ENABLED:
        try:
            from forecastex_api import ForecastExClient
            fx = await ForecastExClient().__aenter__()
        except Exception as e:  # noqa: BLE001 — curated fallback
            print(f"ForecastEx Gateway unavailable ({type(e).__name__}: {e}); using curated catalog.")
    try:
        catalog = await resolve_catalog(fx)
        async with KalshiClient(env="prod") as kc:
            events = await discover(kc, catalog=catalog)
    finally:
        if fx is not None:
            await fx.__aexit__(None, None, None)
    plan = build_pair_plan(events)
    matched = [ev for ev in events if ev.suggested_forecastex]
    print(f"discovered {len(events)} event ladder(s); {len(matched)} match a ForecastEx product; "
          f"{len(plan)} strike-matched pair candidate(s).\n")
    # Only print the matchable ladders (the full catalog can be 16k events).
    for ev in matched:
        print(f"  {ev.event_ticker} ({len(ev.buckets)} buckets) -> ForecastEx:{ev.suggested_forecastex}  | {ev.title[:55]}")
    print("\nSample pair candidates (Kalshi bucket <-> ForecastEx strike):")
    for c in plan[:8]:
        print(f"  {c.canonical_event[:40]:40} k={c.kalshi_ticker:24} fx={c.forecastex_symbol}@{c.forecastex_strike}")
    if write:
        _write_artifact(events, plan)
        print(f"\nwrote {len(plan)} candidates + {len(matched)} matched ladders "
              f"(of {len(events)} total events seen) to {ARTIFACT_PATH}")


if __name__ == "__main__":
    asyncio.run(_demo())
