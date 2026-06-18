"""Measurement-window reporting.

research/hedge-bailout.md: "After 30 days the bot answers: actual failure-mode
distribution vs expected, mean slippage per pair, mean realized vs expected edge,
total bailout cost per arb." This module computes those from the DB tables the
executor / settlement / approval layers already write. Pure reads; no network.

Used by dashboard.py and the /pnl, /positions, /approvals Discord commands.
"""
from __future__ import annotations

import database


def _rows(sql: str, params: tuple = ()) -> list:
    with database.connect() as conn:
        return conn.execute(sql, params).fetchall()


def detection_stats() -> dict:
    """How many arbs detected, how many validated, mean net edge."""
    r = _rows("""
        SELECT COUNT(*) AS n, SUM(validated) AS n_validated, AVG(net_edge) AS avg_net
        FROM arbs
    """)[0]
    return {"detected": r["n"] or 0, "validated": r["n_validated"] or 0,
            "avg_net_edge": r["avg_net"] or 0.0}


def failure_mode_distribution() -> dict:
    """Count of closed/open positions by failure mode (1-7), with human labels."""
    rows = _rows("SELECT failure_mode, COUNT(*) AS n FROM positions "
                 "WHERE failure_mode IS NOT NULL GROUP BY failure_mode")
    out = {}
    for r in rows:
        mode = r["failure_mode"]
        out[mode] = {"label": database.FAILURE_MODES.get(mode, f"mode_{mode}"), "count": r["n"]}
    return out


def slippage_stats() -> dict:
    """Mean/max absolute slippage across filled legs, overall and per platform."""
    rows = _rows("SELECT platform, slippage FROM arb_legs "
                 "WHERE slippage IS NOT NULL AND status = 'filled'")
    if not rows:
        return {"legs": 0, "mean_abs": 0.0, "max_abs": 0.0, "by_platform": {}}
    by_plat: dict[str, list[float]] = {}
    for r in rows:
        by_plat.setdefault(r["platform"], []).append(abs(r["slippage"]))
    allslip = [abs(r["slippage"]) for r in rows]
    return {
        "legs": len(allslip),
        "mean_abs": sum(allslip) / len(allslip),
        "max_abs": max(allslip),
        "by_platform": {p: {"legs": len(v), "mean_abs": sum(v) / len(v)} for p, v in by_plat.items()},
    }


def edge_realized_vs_expected() -> dict:
    """Mean expected vs realized edge for positions that have a realized number."""
    rows = _rows("SELECT expected_edge, realized_edge FROM positions "
                 "WHERE realized_edge IS NOT NULL")
    if not rows:
        return {"positions": 0, "mean_expected": 0.0, "mean_realized": 0.0, "mean_drag": 0.0}
    exp = [r["expected_edge"] or 0.0 for r in rows]
    rea = [r["realized_edge"] or 0.0 for r in rows]
    me, mr = sum(exp) / len(exp), sum(rea) / len(rea)
    return {"positions": len(rows), "mean_expected": me, "mean_realized": mr, "mean_drag": me - mr}


def bailout_stats() -> dict:
    """How often bailout fired, by playbook, and how many ended unhedged."""
    total = _rows("SELECT COUNT(*) AS n FROM positions WHERE bailout_invoked = 1")[0]["n"] or 0
    by_pb = _rows("SELECT bailout_playbook AS pb, COUNT(*) AS n FROM positions "
                  "WHERE bailout_invoked = 1 GROUP BY bailout_playbook")
    unhedged = _rows("SELECT COUNT(*) AS n FROM positions WHERE status = 'unhedged'")[0]["n"] or 0
    return {"bailouts": total, "unhedged": unhedged,
            "by_playbook": {(r["pb"] or "?"): r["n"] for r in by_pb}}


def approval_stats() -> dict:
    """Decision counts from the human-in-the-loop / autonomous approval audit."""
    rows = _rows("SELECT decision, COUNT(*) AS n FROM approvals GROUP BY decision")
    return {r["decision"]: r["n"] for r in rows}


def pnl_summary(tax_year: int | None = None) -> dict:
    """Realized P&L from the tax ledger, total and per IRS form."""
    where = "WHERE tax_year = ?" if tax_year else ""
    params = (tax_year,) if tax_year else ()
    rows = _rows(f"SELECT tax_form, SUM(gain_loss_cents) AS gl, COUNT(*) AS legs "
                 f"FROM tax_ledger {where} GROUP BY tax_form", params)
    by_form = {r["tax_form"]: {"gain_loss": (r["gl"] or 0) / 100.0, "legs": r["legs"]} for r in rows}
    total = sum(v["gain_loss"] for v in by_form.values())
    return {"total_pnl": total, "by_form": by_form, "tax_year": tax_year}


def measurement_window_report(tax_year: int | None = None) -> dict:
    """One call that assembles the whole picture for the dashboard / a daily digest."""
    return {
        "detection": detection_stats(),
        "failure_modes": failure_mode_distribution(),
        "slippage": slippage_stats(),
        "edge": edge_realized_vs_expected(),
        "bailouts": bailout_stats(),
        "approvals": approval_stats(),
        "pnl": pnl_summary(tax_year),
    }
