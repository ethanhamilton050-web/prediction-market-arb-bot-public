# Session Handoff — 2026-06-14

Supersedes `SESSION_HANDOFF_2026-06-08.md`. This session shipped two operator requests:
**(1) see all of Kalshi**, and **(2) cut the false-positive alert noise with "just math +
double-looking" + a cleaner display.** Tests 89 → **111**, ruff clean. An adversarial
multi-agent review ran over the diff; its 14 confirmed findings were triaged and the real
ones fixed (one reviewer suggestion was rejected — see below).

---

## Part 1 — Kalshi now reads the whole catalog

- **`KALSHI_ENV=demo → prod`** in `.env` (real markets; trading still gated by
  `EXECUTION_ENABLED=false`).
- **`discovery.discover()`** is the orchestrator the bot + `verify_pairs` use. It ALWAYS
  scans the ForecastEx-matchable series; when **`KALSHI_DISCOVER_ALL=true`** it ALSO scans
  the entire open catalog (`discover_all_open`, `KALSHI_DISCOVER_MAX_MARKETS=20000`, hard
  truncation) and **merges** the two.
- **TRAP found & fixed (2026-06-15):** a FLAT all-markets scan returned **16,321 events but
  0 pairable candidates** — Kalshi's catalog is overwhelmingly sports multi-game ladders, and
  they ate the 20k market cap before the scan reached CPI/Fed/House/Senate (the only ones that
  pair with ForecastEx). Fix: `discover()` always includes the matchable series via the merge,
  so sports can never crowd them out. The artifact persists the full `pair_plan` + only the
  ForecastEx-matched ladders + a `catalog` summary (total events/markets seen) — NOT the 16k
  raw events (that was a 20MB file). Regenerated live: **185 candidates** (up from 135 — the
  cursor fix surfaced more buckets), 25 matched ladders, 170K artifact.
- **Fixed a latent pagination bug:** `discover_kalshi()` read the API cursor but never passed
  it back, so it was only ever fetching the *first page* of each series. `kalshi_api.list_markets()`
  now takes a `cursor`; both discovery paths thread it.
- Widening what we SEE does **not** widen what we trade: `build_pair_plan` still only emits
  pair candidates that have a ForecastEx counterpart + an "Above X" strike.
- **To activate:** on the host run **`py verify_pairs.py`** (now respects `KALSHI_DISCOVER_ALL`,
  so it pre-flights the same set the bot uses), then it regenerates nothing — run
  **`py discovery.py`** to rewrite `data/discovered_markets.json`, then restart the bot.

## Part 2 — accuracy filter: "just math + double-looking" (new `verifier.py`)

Replaces the old "alert everything, cap on gross edge" approach. Two independent gates feed a
confidence verdict; only trustworthy arbs reach Discord.

1. **Math gate** (`evaluate_math`, pure, no network):
   - **Implied-probability agreement** — the two legs of a real binary arb price the SAME
     probability, so `|p_yes − (1 − p_no)|` (== the gross edge) must be small
     (`ARB_MAX_PLAUSIBLE_EDGE=0.10`). A big gap ⇒ mismatched/stale legs. THIS is the core
     mismatch filter (kills the FOMC 48%, the 24%-vs-72% House phantom, etc.).
   - **Leg-price band** `[0.02, 0.98]` — rejects the classic ~$0.02 stale/illiquid print.
   - **Depth** — only enforced where a venue actually reports a positive size; unknown size
     (None/0, common from ForecastEx) is NOT treated as illiquid (would false-reject real arbs).
   - **Cross-venue / positive-edge** sanity (defense in depth).
2. **Double-look** (`double_look`, async): re-fetch BOTH legs' live order books a second time,
   recompute the edge, and require it still positive + in-band + not *worsened* beyond
   `DOUBLE_LOOK_TOLERANCE=0.01`. An edge that held OR improved (and is still in-band) is
   confirmed — we do not discard an arb that got better between reads.
3. **`classify` →** `CONFIRMED` (math ok + re-look held) / `REVIEW` (math ok, re-look couldn't
   run, e.g. Gateway down) / `REJECTED` (math failed or re-look disproved). Only CONFIRMED &
   REVIEW alert; REJECTED phantoms are logged with a reason and never surfaced. **Only
   CONFIRMED + VALIDATED** can reach the execute/approval path — a REVIEW arb is surfaced as a
   flagged alert, never auto-traded.

`live.scan_once` now logs every detected arb (unchanged "would-have-been" log), then runs the
math gate + a single batched double-look (one client open per venue per pass) over the
above-floor candidates.

## Part 3 — cleaner Discord display

`discord_alerter.alert_verified()` + `discord_bot._arb_embed()` lead with a confidence badge
(✅ CONFIRMED / 🔎 NEEDS REVIEW) and show the *evidence*: `Edge (gross → net)`, `Math — do the
legs agree?` (graduated language: agree / loosely / marginally + the gap %), `Double-look`
(held / couldn't-confirm / disproved), depth, and the legs with links. No tax-bucket noise.

## Review fixes applied (from the adversarial pass)

- Depth no longer rejects unknown-size legs (was killing real ForecastEx arbs).
- Double-look drift is now directional (improved edge → HELD, not DISPROVED).
- Hard caps on discovery pagination (API can overshoot `limit`).
- `verify_pairs.py` and `discord` display determinism (`suggest_forecastex` tie-break).
- `.env.example` documents the new knobs + the "re-run discovery.py after toggling" step.

### Rejected reviewer suggestion (recorded so it isn't re-applied)
- "Lower `ARB_MAX_PLAUSIBLE_EDGE` from 0.10 → 0.05." **NO** — the one real candidate (House
  control) is a **6%** arb; a 0.05 cap would reject it as a false negative. 0.10 stays.

## Known tradeoff (intentional, not a bug)
- A VALIDATED arb during a ForecastEx Gateway outage is `REVIEW` (price unconfirmable), so it
  posts a flagged alert rather than an executable approval card. This is deliberate: we don't
  auto-trade a price the double-look couldn't confirm. Revisit if it becomes a UX problem.

## Still pending (unchanged from prior handoff)
- Wire 3-leg CPI replication into `execute_arb` (the verifier's math gate explicitly rejects
  non-2-leg shapes today; give it dedicated multi-leg validation when that lands).
- Settlement → live feeds.
