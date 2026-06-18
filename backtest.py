"""Detection + execution simulator (Phase-1 "run the decision tree in simulation").

research/hedge-bailout.md phase rollout step 1: "log would-be arbs, run placement
decision tree in simulation, predict failure mode. No real money." This harness
replays snapshot rows through the REAL detect -> gate path, then a SIMULATED
execution that models depth-limited fills and slippage and classifies the failure
mode exactly the way executor._run_execution would — without venue clients, the
DB, or config.EXECUTION_ENABLED.

Use it to sanity-check the strategy on seed data or on the snapshots already in the
DB before wiring live credentials.

    py backtest.py             # replay snapshots from data/predmarket.db
    py backtest.py --seed      # replay the seed_sample.py scenario instead
"""
from __future__ import annotations

import argparse

import arb_scanner
import event_matcher
import executor
import fees

# Simulation model knobs (deterministic — no randomness, so results are reproducible).
DEFAULT_SLIP_PER_DEPTH = 0.02   # price drift = this * (contracts / visible_size)
REJECT_OVER_DEPTH = True        # a leg wanting more than its visible size is rejected


def simulate_leg(leg, *, slip_per_depth: float = DEFAULT_SLIP_PER_DEPTH) -> dict:
    """Model one leg's fill. Rejects if it wants more than visible depth; otherwise
    fills with slippage proportional to how much of the book it eats."""
    if REJECT_OVER_DEPTH and leg.size and leg.contracts > leg.size:
        return {"platform": leg.platform, "side": leg.side, "filled": False,
                "fill_price": None, "fill_size": 0.0, "intended_price": leg.price}
    depth_frac = (leg.contracts / leg.size) if leg.size else 0.0
    fill_price = leg.price + slip_per_depth * depth_frac
    return {"platform": leg.platform, "side": leg.side, "filled": True,
            "fill_price": fill_price, "fill_size": leg.contracts, "intended_price": leg.price}


def _realized_edge(legs: list[dict]) -> float:
    fee_legs = [{"platform": le["platform"], "contracts": le["fill_size"], "price": le["fill_price"]}
                for le in legs if le["filled"]]
    if not fee_legs:
        return 0.0
    stake = sum(le["price"] * le["contracts"] for le in fee_legs)
    contracts = min(le["contracts"] for le in fee_legs)
    return fees.net_edge(fee_legs, stake, contracts * 1.0) if stake > 0 else 0.0


def simulate_execution(arb, *, slip_per_depth: float = DEFAULT_SLIP_PER_DEPTH) -> dict:
    """Predict the outcome of executing `arb`, mirroring executor's branch logic.

    Returns {placed, failure_mode, realized_edge, legs}. Failure modes match
    database.FAILURE_MODES: 1 clean, 2 slippage, 3 clean-abort, 4 bailout.
    """
    ordered = executor.order_legs(arb)
    placed: list[dict] = []
    filled: list[dict] = []
    for leg in ordered:
        sim = simulate_leg(leg, slip_per_depth=slip_per_depth)
        placed.append(sim)
        if sim["filled"]:
            filled.append(sim)
            continue
        if not filled:
            return {"placed": False, "failure_mode": 3, "realized_edge": 0.0, "legs": placed}
        return {"placed": True, "failure_mode": 4, "realized_edge": 0.0, "legs": placed}

    realized = _realized_edge(filled)
    slipped = any(abs(le["fill_price"] - le["intended_price"]) > 1e-9 for le in filled)
    return {"placed": True, "failure_mode": 2 if slipped else 1,
            "realized_edge": realized, "legs": placed}


def run_backtest(rows, *, approved=None, slip_per_depth: float = DEFAULT_SLIP_PER_DEPTH) -> dict:
    """Replay snapshot rows -> detect -> gate -> simulate. Returns an aggregate report."""
    approved = approved if approved is not None else event_matcher.load_approved_pairs()
    arbs = arb_scanner.scan_snapshots(rows)

    report = {
        "detected": len(arbs), "validated": 0, "would_execute": 0,
        "failure_modes": {}, "predicted_pnl": 0.0, "details": [],
    }
    for arb in arbs:
        verdict, pair = event_matcher.gate(arb.legs, approved)
        entry = {"event": arb.canonical_event, "net_edge": arb.net_edge, "verdict": verdict}
        if verdict != event_matcher.VALIDATED:
            entry["simulated"] = None
            report["details"].append(entry)
            continue
        report["validated"] += 1
        sim = simulate_execution(arb, slip_per_depth=slip_per_depth)
        entry["simulated"] = sim
        mode = sim["failure_mode"]
        report["failure_modes"][mode] = report["failure_modes"].get(mode, 0) + 1
        if sim["placed"]:
            report["would_execute"] += 1
            # predicted dollar pnl ~ realized_edge * stake actually filled
            stake = sum(le["fill_price"] * le["fill_size"] for le in sim["legs"] if le["filled"])
            report["predicted_pnl"] += sim["realized_edge"] * stake
        report["details"].append(entry)
    return report


def _format(report: dict) -> str:
    import database
    lines = [
        "=== Backtest / simulation report ===",
        f"detected arbs:     {report['detected']}",
        f"validated (gated): {report['validated']}",
        f"would execute:     {report['would_execute']}",
        f"predicted P&L:     ${report['predicted_pnl']:,.2f}",
        "failure-mode breakdown:",
    ]
    for mode, n in sorted(report["failure_modes"].items()):
        lines.append(f"  {mode} {database.FAILURE_MODES.get(mode, '?'):<26} {n}")
    if not report["failure_modes"]:
        lines.append("  (none — no validated arbs simulated; add an approved-pair record)")
    return "\n".join(lines)


def main() -> None:
    import database
    p = argparse.ArgumentParser(description="Replay snapshots through detect->gate->simulated execute")
    p.add_argument("--seed", action="store_true", help="use the seed_sample.py scenario")
    p.add_argument("--slip", type=float, default=DEFAULT_SLIP_PER_DEPTH)
    args = p.parse_args()

    database.init_db()
    if args.seed:
        import seed_sample
        seed_sample.seed()
    rows = database.latest_snapshots()
    print(_format(run_backtest(rows, slip_per_depth=args.slip)))


if __name__ == "__main__":
    main()
