import pytest

import fees


def test_kalshi_fee_formula_and_ceil():
    # 0.07 * 100 * 0.5 * 0.5 = 1.75 -> exact cent, no rounding needed
    assert fees.kalshi_fee(100, 0.50) == 1.75
    # maximized at 0.5, vanishes at extremes
    assert fees.kalshi_fee(100, 0.0) == 0.0
    assert fees.kalshi_fee(100, 1.0) == 0.0
    # rounds UP to the next cent
    assert fees.kalshi_fee(1, 0.50) == 0.02  # 0.0175 -> 0.02


def test_polymarket_taker_fee_formula():
    # docs.polymarket.us/fees.md: taker Fee = 0.06 * C * p * (1-p), banker's-rounded to cent.
    assert fees.polymarket_fee(100, 0.50) == 1.50  # 0.06 * 100 * 0.25
    # maximized at 0.5, vanishes at the extremes
    assert fees.polymarket_fee(100, 0.0) == 0.0
    assert fees.polymarket_fee(100, 1.0) == 0.0


def test_sportsbook_and_forecastex_zero():
    assert fees.sportsbook_fee(100, 0.5) == 0.0
    assert fees.forecastex_fee(100, 0.5) == 0.0
    # forecastex must NOT inherit the polymarket taker fee (it used to alias polymarket_fee)
    assert fees.fee_for("forecastex", 100, 0.5) == 0.0


def test_fee_for_dispatch():
    assert fees.fee_for("polymarket", 100, 0.5) == 1.50
    assert fees.fee_for("kalshi", 100, 0.5) == 1.75


def test_net_edge_subtracts_fees():
    # kalshi 0.47 + polymarket 0.50: cost 0.97, gross edge 0.03 on a $100 payout.
    # fees: kalshi 1.75 + polymarket taker 1.50 = 3.25 > the $3 spread -> net goes NEGATIVE.
    legs = [
        {"platform": "kalshi", "contracts": 100, "price": 0.47},
        {"platform": "polymarket", "contracts": 100, "price": 0.50},
    ]
    net = fees.net_edge(legs, total_stake=97.0, gross_payout=100.0)
    # net_profit = (100 - 97) - 1.75 - 1.50 = -0.25, per $1 of payout
    assert net == pytest.approx(-0.25 / 100)
    assert net < 0.03  # realistic fees killed the thin 3% gross arb


def test_net_edge_never_exceeds_gross_on_cheap_arb():
    # Regression: with zero-fee legs, net edge == gross edge exactly (no per-stake inflation).
    legs = [
        {"platform": "forecastex", "contracts": 100, "price": 0.02},
        {"platform": "forecastex", "contracts": 100, "price": 0.50},
    ]
    # cost = 0.52, payout = 100, gross edge = 1 - 0.52 = 0.48
    net = fees.net_edge(legs, total_stake=52.0, gross_payout=100.0)
    assert net == pytest.approx(0.48)  # not 0.48/0.52 = 0.923 (the old per-stake bug)
