import pytest

import arb_scanner


def _snap(platform, mid, side, price, size, canon="evt"):
    return {"platform": platform, "market_id": mid, "side": side,
            "best_price": price, "best_size": size, "canonical_event": canon}


def test_detects_single_bucket_arb():
    snaps = [
        _snap("kalshi", "K1", "yes", 0.47, 800),
        _snap("kalshi", "K1", "no", 0.55, 800),
        _snap("polymarket", "P1", "yes", 0.52, 1200),
        _snap("polymarket", "P1", "no", 0.50, 1200),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100)
    assert arb is not None
    # cheapest yes 0.47 (kalshi) + cheapest no 0.50 (polymarket) = 0.97
    assert abs(arb.cost_per_pair - 0.97) < 1e-9
    assert abs(arb.gross_edge - 0.03) < 1e-9
    assert arb.tax_bucket == "single_bucket"
    assert {leg.platform for leg in arb.legs} == {"kalshi", "polymarket"}


def test_same_venue_pair_is_not_an_arb():
    # ForecastEx YES @0.02 + ForecastEx NO @0.03 on a multi-outcome market looked
    # like a 95% arb. Both legs on one venue isn't a hedge -> no arb.
    snaps = [
        _snap("forecastex", "FFDEC", "yes", 0.02, 2000),
        _snap("forecastex", "FFDEC", "no", 0.03, 2000),
    ]
    assert arb_scanner.find_binary_arb(snaps, total_stake=100) is None


def test_picks_best_cross_venue_pair_over_cheaper_same_venue():
    # Globally cheapest YES (forecastex 0.02) + cheapest NO (forecastex 0.03) are the
    # same venue; the detector must instead pick the cheapest CROSS-venue combination.
    snaps = [
        _snap("forecastex", "F1", "yes", 0.02, 2000),
        _snap("forecastex", "F1", "no", 0.03, 2000),
        _snap("kalshi", "K1", "yes", 0.47, 800),
        _snap("kalshi", "K1", "no", 0.55, 800),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100)
    assert arb is not None
    plats = {leg.platform for leg in arb.legs}
    assert plats == {"forecastex", "kalshi"}  # cross-venue, not forecastex+forecastex
    # cheapest cross-venue cost = kalshi yes 0.47 + forecastex no 0.03 = 0.50
    # (NOT the same-venue forecastex 0.02 + 0.03 = 0.05)
    assert abs(arb.cost_per_pair - 0.50) < 1e-9


def test_net_edge_never_exceeds_gross_edge():
    # Regression for the FOMC-style card: a cheap arb (forecastex yes 0.02 +
    # polymarket no 0.50) once reported net edge 92% > gross edge 48% because net
    # used a stake denominator and gross used payout. Net must never exceed gross.
    snaps = [
        _snap("forecastex", "F1", "yes", 0.02, 500),
        _snap("polymarket", "P1", "no", 0.50, 500),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100)
    assert arb is not None
    assert arb.gross_edge == pytest.approx(0.48)
    assert arb.net_edge <= arb.gross_edge  # the regression: net (per-payout) never exceeds gross
    assert arb.net_edge < arb.gross_edge  # polymarket now charges a taker fee, shrinking net below gross


def test_no_arb_when_sum_exceeds_one():
    snaps = [
        _snap("kalshi", "K1", "yes", 0.73, 500),
        _snap("polymarket", "P1", "no", 0.28, 900),
    ]
    assert arb_scanner.find_binary_arb(snaps) is None


def test_cross_bucket_classification():
    snaps = [
        _snap("kalshi", "K1", "yes", 0.45, 500),
        _snap("sportsbook", "DK1", "no", 0.50, 500),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100)
    assert arb is not None
    assert arb.tax_bucket == "cross_bucket"


def test_sizing_capped_to_half_thinner_depth():
    snaps = [
        _snap("kalshi", "K1", "yes", 0.40, 100),   # thinner side
        _snap("polymarket", "P1", "no", 0.50, 5000),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100000)
    assert arb.max_contracts == 50  # 0.5 * min(100, 5000)


def test_drops_stale_wide_two_sided_kalshi_quote():
    # A Kalshi rung quoting yes 0.76 + no 0.50 (sum 1.26) is a stale/illiquid book — its
    # synthesized ask isn't a real tradeable price and won't match the live market. It must
    # be dropped before pairing, so no arb is built off it even though a cheap FX NO exists.
    snaps = [
        _snap("kalshi", "KXU3-26SEP-T3.6", "yes", 0.76, 500),
        _snap("kalshi", "KXU3-26SEP-T3.6", "no", 0.50, 500),
        _snap("forecastex", "UNR@3.6@0926", "yes", 0.83, 500),
        _snap("forecastex", "UNR@3.6@0926", "no", 0.20, 500),  # FX sums 1.03 -> stays
    ]
    assert arb_scanner.find_binary_arb(snaps, total_stake=100) is None


def test_keeps_tight_two_sided_quote():
    # A normal market (yes 0.55 + no 0.47 = 1.02) is well within the spread band -> kept,
    # and pairs against the cross-venue NO as usual.
    snaps = [
        _snap("kalshi", "KXU3-26SEP-T4.0", "yes", 0.55, 500),
        _snap("kalshi", "KXU3-26SEP-T4.0", "no", 0.47, 500),
        _snap("forecastex", "UNR@4.0@0926", "no", 0.40, 500),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100)
    assert arb is not None
    assert {leg.platform for leg in arb.legs} == {"kalshi", "forecastex"}
    assert arb.cost_per_pair == pytest.approx(0.95)  # kalshi yes 0.55 + fx no 0.40


def test_wide_quote_filter_disabled_by_zero_cap(monkeypatch):
    import config
    monkeypatch.setattr(config, "ARB_MAX_SAME_MARKET_ASK_SUM", 0.0)  # disabled
    snaps = [
        _snap("kalshi", "K1", "yes", 0.76, 500),
        _snap("kalshi", "K1", "no", 0.50, 500),
        _snap("polymarket", "P1", "no", 0.20, 500),
    ]
    # With the filter off, the wide Kalshi market is kept and an arb is found.
    assert arb_scanner.find_binary_arb(snaps, total_stake=100) is not None


def _range_snap(platform, mid, side, price, canon="R"):
    return {"platform": platform, "market_id": mid, "side": side, "best_price": price,
            "best_size": 500, "canonical_event": canon, "pair_kind": "range_replication"}


def test_range_replication_group_builds_replicated_arb():
    # Kalshi bucket-YES [2.0,3.0) @0.40 + ForecastEx P@2.0 @0.30 + C@3.0 @0.25 -> cost 0.95,
    # 5% gross. Routed to the 3-leg range builder, NOT the binary pairer.
    snaps = [
        _range_snap("kalshi", "KXCPIYOY-26JUL-B2", "yes", 0.40),
        _range_snap("forecastex", "CPIY@2.0", "no", 0.30),    # P@lower (below)
        _range_snap("forecastex", "CPIY@3.0", "yes", 0.25),   # C@upper (above)
    ]
    arbs = arb_scanner.scan_snapshots(snaps)
    assert len(arbs) == 1
    a = arbs[0]
    assert a.arb_kind == "replicated_range"
    assert a.cost_per_pair == pytest.approx(0.95)
    assert a.gross_edge == pytest.approx(0.05)
    assert a.net_edge <= a.gross_edge          # Kalshi per-leg fee shrinks it
    assert len(a.legs) == 3


def test_range_replication_skipped_when_complement_incomplete():
    # ForecastEx is missing the C@upper (above) leg -> only 2 legs ingested. Building from
    # that would silently treat the range as open-ended; the scanner must refuse it.
    snaps = [
        _range_snap("kalshi", "KXCPIYOY-26JUL-B2", "yes", 0.40),
        _range_snap("forecastex", "CPIY@2.0", "no", 0.30),
    ]
    assert arb_scanner.scan_snapshots(snaps) == []


def test_scan_groups_by_event_and_sorts():
    rows = [
        _snap("kalshi", "K1", "yes", 0.47, 800, canon="A"),
        _snap("polymarket", "P1", "no", 0.50, 800, canon="A"),
        _snap("kalshi", "K2", "yes", 0.30, 800, canon="B"),
        _snap("polymarket", "P2", "no", 0.50, 800, canon="B"),
    ]
    arbs = arb_scanner.scan_snapshots(rows, total_stake=100)
    assert len(arbs) == 2
    # B has bigger edge (0.30+0.50=0.80) -> sorted first
    assert arbs[0].canonical_event == "B"
