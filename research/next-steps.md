# What to build, what to reuse

*Updated 2026-05-28 after the venue pivot. v1 = Kalshi + ForecastEx single-bucket only. Polymarket dormant, sportsbooks deferred, CDNA dropped. See `memory/polymarket-replacement-strategy.md` for the rationale.*

## Reuse from `../Arbitrage Bot/`

| File | Reuse plan |
|---|---|
| `arb_scanner.py` | Math lifted; binary YES/NO + tax-bucket field already implemented. |
| `database.py` | Lifted; added `platform` and `tax_bucket` columns. |
| `discord_alerter.py` | Lifted (outbound webhook). **Needs extension** → 5-channel bidirectional bus (`discord_bus.py`) for the approval layer. |
| `dashboard.py` + templates | Lifted as-is; customize cards for predmarket context. |
| `config.py` / `.env` | Lifted; needs `IBKR_*` keys added for ForecastEx. |
| `live.py` | Lift polling-loop structure; replace polling with WS subs. |

## Code state — v1

| Module | Status |
|---|---|
| `kalshi_api.py` | **DONE** — REST + WS, RSA-PSS-SHA256, token-bucket rate limiter |
| `polymarket_api.py` | **DONE but DORMANT** — gated behind `EXECUTION_ENABLED`; reactivates when operator KYC clears |
| `forecastex_api.py` | **TODO** — IBKR TWS API via `ib_insync` (socket protocol, not REST) |
| `event_matcher.py` | DONE — extend to register ForecastEx markets |
| `ingest.py` | DONE — extend with ForecastEx WS stream |
| `fees.py` | DONE — extend with ForecastEx fee model |
| `executor.py` | DONE — `(forecastex, kalshi)` already in time-stop table at 15s |
| `geofence.py` | DONE — `{NJ, NY, PA}` allow-list |
| `tax_ledger.py` | DONE — Form 8949 / Form 6781 / Schedule 1 lines |
| `discord_bus.py` | **TODO** — bidirectional 5-channel bus (replaces `discord_alerter.py` webhook) |
| `approvals.py` | **TODO** — Discord pre-approval sessions, SQLite-backed, 3rd preflight gate (see `memory/discord-approval-design.md`) |

## v1 build order

Collapsed from 13 steps to 6. Polymarket signup, sportsbook signup, and detection-vs-Polymarket phases removed.

1. **Operator setup** (you do): IBKR account + Discord server/bot + Kalshi demo flow. See `SESSION_HANDOFF` for the checklist.
2. **Code**: `forecastex_api.py` — read paths first (orderbook, markets); order placement gated behind the executor.
3. **Code**: extend `event_matcher.py` to register ForecastEx; extend `ingest.py` ForecastEx WS stream; update `data/event_map.json` with real Kalshi↔ForecastEx market IDs (replace placeholders).
4. **Validate**: run `safety/market-pairing-procedure.md` on the top 3 ForecastEx↔Kalshi candidates from the shortlist. Store approval records under `safety/approved-pairs/`.
5. **Measurement window (2-3 weeks)**: detection-only. Log would-be arbs, frequency, edge distribution, simulated failure-mode counts. **Do not skip** — this is the data that decides scale-vs-pivot.
6. **Go-live**: build `approvals.py` + `discord_bus.py`; flip `EXECUTION_ENABLED=true` at $25 max stake; playbook B + E wired.

**Open sequencing question:** build the Discord approval layer **before** step 5 (so the executor's third gate is in place when detection starts pumping data into Discord) or **after** step 5 (defer the bidirectional Discord build, ship detection-only sooner). Operator preference signals "before" — Discord as record-keeper means it's the operational interface from day one.

## Tooling stack — locked 2026-05-28

| Layer | Choice |
|---|---|
| Language | Python 3.11+ |
| Concurrency | `asyncio` |
| HTTP | `httpx` (async) |
| WebSocket | `websockets` |
| DB | SQLite stdlib + raw SQL |
| Kalshi auth | `cryptography` (RSA-PSS-SHA256) |
| Polymarket auth | `cryptography` (Ed25519) — code dormant |
| ForecastEx | `ib_insync` (TWS socket) — verify maintenance status before depending |
| Config | `python-dotenv` |
| Dashboard | Flask |
| Discord | `discord.py` bidirectional bot (supersedes outbound-only webhook) |
| Testing | `pytest` + `pytest-asyncio` |
| Lint | `ruff` |

Phase 2/3 sportsbook aggregator (SportsGameOdds $99/mo) parked until `OPERATOR_TAX_MODE` flips.

## Open questions

- [ ] Does ForecastEx catalog actually overlap with Kalshi as expected (politics/CPI/jobs/Fed)? Verify before writing the arb-scanner extension.
- [ ] Does IBKR charge a market-data subscription for ForecastEx? Free brokerage ≠ free data.
- [ ] Build order: Discord approval layer before or after detection-only measurement window?
- [ ] Bailout budget %: 0.5% reasonable for ForecastEx pair? Tune during measurement window.
- [ ] When does Polymarket Android KYC ship? Re-check quarterly.
- [ ] Are there single-bucket venue 3 candidates? `Limitless` and `Opinion` exist with public APIs but are NOT CFTC DCMs — both fall in a different tax bucket. Recheck post-CPA when cross-bucket might unlock them.
