# Kalshi API Technical Spec

## TL;DR — Is this good enough for sub-second arb?

**Yes, with caveats.** Kalshi exposes a WebSocket `orderbook_delta` channel that streams full-depth book snapshots + incremental deltas, a `ticker` channel for top-of-book quote changes, and a private `fill` channel for execution acks. Latency is bounded by a 10s server ping (you can detect dead connections fast), and writes use a token-bucket with 2s burst capacity. The realistic ceiling on Basic tier is ~10 orders/sec (100 write tokens / 10 per order); Advanced tier gets ~30 orders/sec, Premier 100/sec. That is plenty for one-leg execution on a detected arb. Two gotchas: (1) auth is required even for public market data over WS, so there is no totally anonymous data feed; (2) rate-limit responses give `429` with no `Retry-After`, so you must track your own token budget client-side.

## REST API

- **Production base:** `https://external-api.kalshi.com/trade-api/v2`
- **Demo base:** `https://external-api.demo.kalshi.co/trade-api/v2`

### Rate limits (token bucket, per-second)

Separate read and write budgets. Most ops cost **10 tokens**; cancels, single-order reads, quotes are cheaper. Batch endpoints bill per item (25 orders = 250 tokens).

| Tier | Read tok/s | Write tok/s | Burst (write) |
|---|---|---|---|
| Basic | 200 | 100 | 1s |
| Advanced | 300 | 300 | 2s |
| Premier | 1,000 | 1,000 | 2s |
| Paragon | 2,000 | 2,000 | 2s |
| Prime | 4,000 | 4,000 | 2s |

Over-limit returns `429 {"error":"too many requests"}` — **no `Retry-After` header**. Live budget visible at `GET /portfolio/account/api-limits`; non-default per-endpoint costs at `GET /account/non-default-endpoint-costs`.

## Authentication — RSA, not HMAC

Confirmed RSA-PSS / SHA-256. Required on every request (including WebSocket handshake):

- `KALSHI-ACCESS-KEY` — Key ID
- `KALSHI-ACCESS-TIMESTAMP` — ms since epoch
- `KALSHI-ACCESS-SIGNATURE` — base64( RSA-PSS-SHA256( timestamp + METHOD + path ) )

**Sign the path without query params.** Keys are generated at `kalshi.com/account/profile` -> "Create New API Key". Private key is shown once. Demo and prod use separate keys.

## WebSocket

- **Prod:** `wss://external-api-ws.kalshi.com/trade-api/ws/v2`
- **Demo:** `wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2`
- **Auth:** same 3 RSA headers on the upgrade request, signing `GET` + `/trade-api/ws/v2`.
- **Keep-alive:** server sends WS ping frame (opcode `0x9`, body `heartbeat`) every **10 seconds**; client lib must respond with pong. Most libs (Python `websockets`, ws-node) handle this automatically.
- **Sequence numbers:** every msg carries `seq`; check for gaps and resubscribe with `get_snapshot` if you miss one. Error code `25` = subscription event buffer overflow (subscribe to fewer markets per connection).
- **One WS connection per API key** for FIX; WS limit not stated but plan to multiplex.

### Channels

Private (per-user data): `orderbook_delta`, `fill`, `user_orders`, `market_positions`, `order_group_updates`, `communications`
Public (market data, still requires auth header): `ticker`, `trade`, `market_lifecycle_v2`, `multivariate_market_lifecycle`, `multivariate`

### Subscribe / control messages

```json
{ "id": 1, "cmd": "subscribe",
  "params": { "channels": ["orderbook_delta"], "market_ticker": "KXPRESDEM-24" } }

{ "id": 2, "cmd": "subscribe",
  "params": { "channels": ["fill","ticker"], "market_tickers": ["KXNFL-25","KXFED-DEC25"] } }

{ "id": 3, "cmd": "list_subscriptions" }
{ "id": 4, "cmd": "update_subscription",
  "params": { "sid": 1, "action": "add_markets", "market_tickers": ["NEWMKT"] } }
{ "id": 5, "cmd": "unsubscribe", "params": { "sids": [1,2] } }
```

Server envelopes: `{"id":1,"type":"subscribed","msg":{"channel":"orderbook_delta","sid":1}}` or `{"id":1,"type":"error","msg":{"code":6,"msg":"Already subscribed"}}`.

### Orderbook depth — full book, aggregated

Snapshot lists every price level. Deltas are per-level diffs. Not just top-of-book.

```json
{ "type": "orderbook_snapshot", "sid": 2, "seq": 2,
  "msg": {
    "market_ticker": "FED-23DEC-T3.00",
    "yes_dollars_fp": [["0.0800","300.00"],["0.2200","333.00"]],
    "no_dollars_fp":  [["0.5400","20.00"], ["0.5600","146.00"]]
  } }

{ "type": "orderbook_delta", "sid": 2, "seq": 3,
  "msg": {
    "market_ticker": "FED-23DEC-T3.00",
    "price_dollars": "0.960", "delta_fp": "-54.00",
    "side": "yes", "ts_ms": 1669149841000
  } }
```

Pairs are `[price_dollars, size_fp]`. Apply deltas to your local book; `delta_fp` is signed.

### Ticker channel

Pushes whenever any field changes — `yes_bid_dollars`, `yes_ask_dollars`, `yes_bid_size_fp`, `yes_ask_size_fp`, `price_dollars`, `volume_fp`, `open_interest_fp`, `last_trade_size_fp`, `ts_ms`. Use this for cheap quote-driven arb signals; use `orderbook_delta` when you need depth for sizing.

## Orders

`POST /trade-api/v2/portfolio/orders`. Required: `ticker`, `side` (`yes`|`no`), `action` (`buy`|`sell`), `count` (int >=1) or `count_fp`. Order types: `limit` (with `yes_price_dollars` / `no_price_dollars`) or `market`.

**Time-in-force:** `good_till_canceled` (default), `immediate_or_cancel`, `fill_or_kill`. Optional: `expiration_ts` (Unix sec for GTC), `post_only` (boolean), `buy_max_cost` (cents — forces FOK).

Responses: `201` ok, `400` bad input, `401` auth fail, `409` conflict / order limit, `429` rate, `500` server.

```bash
curl -X POST https://external-api.kalshi.com/trade-api/v2/portfolio/orders \
  -H "KALSHI-ACCESS-KEY: $KEY_ID" \
  -H "KALSHI-ACCESS-TIMESTAMP: $TS" \
  -H "KALSHI-ACCESS-SIGNATURE: $SIG" \
  -H "Content-Type: application/json" \
  -d '{"ticker":"KXNFL-25-KCDEN","side":"yes","action":"buy",
       "type":"limit","count":10,"yes_price_dollars":"0.47",
       "time_in_force":"immediate_or_cancel"}'
```

## Common rejection codes (FIX, same semantics on REST 400/409)

1=invalid symbol, 2=exchange closed, 3=size/balance limit, 6=duplicate ClOrdID, 8=stale (clock drift >30s), 11=amendment mismatch. Clock sync via NTP is mandatory — `SendingTime` must be within 30s.

## Demo environment

`demo.kalshi.co` site, separate signup. Mock funds. Market data mirrors prod. Same API contract, different keys. Use it for full integration tests including order placement.

## REST-only vs WS-only

- **WS only:** real-time `orderbook_delta`, `ticker`, `fill`, `user_orders` streams; only way to get sub-second updates.
- **REST only:** order placement / amend / cancel, account/balance, historical trades, market metadata listing, key management, batch order ops.
- Market data over REST is snapshot-style and counts against the **read budget**, so for arb detection always prefer WS.

## Sources

- https://docs.kalshi.com/getting_started/rate_limits.md
- https://docs.kalshi.com/getting_started/api_keys.md
- https://docs.kalshi.com/getting_started/api_environments.md
- https://docs.kalshi.com/getting_started/demo_env.md
- https://docs.kalshi.com/getting_started/quick_start_websockets.md
- https://docs.kalshi.com/websockets/websocket-connection.md
- https://docs.kalshi.com/websockets/orderbook-updates.md
- https://docs.kalshi.com/websockets/market-ticker.md
- https://docs.kalshi.com/websockets/connection-keep-alive.md
- https://docs.kalshi.com/api-reference/orders/create-order.md
- https://docs.kalshi.com/fix/error-handling.md
- https://docs.kalshi.com/llms.txt
