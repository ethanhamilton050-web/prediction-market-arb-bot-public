"""Quick standalone check that the Kalshi API key + private key authenticate.

Hits two endpoints on whatever KALSHI_ENV points at:
  1. GET /markets        (public-ish read; proves connectivity + signing path)
  2. GET /portfolio/...  (auth-required; proves the key/signature are accepted)

Run: python kalshi_auth_check.py
"""
import asyncio

import config
from kalshi_api import KalshiClient


async def main() -> int:
    print(f"env={config.KALSHI_ENV}  key_id={config.KALSHI_API_KEY_ID[:8]}...  "
          f"base={config.KALSHI_REST.get(config.KALSHI_ENV)}")
    async with KalshiClient() as kc:
        # 1. Signed read of the market list.
        try:
            data = await kc.list_markets(limit=1)
            n = len(data.get("markets", []))
            print(f"[1/2] GET /markets OK — signing works, got {n} market(s).")
        except Exception as e:
            print(f"[1/2] GET /markets FAILED: {type(e).__name__}: {e}")
            return 1

        # 2. Auth-required portfolio endpoint — this is the real key test.
        try:
            bal = await kc._request("GET", "/portfolio/balance")
            print("[2/2] GET /portfolio/balance OK — credentials accepted.")
            print(f"      balance: {bal.get('balance_dollars', bal)}")
        except Exception as e:
            print(f"[2/2] /portfolio/balance FAILED: {type(e).__name__}: {e}")
            print("      (A 401/403 here means the key id or private key is wrong "
                  "for this KALSHI_ENV. A demo key only works with KALSHI_ENV=demo, "
                  "a prod key only with KALSHI_ENV=prod.)")
            return 1
    print("\nAll good — Kalshi credentials authenticate.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
