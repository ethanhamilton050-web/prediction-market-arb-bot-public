"""Settlement reconciliation — the back half of a position's life.

research/hedge-bailout.md "Position monitoring after fill" step 4: when both legs
settle, compute realized P&L per leg + total, write the tax ledger, flip the
position to `settled`, and emit `[ARB SETTLED]`.

Binary contract settlement is simple: a contract BOUGHT at `fill_price` for
`fill_size` contracts pays **$1 per contract if its side wins, else $0**. So per
leg:
    proceeds   = fill_size * (1 if that side won else 0)
    cost_basis = fill_size * fill_price
    gain_loss  = proceeds - cost_basis

For a correctly hedged arb exactly one leg wins, so the total gain_loss equals the
locked edge in dollars (minus fees, which the ledger tracks per platform/form).

This module is the reconciliation logic; WIRING it to live settlement feeds
(Kalshi market_lifecycle_v2 WS, ForecastEx position updates) is the remaining live
step — those feeds just call settle_position() with the resolved winning sides.
"""
from __future__ import annotations

from datetime import UTC, datetime

import database
import tax_ledger


def _now() -> str:
    return datetime.now(UTC).isoformat()


def leg_pnl(leg, won: bool) -> dict:
    """Realized P&L for one settled leg, in INTEGER CENTS (with dollar views for display).

    Money is carried as cents so the per-leg ledger rows sum exactly to the position total
    (R18). A bought contract pays $1 (100c) per contract if its side wins, else $0; cost is
    fill_price * fill_size. `leg` is a sqlite3.Row / dict.
    """
    fill_price = leg["fill_price"]
    fill_size = leg["fill_size"] or 0.0
    if fill_price is None or fill_size <= 0:
        return {"proceeds": 0.0, "cost_basis": 0.0, "gain_loss": 0.0,
                "proceeds_cents": 0, "cost_basis_cents": 0}
    cost_basis_cents = round(fill_price * 100 * fill_size)
    proceeds_cents = round(100 * fill_size) if won else 0
    return {"proceeds": proceeds_cents / 100, "cost_basis": cost_basis_cents / 100,
            "gain_loss": (proceeds_cents - cost_basis_cents) / 100,
            "proceeds_cents": proceeds_cents, "cost_basis_cents": cost_basis_cents}


def _leg_won(leg, winning_sides: dict[str, str]) -> bool:
    """Did this leg win? `winning_sides` carries the REAL market resolution (call=yes /
    put=no), keyed by the leg's market_id. A ForecastEx 'flip' leg (a 'Below X' pair, '@F'
    in its market_id) records its side in the FLIPPED Yes/No frame, so the real resolution
    must be inverted before comparing — otherwise a flipped leg that actually won is scored
    as lost, corrupting realized P&L and the tax ledger (R14)."""
    win_side = winning_sides.get(leg["market_id"])
    if win_side is None:
        return False
    if leg["platform"] == "forecastex":
        from forecastex_api import parse_fx_market_id
        _sym, _strike, _month, flip = parse_fx_market_id(leg["market_id"])
        if flip:
            win_side = "no" if win_side == "yes" else "yes"
    return win_side == leg["side"]


async def settle_position(position_id: int, winning_sides: dict[str, str], *,
                          alert: bool = True) -> dict:
    """Settle one position. `winning_sides` maps market_id -> 'yes'|'no', the side that
    resolved true in the REAL market frame (for ForecastEx: call=yes, put=no — NOT the
    flipped recorded frame; flip legs are inverted internally). Writes a tax-ledger row
    per filled leg, updates the position, and (optionally) fires [ARB SETTLED].
    """
    pos = _get_position(position_id)
    if pos is None:
        return {"settled": False, "error": f"position {position_id} not found"}

    legs = database.legs_for_position(position_id)
    filled = [leg for leg in legs if leg["status"] == "filled"]
    if not filled:
        database.update_position(position_id, status="settled", realized_edge=0.0, closed_at=_now())
        return {"settled": True, "position_id": position_id, "realized_pnl": 0.0,
                "realized_edge": 0.0, "legs": 0, "note": "no filled legs"}

    total_cost_cents = total_proceeds_cents = 0
    disposed = _now()
    for leg in filled:
        won = _leg_won(leg, winning_sides)
        pnl = leg_pnl(leg, won)
        total_cost_cents += pnl["cost_basis_cents"]
        total_proceeds_cents += pnl["proceeds_cents"]
        fp = leg["fill_price"]
        fs = leg["fill_size"] or 0.0
        price_txt = f"{fp:.3f}" if fp is not None else "n/a"
        tax_ledger.record_leg(
            position_id=position_id, leg_id=leg["id"], platform=leg["platform"],
            tax_bucket=pos["tax_bucket"],
            description=f"{pos['canonical_event']} — {leg['platform']}/{leg['side']} "
                        f"{fs:.0f}ct @ {price_txt} "
                        f"({'WON' if won else 'lost'})",
            proceeds_cents=pnl["proceeds_cents"], cost_basis_cents=pnl["cost_basis_cents"],
            acquired_at=leg["placed_at"], disposed_at=disposed,
        )

    # Position realized P&L is the SUM of the same integer cents written per leg, so the
    # ledger always reconciles to it exactly (R18).
    realized_pnl = (total_proceeds_cents - total_cost_cents) / 100
    realized_edge = realized_pnl / (total_cost_cents / 100) if total_cost_cents > 0 else 0.0
    database.update_position(position_id, status="settled", realized_edge=realized_edge,
                            closed_at=disposed)

    if alert:
        await _alert_settled(pos, realized_pnl, realized_edge)

    return {"settled": True, "position_id": position_id, "realized_pnl": realized_pnl,
            "realized_edge": realized_edge, "legs": len(filled),
            "total_cost": total_cost_cents / 100, "total_proceeds": total_proceeds_cents / 100}


def _get_position(position_id: int):
    with database.connect() as conn:
        return conn.execute("SELECT * FROM positions WHERE id = ?", (position_id,)).fetchone()


async def _alert_settled(pos, realized_pnl: float, realized_edge: float) -> None:
    try:
        import discord_alerter
        sign = "+" if realized_pnl >= 0 else ""
        await discord_alerter.send(
            "settled", "[ARB SETTLED]",
            f"{pos['canonical_event']} settled.\n"
            f"Realized P&L: {sign}${realized_pnl:,.2f}  (edge {realized_edge*100:.2f}%)\n"
            f"Expected edge was {(pos['expected_edge'] or 0)*100:.2f}%.",
        )
    except Exception:  # noqa: BLE001 — alerting must never block reconciliation
        pass
