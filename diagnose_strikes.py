"""Side-by-side strike-ladder diagnostic for one Kalshi event vs its ForecastEx symbol.

Run ON THE WINDOWS HOST (Kalshi prod + IBKR Gateway reachable). Answers the question
the preflight raises but can't: when verify_pairs prints a fat "ARB ... 22%" on one
strike and "no strike match" on its neighbours, is that a REAL cross-venue spread or a
ladder-alignment / stale-quote artifact?

It prints, for every 'Above X' bucket in the Kalshi event:
  * the Kalshi YES/NO best asks at that strike,
  * whether ForecastEx lists that exact strike (and its YES/NO asks),
  * the implied P(YES) on each venue and their disagreement (== the gross edge),
  * the verifier's verdict (the SAME math gate live.py uses before alerting).
Then it dumps both full strike ladders so missing rungs are obvious at a glance.

    py diagnose_strikes.py                         # KXCPIYOY-26AUG vs CPIY
    py diagnose_strikes.py KXCPIYOY-26AUG CPIY
"""
from __future__ import annotations

import argparse
import asyncio

import arb_scanner
import discovery
import verifier


def _implied_yes(yes_ask, no_ask):
    """P(YES) from each leg, for the disagreement readout. None if a side is missing."""
    iy = yes_ask if yes_ask is not None else (1.0 - no_ask if no_ask is not None else None)
    return iy


async def main(event_ticker: str, fx_symbol: str) -> int:
    from forecastex_api import ForecastExClient
    from kalshi_api import KalshiClient

    series = discovery.series_of(event_ticker)
    month = discovery.forecastex_month_of(event_ticker)
    async with KalshiClient(env="prod") as kc:
        # Pull the series, keep just the requested event, group into a ladder.
        raw, cursor = [], None
        while True:
            page = await kc.list_markets(limit=1000, status="open",
                                         series_ticker=series, cursor=cursor)
            raw.extend(page.get("markets", []))
            cursor = page.get("cursor")
            if not cursor:
                break
        buckets = [m for m in raw if (m.get("event_ticker") or "") == event_ticker]
        events = discovery.group_by_event(buckets)
        if not events:
            print(f"No open markets found for event {event_ticker} (series {series}).")
            return 1
        ladder = events[0].buckets

        fx = None
        try:
            fx = await ForecastExClient().__aenter__()
        except Exception as e:  # noqa: BLE001
            print(f"WARNING: ForecastEx Gateway unavailable ({type(e).__name__}: {e}); "
                  "Kalshi-only — run on the host with the Gateway up.")

        fx_strikes = await fx.list_strikes(fx_symbol) if fx is not None else []
        fx_strike_set = set(fx_strikes)

        print(f"\n{event_ticker}  <->  ForecastEx {fx_symbol}"
              f"  (pinned reference month: {month or 'none (binary/undated)'})")
        print(f"  Kalshi buckets: {len(ladder)}   ForecastEx strikes listed: {len(fx_strikes)}\n")
        hdr = f"  {'strike':>7} {'K.yes':>6} {'K.no':>6} {'fx.yes':>6} {'fx.no':>6} {'disagree':>8}  verdict"
        print(hdr)
        print("  " + "-" * (len(hdr) - 2))

        for b in ladder:
            if b.strike_type != "greater" or b.floor_strike is None:
                continue
            strike = b.floor_strike
            k_ob = await kc.get_orderbook(b.ticker)
            ky, kn = k_ob.best_yes_ask(), k_ob.best_no_ask()
            ky_p = ky[0] if ky else None
            kn_p = kn[0] if kn else None

            fy_p = fn_p = None
            on_ladder = strike in fx_strike_set
            if fx is not None and on_ladder:
                fx_ob = await fx.get_orderbook(fx_symbol, strike=strike, month=month)
                fy, fn = fx_ob.best_yes_ask(), fx_ob.best_no_ask()
                fy_p = fy[0] if fy else None
                fn_p = fn[0] if fn else None

            # Build the cross-venue snaps the scanner would see and run the live math gate.
            snaps = []
            if ky_p is not None:
                snaps.append({"platform": "kalshi", "market_id": b.ticker, "side": "yes",
                              "best_price": ky_p, "best_size": ky[1], "canonical_event": event_ticker})
            if kn_p is not None:
                snaps.append({"platform": "kalshi", "market_id": b.ticker, "side": "no",
                              "best_price": kn_p, "best_size": kn[1], "canonical_event": event_ticker})
            if fy_p is not None:
                snaps.append({"platform": "forecastex", "market_id": f"{fx_symbol}@{strike}", "side": "yes",
                              "best_price": fy_p, "best_size": fy[1], "canonical_event": event_ticker})
            if fn_p is not None:
                snaps.append({"platform": "forecastex", "market_id": f"{fx_symbol}@{strike}", "side": "no",
                              "best_price": fn_p, "best_size": fn[1], "canonical_event": event_ticker})

            k_imp = _implied_yes(ky_p, kn_p)
            fx_imp = _implied_yes(fy_p, fn_p)
            disagree = abs(k_imp - fx_imp) if (k_imp is not None and fx_imp is not None) else None

            arb = arb_scanner.find_binary_arb(snaps)
            if arb is None:
                verdict = "no arb" if on_ladder else "fx: strike not listed"
            else:
                math = verifier.evaluate_math(arb)
                verdict = "ALERTABLE" if math.ok else f"REJECT ({'; '.join(math.reasons)})"

            def _f(x):
                return f"{x:.3f}" if x is not None else "  -  "
            print(f"  {strike:>7} {_f(ky_p):>6} {_f(kn_p):>6} {_f(fy_p):>6} {_f(fn_p):>6} "
                  f"{(f'{disagree*100:.1f}%' if disagree is not None else '  -  '):>8}  {verdict}")

            # When a strike both venues "list" still disagrees hard, the usual cause is a
            # cross-MONTH collision: ForecastEx lists this strike for many expiries and the
            # resolver grabbed the wrong reference month. Dump every contract at the strike
            # with its expiry so the month mismatch (and its exact encoding) is visible.
            if fx is not None and on_ladder and disagree is not None and disagree > 0.05:
                legs = await fx.list_contracts_at_strike(fx_symbol, strike)
                if len(legs) > 2:
                    print(f"         ^ {len(legs)} ForecastEx legs at strike {strike} "
                          f"(multiple expiries — resolver picks first; want the one matching "
                          f"{event_ticker}):")
                    for leg in legs:
                        print(f"             {leg['right']:1}  last_trade={leg['last_trade']:<10} "
                              f"local={leg['local_symbol']}  conId={leg['con_id']}")

        if fx is not None:
            await fx.__aexit__(None, None, None)

        print(f"\n  Kalshi 'Above X' strikes : {[b.floor_strike for b in ladder if b.strike_type=='greater']}")
        print(f"  ForecastEx strikes       : {fx_strikes}")
        print("\nRead: a real spread shows a SMALL disagreement on a strike both venues list. "
              "A large disagreement (or a strike only one venue lists) is the phantom the "
              "verifier rejects — not free money.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Compare Kalshi vs ForecastEx strike ladders for one event")
    ap.add_argument("event_ticker", nargs="?", default="KXCPIYOY-26AUG")
    ap.add_argument("fx_symbol", nargs="?", default="CPIY")
    args = ap.parse_args()
    raise SystemExit(asyncio.run(main(args.event_ticker, args.fx_symbol)))
