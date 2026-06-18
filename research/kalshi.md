# Kalshi

## What it is

CFTC-regulated event-contract exchange, US-legal, HQ NYC. You buy YES or NO contracts on event outcomes at $0.01-$0.99; contracts settle at $1 (correct) or $0 (wrong).

Sample markets: "Will the Fed cut rates by Sep 2026?", "Will Chiefs win Super Bowl LX?", "Will Bitcoin close above $X on Dec 31?".

## Why we use it

- Officially supports trading bots; free API for any verified account.
- Demo environment available.
- Won't limit or ban profitable systematic traders — it's an exchange, not a bookmaker.
- ACH deposits, no crypto rails. Low minimum (under $20).

## Markets in scope for v1

- **Politics** — federal elections, control of House/Senate
- **Macro/econ** — Fed decisions, CPI, jobs report ranges, GDP
- **Climate** — temperatures, hurricanes (thin cross-platform overlap)

Sports + entertainment listed on Kalshi but parked until sportsbook bucket unlocks (sports) or Polymarket revives (entertainment).

## Where the rest of the detail lives

| Topic | File |
|---|---|
| REST/WS spec, auth, rate limits | [kalshi-api-spec.md](kalshi-api-spec.md) |
| Regulatory + state-availability | [kalshi-regulatory-status.md](kalshi-regulatory-status.md) |
| Arb math + fees | [arb-mechanics.md](arb-mechanics.md) |
| Execution order, time-stops, bailout | [hedge-bailout.md](hedge-bailout.md) |

## Sources

- [Kalshi API Docs](https://docs.kalshi.com/welcome)
- [Kalshi Fee Schedule](https://kalshi.com/fee-schedule)
