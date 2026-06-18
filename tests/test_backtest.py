import arb_scanner
import backtest
import event_matcher


def _arb(contracts=100, k_size=500, fx_size=500):
    legs = [
        arb_scanner.ArbLeg("kalshi", "K1", "yes", 0.45, k_size, contracts),
        arb_scanner.ArbLeg("forecastex", "F1", "no", 0.50, fx_size, contracts),
    ]
    return arb_scanner.BinaryArb(
        canonical_event="evt", legs=legs, gross_edge=0.05, net_edge=0.04,
        cost_per_pair=0.95, tax_bucket="single_bucket", total_stake=95.0,
        max_contracts=250, meets_floor=True, platforms=("forecastex", "kalshi"))


def test_simulate_leg_rejects_over_depth():
    leg = arb_scanner.ArbLeg("kalshi", "K1", "yes", 0.45, 50, 100)  # wants 100, depth 50
    assert backtest.simulate_leg(leg)["filled"] is False


def test_simulate_execution_success_with_slippage():
    sim = backtest.simulate_execution(_arb())
    assert sim["placed"] is True
    assert sim["failure_mode"] == 2          # depth-proportional slippage applied
    assert sim["realized_edge"] != 0.0


def test_simulate_execution_no_slippage_when_model_off():
    sim = backtest.simulate_execution(_arb(), slip_per_depth=0.0)
    assert sim["failure_mode"] == 1          # clean fill


def test_simulate_execution_clean_abort_on_first_leg():
    # forecastex placed first; starve its depth so it rejects before kalshi is touched
    arb = _arb(contracts=100, fx_size=10)
    sim = backtest.simulate_execution(arb)
    assert sim["placed"] is False
    assert sim["failure_mode"] == 3


def test_run_backtest_gates_and_simulates():
    rows = [
        {"platform": "kalshi", "market_id": "K1", "side": "yes", "best_price": 0.45,
         "best_size": 500, "canonical_event": "evt"},
        {"platform": "forecastex", "market_id": "F1", "side": "no", "best_price": 0.50,
         "best_size": 500, "canonical_event": "evt"},
    ]
    approved = {"kf-1": event_matcher.ApprovedPair(
        pair_id="kf-1", canonical_event="evt", platform_a="kalshi", platform_a_market_id="K1",
        platform_b="forecastex", platform_b_market_id="F1", approved_for_max_position=1000.0,
        revalidate_after=None, raw={})}
    report = backtest.run_backtest(rows, approved=approved)
    assert report["detected"] == 1
    assert report["validated"] == 1
    assert report["would_execute"] == 1


def test_run_backtest_unvalidated_without_approved_pair():
    rows = [
        {"platform": "kalshi", "market_id": "K1", "side": "yes", "best_price": 0.45,
         "best_size": 500, "canonical_event": "evt"},
        {"platform": "forecastex", "market_id": "F1", "side": "no", "best_price": 0.50,
         "best_size": 500, "canonical_event": "evt"},
    ]
    report = backtest.run_backtest(rows, approved={})
    assert report["detected"] == 1 and report["validated"] == 0 and report["would_execute"] == 0
