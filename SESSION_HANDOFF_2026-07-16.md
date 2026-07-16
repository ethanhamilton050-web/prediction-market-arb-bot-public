# Session handoff — 2026-07-16 (overnight hardening pass)

Supersedes SESSION_HANDOFF_2026-07-08.md. That file's "Still host-only" checklist
remains the operator runbook — nothing in it was completed tonight; this session
was a money-path hardening pass driven by a cross-workspace review.

## What changed (all verified: 255 pytest green, ruff clean, `py live.py --once` clean)

1. **Kalshi ambiguous order-write → 'unknown', not clean abort** (`executor.py`).
   `_place_one` used to book ANY exception from the Kalshi write as `status="error"`,
   which `_run_execution` records as failure_mode=3 "clean abort, zero exposure" — but a
   FOK POST that times out AFTER send may have matched server-side. New
   `_kalshi_write_ambiguous()`: connect-phase failures and 4xx = provably zero exposure
   (still clean abort); read timeouts / lost responses / 5xx / unrecognized errors =
   `unknown` → the existing R13 UNHEDGED manual-review escalation (same path ForecastEx
   already used). Tests: `test_kalshi_lost_response_escalates_to_unknown_not_clean_abort`,
   `test_kalshi_definitive_rejection_stays_clean_abort`, `test_forecastex_raise_keeps_error_status`.
   NOTE: classification keys on httpx exception types; kalshi_api.place_order surfaces
   them raw (raise_for_status + transport errors propagate), so the mapping holds.

2. **Daily-loss kill switch survives restarts** (`discord_bot.py`, `database.py`).
   `STATE.daily_realized_loss` was in-memory only — a mid-day crash/restart zeroed
   DAILY_LOSS_STOP_USD's accumulator. On startup (same block as the unfinalized-position
   reconcile alert) `STATE.rehydrate_daily_loss()` now restores today's settled losses
   from tax_ledger (per-position, losses only, gains never offset; max() so a live
   accumulator never shrinks). **Known ceiling:** bailout unwind losses are NOT persisted
   anywhere (only returned at bailout time), so the restored figure is a LOWER BOUND;
   when any position bailed out today the bot says so loudly ([KILL-SWITCH LOWER BOUND]
   alert) instead of fabricating a number. Persisting bailout losses needs a schema
   column on the LIVE ledger db = operator-approved migration — deliberately not done.
   Tests: `test_rehydrate_daily_loss_from_settled_ledger`,
   `test_rehydrate_flags_todays_bailouts_as_lower_bound`.

3. **`_realized_edge` no longer prices a missing fill at $0** (`executor.py`) — a filled
   leg whose venue omitted the fill price now costs its FOK limit price (worst-case
   bound) instead of inflating the announced/stored edge.
   Test: `test_realized_edge_missing_fill_price_not_treated_as_free`.

4. **cp1252 console hardening** (`live.py` `_Tee.__init__` reconfigures the console
   stream with errors="replace") — a routine em-dash print in `arb_scanner` could abort
   a scan pass on a redirected/piped stdout.

5. Docs: CLAUDE.md handoff pointer was stale (pointed at 2026-06-22 with 2026-07-08 on
   disk); test count refreshed (~250).

## Open / next

- `settlement.py` counts only `status=="filled"` legs — a future `partial` leg would be
  silently dropped from P&L and the IRS ledger. Latent today (partials route to bailout,
  never `settled`); fix when partial-hedge-completion is ever built.
- The 2026-07-08 handoff's "Still host-only" checklist — unchanged, still the operator's.
