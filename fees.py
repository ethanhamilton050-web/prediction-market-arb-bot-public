"""Per-platform fee model.

research/arb-mechanics.md risk #4: "Fees turn 3% gross into ~1% net. Build the fee
model into the scanner from day 1." This module is that model.

Kalshi
------
Kalshi charges a trading fee on each side, NOT a flat percentage. The published
general formula is:

    fee = ceil_to_cent( 0.07 * contracts * price * (1 - price) )

where price is the per-contract price in dollars (a probability in [0,1]). The
fee is maximized at price=0.50 and vanishes at the 0/1 extremes. Some markets use
a 0.035 coefficient; we default to the conservative 0.07 and allow override.

Polymarket US
-------------
NOT 0% (corrected 2026-07-08 against docs.polymarket.us/fees.md). Price-dependent and
Kalshi-shaped:

    fee = theta * contracts * price * (1 - price)      (banker's-rounded to the cent)

Taker theta = 0.06 (max 1.5% at price 0.50); makers instead earn a rebate (theta = -0.0125),
plus tiered taker volume rebates. We model the conservative TAKER side because an arb leg must
often cross the book to lock the hedge — assuming the maker rebate would overstate net edge.

Sportsbook
----------
The vig is already baked into the displayed odds — there is no separate fee line.
The inverse-sum margin computed from the decimal price already reflects it, so the
explicit fee here is 0. We surface this so the scanner doesn't double-count.

Coefficients verified 2026-07-08: Kalshi 0.07 (help.kalshi.com), Polymarket US taker 0.06
(docs.polymarket.us/fees.md). Re-verify against each venue's live schedule before execution.
"""
from __future__ import annotations

import math

KALSHI_FEE_COEFFICIENT = 0.07
POLYMARKET_TAKER_THETA = 0.06   # docs.polymarket.us/fees.md (maker rebate theta = -0.0125)


def _ceil_cent(dollars: float) -> float:
    """Round UP to the next whole cent (Kalshi rounds fees up)."""
    return math.ceil(round(dollars, 10) * 100) / 100


def kalshi_fee(contracts: float, price: float) -> float:
    """Kalshi trading fee in dollars for one side.

    price is the per-contract price in dollars (0..1). contracts is the count.
    """
    if contracts <= 0 or not (0.0 <= price <= 1.0):
        return 0.0
    return _ceil_cent(KALSHI_FEE_COEFFICIENT * contracts * price * (1.0 - price))


def polymarket_fee(contracts: float, price: float) -> float:
    """Polymarket US TAKER trading fee in dollars for one side.

    Kalshi-shaped, price-dependent: theta * contracts * price * (1 - price), banker's-rounded
    to the cent. Taker theta = 0.06 (max 1.5% at price 0.50); makers earn a rebate instead. We
    model the conservative taker side (see module docstring). price is 0..1, contracts is a count.
    """
    if contracts <= 0 or not (0.0 <= price <= 1.0):
        return 0.0
    # round(_, 2) is banker's rounding (round-half-to-even), matching the published schedule.
    return round(POLYMARKET_TAKER_THETA * contracts * price * (1.0 - price), 2)


def sportsbook_fee(contracts: float, price: float) -> float:
    """No explicit fee — vig is embedded in the price."""
    return 0.0


def forecastex_fee(contracts: float, price: float) -> float:
    """ForecastEx charges no explicit per-trade fee (0).

    Its own function, NOT an alias of polymarket_fee: aliasing silently broke the moment
    polymarket_fee stopped being zero (it now charges a taker fee).
    """
    return 0.0


_FEE_FUNCS = {
    "kalshi": kalshi_fee,
    "polymarket": polymarket_fee,
    "sportsbook": sportsbook_fee,
    "forecastex": forecastex_fee,
}


def fee_for(platform: str, contracts: float, price: float) -> float:
    func = _FEE_FUNCS.get(platform)
    if func is None:
        raise ValueError(f"unknown platform {platform!r}")
    return func(contracts, price)


def net_edge(legs: list[dict], total_stake: float, gross_payout: float) -> float:
    """Net edge after subtracting per-leg fees.

    legs: list of {platform, contracts, price}. gross_payout is the guaranteed
    return on `total_stake` before fees (payout = stake / inverse_sum).

    Returns net edge as a fraction of the guaranteed PAYOUT — the same basis as
    arb_scanner's gross_edge (1 - cost_per_pair). Because both use payout as the
    denominator, fees can only shrink the edge: net_edge <= gross_edge always.
    (Measuring net per stake instead inflated cheap arbs above their gross edge.)
    Can go negative if fees exceed the spread.
    """
    if total_stake <= 0 or gross_payout <= 0:
        return 0.0
    total_fees = sum(fee_for(leg["platform"], leg["contracts"], leg["price"]) for leg in legs)
    net_profit = (gross_payout - total_stake) - total_fees
    return net_profit / gross_payout
