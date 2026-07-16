# Opus-tier venue/tax decisions — 2026-07-08

Closes section 3 ("Still open — Opus/human-tier, not code") of `SESSION_HANDOFF_2026-07-08.md`.
Each call below is backed by current (2026-07-08) web research, adversarially verified (3-vote),
plus a fresh live `probe_limitless.py` run. No code changed, no execution touched
(`EXECUTION_ENABLED=false`). Detection-only posture unchanged.

---

## 1. Limitless integration lane → **NO-GO. Keep read-only.**

Three independent blockers, each sufficient on its own:

1. **ToS now bans US trading + access is on borrowed time.** Limitless's Terms of Service
   (last updated **2026-06-19**) list the United States as a *trading-prohibited* jurisdiction
   verbatim, and reserve the right to "terminate Your access immediately and without notice."
   The operator's 2026-06-29 "I can trade" was already *against* the written ToS (the offshore
   Base platform is wallet-based/permissionless, so the front-end geofence is porous — not
   permission). Meanwhile **Limitless Markets US, LLC filed a CFTC DCM application 2026-05-01**
   (pending, one of ~20). This is the Polymarket playbook: ban US offshore, spin up a regulated
   US entity — which historically *precedes* a hard cutoff of offshore US access. Building an
   automated money-moving leg on a venue that bans you and may cut you off without notice is a
   bad foundation.

2. **No clean hedge exists — the arb math doesn't close.**
   - *Single-venue:* dead. Fresh probe (2026-07-08): 36 fully-priced partitions, **every one
     ≥ $1 buy-side**; tightest was *World Cup: Golden Ball Winner* at 0.996 — 0.4% gross on a
     months-out futures lock, doesn't clear any realistic fee. Confirms the 06-29 conclusion on
     current books.
   - *Cross-venue:* the catalog **has** broadened since the 9-day-old memory (now: "close above
     $STRIKE by date" ladders, NegRisk price-bucket partitions, weekly stock direction, World
     Cup / esports / Fed / GDP) — but it still doesn't yield a **clean** Kalshi hedge:
     - Strike ladders skew to **Asian indices** (TAIEX / KOSPI / TA-35) and single US stocks
       "up/down weekly" → little same-underlying/same-strike/same-date overlap with Kalshi's US
       ladders.
     - **Resolution is Pyth spot (auto) + manual for sports/politics — nothing settles off
       CME CF BRTI or an official equity close.** Kalshi crypto settles off CME CF BRTI/BRR and
       equities off official closes. Different feed + different snapshot time = a **basis bet,
       not a riskless hedge.** This is exactly the settlement-source trap that once fabricated a
       22% phantom CPI edge (CLAUDE.md trap #6). Even where shapes overlap (Fed, GDP), the
       oracle mismatch makes it directional risk, not arb.

3. **Tax bucket gate.** Limitless is a non-CFTC, on-chain, USDC-settled venue → it does **not**
   share Kalshi's tax bucket and adds a second reporting stream (every USDC in/out is a property
   disposition) plus §1092 straddle risk on offsetting cross-venue legs. The locked single-bucket
   default forbids it until the CPA sign-off (see the brief in §4). See also `default-tax-strategy`.

**Fee-model note (latent code gap, not a live bug):** the probe's `FEE_BUFFER = 0.02` is
empirically wrong. Real Limitless schedule (docs, verified): **makers pay 0%** (and can earn
100%-of-taker-fee rebates on daily/hourly/15-min crypto); **takers pay 0.40%–3.00% price-dependent
BUY** (peaks ~3% near $0.50, falls toward the extremes) / 0.42%–1.50% sell. `fees.py` has **no
`limitless` entry**. Both are harmless while Limitless stays read-only. IF it's ever revisited,
the fee must be modeled as order-type- AND price-dependent (favor maker/limit), not a flat buffer.

**Operator-only:** the ToS-violation call (self-custodied on Base lowers seizure risk but access
can vanish), and whether to just wait for the regulated Limitless Markets US DCM instead.

---

## 2. Regulated `api.polymarket.us` → **WORTH ONBOARDING (but temper expectations).**

This is the strongest finding of the session: **the waitlist is gone.** Polymarket US removed its
US waitlist and opened to retail (May 2026); the Dec-2025→May-2026 invite-only phase is over.

- **It's the first genuinely US-legal, tax-clean second venue available to this operator.**
  Operated by **QCX LLC (d/b/a Polymarket US)** — a CFTC-regulated **DCM/DCO**, USD-settled through
  FCMs (no crypto/USDC), federally regulated so **NJ/NY/PA residency is not a barrier**. Because
  it's a DCM like Kalshi, it very likely shares Kalshi's tax bucket → it **sidesteps the
  cross-bucket problem that blocks Limitless.** That alone makes it a better second-venue candidate
  than Limitless.
- **API is public:** `docs.polymarket.us`, base `https://api.polymarket.us`, **Ed25519** request
  signing (`X-PM-Access-Key` / `X-PM-Timestamp` / `X-PM-Signature`), official Python + TS SDKs,
  keys minted at `polymarket.us/developer` **after** iOS KYC. (Confirms the Ed25519 scheme the old
  deleted `polymarket_api.py` targeted — that landmine work would apply here, not to crypto
  polymarket.com.)
- **BIG caveat for arb:** the regulated DCM's live products are **overwhelmingly SPORTS + emerging
  politics. Crypto / Fed / CPI / finance are "coming soon."** So today there is **nothing to pair
  against Kalshi's macro ladders** here — the near-term overlap is only **Kalshi-sports ↔
  Polymarket-US-sports.** Re-check `docs.polymarket.us/changelog.md` for the finance/economics
  launch before treating it as a macro hedge leg.

**Operator-only:** onboarding needs an **iPhone** (iOS app is the documented KYC path: gov ID +
SSN + proof of residency + selfie), then generate API keys at `polymarket.us/developer`. An Android
app exists on the Play Store but whether it's open to new US users vs. still gated is **unconfirmed**
— if you have an iPhone, use it. No web signup. **Recommendation:** operator completes KYC + key
gen; then we re-scope which markets actually overlap Kalshi before building anything (don't
speculatively re-implement the Ed25519/signing path until there's an account and a real pair).

---

## 3. Limitless tax-bucket policy → still a **CPA call.** Brief is ready (§4).

Unchanged: I can't and shouldn't pick the characterization. But the research maps the landscape
tightly and produces the exact question set. Headline: **there is zero IRS guidance** on
prediction-market contracts as of mid-2026 — characterization is a defensible-position choice, not
a rule. Kalshi's DCM status is the *strongest but contested* argument for §1256 (60/40); the live
counter is the §1256(b)(2)(B) swap-exclusion (CFTC calls these "binary options that are swaps").
A non-DCM on-chain venue (Limitless) is very unlikely to be §1256 and stacks a USDC-disposition
reporting stream + §1092 straddle risk. **Note:** this cross-bucket problem is a **Limitless**
problem — a second **DCM** (Polymarket US) largely avoids it, which is another reason to prefer §2.

---

## 4. CPA brief — ready to send

> **Subject: Tax treatment for automated prediction-market trading (Kalshi + possible 2nd venue)**
>
> I run an automated strategy trading event contracts. Today everything is on **Kalshi** (a
> CFTC-regulated Designated Contract Market, USD-settled). I'm deciding whether to add a second
> venue and need your read before I do. Two candidate second venues: **Polymarket US** (also a
> CFTC DCM, USD-settled) and **Limitless** (a non-CFTC, on-chain market on Base, settled in **USDC**
> stablecoin). I trade from **NJ, NY, and PA**. I understand there's no IRS guidance directly on
> point and that you'll need to choose a defensible position. My questions:
>
> 1. **Kalshi character:** Do you support a **§1256** position (60/40, Form 6781, Dec-31
>    mark-to-market) for Kalshi CFTC-DCM event contracts, given the unresolved §1256(b)(2)(B)
>    swap-exclusion? If yes, do we attach a Form 8275/8275-R disclosure? If not §1256, is it
>    ordinary income (Sch 1 / Sch C) or gambling (§165(d) + the OBBBA 90%-loss cap)?
> 2. **Limitless character:** How would you treat a **non-DCM, on-chain, USDC-settled** venue —
>    short-term capital, ordinary, or gambling?
> 3. **Cross-bucket netting:** Can Kalshi (§1256/capital) and Limitless (ordinary/capital) P&L
>    ever be netted, or are they permanently separate buckets? What's my phantom-income exposure on
>    an economically **flat** cross-venue hedge?
> 4. **Straddle (§1092):** Do offsetting long-Kalshi / long-Limitless positions on the same event
>    constitute a straddle — deferring losses on one leg / suspending holding periods?
> 5. **Year-end timing:** How do we handle the mismatch where §1256 forces a Dec-31 mark on open
>    Kalshi legs while Limitless legs realize only on close, for hedges straddling year-end
>    (including estimated tax on phantom marks)?
> 6. **USDC bookkeeping:** Do I need per-lot USDC cost-basis tracking (Form 8949) for every
>    Limitless trade — and for any crypto-funded Kalshi deposit via ZeroHash (1099-DA) — or can
>    near-peg de-minimis be ignored? Note: no platform issues a complete event-contract 1099-B; I
>    self-reconstruct P&L.
> 7. **Trader status:** Does an automated, high-volume, high-turnover book make this a trade or
>    business (Sch C, possible §475 mark-to-market election), and does that change character/loss
>    treatment?
> 8. **State (NJ / NY / PA):** Does each state recognize §1256 60/40, and how do their
>    gambling-loss rules differ from the federal 90% cap for 2026+, given my multi-state activity?
> 9. **Polymarket US vs Limitless:** Since **Polymarket US is also a CFTC DCM**, does adding it
>    (instead of Limitless) keep me in a single, cleaner tax bucket with Kalshi and avoid the
>    USDC-disposition and cross-bucket issues above?
> 10. **Bottom line:** Does the incremental tax cost + straddle risk + USDC bookkeeping of a
>     **non-DCM crypto** venue outweigh the arb edge vs. staying Kalshi-only (or adding only the
>     second DCM)?

Key facts for the CPA (verified 2026-07): no IRS Revenue Ruling/Notice/PLR/FAQ on prediction
markets exists; the §1256 vs swap-exclusion fight may reach the Supreme Court; OBBBA (signed
2025-07-04) caps gambling-loss deductions at 90% starting 2026; Kalshi issues only 1099-INT /
1099-MISC (and 1099-B/1099-DA for crypto deposits via ZeroHash), not a comprehensive event-contract
1099-B.

*Not tax advice — a landscape map + question set. The CPA picks the characterization.*
