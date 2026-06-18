"""IBKR Gateway connection + ForecastEx catalog probe (v3).

v1 confirmed wire-up + caught 3 of 5 shortlist events (CPIY, HORC, SENM).
v2 added longName resolution + fallback search terms for the FOMC/NFP gaps.
v3 (this rev) adds the two open follow-ups from SESSION_HANDOFF_2026-06-04.md:

  1. Resolve longNames for all 5 "FED" fallback hits (FFDEC/FF/FEDRC/FEDRO/FEDLG)
     so we can pick the one matching Kalshi's KXFEDDECISION-26JUL rate decision.
  2. Iterate the option-chain query — v1's reqSecDefOptParams on CPIY came back
     empty. Try (a) futFopExchange="FORECASTX" and (b) a wildcard OPT
     reqContractDetails, so we can distinguish a query-shape bug from a missing
     ForecastEx market data subscription on the paper account.

Run from Windows host so 127.0.0.1 maps to the Gateway. (Read-Only API is fine
for all of this — pure read paths.)

Usage:
    python connect_test.py
"""
from __future__ import annotations

import sys

from ib_async import IB, Contract

import config

# Search terms grouped by what they're probing.
# - Primary: from the v1 shortlist.
# - Fallback: alternates for the gaps we found in v1 of this script.
PRIMARY_PROBES = ["FOMC", "CPI", "NFP", "House", "Senate"]
FALLBACK_PROBES = [
    # NFP gap (zero matches in v1) — try alternative phrasings.
    "PAYROLL", "JOBS", "EMPLOY", "UNEMP",
    # FOMC gap (DISSN/DISSA in v1 didn't read like rate decision).
    "FED", "RATE", "FFR",
]

# Symbols from v1 we want long names for, to confirm what they actually are.
CANDIDATES_TO_RESOLVE = [
    ("DISSN", "IND"), ("DISSA", "IND"),       # confirmed: FOMC *dissent* counts, NOT rate decision
    ("CPIY", "IND"), ("CPIC", "IND"),         # CPI YoY / Core
    ("HORC", "IND"),                          # confirmed: US House of Representatives Control
    ("SENM", "IND"),                          # confirmed: US Senate Majority
    # FOMC rate-decision candidates surfaced by the v1 "FED" fallback. Need longNames
    # to pick the one that matches Kalshi KXFEDDECISION-26JUL (binary on the target rate).
    ("FFDEC", "IND"),                         # most likely "Fed Funds Decision"
    ("FF", "IND"),                            # most likely "Fed Funds" (the rate itself)
    ("FEDRC", "IND"),                         # probably "Fed Rate Change"
    ("FEDRO", "IND"),                         # probably "Fed Rate Outcome"
    ("FEDLG", "IND"),                         # probably "Fed Language"
]


def probe_term(ib: IB, term: str) -> list:
    """Run reqMatchingSymbols and return the FORECASTX-listed matches."""
    try:
        matches = ib.reqMatchingSymbols(term) or []
    except Exception as e:
        print(f"  {term:>10s}: reqMatchingSymbols error: {e}")
        return []
    fx = [m for m in matches
          if getattr(m.contract, "primaryExchange", "") == "FORECASTX"]
    print(f"  {term:>10s}: {len(matches)} total / {len(fx)} on FORECASTX")
    for m in fx[:5]:
        c = m.contract
        print(f"              symbol={c.symbol!r:12s} secType={c.secType:5s} "
              f"conId={c.conId}")
    return fx


def resolve_long_name(ib: IB, symbol: str, secType: str) -> str | None:
    """Use reqContractDetails to fetch longName for a known symbol on FORECASTX."""
    c = Contract(symbol=symbol, secType=secType, exchange="FORECASTX")
    try:
        details = ib.reqContractDetails(c)
    except Exception as e:
        return f"<error: {e}>"
    if not details:
        return None
    return details[0].longName or details[0].marketName or "<no longName>"


def pull_option_chain(ib: IB, underlying_symbol: str, underlying_conid: int) -> list:
    """Show the actual tradeable Yes/No (OPT) contracts on a ForecastEx event.

    Tries multiple discovery paths so we can isolate whether v1's empty result
    on CPIY was a query-shape issue or a market-data subscription gap. Per the
    2026-06-04 handoff, the two hypotheses to rule out are:

      H1 (operator-side) — paper account lacks ForecastEx market data sub.
      H2 (code-side)     — wrong query parameters. Three variants worth trying:
                           (a) reqSecDefOptParams with futFopExchange="FORECASTX"
                           (b) reqContractDetails on a wildcard OPT contract
                           (c) reqContractDetails on the IND itself (sanity check —
                               the v1 longName resolution proved this works)

    If H1 is the actual blocker, all three (a/b/c) will be empty / error the same
    way. If only the v1 query was wrong, (a) or (b) will populate where the v1
    futFopExchange="" call did not.
    """
    print(f"\n--- Option chain on {underlying_symbol} (conId={underlying_conid}) ---")

    # Variant (a): keep the v1 call shape but route futFopExchange via FORECASTX.
    print("  [a] reqSecDefOptParams(futFopExchange='FORECASTX'):")
    try:
        params = ib.reqSecDefOptParams(
            underlyingSymbol=underlying_symbol,
            futFopExchange="FORECASTX",
            underlyingSecType="IND",
            underlyingConId=underlying_conid,
        )
    except Exception as e:
        params = []
        print(f"      error: {e}")

    if params:
        for p in params[:3]:
            exps = sorted(p.expirations)[:5]
            strikes = sorted(p.strikes)[:8]
            print(f"      exchange={p.exchange} tradingClass={p.tradingClass}")
            print(f"        expirations (first 5): {exps}")
            print(f"        strikes (first 8): {strikes}")
    else:
        print("      empty — fall through to variant (b).")

    # Variant (b): wildcard OPT contractDetails. If ForecastEx returns the strike
    # ladder via reqContractDetails on (secType=OPT, symbol=CPIY, exchange=FORECASTX)
    # we have a path to enumerate Yes/No legs even when reqSecDefOptParams is empty.
    print(f"  [b] reqContractDetails(OPT wildcard on {underlying_symbol}):")

    try:
        c = Contract(symbol=underlying_symbol, secType="OPT", exchange="FORECASTX")
        details = ib.reqContractDetails(c)
    except Exception as e:
        details = []
        print(f"      error: {e}")

    if details:
        print(f"      {len(details)} OPT details returned. Showing first 5:")
        for d in details[:5]:
            con = d.contract
            print(f"        conId={con.conId} symbol={con.symbol!r} "
                  f"strike={getattr(con, 'strike', None)} right={getattr(con, 'right', None)!r} "
                  f"expiry={getattr(con, 'lastTradeDateOrContractMonth', None)!r} "
                  f"tradingClass={getattr(con, 'tradingClass', None)!r}")
    else:
        print("      empty.")

    # If both (a) and (b) are empty, hypothesis H1 (no market data sub) is the
    # more likely cause. Operator action: Client Portal -> Settings -> User
    # Settings -> Market Data Subscriptions -> confirm ForecastEx is listed/active.
    if not params and not details:
        print("  >>> Both queries empty. Most likely cause: paper account is "
              "missing the ForecastEx market data subscription. Check Client "
              "Portal -> Settings -> User Settings -> Market Data Subscriptions.")

    return details


def probe_live_quotes(ib: IB, details: list) -> None:
    """Pull a live snapshot quote on one Call + one Put leg — settles blocker V2.

    Two things we can only learn from a real quote:
      * price units — forecast contracts settle $0..$1, so a bid/ask near 0.47
        means dollars, near 47 means cents (forecastex_api._to_prob_dollars
        normalizes either way, but we want to KNOW which it is).
      * which `right` (C/P) is the 'Yes' side — the one priced as P(event).

    If reqTickers errors with a market-data-permission message, that IS the
    subscription gap (hypothesis H1) surfacing on the price layer even though
    contract *definitions* enumerate fine.
    """
    print("\n--- Live quote probe (settles V2: price units + Yes/No mapping) ---")
    if not details:
        print("  no OPT contracts available to quote.")
        return

    def _first(right_prefix: str):
        return next((d.contract for d in details
                     if (getattr(d.contract, "right", "") or "").upper().startswith(right_prefix)),
                    None)

    call, put = _first("C"), _first("P")
    wanted = [c for c in (call, put) if c is not None]
    if not wanted:
        print("  no Call/Put rights found in the chain to quote.")
        return

    try:
        tickers = ib.reqTickers(*wanted)
    except Exception as e:
        print(f"  reqTickers error: {e}")
        print("  >>> If that's a market-data-permission error, this is the "
              "subscription gap. Fix: Client Portal -> Settings -> Market Data "
              "Subscriptions -> enable ForecastEx, then re-run.")
        return

    for t in tickers:
        c = t.contract
        print(f"  {c.symbol} strike={getattr(c, 'strike', None)} "
              f"right={getattr(c, 'right', None)!r} "
              f"expiry={getattr(c, 'lastTradeDateOrContractMonth', None)!r}")
        print(f"      bid={t.bid} bidSize={t.bidSize} ask={t.ask} "
              f"askSize={t.askSize} last={t.last} close={t.close}")
    print("  Read: bid/ask ~0.47 => dollars; ~47 => cents. Note which right "
          "carries the P(event) price — that's the 'Yes' leg.")


def main() -> int:
    print(f"Connecting to IBKR Gateway at {config.IBKR_TWS_HOST}:{config.IBKR_TWS_PORT} "
          f"(clientId={config.IBKR_CLIENT_ID})...")

    ib = IB()
    try:
        ib.connect(host=config.IBKR_TWS_HOST, port=config.IBKR_TWS_PORT,
                   clientId=config.IBKR_CLIENT_ID, readonly=True, timeout=10)
    except (ConnectionRefusedError, TimeoutError) as e:
        print(f"  FAILED: {type(e).__name__}: {e}")
        return 1
    print("  Connected.")

    print(f"\nAccount: {ib.managedAccounts()}  server v{ib.client.serverVersion()}")

    # 1. Resolve long names for the v1 candidates.
    print("\n--- Resolving longName for v1 candidates ---")
    for sym, sec in CANDIDATES_TO_RESOLVE:
        ln = resolve_long_name(ib, sym, sec)
        print(f"  {sym:>8s} ({sec}): {ln}")

    # 2. Re-run primary probes (compact) + fallback probes for the gaps.
    print("\n--- Primary probes (v1 shortlist terms) ---")
    for term in PRIMARY_PROBES:
        probe_term(ib, term)

    print("\n--- Fallback probes for NFP + FOMC gaps ---")
    for term in FALLBACK_PROBES:
        probe_term(ib, term)

    # 3. Option chain on CPIY (high-confidence IND) — confirms discovery flow.
    #    CPIY conId from v1 run: 712856682.
    details = pull_option_chain(ib, "CPIY", 712856682)

    # 4. Live quote on a CPIY leg — settles price units + Yes/No mapping (V2).
    probe_live_quotes(ib, details)

    ib.disconnect()
    print("\nDisconnected cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
