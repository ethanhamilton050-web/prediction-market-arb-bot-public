# Hedge / Bailout Strategy

*Design doc — what to do when arb execution doesn't go cleanly. v1 venue pair = **Kalshi ↔ ForecastEx** (both API, single-bucket tax). Sportsbook playbooks (A, C, D) documented but DEFERRED until tax mode unlocks. Polymarket sections kept warm but DORMANT pending operator KYC.*

## TL;DR

The arb only locks in profit if **both legs fill at expected prices**. Anything else is partial exposure. This doc defines:

1. **Order placement order** — which leg first, by pair type
2. **Sizing rules** — never take more than the thinner side can absorb
3. **Time-stop** — abort if both legs not confirmed within T seconds
4. **Bailout playbooks** — what to do when only one leg fills
5. **Bot-level enforcement** — what `live.py` must do, not what the operator should remember

Single biggest principle: **place the rejection-prone leg first**. For all-API pairs (v1 = Kalshi↔ForecastEx), both legs go near-simultaneously with FOK on each — either side rejecting cancels the other. Cleanest case. For Kalshi↔sportsbook (deferred), sportsbook leg goes first because it's slow + rejection-prone.

---

## Failure mode catalogue

| # | Outcome | Frequency reference (Kalshi↔sportsbook historical; ForecastEx TBD) | Cost if mishandled |
|---|---|---|---|
| 1 | Both legs filled at expected prices | ~60-70% | $0 (success) |
| 2 | Both legs filled but with slippage | ~15-20% | Reduced edge; profitable if slippage < expected edge |
| 3 | Leg B rejected before leg A placed | ~10-20% | $0 — clean abort |
| 4 | Leg A filled but leg B subsequently rejected | ~3-5% | Open A position; must bailout |
| 5 | Leg B accepted but leg A IOC/FOK didn't fill | ~1-3% | Open B position; must bailout |
| 6 | Geo-block on a leg | sportsbook-only | $0 — clean abort |
| 7 | Spec change / market suspended mid-trade | rare | Variable; freeze and escalate |

For Kalshi↔ForecastEx, expect lower #3-#5 rates than the sportsbook reference because both legs are FOK-capable. The measurement window will produce real numbers.

---

## Order placement strategy — by pair type

### Kalshi ↔ ForecastEx — v1 PRIMARY

Both sides are API + sub-second. Both single-bucket tax. ForecastEx is accessed via IBKR TWS socket protocol — slightly slower than REST but still sub-second.

1. Pre-flight refresh on both via WS within 1 second.
2. **Place both legs near-simultaneously** with FOK time-in-force on each. FOK guarantees either full fill or no fill — eliminates partial-fill bailout.
3. If either rejects, the other cancels itself (FOK) — net exposure zero.

**ForecastEx-specific constraint:** ForecastEx contracts can only be **bought**, not sold. To exit a position you buy the opposing side. The bot's execution model must treat ForecastEx as same-direction-only — never tries to "sell to close." Verify TWS API FOK semantics are native (not emulated via cancel-after-place) before going live.

### Kalshi ↔ Polymarket — DORMANT

*Same all-API FOK pattern as ForecastEx above. Both sides direct API (`api.polymarket.us` is the CFTC-DCM surface, NOT the legacy crypto-wallet rail at `clob.polymarket.com`). Activates when operator KYC unblocks; see `memory/polymarket-us-direct-api.md`.*

### Kalshi ↔ US sportsbook — DEFERRED until tax mode unlocks

*Sportsbook leg is slow + rejection-prone (5-15s manual, 10-20% requote per `sportsbook-execution.md`); Kalshi is fast + reliable.*

1. Pre-flight (T-0): refresh both prices via WS within 1 second. Confirm spread still exceeds fee+slippage threshold.
2. Sportsbook bet slip pre-loaded in browser (not submitted). Operator clicks "place bet" on bot confirmation.
3. **Sportsbook leg first.** Wait for "accepted" confirmation.
4. **Kalshi leg second** — IOC limit at pre-calculated breakeven.
5. If sportsbook rejected: abort. Do not place Kalshi. No exposure.

Why not Kalshi first? Failure mode #4 (Kalshi fills, sportsbook rejects) leaves you stuck holding Kalshi with no hedge — worse than #5 (sportsbook holds an unhedged but implied-edge position).

---

## Sizing rules — apply to every pair

1. **Never take more than 50% of visible depth on the THINNER side.** Buffer for the racer.
2. **Cap at sportsbook displayed max-bet limit** when sportsbook is constraining (deferred case).
3. **Cap at per-arb risk budget** — default 5% of bankroll per arb.
4. **Floor at minimum economic size.** Single-bucket floor: 1.5% gross at $50 stake. Cross-bucket floor: 3% gross at $100 stake (deferred).
5. **Match leg sizes by payout, not by stake** — see `arb_scanner.py` binary YES/NO sizing.

---

## Time-stop

Hard timeout from "decide to execute" to "both legs confirmed":

| Pair type | T (sec) | Reason |
|---|---|---|
| Kalshi ↔ ForecastEx (v1) | 15 | API but IBKR TWS has occasional 5-10s waits |
| Kalshi ↔ Polymarket (dormant) | 10 | Both direct REST, no excuse for >10s |
| Kalshi ↔ sportsbook pre-game (deferred) | 30 | Manual sportsbook dominates |
| Kalshi ↔ sportsbook futures (deferred) | 60 | Slow-moving prices |
| Kalshi ↔ sportsbook in-game | DO NOT ATTEMPT manually | Window closes faster than human can act |

If T expires with one leg unfilled, route to the appropriate bailout playbook.

---

## Bailout playbooks

### Playbook B — Leg A filled, leg B subsequently rejected (failure #4) — v1 PRIMARY

For Kalshi↔ForecastEx, this is the dominant bailout case (FOK on both sides eliminates most #3 and #5).

1. Compute current Kalshi best bid (the price you can immediately sell into).
2. If `(entry_price − current_best_bid) × position_size > bailout_budget` (default: 0.5% of arb position value), submit a Kalshi sell at-market IMMEDIATELY.
3. Otherwise hold the Kalshi position briefly (≤60s) and retry the hedge leg ONCE.
4. If retry fails or 60s passes, sell Kalshi at market regardless.
5. Discord alert: `[BAILOUT EXECUTED]` + realized P&L + root cause.

**ForecastEx-specific:** Because ForecastEx contracts can only be bought (not sold), if Kalshi is the rejected side and ForecastEx already filled, the only "bailout" is to buy the opposing ForecastEx contract — effectively closing into a smaller hedged position at potentially worse pricing. Log it in the measurement-window data.

### Playbook E — Spec change / market suspended mid-trade (failure #7)

Generic, applies to any pair.

1. Freeze the bot's execution path for this pair.
2. If only one leg is filled, do **NOT** bailout automatically — the spec change may have invalidated the breakeven math.
3. Discord alert: `[SPEC CHANGE — MANUAL REVIEW]` + both raw spec snapshots + current positions.
4. Re-run the market pair through `safety/market-pairing-procedure.md` Phase A-D before resuming.

### Playbooks A, C, D — sportsbook-specific (DEFERRED)

Removed from this file in the 2026-05-28 cleanup pass (folder is not git-tracked, so prior text is not recoverable from history). Easy to recreate when needed — they are:

- **A:** Sportsbook rejected before Kalshi placed (failure #3) — abort, no exposure; if rejection rate >30% on this market over 24h, disable the pair and alert.
- **C:** Sportsbook filled but Kalshi IOC didn't (failure #5) — retry Kalshi limit at +1¢; if still no fill, passive limit at best bid; if nothing fills in 120s, accept sportsbook position as unhedged or search alternate hedge venue.
- **D:** Geo-block on sportsbook (failure #6) — abort, no exposure; flag the user's GeoComply / state coverage.

Re-activate when `OPERATOR_TAX_MODE` flips to allow cross-bucket execution. Until then, sportsbook-paired arbs surface as `[POTENTIAL CROSS-BUCKET — TAX MODE NOT CONFIRMED]` alerts only.

---

## Pre-flight checklist (bot-enforced)

Any failure = abort. The bot MUST verify:

- [ ] Pair is in `safety/approved-pairs/` registry and `revalidate_after` is in the future
- [ ] Price refresh on both sides within 1 second
- [ ] Inverse-sum still satisfies edge + slippage budget after refresh
- [ ] Each leg has sufficient orderbook depth (≥ 1.5× target stake)
- [ ] User's geolocation passes geofence (sportsbook pairs only)
- [ ] Kalshi token budget has ≥30 write tokens available
- [ ] No active spec-change alert on either market in the last 24h
- [ ] **(v2)** Discord pre-approval session covers this arb's `(pair_type, edge, stake)` envelope — see `memory/discord-approval-design.md`

---

## Position monitoring after fill

Once both legs confirmed:

1. Record arb as `position_id` linked to both legs in DB.
2. Subscribe to `market_lifecycle_v2` + `communications` Kalshi WS channels.
3. Subscribe to ForecastEx position-update events via TWS API.
4. **Settlement reconciliation:** when both legs settle, compute realized P&L per leg + total; write to DB; emit `[ARB SETTLED]` Discord alert.
5. **Spec change alerts:** if Kalshi publishes a contract amendment for an open position, freeze further trades on that market until re-validation.

---

## Phase rollout for hedge logic

1. **Detection-only (weeks 1-3):** log would-be arbs, run placement decision tree in simulation, predict failure mode. No real money.
2. **Single-bucket auto-execute (weeks 4-7):** Kalshi ↔ ForecastEx only. FOK on both legs. Playbooks B + E wired. Start at $25 max stake. Discord pre-approval gate enforced.
3. **Cross-bucket with manual sportsbook (DEFERRED):** activates when `OPERATOR_TAX_MODE` flips post-CPA. Bot proposes the trade, operator clicks sportsbook manually, bot auto-places Kalshi after sportsbook confirms. Playbooks A, C, D activate.
4. **Polymarket revival:** when operator KYC clears, flip `EARLY_ACCESS_ACTIVE=true`, add Kalshi↔Polymarket pairs to the registry. Same all-API FOK pattern.

---

## Per-arb ledger fields

```
arb_id, opened_at, closed_at, pair_id, stake_a, stake_b,
fill_price_a, fill_price_b, expected_edge, realized_edge,
slippage_a, slippage_b, bailout_invoked (bool), bailout_playbook_id,
failure_mode (1-7), latency_a_ms, latency_b_ms,
venue_b, geo_state, tax_bucket (single|cross)
```

Dashboard reads this directly. After 30 days the bot answers: actual failure-mode distribution vs expected, mean slippage per pair, mean realized vs expected edge, total bailout cost per arb.

---

## Open questions

- [ ] Bailout budget %: 0.5% reasonable or too tight for ForecastEx? Tune during measurement window.
- [ ] ForecastEx FOK semantics on TWS API — native or emulated?
- [ ] Polymarket FOK behavior — verify when Polymarket revives.
- [ ] Kalshi `market_lifecycle_v2` channel latency — measure during measurement window.
