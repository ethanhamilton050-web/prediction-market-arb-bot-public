# Tax treatment of cross-platform arb (US)

**This is not tax advice.** I am not a CPA. The IRS has not issued formal guidance on event contracts. Consult a tax professional before trading at size. Numbers and statutes here reflect public guidance as of May 2026.

## TL;DR

- **Yes, small arbs can be tax-negative**, but mostly only if you take the standard deduction or live in a no-loss-deduction state. The asymmetry is real: Kalshi gains are likely capital gains; sportsbook losses are gambling losses, deductible only if you itemize, only up to gambling winnings, and (starting 2026 under OBBBA) only up to 90% of those losses.
- **Threshold where it stops mattering: roughly $30K-$40K annual gross trading volume** at typical 2-3% edges, where (a) gambling winnings on the sportsbook side make itemizing worth more than the standard deduction ($15,750 single / $31,500 MFJ in 2025), and (b) you're operating in a state that allows gambling-loss deductions.
- **The asymmetry is structural, not avoidable**: federal law does not let gambling losses offset capital gains. The cleanest mitigation is to stay inside one tax bucket — Kalshi↔Polymarket (both capital-gains-ish) avoids the gambling bucket entirely.

## The four-platform picture

### Kalshi
- Kalshi is a CFTC-registered Designated Contract Market (DCM). The prevailing position among CPAs is that event contracts qualify as **Section 1256 contracts**, giving an automatic **60/40 split** (60% long-term, 40% short-term) regardless of holding period, reported on **Form 6781 → Schedule D**.
- **The IRS has issued no formal guidance specifically on event contracts.** Some practitioners argue §1256(b)(2)(B) excludes them; conservative filers report on Schedule 1 line 8z as ordinary income.
- Kalshi's own help center says they issue 1099-INT (interest on cash), 1099-MISC (rewards $600+), and 1099-B/1099-DA for crypto-rail transactions. Coverage of event-contract P&L on 1099-B is **inconsistent across sources** — assume you reconstruct P&L from exports regardless.
- For an arb bot held seconds-to-hours, every position is short-term in substance — the 60/40 §1256 benefit is the only reason to prefer that treatment.

### Sportsbooks (DraftKings, FanDuel, etc.)
- Winnings are **gambling income**, reported gross on **Schedule 1 line 8b** (Form 1040). You cannot net wins against losses on the front of the return — even same-event hedge legs.
- Losses are deductible **only if you itemize on Schedule A line 16**, **only up to winnings**, and (per **OBBBA, signed July 4, 2025**) **starting tax year 2026, only 90% of documented losses**. So if you win $10,000 and lose $10,000 in sportsbook bets in 2026, $1,000 stays taxable as "phantom income."
- **W-2G triggers (effective 2026)**: sports betting now uses a **$2,000 winnings threshold AND 300x-the-wager** test (e.g., a $2,100 win on a $7 bet triggers; a $2,100 win on a $100 bet does not). Federal withholding (24%) kicks in above $5,000 when the 300x rule is also met. For an arb bot placing $100-$500 stakes, the 300x rule means W-2Gs almost never fire.

### Polymarket
- Polymarket US (via the QCX/QCEX acquisition, CFTC-approved late 2025) is now a registered DCM. US users access via KYC'd broker rails — wallet access remains blocked. **Tax-wise this likely behaves the same as Kalshi (§1256 candidate).**
- **Legacy crypto-wallet path** (still used by some non-US-residing US persons): every USDC disposition is a §61 taxable event reported on **Form 8949**. USDC is dollar-pegged so realized gain/loss is near zero, but each trade still requires basis tracking. Polymarket issues **no 1099** on that path. Form 1040 digital-asset checkbox must be "yes."

### The recordkeeping floor (IRS Pub 529, Topic 419)
"Accurate diary" with date, type, location, amounts won/lost, plus platform exports. For prediction markets: contract specs, settlement notices, full trade history, fee schedules. Without records, the IRS can disallow loss deductions entirely.

## The big question: can sportsbook losses net against Kalshi gains?

**No.** Gambling losses and capital losses are categorically separate buckets under federal law:
- Capital gains/losses: Form 8949 → Schedule D, net within the bucket, $3,000/yr ordinary-income offset cap.
- Gambling losses: Schedule A itemized only, capped at gambling winnings, 90% in 2026+.

This is the structural problem. A Kalshi+sportsbook hedge where Kalshi wins $51 and the sportsbook loses $49: you owe tax on $51 of capital gain. The $49 sportsbook loss is only useful if (a) you itemize, (b) you have ≥$49 of other gambling winnings to offset, and (c) your state allows it.

## State-level — where this gets worst

**States that disallow gambling-loss deductions for amateurs entirely**: Connecticut, Illinois, Indiana, Kansas, Massachusetts, Michigan, North Carolina, Ohio, Rhode Island, West Virginia, Wisconsin. In these states, every losing sportsbook leg is fully taxed at state level with zero offset, even if you itemize federally.

**No state income tax** (best case for this strategy): Texas, Florida, Nevada, Tennessee, Washington, Wyoming, South Dakota, Alaska, New Hampshire.

**Heavy + complex**: California (13.3% top, treats gambling as ordinary), New York (10.9% top + NYC tax, follows federal mostly).

## Effective tax cost on a 2% gross arb at $100 stake

Assume single filer, 24% federal marginal bracket, $100 staked each side, Kalshi wins $51 / sportsbook loses $49 (gross edge $2):

| Scenario | Federal tax owed | Net after tax |
|---|---|---|
| Standard deduction, any state | $51 × 24% = **$12.24** | **−$10.24** (loss) |
| Itemize, has $49+ other gambling wins, friendly state, 2025 | $51 × 24% − $49 × 24% = **$0.48** | **+$1.52** |
| Itemize, same as above, 2026 (90% rule) | gain $12.24 − ($49 × 90% × 24%) = **$1.66** | **+$0.34** |
| Itemize, IL/MA/OH state, 5% state | federal as row above + $51 × 5% = **$3.21** | **−$1.21** |

**The 2% gross edge is the floor** — anything below it is tax-negative under most realistic scenarios for a recreational-scale account. Push for 3%+ gross or restrict to single-bucket pairs.

## Practical implications for the bot

1. **Add a tax-mode flag**: `STRATEGY=single_bucket` (Kalshi↔Polymarket only) vs `STRATEGY=cross_bucket` (Kalshi↔sportsbook). Use single-bucket below the itemization threshold.
2. **Log every trade with realized P&L per platform, per day** — exports are not enough; reconstruction is your job. Generate Form 8949 / Form 6781 / Schedule 1 lines from the bot's own ledger.
3. **Track gross sportsbook winnings separately from net** — that's what goes on line 8b regardless of what you actually pocketed.
4. **Estimated taxes**: if 2026 net profit projects >$1,000, quarterly estimated payments (Form 1040-ES) are required. Q3 2026 due Sept 15.
5. **Professional-trader / professional-gambler status** (Schedule C, mark-to-market under §475(f)) can flip the bucketing but adds self-employment tax — not relevant until full-time scale.

## Sources

- IRS Topic 419, Gambling Income and Losses — https://www.irs.gov/taxtopics/tc419
- IRS Pub 525, Taxable and Nontaxable Income — https://www.irs.gov/publications/p525
- IRS Pub 529, Miscellaneous Deductions — https://www.irs.gov/publications/p529
- IRS Pub 550, Investment Income and Expenses — https://www.irs.gov/publications/p550
- IRS Instructions for Forms W-2G and 5754 (Rev. Jan 2026) — https://www.irs.gov/pub/irs-pdf/iw2g.pdf
- Kalshi Help Center, Tax Info — https://help.kalshi.com/documents-and-taxes/tax-info
- Monaco CPA, Prediction Market Tax 2026 — https://www.monacocpa.cpa/prediction-market-tax
- Monaco CPA, 50-State Gambling Tax Comparison — https://www.monacocpa.cpa/post/state-gambling-tax-comparison-50-states
- Camuso CPA, Kalshi Tax Reporting — https://camusocpa.com/kalshi-tax-reporting/
- Keeper Tax, Polymarket/Kalshi Filing Guide — https://www.keepertax.com/posts/how-to-file-taxes-on-kalshi-and-polymarket
- Market Math, Kalshi 1099 Guide — https://marketmath.io/blog/kalshi-1099-guide
- Tax Notes, Taxation of Gambling After the OBBBA (Aug 2025) — https://www.taxnotes.com/special-reports/gains-and-losses/taxation-gambling-after-obbba/2025/08/14/7sxhn
- Barnes Dennig, OBBBA Gambling Loss Deduction Changes — https://www.barnesdennig.com/obbba-major-changes-to-gambling-loss-deductions/
- Super Lawyers, $2,000 W-2G Rule 2026 — https://www.superlawyers.com/resources/tax/personal-taxes/sports-betting-tax-w2g-rule/
- CFTC filings, QCX/Polymarket US Designation — https://www.cftc.gov/filings/orgrules/rules03262642008.pdf
