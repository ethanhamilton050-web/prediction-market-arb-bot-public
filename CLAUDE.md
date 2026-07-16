# Prediction Market Arb Bot

Cross-venue prediction-market arbitrage: Kalshi ↔ ForecastEx (via the shared
IBKR Gateway, ib_async) is the live v1 pair. Polymarket code is present but
dormant (KYC-blocked); Limitless is being probed. Detection-only posture with a
Discord approval layer, SQLite position/tax ledger, Flask dashboard.

Session handoffs live at root as `SESSION_HANDOFF_<date>.md`, each superseding
the last. **Current: SESSION_HANDOFF_2026-07-16.md** (the 2026-07-08 one still
holds the open "Still host-only" operator TODO list). Read it before starting work.

## Run / test — the session-exit bar

- `py -m pytest -q` → all pass (~249; pyproject sets pythonpath=["."],
  asyncio_mode=auto). Run before AND after changes.
- `py -m ruff check .` → clean (line-length 100, target py311 even though the
  runtime is 3.14 — the `fromisoformat` 'Z' parsing is deliberate).
- Runs on the WINDOWS HOST, never a container: IBKR Gateway at
  IBKR_TWS_HOST=127.0.0.1 (a past session set host.docker.internal — wrong,
  reverted). No .venv: install with `py -m pip install -r requirements.txt`.
- Entry points: `Start Bot.bat` / `py start.py` (menu), `py live.py --once`
  (single scan), `py discord_bot.py` (approvals), `py dashboard.py` (Flask).

## Safety posture — real money is behind these rules

- `EXECUTION_ENABLED=false`. Detection-only. **Never flip it on, never bypass
  `event_matcher.gate()`, never add a file to safety/approved-pairs/ casually.**
  Every live pair must pass `safety/market-pairing-procedure.md` first.
- `data/predmarket.db` (30 MB, WAL) is the REAL ledger including IRS tax rows.
  Production data: never seed, reset, or "migrate" it without the operator.
  Three processes (live.py, dashboard.py, discord_bot.py) share it — that's why
  database.connect sets WAL + busy_timeout=30000 + synchronous=NORMAL. Do not
  "simplify" those pragmas.
- Secrets: `.env` + `secrets/kalshi_private_key.pem`, both gitignored — keep
  them so. Known open issue: they sit in OneDrive; key rotation is on the
  operator, not you.

## Traps that look like bugs or dead code (they are neither)

1. `probe_forecastex.py`, `probe_limitless.py`, `diagnose_strikes.py`,
   `verify_pairs.py`, `kalshi_auth_check.py`, `seed_sample.py` = the operator's
   host-preflight runbook (named in the handoff checklist). Not scratch. Keep.
2. ForecastEx has NO native FOK. `place_order` deliberately waits a grace
   window after cancel and routes 'unknown' leg status to a loud UNHEDGED
   manual-review path — never a clean abort (buy-only venue; you cannot assert
   zero exposure). Do not "fix" this into a simple cancel.
3. Orderbook yes/no arrays on Kalshi AND Polymarket are resting BIDS; asks are
   synthesized as `1 - best_no_bid`. The Polymarket R12 bids-vs-asks and R2
   request-signing fixes are UNVERIFIED best-guesses — confirm against the
   polymarket-us SDK before Polymarket execution is ever considered.
4. Money is INTEGER CENTS end-to-end (settlement.leg_pnl → tax_ledger →
   database). Reintroducing float dollars corrupts an IRS document.
5. ForecastEx flip legs ('Below X', @F) record side in the FLIPPED frame;
   `settlement._leg_won` inverts via parse_fx_market_id. `winning_sides` is the
   real market frame.
6. ForecastEx pairing must stay MONTH-PINNED. Matching on strike alone once
   paired Dec-2026 CPI vs Aug-2026 Kalshi and fabricated a 22% phantom edge.
7. Kalshi demo env is sports-only. Real discovery needs KALSHI_ENV=prod, and
   `discovery.discover()` always merges the ForecastEx-matchable series in — a
   flat all-markets scan yields ~16k sports events and 0 candidates. Keep the
   merge.
8. This bot SHARES the IBKR Gateway with Humbled Day Bot. Client ID here = 1
   (sibling uses 2 and 3). Don't change IDs; don't restart the Gateway
   casually — it kicks the sibling. Venue clients open once per process and
   are reused per scan pass; don't re-handshake per pass.
9. Alerts print exception TYPE only, never `str(e)` (transport text can leak
   URLs/headers). Discord alert cooldown is peek-then-commit (record only
   after delivery) — don't collapse should_alert/record into one step.
10. The workspace backup watcher auto-commits this folder every ~12 s. Don't
    craft manual history; don't rename the folder without updating
    `$RepoNameMap` in `_backup\backup-config.ps1`.

## Done = verified

Before reporting success: pytest green, ruff clean, and if you touched the
scan/execution path, `py live.py --once` completes a pass without traceback
(needs Kalshi prod creds + running Gateway — if unavailable, say so explicitly
instead of skipping silently).
