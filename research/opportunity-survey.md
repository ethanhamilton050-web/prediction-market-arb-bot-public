# Cross-platform arb opportunity survey

*Snapshot: 2026-05-28. v1 = Kalshi + ForecastEx only. Polymarket dormant, sportsbooks deferred, CDNA dropped. See `memory/polymarket-replacement-strategy.md` for rationale.*

## TL;DR

For v1, opportunity = **Kalshi ↔ ForecastEx on politics + macro + climate**. Sports and entertainment are Kalshi-only until Polymarket revives or the sportsbook bucket unlocks. ForecastEx volume is thinner than Kalshi, so expect spiky cadence — clustering around scheduled macro events (FOMC, CPI, jobs report) — rather than steady daily flow.

**Realistic expectation at v1:** 1-3 *executable* arbs per week, mostly event-driven, edges 1-3% net after fees. Not life-changing; enough to validate the plumbing.

**Top 5 v1 shortlist:**
1. Kalshi ↔ ForecastEx — FOMC rate decision (cleanest spec, 8x/year)
2. Kalshi ↔ ForecastEx — CPI YoY range (monthly, BLS-resolved)
3. Kalshi ↔ ForecastEx — NFP range (monthly, BLS-resolved)
4. Kalshi ↔ ForecastEx — 2026 House control (live now)
5. Kalshi ↔ ForecastEx — 2026 Senate control (live now)

---

## 1. Per-category landscape — v1 lens

### Politics / elections — v1 lane

- **Pair:** Kalshi ↔ ForecastEx (and Polymarket once it revives)
- Sportsbooks **cannot legally list** US federal elections (CFTC exclusive jurisdiction).
- Historical precedent: Kalshi↔Polymarket saw ~8-pt persistent gaps in Oct-Nov 2024 between US-retail and crypto-degen demographics. Kalshi↔ForecastEx is an unproven niche — divergence may differ. The measurement window will tell us.
- **Trap warning:** the 2024 gov-shutdown disaster was a politics market with a fiscal-cutoff spec mismatch. Worst spec-divergence track record of any category. Pair-safety procedure is mandatory.

### Macro / Fed / CPI / NFP — v1 lane (cleanest)

- **Pair:** Kalshi ↔ ForecastEx
- Cleanest spec category. FOMC official statement is unambiguous. BLS CPI/NFP prints are official, single-source, scheduled.
- Kalshi has the deepest macro book; ForecastEx's core catalog is macro. **Highest overlap of any category.**
- 48-hour window around each release is the divergence window.

### Climate / weather — v1 lane (thin)

- **Pair:** Kalshi ↔ ForecastEx (temperatures, CO2; ForecastEx has some via IBKR)
- Mostly NWS / NOAA single-source resolution. Single-platform monopoly on most weather contracts — limited cross-platform surface.

### Sports — DEFERRED

- **Pair:** Kalshi ↔ DK/FD/MGM/Caesars (when sportsbook bucket unlocks via CPA conversation)
- ForecastEx mostly doesn't list sports. Polymarket sports volume ~1/3 of Kalshi's anyway, and Polymarket is dormant.
- Highest historical dollar-weighted edge — Kalshi sports volume hit $2.19B during Super Bowl LIX week alone. Returns to v1 when `OPERATOR_TAX_MODE` flips.

### Crypto — partially DEFERRED

- **Pair:** Kalshi ↔ ForecastEx for macro-flavored crypto contracts (BTC price-by-EOM-style)
- **Resolution-source trap:** Kalshi BTC markets resolve off CME CF BRTI; Polymarket off Binance 1-min candle. ForecastEx benchmark source TBD — **verify before pairing**. Same nominal market on two venues with different feeds is not the same contract.

### Entertainment — DEFERRED

- Historically Kalshi ↔ Polymarket on Oscars / Emmys. Polymarket dormant kills this lane until Polymarket KYC unblocks.

---

## 2. v1 first-pair shortlist (push through `safety/market-pairing-procedure.md`)

| # | Kalshi market | ForecastEx market | Why | Resolution risk |
|---|---|---|---|---|
| 1 | `KXFEDDECISION-26JUL` (FOMC) | ForecastEx FOMC July 2026 | Cleanest spec, recurring 8x/year | Lowest |
| 2 | `KXCPIYOY-NEXT` (CPI YoY range) | ForecastEx CPI YoY range | Monthly, BLS-resolved | Low — **verify bucket boundaries match exactly** |
| 3 | Kalshi NFP range (next release) | ForecastEx NFP range | Monthly BLS print | Low — same caveat as CPI |
| 4 | `controlh-2026` (House control) | ForecastEx House majority 2026 | Live, persistent demographic divergence likely | Medium — recount/special-election edge cases |
| 5 | `controls-2026` (Senate control) | ForecastEx Senate majority 2026 | Same as #4 | Medium |

**Explicitly NOT v1:**

- Anything sportsbook-paired — deferred until tax mode flip
- Anything Polymarket-paired — operator KYC blocked
- BTC price-by-EOM — defer until ForecastEx settlement source is verified against Kalshi's BRTI
- Weather single-venue — no arb counterpart
- PredictIt — $850/contract position cap kills arb economics

---

## 3. Historical examples kept for calibration

| Date | Pair | What happened | Lesson |
|---|---|---|---|
| 2024 Oct-Nov | Kalshi/Polymarket presidential | Up to 8pt gaps persisting multi-day; half-life fell from hours → <1min by election week | Real demographic-driven arbs exist but bots eat them fast |
| 2024 | Polymarket/Kalshi "gov shutdown 2024" | **TRAP** — different fiscal-year cutoffs in resolution-time field; both legs lost | Resolution-time mismatch is the killer; pair-safety procedure exists for this |
| 2025-2026 | Kalshi/Polymarket FOMC | 3-5pt gaps persistent in 48hr window around rate decisions | Macro is the most recurrent and cleanest surface |
| 2026 | Kalshi/Polymarket BTC year-end | Looks arbable, isn't — BRTI vs Binance settlement-source mismatch | Verify resolution sources match; same name ≠ same contract |

---

## Sources (current-relevance only)

- [The Top Prediction Market APIs in 2026 — Tinnerholm](https://medium.com/@samuel.tinnerholm/the-top-prediction-market-apis-in-2026-ecb02baae641)
- [IBKR ForecastEx / event contracts](https://www.interactivebrokers.com/campus/ibkr-api-page/event-contracts/)
- [Prediction Market Arb Guide (Alphascope)](https://www.alphascope.app/blog/prediction-market-arbitrage-guide)
- [AhaSignals — cross-platform arb strategies](https://ahasignals.com/research/prediction-market-arbitrage-strategies/)
- [Sherwood News — Kalshi vs Polymarket 2024 presidential](https://sherwood.news/markets/kalshi-polymarket-presidential-election-prediction-markets/)
- [Arxiv 2603.03136 — Polymarket anatomy 2024](https://arxiv.org/html/2603.03136v2)
- [CFTC press release 9219-26 — exclusive jurisdiction](https://www.cftc.gov/PressRoom/PressReleases/9219-26)
- [Kalshi market: KXFEDDECISION](https://kalshi.com/markets/kxfeddecision/fed-meeting)

Sportsbook + aggregator sources moved to the deferred docs (`research/sportsbook-execution.md`, `research/odds-aggregators.md`). "Other platforms" landscape (CDNA, Limitless, Opinion, PMXT, etc.) moved to memory (`memory/polymarket-replacement-strategy.md`) so future sessions don't re-research already-decided drops.
