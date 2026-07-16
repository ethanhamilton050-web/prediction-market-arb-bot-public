"""Host-only diagnostic: is there a real SINGLE-VENUE arb lane on Limitless right now?

Limitless is a usable US venue (operator can trade) but its catalog doesn't pair cleanly
with Kalshi (Pyth oracle not CME BRTI; 5/15-min direction shapes; thin books — see memory
`limitless-venue.md`). This probe settles the remaining question: do Limitless's own
multi-outcome GROUPS yield a within-venue arb?

Limitless groups come in THREE structural shapes, which the sum of indicative YES prices
cleanly separates (every member of a group settles off the same Pyth feed at the same time,
so a group is self-consistent — no cross-oracle risk within it):

  * sum(YES) ~= 1   -> PARTITION: exclusive + exhaustive outcomes (a 1X2 match, or disjoint
                       price buckets "<50k / 50-60k / ..."). Exactly one wins. The clean arb
                       is the complete-set Dutch book: buy YES on EVERY outcome; if the total
                       ask < $1 you paid <1 for a guaranteed $1 payout. This is the same
                       engine as Kalshi complete_set.py.
  * sum(YES) ~ 1.2  -> nested "above $X" thresholds (cumulative, NOT exclusive).
  * sum(YES) >> 1   -> "will price HIT level X" touch markets (many can win at once).

Only the PARTITION shape has a riskless static buy-side arb, so this probe tests ONLY those
and explicitly ignores the other two (an earlier version conflated all three and reported
fictitious edges on the touch markets — don't reintroduce that).

Two passes, read-only (never places an order):
  1. Classify every multi-outcome group by sum(indicative YES); keep the partitions.
  2. For each partition, pull real orderbooks and test the complete-set: cost = sum of best
     YES asks across ALL outcomes; arb iff cost < 1 - fee. Needs every outcome priced (a
     missing leg can't complete the set). Reports the tightest cost seen either way.

    py probe_limitless.py
"""
from __future__ import annotations

import asyncio

import httpx

from limitless_api import BASE

PAGES = 3                  # 25 groups/page; 3 pages ~= 75 groups
PARTITION_LO, PARTITION_HI = 0.92, 1.10   # sum(indicative YES) band that means "partition"
FEE_BUFFER = 0.03          # Limitless taker BUY fee is price-dependent 0.40-3.00% (docs, verified
                           # 2026-07-08), ~3% near $0.50; makers pay 0%. This probe buys as taker,
                           # so require the set to clear $1 by the ~3% max -> no false positives.
                           # (A maker-posted complete set would be fee-free; not what we model here.)
SCALE = 1e6               # sizes are 6-dec USDC-scaled (100000000 == 100)


def _yes(m: dict) -> float | None:
    p = m.get("prices") or []
    return float(p[0]) if p else None


async def _probe() -> None:
    partitions = complete_books = arbs = 0
    tightest = None  # (cost, title) of the cheapest fully-priced complete set seen
    other = {"nested(~1.2)": 0, "touch(>>1)": 0, "illiquid(~0)": 0}

    async with httpx.AsyncClient(base_url=BASE, timeout=25.0,
                                 headers={"User-Agent": "arb-bot"}) as c:
        for page in range(1, PAGES + 1):
            r = await c.get("/markets/active",
                            params={"limit": 25, "page": page, "tradeType": "group"})
            r.raise_for_status()
            for g in r.json().get("data", []):
                members = g.get("markets") or []
                ys = [(_yes(m), m) for m in members]
                ys = [(y, m) for y, m in ys if y is not None]
                if len(ys) < 2:
                    continue
                s = sum(y for y, _ in ys)
                if not (PARTITION_LO <= s <= PARTITION_HI):
                    other["touch(>>1)" if s > PARTITION_HI + 0.25 else
                          "nested(~1.2)" if s > PARTITION_HI else "illiquid(~0)"] += 1
                    continue

                partitions += 1
                title = (g.get("title") or "").encode("ascii", "replace").decode()
                # complete-set cost = sum of best YES asks across every outcome
                cost = 0.0
                sizes = []
                priced = True
                for _, m in ys:
                    ob = await c.get(f"/markets/{m['slug']}/orderbook")
                    asks = (ob.json().get("asks") or []) if ob.status_code == 200 else []
                    if not asks:
                        priced = False
                        break
                    best = min(asks, key=lambda a: float(a["price"]))
                    cost += float(best["price"])
                    sizes.append(float(best["size"]))
                if not priced:
                    print(f"  partition (incomplete book): {title}  sum(mid)={s:.2f}")
                    continue

                complete_books += 1
                if tightest is None or cost < tightest[0]:
                    tightest = (cost, title)
                if cost < 1.0 - FEE_BUFFER:
                    arbs += 1
                    print(f"\nCOMPLETE-SET ARB  {title}")
                    print(f"    buy YES on all {len(ys)} outcomes for {cost:.3f} -> guaranteed $1 "
                          f"(edge {1 - cost:.3f}, fillable ~{min(sizes)/SCALE:.0f} contracts)")
                else:
                    print(f"  partition priced tight: {title}  buy-all-YES cost={cost:.3f} (>=1, no arb)")

    print("\n=== verdict ===")
    print(f"partitions found: {partitions} ({complete_books} fully priced); "
          f"other shapes skipped: {other}")
    if tightest:
        print(f"tightest complete-set cost seen: {tightest[0]:.3f}  ({tightest[1]})")
    if arbs:
        print(f"{arbs} executable complete-set arb(s) (cost < {1 - FEE_BUFFER:.2f}). "
              "VERIFY the real Limitless taker fee before trusting.")
    else:
        print("NO executable single-venue complete-set arb. Partitions are priced at/above $1 "
              "buy-side. Single-venue Limitless is a no-go now; keep it as a read-only feed.")


if __name__ == "__main__":
    asyncio.run(_probe())
