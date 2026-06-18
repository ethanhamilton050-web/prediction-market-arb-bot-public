# Prediction Market Arb Bot

Cross-platform arb on CFTC-regulated prediction markets. Sibling to `../Arbitrage Bot/` (sportsbook arb).

## Venue status (as of 2026-05-28)

| Venue | Status |
|---|---|
| Kalshi | API working; operator demo flow pending |
| ForecastEx (via IBKR) | v1 second venue; gated on operator IBKR account |
| Polymarket | Code present but **dormant** — operator blocked by iOS-only KYC + waitlist #1.4M |
| Sportsbooks | **Deferred** — locked behind `OPERATOR_TAX_MODE=single_only` (needs CPA conversation) |
| Crypto.com CDNA | **Dropped 2026-05-28** — verified app-only, no public API |

## v1 strategy

**Kalshi ↔ ForecastEx single-bucket arbs.** Both CFTC DCMs, both Section-1256 single-bucket tax candidates, free APIs, catalog overlap on politics + macro (Fed/CPI/jobs) + climate. Detection-only first; live execution after Discord pre-approval layer ships.

## Strategies in scope

- **Kalshi ↔ ForecastEx (v1 active)** — politics, FOMC/CPI/NFP, climate.
- **Kalshi ↔ Polymarket** — code warm; activates when operator KYC unblocks.
- **Kalshi ↔ sportsbook** — deferred behind tax-mode lock + paid odds feed (~$99/mo).
- **Intra-Kalshi** — small edges, mostly already arbed; not a v1 focus.

## Non-negotiable: the safety procedure

No pair gets auto-traded without passing [`safety/market-pairing-procedure.md`](safety/market-pairing-procedure.md). This is what prevents the 2024-gov-shutdown-style resolution-rule trap. Approval records live at `safety/approved-pairs/<pair-id>.md`; `event_matcher.gate()` enforces.

## Discord — record-keeper and approval layer

The bot uses 5 Discord channels:
- `#alerts` — detected arbs (no covering approval, manual review)
- `#commands` — operator text commands to the bot (approvals, kill switch, queries)
- `#fills` — successful trades, both legs confirmed, P&L estimate
- `#failures` — errors, bailouts (playbooks B/E), preflight aborts, leg timeouts
- `#summaries` — daily P&L, fill/failure counts, realized vs estimated edge

Pre-approved sessions (e.g. `approve kf 1h edge>=5 stake<=200`) gate live trades — see `memory/discord-approval-design.md`.

## Research index

| File | Purpose |
|---|---|
| [`research/kalshi.md`](research/kalshi.md) | Kalshi overview |
| [`research/kalshi-api-spec.md`](research/kalshi-api-spec.md) | REST/WS spec, RSA-PSS auth, rate limits |
| [`research/kalshi-regulatory-status.md`](research/kalshi-regulatory-status.md) | CFTC + state legal status |
| [`research/arb-mechanics.md`](research/arb-mechanics.md) | Inverse-sum math, opportunity sizing, risks |
| [`research/opportunity-survey.md`](research/opportunity-survey.md) | Per-category landscape + v1 shortlist |
| [`research/tax-treatment.md`](research/tax-treatment.md) | US tax treatment, OBBBA 2026 changes |
| [`research/hedge-bailout.md`](research/hedge-bailout.md) | Execution strategy, failure modes, bailout playbooks |
| [`research/next-steps.md`](research/next-steps.md) | Build order |
| [`research/sportsbook-execution.md`](research/sportsbook-execution.md) | **DEFERRED** — useful when sportsbook bucket unlocks |
| [`research/odds-aggregators.md`](research/odds-aggregators.md) | **DEFERRED** — same |

Strategic decisions (venues, tax mode, Discord design) live in `~/.claude/.../memory/` and auto-load across sessions.

## Why a separate folder from `../Arbitrage Bot/`

Shared: arb math, DB pattern, Discord alerter base, dashboard, env-config pattern. Different: data sources, market-matching logic, multi-platform routing, tax-bucket bucketing. Forcing one codebase was worse than two.
