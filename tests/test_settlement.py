from datetime import UTC, datetime

import database
import settlement


def _open_position_with_legs(k_price=0.45, fx_price=0.50, contracts=100):
    database.init_db()
    pid = database.insert_position(
        pair_id="kf-1", canonical_event="evt", tax_bucket="single_bucket",
        status="open", expected_edge=0.05)
    database.insert_leg(position_id=pid, platform="kalshi", market_id="K1", side="yes",
                        fill_price=k_price, fill_size=contracts, status="filled")
    database.insert_leg(position_id=pid, platform="forecastex", market_id="F1", side="no",
                        fill_price=fx_price, fill_size=contracts, status="filled")
    return pid


def test_leg_pnl_winner_and_loser():
    win = settlement.leg_pnl({"fill_price": 0.45, "fill_size": 100}, won=True)
    assert win["proceeds"] == 100.0 and win["cost_basis"] == 45.0 and win["gain_loss"] == 55.0
    lose = settlement.leg_pnl({"fill_price": 0.50, "fill_size": 100}, won=False)
    assert lose["proceeds"] == 0.0 and lose["gain_loss"] == -50.0


async def test_settle_position_writes_ledger_and_pnl():
    pid = _open_position_with_legs()
    # Event resolves "yes" on both markets: Kalshi yes wins, ForecastEx no loses.
    out = await settlement.settle_position(pid, {"K1": "yes", "F1": "yes"}, alert=False)
    assert out["settled"] is True
    assert out["realized_pnl"] == 5.0                  # 100 payout - 95 cost
    assert abs(out["realized_edge"] - (5.0 / 95.0)) < 1e-9

    with database.connect() as c:
        pos = c.execute("SELECT status, realized_edge FROM positions WHERE id=?", (pid,)).fetchone()
    assert pos["status"] == "settled"

    year = datetime.now(UTC).year
    rows = database.tax_rows_for_year(year)
    mine = [r for r in rows if r["position_id"] == pid]
    assert len(mine) == 2
    assert sum(r["gain_loss_cents"] for r in mine) == 500   # +$5.00 net


async def test_settle_position_handles_filled_leg_with_null_fill_price():
    # A ForecastEx leg can be status='filled' yet have fill_price=NULL (avgFillPrice
    # came back falsy). The description f-string must not crash on {None:.3f}.
    database.init_db()
    pid = database.insert_position(
        pair_id="kf-1", canonical_event="evt", tax_bucket="single_bucket",
        status="open", expected_edge=0.05)
    database.insert_leg(position_id=pid, platform="kalshi", market_id="K1", side="yes",
                        fill_price=0.45, fill_size=100, status="filled")
    database.insert_leg(position_id=pid, platform="forecastex", market_id="F1", side="no",
                        fill_price=None, fill_size=100, status="filled")
    out = await settlement.settle_position(pid, {"K1": "yes", "F1": "yes"}, alert=False)
    assert out["settled"] is True
    # The NULL-priced leg contributes no cost basis (leg_pnl guards it), so P&L is the
    # Kalshi leg alone: 100 payout - 45 cost = +$55.
    assert out["realized_pnl"] == 55.0


def test_leg_won_inverts_flipped_forecastex_leg():
    # R14: a flip FX leg ('@F') records its side in the FLIPPED frame. winning_sides is the
    # REAL resolution, so it must be inverted before comparing.
    flip_no = {"platform": "forecastex", "market_id": "CPIY@3.0@0826@F", "side": "no"}
    assert settlement._leg_won(flip_no, {"CPIY@3.0@0826@F": "yes"}) is True   # real yes -> flipped no wins
    flip_yes = {"platform": "forecastex", "market_id": "CPIY@3.0@0826@F", "side": "yes"}
    assert settlement._leg_won(flip_yes, {"CPIY@3.0@0826@F": "yes"}) is False
    # Non-flip legs compare directly (no inversion).
    assert settlement._leg_won({"platform": "kalshi", "market_id": "K1", "side": "yes"},
                               {"K1": "yes"}) is True
    assert settlement._leg_won({"platform": "forecastex", "market_id": "CPIY@3.0@0826", "side": "yes"},
                               {"CPIY@3.0@0826": "yes"}) is True


async def test_settle_ledger_reconciles_to_position_pnl_exactly():
    # R18: the sum of per-leg ledger cents must equal the position realized P&L exactly,
    # even with awkwardly-rounding prices.
    database.init_db()
    pid = database.insert_position(canonical_event="evt", tax_bucket="single_bucket", status="open")
    database.insert_leg(position_id=pid, platform="kalshi", market_id="K1", side="yes",
                        fill_price=0.575, fill_size=100, status="filled")
    database.insert_leg(position_id=pid, platform="forecastex", market_id="F1", side="no",
                        fill_price=0.445, fill_size=100, status="filled")
    out = await settlement.settle_position(pid, {"K1": "yes", "F1": "yes"}, alert=False)
    year = datetime.now(UTC).year
    mine = [r for r in database.tax_rows_for_year(year) if r["position_id"] == pid]
    assert round(out["realized_pnl"] * 100) == sum(r["gain_loss_cents"] for r in mine)


async def test_settle_position_handles_no_filled_legs():
    database.init_db()
    pid = database.insert_position(canonical_event="empty", tax_bucket="single_bucket",
                                  status="open")
    out = await settlement.settle_position(pid, {}, alert=False)
    assert out["settled"] is True
    assert out["realized_pnl"] == 0.0
