"""Host-only diagnostic: what does ForecastEx ACTUALLY list on the FORECASTX exchange?

Run this on the Windows host with the IBKR Gateway/TWS up (it needs ib_async + a live
socket; it does NOT run in the container). It settles the questions the variety plan hinges
on — does ForecastEx natively list crypto? broad/candidate elections? equity indices? —
using the bot's OWN connection, so the answer matches what the bot can actually pair.

    py probe_forecastex.py

Two passes:
  1. FORECASTX-filtered discovery per category (crypto / equity / election / macro). This is
     EXACTLY what the bot's pairing sees: discover_symbols keeps only contracts whose
     primaryExchange == FORECASTX. For each hit it prints the symbol, secType, description,
     and the live strike ladder (list_strikes) so you can confirm a real, tradeable product.
  2. A RAW reqMatchingSymbols dump (ALL primaryExchanges) for crypto/election terms. If a
     bitcoin contract shows up here under a NON-FORECASTX primaryExchange (e.g. routed Kalshi
     through the IBKR portal), that explains "I see crypto on the screen" while pass 1 finds
     none — the crypto is Kalshi's, not ForecastEx's, so cross-venue crypto needs the
     intra-Kalshi complete_set engine, not a ForecastEx leg.

Read-only: it lists/looks up contracts and never places an order.
"""
from __future__ import annotations

import asyncio

import config

CATEGORY_TERMS: dict[str, list[str]] = {
    "crypto": ["bitcoin", "BTC", "ethereum", "ETH", "crypto", "BRTI"],
    "equity_index": ["S&P", "SP500", "nasdaq", "dow", "russell", "index"],
    "election": ["president", "senate", "house", "governor", "control", "majority", "nominee"],
    "macro": list(config.FORECASTEX_SEARCH_TERMS),
}

RAW_TERMS = ["bitcoin", "ethereum", "solana", "president", "governor"]


async def _probe() -> None:
    from forecastex_api import ForecastExClient

    async with ForecastExClient() as fx:
        # ---- Pass 1: what the bot's pairing actually sees (FORECASTX-only) ----
        for category, terms in CATEGORY_TERMS.items():
            print(f"\n=== {category}: FORECASTX-listed products ===")
            try:
                products = await fx.discover_symbols(search_terms=terms)
            except Exception as e:  # noqa: BLE001 — keep probing the other categories
                print(f"  discover_symbols failed: {type(e).__name__}: {e}")
                continue
            if not products:
                print("  (nothing on FORECASTX matched these terms)")
            for p in products:
                try:
                    strikes = await fx.list_strikes(p["symbol"])
                except Exception as e:  # noqa: BLE001
                    strikes = []
                    print(f"  (list_strikes {p['symbol']} failed: {type(e).__name__}: {e})")
                shown = ", ".join(f"{s:g}" for s in strikes[:6]) + ("…" if len(strikes) > 6 else "")
                print(f"  {p['symbol']:12} {p.get('sec_type', '?'):4} "
                      f"{(p.get('description') or '')[:48]:48} strikes=[{shown}]")

        # ---- Pass 2: raw matches across ALL exchanges (find Kalshi-via-portal crypto) ----
        print("\n=== RAW reqMatchingSymbols (every primaryExchange) ===")
        ib = fx._ib
        for term in RAW_TERMS:
            try:
                matches = await ib.reqMatchingSymbolsAsync(term) or []
            except Exception as e:  # noqa: BLE001
                print(f"  {term}: probe failed: {type(e).__name__}: {e}")
                continue
            if not matches:
                print(f"  {term}: (no matches)")
            for m in matches:
                c = getattr(m, "contract", None)
                if c is None:
                    continue
                print(f"  term={term:9} symbol={getattr(c, 'symbol', '')!r:10} "
                      f"secType={getattr(c, 'secType', '')!r:7} "
                      f"primaryExchange={getattr(c, 'primaryExchange', '')!r}")


def main() -> None:
    print(f"Probing ForecastEx via IBKR Gateway at {config.IBKR_TWS_HOST}:{config.IBKR_TWS_PORT} "
          "(host-only — needs the Gateway running).")
    print("Pass 1 keeps ONLY primaryExchange==FORECASTX (the bot's pairing filter); pass 2 shows all.")
    try:
        asyncio.run(_probe())
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
