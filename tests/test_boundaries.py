"""Tests for the resolution-boundary gate (boundaries.py).

These encode the verified contract conventions (2026-06 research): Kalshi "Above X"
and ForecastEx "exceed X" both resolve YES on STRICT > X, so the boundary value X
lands on NO for both venues. The load-bearing consequences:
  - ABOVE same-strike (Kalshi-YES + ForecastEx-NO) is an EXACT hedge (no hole).
  - BELOW same-strike has a both-lose hole at the strike unless the legs use the
    inclusive (put) side.
  - A one-tick strike mismatch opens a both-lose hole.
  - Kalshi Fed (target-range UPPER BOUND) vs ForecastEx FF (MIDPOINT) is not a hedge
    even at the same strike number.
"""
from types import SimpleNamespace

import boundaries
from boundaries import GAP, INCOMPATIBLE, NA, OK, UNPROVABLE
from forecastex_api import fx_market_id


# --------------------------------------------------------------------------- #
# covers_real_line — the pure partition primitive
# --------------------------------------------------------------------------- #
def test_covers_complementary_halflines():
    # x <= 4.0  and  x > 4.0  -> exact partition, no gap.
    lo = boundaries._lower(4.0, inclusive=True)
    hi = boundaries._upper(4.0, inclusive=False)
    ok, _ = boundaries.covers_real_line([lo, hi])
    assert ok


def test_covers_detects_single_point_hole():
    # x < 4.0  and  x > 4.0  -> the value 4.0 is covered by neither (both-lose).
    lo = boundaries._lower(4.0, inclusive=False)
    hi = boundaries._upper(4.0, inclusive=False)
    ok, why = boundaries.covers_real_line([lo, hi])
    assert not ok
    assert "4.0" in why


def test_covers_allows_overlap():
    # x <= 4.0  and  x >= 4.0  -> overlap at 4.0 (double-pay), still fully covered.
    lo = boundaries._lower(4.0, inclusive=True)
    hi = boundaries._upper(4.0, inclusive=True)
    ok, _ = boundaries.covers_real_line([lo, hi])
    assert ok


def test_covers_rejects_same_direction_legs():
    # Two "above" legs leave the whole bottom of the line uncovered.
    ok, why = boundaries.covers_real_line([boundaries._upper(4.0, False), boundaries._upper(4.1, False)])
    assert not ok
    assert "below" in why


def test_covers_detects_interval_gap():
    # x <= 4.0  and  x > 4.1  -> (4.0, 4.1] uncovered.
    ok, _ = boundaries.covers_real_line([boundaries._lower(4.0, True), boundaries._upper(4.1, False)])
    assert not ok


def test_covers_three_leg_range_tiles():
    # P@lower (x<=lower) + bucket [lower,upper] + C@upper (x>upper) -> whole line.
    legs = [
        boundaries._lower(2.2, inclusive=True),     # P@2.2
        (2.2, True, 2.4, True),                     # Kalshi between [2.2, 2.4] inclusive
        boundaries._upper(2.4, inclusive=False),    # C@2.4
    ]
    ok, _ = boundaries.covers_real_line(legs)
    assert ok


# --------------------------------------------------------------------------- #
# check_arb — end-to-end on detected-arb shapes
# --------------------------------------------------------------------------- #
def _leg(platform, market_id, side):
    return SimpleNamespace(platform=platform, market_id=market_id, side=side)


def _pair(kalshi_mid, kalshi_side, fx_mid, fx_side, kind="binary_pair"):
    return SimpleNamespace(
        arb_kind=kind,
        legs=[_leg("kalshi", kalshi_mid, kalshi_side), _leg("forecastex", fx_mid, fx_side)],
    )


def test_u3_above_same_strike_is_clean_hedge():
    # The operator's actual trade: Kalshi "Above 4.0%" YES + ForecastEx "exceed 4.0%" NO.
    # Both strict-> on the SAME number -> exact complement, NOT a false arb.
    fx = fx_market_id("UNR", 4.0, "0926")
    v = boundaries.check_arb(_pair("KXU3-26SEP-T4.0", "yes", fx, "no"))
    assert v.status == OK and v.confirmable


def test_u3_above_same_strike_other_orientation_also_clean():
    # ForecastEx call (YES, x>4.0) + Kalshi NO (x<=4.0) is the same partition, flipped.
    fx = fx_market_id("UNR", 4.0, "0926")
    v = boundaries.check_arb(_pair("KXU3-26SEP-T4.0", "no", fx, "yes"))
    assert v.status == OK


def test_u3_strike_mismatch_opens_hole():
    # Kalshi "Above 4.1%" YES (x>4.1) + ForecastEx "exceed 4.0%" NO (x<=4.0): at a print
    # of exactly 4.1, both legs lose. A one-tick mismatch the math gate can't see.
    fx = fx_market_id("UNR", 4.0, "0926")
    v = boundaries.check_arb(_pair("KXU3-26SEP-T4.1", "yes", fx, "no"))
    assert v.status == GAP and v.fatal


def test_below_same_strike_bad_combo_is_gap():
    # 'Below C' Kalshi YES (x<C, flip pair) + ForecastEx NO that resolves to the CALL
    # (x>C) leaves a both-lose hole at exactly C.
    fx = fx_market_id("UNR", 4.0, "0926", flip=True)
    v = boundaries.check_arb(_pair("KXU3-26SEP-T4.0", "yes", fx, "no"))
    assert v.status == GAP and v.fatal


def test_below_same_strike_good_combo_is_ok():
    # The correct below-hedge: Kalshi NO (x>=C) + ForecastEx YES that resolves to the PUT
    # (x<=C) -> covered (overlap at C), no hole.
    fx = fx_market_id("UNR", 4.0, "0926", flip=True)
    v = boundaries.check_arb(_pair("KXU3-26SEP-T4.0", "no", fx, "yes"))
    assert v.status == OK


def test_negative_cpi_strike_parses_and_hedges():
    # A deflationary CPI YoY bucket lists a negative threshold ('...-T-0.5'); the strike
    # parser must not be fooled by the '-' and drop it to NA.
    fx = fx_market_id("CPIY", -0.5, "0726")
    v = boundaries.check_arb(_pair("KXCPIYOY-26JUL-T-0.5", "yes", fx, "no"))
    assert v.status == OK


def test_fed_upper_bound_vs_midpoint_is_incompatible():
    # Kalshi KXFED reads the target-range UPPER BOUND; ForecastEx FF reads the MIDPOINT.
    # Same strike number is a different real threshold -> not hedgeable.
    fx = fx_market_id("FF", 4.25, "0726")
    v = boundaries.check_arb(_pair("KXFED-26JUL-T4.25", "yes", fx, "no"))
    assert v.status == INCOMPATIBLE and v.fatal


def test_unverified_convention_is_unprovable():
    # GDP has no verified boundary convention here -> can't prove a hedge -> not confirmable.
    fx = fx_market_id("GDP", 2.0, "0726")
    v = boundaries.check_arb(_pair("KXGDP-26JUL-T2.0", "yes", fx, "no"))
    assert v.status == UNPROVABLE and not v.confirmable and not v.fatal


def test_binary_event_without_strike_is_not_applicable():
    # House-control YES/NO has no numeric threshold -> boundary logic doesn't apply.
    v = boundaries.check_arb(_pair("controlh", "yes", "HORC", "no"))
    assert v.status == NA and v.confirmable


def test_non_kalshi_forecastex_pair_is_not_applicable():
    arb = SimpleNamespace(
        arb_kind="binary_pair",
        legs=[_leg("kalshi", "KXU3-26SEP-T4.0", "yes"), _leg("polymarket", "PM", "no")],
    )
    assert boundaries.check_arb(arb).status == NA


def test_multileg_shape_is_not_applicable():
    arb = SimpleNamespace(
        arb_kind="replicated_range",
        legs=[_leg("kalshi", "KXCPIYOY-26JUL-T3.0", "yes"),
              _leg("forecastex", fx_market_id("CPIY", 3.0, "0726"), "no")],
    )
    assert boundaries.check_arb(arb).status == NA


# --------------------------------------------------------------------------- #
# plan-level incompatibility (used by discovery.build_pair_plan)
# --------------------------------------------------------------------------- #
def test_plan_pair_incompatible_blocks_fed_cross_underlying():
    assert boundaries.plan_pair_incompatible("KXFED", "FF") is True
    assert boundaries.plan_pair_incompatible("KXFEDDECISION", "FFDEC") is True


def test_plan_pair_incompatible_allows_matched_underlyings():
    assert boundaries.plan_pair_incompatible("KXU3", "UNR") is False
    assert boundaries.plan_pair_incompatible("KXCPIYOY", "CPIY") is False


def test_plan_pair_incompatible_does_not_block_unknown():
    # Unknown convention is NOT suppressed at plan time (the verifier reviews it instead).
    assert boundaries.plan_pair_incompatible("KXGDP", "GDP") is False
