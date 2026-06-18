# Sportsbook Execution Reality

> **STATUS: DEFERRED until `OPERATOR_TAX_MODE` flips from `single_only` to allow cross-bucket execution.** This file documents the manual sportsbook leg for the eventual Kalshi↔sportsbook arb mode. Not in active use for v1 (Kalshi↔ForecastEx only). Re-read when the CPA conversation unlocks the bucket.

## TL;DR

**Expect 5-15 seconds of bet-placement time** (app load + market tap + bet slip + confirmation + post-submit hold), **$50-$500 typical limit once flagged** (down from $1k-$20k starting limits), and **expect to be limited within 2-8 weeks of consistent winning** on US books. Live arbs close in seconds; pre-game/futures arbs (the only realistic ones for manual entry) hold for minutes to hours but at thinner edges. Sharp accounts on DK/FD/MGM/Fanatics typically get cut to dust-sized limits ($16-$50) once detected; Caesars is the slowest to limit. No major US book offers a public API, so the sportsbook leg is unavoidably mobile-app manual.

---

## Per-Book Notes

### DraftKings
- **Standard caps:** NFL spreads $5k-$20k, moneylines up to $50k for high rollers, NBA player props ~$1k. Hard ceiling: $500k net win per ticket.
- **Sharp behavior:** Algorithmic CLV/edge detection. Once flagged, limits drop to $100 or as low as $50 regardless of bet type. Detection focuses on "approach" (bet timing, market selection) not just P&L.
- **Cash-out:** Available on most pre-game singles and futures; discount typically 5-15% off fair value, wider on illiquid markets.
- **State footprint:** ~27 states + DC as of early 2026 (added MO Dec 2025).

### FanDuel
- **Standard caps:** Highly variable; no published single number. $1M max payout aggregate. Player props and alt lines have low caps even for unflagged users.
- **Sharp behavior:** Flags "small-market large-stake" patterns first (props, alts) — directly relevant to arb hedging. Limited accounts drop to ~$50. FD claims it limits a "small percentage" but matched-betting community reports rapid action.
- **Cash-out:** Yes, including futures. Discount similar to DK.
- **State footprint:** Similar to DK (~25 states + DC).

### BetMGM
- **Standard caps:** House rule max $10M, but practical caps far below. Sharp accounts hit with $12-$100 limits widely reported.
- **Sharp behavior:** Industry-wide reputation as the **fastest** to limit. Trying a $100 wager and being told "max $12" is a documented experience. ~1% of MA patrons limited per compliance disclosure.
- **Cash-out:** Yes, broad coverage.
- **State footprint:** 23 states + DC + PR.

### Caesars
- **Standard caps:** Comparable to DK/FD, but **slowest of the majors to limit** — explicitly recommended by matched-betting communities.
- **Sharp behavior:** Tolerates winning longer; downside is slow line posting and early market pulls, hurting late-window arb capture.
- **Cash-out:** Yes, often more generous discounts than peers.
- **State footprint:** ~22 states.

### Fanatics
- **Standard caps:** Recreational-tier: $500-$2k NFL spreads, $50-$200 props.
- **Sharp behavior:** Aggressive limiting. Documented case: bettor cut to **$16.50 max** after winning $50k. Compliance VP openly states ~50% of limited customers were net-losing — they limit on betting *style*, not results, which means arb/hedge patterns get flagged early even before profit accrues.
- **Cash-out:** Available on most singles.
- **State footprint:** ~22 states.

---

## Limits and Bans — What Triggers Detection

Detection signals (in roughly order of severity):
1. **Beating closing line value (CLV)** — single biggest trigger. Books track post-bet line movement on every ticket.
2. **Small-market large-stake bets** — player props, alts, obscure leagues. Most arb/hedge legs land here.
3. **Bet timing patterns** — wagers seconds after line posts, or seconds before market suspension.
4. **Correlated activity across operators** — books share data via third parties (GeoComply, ID-verification vendors, shared fraud lists); cross-book correlated bets are detectable.
5. **Promo/bonus abuse patterns** — fast bonus clearance + immediate withdrawal.
6. **Kalshi-side bleed:** No direct evidence that US books currently monitor Kalshi accounts, but a pattern of NFL/futures bets that perfectly inverse a public CFTC-regulated market position is a future detection vector. Treat it as a real risk for futures (Super Bowl winner, championship futures) where Kalshi liquidity is visible.

**Timeline expectation:** Historically 12-18 months of grace; current 2025-26 reports say weeks. Aggressive arbing on small markets can trigger limits in days. First flag is usually a max-bet downgrade; outright bans are less common than dust limits ($5-$50).

---

## Arb Window and Latency

- **Live arbs:** Seconds. Effectively unreachable manually — bots dominate. Live betting also has built-in "spool" delays of 3-8 seconds where the book can void on material event.
- **Pre-game arbs:** Minutes to hours, edges 0.5-2%. Realistic for manual entry.
- **Futures (Super Bowl winner, etc.):** Hours to days at thin edges. The primary realistic Kalshi-vs-sportsbook arb surface.
- **Bet acceptance latency:** Submit to "accepted" is typically 1-5s on the major apps; can stretch to 20s on live; "price changed" rejections are common during volatile moments. Plan for a re-quote ~10-20% of the time on close-to-market lines.

---

## Cash-Out

All five majors offer cash-out on most pre-game singles, parlays, and futures. **Discount is typically 5-15% off current fair value**, wider (15-30%) on illiquid futures markets — meaning cash-out is rarely a good exit if you can let the bet ride. Useful for emergency unwinds when Kalshi side moves against you and you need to bail.

---

## Arb-Friendlier Books (Offshore)

- **Pinnacle:** **Not available to US bettors.** Exited US 2007 post-UIGEA. VPN access violates ToS and local law. Their published lines remain the reference for fair pricing.
- **BetOnline / Bookmaker / BetUS:** Panama/Curacao-licensed, accept US deposits via crypto, ACH workarounds. **Legally grey** — federal Wire Act/UIGEA enforcement targets operators, not bettors, but state laws vary (e.g., WA criminalizes the bettor). Higher limits, won't limit sharps as fast, but counterparty risk (slow payouts, account freezes, regulatory shutdown) is real.
- **Bovada:** Similar profile; popular but US-state-restricted (no NY, NJ, NV, MD, DE).

For an above-board operation, offshore books are not a viable hedge leg. They're useful only as a price-reference signal.

---

## Geolocation

- All five majors enforce per-state geofencing via GeoComply. The user must be physically present in a licensed state at bet placement. Account is single-login national but wagering is state-gated.
- Practical impact: a bot user in TX, CA, or FL has **zero** legal sportsbook access for the hedge leg. Users in NY, NJ, PA, MI, IL, CO, VA, AZ, MA, OH have all five. Smaller states may have 2-3 of the five.
- This is the most under-appreciated constraint: **the arb is only addressable where both Kalshi (nationwide) and a sportsbook (state-gated) coexist.**

---

## Sources

- [Bleacher Nation - DK/FD Max Bet Sizes (Oct 2025)](https://www.bleachernation.com/betting/2025/10/17/maximum-bet-size/)
- [ESPN - Sportsbooks Defend Sharp Limiting](https://www.espn.com/sports-betting/story/_/id/41231266/espn-sports-betting-news-sportsbooks-defend-practice-limiting-sharp-customers)
- [DraftKings Player Limits Overview](https://help.draftkings.com/hc/en-us/articles/4406237505939-DraftKings-Player-Limits-Overview-US)
- [CaanBerry - DraftKings Restrictions](https://caanberry.com/draftkings-restrictions/)
- [DarkHorse Odds - Avoid Small Markets](https://about.darkhorseodds.com/guides/avoid-small-markets)
- [DarkHorse Odds - Don't Get Limited](https://about.darkhorseodds.com/guides/dont-get-limited)
- [DarkHorse Odds - BetMGM Review](https://about.darkhorseodds.com/articles/sportsbooks/mgm)
- [DarkHorse Odds - Caesars Review](https://about.darkhorseodds.com/articles/sportsbooks/caesars)
- [Gambling911 - Fanatics $16.50 Limit](https://www.gambling911.com/fanatics-limits-sports-bettor-to-15.60-bets.html)
- [Birches Health - MA Sportsbook Limiting Process](https://bircheshealth.com/resources/limiting-bettors)
- [Washington Post - Sportsbooks Use Limits on Sharps](https://www.washingtonpost.com/sports/2022/11/17/betting-limits-draft-kings-betmgm-caesars-circa/)
- [Pinnacle US Legal Status 2025](https://www.pinnacleoddsdropper.com/blog/is-pinnacle-sportsbook-legal-in-the-us-2025-guide-restrictions)
- [Kambi - Low-Latency Sportsbook](https://www.kambi.com/news-insights/low-latency-sportsbook-competitive-edge/)
- [Georgetown Law Tech Review - Real-Time Sports Betting Asymmetry](https://georgetownlawtechreview.org/already-scored-information-asymmetry-in-real-time-sports-betting/GLTR-02-2026/)
- [Spadepoker - Live Betting Latency](https://www.spadepoker.tv/en/news/latency-delays-traps-the-hidden-challenges-of-live-betting/)
- [Underdog Chance - When Sportsbooks Limit](https://www.underdogchance.com/when-will-sportsbooks-limit-you/)
- [Bleacher Nation - Cash Out Futures](https://www.bleachernation.com/betting/2025/04/14/can-i-cash-out-futures/)
- [Yogonet - DraftKings State Map](https://www.yogonet.com/international/news/2025/09/28/115551-where-is-draftkings-legal-updated-state-map-and-regulations-explained)
- [SharpFootballAnalysis - BetMGM Legal States](https://www.sharpfootballanalysis.com/sportsbook/guides/betmgm-legal-states/)
- [BettorEdge - Arb Live Betting Prediction Markets](https://www.bettoredge.com/post/arbitrage-live-betting-prediction-market-prices)
- [Lineups - ArbBets Review](https://www.lineups.com/prediction-markets/tools/arbbets/)
