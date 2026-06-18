import pytest

import range_replication as rr


def _ladder():
    # CPI ladder around 2.0..2.6 with C (above) and P (below) at each strike.
    raw = [
        {"strike": 2.0, "right": "C", "price": 0.80, "size": 300},
        {"strike": 2.0, "right": "P", "price": 0.20, "size": 300},
        {"strike": 2.2, "right": "C", "price": 0.55, "size": 300},
        {"strike": 2.2, "right": "P", "price": 0.45, "size": 300},
        {"strike": 2.4, "right": "C", "price": 0.30, "size": 300},
        {"strike": 2.4, "right": "P", "price": 0.70, "size": 300},
    ]
    return rr.parse_ladder(raw)


def test_bucket_contains():
    b = rr.Bucket(2.2, 2.4)
    assert b.contains(2.2) and b.contains(2.39)
    assert b.contains(2.4)   # upper is inclusive (matches settlement convention)
    assert not b.contains(2.1)


def test_complement_picks_below_lower_and_above_upper():
    legs = rr.replicate_complement(_ladder(), rr.Bucket(2.2, 2.4))
    rights = {(leg.strike, leg.right) for leg in legs}
    assert rights == {(2.2, rr.BELOW), (2.4, rr.ABOVE)}  # P@2.2 + C@2.4 — both buyable


def test_open_ended_buckets_use_one_leg():
    bottom = rr.replicate_complement(_ladder(), rr.Bucket(None, 2.2))  # x<2.2 bucket
    assert [(leg.strike, leg.right) for leg in bottom] == [(2.2, rr.ABOVE)]
    top = rr.replicate_complement(_ladder(), rr.Bucket(2.4, None))     # x>=2.4 bucket
    assert [(leg.strike, leg.right) for leg in top] == [(2.4, rr.BELOW)]


def test_missing_strike_raises_not_partial_hedge():
    with pytest.raises(ValueError):
        rr.replicate_complement(_ladder(), rr.Bucket(2.1, 2.4))  # no strike at 2.1


def test_build_arb_positive_edge():
    # Kalshi bucket-YES 2.2–2.4 at 0.20; complement P@2.2=0.45 + C@2.4=0.30 -> cost 0.95
    arb = rr.build_replicated_arb(
        canonical_event="CPI", kalshi_market_id="KXCPI-22-24",
        kalshi_yes_price=0.20, ladder=_ladder(), bucket=rr.Bucket(2.2, 2.4))
    assert arb is not None
    assert arb.cost == pytest.approx(0.95)
    assert arb.gross_edge == pytest.approx(0.05)
    assert arb.net_edge < arb.gross_edge          # kalshi fee eats some edge
    assert len(arb.forecastex_legs) == 2


def test_build_arb_returns_none_when_no_edge():
    arb = rr.build_replicated_arb(
        canonical_event="CPI", kalshi_market_id="KXCPI-22-24",
        kalshi_yes_price=0.40, ladder=_ladder(), bucket=rr.Bucket(2.2, 2.4))  # cost 1.15
    assert arb is None


def test_meets_floor():
    arb = rr.build_replicated_arb(
        canonical_event="CPI", kalshi_market_id="KXCPI-22-24",
        kalshi_yes_price=0.20, ladder=_ladder(), bucket=rr.Bucket(2.2, 2.4))
    assert rr.meets_floor(arb) is (arb.net_edge >= 0.015)
