"""Tests for the intra-Kalshi complete-set (Dutch-book) engine.

The pure core is the math: a full mutually-exclusive set whose YES asks sum below $1 is a
risk-free buy-all arb; everything else (sum >= 1, incomplete, not mutually-exclusive,
edge inside the slippage buffer) must produce nothing. The live path is exercised with a
fake Kalshi client (no network).
"""
import pytest

import complete_set
import config
import verifier
from complete_set import SetLeg
from orderbook import OrderBook


@pytest.fixture(autouse=True)
def pin_config(monkeypatch):
    monkeypatch.setattr(config, "MAX_STAKE_USD", 100.0)
    monkeypatch.setattr(config, "COMPLETE_SET_BUFFER", 0.01)
    monkeypatch.setattr(config, "COMPLETE_SET_MAX_LEGS", 64)
    monkeypatch.setattr(config, "ARB_MAX_PLAUSIBLE_EDGE_MULTILEG", 0.10)
    monkeypatch.setattr(config, "ARB_MIN_LEG_PRICE", 0.02)
    monkeypatch.setattr(config, "ARB_MAX_LEG_PRICE", 0.98)
    monkeypatch.setattr(config, "ARB_MIN_DEPTH_CONTRACTS", 1.0)


def _legs(*specs):
    return [SetLeg(mid, px, sz) for mid, px, sz in specs]


# --------------------------------------------------------------------------- #
# pure core
# --------------------------------------------------------------------------- #
def test_underpriced_set_is_an_arb():
    arb = complete_set.build_complete_set_arb(
        event_ticker="KXBTCD-25", canonical_event="BTC today",
        legs=_legs(("B1", 0.30, 500), ("B2", 0.31, 500), ("B3", 0.35, 500)),
    )
    assert arb is not None
    assert arb.arb_kind == "complete_set"
    assert arb.cost_per_pair == pytest.approx(0.96)
    assert arb.gross_edge == pytest.approx(0.04)
    assert arb.net_edge <= arb.gross_edge          # per-leg Kalshi fees can only shrink it
    assert {leg.platform for leg in arb.legs} == {"kalshi"}
    assert len(arb.legs) == 3


def test_fairly_priced_set_is_not_an_arb():
    arb = complete_set.build_complete_set_arb(
        event_ticker="E", canonical_event="x",
        legs=_legs(("B1", 0.34, 500), ("B2", 0.33, 500), ("B3", 0.34, 500)),  # sums to 1.01
    )
    assert arb is None


def test_edge_inside_buffer_is_skipped():
    # Sums to 0.995 -> 0.5% gross, below the 1% slippage buffer for a non-atomic set.
    arb = complete_set.build_complete_set_arb(
        event_ticker="E", canonical_event="x",
        legs=_legs(("B1", 0.33, 500), ("B2", 0.33, 500), ("B3", 0.335, 500)),
    )
    assert arb is None


def test_incomplete_set_refused():
    # We expected 4 outcomes but only 3 priced -> the $1 guarantee doesn't hold -> None.
    arb = complete_set.build_complete_set_arb(
        event_ticker="E", canonical_event="x",
        legs=_legs(("B1", 0.20, 500), ("B2", 0.25, 500), ("B3", 0.25, 500)),
        expected_n=4,
    )
    assert arb is None


def test_not_mutually_exclusive_refused():
    arb = complete_set.build_complete_set_arb(
        event_ticker="E", canonical_event="x",
        legs=_legs(("B1", 0.30, 500), ("B2", 0.31, 500), ("B3", 0.35, 500)),
        mutually_exclusive=False,
    )
    assert arb is None


def test_penny_phantom_leg_rejected_by_verifier_band():
    # A near-zero stale leg makes the set sum look cheap; the multi-leg math gate's
    # per-leg price band must reject it even though the set edge is otherwise in-band.
    arb = complete_set.build_complete_set_arb(
        event_ticker="E", canonical_event="x",
        legs=_legs(("B1", 0.01, 500), ("B2", 0.45, 500), ("B3", 0.46, 500)),  # 8% "edge"
    )
    assert arb is not None                       # the detector emits it...
    report = verifier.evaluate_math(arb)         # ...but the accuracy gate kills it
    assert not report.ok
    assert any(c.name == "leg_price_band" and not c.passed for c in report.checks)


# --------------------------------------------------------------------------- #
# live fetch (fake Kalshi client)
# --------------------------------------------------------------------------- #
class FakeKalshi:
    """Duck-typed Kalshi client: events store the inner event dict (markets nested)."""
    def __init__(self, events: dict, books: dict):
        self.events = events    # event_ticker -> event dict (with 'markets')
        self.books = books      # ticker -> OrderBook

    async def get_event(self, event_ticker, *, with_nested_markets=True):
        return {"event": self.events[event_ticker]}

    async def list_events(self, *, series_ticker=None, with_nested_markets=False,
                          status="open", limit=200, cursor=None):
        evs = [e for e in self.events.values()
               if series_ticker is None or e.get("series_ticker") == series_ticker]
        return {"events": evs, "cursor": None}

    async def get_orderbook(self, ticker, **kw):
        return self.books[ticker]


def _mx_event(event_ticker, tickers, *, series="KXBTCD", mutually_exclusive=True):
    return {
        "event_ticker": event_ticker, "series_ticker": series,
        "title": "BTC price at close", "mutually_exclusive": mutually_exclusive,
        "markets": [{"ticker": t, "close_time": "2026-06-20T00:00:00Z"} for t in tickers],
    }


async def test_build_from_event_underpriced_set():
    ev = _mx_event("KXBTCD-25JUN16", ["B1", "B2", "B3"])
    books = {
        "B1": OrderBook("B1", yes=[(0.30, 500)], no=[(0.70, 500)]),
        "B2": OrderBook("B2", yes=[(0.31, 500)], no=[(0.69, 500)]),
        "B3": OrderBook("B3", yes=[(0.35, 500)], no=[(0.65, 500)]),
    }
    kc = FakeKalshi({"KXBTCD-25JUN16": ev}, books)
    arb = await complete_set.build_from_event(kc, {"event": ev}, total_stake=100)
    assert arb is not None
    assert arb.gross_edge == pytest.approx(0.04)
    assert arb.days_to_expiry is not None       # close_time -> a duration tier
    assert arb.canonical_event.startswith("KXBTCD-25JUN16")


async def test_build_from_event_skips_when_a_leg_has_no_yes_ask():
    ev = _mx_event("KXBTCD-X", ["B1", "B2", "B3"])
    books = {
        "B1": OrderBook("B1", yes=[(0.30, 500)], no=[(0.70, 500)]),
        "B2": OrderBook("B2", yes=[], no=[]),     # no priceable YES ask -> incomplete set
        "B3": OrderBook("B3", yes=[(0.35, 500)], no=[(0.65, 500)]),
    }
    kc = FakeKalshi({"KXBTCD-X": ev}, books)
    assert await complete_set.build_from_event(kc, {"event": ev}) is None


async def test_build_from_event_skips_non_mutually_exclusive():
    ev = _mx_event("E", ["B1", "B2"], mutually_exclusive=False)
    kc = FakeKalshi({"E": ev}, {"B1": OrderBook("B1", [(0.4, 1)], []),
                                "B2": OrderBook("B2", [(0.4, 1)], [])})
    assert await complete_set.build_from_event(kc, {"event": ev}) is None


async def test_scan_complete_sets_enumerates_series():
    ev = _mx_event("KXBTCD-25JUN16", ["B1", "B2", "B3"])
    books = {
        "B1": OrderBook("B1", yes=[(0.30, 500)], no=[(0.70, 500)]),
        "B2": OrderBook("B2", yes=[(0.31, 500)], no=[(0.69, 500)]),
        "B3": OrderBook("B3", yes=[(0.35, 500)], no=[(0.65, 500)]),
    }
    kc = FakeKalshi({"KXBTCD-25JUN16": ev}, books)
    arbs = await complete_set.scan_complete_sets(kc, series=["KXBTCD"], total_stake=100)
    assert len(arbs) == 1
    assert arbs[0].arb_kind == "complete_set"
