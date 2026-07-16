"""ForecastEx (via IBKR Gateway/TWS) read client, using `ib_async`.

Third venue for the v1 Kalshi<->ForecastEx single-bucket strategy. Mirrors the
async-context-manager shape of KalshiClient / PolymarketClient so ingest.py and
arb_scanner.py can treat all three venues uniformly:

    async with ForecastExClient() as fx:
        ob = await fx.get_orderbook("CPIY")     # -> OrderBook with best_yes_ask()/best_no_ask()

WHY ib_async (not ib_insync): ib_insync is abandoned (author died early 2024);
`ib_async` (org ib-api-reloaded) is the maintained drop-in. See
SESSION_HANDOFF_2026-06-04.md.

------------------------------------------------------------------------------
LIVE-GATEWAY VERIFICATION — BOTH CLOSED 2026-06-05 (connect_test.py live run):

  V1 [CLOSED]. Yes/No contract discovery. reqSecDefOptParams returns empty, BUT
      reqContractDetails on a wildcard OPT contract (symbol, FORECASTX) populates
      the full strike ladder — 98 OPT details for CPIY. resolve_yes_no() uses that
      path. No separate ForecastEx market-data subscription was needed; the data
      comes bundled with the Prediction Markets trading permission.

  V2 [CLOSED]. Price units + Yes/No mapping, from a live CPIY 2.2 quote:
      Call (right='C'): bid 0.96 / ask 0.99   -> P(index ABOVE strike) ~0.97
      Put  (right='P'): bid 0.01 / ask 0.04   -> P(index BELOW strike) ~0.02
      => Prices are DOLLARS (0..1), not cents. right='C' is the YES/above leg,
         right='P' is the NO/below leg. Matches _pick_yes_no + _to_prob_dollars.

REMAINING (not a blocker for reads, but required before CPI-style trades): a
ForecastEx event exposes a *ladder* of above/below strikes, while Kalshi often
lists *range buckets*. _pick_yes_no() currently grabs the first C/P it sees —
fine for genuinely binary events (e.g. party-control), but a range bucket like
"CPI 2.2-2.4%" must be replicated as a call SPREAD (long C@2.2 minus long C@2.4).
Strike<->bucket selection belongs in the approved-pair record, not here. See the
2026-06-05 handoff "Open design issue".

The PURE helpers (_to_prob_dollars, _orderbook_from_quotes, _pick_yes_no) are
unit-tested and do not need a Gateway.
------------------------------------------------------------------------------

Read-only here. Order placement lives behind the executor + config.EXECUTION_ENABLED
like the other venues; place_order() intentionally raises until V1/V2 close.
"""
from __future__ import annotations

import asyncio
import time

import config
from orderbook import OrderBook  # shared venue-neutral order-book shape

# ForecastEx event contracts are listed on this IBKR exchange.
FORECASTEX_EXCHANGE = "FORECASTX"

# Above this, a quoted price is assumed to be in cents (47) rather than
# probability-dollars (0.47). Forecast contracts settle $0..$1, so a "price" of
# 1.5+ can only be cents. CONFIRMED 2026-06-05: live CPIY quotes are dollars
# (0.96/0.01), so this cents path is a defensive fallback, not the live case.
_CENTS_THRESHOLD = 1.5


# ---------- market_id encode/decode (carries symbol + strike + month; unit-tested) ----------

def fx_market_id(symbol: str, strike: float | None = None, month: str | None = None,
                 *, flip: bool = False) -> str:
    """Canonical ForecastEx leg id: 'SYMBOL', 'SYMBOL@strike', 'SYMBOL@strike@MMYY',
    or a side-flipped variant ending in '@F'.

    The market_id is the leg's identity through ingest -> scanner -> double-look, so it
    must pin everything that distinguishes one tradeable contract (and its orientation)
    from another: the strike, the reference month (a laddered symbol lists the same strike
    for every expiry), AND whether the Yes/No legs are FLIPPED. A 'Below X' Kalshi bucket
    pairs against the same ForecastEx strike as an 'Above X' bucket but with Yes<->No
    swapped, so the flip MUST be part of the id or the two would collide on
    (platform, market_id, side) and the verifier would re-fetch the wrong orientation.
    The flip token sits in a 4th positional segment (month left empty if unknown), and
    links.market_url splits on the FIRST '@', so none of this affects URL building.
    """
    if strike is None:
        return symbol
    if flip:
        return f"{symbol}@{strike}@{month or ''}@F"
    if not month:
        return f"{symbol}@{strike}"
    return f"{symbol}@{strike}@{month}"


def parse_fx_market_id(market_id: str) -> tuple[str, float | None, str | None, bool]:
    """Inverse of fx_market_id -> (symbol, strike, month, flip). Tolerates legacy ids."""
    parts = (market_id or "").split("@")
    symbol = parts[0]
    strike = None
    month = None
    flip = len(parts) >= 4 and parts[3] == "F"
    if len(parts) >= 2:
        try:
            strike = float(parts[1])
        except ValueError:
            strike = None
    if len(parts) >= 3:
        month = parts[2] or None
    return symbol, strike, month, flip


# ---------- pure normalization helpers (no Gateway needed; unit-tested) ----------

def _to_prob_dollars(price: float | None) -> float | None:
    """Normalize an IBKR-quoted forecast price to probability-dollars (0..1).

    Accepts dollars (0.47) or cents (47). Returns None for missing/degenerate
    quotes (ib_async uses NaN / -1 for "no data"). VERIFY the live convention.
    """
    if price is None:
        return None
    try:
        p = float(price)
    except (TypeError, ValueError):
        return None
    if p != p or p < 0:  # NaN or IBKR's -1 "no quote" sentinel
        return None
    if p > _CENTS_THRESHOLD:
        p = p / 100.0
    if p <= 0 or p > 1.0:
        return None
    return p


def _quote_to_level(ask: float | None, ask_size: float | None) -> list[tuple[float, float]]:
    """One best-ask level -> the ascending-ladder shape the scanner expects."""
    price = _to_prob_dollars(ask)
    if price is None:
        return []
    size = float(ask_size) if ask_size and ask_size == ask_size and ask_size > 0 else 0.0
    return [(price, size)]


def _orderbook_from_quotes(market_id: str, yes_quote, no_quote) -> OrderBook:
    """Build an OrderBook from two duck-typed quote objects.

    Each quote exposes `.ask` and `.askSize` (an ib_async Ticker does). Passing
    plain objects/namedtuples keeps this testable without a live connection. A
    missing side yields an empty ladder, so the scanner simply skips it.
    """
    yes = _quote_to_level(getattr(yes_quote, "ask", None),
                          getattr(yes_quote, "askSize", None)) if yes_quote else []
    no = _quote_to_level(getattr(no_quote, "ask", None),
                         getattr(no_quote, "askSize", None)) if no_quote else []
    return OrderBook(market_id, yes, no)


def _match_to_product(match) -> dict | None:
    """Extract a FORECASTX product from one reqMatchingSymbols result (pure).

    reqMatchingSymbols returns ContractDescription objects (`.contract`,
    `.derivativeSecTypes`). We keep ONLY contracts whose primaryExchange is FORECASTX
    (the venue lists alongside many others), and return a plain
    {symbol, sec_type} dict. Returns None for non-FORECASTX / malformed entries so the
    caller can filter with a simple truthiness check.
    """
    c = getattr(match, "contract", None)
    if c is None:
        return None
    if (getattr(c, "primaryExchange", "") or "") != FORECASTEX_EXCHANGE:
        return None
    symbol = (getattr(c, "symbol", "") or "").strip()
    if not symbol:
        return None
    return {"symbol": symbol, "sec_type": (getattr(c, "secType", "") or "").strip() or "IND"}


def _dedupe_products(products) -> list[dict]:
    """Dedupe products by symbol (first-seen wins), filling in a later description.

    Probing many search terms surfaces the same symbol repeatedly; this collapses them
    to one entry per symbol, sorted for deterministic output, and lets a later hit that
    carries a description backfill an earlier one that didn't.
    """
    by_symbol: dict[str, dict] = {}
    for p in products:
        if not p:
            continue
        sym = p.get("symbol")
        if not sym:
            continue
        cur = by_symbol.get(sym)
        if cur is None:
            by_symbol[sym] = dict(p)
        elif not cur.get("description") and p.get("description"):
            cur["description"] = p["description"]
    return [by_symbol[s] for s in sorted(by_symbol)]


def _pick_yes_no(details: list) -> tuple[object | None, object | None]:
    """From a list of OPT contractDetails for one event, pick the Yes and No legs.

    CONFIRMED 2026-06-05: ForecastEx legs use contract.right 'C'=Yes(above strike)
    / 'P'=No(below strike). We map the first of each. CAVEAT: an event is a LADDER
    of strikes; "first C/P" is correct only for binary events. For a laddered event
    (CPI, Fed) pass a specific strike via _pick_yes_no_for_strike instead.
    """
    yes = no = None
    for d in details or []:
        right = (getattr(getattr(d, "contract", None), "right", "") or "").upper()
        if right in ("C", "YES") and yes is None:
            yes = d.contract
        elif right in ("P", "NO") and no is None:
            no = d.contract
    return yes, no


def _contract_in_month(contract, month: str | None) -> bool:
    """Does this contract belong to the requested reference month (MMYY, e.g. '0826')?

    CONFIRMED 2026-06-15 (live CPIY): a laddered ForecastEx symbol lists the SAME strike
    for every monthly expiry; the legs are distinguished only by the MMYY token in their
    localSymbol (e.g. 'CPIY_1226_3.0_NO' = Dec 2026). When `month` is None we don't
    filter (binary events have a single expiry). When set, a leg matches only if that
    `_MMYY_` token appears in its localSymbol — so we never silently pair an unrelated
    reference month (the CPIY_1226 vs KXCPIYOY-26AUG phantom).
    """
    if not month:
        return True
    local = (getattr(contract, "localSymbol", "") or "")
    return f"_{month}_" in local


def _pick_yes_no_for_strike(details: list, strike: float,
                            *, month: str | None = None,
                            tol: float = 1e-6) -> tuple[object | None, object | None]:
    """Pick the Yes(C)/No(P) legs at a SPECIFIC strike (and month) from a contractDetails ladder.

    A laddered ForecastEx event (e.g. CPIY) exposes one C and one P per strike PER
    MONTHLY EXPIRY. To pair correctly with a Kalshi threshold bucket ("Above 4.9%" on
    KXCPIYOY-26AUG) we must select the same strike AND the same reference month on both
    venues — grabbing "first C/P at strike" pairs an unrelated month and manufactures a
    phantom arb (the 22% disagreement the verifier was catching). `month` is the MMYY
    token (e.g. '0826'); None = don't filter (genuinely binary events). Returns
    (None, None) when no leg matches strike+month, so the caller emits no leg (no arb)
    rather than a mismatched one.
    """
    yes = no = None
    for d in details or []:
        c = getattr(d, "contract", None)
        s = getattr(c, "strike", None) if c is not None else None
        if s is None:
            continue
        try:
            if abs(float(s) - float(strike)) > tol:
                continue
        except (TypeError, ValueError):
            continue
        if not _contract_in_month(c, month):
            continue
        right = (getattr(c, "right", "") or "").upper()
        if right in ("C", "YES") and yes is None:
            yes = c
        elif right in ("P", "NO") and no is None:
            no = c
    return yes, no


# ---------- live client ----------

class ForecastExClient:
    """Async-context client over an IBKR Gateway/TWS socket via ib_async.

    Connection params come from config (IBKR_TWS_HOST/PORT/CLIENT_ID). `readonly`
    defaults True — fine for all Phase-1 read paths; the executor flips it off
    before live trading. ib_async is imported lazily so this module (and its pure
    helpers) load even where ib_async isn't installed (e.g. the test container).
    """

    def __init__(self, *, host: str | None = None, port: int | None = None,
                 client_id: int | None = None, readonly: bool = True, timeout: float = 10.0):
        self.host = host or config.IBKR_TWS_HOST
        self.port = port if port is not None else config.IBKR_TWS_PORT
        self.client_id = client_id if client_id is not None else config.IBKR_CLIENT_ID
        self.readonly = readonly
        self.timeout = timeout
        self._discovery_terms = list(config.FORECASTEX_SEARCH_TERMS)
        self._ib = None
        # (symbol, strike, month) -> (yes_contract, no_contract); cached after first
        # resolution. strike is None for binary events (first C/P), or a float for a
        # ladder strike; month is the MMYY reference-month token (None = don't pin).
        self._contract_cache: dict[
            tuple[str, float | None, str | None], tuple[object | None, object | None]] = {}
        # symbol -> full reqContractDetails ladder; the wildcard OPT probe returns EVERY
        # strike for a symbol, so cache it per-symbol and slice locally instead of
        # re-downloading the whole ladder once per strike (185 pairs -> ~10 fetches).
        self._details_cache: dict[str, list] = {}
        # (symbol, strike, month, flip) -> (OrderBook, monotonic_ts). Short-TTL quote cache
        # (config.FORECASTEX_QUOTE_TTL_SEC) so pairs sharing a contract — and the verifier's
        # same-pass double-look — reuse a just-fetched book instead of re-hitting the Gateway.
        self._quote_cache: dict[tuple, tuple] = {}

    async def __aenter__(self):
        from ib_async import IB  # lazy: only needed for a live connection
        self._ib = IB()
        await self._ib.connectAsync(
            host=self.host, port=self.port, clientId=self.client_id,
            readonly=self.readonly, timeout=self.timeout,
        )
        return self

    async def __aexit__(self, *exc):
        if self._ib is not None and self._ib.isConnected():
            self._ib.disconnect()

    # ---- catalog enumeration (host-only; needs a live Gateway) ----

    async def discover_symbols(self, search_terms: list[str] | None = None, *,
                               resolve_names: bool = True) -> list[dict]:
        """Enumerate ForecastEx products listed on FORECASTX (host-only, live Gateway).

        IBKR exposes no single "list every FORECASTX product" call, so we probe a set
        of search terms via reqMatchingSymbols (same path proven in connect_test.py),
        keep the FORECASTX-listed hits, dedupe by symbol, and — when resolve_names —
        fetch each symbol's longName via reqContractDetails so discovery can derive
        match keywords. Returns [{symbol, sec_type, description}].

        Defensive by construction: a failing probe or longName lookup is logged and
        skipped, never fatal — a partial catalog still widens coverage, and a total
        failure simply returns [] so the caller falls back to the curated catalog.
        """
        assert self._ib is not None, "use ForecastExClient as an async context manager"
        terms = list(search_terms) if search_terms is not None else list(self._discovery_terms)
        found: list[dict] = []
        for term in terms:
            try:
                matches = await self._ib.reqMatchingSymbolsAsync(term) or []
            except Exception as e:  # noqa: BLE001 — one bad probe shouldn't abort enumeration
                print(f"discover_symbols: probe {term!r} failed: {type(e).__name__}: {e}")
                continue
            for m in matches:
                p = _match_to_product(m)
                if p is not None:
                    found.append(p)
        products = _dedupe_products(found)
        if resolve_names:
            from ib_async import Contract  # lazy: only needed for a live connection
            for p in products:
                try:
                    probe = Contract(symbol=p["symbol"], secType=p.get("sec_type", "IND"),
                                     exchange=FORECASTEX_EXCHANGE)
                    details = await asyncio.wait_for(
                        self._ib.reqContractDetailsAsync(probe), timeout=self.timeout)
                except Exception as e:  # noqa: BLE001 — missing longName isn't fatal
                    print(f"discover_symbols: longName for {p['symbol']} failed: "
                          f"{type(e).__name__}: {e}")
                    details = []
                if details:
                    d0 = details[0]
                    p["description"] = (getattr(d0, "longName", "")
                                        or getattr(d0, "marketName", "") or "").strip()
        return products

    async def list_strikes(self, symbol: str) -> list[float]:
        """Sorted unique strike ladder for a ForecastEx symbol (host-only, live Gateway).

        Diagnostic helper: the wildcard OPT reqContractDetails that resolve_yes_no uses
        returns one C and one P per strike, so collecting their `.strike` values reveals
        exactly which thresholds ForecastEx lists — the thing you compare against the
        Kalshi bucket ladder to see whether a "no strike match" is a real gap or an
        alignment problem. Returns [] when the symbol/Gateway yields nothing.
        """
        from ib_async import Contract  # lazy
        assert self._ib is not None, "use ForecastExClient as an async context manager"
        probe = Contract(symbol=symbol, secType="OPT", exchange=FORECASTEX_EXCHANGE)
        try:
            details = await asyncio.wait_for(
                self._ib.reqContractDetailsAsync(probe), timeout=self.timeout)
        except TimeoutError:
            print(f"list_strikes: reqContractDetails({symbol!r}) timed out after "
                  f"{self.timeout}s; Gateway unresponsive, skipping")
            return []
        strikes = set()
        for d in details or []:
            s = getattr(getattr(d, "contract", None), "strike", None)
            if s is not None:
                try:
                    strikes.add(float(s))
                except (TypeError, ValueError):
                    continue
        return sorted(strikes)

    async def list_contracts_at_strike(self, symbol: str, strike: float,
                                       *, tol: float = 1e-6) -> list[dict]:
        """All ForecastEx legs at one strike, with expiry metadata (host-only, diagnostic).

        A laddered ForecastEx symbol (e.g. CPIY) lists a C and a P at the SAME strike for
        EVERY monthly expiry, so a strike-only match silently pairs an unrelated reference
        month against a Kalshi event (the CPIY_1226 vs KXCPIYOY-26AUG phantom). This dumps
        every (right, localSymbol, lastTradeDateOrContractMonth, conId) at the strike so the
        operator can SEE the month collision and read the exact month encoding the matcher
        must filter on. Returns [] when the symbol/strike isn't found or the Gateway is down.
        """
        from ib_async import Contract  # lazy
        assert self._ib is not None, "use ForecastExClient as an async context manager"
        probe = Contract(symbol=symbol, secType="OPT", exchange=FORECASTEX_EXCHANGE)
        try:
            details = await asyncio.wait_for(
                self._ib.reqContractDetailsAsync(probe), timeout=self.timeout)
        except TimeoutError:
            print(f"list_contracts_at_strike: reqContractDetails({symbol!r}) timed out "
                  f"after {self.timeout}s; Gateway unresponsive, skipping")
            return []
        out: list[dict] = []
        for d in details or []:
            c = getattr(d, "contract", None)
            s = getattr(c, "strike", None) if c is not None else None
            if s is None:
                continue
            try:
                if abs(float(s) - float(strike)) > tol:
                    continue
            except (TypeError, ValueError):
                continue
            out.append({
                "right": (getattr(c, "right", "") or "").upper(),
                "local_symbol": getattr(c, "localSymbol", "") or "",
                "last_trade": getattr(c, "lastTradeDateOrContractMonth", "") or "",
                "con_id": getattr(c, "conId", None),
            })
        out.sort(key=lambda r: (r["last_trade"], r["right"]))
        return out

    # ---- read paths ----

    async def resolve_yes_no(self, symbol: str, strike: float | None = None,
                             *, month: str | None = None) -> tuple[object | None, object | None]:
        """Resolve the tradeable Yes/No contracts for a ForecastEx event symbol.

        CONFIRMED 2026-06-05 (V1 closed): a wildcard OPT reqContractDetails on
        (symbol, FORECASTX) populates the full strike ladder (98 legs for CPIY).
        With `strike` set, selects the C/P at that exact strike (laddered events like
        CPI/Fed); with strike=None, takes the first C/P (genuinely binary events). With
        `month` (MMYY, e.g. '0826') set, ALSO pins the reference month, so a Kalshi
        Aug-2026 bucket can't be paired against ForecastEx's Dec-2026 contract at the
        same strike. Returns empty if the symbol/strike/month isn't found or the Gateway
        is down, in which case get_orderbook() yields empty ladders and the scanner skips it.
        """
        cache_key = (symbol, strike, month)
        if cache_key in self._contract_cache:
            return self._contract_cache[cache_key]
        from ib_async import Contract  # lazy
        assert self._ib is not None, "use ForecastExClient as an async context manager"
        details = self._details_cache.get(symbol)
        if details is None:
            probe = Contract(symbol=symbol, secType="OPT", exchange=FORECASTEX_EXCHANGE)
            try:
                details = await asyncio.wait_for(
                    self._ib.reqContractDetailsAsync(probe), timeout=self.timeout)
            except TimeoutError:
                print(f"resolve_yes_no: reqContractDetails({symbol!r}) timed out after "
                      f"{self.timeout}s; Gateway unresponsive, skipping (not cached, "
                      f"will retry next call)")
                return None, None
            self._details_cache[symbol] = details
        pair = (_pick_yes_no(details) if strike is None
                else _pick_yes_no_for_strike(details, strike, month=month))
        self._contract_cache[cache_key] = pair
        return pair

    async def get_orderbook(self, symbol: str, strike: float | None = None,
                            *, month: str | None = None, flip: bool = False,
                            fresh: bool = False) -> OrderBook:
        """Best Yes/No ask for a ForecastEx event, normalized like the other venues.

        `strike` selects a specific ladder strike (for CPI/Fed thresholds); None takes
        the first C/P (binary events). `month` (MMYY) pins the reference month for
        laddered monthly events. `flip` SWAPS the Yes/No ladders — used to pair a 'Below X'
        Kalshi bucket (Kalshi YES = below) against ForecastEx, where C='above'/P='below':
        the proposition's YES is then ForecastEx P, so Yes<->No must swap to form a real
        hedge. Both ingest and the verifier's re-look pass the same `flip` (recovered from
        the leg's market_id), so the two reads stay consistent. Returns empty ladders (not
        an error) when the legs can't be resolved or carry no live quote, so a partial
        venue or an unmatched strike/month never crashes a pass or fabricates a leg.

        `fresh=True` bypasses the TTL quote cache (read AND write) — used by the verifier's
        double-look so it re-confirms against a LIVE quote, not the cached read the detector
        warmed earlier in the same pass (which would make the re-look rubber-stamp itself).
        """
        ttl = config.FORECASTEX_QUOTE_TTL_SEC
        key = (symbol, strike, month, flip)
        if ttl > 0 and not fresh:
            hit = self._quote_cache.get(key)
            if hit is not None and (time.monotonic() - hit[1]) < ttl:
                return hit[0]
        yes_c, no_c = await self.resolve_yes_no(symbol, strike, month=month)
        if yes_c is None and no_c is None:
            return OrderBook(symbol, [], [])
        assert self._ib is not None
        wanted = [c for c in (yes_c, no_c) if c is not None]
        try:
            tickers = await asyncio.wait_for(
                self._ib.reqTickersAsync(*wanted), timeout=self.timeout)  # snapshot quotes
        except TimeoutError:
            print(f"get_orderbook: reqTickers({symbol!r}) timed out after {self.timeout}s; "
                  f"Gateway unresponsive, skipping")
            return OrderBook(symbol, [], [])
        ob = self._book_from_tickers(symbol, tickers, yes_c, no_c, flip)
        if ttl > 0 and not fresh:
            self._quote_cache[key] = (ob, time.monotonic())
        return ob

    def _book_from_tickers(self, symbol, tickers, yes_c, no_c, flip) -> OrderBook:
        """Assemble one OrderBook from a set of resolved tickers (pure given inputs)."""
        by_conid = {t.contract.conId: t for t in tickers}
        yes_q = by_conid.get(getattr(yes_c, "conId", None)) if yes_c else None
        no_q = by_conid.get(getattr(no_c, "conId", None)) if no_c else None
        ob = _orderbook_from_quotes(symbol, yes_q, no_q)
        if flip:
            return OrderBook(ob.market_id, ob.no, ob.yes)
        return ob

    async def get_orderbooks(self, requests: list[tuple]) -> dict[tuple, OrderBook]:
        """Batch: one reqTickersAsync over every distinct contract in `requests`.

        requests: list of (symbol, strike, month, flip). Collapses N per-pair IBKR snapshot
        round-trips into a SINGLE reqTickers call over the union of their Yes/No contracts —
        a big win when many pairs share a ladder symbol (whose strike ladder is already
        cached). Resolves each request's contracts (reusing _details_cache/_contract_cache),
        unions them by conId, fetches once, then slices the result back out per request.
        Also warms the per-(symbol,strike,month,flip) TTL cache so a later get_orderbook /
        double-look in the same pass is a cache hit. Returns {request_key: OrderBook}.
        """
        assert self._ib is not None, "use ForecastExClient as an async context manager"
        resolved: dict[tuple, tuple] = {}
        contracts_by_conid: dict = {}
        for (symbol, strike, month, flip) in requests:
            yes_c, no_c = await self.resolve_yes_no(symbol, strike, month=month)
            resolved[(symbol, strike, month, flip)] = (yes_c, no_c)
            for c in (yes_c, no_c):
                if c is not None:
                    contracts_by_conid[getattr(c, "conId", id(c))] = c

        if contracts_by_conid:
            try:
                tickers = await asyncio.wait_for(
                    self._ib.reqTickersAsync(*contracts_by_conid.values()),
                    timeout=self.timeout)
            except TimeoutError:
                print(f"get_orderbooks: reqTickers timed out after {self.timeout}s "
                      f"({len(contracts_by_conid)} contracts); Gateway unresponsive, skipping")
                tickers = []
        else:
            tickers = []
        out: dict[tuple, OrderBook] = {}
        now = time.monotonic()
        for key, (yes_c, no_c) in resolved.items():
            symbol, _strike, _month, flip = key
            if yes_c is None and no_c is None:
                ob = OrderBook(symbol, [], [])
            else:
                ob = self._book_from_tickers(symbol, tickers, yes_c, no_c, flip)
            out[key] = ob
            if config.FORECASTEX_QUOTE_TTL_SEC > 0:
                self._quote_cache[key] = (ob, now)
        return out

    # ---- write path (executor-gated; only reached when EXECUTION_ENABLED + a trade-ready client) ----

    async def place_order(self, *, symbol: str, side: str, count: int,
                          limit_price: float, time_in_force: str = "FOK",
                          timeout: float = 12.0) -> dict:
        """Place a BUY (only) limit order for one ForecastEx leg and wait for terminal state.

        ForecastEx contracts can ONLY be bought (research/hedge-bailout.md) — `action`
        is always BUY. `symbol` is the leg's ENCODED market_id (fx_market_id output, e.g.
        'CPIY@3.0@0826' or '...@F'); it is decoded here so the strike/month resolve the
        right ladder contract and the `flip` honours the recorded Yes/No orientation
        (the rest of the pipeline always decodes the market_id before use). `side` selects
        the Yes/No leg in the leg's recorded (possibly flipped) terms.
        Returns a normalized dict the executor understands:
            {order_id, status, filled, fill_price, fill_size, raw}
        where status is one of filled|rejected|cancelled|error.

        VERIFY before live (open question in hedge-bailout.md): whether TWS honours
        tif='FOK' natively for FORECASTX OPT orders or emulates it. If emulated, an
        unfilled order may rest briefly — this method cancels on timeout to bound that.
        """
        assert self._ib is not None, "use ForecastExClient as an async context manager"
        if self.readonly:
            raise RuntimeError(
                "ForecastEx client is read-only; reconnect with readonly=False (and flip the "
                "Gateway Read-Only API OFF) before trading."
            )
        from ib_async import LimitOrder  # lazy: only needed to actually trade

        sym, strike, month, flip = parse_fx_market_id(symbol)
        yes_c, no_c = await self.resolve_yes_no(sym, strike, month=month)
        # get_orderbook(flip=True) swaps the recorded Yes/No vs the C(call)/P(put)
        # ladders, so the leg's `side` is in FLIPPED terms for a Below pair. Mirror
        # that swap here: flipped 'yes' is the put (no_c), flipped 'no' is the call.
        want_yes = (side == "yes") != flip   # XOR, matches boundaries._forecastex_region
        contract = yes_c if want_yes else no_c
        if contract is None:
            return {"order_id": None, "status": "error", "filled": False,
                    "fill_price": None, "fill_size": 0.0,
                    "raw": {"error": f"could not resolve {side} contract for {symbol}"}}

        order = LimitOrder("BUY", int(count), float(limit_price))
        order.tif = time_in_force  # 'FOK' — see VERIFY note above
        trade = self._ib.placeOrder(contract, order)

        # Poll to a terminal state, cancelling if the time-stop elapses.
        import asyncio
        import time as _t
        deadline = _t.monotonic() + timeout
        timed_out = False
        while not trade.isDone():
            if _t.monotonic() > deadline:
                self._ib.cancelOrder(order)
                timed_out = True
                break
            await asyncio.sleep(0.1)

        # cancelOrder is fire-and-forget: an EMULATED FOK can still fill in the cancel
        # window, and reading orderStatus once immediately would misreport a late fill as
        # zero. Wait a bounded extra window for the venue to ACK a terminal state before
        # classifying (R13).
        if timed_out:
            grace = _t.monotonic() + 2.0
            while not trade.isDone() and _t.monotonic() < grace:
                await asyncio.sleep(0.1)

        st = trade.orderStatus
        status_raw = (st.status or "").lower()
        filled_qty = float(st.filled or 0.0)
        if filled_qty >= int(count):
            status = "filled"
        elif filled_qty > 0:
            # FOK may be EMULATED for FORECASTX OPT (hedge-bailout.md): a partial fill can
            # rest, then the timeout cancelOrder above leaves us HOLDING `filled_qty`
            # contracts. Report that as filled so the executor hedges/unwinds the real
            # position instead of abandoning it as 'rejected' -> silent naked leg.
            # ponytail: over-hedge ceiling — the other leg is still sized to its own
            # contracts; size both legs to the realized min for exact partial hedging.
            status = "partial"
        elif timed_out and not trade.isDone():
            # Cancel never confirmed terminal — we CANNOT assert zero exposure on a
            # buy-only venue. Report 'unknown' so the executor escalates to manual review
            # instead of treating it as a clean no-fill.
            status = "unknown"
        elif status_raw in ("cancelled", "apicancelled", "inactive"):
            status = "cancelled"
        else:
            status = "rejected"
        return {
            "order_id": str(getattr(order, "orderId", "") or ""),
            "status": status,
            "filled": filled_qty > 0,   # any contracts actually held == a (possibly partial) fill
            "fill_price": float(st.avgFillPrice) if st.avgFillPrice else None,
            "fill_size": filled_qty,
            "raw": {"ib_status": st.status, "filled": filled_qty, "remaining": st.remaining},
        }
