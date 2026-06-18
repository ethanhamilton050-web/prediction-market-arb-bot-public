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
    assert executor.choose_time_stop(("kalshi", "sportsbook"), futures=True) == 60
    assert executor.choose_time_stop(("kalshi", "forecastex")) == 15


def test_tif_selection():
    assert executor.tif_for_pair(("kalshi", "polymarket")) == "fill_or_kill"
    assert executor.tif_for_pair(("kalshi", "sportsbook")) == "immediate_or_cancel"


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
        revalidate_after=None, raw={})


class _FakeOB:
    def __init__(self, yes=None, no=None):
        self._yes, self._no = yes, no

    def best_yes_ask(self):
        return self._yes

    def best_no_ask(self):
        return self._no


class FakeKalshi:
    def __init__(self, *, fill=True, fill_price=None, ob=None):
        self.fill, self.fill_price, self.ob = fill, fill_price, ob
        self.calls, self.sells = [], []

    async def place_order(self, *, ticker, side, action, count, price_dollars, time_in_force):
        self.calls.append(dict(ticker=ticker, side=side, action=action, count=count,
                               price=price_dollars, tif=time_in_force))
        if action == "sell":
            self.sells.append(self.calls[-1])
            return {"order": {"order_id": "sell1", "status": "executed"}}
        if not self.fill:
            return {"order": {"order_id": "k", "status": "canceled"}}
        fp = self.fill_price if self.fill_price is not None else float(price_dollars)
        return {"order": {"order_id": "k", "status": "executed", "avg_fill_price": fp, "fill_count": count}}

    async def get_orderbook(self, market_id):
        return self.ob


class FakeForecastEx:
    def __init__(self, *, fill=True, fill_price=None):
        self.fill, self.fill_price = fill, fill_price
        self.calls = []

    async def place_order(self, *, symbol, side, count, limit_price, time_in_force):
        self.calls.append(dict(symbol=symbol, side=side, count=count, price=limit_price, tif=time_in_force))
        if not self.fill:
            return {"order_id": "f", "status": "rejected", "filled": False, "fill_size": 0.0, "fill_price": None}
        fp = self.fill_price if self.fill_price is not None else limit_price
        return {"order_id": "f", "status": "filled", "filled": True, "fill_price": fp, "fill_size": count}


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


def test_sell_price_uses_binary_identity():
    ob = _FakeOB(yes=(0.55, 10), no=(0.60, 10))
    assert executor._sell_price(ob, "yes") == 1.0 - 0.60
    assert executor._sell_price(ob, "no") == 1.0 - 0.55
    assert executor._sell_price(_FakeOB(), "yes") is None


def test_realized_edge_from_fills_is_positive():
    outs = [
        executor.LegOutcome("kalshi", "K1", "yes", 0.45, 100, status="filled", fill_price=0.45, fill_size=100),
        executor.LegOutcome("forecastex", "F1", "no", 0.50, 100, status="filled", fill_price=0.50, fill_size=100),
    ]
    edge = executor._realized_edge(outs)
    assert edge > 0.03  # ~3.4% after the single kalshi fee leg
