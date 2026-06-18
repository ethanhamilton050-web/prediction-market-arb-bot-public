# Kalshi Regulatory Status — May 2026

*Trimmed 2026-05-28: detailed lawsuit-by-lawsuit prose dropped; this file keeps the practical TL;DR + state table. Underlying legal landscape is changing quarterly — re-verify before scaling positions on any sports market.*

## TL;DR (practical impact for arb bot)

- **Sports markets:** tradeable but fragile. Size small, geo-aware. Up to ~20% of US users blocked from any given sports contract. **Relevant to v1 only when sportsbook bucket unlocks** (cross-bucket arbs use sports overlap).
- **Election markets:** legal at federal level, safe for arb logic. **v1-relevant.**
- **Fed / economic contracts:** lowest regulatory risk, the v1 anchor category. Zero existential threat.
- **Kalshi platform existential risk:** low. $22B Series F in May 2026 funds years of litigation.
- **Single-bucket hedge counterparty:** ForecastEx (via IBKR) is the v1 second venue. PredictIt usable but $850/contract cap kills size. Polymarket would qualify but is dormant pending operator KYC.

## State availability (May 2026)

| State | Sports markets | Election markets |
|---|---|---|
| **NJ** | Available, pending NJ en banc petition (Third Circuit ruled for Kalshi April 2026) | Available |
| **NY** | Available | Available |
| **PA** | Available | Available |
| NV | Blocked (Nov 2025 reversal + March 2026 state TRO) | Available |
| MA | Geofenced (Jan 2026 state PI) | Available |
| AZ | Blocked + criminal charges (March 2026) | Available but litigated |
| WI | Litigated (April 2026 AG suit) | Available |
| Restricted list overall | AZ, IL, MA, MD, MI, MT, NJ (partial), OH, NV | None |

Kalshi remains live in 40+ states. Operator's allow-list (NJ/NY/PA) is fine across categories.

## Self-imposed restrictions (March 2026)

- Political candidates barred from trading their own markets
- Athletes / coaches barred from related sports markets

These don't affect the bot but are worth knowing when interpreting volume / liquidity oddities.

## Kalshi existential risk — low

- May 2026: $1B Series F at $22B (Coatue, Sequoia, a16z, Paradigm, Morgan Stanley, ARK)
- 19 active federal lawsuits as of Jan 2026; winning the important ones (Third Circuit April 2026)
- Leadership stable; Trump Jr. as strategic advisor (political insulation since Jan 2025)
- **Not going anywhere short-term.** Litigation continues for years; platform is funded for it.

## Other CFTC-DCM venues (status)

- **ForecastEx** (via Interactive Brokers): CFTC DCM + DCO. v1 second venue. Institutional-leaning, no aggressive retail push, free API through IBKR.
- **Polymarket US** (formerly QCX): CFTC DCM. Direct API at `api.polymarket.us`. **Dormant for this operator** — iOS-only KYC + waitlist #1.4M. See `memory/polymarket-us-direct-api.md`.
- **PredictIt:** No-action letter Dec 2025, DCM + DCO Sept 2025. $850/market cap = unusable for size. Price reference only.
- **Crypto.com CDNA:** CFTC DCM but **app-only, no API** — dropped 2026-05-28 (see `memory/polymarket-replacement-strategy.md`).

## Sources

- [Third Circuit Affirms Kalshi's Preliminary Injunction — Skadden](https://www.skadden.com/insights/publications/2026/04/third-circuit-affirms-kalshis-preliminary-injunction)
- [Kalshi — Wikipedia](https://en.wikipedia.org/wiki/Kalshi)
- [U.S. Prediction Market Legal Status 2026 — Lines.com](https://www.lines.com/guides/u-s-prediction-market-legal-status-state-by-state)
- [ForecastEx (Interactive Brokers) Review 2026 — Market Math](https://marketmath.io/platforms/forecastex)
- [Kalshi revenue / valuation — Sacra](https://sacra.com/c/kalshi/)
