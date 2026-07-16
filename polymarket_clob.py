"""Polymarket CLOB read client — PUBLIC endpoints only (no wallet, no key, no money).

This is the on-chain polymarket.com surface (gamma-api + clob.polymarket.com),
confirmed live 2026-06-29. It is NOT the api.polymarket.us DCM that the older
`polymarket_api.py` targets — different API, different auth. See memory
`polymarket-access-approved.md`.

Reads are fully public, so this whole file runs with no credentials. Order
placement is deliberately absent: it needs EIP-712 wallet signing, which is the
official `py-clob-client`'s job — don't hand-roll wallet crypto here.

ponytail: httpx only — no SDK, no rate-limiter, no config wiring. The lazy floor
that proves the venue works. Add a limiter if scans 429, add config if the base
URLs ever need overriding (they're fixed public endpoints, so they don't yet).
"""
from __future__ import annotations

import json
from dataclasses import dataclass

import httpx

from orderbook import OrderBook

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"


def _ladder(levels) -> list[tuple[float, float]]:
    """[{price,size}] -> [(price, size)] ascending by price (so [0] = best buy cost)."""
    out = [(float(lvl["price"]), float(lvl["size"])) for lvl in (levels or [])]
    out.sort(key=lambda x: x[0])
    return out


@dataclass
class PolyMarket:
    condition_id: str          # 0x... — the CLOB book's `market` field
    question: str
    slug: str
    outcomes: list[str]        # e.g. ["Yes", "No"] / ["Over", "Under"]
    token_ids: list[str]       # one CLOB token per outcome, SAME order as `outcomes`
    best_bid: float | None
    best_ask: float | None
    volume: float
    end_date: str | None
    enable_order_book: bool


def _market(m: dict) -> PolyMarket:
    def _loads(v):
        return json.loads(v) if isinstance(v, str) else (v or [])

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    return PolyMarket(
        condition_id=m.get("conditionId", ""),
        question=m.get("question", ""),
        slug=m.get("slug", ""),
        outcomes=_loads(m.get("outcomes")),
        token_ids=_loads(m.get("clobTokenIds")),
        best_bid=_f(m.get("bestBid")),
        best_ask=_f(m.get("bestAsk")),
        volume=_f(m.get("volume")) or 0.0,
        end_date=m.get("endDate"),
        enable_order_book=bool(m.get("enableOrderBook")),
    )


class PolymarketCLOB:
    """Read-only client for the public Gamma + CLOB endpoints."""

    def __init__(self, *, timeout: float = 15.0):
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(timeout=self._timeout, headers={"User-Agent": "arb-bot"})
        return self

    async def __aexit__(self, *exc):
        if self._client:
            await self._client.aclose()

    async def _get(self, base: str, path: str, **params) -> dict | list:
        assert self._client is not None, "use PolymarketCLOB as an async context manager"
        r = await self._client.get(base + path, params=params or None)
        r.raise_for_status()
        return r.json()

    async def list_markets(self, *, limit: int = 100, active: bool = True,
                           closed: bool = False, order: str = "volume") -> list[PolyMarket]:
        data = await self._get(GAMMA, "/markets", limit=limit, active=str(active).lower(),
                               closed=str(closed).lower(), order=order, ascending="false")
        rows = data if isinstance(data, list) else data.get("data", [])
        return [_market(m) for m in rows]

    async def get_book(self, token_id: str) -> list[tuple[float, float]]:
        """Ascending ask ladder for one outcome token (the cost to BUY that outcome)."""
        book = await self._get(CLOB, "/book", token_id=token_id)
        return _ladder(book.get("asks"))

    async def get_orderbook(self, yes_token_id: str, no_token_id: str,
                            market_id: str = "") -> OrderBook:
        """Venue-neutral OrderBook for a binary market's two outcome tokens.

        ponytail: two GETs; switch to POST /books (batch) only if scan volume 429s.
        """
        yes = await self.get_book(yes_token_id)
        no = await self.get_book(no_token_id)
        return OrderBook(market_id or yes_token_id, yes, no)


async def _selfcheck() -> None:
    """Live read against the real API — proves the venue works end-to-end. No auth, no money."""
    async with PolymarketCLOB() as poly:
        markets = await poly.list_markets(limit=25)
        assert markets, "gamma returned no markets"
        m = next((x for x in markets if x.enable_order_book and len(x.token_ids) == 2), None)
        assert m, "no order-book-enabled binary market in sample"

        ob = await poly.get_orderbook(m.token_ids[0], m.token_ids[1], market_id=m.condition_id)
        assert ob.yes == sorted(ob.yes), "yes ladder not ascending"
        assert ob.no == sorted(ob.no), "no ladder not ascending"
        ya, na = ob.best_yes_ask(), ob.best_no_ask()
        for side in (ya, na):
            if side:
                assert 0.0 < side[0] <= 1.0, f"ask out of (0,1]: {side}"

        print(f"OK  {m.question!r}")
        print(f"    outcomes={m.outcomes}  vol=${m.volume:,.0f}  ends={m.end_date}")
        print(f"    best {m.outcomes[0]} ask: {ya}")
        print(f"    best {m.outcomes[1]} ask: {na}")
        if ya and na:
            print(f"    buy-both cost: {ya[0] + na[0]:.3f}  (single-venue arb if < 1.00 after fees)")
        print(f"    sampled {len(markets)} markets, picked first tradable binary")


if __name__ == "__main__":
    import asyncio

    asyncio.run(_selfcheck())
