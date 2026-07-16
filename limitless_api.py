"""Limitless Exchange read client — PUBLIC endpoints only (no wallet, no key, no money).

Limitless is an on-chain (Base) prediction market with a CLOB and an AMM. Public
market data is fully open; only order placement needs a wallet + EIP-712 signing.
Confirmed against the live OpenAPI spec 2026-06-29 (api.limitless.exchange).

Reads only, deliberately:
- CLOB markets expose a single folded YES-book at /markets/{slug}/orderbook —
  `asks` = cost to BUY yes, `bids` = offers to SELL yes (= BUY no at 1-price).
  AMM markets return 400 there; their price lives in the market's `prices` field.
- Order placement is absent on purpose: it needs EIP-712 order signing against the
  Limitless exchange contract (the official SDK's job). Don't hand-roll wallet crypto
  here, and don't enable trading before the tax-bucket call (Limitless is NOT a CFTC
  DCM — different bucket than Kalshi; single-bucket default is locked until the CPA).

ponytail: httpx only — no SDK, no rate-limiter, no config wiring. The lazy floor that
proves the venue reads end-to-end (mirrors polymarket_clob.py). Add a limiter if scans
429; add config if the base URL ever needs overriding (it's a fixed public host).
"""
from __future__ import annotations

from dataclasses import dataclass

import httpx

from orderbook import OrderBook

BASE = "https://api.limitless.exchange"


def _f(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@dataclass
class LimitlessMarket:
    slug: str
    address: str            # 0x... market contract
    condition_id: str       # 0x... CTF condition id
    title: str
    trade_type: str         # "clob" | "amm" | "group"
    market_type: str        # "single" | group kinds
    yes_token: str          # CTF token id for the YES outcome
    no_token: str           # CTF token id for the NO outcome
    yes_price: float | None  # display midpoint, normalized to 0..1 (NOT for arb math)
    no_price: float | None
    volume: float
    categories: list[str]
    expiration_ts: int | None  # epoch ms
    # Resolution source — the cross-venue trap. Pairing a Limitless market with a
    # Kalshi one is only a real hedge if BOTH resolve off the same feed at the same
    # time. Limitless uses Pyth (chartSource/symbol here); Kalshi crypto uses CME CF
    # BRTI, equities the official close. Check this before treating any pair as an arb.
    oracle: dict

    @property
    def is_clob(self) -> bool:
        return self.trade_type == "clob"

    @property
    def oracle_symbol(self) -> str | None:
        return self.oracle.get("symbol")


def _norm_price(v) -> float | None:
    """`prices` comes back as a fraction for CLOB ([0.1,0.9]) but percent for AMM
    ([42.8,57.2]); normalize both to 0..1. Display only — arb math uses the book."""
    p = _f(v)
    if p is None:
        return None
    return p / 100.0 if p > 1.0 else p


def _market(m: dict) -> LimitlessMarket:
    prices = m.get("prices") or []
    tokens = m.get("tokens") or {}
    return LimitlessMarket(
        slug=m.get("slug", ""),
        address=m.get("address", ""),
        condition_id=m.get("conditionId", ""),
        title=m.get("title", ""),
        trade_type=(m.get("tradeType") or "").lower(),
        market_type=(m.get("marketType") or "").lower(),
        yes_token=str(tokens.get("yes", "")),
        no_token=str(tokens.get("no", "")),
        yes_price=_norm_price(prices[0]) if len(prices) > 0 else None,
        no_price=_norm_price(prices[1]) if len(prices) > 1 else None,
        volume=_f(m.get("volumeFormatted")) or 0.0,
        categories=m.get("categories") or [],
        expiration_ts=m.get("expirationTimestamp"),
        oracle=m.get("priceOracleMetadata") or {},
    )


class LimitlessClient:
    """Read-only client for the public Limitless REST endpoints."""

    def __init__(self, *, timeout: float = 15.0):
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            base_url=BASE, timeout=self._timeout, headers={"User-Agent": "arb-bot"}
        )
        return self

    async def __aexit__(self, *exc):
        if self._client:
            await self._client.aclose()

    async def _get(self, path: str, **params) -> dict | list:
        assert self._client is not None, "use LimitlessClient as an async context manager"
        r = await self._client.get(path, params=params or None)
        r.raise_for_status()
        return r.json()

    async def list_active_markets(self, *, trade_type: str | None = "clob",
                                  limit: int = 25, page: int = 1) -> list[LimitlessMarket]:
        """Active, unresolved markets. `trade_type="clob"` keeps only order-book markets
        (the only ones with a tradable book); pass None for everything. The API caps
        `limit` at 25 per page — paginate for more."""
        params = {"limit": min(limit, 25), "page": page}
        if trade_type:
            params["tradeType"] = trade_type
        data = await self._get("/markets/active", **params)
        rows = data.get("data", []) if isinstance(data, dict) else (data or [])
        return [_market(m) for m in rows]

    async def get_market(self, address_or_slug: str) -> LimitlessMarket:
        data = await self._get(f"/markets/{address_or_slug}")
        return _market(data)

    async def get_orderbook(self, slug: str, market_id: str = "") -> OrderBook:
        """Venue-neutral OrderBook for one CLOB market's single folded YES-book.

        yes ladder = `asks` (cost to BUY yes, ascending).
        no ladder  = `bids` mapped through the complement (BUY no == SELL yes at 1-price),
                     so best no-ask = 1 - best yes-bid. Sound for a binary market whose
                     complete set redeems for $1.

        ponytail: derives the no side from the yes book via the 1-p complement. If
        Limitless ever exposes an independent no-token book, fetch it instead of deriving.
        """
        book = await self._get(f"/markets/{slug}/orderbook")
        return _book(market_id or slug, book)


def _book(market_id: str, book: dict) -> OrderBook:
    """Pure parse of the raw `{"asks": [...], "bids": [...]}` payload into an OrderBook.

    ponytail: size is returned raw (6-dec USDC-scaled, e.g. 100000000 == 100); left
    unscaled because price-based detection doesn't need it. Divide by the collateral
    decimals when depth/fill math actually lands.
    """
    asks = book.get("asks") or []
    bids = book.get("bids") or []

    yes = sorted(
        (float(a["price"]), float(a["size"])) for a in asks
    )
    no = sorted(
        (1.0 - float(b["price"]), float(b["size"])) for b in bids
    )
    return OrderBook(market_id, yes, no)


async def _selfcheck() -> None:
    """Live read against the real API — proves the venue reads end-to-end. No auth, no money."""
    async with LimitlessClient() as lim:
        markets = await lim.list_active_markets(trade_type="clob")
        assert markets, "no active CLOB markets returned"
        assert all(m.is_clob for m in markets), "tradeType=clob filter leaked non-clob markets"
        assert all(m.yes_token and m.no_token for m in markets), "market missing yes/no token ids"

        # Many auto-recurring markets have empty live books — find one that doesn't.
        m, ob = None, None
        for cand in sorted(markets, key=lambda x: x.volume, reverse=True):
            book = await lim.get_orderbook(cand.slug, market_id=cand.address)
            if book.yes or book.no:
                m, ob = cand, book
                break
        assert m and ob, "no CLOB market with a non-empty book in the active page"

        assert ob.yes == sorted(ob.yes), "yes ladder not ascending"
        assert ob.no == sorted(ob.no), "no ladder not ascending"
        ya, na = ob.best_yes_ask(), ob.best_no_ask()
        for side in (ya, na):
            if side:
                assert 0.0 <= side[0] <= 1.0, f"price out of [0,1]: {side}"

        print(f"OK  {m.title!r}")
        print(f"    slug={m.slug}  cats={m.categories}  vol=${m.volume:,.2f}")
        print(f"    resolves off: {m.oracle.get('chartSource')} / {m.oracle_symbol}  "
              "(must match Kalshi's feed to be a real cross-venue hedge)")
        print(f"    display prices: yes={m.yes_price}  no={m.no_price}")
        print(f"    best yes ask: {ya}")
        print(f"    best no  ask: {na}  (= 1 - best yes bid)")
        if ya and na:
            print(f"    buy-both cost: {ya[0] + na[0]:.3f}  (== 1 + spread for one folded book; "
                  "real arb is cross-venue vs Kalshi)")
        print(f"    sampled {len(markets)} CLOB markets, priced the first with depth")


if __name__ == "__main__":
    import asyncio

    asyncio.run(_selfcheck())
