# Session Handoff — 2026-06-22

Reconstructed after the fact from the git diff (`a832ee2`..`HEAD`); no handoff was written
at the time. Supersedes `SESSION_HANDOFF_2026-06-16.md`.

This window (Jun 18–22) was **not new features** — it was a single large **code-review
remediation pass**. A review enumerated ~21 numbered findings (R1–R51, gaps); this session
fixed them and deleted the now-dead sportsbook/geofence path. Most fixes are correctness or
durability bugs on the **execution and settlement** path that was built earlier but never
stress-read. Tests **218 passed**, ruff clean. Detection-only posture is unchanged
(`EXECUTION_ENABLED=false`, `event_matcher.gate()` still gates every live trade).

> Preceding this window, commit `c95fb5f` (Jun 17) added the boundary-complementarity gate
> (`boundaries.py`) — already captured in memory `arb-boundary-gate.md`, not re-covered here.

---

## 1 — Money-correctness bugs (the dangerous ones)

These could have silently mis-booked real money or real IRS rows.

- **R2 — Polymarket auth was structurally broken.** The Ed25519 signature is over
  `ts+METHOD+path+body`, so the *signed* bytes must equal the *wire* bytes. The old code
  signed `json.dumps(body)` (default `", "/": "` spacing) but sent httpx's compact `json=`
  serialization — so **every authenticated POST failed signature verification**. Fixed:
  serialize once with `separators=(",",":")` and send those exact bytes via `content=`.
  (`polymarket_api._request`)
- **R12 — Polymarket orderbook read bids as asks.** Plain `yes`/`no` arrays are resting
  **bids**, not asks (same convention the Kalshi venue was caught on). Reading them as asks
  understated buy cost and fabricated phantom edges. Now synthesizes asks
  (`yes_ask = 1 - best_no_bid`). **⚠ STILL UNVERIFIED** — the bids-vs-asks convention is a
  best-guess; **verify against the polymarket-us SDK before enabling Polymarket execution.**
  (`polymarket_api._parse_orderbook`)
- **R18 — money now carried as integer cents end-to-end** (`settlement.leg_pnl` →
  `tax_ledger.record_leg` → `database`). Per-leg ledger rows now sum **exactly** to the
  position-level realized P&L; no round-each-leg-vs-round-the-sum drift on an IRS document.
  `tax_ledger.record_leg` takes `*_cents: int` (was dollars).
- **R14 — flip-leg resolution was inverted at settlement.** A ForecastEx 'Below X' (`@F`
  flip) leg records its side in the *flipped* Yes/No frame; settlement compared the real
  market resolution without inverting, so a flipped leg that actually **won was scored as
  lost** — corrupting realized P&L and the tax ledger. Fixed in `settlement._leg_won`
  (decodes `flip` via `parse_fx_market_id` and inverts). `winning_sides` is the REAL market
  frame (call=yes/put=no); flip legs are inverted internally.
- **False-fill guards (`executor`).** `_kalshi_fill_count` returns `None` (not `0`) when no
  count is reported, so a missing field is never papered over as a full fill. `_normalize_kalshi`
  now emits explicit `filled`/`partial`/`rejected`: an explicit `0` or a partial is **never**
  promoted to a full fill (which would book a phantom hedge at a size never bought).

## 2 — Execution-path safety

- **R11 — pre-execution re-look (`executor._revalidate`).** Prices are captured at detection;
  an operator may approve minutes later. Just before sending orders it re-fetches live:
  `DISPROVED` → abort, place nothing; `HELD` → overwrite each leg's price with the fresh
  quote so the FOK limit matches the book the operator approved; `UNAVAILABLE` → proceed on
  the detection-time confirmation rather than block a real arb on a fetch hiccup.
- **R13 — "unknown" leg status → manual review, not clean-abort.** ForecastEx FOK is
  *emulated* and can fill inside the cancel window. `forecastex_api.place_order` now waits a
  bounded grace window after `cancelOrder`, and classifies: `filled` / `partial` (we're
  holding contracts → executor hedges/unwinds, never abandons as a naked leg) / `unknown`
  (cancel never confirmed terminal — can't assert zero exposure on a buy-only venue).
  `executor._run_execution` routes `unknown` to `status='unhedged'`, failure_mode 4, with a
  loud `[UNHEDGED — LEG STATUS UNKNOWN]` manual-check alert.
- **Idempotency (`positions.arb_dedup_key` + `database.open_position_exists`).** The
  autonomous path re-fires the same arb on an edge bump or after a restart (the in-memory
  dedup is volatile). `execute_arb` now refuses to open a second position for an arb that
  already has one open. New index `idx_pos_dedup`.
- **Unwind only counts when the venue confirms it (`executor._unwind_one`).** Now returns a
  `realized_loss` and marks `unwound=True` **only** when the closing order actually reports
  filled; an IOC/FOK that returns zero fill leaves the leg open → loud UNHEDGED path instead
  of being marked flat. `_bailout` returns `realized_pnl` so the daily-loss kill-switch in
  `discord_bot` can actually accumulate bailout losses and halt.

## 3 — DB durability & multi-process safety

`live.py`, the Flask dashboard, and `discord_bot.py` are **three separate processes writing
the same SQLite file.**

- **WAL mode** + `busy_timeout=30000` + `synchronous=NORMAL` + `rollback()` on exception in
  `database.connect`. Without this a concurrent writer failed instantly with "database is
  locked" and lost the write (an approval row, a position right after a real order).
- **R42 — generic forward-only migration (`database._migrate`).** Instead of hand-listing
  each `ALTER ADD` (which silently breaks the next time a column is added to a forgotten
  table), it builds the canonical schema in a throwaway in-memory DB and ADDs any column the
  live DB is missing. Indexes were split into a separate `INDEXES` script run **after**
  `_migrate`, so an index can reference a column the migration just backfilled
  (`idx_pos_dedup` → `arb_dedup_key`).
- **R19 — crash recovery.** `database.positions_open_unfinalized()` finds positions left
  `status='open'` with no `failure_mode` (inserted at execution start, never finalized — a
  crash mid-placement). `discord_bot._scan_loop` fires a `[RECONCILE — UNFINALIZED POSITIONS]`
  alert on startup so the operator reconciles against the venues before trading resumes.
- Removed unused `settings` table + `get_setting`/`set_setting`, and unused
  `flag_spec_change`.

## 4 — Daemon resilience & ops visibility

- **R23 — venue clients opened ONCE and reused** across scan passes in
  `discord_bot._scan_loop` (was re-handshaking the IBKR Gateway every pass).
  `ensure_healthy` reconnects a dropped socket; mirrors `live.run`.
- **R28 — token-bucket sleeps OUTSIDE the lock** (`kalshi_api.TokenBucket`,
  `polymarket_api.MinuteRateLimiter`). The old code slept while holding the lock, serializing
  every caller down to one request in flight. Also Kalshi `READ_BURST` 200→30 so a single
  pass (`complete_set` + `ingest` together) can't stampede ~20 requests at once and trip 429s
  (sustained rate unchanged).
- **R30 / R32 — `venue_clients`** now fires a `[VENUE DEGRADED]` Discord alert when an
  expected venue fails to open/reconnect (a print is easy to miss on a long run), and prints
  the exception **type only**, never `str(e)` (raw transport/auth text can carry URLs/headers).
- **R50 — Discord webhook bounded retry** (3 attempts, 0.5s/1.0s backoff) in
  `discord_alerter.send`, so a momentary blip doesn't silently drop a critical
  `[UNHEDGED — LEG OPEN]` alert.
- Both daemon loops (`live.run`, `discord_bot._scan_loop`) wrap each pass in try/except so a
  transient gate/verify/alert/network error can't kill the bot.
- **`discovery`** — `asyncio.wait_for(..., 30s)` around ForecastEx symbol discovery (the IBKR
  socket can stall silently with no response and no error, blocking the whole pass forever);
  `discover_all_open` keeps the markets gathered so far if a page fetch throws.

## 5 — Detection / alert correctness

- **R1 — verifier double-look bypasses the cache.** `forecastex_api.get_orderbook(..., fresh=True)`
  skips the TTL quote cache (read AND write) so the re-look re-confirms against a **live**
  quote, not the detector's own warmed quote from earlier in the same pass (which made the
  re-look rubber-stamp itself).
- **R41 — per-leg `fresh_list` aligned to `arb.legs`** in `verifier.double_look`, so two legs
  sharing a key no longer collapse in the dict and corrupt the summed fresh cost.
- **verifier hardening:** re-apply the per-leg price band to the **fresh** prices
  (`fresh_band_ok`) — a leg that re-fetched to a ~0/~1 phantom no longer passes just because
  the summed cost still looks plausible; a large favorable jump no longer auto-confirms (it's
  the classic stale-leg signature); a non-positive ask routes to UNAVAILABLE instead of
  confirming on a fake `0.0`.
- **`live.AlertMemory` cooldown is now peek-then-commit.** `should_alert` only peeks;
  `record` consumes the 30-min cooldown **only after the alert/approval was actually
  delivered**. A halted bot or a failed webhook no longer silently burns the cooldown —
  `approval_handler` returns `True/False` and the scanner records only on `True`.
  Also: `net_edge <= 0` break-even is not tradable; `vmap.get(...)` is defensive.
- **R24 — reporting is windowed.** Every stat takes an optional `window_days`;
  `measurement_window_report` defaults to **30 days** so the dashboard/`/pnl` "measurement
  window" is genuinely recent, not a lifetime aggregate. `/pnl` is scoped to the current tax
  year (the §1256-vs-gambling split is annual).

## 6 — Range-replication sizing fix

`range_replication.build_replicated_arb` previously **pinned every replicated-range arb to a
single ~$0.90 contract** regardless of `MAX_STAKE_USD` or book depth (fees were computed at a
hardcoded 1 contract). Now sizes like `build_complete_set_arb`: the set is bounded by the
**thinnest leg's depth** (never >50%), stake-capped, with fees at the **actual** contract
count. Returns `contracts` + `max_contracts`. `arb_scanner._build_range_arb` plumbs
`kalshi_size` and `total_stake` through.

## 7 — Sportsbook leg fully removed (deletions)

The sportsbook bucket is deferred (memory `polymarket-replacement-strategy.md`), so its dead
support was deleted rather than left to rot:

- **Deleted `geofence.py` + `tests/test_geofence.py`** (state-aware sportsbook geofencing).
- **Deleted `connect_test.py`** (253-line scratch).
- Removed `config.STRATEGY` and `SPORTSGAMEODDS_API_KEY` (+ `.env.example` entries);
  `executor.tif_for_pair` (the sportsbook IOC path).
- Other dead-code cleanups: `kalshi_api.get_market` / `api_limits` / `cancel_order`;
  `verifier.min_leg_price`; `range_replication.label` / `meets_floor` / `parse_ladder`;
  `discovery.PairCandidate.as_dict` (→ stdlib `asdict`); `event_matcher.ApprovedPair.raw`;
  `discord_alerter.send_sync` + the unused `extra=` params.

## 8 — Smaller robustness fixes

- **R51** — `/testarb` drills are tagged `drill` in the approvals trail so they don't pollute
  `approval_stats` as genuine authorizations.
- **R49** — `discord_bot._execute_and_report` writes a follow-up audit row reflecting what
  **actually** happened (`executed` / `bailed_out` / `not_placed` / `failed`) — the trail no
  longer claims `approved` when execution errored or placed nothing.
- **R27** — the `/settle` command rejects **conflicting** duplicate `market_id`s instead of
  letting `dict()` silently keep the last value (which would settle a leg against the wrong
  side → a wrong, permanent tax row with no un-settle path).
- `event_matcher` — skip `_`-prefixed template files (`_TEMPLATE.md`), warn loudly on a
  malformed `approved_for_max_position` (governs real money), skip a pairs entry missing
  `canonical_event` instead of KeyError-ing the whole map.
- `config._get_int` helper — a typo'd int in `.env` falls back to default instead of crashing
  every entrypoint at import.
- `conftest.py` / `pyproject.toml` — pytest's native `pythonpath = ["."]` replaces the
  manual `sys.path` hack.
- `arb_scanner._parse_iso` — uses native `fromisoformat` 'Z' parsing (py3.11+).
- `start.py._prompt` — degrades to a default on EOF (non-interactive launch from a wrapper)
  instead of raising `EOFError`.

---

## Still host-only (couldn't verify in this environment)

The container has no Kalshi prod / IBKR Gateway / Polymarket creds, so these still need the
host (carried forward, still open):

1. `py verify_pairs.py` — confirm discovered pairs carry `close_time`, Below pairs appear with
   `fx_side: flip`, new FX symbols resolve or no-op.
2. `py live.py --once` — confirm near-term-first ordering, far-out small edges dropped, the
   Horizon field renders, and the new per-pass try/except + windowed reporting behave.
3. **Before ever enabling Polymarket execution:** verify the R12 orderbook bids-vs-asks
   assumption against the polymarket-us SDK, and confirm the R2 signing fix against a live
   authenticated POST. Both are best-guesses until a real round-trip confirms them.
