"""Polymarket US REST + WebSocket client (api.polymarket.us).

memory/polymarket-us-direct-api.md is the source of truth. Key points:

  - This is the NEW CFTC-registered DCM surface, NOT the legacy Polygon/USDC CLOB
    at clob.polymarket.com. Do not reuse wallet-based py-clob-client code.
  - Auth: Ed25519 keypair. SDK signs each request. We sign with `cryptography`
    (already a dep for Kalshi RSA) rather than pulling in pynacl.
  - REST: https://api.polymarket.us/v1/*  (60 req/min public).
  - WS public market data: wss://api.polymarket.us/v1/ws/markets (max 10 instruments).
  - WS private (fills, orders): wss://api.polymarket.us/v1/ws/private.

The official `polymarket-us` SDK (Py3.10+) is the recommended client; this is a
thin direct implementation so the bot has no hard SDK dependency for the read
paths. VERIFY endpoint/field names against docs.polymarket.com and the SDK README
before going live (memory note flags some sources as SEO-grade).
"""
from __future__ import annotations

import asyncio
import base64
import json
import time

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import config
from orderbook import OrderBook  # shared venue-neutral order-book shape


def load_ed25519_key(path) -> Ed25519PrivateKey:
    with open(path, "rb") as f:
        key = serialization.load_pem_private_key(f.read(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError("expected an Ed25519 private key")
    return key


def sign_ed25519(private_key: Ed25519PrivateKey, message: str) -> str:
    return base64.b64encode(private_key.sign(message.encode("utf-8"))).decode("ascii")


def auth_headers(private_key: Ed25519PrivateKey, key_id: str, method: str,
                 path: str, body: str = "") -> dict:
    """Ed25519-signed headers. Signs timestamp+METHOD+path+body (verify exact
    canonical form against the SDK before live — endpoints may differ)."""
    ts = str(int(time.time() * 1000))
    message = ts + method.upper() + path + body
    return {
        "POLY-ACCESS-KEY": key_id,
        "POLY-ACCESS-TIMESTAMP": ts,
        "POLY-ACCESS-SIGNATURE": sign_ed25519(private_key, message),
    }


# 60 req/min public REST -> ~1/sec. Use a simple token bucket to stay under.
class MinuteRateLimiter:
    def __init__(self, per_minute: int = 60):
        self.rate = per_minute / 60.0
        self.capacity = float(per_minute)
        self.tokens = float(per_minute)
        self.updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def take(self, cost: float = 1.0) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= cost:
                    self.tokens -= cost
                    return
                await asyncio.sleep((cost - self.tokens) / self.rate)


class PolymarketClient:
    def __init__(self, *, key_id: str | None = None, private_key_path=None):
        self.key_id = key_id or config.POLYMARKET_API_KEY_ID
        self.base = config.POLYMARKET_REST
        self._pk_path = private_key_path or config.POLYMARKET_ED25519_PRIVATE_KEY_PATH
        self._pk: Ed25519PrivateKey | None = None
        self.limiter = MinuteRateLimiter(60)
        self._client: httpx.AsyncClient | None = None

    @property
    def private_key(self) -> Ed25519PrivateKey:
        if self._pk is None:
            self._pk = load_ed25519_key(self._pk_path)
        return self._pk

    async def __aenter__(self):
        self._client = httpx.AsyncClient(base_url=self.base, timeout=10.0)
        return self

    async def __aexit__(self, *exc):
        if self._client:
            await self._client.aclose()

    async def _request(self, method: str, endpoint: str, *, params: dict | None = None,
                       json_body: dict | None = None) -> dict:
        await self.limiter.take()
        body = json.dumps(json_body) if json_body is not None else ""
        path = "/v1" + endpoint
        headers = auth_headers(self.private_key, self.key_id, method, path, body)
        headers["Content-Type"] = "application/json"
        assert self._client is not None, "use PolymarketClient as an async context manager"
        resp = await self._client.request(
            method, endpoint, params=params, json=json_body, headers=headers
        )
        resp.raise_for_status()
        return resp.json()

    # ---- read endpoints ----

    async def list_markets(self, *, limit: int = 100) -> dict:
        return await self._request("GET", "/markets", params={"limit": limit})

    async def get_market(self, market_id: str) -> dict:
        return await self._request("GET", f"/markets/{market_id}")

    async def get_orderbook(self, market_id: str) -> OrderBook:
        data = await self._request("GET", f"/markets/{market_id}/orderbook")
        return _parse_orderbook(market_id, data.get("orderbook", data))

    # ---- write endpoints (executor-gated) ----

    async def place_order(self, *, market_id: str, side: str, action: str,
                          size: float, price: float, time_in_force: str = "fill_or_kill") -> dict:
        body = {
            "market_id": market_id, "side": side, "action": action,
            "size": size, "price": price, "time_in_force": time_in_force,
        }
        return await self._request("POST", "/orders", json_body=body)


def _parse_orderbook(market_id: str, ob: dict) -> OrderBook:
    def _levels(raw) -> list[tuple[float, float]]:
        out = [(float(lvl[0]), float(lvl[1])) for lvl in (raw or [])]
        return sorted(out, key=lambda x: x[0])
    return OrderBook(market_id, _levels(ob.get("yes") or ob.get("yes_asks")),
                     _levels(ob.get("no") or ob.get("no_asks")))


async def stream_markets(client: PolymarketClient, market_ids: list[str], on_message):
    """Subscribe to the public market-data WS. Max 10 instruments per connection."""
    import websockets

    if len(market_ids) > config.POLYMARKET_MAX_INSTRUMENTS_PER_WS:
        raise ValueError(
            f"max {config.POLYMARKET_MAX_INSTRUMENTS_PER_WS} instruments per Polymarket WS connection"
        )
    async with websockets.connect(config.POLYMARKET_WS_MARKETS) as ws:
        await ws.send(json.dumps({"type": "subscribe", "markets": market_ids}))
        async for raw in ws:
            await on_message(json.loads(raw))
