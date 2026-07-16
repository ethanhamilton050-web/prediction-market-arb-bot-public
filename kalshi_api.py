"""Kalshi REST + WebSocket client.

research/kalshi-api-spec.md is the source of truth. Key points implemented here:

  - Auth: RSA-PSS / SHA-256. Three headers on EVERY request (incl. WS upgrade):
        KALSHI-ACCESS-KEY        = key id
        KALSHI-ACCESS-TIMESTAMP  = ms since epoch
        KALSHI-ACCESS-SIGNATURE  = base64(RSA-PSS-SHA256(timestamp + METHOD + path))
    The path is signed WITHOUT query params.
  - Rate limiting: a client-side token bucket avoids SELF-inflicted 429s (most ops
    cost 10 tokens; Basic tier = 200 read / 100 write tok/s). Kalshi's limit is shared
    across processes, so _request ALSO does a bounded exponential backoff-retry on 429
    (which carries no Retry-After) for the bursts one process's bucket can't see.
  - WS: orderbook_delta / ticker / fill channels. Server pings every 10s; the
    `websockets` lib answers pongs automatically. Track `seq` for gaps.

Phase 1 uses the READ paths (list markets, order books, WS subscribe). Order
placement is wired but gated behind config.EXECUTION_ENABLED at the executor.
"""
from __future__ import annotations

import asyncio
import base64
import json
import random
import time
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

import config
from orderbook import OrderBook  # shared venue-neutral order-book shape

# ---------- RSA-PSS signing ----------

def load_private_key(path):
    with open(path, "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


def sign_pss(private_key, message: str) -> str:
    signature = private_key.sign(
        message.encode("utf-8"),
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=padding.PSS.DIGEST_LENGTH,
        ),
        hashes.SHA256(),
    )
    return base64.b64encode(signature).decode("ascii")


def auth_headers(private_key, key_id: str, method: str, path: str) -> dict:
    """Build the 3 Kalshi auth headers. `path` must exclude query params."""
    ts = str(int(time.time() * 1000))
    message = ts + method.upper() + path
    return {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "KALSHI-ACCESS-SIGNATURE": sign_pss(private_key, message),
    }


# ---------- token-bucket rate limiter ----------

class TokenBucket:
    """Async token bucket mirroring Kalshi's server-side budget.

    Basic tier: 200 read / 100 write tokens per second. Most ops cost 10 tokens.
    We refill continuously and await capacity rather than risk a 429 (which has
    no Retry-After, so we'd be guessing how long to back off).
    """

    def __init__(self, rate_per_sec: float, capacity: float):
        self.rate = rate_per_sec
        self.capacity = capacity
        self.tokens = capacity
        self.updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def take(self, cost: float) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= cost:
                    self.tokens -= cost
                    return
                wait = (cost - self.tokens) / self.rate
            # Sleep OUTSIDE the lock so concurrent callers aren't fully serialized behind the
            # one waiting for tokens (which collapsed throughput to one request in flight). The
            # loop re-acquires and re-checks, so the bucket stays correct. (R28)
            await asyncio.sleep(wait)


# Basic-tier defaults; bump if the account is on a higher tier.
# ponytail: burst capped low so a single pass can't stampede Kalshi. The 200 burst let
# ~20 requests fire at once (complete_set + ingest together), tripping 429s; the sustained
# rate is unchanged. Raise READ_BURST if a pass feels slow or the account is on a higher tier.
READ_RATE, READ_BURST = 200.0, 30.0
WRITE_RATE, WRITE_BURST = 100.0, 100.0
OP_COST = 10.0

# 429 backoff-retry (R53). The token bucket stops one client from self-inflicting a 429, but
# Kalshi's limit is SHARED across processes/clients — a second reader or a cold-start burst
# still 429s, which silently truncates a discovery enumeration (observed: 97 watch sets -> 2).
# 429 carries no Retry-After, so back off exponentially (capped) and retry a bounded number of
# times before surfacing the error to the caller (which logs it and degrades on a partial pull).
RETRY_429_MAX = 3          # retries AFTER the first attempt -> 4 tries total; 429 only
RETRY_429_BASE = 0.5       # seconds: 0.5, 1.0, 2.0 ...
RETRY_429_CAP = 2.0


class KalshiClient:
    def __init__(self, *, key_id: str | None = None, private_key_path=None, env: str | None = None):
        self.key_id = key_id or config.KALSHI_API_KEY_ID
        self.env = env or config.KALSHI_ENV
        self.base = config.KALSHI_REST.get(self.env, config.KALSHI_REST["demo"])
        self._pk_path = private_key_path or config.KALSHI_PRIVATE_KEY_PATH
        self._pk = None
        self.read_bucket = TokenBucket(READ_RATE, READ_BURST)
        self.write_bucket = TokenBucket(WRITE_RATE, WRITE_BURST)
        self._client: httpx.AsyncClient | None = None

    @property
    def private_key(self):
        if self._pk is None:
            self._pk = load_private_key(self._pk_path)
        return self._pk

    async def __aenter__(self):
        self._client = httpx.AsyncClient(base_url=self.base, timeout=10.0)
        return self

    async def __aexit__(self, *exc):
        if self._client:
            await self._client.aclose()

    def _path(self, endpoint: str) -> str:
        # Full path used for signing must include the API prefix (e.g. /trade-api/v2).
        # Parse it off the base URL robustly rather than string-splitting on .com/.co.
        return urlsplit(self.base).path + endpoint

    async def _request(self, method: str, endpoint: str, *, write: bool = False,
                       params: dict | None = None, json_body: dict | None = None) -> dict:
        bucket = self.write_bucket if write else self.read_bucket
        sign_path = self._path(endpoint)
        assert self._client is not None, "use KalshiClient as an async context manager"
        for attempt in range(RETRY_429_MAX + 1):
            await bucket.take(OP_COST)
            # Re-sign every attempt: the signature embeds a fresh timestamp that a backoff
            # sleep would otherwise let go stale.
            headers = auth_headers(self.private_key, self.key_id, method, sign_path)
            headers["Content-Type"] = "application/json"
            resp = await self._client.request(
                method, endpoint, params=params, json=json_body, headers=headers
            )
            # Retry READS only. A 429 on a write (order placement) must surface immediately:
            # auto-re-POSTing risks a double order, and the executor owns write-retry semantics.
            if resp.status_code == 429 and attempt < RETRY_429_MAX and not write:
                # FULL JITTER, not a fixed backoff: independent reader PROCESSES hit the shared
                # limit together and would otherwise compute the identical sleep, stay in lockstep,
                # and re-collide on every wake. Random [0, capped-backoff] de-correlates them.
                # Worst case ~RETRY_429_CAP/attempt; a fully-saturated sequential pass can stretch,
                # so keep ONE reader — the shared server limit, not this retry, is the real cap.
                await asyncio.sleep(random.uniform(0, min(RETRY_429_CAP, RETRY_429_BASE * 2 ** attempt)))
                continue
            resp.raise_for_status()  # non-429 errors (and the final/ write 429) surface to caller
            return resp.json()

    # ---- read endpoints ----

    async def list_markets(self, *, limit: int = 100, status: str = "open",
                           series_ticker: str | None = None,
                           cursor: str | None = None) -> dict:
        """One page of /markets. Pass the response's `cursor` back in to paginate.

        Kalshi caps `limit` at 1000 and returns an empty `cursor` on the last page.
        """
        params = {"limit": limit, "status": status}
        if series_ticker:
            params["series_ticker"] = series_ticker
        if cursor:
            params["cursor"] = cursor
        return await self._request("GET", "/markets", params=params)

    async def list_events(self, *, limit: int = 100, status: str = "open",
                          series_ticker: str | None = None,
                          with_nested_markets: bool = False,
                          cursor: str | None = None) -> dict:
        """One page of /events. Pass the response's `cursor` back in to paginate.

        An EVENT groups the markets that resolve the same real-world question; when the
        event is `mutually_exclusive` those markets form a complete outcome set (a price-
        bucket ladder, a multi-candidate race). `with_nested_markets=true` embeds each
        event's markets array so the complete-set scanner can read the whole set in one call.
        """
        params: dict = {"limit": limit, "status": status}
        if series_ticker:
            params["series_ticker"] = series_ticker
        if with_nested_markets:
            params["with_nested_markets"] = "true"
        if cursor:
            params["cursor"] = cursor
        return await self._request("GET", "/events", params=params)

    async def get_event(self, event_ticker: str, *, with_nested_markets: bool = True) -> dict:
        """One event with its nested markets + the `mutually_exclusive` flag.

        Returns {"event": {..., "mutually_exclusive": bool}, "markets": [...]} (Kalshi puts
        the markets array alongside the event when with_nested_markets is set). The
        complete-set engine keys off `mutually_exclusive` and the markets' tickers — they
        all share this event_ticker, so no cross-market fuzzy matching is needed.
        """
        params = {"with_nested_markets": "true"} if with_nested_markets else None
        return await self._request("GET", f"/events/{event_ticker}", params=params)

    async def get_orderbook(self, ticker: str, *, depth: int = 10) -> OrderBook:
        data = await self._request("GET", f"/markets/{ticker}/orderbook", params={"depth": depth})
        ob = data.get("orderbook", data)
        return _parse_orderbook(ticker, ob)

    # ---- write endpoints (gated by executor; never called when EXECUTION_ENABLED is false) ----

    async def place_order(self, *, ticker: str, side: str, action: str, count: int,
                          price_dollars: str, time_in_force: str = "immediate_or_cancel",
                          order_type: str = "limit") -> dict:
        body = {
            "ticker": ticker, "side": side, "action": action,
            "count": count, "type": order_type, "time_in_force": time_in_force,
        }
        price_field = "yes_price_dollars" if side == "yes" else "no_price_dollars"
        body[price_field] = price_dollars
        return await self._request("POST", "/portfolio/orders", write=True, json_body=body)


def _parse_orderbook(ticker: str, ob: dict) -> OrderBook:
    """Parse a Kalshi orderbook payload into ascending-price ASK ladders.

    CRITICAL — Kalshi's orderbook arrays are BID ladders, not asks. `yes`/`yes_dollars`
    are resting YES bids; `no`/`no_dollars` are resting NO bids. The price to BUY a
    side (what an arb leg actually pays) is `1 - the opposite side's best bid`:
    you buy YES by matching a NO bid, and vice-versa. So the YES ask ladder is
    synthesized from NO bids and the NO ask ladder from YES bids. (Reading the YES
    bids as YES asks — the old behavior — understated buy cost and manufactured huge
    phantom edges.)

    Shapes handled, newest first:
      - prod REST: {"orderbook_fp": {"yes_dollars": [[price, size], ...], "no_dollars": ...}}
      - WS spec:   yes_dollars_fp / no_dollars_fp  (dollar floats)
      - legacy:    yes / no                         (integer cents)
    """
    ob = ob.get("orderbook_fp") or ob.get("orderbook") or ob

    def _bids(raw, *, cents: bool) -> list[tuple[float, float]]:
        out = []
        for level in raw or []:
            price = float(level[0]) / 100.0 if cents else float(level[0])
            out.append((price, float(level[1])))
        return out

    if "yes_dollars" in ob or "no_dollars" in ob:
        yes_bids = _bids(ob.get("yes_dollars"), cents=False)
        no_bids = _bids(ob.get("no_dollars"), cents=False)
    elif "yes_dollars_fp" in ob or "no_dollars_fp" in ob:
        yes_bids = _bids(ob.get("yes_dollars_fp"), cents=False)
        no_bids = _bids(ob.get("no_dollars_fp"), cents=False)
    else:
        yes_bids = _bids(ob.get("yes"), cents=True)
        no_bids = _bids(ob.get("no"), cents=True)

    # ask = 1 - opposite side's bid; sort ascending so best (cheapest) ask is first.
    yes_asks = sorted((round(1.0 - p, 4), s) for p, s in no_bids)
    no_asks = sorted((round(1.0 - p, 4), s) for p, s in yes_bids)
    return OrderBook(ticker, yes_asks, no_asks)


# ---------- WebSocket ----------

async def stream_orderbook(client: KalshiClient, market_tickers: list[str], on_message):
    """Subscribe to orderbook_delta + ticker for the given markets.

    on_message(dict) is awaited for each parsed server envelope. Tracks `seq`
    per sid; logs (does not auto-resubscribe yet) on a gap — Phase 1 is detection.
    """
    import websockets  # local import: only needed when actually streaming

    ws_url = config.KALSHI_WS.get(client.env, config.KALSHI_WS["demo"])
    sign_path = "/trade-api/ws/v2"
    headers = auth_headers(client.private_key, client.key_id, "GET", sign_path)

    async with websockets.connect(ws_url, additional_headers=headers) as ws:
        sub = {
            "id": 1, "cmd": "subscribe",
            "params": {"channels": ["orderbook_delta", "ticker"],
                       "market_tickers": market_tickers},
        }
        await ws.send(json.dumps(sub))
        last_seq: dict[int, int] = {}
        async for raw in ws:
            msg = json.loads(raw)
            sid = msg.get("sid")
            seq = msg.get("seq")
            if sid is not None and seq is not None:
                prev = last_seq.get(sid)
                if prev is not None and seq != prev + 1:
                    msg["_seq_gap"] = (prev, seq)
                last_seq[sid] = seq
            await on_message(msg)
