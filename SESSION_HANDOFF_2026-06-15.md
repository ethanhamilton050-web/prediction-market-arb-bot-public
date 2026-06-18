# Session Handoff — 2026-06-15

Supersedes `SESSION_HANDOFF_2026-06-14.md`. This session ran the host preflight
(`verify_pairs.py`, `diagnose_strikes.py`) against Kalshi prod + the live IBKR Gateway,
**root-caused the fat "22% arb" phantom to a cross-MONTH contract mismatch**, and shipped
month-pinned ForecastEx pairing end to end. Tests **126 passed**, ruff clean.

---

## Headline — the "22% arb" was a cross-month phantom (FIXED)

The preflight kept printing a juicy `ARB KXCPIYOY-26AUG — Above 3.0% gross=22%` that the
new verifier then REJECTED (`legs disagree by 22.00%`). That was the verifier doing its job
— but the candidate should never have been built. **Root cause, confirmed from a live IB
contract line:**

```
localSymbol='CPIY_1226_3.0_NO'  lastTradeDateOrContractMonth='20270113'
```

`CPIY_1226` = the **December 2026** CPI contract (settles Jan 13 2027). It was being paired
against the **August 2026** Kalshi market `KXCPIYOY-26AUG`. Different reference months ⇒
genuinely different P(CPI > 3.0%) ⇒ the 22% gap. Not free money — a date mismatch.

**Why it happened:** `forecastex_api._pick_yes_no_for_strike()` matched on *strike only*. A
laddered ForecastEx symbol (CPIY) lists the same strike for **every monthly expiry**, so it
grabbed the first C/P at that strike — wrong month. `PairCandidate` carried no reference
month, so the right month was never even passed down. Same bug class the discovery rewrite
killed for *strikes*, now for *expiries*.

### Contract-month encoding (confirmed live)
- ForecastEx localSymbol: `SYMBOL_MMYY_strike_SIDE` → `CPIY_0826_3.0_YES` = Aug 2026, YES/above.
- `MMYY` is the **CPI reference month**; `lastTradeDateOrContractMonth` is its release date.
- Kalshi dates the event in its ticker as `YYMON` (`KXCPIYOY-26AUG` → Aug 2026).

## What shipped — month-pinned pairing (7 files)

1. **`discovery.py`** — new pure `forecastex_month_of("KXCPIYOY-26AUG") → "0826"` (returns
   None for binary/undated events like House/Senate). `PairCandidate` gained a
   `forecastex_month` field, stamped in `build_pair_plan` and serialized in `as_dict()`
   (so the artifact carries it).
2. **`forecastex_api.py`** —
   - `_pick_yes_no_for_strike(..., month=...)` filters legs whose `localSymbol` contains the
     `_MMYY_` token (via `_contract_in_month`).
   - `resolve_yes_no` / `get_orderbook` take `month=`; the contract cache key is now
     `(symbol, strike, month)`.
   - new `fx_market_id()` / `parse_fx_market_id()` — the leg id is now
     `SYMBOL@strike@MMYY`, the single identity carrier through ingest → scanner → double-look.
   - new read-only diagnostic `list_contracts_at_strike()` (dumps every expiry at a strike).
3. **`ingest.py`** — reads `forecastex_month` from each plan entry, threads it to the fetch,
   bakes it into the market_id.
4. **`verifier.py`** — `double_look` re-fetches the **exact pinned month** (via
   `parse_fx_market_id`), not just the strike — so the re-look can't confirm against an
   unrelated expiry.
5. **`verify_pairs.py`** — passes `month=c.forecastex_month`; status reads
   "no strike/month match".
6. **`diagnose_strikes.py`** — derives + pins the month, prints it in the header, and when a
   both-listed strike still disagrees >5% it dumps every colliding-expiry contract at that
   strike (this is how the encoding was nailed down).
7. **Tests** — month coverage added to `test_discovery`, `test_forecastex_api`,
   `test_ingest_discovered`, `test_verifier`; fakes in `test_alert_rendering` updated.

### Safety property (intentional)
If the pinned month isn't listed at a strike, the resolver returns `(None, None)` → no leg →
no arb. It **never** falls back to the wrong month. `links.market_url` splits on the first
`@`, so the extra `@MMYY` suffix never affects URLs.

---

## ⚠️ Open item — verify the month assumption on the host (1 command)

The matcher assumes Kalshi `26AUG` ↔ ForecastEx `0826` are the **same calendar month**.
There's a possible off-by-one if Kalshi labels CPI by *release* month while ForecastEx labels
by *reference* month. Empirical check:

```
py diagnose_strikes.py KXCPIYOY-26AUG CPIY
```

The header now prints `(pinned reference month: 0826)`.
- **Disagreements at matching strikes collapse to ~0** ⇒ assumption holds, done.
- **Still consistently off by one month** ⇒ add a one-line month offset (ask next session).

After it confirms: `py discovery.py` to regenerate `data/discovered_markets.json` with the new
`forecastex_month` field, then restart the bot.

## Carried-forward state (still current from 2026-06-14)

- **Kalshi reads the whole catalog.** `KALSHI_ENV=prod`; `discovery.discover()` always scans
  the matchable series and, when `KALSHI_DISCOVER_ALL=true`, merges the full open catalog
  (`KALSHI_DISCOVER_MAX_MARKETS=20000`, hard-truncated). Trading still gated by
  `EXECUTION_ENABLED=false`. NOTE: the preflight still logs `discover_all_open: hit
  max_markets=20000 with more pages left` — raise the cap if you need full coverage.
- **Accuracy filter (`verifier.py`)** unchanged and confirmed working live (it correctly
  rejected the cross-month phantom): math gate (implied-prob agreement `ARB_MAX_PLAUSIBLE_EDGE
  =0.10`, leg band `[0.02,0.98]`, depth, cross-venue) + async double-look → CONFIRMED / REVIEW
  / REJECTED. Only CONFIRMED + VALIDATED can reach execute.
- **Discord display** leads with the confidence badge + evidence (edge, math-agreement,
  double-look, depth, links).
- **Rejected reviewer suggestion (do not re-apply):** lowering `ARB_MAX_PLAUSIBLE_EDGE`
  0.10 → 0.05 (would false-reject the real 6% House-control arb).

## Known operational note
- `Error 10197 — No market data during competing live session` showed up on some ForecastEx
  NO legs during the preflight. That's an IB market-data session conflict (another session
  competing), not a code bug — it surfaces as a missing leg, which is handled (empty ladder →
  no leg). If it gets noisy, close the competing TWS/Gateway session.

## Still pending (unchanged)
- Wire 3-leg CPI replication into `execute_arb` (verifier's math gate rejects non-2-leg shapes).
- Settlement → live feeds.
- Confirm the Fed (`FFDEC`) month encoding — `forecastex_month_of` derives a token for
  `KXFEDDECISION-26JUL`, but FFDEC's localSymbol format wasn't verified live this session;
  if it differs, the month filter will safely emit no leg until tuned.
</content>
</invoke>
