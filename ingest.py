"""Pull market data from Kalshi + Polymarket + ForecastEx, normalize, write snapshots.

Normalizes every platform's order book into the common market_snapshots schema
(platform, market_id, side, best_price, best_size, canonical_event). The scanner
reads these back grouped by canonical_event.

Snapshots store the best ASK per side — the price you can BUY at — because that's
what an arb leg actually pays. Probabilities are in dollars (0..1).
"""
from __future__ import annotations

import asyncio
import json

import config
import database
import event_matcher


def _record_book(platform: str, market_id: str, ob, canonical: str | None,
                 expires_at: str | None = None) -> int:
    """Write best-ask YES and NO levels from an order book. Returns rows written."""
    written = 0
    yes = ob.best_yes_ask()
    no = ob.best_no_ask()
    if yes:
        database.insert_snapshot(
            platform=platform, market_id=market_id, side="yes",
            best_price=yes[0], best_size=yes[1], canonical_event=canonical,
            expires_at=expires_at,
        )
        written += 1
    if no:
        database.insert_snapshot(
            platform=platform, market_id=market_id, side="no",
            best_price=no[0], best_size=no[1], canonical_event=canonical,
            expires_at=expires_at,
        )
        written += 1
    return written


# NOTE (R33): the legacy event-map ingest functions below pass no expires_at, so their
# snapshots use the FLAT single-bucket floor (config.min_edge_for falls back to it when the
# expiry is unknown) — never the looser duration tier, so this is conservative. The PRIMARY
# path, ingest_discovered_pairs, carries close_time and gets the full duration-aware floor;
# these remain the fallback used only when the discovery artifact is absent.
async def ingest_kalshi(client, tickers: list[str], event_map: dict | None = None) -> int:
    event_map = event_map if event_map is not None else event_matcher.load_event_map()
    total = 0
    for ticker in tickers:
        ob = await client.get_orderbook(ticker)
        canon = event_matcher.canonical_for("kalshi", ticker, event_map)
        total += _record_book("kalshi", ticker, ob, canon)
    return total


async def ingest_polymarket(client, market_ids: list[str], event_map: dict | None = None) -> int:
    event_map = event_map if event_map is not None else event_matcher.load_event_map()
    total = 0
    for mid in market_ids:
        ob = await client.get_orderbook(mid)
        canon = event_matcher.canonical_for("polymarket", mid, event_map)
        total += _record_book("polymarket", mid, ob, canon)
    return total


async def ingest_forecastex(client, symbols: list[str], event_map: dict | None = None) -> int:
    event_map = event_map if event_map is not None else event_matcher.load_event_map()
    total = 0
    for symbol in symbols:
        ob = await client.get_orderbook(symbol)
        canon = event_matcher.canonical_for("forecastex", symbol, event_map)
        total += _record_book("forecastex", symbol, ob, canon)
    return total


def pairs_from_discovery(path=None) -> list[dict]:
    """Load the strike-matched pair plan (discovery.build_pair_plan output).

    Each entry is one Kalshi bucket <-> one ForecastEx strike, e.g.
    {"canonical_event": "KXCPIYOY-26JUL — Above 3.0%",
     "kalshi_ticker": "KXCPIYOY-26JUL-T3.0",
     "forecastex_symbol": "CPIY", "forecastex_strike": 3.0}. Empty if the file is
    absent (caller then falls back to the event_map path).
    """
    path = path or config.DISCOVERED_PAIRS_PATH
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("pair_plan", [])
    except (json.JSONDecodeError, OSError) as e:
        print(f"ingest: ignoring unreadable {path}: {type(e).__name__}: {e}")
        return []


async def ingest_discovered_pairs(kalshi_client, forecastex_client, plan,
                                  *, kalshi_concurrency: int | None = None) -> int:
    """Ingest each strike-matched pair as ONE canonical_event.

    This is what keeps an alert's two legs the SAME proposition: the Kalshi leg is
    the specific bucket ticker, and the ForecastEx leg is fetched AT THE MATCHED
    STRIKE (get_orderbook(symbol, strike=...)), not the ladder's first contract.
    The old whole-ladder event_map path paired unrelated strikes -> phantom arbs.

    The ForecastEx market_id carries the strike (`SYMBOL@strike`) so different
    buckets of one ladder are distinct legs; links.market_url strips it for the URL.
    Skips a venue when its client is None (e.g. Kalshi on demo, or no Gateway).

    SPEED: pairs are fetched CONCURRENTLY (bounded by `kalshi_concurrency`, default
    config.INGEST_KALSHI_CONCURRENCY) instead of one-at-a-time, so wall-time is ~the
    slowest single round-trip rather than the sum of all of them. When the ForecastEx
    client supports it, every distinct contract is pre-fetched in ONE batched
    reqTickers (get_orderbooks) and pairs read from that; otherwise each pair fetches
    its ForecastEx leg directly (the client's short-TTL cache still dedupes repeats).
    A single failing pair is logged and skipped — it never aborts the pass.
    """
    if kalshi_concurrency is None:
        kalshi_concurrency = config.INGEST_KALSHI_CONCURRENCY

    # Optional one-shot ForecastEx batch: collapse N per-pair IBKR snapshots into a single
    # reqTickers over every distinct contract in the plan. Only when the client exposes it
    # (the real client does; test fakes don't, and fall back to per-pair fetches).
    fx_prefetch: dict | None = None
    if forecastex_client is not None and hasattr(forecastex_client, "get_orderbooks"):
        reqs = [
            (e["forecastex_symbol"], e.get("forecastex_strike"),
             e.get("forecastex_month"), e.get("fx_side") == "flip")
            for e in plan if e.get("forecastex_symbol")
        ]
        if reqs:
            try:
                fx_prefetch = await forecastex_client.get_orderbooks(reqs)
            except Exception as e:  # noqa: BLE001 — fall back to per-pair fetches
                print(f"ingest: ForecastEx batch prefetch failed: {type(e).__name__}: {e}")
                fx_prefetch = None

    k_sem = asyncio.Semaphore(max(1, kalshi_concurrency))

    async def _one(entry: dict) -> int:
        if entry.get("pair_kind") == "range_replication":
            return await _ingest_range_entry(entry, kalshi_client, forecastex_client)
        canon = entry["canonical_event"]
        # Both legs of one canonical_event resolve at the same time, so they share an
        # expiry. Prefer Kalshi's exact close_time; fall back to the coarse reference
        # month so a dateless pair still gets a duration estimate.
        expires_at = entry.get("close_time") or _month_to_expiry(entry.get("forecastex_month"))
        written = 0
        if kalshi_client is not None and entry.get("kalshi_ticker"):
            async with k_sem:  # bound concurrent Kalshi reads to the rate budget
                ob = await kalshi_client.get_orderbook(entry["kalshi_ticker"])
            written += _record_book("kalshi", entry["kalshi_ticker"], ob, canon, expires_at)
        if forecastex_client is not None and entry.get("forecastex_symbol"):
            from forecastex_api import fx_market_id
            symbol = entry["forecastex_symbol"]
            strike = entry.get("forecastex_strike")
            month = entry.get("forecastex_month")
            flip = entry.get("fx_side") == "flip"
            market_id = fx_market_id(symbol, strike, month, flip=flip)
            key = (symbol, strike, month, flip)
            if fx_prefetch is not None and key in fx_prefetch:
                ob = fx_prefetch[key]
            else:
                ob = await forecastex_client.get_orderbook(symbol, strike=strike,
                                                           month=month, flip=flip)
            written += _record_book("forecastex", market_id, ob, canon, expires_at)
        return written

    results = await asyncio.gather(*(_one(e) for e in plan), return_exceptions=True)
    total = 0
    for r in results:
        if isinstance(r, Exception):
            print(f"ingest: pair failed: {type(r).__name__}: {r}")
        else:
            total += r
    return total


async def _ingest_range_entry(entry: dict, kalshi_client, forecastex_client) -> int:
    """Ingest a Kalshi 'between' bucket as a 3-leg range-replication group (one canonical_event).

    Writes exactly the legs the replication needs, each tagged pair_kind='range_replication'
    so the scanner routes the group to range_replication instead of the binary pairer:
      * Kalshi bucket-YES   — cost to bet the index lands IN [lower, upper)
      * ForecastEx P@lower  — the BELOW-lower complement leg (recorded as side 'no')
      * ForecastEx C@upper  — the ABOVE-upper complement leg (recorded as side 'yes')
    The strike rides in each ForecastEx market_id (SYMBOL@strike[@MMYY]) so the two legs stay
    distinct and the verifier's re-look re-fetches the exact contract. A missing side simply
    isn't written, and the scanner then skips the (now-incomplete) group rather than hedging
    partially.
    """
    canon = entry["canonical_event"]
    expires_at = entry.get("close_time") or _month_to_expiry(entry.get("forecastex_month"))
    written = 0
    if kalshi_client is not None and entry.get("kalshi_ticker"):
        ob = await kalshi_client.get_orderbook(entry["kalshi_ticker"])
        ya = ob.best_yes_ask()
        if ya:
            database.insert_snapshot(
                platform="kalshi", market_id=entry["kalshi_ticker"], side="yes",
                best_price=ya[0], best_size=ya[1], canonical_event=canon,
                expires_at=expires_at, pair_kind="range_replication")
            written += 1
    if forecastex_client is not None and entry.get("forecastex_symbol"):
        from forecastex_api import fx_market_id
        symbol = entry["forecastex_symbol"]
        month = entry.get("forecastex_month")
        lower = entry.get("lower_strike")
        upper = entry.get("upper_strike")
        if lower is not None:
            lob = await forecastex_client.get_orderbook(symbol, strike=lower, month=month)
            pno = lob.best_no_ask()  # P@lower = the "below lower" leg
            if pno:
                database.insert_snapshot(
                    platform="forecastex", market_id=fx_market_id(symbol, lower, month),
                    side="no", best_price=pno[0], best_size=pno[1], canonical_event=canon,
                    expires_at=expires_at, pair_kind="range_replication")
                written += 1
        if upper is not None:
            uob = await forecastex_client.get_orderbook(symbol, strike=upper, month=month)
            cyes = uob.best_yes_ask()  # C@upper = the "above upper" leg
            if cyes:
                database.insert_snapshot(
                    platform="forecastex", market_id=fx_market_id(symbol, upper, month),
                    side="yes", best_price=cyes[0], best_size=cyes[1], canonical_event=canon,
                    expires_at=expires_at, pair_kind="range_replication")
                written += 1
    return written


def _month_to_expiry(month: str | None) -> str | None:
    """Coarse ISO expiry from a ForecastEx MMYY reference month ('0826' -> '2026-08-28').

    Fallback only — used when Kalshi's exact close_time is absent. The 28th is a safe
    in-month day for every month; the scanner only needs day-level granularity to pick a
    duration tier. Returns None for a missing/malformed token (treated as unknown expiry).
    """
    if not month or len(month) != 4 or not month.isdigit():
        return None
    mm, yy = month[:2], month[2:]
    return f"20{yy}-{mm}-28T00:00:00Z"


def markets_from_event_map() -> dict[str, list[str]]:
    """Return {platform: [market_id, ...]} for every mapped market in event_map.json."""
    event_map = event_matcher.load_event_map()
    return {plat: list(mids.keys()) for plat, mids in event_map.items()}


async def ingest_all_mapped(kalshi_client=None, polymarket_client=None,
                            forecastex_client=None) -> int:
    """One pass over every market in the event map. Skips a platform if no client."""
    event_map = event_matcher.load_event_map()
    markets = markets_from_event_map()
    total = 0
    if kalshi_client is not None and markets.get("kalshi"):
        total += await ingest_kalshi(kalshi_client, markets["kalshi"], event_map)
    if polymarket_client is not None and markets.get("polymarket"):
        total += await ingest_polymarket(polymarket_client, markets["polymarket"], event_map)
    if forecastex_client is not None and markets.get("forecastex"):
        total += await ingest_forecastex(forecastex_client, markets["forecastex"], event_map)
    return total


if __name__ == "__main__":
    # Sanity: list what a real pass would fetch (no network).
    database.init_db()
    for plat, mids in markets_from_event_map().items():
        print(f"{plat}: {mids}")
    print("(supply API clients to ingest_all_mapped() to actually fetch)")
