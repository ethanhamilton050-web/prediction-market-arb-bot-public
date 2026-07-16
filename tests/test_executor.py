from types import SimpleNamespace

import httpx
import pytest

import arb_scanner
import config
import executor


def _arb(bucket="single_bucket", net=0.05, stake=20.0, contracts=10):
    p1, p2 = ("kalshi", "polymarket") if bucket == "single_bucket" else ("kalshi", "sportsbook")
    legs = [
        arb_scanner.ArbLeg(p1, "K1", "yes", 0.45, 500, contracts),
        arb_scanner.ArbLeg(p2, "X1", "no", 0.50, 500, contracts),
    ]
    return arb_scanner.BinaryArb(
        canonical_event="evt", legs=legs, gross_edge=0.05, net_edge=net,
        cost_per_pair=0.95, tax_bucket=bucket, total_stake=stake,
        max_contracts=250, meets_floor=net >= config.min_edge_for_bucket(bucket),
        platforms=tuple(sorted((p1, p2))),
    )


def test_time_stop_by_pair_type():
    assert executor.choose_time_stop(("kalshi", "polymarket")) == 10
    assert executor.choose_time_stop(("kalshi", "sportsbook")) == 30
    assert executor.choose_time_stop(("kalshi", "forecastex")) == 15


def test_order_legs_puts_rejection_prone_first():
    arb = _arb(bucket="cross_bucket")
    ordered = executor.order_legs(arb)
    assert ordered[0].platform == "sportsbook"  # placed first per Playbook strategy


def test_preflight_blocks_when_execution_disabled():
    arb = _arb()
    res = executor.preflight_check(arb, "VALIDATED", pair=None)
    assert not res.ok
    assert any("EXECUTION_ENABLED" in r for r in res.reasons)


def test_preflight_blocks_unvalidated(monkeypatch):
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    arb = _arb()
    res = executor.preflight_check(arb, "UNVALIDATED", pair=None)
    assert not res.ok
    assert any("not VALIDATED" in r for r in res.reasons)


def test_cross_bucket_allowed_respects_operator_tax_mode(monkeypatch):
    # single_only (the default): blocked no matter how large the edge is.
    monkeypatch.setattr(config, "OPERATOR_TAX_MODE", "single_only")
    assert config.cross_bucket_allowed(0.10) is False

    # cross_ok_2pct_floor: blocked just under 2%, allowed at/above 2%.
    monkeypatch.setattr(config, "OPERATOR_TAX_MODE", "cross_ok_2pct_floor")
    assert config.cross_bucket_allowed(0.019) is False
    assert config.cross_bucket_allowed(0.02) is True

    # cross_ok_3pct_floor: blocked just under 3%, allowed at/above 3%.
    monkeypatch.setattr(config, "OPERATOR_TAX_MODE", "cross_ok_3pct_floor")
    assert config.cross_bucket_allowed(0.029) is False
    assert config.cross_bucket_allowed(0.03) is True


def test_preflight_blocks_cross_bucket_under_default_tax_mode(monkeypatch):
    # Drives preflight_check's tax-mode gate (executor.py's call into
    # config.cross_bucket_allowed) with a real cross_bucket arb under
    # EXECUTION_ENABLED=True, which no existing test did.
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    monkeypatch.setattr(config, "OPERATOR_TAX_MODE", "single_only")
    arb = _arb(bucket="cross_bucket")
    res = executor.preflight_check(arb, "VALIDATED", pair=None)
    assert not res.ok
    assert any("cross-bucket blocked" in r for r in res.reasons)


def test_decide_bailout_sells_when_over_budget():
    # entry 0.50, best bid 0.40, 100 contracts -> unwind loss $10
    # budget = 0.5% of $50 position = $0.25 -> sell now
    d = executor.decide_bailout(0.50, 0.40, 100, position_value=50.0)
    assert d["action"] == "sell_market_now"
    assert d["exceeds_budget"]


def test_decide_bailout_holds_when_under_budget():
    # tiny unwind loss under budget -> hold and retry
    d = executor.decide_bailout(0.50, 0.499, 10, position_value=1000.0)
    assert d["action"] == "hold_and_retry_hedge_once"
    assert not d["exceeds_budget"]


def test_size_arb_returns_zero_below_floor():
    arb = _arb(net=0.001)  # below single-bucket 1.5% floor
    assert executor.size_arb(arb) == 0.0


# --------------------------------------------------------------------------- #
# Live-execution orchestration (build order step 11), driven by fake clients.
# --------------------------------------------------------------------------- #
import database  # noqa: E402
import event_matcher  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_positions():
    """Each execute test reuses the same arb (same dedup_key); the new idempotency guard
    would otherwise block every test after the first. Start each with no open positions."""
    database.init_db()
    with database.connect() as c:
        c.execute("DELETE FROM arb_legs")     # child rows first (FK -> positions)
        c.execute("DELETE FROM tax_ledger")
        c.execute("DELETE FROM positions")
    yield


def _arb_kf(net=0.05, stake=47.5, contracts=50, kalshi_price=0.45, fx_price=0.50):
    """Kalshi<->ForecastEx arb (single-bucket, all-API). order_legs places forecastex first."""
    legs = [
        arb_scanner.ArbLeg("kalshi", "K1", "yes", kalshi_price, 500, contracts),
        arb_scanner.ArbLeg("forecastex", "F1", "no", fx_price, 500, contracts),
    ]
    return arb_scanner.BinaryArb(
        canonical_event="evt", legs=legs, gross_edge=0.05, net_edge=net,
        cost_per_pair=kalshi_price + fx_price, tax_bucket="single_bucket", total_stake=stake,
        max_contracts=250, meets_floor=net >= config.min_edge_for_bucket("single_bucket"),
        platforms=("forecastex", "kalshi"),
    )


def _pair():
    return event_matcher.ApprovedPair(
        pair_id="kf-1", canonical_event="evt", platform_a="kalshi", platform_a_market_id="K1",
        platform_b="forecastex", platform_b_market_id="F1", approved_for_max_position=1000.0,
        revalidate_after=None)


class _FakeOB:
    def __init__(self, yes=None, no=None):
        self._yes, self._no = yes, no

    def best_yes_ask(self):
        return self._yes

    def best_no_ask(self):
        return self._no


class FakeKalshi:
    def __init__(self, *, fill=True, fill_price=None, ob=None, fill_count=None):
        self.fill, self.fill_price, self.ob = fill, fill_price, ob
        self.fill_count = fill_count  # override to simulate a PARTIAL fill (< count)
        self.calls, self.sells = [], []

    async def place_order(self, *, ticker, side, action, count, price_dollars, time_in_force):
        self.calls.append(dict(ticker=ticker, side=side, action=action, count=count,
                               price=price_dollars, tif=time_in_force))
        if action == "sell":
            self.sells.append(self.calls[-1])
            # A filled IOC sell reports its fill_count, like the real venue — the bailout
            # now confirms the unwind actually filled before marking the leg flat.
            return {"order": {"order_id": "sell1", "status": "executed",
                              "fill_count": count, "avg_fill_price": float(price_dollars)}}
        if not self.fill:
            return {"order": {"order_id": "k", "status": "canceled"}}
        fp = self.fill_price if self.fill_price is not None else float(price_dollars)
        fc = self.fill_count if self.fill_count is not None else count
        return {"order": {"order_id": "k", "status": "executed", "avg_fill_price": fp, "fill_count": fc}}

    async def get_orderbook(self, market_id):
        return self.ob


class FakeForecastEx:
    def __init__(self, *, fill=True, fill_price=None, ob=None, place_status=None):
        self.fill, self.fill_price, self.ob, self.place_status = fill, fill_price, ob, place_status
        self.calls = []

    async def place_order(self, *, symbol, side, count, limit_price, time_in_force):
        self.calls.append(dict(symbol=symbol, side=side, count=count, price=limit_price, tif=time_in_force))
        if self.place_status is not None:
            return {"order_id": "f", "status": self.place_status, "filled": False,
                    "fill_size": 0.0, "fill_price": None}
        if not self.fill:
            return {"order_id": "f", "status": "rejected", "filled": False, "fill_size": 0.0, "fill_price": None}
        fp = self.fill_price if self.fill_price is not None else limit_price
        return {"order_id": "f", "status": "filled", "filled": True, "fill_price": fp, "fill_size": count}

    async def get_orderbook(self, symbol, strike=None, *, month=None, flip=False, fresh=False):
        return self.ob


async def _noalert(*a, **k):
    return None


async def test_execute_success_both_filled(monkeypatch):
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    database.init_db()
    fk, ff = FakeKalshi(), FakeForecastEx()
    arb = _arb_kf()
    out = await executor.execute_arb(arb, "VALIDATED", _pair(), kalshi_client=fk, forecastex_client=ff)
    assert out["placed"] is True
    assert out["failure_mode"] == 1  # both filled at intended price, no slippage
    assert out["bailout"] is False
    # forecastex placed first (rejection-prone), then kalshi
    assert ff.calls and fk.calls
    with database.connect() as c:
        row = c.execute("SELECT status FROM positions WHERE id = ?", (out["position_id"],)).fetchone()
    assert row["status"] == "open"


async def test_execute_records_slippage_as_mode_2(monkeypatch):
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    database.init_db()
    fk = FakeKalshi(fill_price=0.47)  # intended 0.45 -> 2c slippage
    ff = FakeForecastEx()
    out = await executor.execute_arb(_arb_kf(), "VALIDATED", _pair(),
                                     kalshi_client=fk, forecastex_client=ff)
    assert out["placed"] is True
    assert out["failure_mode"] == 2


async def test_execute_clean_abort_when_first_leg_rejected(monkeypatch):
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    database.init_db()
    fk = FakeKalshi()
    ff = FakeForecastEx(fill=False)  # first-placed leg rejects -> clean abort, zero exposure
    out = await executor.execute_arb(_arb_kf(), "VALIDATED", _pair(),
                                     kalshi_client=fk, forecastex_client=ff)
    assert out["placed"] is False
    assert out["failure_mode"] == 3
    assert fk.calls == []  # kalshi leg never attempted


async def test_execute_partial_fill_triggers_forecastex_bailout(monkeypatch):
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    monkeypatch.setattr(executor, "_alert", _noalert)
    database.init_db()
    ff = FakeForecastEx(fill=True)       # forecastex fills first
    fk = FakeKalshi(fill=False)          # kalshi hedge then rejects -> failure mode 4
    out = await executor.execute_arb(_arb_kf(), "VALIDATED", _pair(),
                                     kalshi_client=fk, forecastex_client=ff)
    assert out["bailout"] is True
    assert out["failure_mode"] == 4
    assert out["bailout_playbook"] == "B-fx"
    assert out["unwound"] is True
    assert len(ff.calls) == 2  # original buy + opposing buy to close (buy-only venue)


async def test_execute_kalshi_partial_fill_routes_to_bailout_not_silent_success(monkeypatch):
    # Regression: a leg that only PARTIALLY fills (0 < fill_count < intended contracts)
    # must never be folded into the clean both-filled success path just because the venue
    # reports filled=True for "any contracts actually held". It must route through the
    # same bailout path as a later-leg rejection, unwinding the ACTUAL (partial) size.
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    monkeypatch.setattr(executor, "_alert", _noalert)
    database.init_db()
    ff = FakeForecastEx(fill=True)  # forecastex placed first, fills fully (50/50)
    fk = FakeKalshi(fill=True, fill_count=20,  # kalshi only fills 20 of 50 intended
                    ob=_FakeOB(no=(0.60, 500)))
    out = await executor.execute_arb(_arb_kf(), "VALIDATED", _pair(),
                                     kalshi_client=fk, forecastex_client=ff)
    assert out["bailout"] is True
    assert out["failure_mode"] == 4
    with database.connect() as c:
        row = c.execute("SELECT status FROM positions WHERE id = ?", (out["position_id"],)).fetchone()
    assert row["status"] != "open"  # never silently booked as a clean fully-hedged position


async def test_bailout_sells_kalshi_when_over_budget(monkeypatch):
    monkeypatch.setattr(executor, "_alert", _noalert)
    database.init_db()
    held = executor.LegOutcome("kalshi", "K1", "yes", 0.50, 100, status="filled",
                               fill_price=0.50, fill_size=100)
    ob = _FakeOB(no=(0.60, 500))  # sell-yes price = 1 - 0.60 = 0.40 -> 10c loss >> budget
    fk = FakeKalshi(ob=ob)
    out = await executor._bailout(1, _arb_kf(), {"kalshi": fk}, [held], [held])
    assert out["bailout"] is True
    assert out["unwound"] is True
    assert fk.sells and fk.sells[0]["action"] == "sell"


async def test_bailout_unwinds_every_filled_leg(monkeypatch):
    # Regression: _bailout must unwind ALL filled legs, not just filled[0]. A 3+ leg
    # arb can have multiple legs open when a later one rejects; unwinding only the
    # first would silently leave the rest exposed.
    monkeypatch.setattr(executor, "_alert", _noalert)
    database.init_db()
    ob = _FakeOB(no=(0.60, 500))  # kalshi sell-yes = 0.40 -> loss >> budget -> sells now
    fk = FakeKalshi(ob=ob)
    ff = FakeForecastEx()
    held_k = executor.LegOutcome("kalshi", "K1", "yes", 0.50, 100, status="filled",
                                 fill_price=0.50, fill_size=100)
    held_f = executor.LegOutcome("forecastex", "F1", "no", 0.50, 100, status="filled",
                                 fill_price=0.50, fill_size=100)
    out = await executor._bailout(1, _arb_kf(), {"kalshi": fk, "forecastex": ff},
                                  [held_k, held_f], [held_k, held_f])
    assert out["unwound"] is True
    assert fk.sells, "kalshi leg was not unwound"
    assert ff.calls, "forecastex leg was not unwound"
    assert out["bailout_playbook"] == "B+B-fx"  # both venue playbooks recorded


def test_normalize_kalshi_zero_fillcount_not_promoted_to_full():
    # A venue reporting status=executed but fill_count=0 must NOT be booked as a full fill
    # (that would record a phantom hedge at a size never bought).
    leg = arb_scanner.ArbLeg("kalshi", "K1", "yes", 0.45, 500, 10)
    out = executor._normalize_kalshi({"order": {"status": "executed", "fill_count": 0}}, leg)
    assert out["filled"] is False
    assert out["fill_size"] == 0


def test_normalize_kalshi_partial_fill_flagged_not_full():
    leg = arb_scanner.ArbLeg("kalshi", "K1", "yes", 0.45, 500, 10)
    out = executor._normalize_kalshi(
        {"order": {"status": "executed", "fill_count": 3, "avg_fill_price": 0.45}}, leg)
    assert out["filled"] is True
    assert out["status"] == "partial"
    assert out["fill_size"] == 3


async def test_execute_is_idempotent_on_open_position(monkeypatch):
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    arb = _arb_kf()
    first = await executor.execute_arb(arb, "VALIDATED", _pair(),
                                       kalshi_client=FakeKalshi(), forecastex_client=FakeForecastEx())
    assert first["placed"] is True
    # Re-firing the SAME arb (same dedup_key) while its position is open must be blocked,
    # not open a duplicate position (autonomous edge-bump / restart re-fire).
    second = await executor.execute_arb(arb, "VALIDATED", _pair(),
                                        kalshi_client=FakeKalshi(), forecastex_client=FakeForecastEx())
    assert second["placed"] is False
    assert any("already open" in r for r in second["reasons"])
    with database.connect() as c:
        n = c.execute("SELECT COUNT(*) FROM positions WHERE arb_dedup_key = ?",
                      (arb.dedup_key,)).fetchone()[0]
    assert n == 1


async def test_execute_atomic_guard_blocks_race_past_stale_check(monkeypatch):
    # R52 regression: open_position_exists() is a SELECT-then-INSERT check, not atomic —
    # a stale Discord approval click can race the autonomous scan loop's approval_handler
    # and both pass that check before either inserts. Simulate the exact race by forcing
    # the check to (falsely) report "no open position" while a concurrent call has
    # already inserted one for this dedup_key. The partial UNIQUE index
    # (idx_pos_dedup_open_unique) must still reject the second INSERT so we never place
    # duplicate orders for the same arb.
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    monkeypatch.setattr(database, "open_position_exists", lambda key: False)
    arb = _arb_kf()
    database.insert_position(arb_dedup_key=arb.dedup_key, canonical_event=arb.canonical_event,
                             tax_bucket=arb.tax_bucket, status="open")
    fk, ff = FakeKalshi(), FakeForecastEx()
    out = await executor.execute_arb(arb, "VALIDATED", _pair(),
                                     kalshi_client=fk, forecastex_client=ff)
    assert out["placed"] is False
    assert any("already open" in r for r in out["reasons"])
    assert fk.calls == [] and ff.calls == []  # no order was placed on the losing side
    with database.connect() as c:
        n = c.execute("SELECT COUNT(*) FROM positions WHERE arb_dedup_key = ?",
                      (arb.dedup_key,)).fetchone()[0]
    assert n == 1  # still just the pre-existing row; the race did not duplicate it


async def test_revalidate_aborts_when_edge_collapses_before_placement(monkeypatch):
    # R11: K1 YES re-fetches to 0.60 (was 0.45) -> fresh cost 1.10 -> negative edge ->
    # the pre-execution re-look DISPROVES it and nothing is placed.
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    fk = FakeKalshi(ob=_FakeOB(yes=(0.60, 500), no=(0.40, 500)))
    ff = FakeForecastEx(ob=_FakeOB(no=(0.50, 500)))
    out = await executor.execute_arb(_arb_kf(), "VALIDATED", _pair(),
                                     kalshi_client=fk, forecastex_client=ff)
    assert out["placed"] is False
    assert any("disproved" in r for r in out["reasons"])
    assert fk.calls == [] and ff.calls == []  # no orders placed


async def test_unknown_leg_status_escalates_to_manual(monkeypatch):
    # R13: a ForecastEx leg returning 'unknown' (cancel unconfirmed) must NOT be treated as
    # a clean no-fill — the executor escalates to manual review (possible open position).
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    monkeypatch.setattr(executor, "_alert", _noalert)
    ff = FakeForecastEx(place_status="unknown")   # placed first (rejection-prone order)
    fk = FakeKalshi()
    out = await executor.execute_arb(_arb_kf(), "VALIDATED", _pair(),
                                     kalshi_client=fk, forecastex_client=ff)
    assert out["placed"] is False
    assert out["failure_mode"] == 4
    assert any("unknown" in r for r in out["reasons"])
    assert fk.calls == []  # kalshi leg never attempted after the unknown forecastex leg


async def test_bailout_reports_realized_loss_for_daily_stop(monkeypatch):
    # The autonomous daily-loss kill-switch only works if executor surfaces the bailout
    # unwind loss as realized_pnl. entry 0.50, sell into 0.40, 100 ct -> -$10.
    monkeypatch.setattr(executor, "_alert", _noalert)
    held = executor.LegOutcome("kalshi", "K1", "yes", 0.50, 100, status="filled",
                               fill_price=0.50, fill_size=100)
    fk = FakeKalshi(ob=_FakeOB(no=(0.60, 500)))
    out = await executor._bailout(1, _arb_kf(), {"kalshi": fk}, [held], [held])
    assert out["realized_pnl"] == pytest.approx(-10.0)


def test_sell_price_uses_binary_identity():
    ob = _FakeOB(yes=(0.55, 10), no=(0.60, 10))
    assert executor._sell_price(ob, "yes") == 1.0 - 0.60
    assert executor._sell_price(ob, "no") == 1.0 - 0.55
    assert executor._sell_price(_FakeOB(), "yes") is None


def test_preflight_blocks_when_approved_max_is_zero(monkeypatch):
    # A malformed/unset approved_for_max_position parses to 0.0. That must BLOCK execution
    # (0 = not approved), never bypass the cap. Regression for the `> max > 0` chain that
    # silently skipped the check when max was 0 -> unlimited stake.
    monkeypatch.setattr(config, "EXECUTION_ENABLED", True)
    pair = event_matcher.ApprovedPair(
        pair_id="z", canonical_event="evt", platform_a="kalshi", platform_a_market_id="K1",
        platform_b="polymarket", platform_b_market_id="X1", approved_for_max_position=0.0,
        revalidate_after=None)
    res = executor.preflight_check(_arb(), "VALIDATED", pair=pair)
    assert not res.ok
    assert any("approved max" in r for r in res.reasons)


class _RaisingClient:
    def __init__(self, exc):
        self._exc = exc

    async def place_order(self, **kw):
        raise self._exc


def _kleg(platform="kalshi"):
    return SimpleNamespace(platform=platform, market_id="K1", side="yes",
                           price=0.45, contracts=10)


def _http_status_error(code):
    req = httpx.Request("POST", "https://api.test/orders")
    return httpx.HTTPStatusError(str(code), request=req,
                                 response=httpx.Response(code, request=req))


async def test_kalshi_lost_response_escalates_to_unknown_not_clean_abort():
    """A Kalshi write that MAY have matched (timeout after send, lost response, 5xx)
    must surface as 'unknown' so _run_execution takes the R13 manual-review path —
    booking it as a clean no-fill would assert zero exposure on a possibly-live FOK."""
    for exc in (httpx.ReadTimeout("read timed out"),
                httpx.RemoteProtocolError("connection lost mid-response"),
                _http_status_error(500)):
        out = await executor._place_one(_kleg(), _RaisingClient(exc))
        assert out.status == "unknown", exc


async def test_kalshi_definitive_rejection_stays_clean_abort():
    """Provably-zero-exposure failures keep the clean-abort path: the request never
    reached the venue (connect phase) or the venue refused it (4xx)."""
    for exc in (httpx.ConnectError("connection refused"),
                httpx.ConnectTimeout("connect timed out"),
                _http_status_error(400)):
        out = await executor._place_one(_kleg(), _RaisingClient(exc))
        assert out.status == "error", exc


async def test_forecastex_raise_keeps_error_status():
    # ForecastEx handles its own ambiguity INSIDE place_order (grace window ->
    # 'unknown' status in the response); an exception escaping it is pre-send.
    out = await executor._place_one(_kleg(platform="forecastex"),
                                    _RaisingClient(httpx.ReadTimeout("t")))
    assert out.status == "error"


def test_realized_edge_from_fills_is_positive():
    outs = [
        executor.LegOutcome("kalshi", "K1", "yes", 0.45, 100, status="filled", fill_price=0.45, fill_size=100),
        executor.LegOutcome("forecastex", "F1", "no", 0.50, 100, status="filled", fill_price=0.50, fill_size=100),
    ]
    edge = executor._realized_edge(outs)
    assert edge > 0.03  # ~3.4% after the single kalshi fee leg


def test_realized_edge_missing_fill_price_not_treated_as_free():
    # Venue omitted avgFillPrice on a filled leg: the leg must cost its FOK
    # limit price (worst-case bound), never $0 — a free leg inflates the edge.
    priced = [
        executor.LegOutcome("kalshi", "K1", "yes", 0.45, 100, status="filled", fill_price=0.45, fill_size=100),
        executor.LegOutcome("forecastex", "F1", "no", 0.50, 100, status="filled", fill_price=0.50, fill_size=100),
    ]
    unpriced = [
        executor.LegOutcome("kalshi", "K1", "yes", 0.45, 100, status="filled", fill_price=0.45, fill_size=100),
        executor.LegOutcome("forecastex", "F1", "no", 0.50, 100, status="filled", fill_price=None, fill_size=100),
    ]
    assert executor._realized_edge(unpriced) == pytest.approx(executor._realized_edge(priced))
