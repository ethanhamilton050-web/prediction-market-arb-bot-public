"""Intra-Kalshi complete-set (Dutch-book) arb detector.

THE INSIGHT
-----------
A Kalshi EVENT often lists a full mutually-exclusive, collectively-exhaustive set of
outcomes: a BTC price-bucket ladder ("< $90k", "$90-95k", ..., "> $110k"), or a
multi-candidate race (one binary per candidate). EXACTLY ONE outcome resolves YES. So
buying one YES contract of every outcome guarantees a $1 payout no matter which wins, for
a total cost equal to the SUM of the per-outcome YES asks. If that sum is below $1 (after
the per-leg Kalshi fees and a slippage buffer), the difference is locked, risk-free profit
— an arbitrage that lives entirely WITHIN Kalshi.

WHY THIS MATTERS HERE
---------------------
The cross-venue scanner (arb_scanner.find_binary_arb) can only arb a market that ALSO
exists on ForecastEx, and ForecastEx lists almost nothing but macro/econ. This engine
needs no second venue, so it reaches the categories the operator actually wants — crypto
price ladders and multi-candidate elections — which Kalshi lists in abundance.

WHY IT'S SAFE TO ADD
--------------------
Detection-only, like the rest of the bot. The legs of one event share an event_ticker (no
fuzzy matching, so no phantom pairing), and a set only surfaces when it is genuinely
complete (the event reports mutually_exclusive AND every nested market priced). The
verifier's multi-leg branch re-prices the whole set on an independent re-look, and the
math gate's per-leg price band kills the thin "sub-$1 set" that is really stale near-zero
legs. event_matcher.gate() still blocks any trade (an N-leg set has no approved record),
and EXECUTION_ENABLED stays false. NOTE: Kalshi has no atomic basket order, so live
execution of an N-leg set needs partial-fill protection that is explicitly out of scope
here — the alert flags the set as non-atomic.

The PURE core (build_complete_set_arb) takes plain numbers and is unit-tested with no
network; scan_complete_sets is the live async fetch.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime

import arb_scanner
import config
import fees


@dataclass(frozen=True)
class SetLeg:
    """One outcome of a mutually-exclusive set and its best YES ask (the buy cost)."""
    market_id: str          # the Kalshi leg ticker
    yes_ask: float          # probability-dollars (0..1); cost to BUY this outcome's YES
    size: float | None      # contracts available at that ask (None = unknown)


def build_complete_set_arb(
    *,
    event_ticker: str,
    canonical_event: str,
    legs: list[SetLeg],
    days_to_expiry: float | None = None,
    total_stake: float | None = None,
    buffer: float | None = None,
    mutually_exclusive: bool = True,
    expected_n: int | None = None,
) -> arb_scanner.BinaryArb | None:
    """Build a complete-set arb (pure). Returns None when there's no real, complete edge.

    Emits an arb only when the set is genuinely arbitrageable:
      * the event is mutually_exclusive (one and only one outcome pays),
      * the set is COMPLETE — every expected outcome priced (a missing leg breaks the $1
        guarantee, so we refuse rather than surface a partial set),
      * Σ(yes_ask) < 1, i.e. a positive gross set edge, and
      * that gross edge clears the slippage `buffer` (the set fills non-atomically).
    The duration-aware net-edge floor is REPORTED on `meets_floor` (like find_binary_arb),
    not filtered here, so detection-only weeks can still log sub-floor near-misses.
    """
    if not mutually_exclusive:
        return None
    if len(legs) < 2:
        return None
    # Completeness: refuse a set that's missing an outcome (the $1 guarantee needs all of
    # them). A leg with no priceable YES ask must have been dropped upstream, so a short
    # count here means the set is incomplete.
    if expected_n is not None and len(legs) != expected_n:
        return None
    if any(leg.yes_ask is None for leg in legs):
        return None

    cost = sum(leg.yes_ask for leg in legs)
    gross_edge = 1.0 - cost
    if gross_edge <= 0:
        return None
    buffer = config.COMPLETE_SET_BUFFER if buffer is None else buffer
    if gross_edge <= buffer:
        return None  # edge entirely inside the non-atomic-fill slippage cushion

    stake = total_stake if total_stake is not None else config.MAX_STAKE_USD

    # Sizing rule 1 (hedge-bailout.md), generalized: a "set" is one contract of EVERY leg,
    # so the whole set is bounded by the THINNEST leg's depth. Never take more than 50% of
    # it. Unknown sizes fall back to a stake-derived cap.
    sizes = [leg.size for leg in legs if leg.size]
    if sizes:
        max_contracts = 0.5 * min(sizes)
    else:
        max_contracts = stake / cost if cost > 0 else 0.0
    want_contracts = min(max_contracts, stake / cost) if cost > 0 else 0.0
    want_contracts = max(want_contracts, 0.0)

    # Each set costs `cost` dollars and pays exactly $1 (one outcome wins). Fees are per
    # Kalshi leg — fees.net_edge already sums over an arbitrary legs list.
    actual_stake = want_contracts * cost
    gross_payout = want_contracts * 1.0
    fee_legs = [{"platform": "kalshi", "contracts": want_contracts, "price": leg.yes_ask}
                for leg in legs]
    net = fees.net_edge(fee_legs, actual_stake or stake,
                        gross_payout if actual_stake else stake / cost)

    arb_legs = [
        arb_scanner.ArbLeg(platform="kalshi", market_id=leg.market_id, side="yes",
                           price=leg.yes_ask, size=leg.size, contracts=want_contracts)
        for leg in legs
    ]
    floor = config.min_edge_for("single_bucket", days_to_expiry)
    return arb_scanner.BinaryArb(
        canonical_event=canonical_event,
        legs=arb_legs,
        gross_edge=gross_edge,
        net_edge=net,
        cost_per_pair=cost,
        tax_bucket="single_bucket",
        total_stake=actual_stake or stake,
        max_contracts=max_contracts,
        meets_floor=net >= floor,
        platforms=("kalshi",),
        days_to_expiry=days_to_expiry,
        arb_kind="complete_set",
    )


# --------------------------------------------------------------------------- #
# live fetch
# --------------------------------------------------------------------------- #
def _normalize_event(raw: dict) -> tuple[dict, list[dict]]:
    """Pull (event_fields, markets) out of a get_event / list_events entry (pure).

    get_event returns {"event": {...}, "markets": [...]} (or markets nested in event);
    list_events returns events with markets nested. Tolerate both shapes.
    """
    ev = raw.get("event", raw)
    markets = raw.get("markets") or ev.get("markets") or []
    return ev, markets


def _event_days_to_expiry(ev: dict, markets: list[dict], *, now: datetime | None = None) -> float | None:
    """Earliest close across the event's markets (that's when capital frees up)."""
    now = now or datetime.now(UTC)
    candidates = [m.get("close_time") for m in markets]
    candidates.append(ev.get("close_time"))
    dtes = [d for d in (arb_scanner.days_to_expiry(c, now=now) for c in candidates) if d is not None]
    return min(dtes) if dtes else None


async def _gather_bounded(coros, limit: int):
    sem = asyncio.Semaphore(max(1, limit))

    async def _run(c):
        async with sem:
            return await c
    return await asyncio.gather(*(_run(c) for c in coros), return_exceptions=True)


@dataclass(frozen=True)
class WatchEntry:
    """A short-dated, in-category mutually-exclusive set selected for repeated pricing. Holds
    everything the fast tier needs (the leg tickers + cached close horizon) so re-pricing
    fetches ONLY order books, never the event structure again."""
    event_ticker: str
    canonical_event: str
    tickers: tuple[str, ...]
    days_to_expiry: float | None


def _select_event(raw_event: dict) -> WatchEntry | None:
    """SELECT half (pure, no network): apply the category / mutually-exclusive / horizon /
    leg-cap gates and, if the event survives, return its WatchEntry. None = skip.

    Split from pricing so the two-tier loop can run this on a SLOW cadence (the catalog of
    what's-expiring-soon changes slowly) while pricing runs every pass (books move constantly).
    """
    ev, markets = _normalize_event(raw_event)
    # Category gate: keep only the configured event categories (e.g. Crypto, Sports). The
    # date horizon can't separate crypto/sports from imminent primary races — category can.
    if config.COMPLETE_SET_CATEGORIES and ev.get("category") not in config.COMPLETE_SET_CATEGORIES:
        return None
    if not ev.get("mutually_exclusive"):
        return None
    tickers = [m.get("ticker") for m in markets if m.get("ticker")]
    if len(tickers) < 2:
        return None
    # Horizon gate: focus on short-dated sets (hourly/daily crypto, same-day sports) and skip
    # long-dated ones (sports futures, far races). Undated events are kept (only a KNOWN
    # far-out close is dropped); 0 disables the horizon.
    dte = _event_days_to_expiry(ev, markets)
    if config.COMPLETE_SET_MAX_DAYS > 0 and dte is not None and dte > config.COMPLETE_SET_MAX_DAYS:
        return None
    if config.COMPLETE_SET_MAX_LEGS and len(tickers) > config.COMPLETE_SET_MAX_LEGS:
        print(f"complete_set: {ev.get('event_ticker')} has {len(tickers)} legs > cap "
              f"{config.COMPLETE_SET_MAX_LEGS}; skipping (raise COMPLETE_SET_MAX_LEGS).")
        return None
    event_ticker = ev.get("event_ticker") or raw_event.get("event_ticker") or "?"
    title = (ev.get("title") or ev.get("sub_title") or "").strip()
    canonical = f"{event_ticker} — {title}" if title else event_ticker
    return WatchEntry(event_ticker, canonical, tuple(tickers), dte)


async def _price_entry(kalshi_client, entry: WatchEntry, *, total_stake: float | None = None,
                       concurrency: int = 8) -> arb_scanner.BinaryArb | None:
    """PRICE half: fetch every leg's live YES ask for one selected set and build its
    complete-set arb, or None when the set can't be fully priced (any leg missing a YES ask
    or its book unreachable — an incomplete set must never be surfaced as a $1 guarantee)."""
    books = await _gather_bounded([kalshi_client.get_orderbook(t) for t in entry.tickers], concurrency)
    legs: list[SetLeg] = []
    for t, ob in zip(entry.tickers, books, strict=True):
        if isinstance(ob, Exception):
            print(f"complete_set: orderbook for {t} failed: {type(ob).__name__}: {ob}")
            return None  # can't price the whole set -> not complete -> skip
        ask = ob.best_yes_ask()
        if not ask:
            return None  # a leg with no YES ask -> set incomplete -> skip
        legs.append(SetLeg(market_id=t, yes_ask=ask[0], size=ask[1]))
    return build_complete_set_arb(
        event_ticker=entry.event_ticker,
        canonical_event=entry.canonical_event,
        legs=legs,
        days_to_expiry=entry.days_to_expiry,
        total_stake=total_stake,
        mutually_exclusive=True,
        expected_n=len(entry.tickers),
    )


async def build_from_event(kalshi_client, raw_event: dict, *, total_stake: float | None = None,
                           concurrency: int = 8) -> arb_scanner.BinaryArb | None:
    """Select + price one raw event in a single call (standalone path). None when it isn't a
    complete, in-category, short-dated mutually-exclusive set we can fully price."""
    entry = _select_event(raw_event)
    if entry is None:
        return None
    return await _price_entry(kalshi_client, entry, total_stake=total_stake, concurrency=concurrency)


async def _enumerate_events(kalshi_client, *, series: list[str] | None = None,
                            status: str = "open", per_series_limit: int = 200) -> list[dict]:
    """Page the Kalshi catalog (with nested markets) into raw event dicts. Honors an explicit
    `series` list, else config.COMPLETE_SET_SERIES; an empty list => every open event (bounded
    by COMPLETE_SET_MAX_EVENTS). A failing page is logged and ends that series, never fatal."""
    raw_events: list[dict] = []
    series_list = series if series is not None else config.COMPLETE_SET_SERIES
    targets = series_list or [None]
    cap = per_series_limit if series_list else config.COMPLETE_SET_MAX_EVENTS
    for s in targets:
        cursor = None
        fetched = 0
        while fetched < cap:
            try:
                page = await kalshi_client.list_events(
                    limit=min(200, cap - fetched), status=status,
                    series_ticker=s, with_nested_markets=True, cursor=cursor,
                )
            except Exception as e:  # noqa: BLE001
                print(f"complete_set: list_events {s or 'ALL'} failed: {type(e).__name__}: {e}")
                break
            evs = page.get("events", [])
            raw_events.extend(evs)
            fetched += len(evs)
            cursor = page.get("cursor")
            if not evs or not cursor:
                break
    return raw_events


async def discover_watchlist(kalshi_client, *, series: list[str] | None = None,
                             status: str = "open", per_series_limit: int = 200) -> list[WatchEntry]:
    """SLOW tier: enumerate the catalog once and return the in-category, short-dated sets to
    watch (their leg tickers cached). Run on a slow cadence (config.COMPLETE_SET_DISCOVERY_SEC) —
    what's-expiring-soon changes far slower than prices do. No order-book fetches here."""
    raw_events = await _enumerate_events(kalshi_client, series=series, status=status,
                                         per_series_limit=per_series_limit)
    watchlist = [e for e in (_select_event(raw) for raw in raw_events) if e is not None]
    horizon = f"<= {config.COMPLETE_SET_MAX_DAYS:g}d" if config.COMPLETE_SET_MAX_DAYS > 0 else "any date"
    cats = ",".join(config.COMPLETE_SET_CATEGORIES) if config.COMPLETE_SET_CATEGORIES else "all"
    sample = ", ".join(e.event_ticker for e in watchlist[:8])
    print(f"complete-set discovery: enumerated {len(raw_events)} events [{cats}] -> "
          f"{len(watchlist)} short-dated ({horizon}) sets to watch"
          + (f"; e.g. {sample}" if sample else ""))
    return watchlist


async def price_watchlist(kalshi_client, watchlist: list[WatchEntry], *,
                          total_stake: float | None = None) -> list[arb_scanner.BinaryArb]:
    """FAST tier: re-price every watched set against its live order books. Cheap relative to
    discovery — only order-book fetches for the (small) watchlist, no catalog enumeration."""
    out: list[arb_scanner.BinaryArb] = []
    for entry in watchlist:
        try:
            arb = await _price_entry(kalshi_client, entry, total_stake=total_stake)
        except Exception as e:  # noqa: BLE001
            print(f"complete_set: pricing {entry.event_ticker} failed: {type(e).__name__}: {e}")
            arb = None
        if arb is not None:
            out.append(arb)
    return out


async def scan_complete_sets(kalshi_client, *, series: list[str] | None = None,
                             event_tickers: list[str] | None = None,
                             status: str = "open", total_stake: float | None = None,
                             per_series_limit: int = 200) -> list[arb_scanner.BinaryArb]:
    """Discover + price in one call (standalone path: --once, tests). The live daemon instead
    calls discover_watchlist on a slow cadence and price_watchlist every pass. Pass explicit
    `event_tickers` to scan just those."""
    if event_tickers:
        watchlist: list[WatchEntry] = []
        for et in event_tickers:
            try:
                raw = await kalshi_client.get_event(et)
            except Exception as e:  # noqa: BLE001 — one bad event must not abort the scan
                print(f"complete_set: get_event {et} failed: {type(e).__name__}: {e}")
                continue
            entry = _select_event(raw)
            if entry is not None:
                watchlist.append(entry)
    else:
        watchlist = await discover_watchlist(kalshi_client, series=series, status=status,
                                             per_series_limit=per_series_limit)
    return await price_watchlist(kalshi_client, watchlist, total_stake=total_stake)
