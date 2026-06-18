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


def test_kalshi_reduced_coefficient():
    assert fees.kalshi_fee(100, 0.50, reduced=True) < fees.kalshi_fee(100, 0.50)


def test_polymarket_and_sportsbook_zero():
    assert fees.polymarket_fee(100, 0.5) == 0.0
    assert fees.sportsbook_fee(100, 0.5) == 0.0


def test_fee_for_dispatch():
    assert fees.fee_for("polymarket", 100, 0.5) == 0.0
    assert fees.fee_for("kalshi", 100, 0.5) == 1.75


def test_net_edge_subtracts_fees():
    legs = [
        {"platform": "kalshi", "contracts": 100, "price": 0.47},
        {"platform": "polymarket", "contracts": 100, "price": 0.50},
    ]
    # cost = 0.97, payout = 100 pairs * $1 = 100, stake = 97.
    # kalshi_fee(100, 0.47) = 1.75; net_profit = (100 - 97) - 1.75 = 1.25.
    # Net edge is per $1 of payout (same basis as gross_edge = 0.03), so 1.25 / 100:
    net = fees.net_edge(legs, total_stake=97.0, gross_payout=100.0)
    assert net == pytest.approx(1.25 / 100)
    assert 0 < net < (100 - 97) / 100  # below the 3% gross edge because of the Kalshi fee


def test_net_edge_never_exceeds_gross_on_cheap_arb():
    # Regression: a cheap arb (low stake, full $1 payout) must not report a net edge
    # above its gross edge. With zero-fee legs, net edge == gross edge exactly.
    legs = [
        {"platform": "forecastex", "contracts": 100, "price": 0.02},
        {"platform": "polymarket", "contracts": 100, "price": 0.50},
    ]
    # cost = 0.52, payout = 100, gross edge = 1 - 0.52 = 0.48
    net = fees.net_edge(legs, total_stake=52.0, gross_payout=100.0)
    assert net == pytest.approx(0.48)  # not 0.48/0.52 = 0.923 (the old per-stake bug)
