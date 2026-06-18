"""Read-only dry-run: prove the discovery -> strike-matched pairing pipeline on the host.

Run this ON THE WINDOWS HOST (where Kalshi prod reads AND the IBKR Gateway are
reachable) BEFORE flipping KALSHI_ENV=prod for the live bot. It:

  1. discovers Kalshi prod event ladders + builds the conservative pair plan,
  2. for each candidate, fetches the Kalshi bucket book (prod) and the ForecastEx
     leg AT THE MATCHED STRIKE (live Gateway),
  3. runs the SAME arb math the bot uses and prints what WOULD alert.

It sends NOTHING to Discord and places NO orders — pure verification. If the
candidates and edges look sane here, flipping the live bot to prod is safe; if the
ForecastEx strike legs come back empty/wrong, you'll see it here first instead of as
an alert storm.

    py verify_pairs.py            # top 25 candidates
    py verify_pairs.py --all      # every candidate
    py verify_pairs.py --limit 50
"""
from __future__ import annotations

import argparse
import asyncio

import arb_scanner
import discovery
import verifier


def _snap(platform, market_id, side, price, size, canon):
    return {"platform": platform, "market_id": market_id, "side": side,
            "best_price": price, "best_size": size, "canonical_event": canon}


async def main(limit: int | None) -> int:
    from forecastex_api import ForecastExClient
    from kalshi_api import KalshiClient

    async with KalshiClient(env="prod") as kc:
        # ForecastEx (IBKR) — host-only. Open it FIRST so we can enumerate the live
        # catalog and match Kalshi against every ForecastEx product (not just the
        # curated shortlist). If it can't connect, we fall back to the curated catalog
        # and still show the Kalshi side.
        fx = None
        try:
            fx = await ForecastExClient().__aenter__()
        except Exception as e:  # noqa: BLE001
            print(f"WARNING: ForecastEx Gateway unavailable ({type(e).__name__}: {e}); "
                  "showing Kalshi-only with the curated catalog — run on the host with "
                  "the Gateway up to verify pairs.")

        # Verify the SAME set the live bot will use (discovery.discover honors
        # KALSHI_DISCOVER_ALL and always includes the matchable series). resolve_catalog
        # returns the live-augmented ForecastEx catalog when FORECASTEX_AUTODISCOVER is on.
        catalog = await discovery.resolve_catalog(fx)
        events = await discovery.discover(kc, catalog=catalog)
        plan = discovery.build_pair_plan(events)
        print(f"{len(plan)} strike-matched candidate(s) from {len(events)} ladders.")
        if limit is not None:
            plan = plan[:limit]

        alerts = 0
        try:
            for c in plan:
                snaps = []
                k_ob = await kc.get_orderbook(c.kalshi_ticker)
                ky, kn = k_ob.best_yes_ask(), k_ob.best_no_ask()
                if ky:
                    snaps.append(_snap("kalshi", c.kalshi_ticker, "yes", ky[0], ky[1], c.canonical_event))
                if kn:
                    snaps.append(_snap("kalshi", c.kalshi_ticker, "no", kn[0], kn[1], c.canonical_event))

                fx_status = "skipped(no gateway)"
                if fx is not None:
                    from forecastex_api import fx_market_id
                    fx_ob = await fx.get_orderbook(c.forecastex_symbol,
                                                   strike=c.forecastex_strike,
                                                   month=c.forecastex_month)
                    fy, fn = fx_ob.best_yes_ask(), fx_ob.best_no_ask()
                    fx_id = fx_market_id(c.forecastex_symbol, c.forecastex_strike, c.forecastex_month)
                    if fy:
                        snaps.append(_snap("forecastex", fx_id, "yes", fy[0], fy[1], c.canonical_event))
                    if fn:
                        snaps.append(_snap("forecastex", fx_id, "no", fn[0], fn[1], c.canonical_event))
                    fx_status = "no strike/month match" if not (fy or fn) else "ok"

                arb = arb_scanner.find_binary_arb(snaps)
                if arb is not None:
                    legs = ", ".join(f"{leg.platform}/{leg.side}@{leg.price:.3f}" for leg in arb.legs)
                    # Apply the SAME math gate the live bot uses (verifier.evaluate_math)
                    # so the preflight shows what would ACTUALLY alert — not raw detector
                    # output. A big implied-prob disagreement (mismatched strike / stale
                    # $0.02 quote) is REJECTED here just as live.py would reject it, instead
                    # of looking like a fat free-money arb that mysteriously never fires.
                    math = verifier.evaluate_math(arb)
                    if math.ok:
                        alerts += 1
                        print(f"  ARB  {c.canonical_event[:38]:38} gross={arb.gross_edge:6.1%} "
                              f"net={arb.net_edge:6.1%} | {legs}")
                    else:
                        why = "; ".join(math.reasons) or "rejected by math gate"
                        print(f"  REJECT {c.canonical_event[:36]:36} gross={arb.gross_edge:6.1%} "
                              f"| {legs}  [{why}]")
                else:
                    print(f"  --   {c.canonical_event[:38]:38} (no cross-venue arb; forecastex={fx_status})")
        finally:
            if fx is not None:
                await fx.__aexit__(None, None, None)

    print(f"\n{alerts} candidate(s) would alert. If these look right, set KALSHI_ENV=prod "
          "in .env and restart the bot.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Read-only verification of discovered cross-venue pairs")
    ap.add_argument("--all", action="store_true", help="check every candidate (default: first 25)")
    ap.add_argument("--limit", type=int, default=25)
    args = ap.parse_args()
    raise SystemExit(asyncio.run(main(None if args.all else args.limit)))
