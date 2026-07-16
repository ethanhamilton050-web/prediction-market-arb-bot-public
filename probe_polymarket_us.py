"""Host-only read-only probe: does the regulated Polymarket US DCM public API work, and
what is the real market/orderbook shape? (No account, no keys, no money.)

Polymarket US (api.polymarket.us, QCX LLC — a CFTC DCM/DCO) opened to US retail in 2026
(waitlist removed).

*** FINDING 2026-07-08: the docs are WRONG about public reads. ***
docs.polymarket.us/api-reference/authentication says "public endpoints like market data and
events don't need [a key]", but EVERY endpoint hit here (GET /v1/markets, /v1/events, with or
without params) returns HTTP 401 body "Missing required API key headers". So market DATA is
NOT public — you cannot read anything until the operator (1) completes iOS-app KYC and (2)
mints Ed25519 keys at polymarket.us/developer. Nothing (ingest client, overlap analysis,
unit/scale confirmation) can be built or tested pre-onboarding. Contrast Limitless and the
crypto polymarket.com, whose reads ARE public.

This probe stays as the post-onboarding preflight: once keys exist, add the three signed
headers (X-PM-Access-Key / X-PM-Timestamp / X-PM-Signature; sign timestamp+method+path with
Ed25519, <30s clock skew) and it will resolve the two gaps the docs leave open:
  * price UNITS/scale on the book (px is an "Amount {value, currency}" — dollars 0-1? cents?);
  * how a binary market's YES/NO is represented (one slug with bids/offers, or two slugs).
Do NOT hand-roll the signing untested here (the R2 landmine) — use the official polymarket-us
SDK or verify the header scheme against a live key first.

    py probe_polymarket_us.py     # currently 401s by design until keys are wired in

Read-only: only GET /v1/markets and /v1/markets/{slug}/book. Never places an order.
"""
from __future__ import annotations

import asyncio

import httpx

BASE = "https://api.polymarket.us"


def _px(entry: dict) -> str:
    """A book BookEntry px is an Amount {value, currency}; be defensive about shape."""
    p = entry.get("px")
    if isinstance(p, dict):
        return f"{p.get('value')}{p.get('currency', '')}"
    return str(p)


async def _probe() -> None:
    async with httpx.AsyncClient(base_url=BASE, timeout=25.0,
                                 headers={"User-Agent": "arb-bot"}) as c:
        # 1. public market list
        r = await c.get("/v1/markets", params={"active": "true", "limit": 8})
        print(f"GET /v1/markets -> HTTP {r.status_code}")
        r.raise_for_status()
        body = r.json()
        markets = body if isinstance(body, list) else body.get("data") or body.get("markets") or []
        print(f"got {len(markets)} markets (top-level keys: {list(body)[:6] if isinstance(body, dict) else 'list'})")

        cats: dict[str, int] = {}
        first_slug = None
        for m in markets:
            cat = m.get("category") or m.get("subcategory") or "?"
            cats[cat] = cats.get(cat, 0) + 1
            if first_slug is None:
                first_slug = m.get("slug")
            print(f"  [{cat}] slug={m.get('slug')!r} q={str(m.get('question'))[:60]!r}")
            print(f"       bestBid={m.get('bestBid')} bestAsk={m.get('bestAsk')} "
                  f"tick={m.get('orderPriceMinTickSize')} minQty={m.get('minimumTradeQty')} "
                  f"active={m.get('active')} closed={m.get('closed')}")
        print(f"\ncategories in sample: {cats}")

        # 2. public order book for the first market -> resolve units + bids/offers shape
        if first_slug:
            rb = await c.get(f"/v1/markets/{first_slug}/book")
            print(f"\nGET /v1/markets/{first_slug}/book -> HTTP {rb.status_code}")
            rb.raise_for_status()
            book = rb.json()
            md = book.get("marketData", book)
            bids = md.get("bids") or []
            offers = md.get("offers") or md.get("asks") or []
            print(f"  state={md.get('state')}  bids={len(bids)}  offers={len(offers)}")
            print(f"  top bids:   {[(_px(b), b.get('qty')) for b in bids[:3]]}")
            print(f"  top offers: {[(_px(o), o.get('qty')) for o in offers[:3]]}")
            print("  -> interpret: offers[0] px is the cost to BUY; if value is 0..1 it's dollars, "
                  "if ~1..99 it's cents. bids+offers both present = explicit asks (no synth needed).")

        # 3. does anything non-sports exist? probe a finance/crypto category filter
        for cat in ("Crypto", "Finance", "Economics", "Politics"):
            rc = await c.get("/v1/markets", params={"active": "true", "limit": 3, "categories": cat})
            n = 0
            if rc.status_code == 200:
                cb = rc.json()
                rows = cb if isinstance(cb, list) else cb.get("data") or cb.get("markets") or []
                n = len(rows)
            print(f"category {cat!r}: HTTP {rc.status_code}, {n} active market(s)")


if __name__ == "__main__":
    asyncio.run(_probe())
