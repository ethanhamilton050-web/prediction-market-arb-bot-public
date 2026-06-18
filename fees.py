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
0% trading fee on the DCM order book (research/polymarket.md). We model it as
zero but keep the hook so a future maker/taker change is a one-line edit.

Sportsbook
----------
The vig is already baked into the displayed odds — there is no separate fee line.
The inverse-sum margin computed from the decimal price already reflects it, so the
explicit fee here is 0. We surface this so the scanner doesn't double-count.

VERIFY before live (memory/polymarket-us-direct-api.md): cross-check the Kalshi
coefficient and Polymarket 0% against docs.polymarket.com / Kalshi fee schedule.
"""
from __future__ import annotations

import math

KALSHI_FEE_COEFFICIENT = 0.07
KALSHI_FEE_COEFFICIENT_REDUCED = 0.035


def _ceil_cent(dollars: float) -> float:
    """Round UP to the next whole cent (Kalshi rounds fees up)."""
    return math.ceil(round(dollars, 10) * 100) / 100


def kalshi_fee(contracts: float, price: float, *, reduced: bool = False) -> float:
    """Kalshi trading fee in dollars for one side.

    price is the per-contract price in dollars (0..1). contracts is the count.
    """
    if contracts <= 0 or not (0.0 <= price <= 1.0):
        return 0.0
    coeff = KALSHI_FEE_COEFFICIENT_REDUCED if reduced else KALSHI_FEE_COEFFICIENT
    return _ceil_cent(coeff * contracts * price * (1.0 - price))


def polymarket_fee(contracts: float, price: float) -> float:
    """Polymarket US trading fee — currently 0%."""
    return 0.0


def sportsbook_fee(contracts: float, price: float) -> float:
    """No explicit fee — vig is embedded in the price."""
    return 0.0


_FEE_FUNCS = {
    "kalshi": kalshi_fee,
    "polymarket": polymarket_fee,
    "sportsbook": sportsbook_fee,
    "forecastex": polymarket_fee,  # ForecastEx is also effectively 0 explicit fee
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
