# Arb mechanics, opportunities, and risks

## Cross-platform arb math

Same as sportsbook arb. You're buying both sides of the same event on different platforms. If sum of (cheapest YES) + (cheapest NO) across platforms is less than $1.00, you arb regardless of outcome.

Concretely:
- Kalshi: YES on "Chiefs win Super Bowl" at $0.48
- DraftKings: NO equivalent (bet against Chiefs winning) at $0.49 (implied from +104 moneyline)
- Sum = $0.97. Buy both. Locked-in profit = $0.03 per contract pair, before fees.

The existing `arb_scanner.py` already implements this exact inverse-sum logic for sportsbook h2h/spreads/totals. The math transfers.

## What edges look like in practice

Order of magnitude based on what bot operators report (take with salt — these come from blogs selling bots):

- **Kalshi ↔ sportsbook on overlapping events**: 1-5% gross edges show up regularly during volatile periods (game day, news drops). 1-3% net after fees is realistic.
- **Kalshi ↔ Polymarket on identical events**: 5+ point spreads exist ~15-20% of the time on actively-traded markets. Most are gone within 60 seconds — bots eat them.
- **Intra-Kalshi arb** (related markets like "winner of conference" vs "winner of championship"): rare and small, mostly already taken.

## Where the opportunities concentrate

1. **NFL/NBA game-day moneylines** — Kalshi has sports markets now, sportsbooks already do, overlap is direct.
2. **Major economic data releases** (Fed decisions, CPI, jobs report) — Kalshi prices these, sportsbooks sometimes do, Polymarket always does.
3. **Election outcomes** — Kalshi + Polymarket only (sportsbooks can't legally do elections).
4. **Championship futures** — Super Bowl winner, World Series winner, etc — long shelf life, slow-moving prices, less sniper-bot competition.
5. **Niche/long-tail markets** — "Will X bill pass by Y date" type stuff — wider spreads because fewer traders.

## The big risks

### 1. Resolution rule mismatch (the killer)

The single largest catastrophic risk. Owned in full by [`../safety/market-pairing-procedure.md`](../safety/market-pairing-procedure.md) — every pair the bot auto-trades MUST pass that 7-point check. The 2024 gov-shutdown trap is the lesson.

### 2. Execution latency

Arb windows close in seconds. If your fetch is on a 30-second polling loop and execution takes 5 seconds, you've lost most of them. WebSocket subscriptions on both Kalshi and any sportsbook feed that supports it are basically mandatory once you're trading real money.

### 3. Liquidity / partial fills

You see a great price on Kalshi, you go to buy, but only 50 contracts fill before the price moves. Now you have one side of an arb. Sportsbook side may already be gone. Need to size orders based on visible depth, not just best price.

### 4. Fees turn 3% gross into ~1% net

Don't take the gross spread at face value. Build the fee model into the scanner from day 1. Skip anything under ~3% gross unless you're confident in fees on both sides.

### 5. Kalshi sports market regulatory risk

CFTC and various state regulators are actively fighting whether Kalshi can list sports event contracts (as of 2026). If they get forced to delist sports, that entire opportunity disappears overnight. Don't size up huge until that's settled — keep individual positions small enough that a forced unwind doesn't hurt.

### 6. Tax + accounting

Capital-gains (Kalshi/Polymarket) vs gambling-income (sportsbook) buckets don't net under federal law — the structural asymmetry that drives the single-bucket-first build plan. Full treatment, state-level wrinkles, and bot implications in [`tax-treatment.md`](tax-treatment.md).

## Bankroll math reality

- $1,000 starting bankroll, 2% net edge per arb, 3 arbs per week = $60/week gross. Real after-tax: maybe $40.
- Scaling problem: bigger positions get partial fills, edges shrink. The same 2% on $10k is harder than 2% on $1k.
- Bigger story: prediction market arb is a real but small business, not a free money glitch. Plan accordingly.

## Sources

- [Prediction Market Arb Guide (Alphascope)](https://www.alphascope.app/blog/prediction-market-arbitrage-guide)
- [Cross-Platform Arb Strategies (AhaSignals)](https://ahasignals.com/research/prediction-market-arbitrage-strategies/)
- [Prediction Markets vs Sportsbooks vig comparison](https://tech-insider.org/prediction-markets/prediction-markets-vs-sportsbooks/)
- [How Polymarket/Kalshi arb works (Trevor Lasn)](https://www.trevorlasn.com/blog/how-prediction-market-polymarket-kalshi-arbitrage-works)
- [Calculator tools](https://defirate.com/prediction-markets/calculators/)
- [TradingVPS Polymarket vs Kalshi bot guide](https://tradingvps.io/polymarket-vs-kalshi-arbitrage-trading-bot/)
