"""Tests for the accuracy filter (math gate + double-look).

The math cases are the real false positives the operator forwarded across the
06-08 session (FOMC 48%, fx@0.24+poly@0.28, the $0.02 phantom leg, same-venue
"arbs", zero depth) plus the one genuine candidate (House control, ~6%). The
filter must reject every phantom and keep the real one.
"""
from types import SimpleNamespace

import pytest

import arb_scanner
import config
import verifier
from orderbook import OrderBook


@pytest.fixture(autouse=True)
def pin_config(monkeypatch):
    """Pin the accuracy knobs so tests don't depend on .env."""
    monkeypatch.setattr(config, "ARB_MAX_PLAUSIBLE_EDGE", 0.10)
    monkeypatch.setattr(config, "ARB_MAX_PLAUSIBLE_EDGE_MULTILEG", 0.10)
    monkeypatch.setattr(config, "ARB_MIN_LEG_PRICE", 0.02)
    monkeypatch.setattr(config, "ARB_MAX_LEG_PRICE", 0.98)
    monkeypatch.setattr(config, "ARB_MIN_DEPTH_CONTRACTS", 1.0)
    monkeypatch.setattr(config, "DOUBLE_LOOK_TOLERANCE", 0.01)
    monkeypatch.setattr(config, "DOUBLE_LOOK_ENABLED", True)


def _snap(platform, mid, side, price, size, canon="evt"):
    return {"platform": platform, "market_id": mid, "side": side,
            "best_price": price, "best_size": size, "canonical_event": canon}


def _arb(yes_plat, yes_mid, yes_px, no_plat, no_mid, no_px, size=500):
    snaps = [
        _snap(yes_plat, yes_mid, "yes", yes_px, size),
        _snap(no_plat, no_mid, "no", no_px, size),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100)
    assert arb is not None, "fixture should produce a cross-venue arb"
    return arb


# --------------------------------------------------------------------------- #
# math gate
# --------------------------------------------------------------------------- #
def test_real_house_arb_passes_math():
    # kalshi YES @0.73 + forecastex NO @0.21 -> 6% gross. Implied YES: 73% vs 79%,
    # i.e. the two venues nearly agree -> a plausible, real arb.
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)
    report = verifier.evaluate_math(arb)
    assert report.ok
    assert abs(report.disagreement - 0.06) < 1e-9       # == gross edge
    assert abs(report.disagreement - arb.gross_edge) < 1e-9


def test_fomc_mismatch_rejected_by_agreement():
    # forecastex YES @0.02 + polymarket NO @0.50 -> 48% "edge". Implied YES 2% vs 50%:
    # the legs are not the same proposition. Must be rejected, not surfaced.
    arb = _arb("forecastex", "FFDEC", 0.02, "polymarket", "PM", 0.50)
    report = verifier.evaluate_math(arb)
    assert not report.ok
    assert any(c.name == "implied_prob_agreement" and not c.passed for c in report.checks)


def test_house_stale_vs_live_rejected():
    # fx YES @0.24 + poly NO @0.28 -> 48% (24% vs 72% implied). Stale-vs-live phantom.
    arb = _arb("forecastex", "HORC", 0.24, "polymarket", "PM", 0.28)
    assert not verifier.evaluate_math(arb).ok


def test_extreme_leg_price_rejected_even_when_edge_small():
    # YES @0.01 + NO @0.96 -> 3% gross, and 1% vs 4% implied AGREE (<10%). But a 1c
    # quote is the classic stale/illiquid print -> leg-price band must still reject it.
    arb = _arb("kalshi", "K", 0.01, "forecastex", "F", 0.96)
    report = verifier.evaluate_math(arb)
    assert report.disagreement <= config.ARB_MAX_PLAUSIBLE_EDGE  # agreement passes
    assert not report.ok                                          # but band fails
    assert any(c.name == "leg_price_band" and not c.passed for c in report.checks)


def test_unknown_depth_is_allowed_not_rejected():
    # ForecastEx often reports no size (None/0) — that's UNKNOWN, not illiquid, and
    # must not kill a real arb. With size unknown the depth check passes.
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21, size=None)
    report = verifier.evaluate_math(arb)
    assert report.ok
    assert any(c.name == "depth" and c.passed for c in report.checks)
    assert report.min_depth is None


def test_thin_reported_depth_rejected():
    # A leg that DOES report a positive size below the floor is genuinely too thin.
    snaps = [
        _snap("kalshi", "controlh", "yes", 0.73, 0.5),   # 0.5 contracts < floor 1
        _snap("forecastex", "HORC", "no", 0.21, 500),
    ]
    arb = arb_scanner.find_binary_arb(snaps, total_stake=100)
    report = verifier.evaluate_math(arb)
    assert not report.ok
    assert any(c.name == "depth" and not c.passed for c in report.checks)


def test_agreement_boundary_is_inclusive():
    # Exactly at the cap passes; just over it fails. (Documents the <= boundary and
    # guards against accidentally tightening the cap below the real-arb range.)
    at_cap = verifier.evaluate_math(_arb("kalshi", "K", 0.55, "forecastex", "F", 0.35))  # 10.0%
    assert abs(at_cap.disagreement - 0.10) < 1e-9 and at_cap.ok
    over = verifier.evaluate_math(_arb("kalshi", "K", 0.55, "forecastex", "F", 0.349))   # 10.1%
    assert over.disagreement > 0.10 and not over.ok


def test_same_venue_pair_rejected():
    # Construct a degenerate same-venue arb object directly (the scanner won't emit one,
    # but the math gate is defense-in-depth if a future path does).
    legs = [
        arb_scanner.ArbLeg("forecastex", "F", "yes", 0.40, 100, contracts=10),
        arb_scanner.ArbLeg("forecastex", "F", "no", 0.55, 100, contracts=10),
    ]
    arb = arb_scanner.BinaryArb(
        canonical_event="evt", legs=legs, gross_edge=0.05, net_edge=0.05,
        cost_per_pair=0.95, tax_bucket="single_bucket", total_stake=100,
        max_contracts=50, meets_floor=True, platforms=("forecastex",),
    )
    report = verifier.evaluate_math(arb)
    assert not report.ok
    assert any(c.name == "cross_venue" and not c.passed for c in report.checks)


# --------------------------------------------------------------------------- #
# double-look
# --------------------------------------------------------------------------- #
class FakeKalshi:
    def __init__(self, books):
        self.books = books

    async def get_orderbook(self, ticker, **kw):
        return self.books[ticker]


class FakeForecastEx:
    def __init__(self, books):
        self.books = books
        self.calls = []

    async def get_orderbook(self, symbol, strike=None, *, month=None, flip=False, fresh=False):
        self.calls.append((symbol, strike, month))
        return self.books[symbol]


async def test_double_look_confirms_when_edge_holds():
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)
    kc = FakeKalshi({"controlh": OrderBook("controlh", yes=[(0.73, 500)], no=[(0.27, 500)])})
    fx = FakeForecastEx({"HORC": OrderBook("HORC", yes=[(0.79, 500)], no=[(0.21, 500)])})
    rep = await verifier.double_look(arb, kalshi_client=kc, forecastex_client=fx)
    assert rep.status == verifier.HELD
    assert abs(rep.fresh_gross_edge - 0.06) < 1e-9


async def test_double_look_disproves_when_edge_collapses():
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)
    # YES leg now 0.90 on the re-fetch -> cost 1.11 -> negative edge -> phantom.
    kc = FakeKalshi({"controlh": OrderBook("controlh", yes=[(0.90, 500)], no=[(0.10, 500)])})
    fx = FakeForecastEx({"HORC": OrderBook("HORC", yes=[(0.79, 500)], no=[(0.21, 500)])})
    rep = await verifier.double_look(arb, kalshi_client=kc, forecastex_client=fx)
    assert rep.status == verifier.DISPROVED


async def test_double_look_disproves_when_edge_worsens_beyond_tolerance():
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)  # 6%
    # YES re-fetches 4c more expensive -> fresh gross 2%, drift 4% > 1% tol -> worse -> reject.
    kc = FakeKalshi({"controlh": OrderBook("controlh", yes=[(0.77, 500)], no=[(0.23, 500)])})
    fx = FakeForecastEx({"HORC": OrderBook("HORC", yes=[(0.79, 500)], no=[(0.21, 500)])})
    rep = await verifier.double_look(arb, kalshi_client=kc, forecastex_client=fx)
    assert rep.status == verifier.DISPROVED
    assert rep.drift > config.DOUBLE_LOOK_TOLERANCE


async def test_double_look_holds_small_improvement_within_tolerance():
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)  # 6%
    # YES re-fetches 0.5c cheaper -> fresh gross 6.5%, drift 0.5% <= 1% tol -> still HELD.
    kc = FakeKalshi({"controlh": OrderBook("controlh", yes=[(0.725, 500)], no=[(0.275, 500)])})
    fx = FakeForecastEx({"HORC": OrderBook("HORC", yes=[(0.79, 500)], no=[(0.21, 500)])})
    rep = await verifier.double_look(arb, kalshi_client=kc, forecastex_client=fx)
    assert rep.status == verifier.HELD


async def test_double_look_disproves_large_favorable_jump():
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)  # 6%
    # YES re-fetches 3c cheaper -> fresh gross 9%, drift 3% > 1% tol. A large favorable
    # jump is the stale-leg signature (an ask collapsed) and must NOT auto-confirm.
    kc = FakeKalshi({"controlh": OrderBook("controlh", yes=[(0.70, 500)], no=[(0.30, 500)])})
    fx = FakeForecastEx({"HORC": OrderBook("HORC", yes=[(0.79, 500)], no=[(0.21, 500)])})
    rep = await verifier.double_look(arb, kalshi_client=kc, forecastex_client=fx)
    assert rep.status == verifier.DISPROVED
    assert rep.drift > config.DOUBLE_LOOK_TOLERANCE


async def test_double_look_disproves_phantom_leg_outside_price_band():
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)  # 6%
    # YES collapses to a 0.01 ask while NO rises to 0.94: summed cost 0.95 still looks
    # plausible (5% edge), but the 0.01 leg is a stale phantom below the price band.
    kc = FakeKalshi({"controlh": OrderBook("controlh", yes=[(0.01, 500)], no=[(0.99, 500)])})
    fx = FakeForecastEx({"HORC": OrderBook("HORC", yes=[(0.06, 500)], no=[(0.94, 500)])})
    rep = await verifier.double_look(arb, kalshi_client=kc, forecastex_client=fx)
    assert rep.status == verifier.DISPROVED
    assert "band" in rep.detail


async def test_double_look_unavailable_when_leg_refetches_to_zero():
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)
    # YES re-fetches to a 0.0 ask (empty/phantom side) -> not-available, not a 0-cost leg.
    kc = FakeKalshi({"controlh": OrderBook("controlh", yes=[(0.0, 500)], no=[(0.30, 500)])})
    fx = FakeForecastEx({"HORC": OrderBook("HORC", yes=[(0.79, 500)], no=[(0.21, 500)])})
    rep = await verifier.double_look(arb, kalshi_client=kc, forecastex_client=fx)
    assert rep.status == verifier.UNAVAILABLE


async def test_double_look_unavailable_when_leg_cannot_be_refetched():
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)
    kc = FakeKalshi({"controlh": OrderBook("controlh", yes=[(0.73, 500)], no=[(0.27, 500)])})
    # ForecastEx client absent -> the NO leg can't be re-fetched -> can't confirm.
    rep = await verifier.double_look(arb, kalshi_client=kc, forecastex_client=None)
    assert rep.status == verifier.UNAVAILABLE


async def test_double_look_splits_strike_suffix():
    arb = _arb("kalshi", "KXCPIYOY-26JUL-T3.0", 0.55, "forecastex", "CPIY@3.0", 0.43)
    kc = FakeKalshi({"KXCPIYOY-26JUL-T3.0": OrderBook("k", yes=[(0.55, 500)], no=[(0.45, 500)])})
    fx = FakeForecastEx({"CPIY": OrderBook("CPIY", yes=[(0.57, 500)], no=[(0.43, 500)])})
    rep = await verifier.double_look(arb, kalshi_client=kc, forecastex_client=fx)
    assert rep.status == verifier.HELD
    assert fx.calls == [("CPIY", 3.0, None)]  # strike parsed out of "CPIY@3.0"; legacy id => no month


async def test_double_look_refetches_pinned_month():
    # New-format id 'CPIY@3.0@0726' must re-fetch the SAME reference month, not just the strike.
    arb = _arb("kalshi", "KXCPIYOY-26JUL-T3.0", 0.55, "forecastex", "CPIY@3.0@0726", 0.43)
    kc = FakeKalshi({"KXCPIYOY-26JUL-T3.0": OrderBook("k", yes=[(0.55, 500)], no=[(0.45, 500)])})
    fx = FakeForecastEx({"CPIY": OrderBook("CPIY", yes=[(0.57, 500)], no=[(0.43, 500)])})
    rep = await verifier.double_look(arb, kalshi_client=kc, forecastex_client=fx)
    assert rep.status == verifier.HELD
    assert fx.calls == [("CPIY", 3.0, "0726")]


# --------------------------------------------------------------------------- #
# synthesis
# --------------------------------------------------------------------------- #
async def test_verify_candidates_math_only_path(monkeypatch):
    # With double-look disabled, the batch orchestrator runs the pure math gate only:
    # a real arb -> REVIEW (math ok, not re-confirmed), a phantom -> REJECTED. No network.
    monkeypatch.setattr(config, "DOUBLE_LOOK_ENABLED", False)
    good = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)
    phantom = _arb("forecastex", "FFDEC", 0.02, "polymarket", "PM", 0.50)
    out = await verifier.verify_candidates([good, phantom])
    by_id = {id(v.arb): v for v in out}
    assert by_id[id(good)].confidence == verifier.REVIEW
    assert by_id[id(good)].alertable
    assert by_id[id(phantom)].confidence == verifier.REJECTED
    assert not by_id[id(phantom)].alertable


def test_classify_confirmed_review_rejected():
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)
    math = verifier.evaluate_math(arb)
    assert math.ok

    held = verifier.RelookReport(verifier.HELD, 0.06, 0.0, {})
    unavail = verifier.RelookReport(verifier.UNAVAILABLE, None, None, {}, detail="no gateway")
    disproved = verifier.RelookReport(verifier.DISPROVED, -0.1, 0.16, {}, detail="collapsed")

    assert verifier.classify(arb, math, held).confidence == verifier.CONFIRMED
    assert verifier.classify(arb, math, unavail).confidence == verifier.REVIEW
    assert verifier.classify(arb, math, disproved).confidence == verifier.REJECTED

    bad_math = verifier.evaluate_math(_arb("forecastex", "F", 0.02, "polymarket", "P", 0.50))
    assert verifier.classify(arb, bad_math, held).confidence == verifier.REJECTED


# --------------------------------------------------------------------------- #
# multi-leg (complete_set / replicated_range) math + double-look
# --------------------------------------------------------------------------- #
def _set_arb(legs_spec, *, canon="BTC-set", kind="complete_set"):
    """Build a multi-leg BinaryArb directly (the detector wiring is tested elsewhere).

    legs_spec: list of (market_id, price, size). All legs are Kalshi YES (a complete
    mutually-exclusive set), the intra-venue shape the binary gate would reject.
    """
    legs = [arb_scanner.ArbLeg("kalshi", mid, "yes", px, sz, contracts=10)
            for mid, px, sz in legs_spec]
    cost = sum(px for _, px, _ in legs_spec)
    return arb_scanner.BinaryArb(
        canonical_event=canon, legs=legs, gross_edge=1.0 - cost, net_edge=1.0 - cost,
        cost_per_pair=cost, tax_bucket="single_bucket", total_stake=100,
        max_contracts=50, meets_floor=True, platforms=("kalshi",), arb_kind=kind,
    )


def test_multileg_set_passes_when_cheap_and_in_band():
    # 3-way set costs 0.96 -> 4% set edge: real, small, all legs in-band.
    arb = _set_arb([("B1", 0.30, 500), ("B2", 0.31, 500), ("B3", 0.35, 500)])
    report = verifier.evaluate_math(arb)
    assert report.ok
    assert report.set_cost == pytest.approx(0.96) and report.set_gross == pytest.approx(0.04)
    assert report.n_legs == 3
    assert report.disagreement is None  # no implied-prob pair for a set
    assert any(c.name == "set_edge_plausible" and c.passed for c in report.checks)


def test_multileg_set_rejected_when_edge_implausibly_large():
    # A set summing to 0.50 -> 50% "edge": stale/crossed book, not money. Cap rejects it.
    arb = _set_arb([("B1", 0.20, 500), ("B2", 0.15, 500), ("B3", 0.15, 500)])
    report = verifier.evaluate_math(arb)
    assert not report.ok
    assert any(c.name == "set_edge_plausible" and not c.passed for c in report.checks)


def test_multileg_set_rejected_when_a_leg_is_a_penny_phantom():
    # A near-zero leg makes a thin set look like free money — the band check kills it
    # even though the SET edge (here 8%) is otherwise in-band.
    arb = _set_arb([("B1", 0.01, 500), ("B2", 0.40, 500), ("B3", 0.51, 500)])
    report = verifier.evaluate_math(arb)
    assert not report.ok
    assert any(c.name == "leg_price_band" and not c.passed for c in report.checks)


async def test_multileg_double_look_holds_when_set_stays_cheap():
    arb = _set_arb([("B1", 0.30, 500), ("B2", 0.31, 500), ("B3", 0.35, 500)])
    kc = FakeKalshi({
        "B1": OrderBook("B1", yes=[(0.30, 500)], no=[(0.70, 500)]),
        "B2": OrderBook("B2", yes=[(0.31, 500)], no=[(0.69, 500)]),
        "B3": OrderBook("B3", yes=[(0.35, 500)], no=[(0.65, 500)]),
    })
    rep = await verifier.double_look(arb, kalshi_client=kc)
    assert rep.status == verifier.HELD
    assert rep.fresh_gross_edge == pytest.approx(0.04)


async def test_multileg_double_look_disproves_when_set_sum_jumps_over_one():
    arb = _set_arb([("B1", 0.30, 500), ("B2", 0.31, 500), ("B3", 0.35, 500)])
    # B1 re-fetches at 0.50 -> set cost 1.16 -> negative edge -> phantom.
    kc = FakeKalshi({
        "B1": OrderBook("B1", yes=[(0.50, 500)], no=[(0.50, 500)]),
        "B2": OrderBook("B2", yes=[(0.31, 500)], no=[(0.69, 500)]),
        "B3": OrderBook("B3", yes=[(0.35, 500)], no=[(0.65, 500)]),
    })
    rep = await verifier.double_look(arb, kalshi_client=kc)
    assert rep.status == verifier.DISPROVED


# --------------------------------------------------------------------------- #
# shared venue clients + RELOOK_TOP_K (Phase 1 speed wiring)
# --------------------------------------------------------------------------- #
async def test_verify_candidates_reuses_shared_clients(monkeypatch):
    # When the live loop passes already-open clients, the verifier must NOT open its own
    # (which would re-handshake the IBKR Gateway every pass).
    def _boom(*a, **k):
        raise AssertionError("verify_candidates must not open its own clients when shared ones are passed")
    monkeypatch.setattr(verifier, "_open_client", _boom)
    good = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)
    kc = FakeKalshi({"controlh": OrderBook("controlh", yes=[(0.73, 500)], no=[(0.27, 500)])})
    fx = FakeForecastEx({"HORC": OrderBook("HORC", yes=[(0.79, 500)], no=[(0.21, 500)])})
    clients = SimpleNamespace(kalshi=kc, forecastex=fx, polymarket=None)
    out = await verifier.verify_candidates([good], clients=clients)
    assert out[0].confidence == verifier.CONFIRMED


async def test_verify_candidates_opens_polymarket_client_without_key_gate(monkeypatch):
    # Regression: config.POLYMARKET_API_KEY_ID doesn't exist (polymarket_clob.py is a
    # public no-key read client). The old gate raised an uncaught AttributeError the
    # instant a polymarket leg needed the owns_clients path (clients=None) -- crashing
    # the whole batch instead of degrading just that leg like a down venue normally does.
    monkeypatch.setattr(config, "KALSHI_API_KEY_ID", None)   # keep kalshi client unopened
    monkeypatch.setattr(config, "FORECASTEX_ENABLED", False)
    opened = []

    async def _fake_open(platform):
        opened.append(platform)
        return FakeKalshi({"PM": OrderBook("PM", yes=[(0.73, 500)], no=[(0.27, 500)])})

    monkeypatch.setattr(verifier, "_open_client", _fake_open)
    arb = _arb("kalshi", "controlh", 0.73, "polymarket", "PM", 0.21)
    out = await verifier.verify_candidates([arb], clients=None)  # must not raise
    assert opened == ["polymarket"]
    assert out[0].confidence == verifier.REVIEW   # kalshi leg unavailable -> can't CONFIRM


async def test_refetch_leg_polymarket_never_calls_broken_client():
    # Regression: polymarket_clob.PolymarketCLOB.get_orderbook needs (yes_token_id,
    # no_token_id) but ArbLeg only carries one market_id -- _refetch_leg must not
    # attempt that call at all. Relying on the broad except to swallow the resulting
    # TypeError was the landmine; assert the call is never even made.
    arb = _arb("kalshi", "controlh", 0.73, "polymarket", "PM", 0.21)
    poly_leg = next(leg for leg in arb.legs if leg.platform == "polymarket")

    class BoomClient:
        async def get_orderbook(self, *a, **k):
            raise AssertionError("polymarket get_orderbook must not be called from _refetch_leg")

    price, size = await verifier._refetch_leg(poly_leg, polymarket_client=BoomClient())
    assert (price, size) == (None, None)


async def test_relook_top_k_limits_refetch_to_highest_edge(monkeypatch):
    # With RELOOK_TOP_K=1 only the highest-net-edge survivor is re-fetched (CONFIRMED);
    # the rest stay math-only -> REVIEW (still alertable).
    monkeypatch.setattr(config, "RELOOK_TOP_K", 1)
    big = _arb("kalshi", "K2", 0.55, "forecastex", "F2", 0.40)        # 5% gross
    small = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.24)  # 3% gross
    kc = FakeKalshi({
        "K2": OrderBook("K2", yes=[(0.55, 500)], no=[(0.45, 500)]),
        "controlh": OrderBook("controlh", yes=[(0.73, 500)], no=[(0.27, 500)]),
    })
    fx = FakeForecastEx({
        "F2": OrderBook("F2", yes=[(0.60, 500)], no=[(0.40, 500)]),
        "HORC": OrderBook("HORC", yes=[(0.76, 500)], no=[(0.24, 500)]),
    })
    clients = SimpleNamespace(kalshi=kc, forecastex=fx, polymarket=None)
    out = await verifier.verify_candidates([big, small], clients=clients)
    by_id = {id(v.arb): v for v in out}
    assert by_id[id(big)].confidence == verifier.CONFIRMED   # re-looked (top edge)
    assert by_id[id(small)].confidence == verifier.REVIEW    # math-only, not re-looked
    assert by_id[id(small)].alertable


# --------------------------------------------------------------------------- #
# boundary gate (boundaries.check_arb wired into classify)
#
# The price-agreement math gate cannot see a one-tick strike mismatch, the 'Below X'
# both-lose hole, or a same-strike-but-different-underlying Fed pair — those price
# almost identically. The boundary gate is what rejects them.
# --------------------------------------------------------------------------- #
def _held():
    return verifier.RelookReport(verifier.HELD, 0.05, 0.0, {})


def test_boundary_clean_u3_pair_confirms():
    # Kalshi "Above 4.0%" YES + ForecastEx "exceed 4.0%" NO at the SAME strike is a real,
    # boundary-clean hedge -> still CONFIRMED when math + re-look pass.
    arb = _arb("kalshi", "KXU3-26SEP-T4.0", 0.55, "forecastex", "UNR@4.0@0926", 0.40)
    math = verifier.evaluate_math(arb)
    assert math.ok
    assert verifier.classify(arb, math, _held()).confidence == verifier.CONFIRMED


def test_boundary_strike_mismatch_rejected_even_when_math_and_relook_pass():
    # Kalshi "Above 4.1%" + ForecastEx "exceed 4.0%" NO: the two legs price the same (math
    # passes) but a 4.1% print is a both-lose hole -> REJECTED regardless of the re-look.
    arb = _arb("kalshi", "KXU3-26SEP-T4.1", 0.55, "forecastex", "UNR@4.0@0926", 0.40)
    math = verifier.evaluate_math(arb)
    assert math.ok                                   # the math gate cannot see the hole
    v = verifier.classify(arb, math, _held())
    assert v.confidence == verifier.REJECTED
    assert any("boundary" in r for r in v.reasons)


def test_boundary_below_flip_hole_rejected():
    # A 'Below' flip pair whose chosen legs leave a hole at the strike -> REJECTED.
    arb = _arb("kalshi", "KXU3-26SEP-T4.0", 0.55, "forecastex", "UNR@4.0@0926@F", 0.40)
    math = verifier.evaluate_math(arb)
    assert math.ok
    assert verifier.classify(arb, math, _held()).confidence == verifier.REJECTED


def test_boundary_fed_incompatible_rejected():
    # Kalshi Fed (target-range upper bound) vs ForecastEx FF (midpoint): not a hedge even
    # at the same strike number -> REJECTED.
    arb = _arb("kalshi", "KXFED-26JUL-T4.25", 0.55, "forecastex", "FF@4.25@0726", 0.40)
    math = verifier.evaluate_math(arb)
    assert math.ok
    assert verifier.classify(arb, math, _held()).confidence == verifier.REJECTED


def test_boundary_unverified_convention_caps_at_review():
    # An unverified resolution convention (GDP) -> never auto-CONFIRMED, only REVIEW, even
    # when math + re-look pass.
    arb = _arb("kalshi", "KXGDP-26JUL-T2.0", 0.55, "forecastex", "GDP@2.0@0726", 0.40)
    math = verifier.evaluate_math(arb)
    assert math.ok
    v = verifier.classify(arb, math, _held())
    assert v.confidence == verifier.REVIEW
    assert v.alertable
