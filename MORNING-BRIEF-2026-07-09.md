# Morning brief — 2026-07-09 (overnight autonomous run)

You said "you do everything." I did everything that was safe and doable without you, and verified
it. **The bot was broken — it couldn't start at all — and it's fixed and running now.** The one
wall I can't get past: the go-forward venue (Polymarket US) is **iOS-only** and you have no iPhone,
so it's unreachable until that changes. Details + the few remaining decisions are below.

**Safety unchanged: `EXECUTION_ENABLED=false`. I built no trading/auth code, touched no secrets,
flipped nothing. The only real-DB change was the cleanup you authorized (backed up first).**

---

## ✅ Done + verified overnight

**1. CRITICAL — the bot couldn't start; now fixed.**
`init_db()` was crashing on the real `data/predmarket.db`: the Sonnet audit's R52 `UNIQUE` index
couldn't build over **2 duplicate open positions** — stray `F1/K1` *test fixtures* that had leaked
into the real ledger. Since you authorized it, I:
- Backed up the ledger → `data/predmarket.db.bak-2026-07-09` (31.7 MB, gitignored).
- Deleted the 2 stray positions + their 4 legs (guarded: the script aborts if any open position
  isn't the known test key). `tax_ledger` was empty and is untouched; the 135,108 real snapshots +
  1,359 real arbs are untouched.
- **Verified:** `init_db()` now succeeds, and **`live.py --once` runs end-to-end** — enumerated
  7,435 Crypto/Sports events → 97 short-dated watch sets, clean scan, `execution_enabled=False`,
  `kalshi_env=prod`. `dashboard.py` / `discord_bot.py` share the same `init_db`, so they're
  unblocked too.

**2. Fixed the leak that caused it.** `conftest.py` used `setdefault`, so `pytest` in a shell with
`DATABASE_PATH` set wrote test rows into the real DB. Changed to a forced temp-DB override — tests
can never touch the real ledger again. (243→244 tests still pass.)

**3. Corrected the fee model (both venues) + fixed a latent bug.**
- `fees.py` `polymarket_fee`: **0% → the real taker formula** `0.06·C·p·(1−p)` (banker's-rounded).
  The old 0% was provably wrong (docs.polymarket.us/fees.md).
- **Decoupled ForecastEx from `polymarket_fee`** — it was *aliasing* it, so the moment the poly fee
  became non-zero it would have silently charged ForecastEx. Added an explicit `forecastex_fee`
  (0). This is the more important fix.
- Limitless probe `FEE_BUFFER`: 0.02 → 0.03 (real taker max ~3%; makers pay 0%).
- Updated `tests/test_fees.py` + `tests/test_arb_scanner.py` to pin the corrected values.

**4. Full Polymarket US build spec** (primary docs + a live probe) — ready for when you can onboard;
see below.

**5. Everything green:** **244 tests pass, ruff clean, `live.py --once` runs.**

---

## 🔴 The hard blocker: Polymarket US is unreachable for you right now

You have no iPhone, and I confirmed (2 sources + the docs) the **regulated Polymarket US is
iOS-app-only — Android and web have NOT launched, no timeline.** (The Android app on the Play Store
is the *international* crypto app — a different, US-geoblocked, no-KYC product.) Consequence:
- **No iPhone → no KYC → no API keys.** And its market data isn't public either (every endpoint
  returns `401 "Missing required API key headers"`, contradicting the docs), so **nothing — not
  even read-only price data — can be pulled or built until you onboard.**

**Your "phone app ↔ desktop program" question — good news, the phone is a ONE-TIME gate, not a
runtime bridge.** Confirmed from the docs: the iPhone app is needed *only* for the one-time KYC.
After that you generate the Ed25519 API keypair on the **website** `polymarket.us/developer` (opens
in a desktop browser), drop the keys in the bot's `.env`, and the desktop bot calls `api.polymarket.us`
directly — **the phone is never needed again.** So you don't need to own an iPhone or connect it to
your desktop; you just need to **borrow one for ~15 minutes to pass KYC once.**
- **Your options, best first:** (a) **borrow an iPhone once** to KYC → mint keys on the web → run
  everything from your desktop (recommended — cheapest unblock); (b) wait for their Android/web
  launch ("coming soon", no date); (c) use a *different* reachable venue for cross-venue sports
  (Crypto.com — researching now).

---

## Sports plan (you said "pursue sports")

Since the cross-venue sports partner (PMUS) is blocked:
- **Works NOW, zero new deps:** Kalshi **single-venue** sports complete-set — already live (tonight's
  scan watched 97 Crypto/Sports sets). This is the sports arb you can pursue today. *0 arbs this
  instant = markets were efficient, not a bug.*
- **Cross-venue sports** needs a reachable 2nd venue. I researched **Crypto.com** (result below).

### Crypto.com / CDNA sports venue — researched, **NO-GO for the bot now** (watch-item)
The venue is **CDNA (Crypto.com | Derivatives North America)** = OG Prediction Markets, the former
Nadex. On paper it's the *best-fit* sports partner: a **CFTC DCM/DCO** (same tax bucket as Kalshi →
**tax-clean**, unlike Limitless), **USD-settled**, **Android/web reachable (no iPhone)**, sports
markets **structurally identical to Kalshi** (binary YES/NO $0–$1; Winner/Spread/Totals/Player; same
leagues + same real games), cheap fees (maker $0, taker ~1–1.75¢/contract). **But two independent
dealbreakers for an automated bot:**
1. **No retail sports API.** Crypto.com's own API page marks Predictions **REST + WebSocket "Coming
   soon"**; only **FIX is "Available" and it's institutional** ("built for institutions, market
   makers and data partners", via an FCM). The API data covers crypto/politics/economics — **sports
   isn't in it** — and it's **data-only, no order placement**. Retail sports trading is **app-only**.
   → your desktop bot can't trade it programmatically. *(This alone kills it for automation.)*
2. **State access:** **NY doesn't offer it** (the lone outlier state); **NJ withdrawn** (C&D, Dec
   2025); only **PA** is likely OK. Two of your three states are out.

Plus settlement-rule traps (soccer: Kalshi 3-way Tie vs Crypto 2-way $0.50/$0.50-on-draw) — avoidable.
**Watch-item:** re-check when Crypto.com's Predictions **REST/WS flips to "Available" AND adds
sports** — then it'd be a tax-clean, Android-reachable partner (great from PA).

**Bottom line across all cross-venue sports candidates → Polymarket US is the only automatable one:**

| Venue | Bot API? | Reachable NJ/NY/PA? | Tax | Blocker |
|---|---|---|---|---|
| **Polymarket US** | ✅ public REST | ✅ all 3 (fed DCM) | clean | **iOS KYC once → borrow iPhone** |
| **Crypto.com/CDNA** | ❌ app-only (REST "coming soon") | ⚠️ PA only (NJ/NY out) | clean | no sports API + state law |
| **Limitless** | ✅ public | ⚠️ ToS bans US | ❌ non-DCM crypto | ToS + oracle mismatch |

→ **Borrow an iPhone once and Polymarket US is your tax-clean, all-3-states, API-driven sports partner.**

---

## Polymarket US build spec (verified 2026-07-08 — for when you can onboard)

- Base `https://api.polymarket.us`, REST `/v1/…`, WebSocket (markets+private), gRPC.
- **Auth:** `X-PM-Access-Key`/`X-PM-Timestamp`(ms)/`X-PM-Signature`; sign `timestamp+method+path`
  with Ed25519 base64, ≤30s skew; keys minted at `polymarket.us/developer` after iOS KYC.
- **Markets:** `GET /v1/markets` (filters active/closed/`categories[]`/`sportsMarketTypes[]`/…).
  **Book:** `GET /v1/markets/{slug}/book` → `bids[]`+`offers[]`, `{px:{value,currency},qty}` —
  **explicit offers, so no synthesized-ask R12 landmine.** px units undocumented (resolve via probe
  once keys exist).
- **Orders:** LIMIT/MARKET; TIF DAY/GTC/GTD/IOC/**FOK** — **true FOK supported** (unlike ForecastEx,
  so a PMUS hedge leg can be atomic). Rate limit 20 req/s.
- **Fees:** `Fee=Θ·C·p·(1−p)`, taker Θ=0.06 / maker Θ=−0.0125 (rebate) — now in `fees.py`.
- **Products:** sports (all major leagues) + politics live; **crypto/Fed/CPI/finance "coming soon",
  0 launched** → only near-term Kalshi overlap is sports↔sports.
- `probe_polymarket_us.py` is your post-KYC preflight (currently 401s by design; wire keys in, then
  it resolves the px units + YES/NO book shape). Wiring hook already at `venue_clients.py:67`.

---

## Remaining decisions (all yours; my rec on each)

1. **Polymarket US path? — you answered: prefer not to use an iPhone (would borrow if need be).**
   So the plan is: **Crypto.com (Android-native) is the preferred path IF it ships a sports API** —
   a **weekly watch is now set up** (`cryptocom-predictions-api-watch`, Mondays ~9am, runs while the
   Claude app is open; **click "Run now" once to pre-approve its web access** so future runs don't
   stall). **Polymarket US (borrow an iPhone once for KYC) is the fallback** if you want cross-venue
   sports sooner. Still your call which to pursue; nothing else is blocked on it.
2. **Alternative sports venue?** Crypto.com is now researched → **NO-GO for the bot** (no sports
   API + NJ/NY blocked; see above). The only remaining non-Polymarket path is a sportsbook via the
   SportsGameOdds aggregator — a different animal (vig-priced, not a clean binary hedge). *Rec:
   don't; borrow an iPhone once for Polymarket US instead — it's the clean path.*
3. **CPA brief** (ready in `research/venue-decisions-2026-07-08.md`) — engaged a CPA yet?
4. **ForecastEx host checks** — blocked on the IBKR Gateway being down. Start it and the ForecastEx
   cross-venue leg can be exercised.
5. **Keep tonight's code changes?** conftest hardening, fee fixes, `probe_polymarket_us.py` — all
   verified (244 green). Revert any you dislike; I recommend keeping all.
6. **Limitless** — still NO-GO / read-only (unchanged). Confirm you're good with that.

---

## Blocked on you (cannot be automated)
- Polymarket US KYC (needs an iPhone — no Android/web).
- The CPA call.
- Starting the IBKR Gateway (for ForecastEx checks).
- Any decision to enable execution (stays off).

## Files changed tonight
- `data/predmarket.db` — cleaned (restore point: `data/predmarket.db.bak-2026-07-09`).
- `conftest.py`, `fees.py`, `tests/test_fees.py`, `tests/test_arb_scanner.py` — fixes (244 green).
- `probe_polymarket_us.py` — new post-KYC preflight. `probe_limitless.py` — fee buffer.
- `research/venue-decisions-2026-07-08.md` (venue calls + CPA brief), this brief, and memory.
