# Market Pairing Safety Procedure

**Project**: Prediction Market Arb Bot (sibling to `../Arbitrage Bot/`).
**Purpose**: Prevent the resolution-rule mismatch trap by forcing explicit verification before any market pair across two platforms is treated as arbable.
**Status**: This is the v1 procedure. Every market pair the bot acts on MUST pass this checklist first.

---

## Why this exists (the lesson we're avoiding)

**The 2024 government shutdown disaster:**
- Polymarket listed "Will the US government shut down in 2024?" — resolved **YES** (a shutdown happened in their fiscal-year window).
- Kalshi listed what looked like the exact same market — resolved **NO** (their contract spec used a different fiscal-year cutoff that excluded the actual shutdown).
- People who "arbed" both lost **both legs**. Net loss = -100% of bankroll on that arb, not +X% profit.

The cost of this kind of mistake is **catastrophic** — not just a missed arb, but a guaranteed loss equal to your full position size. One bad pair can wipe out months of arb profit.

This procedure exists so that no pair gets added to the bot without somebody (you, eventually a future Claude session) having read both contract specs end to end and confirmed they actually describe the same event with the same resolution rules.

---

## The hard rule

> **No market pair gets auto-arbed by the bot unless it has passed every phase of this checklist AND is stored in the approved `market_pairs` table.**

If a price-shape arb is detected on an unapproved pair, the bot may surface it as **`POTENTIAL ARB (UNVALIDATED)`** — but it MUST NOT auto-trade and the Discord alert MUST flag it for manual review.

---

## Phase A — Pull both specs in full

For the candidate pair, before answering anything else:

- [ ] Pull Platform A's **complete** market description — title, body, fine print, resolution criteria, settlement source, cutoff times.
- [ ] Pull Platform B's **complete** market description — same fields, in full.
- [ ] Save both raw text snapshots to disk at `safety/spec-snapshots/<pair-id>/{platform-a,platform-b}.txt` with the fetch timestamp at the top.

If either platform doesn't expose the full spec to a non-account-holder, you need an authenticated fetch — do not proceed with a partial spec.

---

## Phase B — The 7-point matching check

Answer all 7 questions for **both** platforms side by side. **Any mismatch = pair DISQUALIFIED.** No exceptions, no "close enough."

### 1. Event identity
Are A and B referring to literally the same real-world event instance?
- Same teams / parties / entities (full official names, not nicknames)?
- Same date / time?
- Same season / instance (e.g. "Super Bowl LX" not just "Super Bowl")?

### 2. Resolution trigger
What is the **exact** condition that makes the contract resolve YES? Copy the verbatim text from each spec.
- Watch for soft words: "win" can mean outright, cover, beat the spread, win conference, win division.
- Watch for combined conditions: "X happens AND is confirmed by Y."

### 3. Resolution time
At what exact moment is the answer locked in?
- Calendar date AND time-of-day AND time zone.
- Watch for: end-of-calendar-year vs end-of-fiscal-year, election night vs certification day vs inauguration day, game end vs official sportsbook grading delay, "by date X" vs "on date X."
- **This is the field that caused the 2024 gov shutdown disaster.** Be paranoid here.

### 4. Resolution source
What authority or data feed decides the outcome?
- Named source: AP, Reuters, official league, government agency (which one), specific exchange's closing price (which exchange, which feed), etc.
- If sources differ between platforms, have they ever disagreed in the past? Document any historical disagreements.

### 5. Scope / inclusion rules
What edge cases count toward YES?
- Sports: does OT count? Shootout? Penalty kicks? Forfeit? Walkover?
- Econ: does an intermeeting Fed cut count? Does a 12.5bp move count as "a cut"?
- Politics: does a recount change the answer? Does a court overturn change the answer?
- Crypto: does a flash crash through the threshold count if it recovers in the same minute?

### 6. Cancellation / void rules
What happens if the event doesn't occur as expected?
- Returned stake? Forced NO? Forced YES? Pro-rated?
- Postponement: does the contract roll over or void?
- Player/team withdrawal: does the contract void or proceed?
- **Different cancellation rules between platforms = pair DISQUALIFIED**, even if the headline event matches.

### 7. Rounding / threshold precision
For numeric thresholds:
- "Above $X" — strictly `>` or `>=`?
- What decimal precision? (BTC priced to the cent vs to the dollar matters.)
- What's the reference price feed? Spot or futures? Index or single venue?

---

## Phase C — Historical sanity check

For the **type** of market (not the exact instance):

- [ ] Find 2-3 past markets of the same TYPE that have already resolved on Platform A.
- [ ] Find 2-3 past markets of the same TYPE that have already resolved on Platform B.
- [ ] For each, confirm the resolution matched what the spec said it would.
- [ ] If there were past instances where both platforms ran the same event TYPE, confirm they resolved the same way.

If any past resolution surprised you, the spec is ambiguous or being interpreted in a non-obvious way. **DISQUALIFY** until you understand why.

---

## Phase D — Red-flag immediate disqualifiers

Any of these = pair DISQUALIFIED, full stop, no override:

- [ ] Spec uses subjective language: "at exchange discretion," "as the team decides," "as we determine."
- [ ] Resolution source is not named explicitly (e.g. "official sources" without naming which one).
- [ ] Time zone is not stated for any time-based cutoff.
- [ ] Sports market where one platform counts OT and the other doesn't (or one is unclear).
- [ ] One side has a "void on injury / postponement / forfeit" clause and the other doesn't.
- [ ] One side is a "by date X" market and the other is an "on date X" market — these resolve differently the moment the event happens any time other than exactly date X.
- [ ] Either side's market has fewer than ~$1,000 of resting depth on the order book (liquidity too thin for clean fills; partial-fill risk dominates).
- [ ] Event is already in-progress (live arb has different risk model; defer to a separate procedure later).

---

## Phase E — Approved-pair record

Every pair that passes Phases A-D gets a record stored at `safety/approved-pairs/<pair-id>.md`, with these fields filled in:

```
pair_id:                    <unique slug, e.g. "kalshi-dk-superbowl-lx-winner-chiefs">
platform_a:                 Kalshi
platform_a_market_id:       <Kalshi ticker / market ID>
platform_a_spec_url:        <link>
platform_a_spec_snapshot:   safety/spec-snapshots/<pair-id>/platform-a.txt
platform_b:                 DraftKings (via The Odds API)
platform_b_market_id:       <Odds API event_id + market + outcome>
platform_b_spec_snapshot:   safety/spec-snapshots/<pair-id>/platform-b.txt

canonical_event_label:      "Kansas City Chiefs win Super Bowl LX"

matching_check_answers:
  1_event_identity:         <verbatim, both sides>
  2_resolution_trigger:     <verbatim, both sides>
  3_resolution_time:        <verbatim, both sides>
  4_resolution_source:      <verbatim, both sides>
  5_scope_inclusion:        <verbatim, both sides>
  6_cancellation:           <verbatim, both sides>
  7_rounding_threshold:     <verbatim, both sides>

historical_sanity_examples: <list of 2-3 past markets reviewed + outcomes>

approved_by:                <user name>
approved_at:                <ISO timestamp>
approved_for_max_position:  <$ — start small, e.g. $50-100 for first arbs on this pair>
revalidate_after:           <ISO date — see Phase F>
```

The bot reads this directory at startup. Any market_pair_id NOT in this directory is treated as unvalidated and cannot trigger an automated trade.

---

## Phase F — Re-validation triggers

A previously-approved pair MUST be re-validated through Phases A-D again if any of these happen:

- Either platform publishes a spec change (track via "spec snapshot" date in the approval record).
- A "weird" resolution occurs on either side — anything that surprised you or anyone in the prediction-market community.
- More than **60 days** have passed since the last validation on any pair of this type.
- The position size is being raised more than 2x from the previously approved `approved_for_max_position`.
- A new platform is added (e.g., adding Polymarket means every Kalshi pair needs a separate validation against Polymarket).

---

## Phase G — What the bot actually does at runtime

This is what the code in `event_matcher.py` and `live.py` must enforce:

1. **Detection** — Bot fetches prices, computes inverse-sum, finds candidate arbs by SHAPE only.
2. **Approval gate** — Bot looks up `(platform_a_market_id, platform_b_market_id)` in the approved-pairs registry.
3. **If pair IS approved**:
   - Discord alert prefixed with `[VALIDATED ARB]`
   - Includes stake math
   - Includes link to the approved-pair record
   - Bot may auto-execute on Kalshi side if execution is enabled AND stake is within `approved_for_max_position`
   - Sportsbook leg is always manual (never auto)
4. **If pair is NOT approved**:
   - Discord alert prefixed with `[POTENTIAL ARB — UNVALIDATED, DO NOT TRADE]`
   - Includes BOTH market specs raw, side by side
   - Includes a checklist link pointing to this document
   - Bot will NOT auto-execute under any circumstance
5. **If pair was approved but `revalidate_after` is in the past**:
   - Treated as UNVALIDATED until re-run through this checklist
   - Discord alert prefixed with `[STALE VALIDATION — RE-CHECK BEFORE TRADING]`

---

## Known mismatch log

Append to this table every time we find or hear about a real-world mismatch — these are our institutional memory of what kinds of traps exist.

| Date | Platform A | Platform B | The market | The mismatch | Lesson |
|---|---|---|---|---|---|
| 2024 | Polymarket | Kalshi | "US government shutdown 2024" | Different fiscal-year cutoffs in the resolution-time field. Polymarket counted a shutdown that happened in calendar 2024; Kalshi's spec required it inside their own fiscal-year window that excluded the actual event. | Question 3 (Resolution time) caught this if read verbatim. **Always paste both time-cutoff clauses side by side, never paraphrase.** |

(Add new entries as we find them.)

---

## Quick checklist (printable)

Use this as the one-page version when running the procedure on a new pair:

```
PAIR: __________________________________

Phase A — Specs pulled in full?           [ ] A  [ ] B
Phase B — 7-point matching (all match):
  1. Event identity                       [ ]
  2. Resolution trigger                   [ ]
  3. Resolution time (TZ stated!)         [ ]
  4. Resolution source                    [ ]
  5. Scope / inclusion                    [ ]
  6. Cancellation / void                  [ ]
  7. Rounding / threshold                 [ ]
Phase C — Historical sanity (2-3 past)    [ ]
Phase D — No red flags                    [ ]
Phase E — Record written to disk          [ ]
Phase F — revalidate_after set            [ ]

APPROVED FOR MAX POSITION: $ __________
APPROVED BY: __________  AT: __________
```

If any Phase B box is unchecked or any Phase D flag triggers — **DISQUALIFY**. No partial approvals.
