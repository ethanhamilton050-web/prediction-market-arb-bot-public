import database
import reporting


def _seed():
    database.init_db()
    # wipe so counts are deterministic regardless of test order
    with database.connect() as c:
        # children before parents (FK constraints are ON)
        for t in ("tax_ledger", "arb_legs", "approvals", "positions", "arbs"):
            c.execute(f"DELETE FROM {t}")

    database.insert_arb(canonical_event="e1", tax_bucket="single_bucket", validated=1,
                        gross_edge=0.05, net_edge=0.04, total_stake=50, legs_json="[]")
    database.insert_arb(canonical_event="e2", tax_bucket="single_bucket", validated=0,
                        gross_edge=0.02, net_edge=0.01, total_stake=50, legs_json="[]")

    p1 = database.insert_position(canonical_event="e1", tax_bucket="single_bucket",
                                  status="settled", failure_mode=1, expected_edge=0.04,
                                  realized_edge=0.035)
    database.insert_position(canonical_event="e2", tax_bucket="single_bucket",
                             status="unhedged", failure_mode=4, bailout_invoked=1,
                             bailout_playbook="B-fx", expected_edge=0.05)

    database.insert_leg(position_id=p1, platform="kalshi", market_id="K1", side="yes",
                        fill_price=0.46, intended_price=0.45, slippage=0.01,
                        fill_size=100, status="filled")
    database.insert_leg(position_id=p1, platform="forecastex", market_id="F1", side="no",
                        fill_price=0.50, intended_price=0.50, slippage=0.0,
                        fill_size=100, status="filled")

    database.record_approval(canonical_event="e1", decision="approved", mode="manual")
    database.record_approval(canonical_event="e2", decision="rejected", mode="manual")
    database.record_approval(canonical_event="e3", decision="auto_approved", mode="autonomous")

    database.insert_tax_row(position_id=p1, platform="kalshi", tax_bucket="single_bucket",
                            tax_form="6781", proceeds_cents=10000, cost_basis_cents=4600,
                            gain_loss_cents=5400, tax_year=2026)
    database.insert_tax_row(position_id=p1, platform="forecastex", tax_bucket="single_bucket",
                            tax_form="6781", proceeds_cents=0, cost_basis_cents=5000,
                            gain_loss_cents=-5000, tax_year=2026)


def test_detection_stats():
    _seed()
    d = reporting.detection_stats()
    assert d["detected"] == 2 and d["validated"] == 1


def test_failure_modes_and_bailouts():
    _seed()
    fm = reporting.failure_mode_distribution()
    assert fm[1]["count"] == 1 and fm[4]["label"] == "kalshi_filled_hedge_rejected"
    b = reporting.bailout_stats()
    assert b["bailouts"] == 1 and b["unhedged"] == 1 and b["by_playbook"]["B-fx"] == 1


def test_slippage_and_edge():
    _seed()
    s = reporting.slippage_stats()
    assert s["legs"] == 2
    assert abs(s["mean_abs"] - 0.005) < 1e-9
    e = reporting.edge_realized_vs_expected()
    assert e["positions"] == 1
    assert abs(e["mean_drag"] - (0.04 - 0.035)) < 1e-9


def test_measurement_window_excludes_old_rows():
    _seed()
    # Backdate e1's arb 60 days; a 30-day window must drop it, all-time must keep it (R24).
    with database.connect() as c:
        c.execute("UPDATE arbs SET detected_at = datetime('now','-60 days') WHERE canonical_event='e1'")
    rep = reporting.measurement_window_report(window_days=30)
    assert rep["detection"]["detected"] == 1          # only the fresh e2 arb
    assert reporting.detection_stats()["detected"] == 2  # all-time sees both


def test_approvals_and_pnl():
    _seed()
    a = reporting.approval_stats()
    assert a["approved"] == 1 and a["rejected"] == 1 and a["auto_approved"] == 1
    p = reporting.pnl_summary(2026)
    assert abs(p["total_pnl"] - 4.0) < 1e-9        # +$54.00 - $50.00
    assert p["by_form"]["6781"]["legs"] == 2
