"""Duration-aware edge floor + near-term-first ranking.

Covers the three moving parts of the "prioritize shorter durations" feature:
  * config tier helpers (duration_floor / min_edge_for / tier_index_for),
  * arb_scanner computing days_to_expiry and applying the sliding floor,
  * scan_snapshots ranking near-term arbs above far-out ones.
"""
from datetime import UTC, datetime, timedelta

import arb_scanner
import config


def _iso_in_days(days: float) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _snap(platform, mid, side, price, size, canon="evt", expires_at=None):
    return {"platform": platform, "market_id": mid, "side": side, "best_price": price,
            "best_size": size, "canonical_event": canon, "expires_at": expires_at}


# ---- config tier helpers (defaults: 3:1%, 7:2%, 14:3%, 30:4%, inf:6%) ----

def test_duration_floor_tier_boundaries():
    assert config.duration_floor(2) == 0.01      # <=3 days
    assert config.duration_floor(3) == 0.01
    assert config.duration_floor(5) == 0.02      # <=7
    assert config.duration_floor(10) == 0.03     # <=14
    assert config.duration_floor(25) == 0.04     # <=30
    assert config.duration_floor(90) == 0.06     # far out
    # Unknown expiry falls back to the flat single-bucket floor (unchanged behavior).
    assert config.duration_floor(None) == config.MIN_EDGE_SINGLE_BUCKET


def test_tier_index_orders_near_term_first():
    # Nearer-term -> smaller index -> sorts higher. Dateless sorts last.
    assert config.tier_index_for(2) < config.tier_index_for(20)
    assert config.tier_index_for(20) < config.tier_index_for(120)
    assert config.tier_index_for(None) >= config.tier_index_for(120)


def test_min_edge_for_takes_stricter_of_duration_and_bucket():
    # A cross-bucket leg keeps its higher floor even when near-term.
    assert config.min_edge_for("cross_bucket", 2) >= config.MIN_EDGE_CROSS_BUCKET
    # Single-bucket near-term uses the (lower) duration floor.
    assert config.min_edge_for("single_bucket", 2) == 0.01


def test_parse_duration_tiers_always_has_catchall():
    tiers = config._parse_duration_tiers("7:0.02,30:0.05")
    assert tiers[-1][0] == float("inf")  # catch-all appended so nothing falls through


def test_price_interval_scales_with_proximity(monkeypatch):
    # Dynamic pricing cadence: nearer expiry -> shorter interval. Defaults
    # 0.02:3, 0.25:10, 1:30, inf:120 (seconds).
    monkeypatch.setattr(config, "COMPLETE_SET_PRICE_TIERS",
                        config._parse_duration_tiers("0.02:3,0.25:10,1:30,inf:120", tail=120.0))
    assert config.price_interval_for(0.01) == 3      # ~15 min out -> fastest
    assert config.price_interval_for(0.2) == 10      # ~5 h
    assert config.price_interval_for(0.9) == 30      # <1 day
    assert config.price_interval_for(2.5) == 120     # far/bulk
    assert config.price_interval_for(None) == 120    # dateless -> slowest tier
    # nearer is never slower than farther
    assert config.price_interval_for(0.01) <= config.price_interval_for(2.5)


# ---- scanner: sliding floor on the detected arb ----

def test_far_out_small_edge_is_sub_floor():
    # A real ~1.75% net edge (0.475 + 0.49 after fees) that clears the old flat floor
    # now FAILS because it's 90 days out and the tail tier demands 6%.
    snaps = [
        _snap("kalshi", "K1", "yes", 0.475, 800, expires_at=_iso_in_days(90)),
        _snap("forecastex", "F1", "no", 0.49, 800, expires_at=_iso_in_days(90)),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100)
    assert arb is not None
    assert arb.days_to_expiry > 80
    assert arb.net_edge > 0.015          # genuinely profitable...
    assert not arb.meets_floor           # ...but sub-floor at 90 days (needs 6%)


def test_near_term_small_edge_passes():
    # The SAME ~1.75% net edge, 2 days out, DOES clear the 1% near-term floor.
    snaps = [
        _snap("kalshi", "K1", "yes", 0.475, 800, expires_at=_iso_in_days(2)),
        _snap("forecastex", "F1", "no", 0.49, 800, expires_at=_iso_in_days(2)),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100)
    assert arb is not None
    assert arb.days_to_expiry < 3
    assert arb.meets_floor


def test_dateless_arb_uses_flat_floor():
    # No expiry on either leg -> behave exactly as before (flat single-bucket floor).
    snaps = [
        _snap("kalshi", "K1", "yes", 0.47, 800),
        _snap("forecastex", "F1", "no", 0.50, 800),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100)
    assert arb is not None
    assert arb.days_to_expiry is None
    assert arb.meets_floor == (arb.net_edge >= config.MIN_EDGE_SINGLE_BUCKET)


# ---- scanner: ranking ----

def test_scan_ranks_near_term_first():
    # A far-out BIG edge must still sort below a near-term smaller edge.
    rows = [
        _snap("kalshi", "Kf", "yes", 0.46, 800, canon="far", expires_at=_iso_in_days(120)),
        _snap("forecastex", "Ff", "no", 0.49, 800, canon="far", expires_at=_iso_in_days(120)),
        _snap("kalshi", "Kn", "yes", 0.475, 800, canon="near", expires_at=_iso_in_days(2)),
        _snap("forecastex", "Fn", "no", 0.49, 800, canon="near", expires_at=_iso_in_days(2)),
    ]
    arbs = arb_scanner.scan_snapshots(rows)
    assert [a.canonical_event for a in arbs] == ["near", "far"]
    # ...even though the far arb has the bigger raw edge.
    assert arbs[1].net_edge > arbs[0].net_edge
