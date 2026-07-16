import pytest

import range_replication as rr


def _ladder():
    # CPI ladder around 2.0..2.6 with C (above) and P (below) at each strike.
    specs = [
        (2.0, "C", 0.80), (2.0, "P", 0.20),
        (2.2, "C", 0.55), (2.2, "P", 0.45),
        (2.4, "C", 0.30), (2.4, "P", 0.70),
    ]
    return [rr.LadderLeg(strike=s, right=r, price=p, size=300) for s, r, p in specs]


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


def test_build_arb_sizes_from_stake_and_depth():
    # Regression: contracts must be sized from stake/depth, not pinned to 1.
    # cost = 0.20 + 0.45 + 0.30 = 0.95; stake 100 -> ~105 sets; depth 300 -> max 150 -> want ~105.
    arb = rr.build_replicated_arb(
        canonical_event="CPI", kalshi_market_id="KXCPI-22-24",
        kalshi_yes_price=0.20, kalshi_size=300, ladder=_ladder(),
        bucket=rr.Bucket(2.2, 2.4), total_stake=100.0)
    assert arb.contracts > 1.0
    assert arb.contracts == pytest.approx(100.0 / 0.95)
    assert arb.max_contracts == pytest.approx(150.0)  # 0.5 * thinnest depth
    assert arb.net_edge < arb.gross_edge
