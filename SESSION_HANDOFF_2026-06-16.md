# Session Handoff — 2026-06-16

Supersedes `SESSION_HANDOFF_2026-06-15.md`. This session shipped **duration-prioritized
scanning** (a sliding edge floor + near-term-first ranking) and **wider event coverage**
(more ForecastEx symbols/series + 'Below X' pairing), then a small optimization pass.
Tests **137 passed**, ruff clean. All changes are detection-side and preserve the
detection-only safety posture (`event_matcher.gate()` still gates every live trade).

---

## Headline 1 — the edge floor now slides with time-to-expiry

Before: a single flat floor (`MIN_EDGE_SINGLE_BUCKET` = 1.5%) was applied to every arb,
whether it closed tomorrow or in a year. Capital locked in a far-out arb earns slowly and
far-out "edges" are usually stale, so the operator wanted to ignore small far-out edges but
keep small **near-term** ones.

Now the min net edge is a **tiered function of days-to-expiry** (`config.min_edge_for`):

| days to expiry | min net edge |
|---|---|
| ≤ 3  | 1.0% |
| ≤ 7  | 2.0% |
| ≤ 14 | 3.0% |
| ≤ 30 | 4.0% |
| > 30 | 6.0% |

- For **single-bucket** arbs the tier IS the floor — it deliberately drops *below* the old
  1.5% near-term (small short-dated edges now pass) and rises well above it far out.
- **Cross-bucket** arbs keep `MIN_EDGE_CROSS_BUCKET` as a hard minimum on top of the tier.
- **Dateless** arbs (no `close_time`, no ticker month — e.g. House/Senate control) fall back
  to the flat 1.5% floor, so their behavior is unchanged.
- Alerts are also **ranked near-term-first** (`scan_snapshots`): duration tier ascending,
  then net edge descending. A far-out big edge sorts below a near-term smaller one.

### New config knobs (all env-overridable, no code edit to retune)
- `DURATION_EDGE_TIERS` — `"3:0.01,7:0.02,14:0.03,30:0.04,inf:0.06"` (the table above). A
  catch-all `inf` tier is auto-appended if you omit it.
- `MAX_DAYS_TO_EXPIRY` — `0` (disabled). Set >0 to hard-drop any arb expiring beyond N days
  regardless of edge.

### How expiry is plumbed (it already existed, just wasn't read)
`discovery.parse_market` now reads Kalshi `close_time` → `KalshiBucket.close_time` →
`PairCandidate.close_time` → `market_snapshots.expires_at` (new nullable column, idempotent
`ALTER TABLE` migration in `database.init_db`) → `BinaryArb.days_to_expiry`. When `close_time`
is absent, `ingest._month_to_expiry` derives a coarse date from the ForecastEx reference
month (`0826` → `2026-08-28`). The Discord alert now shows a **Horizon** field.

---

## Headline 2 — wider coverage, including 'Below X' pairs (⚠ new shape)

- `FORECASTEX_CATALOG` grew 5 → ~13 symbols (GDP, jobless claims, recession, pres-approval,
  WTI, gas, 10Y yield, debt ceiling). All new rows are **UNCONFIRMED** best-guesses — safe,
  because `resolve_yes_no`/`verify_pairs.py` emit nothing when a symbol/strike doesn't resolve
  live, and `FORECASTEX_AUTODISCOVER` fills in real symbols. Confirm a row once a live run
  shows a strike match.
- `FORECASTEX_SEARCH_TERMS` and `DEFAULT_SERIES` broadened to match.
- **`build_pair_plan` now emits 'Below X' (`strike_type=less`) buckets**, not just 'Above X'.

### ⚠ The 'Below X' side-flip — read before going live
A 'Below X' Kalshi bucket has Kalshi-YES = "below", which is the SAME proposition as
ForecastEx **P** ("below"), so the ForecastEx legs must be **side-flipped** (YES↔NO) to form
a real hedge. The flip is carried end-to-end:
- `PairCandidate.fx_side = 'flip'`, stamped into the FX leg's market_id as a 4th `@F` segment
  (`CPIY@3.0@0826@F`) so a Below pair never collides with an Above pair at the same strike on
  `(platform, market_id, side)`.
- `forecastex_api.get_orderbook(..., flip=True)` swaps the Yes/No ladders; both ingest AND the
  verifier's double-look recover `flip` from the market_id, so the two reads stay consistent
  (otherwise the verifier would reject every real Below pair as a phantom).
- **'between' buckets are skipped** — a range needs a two-leg call-spread that ForecastEx
  (buy-only, no shorting) can't replicate.

**SAFETY:** 'flip' (Below) pairs are a NEW pairing shape, surfaced for **DETECTION ONLY**.
`event_matcher.gate()` still blocks any live trade until the pair passes
`safety/market-pairing-procedure.md`, and `forecastex_api.place_order` does **not** yet flip
its side mapping — so do not enable execution on a Below pair before adding+verifying that.

---

## Files touched
`config.py` (tiers + helpers + search terms), `discovery.py` (close_time, catalog/series,
build_pair_plan less→flip), `arb_scanner.py` (days_to_expiry, sliding floor, ranking),
`database.py` (expires_at + migration), `ingest.py` (expiry + flip), `forecastex_api.py`
(flip encode/decode + get_orderbook flip), `verifier.py` (flip-aware re-fetch),
`discord_alerter.py` (Horizon field), `live.py` (alert filter by duration floor +
MAX_DAYS_TO_EXPIRY). New tests: `tests/test_duration_floor.py` + additions to
`tests/test_discovery.py` and `tests/test_forecastex_api.py`.

## Still host-only (couldn't run in container)
The container has no Kalshi prod / IBKR Gateway, so the live smokes still need the host:
1. `py verify_pairs.py` — confirm `discovered_markets.json` entries now carry `close_time`,
   that Below pairs appear (with `fx_side: flip`), and that new FX symbols resolve or no-op.
2. `py live.py --once` — confirm alerts are ordered near-term-first, far-out small edges are
   dropped, and the Horizon field renders. `EXECUTION_ENABLED` stays false.

## Optimization pass
Reviewed the discovery double-fetch (`discover_kalshi` + `discover_all_open`) — kept
intentionally (the series pass stops Kalshi's sports catalog from eating the cap; overlap is
a tiny fraction). Scanner now takes one `datetime.now()` per arb (shared by both legs).
