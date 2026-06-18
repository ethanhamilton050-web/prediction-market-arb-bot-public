# Session Handoff — 2026-06-08

Supersedes `SESSION_HANDOFF_2026-06-06.md`. This session = **go-live setup +
a hardening/cleanup pass**. Tests went 63 → **65 pass**, ruff clean throughout.

---

## Part 1 — operational setup (with the operator)

- **Kalshi credentials authenticate** on `demo` (`kalshi_auth_check.py` passes; balance $0).
- **`DISCORD_OPERATOR_USER_ID=256884168196096002`** set in `.env`.
- **`IBKR_TWS_HOST=127.0.0.1`** confirmed — the bot runs on the **Windows host**
  directly (`py discord_bot.py`), NOT in the container, so localhost reaches IB
  Gateway natively. (Earlier briefly set to `host.docker.internal` under the wrong
  assumption it ran in the container — reverted.)
- Deps must be installed in **Windows** Python: `py -m pip install -r requirements.txt`.

### OPEN BLOCKER — Discord slash commands (operator action required)
`/status`, `/testarb`, etc. don't appear because this **repurposed old bot was
invited without the `applications.commands` OAuth scope** → `bot.tree.sync()` gets
`403 Missing Access`. Root cause confirmed (3 independent checks). **Fix:** re-invite
with both scopes (does NOT kick the bot), then restart:
```
https://discord.com/api/oauth2/authorize?client_id=1512551977500803214&permissions=84992&scope=bot%20applications.commands
```
`on_ready` was hardened this session to (a) list every server the bot is in, (b)
sync per-guild, (c) on 403 print the exact re-invite URL instead of crashing.

### Reminder: nothing real trades on demo yet
Demo Kalshi is **sports-only** (no HORC/SENM/CPI), so ForecastEx has nothing to
pair with — `gate()` returns UNVALIDATED for everything and no real card fires.
`/testarb` is the only thing that posts a card today. Real pair discovery needs
**Kalshi prod read access**. `EXECUTION_ENABLED=false`, so approvals are no-ops.

---

## Part 2 — bug fixes (verified, with regression tests)

1. **CRITICAL — `executor._bailout` only unwound `filled[0]`.** A 3+ leg arb (CPI
   range replication) could have multiple legs open when a later one rejects;
   only the first was unwound, silently leaving the rest exposed. Extracted
   `_unwind_one()` and now unwind **every** filled leg; position is `bailed_out`
   only if all unwind, else `unhedged`. Behavior-identical for today's 2-leg arbs.
   New test: `test_bailout_unwinds_every_filled_leg`.

2. **MEDIUM — `event_matcher.gate` over-validated via subset match.** `pair.market_set()
   <= leg_set` would VALIDATE an arb carrying the approved 2 legs **plus** a third
   unapproved leg. Changed to exact equality (`==`) so every traded leg must be
   covered; also removed the dead `or ... == leg_set`. New test:
   `test_extra_unapproved_leg_is_not_validated`.

## Part 3 — cleanup / simplification (no behavior change)

- **Deleted confirmed dead code** (zero callers, grep-verified): `config.kalshi_rest_base`,
  `config.kalshi_ws_url`, `config.POLYMARKET_WS_PRIVATE`, `ingest.record_snapshot_dict`,
  `settlement.open_positions_awaiting_settlement`.
- **DB inserts deduped:** 5 byte-identical `insert_*`/`record_approval` helpers →
  one `database._insert(table, fields)` + thin wrappers (~35 lines of dup gone).
- **`OrderBook` deduped:** was defined 3× (kalshi/polymarket/forecastex) → single
  shared **`orderbook.py`**, imported by all three (`market_ticker` unified to
  `market_id`; all construction was positional, nothing read the field).
- **`kalshi_api._path`** now uses `urlsplit(base).path` instead of fragile
  `.split(".com")[-1].split(".co")[-1]`.
- Fixed ruff F541 in `kalshi_auth_check.py`.

Per-file shrink: database 410→393, kalshi_api 249→237, forecastex 276→257,
polymarket 171→160, config 173→164. Raw total is ~flat only because the new
shared `orderbook.py`, 2 regression tests, and safety comments offset the
deletions — net duplication/dead-code is meaningfully down.

---

## Known bugs deliberately NOT fixed (need live data or are risky — flagged for review)
- **`executor._normalize_kalshi` cents/dollars heuristic** (`>1.5 → /100`) mis-scales
  a genuine $0.01 or $1.00 fill. Real latent bug, but the correct fix needs the live
  Kalshi order-response schema (a `VERIFY` item) — don't guess by magnitude.
- **ForecastEx bailout buys the opposing leg at `limit_price=1.0`** (max price),
  bypassing the `decide_bailout` budget check the Kalshi path honors.
- **`settlement` realized_edge excludes entry fees**, so settled edge isn't
  apples-to-apples with the stored fee-inclusive `expected_edge`.
- **Kalshi sell-side fee** not modeled in `decide_bailout`'s `unwind_loss`.
- `polymarket_api` responses run through `_normalize_kalshi` — no validation that
  Polymarket's field names match before going live.

## Still pending from prior handoff
- Wire 3-leg CPI replication into `execute_arb` (the multi-leg `_bailout` fix above
  now makes that safe on the unwind side; gate already requires a 3-market record).
- Settlement → live feeds (Kalshi `market_lifecycle_v2`, ForecastEx position updates).

---

## Part 4 — edge-basis fix + alert simplification (later same day, tests 65 → 67)

Triggered by reviewing two Discord cards the operator forwarded. One (FOMC) showed
**net edge 92.31% ABOVE gross edge 48%**, which is impossible after fees.

1. **CRITICAL — `fees.net_edge` used the wrong denominator.** `gross_edge` is
   `1 - cost` (profit per **$1 of payout**); `net_edge` divided net profit by
   **stake** instead of payout. For a cheap arb (cost 0.52) the stake denominator
   inflated net far above gross. Fixed to divide by `gross_payout`, so both edges
   share one basis and **net_edge <= gross_edge always**. The change is strictly
   more conservative for guardrails (`executor.preflight` floor, `MIN_EDGE_AUTONOMOUS`,
   `min_edge_for_bucket`) — net only ever gets smaller, never larger, so nothing
   that was previously blocked can now slip through. Also makes settled
   `realized_edge` (executor.py:313) apples-to-apples with stored `expected_edge`,
   partially addressing the Part-3 "realized vs expected basis" flag.
   New tests: `test_net_edge_never_exceeds_gross_on_cheap_arb` (fees),
   `test_net_edge_never_exceeds_gross_edge` (arb_scanner, the FOMC shape).

2. **Alert text simplified (`discord_alerter.alert_arb`).** The card printed
   `Net edge X on $Y stake` in the body AND repeated edge/stake in the fields. Body
   is now a plain one-liner saying *why* the card fired (e.g. "Market pair isn't
   approved yet — monitoring only, not tradable."); the numbers live once, in the
   fields. Field relabelled `Gross / Net edge` → `Edge (gross → net)`.

### Were the two forwarded cards real arbs?
- **FOMC (forecastex yes @0.02 + polymarket no @0.50):** NO. The 92% was the
  denominator bug (true edge 48%), and a 48% edge is itself the tell — the two
  legs' prices are mutually inconsistent (2% vs 50% implied), i.e. a market
  **definition mismatch or a stale $0.02 quote**, not a tradable spread. Correctly
  UNVALIDATED / DO NOT TRADE.
- **House control (kalshi yes @0.73 + forecastex no @0.21):** plausible candidate
  — 6% gross / ~4.6% net (was mis-shown as 4.91%) is in the real-arb range. But
  still UNVALIDATED: no approved pair confirms the two contracts settle on the
  identical "which party wins majority" proposition. Validate the pair + confirm
  live depth before trusting it.

NOTE: this container has no project deps installed (sealed; the bot runs on the
Windows host). To run the suite here: `pip install python-dotenv ruff httpx pytest
pytest-asyncio` first, then `python -m pytest -q` and `python -m ruff check .`.

---

## Part 5 — stale-snapshot phantom arbs (later same day, tests 67 → 68)

Operator forwarded another card: "2026 House control" with `forecastex/yes @0.24 +
polymarket/no @0.28`, net 92.31%. Two findings:

1. **The card was from a STALE bot process.** The 92.31%/`Net edge X on stake`/
   `Gross / Net edge` layout is the pre-Part-4 format. On-disk code is fixed
   (verified: net divides by payout, body is a plain reason). `discord_bot.py`
   reads code only at startup → **the running bot must be restarted** to pick up
   Part-4 + Part-5. After restart the same shape reads `48.00% → 48.00%`.

2. **CRITICAL — `latest_snapshots()` had no freshness cutoff**, so a venue we've
   STOPPED ingesting kept getting resurrected. `POLYMARKET_API_KEY_ID` is empty →
   `live._maybe_ingest` never fetches Polymarket, yet its **2-day-old** seed rows
   (06-06) were the newest per (platform,market_id,side) and got paired with
   today's live ForecastEx quotes into a phantom 48% arb. (The prices don't even
   describe one market: fx yes@0.24 ≈ 24% vs poly no@0.28 ⇒ ~72% — stale-vs-live,
   not an edge.) Fix: `latest_snapshots(max_age_sec=...)` drops snapshots older than
   the cutoff; new `config.SNAPSHOT_MAX_AGE_SEC` (default 600s, 0=off for seed
   scans); `live.scan_once` passes it. `backtest.py` still calls with no cutoff (it
   wants full history). New test: `test_database.test_latest_snapshots_drops_stale_when_max_age_set`.
   Verified against the live DB: with the cutoff the phantom House arb disappears
   (only fresh ForecastEx remains).

   Follow-on worth considering: the stale Polymarket/Kalshi seed rows can be purged,
   and we may want to alert ONLY tradeable/validated venues to cut noise further.

---

## Part 6 — garbage-alert cleanup + the real coverage blocker (tests 68 → 70)

Operator ran the (still-stale) bot for hours and got nonsense: same-venue "arbs"
(`forecastex/yes@0.02 + forecastex/no@0.03` → 1900%), 48–95% edges, tax-bucket noise,
and almost no real events. Root cause beyond the stale process:

- **`_pick_yes_no` grabs the first C/P** on ForecastEx's multi-outcome ladders
  (FFDEC, HORC…), so a symbol's YES and NO legs aren't even the same strike — their
  prices are unrelated, producing fake 95% spreads. (Proper strike↔bucket matching
  is still deferred to the approved-pair record; not fixed here.)
- **The scanner paired globally-cheapest YES + cheapest NO regardless of venue**, so
  those two unrelated ForecastEx legs (same site!) got reported as an arb.

Fixes this session:
1. **Cross-venue requirement (`arb_scanner`).** New `_best_cross_venue_pair` picks the
   cheapest YES+NO whose legs are on **different** venues; same-venue pairs are never
   an arb. Replaces `_cheapest`. Tests: `test_same_venue_pair_is_not_an_arb`,
   `test_picks_best_cross_venue_pair_over_cheaper_same_venue`.
2. **Plausibility cap (`config.MAX_GROSS_EDGE_ALERT`, default 0.15).** `live.scan_once`
   logs every detected arb to the DB but **does not alert** ones with gross edge above
   the cap — a 20%+ "edge" is a mismatched market / crossed book, not an opportunity.
   0 disables.
3. **Tax bucket removed from both alert layouts** (`discord_alerter.arb_fields`,
   `discord_bot._arb_embed`) per operator ("I don't care about tax buckets"). The
   single_bucket/cross_bucket gating logic is untouched, just no longer displayed.

Verified on the live DB: same-venue pairs vanish, FOMC (50% gross) is suppressed, and
the only surviving alert is House `kalshi/yes@0.73 + forecastex/no@0.21` (6% → 4.6%).

### THE REAL COVERAGE BLOCKER (answers "I need a lot more events")
**ForecastEx is the only LIVE venue.** Kalshi is on `demo` (sports-only — none of the
mapped HORC/FFDEC/CPIY/SENM exist there) and Polymarket has no API key (KYC-blocked).
A cross-venue arb needs two live venues, so with only ForecastEx live there are **zero
real arbs** — every alert so far was stale seed data or same-venue garbage. More event
*mappings* won't help until a second venue is live. The unlock is **Kalshi prod read
access** (`KALSHI_ENV=prod` + a prod API key); then the 4 mapped events go live and we
can map many more. This is pending operator decision (see end of session).

---

## Part 7 — Kalshi prod reads CONFIRMED + auto-discovery engine (tests 70 → 76)

**CORRECTION to Part 6 / earlier sessions:** Kalshi **prod market data is readable
RIGHT NOW with the existing key** — verified live (`KalshiClient(env="prod").list_markets()`
returns real markets; `get_market`/orderbook reads work). The bot just *points at*
`KALSHI_ENV=demo` (sports-only). So the "only ForecastEx is live" framing was wrong:
the blocker was the env switch + a stale/wrong event map, not missing credentials.
(Prod *trading* still needs a funded prod account, but detection only needs reads.)

Findings while probing prod:
- The 4 mapped Kalshi tickers (`KXFEDDECISION-26JUL`, `controlh-2026`, `KXCPIYOY-NEXT`,
  `controls-2026`) **all 404 on prod** — the hand-map is stale.
- Real markets are **multi-outcome ladders**: one `event_ticker` (KXCPIYOY-26JUL) holds
  ~21 per-threshold binary markets (`-T5.0`, `-T4.9`…); FOMC holds 5 buckets (C25/C26/
  H0/H25/>25). Each bucket is its own YES/NO. The old one-ticker-per-event map can't
  model this — and pairing across mismatched buckets is exactly the phantom-arb source.

New `discovery.py` (operator chose "auto-discovery"):
- `discover_kalshi(client, series)` lists open prod markets across econ/political series,
  groups them by `event_ticker` into `KalshiEvent` ladders, captures each bucket's strike
  (floor/cap/type) + best YES/NO ask, and suggests the ForecastEx counterpart by keyword
  (`FORECASTEX_CATALOG`). Pure helpers (`parse_market`, `group_by_event`, `series_of`,
  `suggest_forecastex`) unit-tested in `test_discovery.py` (6 tests).
- **Verified live:** `python discovery.py` returned **28 event ladders** (CPI per month,
  Fed per meeting, …) with correct CPIY/FFDEC suggestions.

Also: `config.MAX_GROSS_EDGE_ALERT` set to **0 in .env** (operator: "show everything
for now") — every detected arb alerts; the cap stays in code (default 0.15) if re-enabled.

### NEXT STEPS to turn discovery into real arbs (not done yet — need the host/IBKR)
1. **Flip `KALSHI_ENV=prod`** in `.env` (reads work today). Do this WITH step 2/3, else
   ingestion 404s on the stale map tickers.
2. **Feed discovery → ingestion**: ingest the discovered Kalshi bucket tickers instead of
   the static map (or regenerate the map from discovery).
3. **Bucket↔strike matching (the hard half):** pair each Kalshi bucket (e.g. "CPI Above
   4.9%") with the SAME ForecastEx strike from its ladder. ForecastEx side needs the live
   Gateway (`forecastex_api.get_orderbook` ladder) + the deferred strike-matching logic.
   Until this exists, FOMC/CPI still mismatch buckets — single-outcome events (House/
   Senate control) are the clean near-term pairs.

---

## Part 8 — strike-matching engine built end-to-end ("do all you can without me", tests 76 → 79)

Built the whole discovery → strike-matched-pairing pipeline. Everything SAFE/verifiable
was done; the one step that needs the live IBKR Gateway (which the container can't reach)
is gated behind a read-only host tool rather than flipped blind.

- **`forecastex_api` is now strike-aware.** New `_pick_yes_no_for_strike(details, strike)`
  selects the C/P at a SPECIFIC ladder strike; `resolve_yes_no`/`get_orderbook` take an
  optional `strike` (cache keyed by `(symbol, strike)`). strike=None keeps the original
  first-C/P behavior for genuinely binary events, so the working path is untouched. If a
  strike isn't on the ladder → `(None, None)` → empty book → no leg → **no fabricated arb**.
- **`discovery.build_pair_plan`** turns ladders into concrete `PairCandidate`s. CONSERVATIVE:
  only `strike_type=='greater'` ("Above X") buckets with a ForecastEx match + numeric strike
  — because "Above X" aligns YES on both venues (Kalshi YES=above, ForecastEx C=above), so
  the scanner's cross-venue pairing is a true hedge. `less`/`between` skipped (need side-flip
  / call-spread — deferred).
- **`data/discovered_markets.json`** generated from LIVE prod: 28 ladders, **121 strike-matched
  candidates** (CPI→CPIY, Fed→FFDEC, U-3→UNR; GDP/payrolls have no ForecastEx product → none).
  NOTE: `UNR` is a *speculative* ForecastEx symbol (prior handoffs say it's unconfirmed) —
  verify_pairs will simply show "no strike match" if it doesn't exist. Harmless.
- **`verify_pairs.py`** — read-only host dry-run (NO Discord, NO orders): discovers prod
  ladders, fetches each Kalshi bucket book + the ForecastEx leg at the matched strike, runs
  the real arb math, prints what WOULD alert. Verified here Kalshi-side (degrades gracefully
  when the Gateway is absent). **This is the gate before going live.**

Nothing here touches the running bot: `event_map.json` unchanged, `KALSHI_ENV` still `demo`,
`get_orderbook(symbol)` default unchanged. discovery.py/verify_pairs.py aren't imported by the
bot. So a restart today just gets the Part 4–7 cleanups (no garbage), not these new paths.

### THE ONE REMAINING STEP (needs the host — I can't reach IBKR from the container)
On the Windows host: **`py verify_pairs.py`**. If the candidates + edges look sane (real CPI/
Fed arbs are tiny; empty/■ forecastex legs mean the strike or symbol is off — investigate, do
NOT go live), THEN flip `KALSHI_ENV=demo → prod` in `.env` and restart. Wiring discovery's
plan into `live.scan_once`'s ingestion (so the bot scans all 121 candidates, not the static
4-entry map) is the last code step — deferred until verify_pairs confirms the ForecastEx side,
to avoid a prod alert storm from an unverified ladder path.
