"""Replicate a Kalshi range bucket with buy-only ForecastEx ladder legs.

THE OPEN DESIGN ISSUE (SESSION_HANDOFF_2026-06-05 "Open design issue"):
ForecastEx lists an event as a LADDER of above/below strikes; Kalshi often lists
the same event as RANGE BUCKETS ("CPI 2.2–2.4%"). A binary YES/NO pairing
(arb_scanner.find_binary_arb) is correct only for genuinely binary events
(party control, the Fed up/down decision). A range bucket needs a multi-leg hedge.

THE BUY-ONLY INSIGHT
--------------------
ForecastEx contracts can ONLY be bought (research/hedge-bailout.md). On the ladder,
for a strike s, the VERIFIED resolution boundary (the "exceed s" contract terms — see
boundaries.py) is:
    C@s  pays $1 if index  >  s    ("above" / call;  STRICT — the boundary s is NOT in)
    P@s  pays $1 if index  <= s    ("below" / put;   INCLUSIVE of the boundary s)
(This corrects an earlier comment here that had P paying "x < s". The put is the
inclusive side, the call the strict side; the asymmetry is what makes the tiling below
gap-free.)

A Kalshi 'between' bucket-YES pays $1 on its band. Its real settlement is INCLUSIVE at
both ends — lower <= x <= upper (Kalshi YOYCPI 'between' Payout Criterion). The naive
ForecastEx replication of that region is a call spread C@lower - C@upper, which needs
SHORTING C@upper — impossible on a buy-only venue.

But the COMPLEMENT of the bucket is buyable as two single legs:
    below the band   ->  P@lower   (pays x <= lower)
    above the band   ->  C@upper   (pays x >  upper)

So the executable arb against a Kalshi bucket-YES is:
    BUY Kalshi bucket-YES         (pays $1 on lower..upper inclusive)
  + BUY ForecastEx P@lower        (pays $1 at x <= lower)
  + BUY ForecastEx C@upper        (pays $1 at x >  upper)
Their three regions cover the whole line: (-inf, lower] u [lower, upper] u (upper, inf)
= everything, with a harmless one-point OVERLAP at x = lower (both the bucket and P@lower
pay there -> $2, never a loss). So 1 contract of each guarantees AT LEAST $1 for a cost of
(k_yes + p_lower + c_upper); if that sum < $1 the difference is locked profit — a genuine
3-leg arb, all legs BOUGHT.

GAP CAVEAT (why the inclusive-upper assumption is load-bearing): the no-gap tiling relies
on the Kalshi bucket covering its UPPER endpoint (since C@upper is strict, x > upper). That
holds for the confirmed 'between' convention (CPI YoY). A series whose 'between' bucket were
EXCLUSIVE at the upper edge would leave a both-lose hole at x = upper — so keep range
replication scoped to series with a confirmed inclusive-upper 'between' settlement.

Edge cases:
    bottom bucket (lower = None, x <= upper):  complement is just C@upper
    top bucket    (upper = None, x >= lower):  complement is just P@lower

This module is PURE (no Gateway, no DB). The executor consumes ReplicatedArb.legs
the same way it consumes a binary arb's legs; the only new thing is that a single
ForecastEx "side" can expand to two ladder legs.
"""
from __future__ import annotations

from dataclasses import dataclass

import config
import fees

ABOVE = "C"  # call / "above": pays $1 if index >  strike   (STRICT; boundary not included)
BELOW = "P"  # put  / "below": pays $1 if index <= strike   (INCLUSIVE of the boundary)


@dataclass(frozen=True)
class LadderLeg:
    """One tradeable ForecastEx ladder contract and its best ask."""
    strike: float
    right: str             # 'C' (above) | 'P' (below)
    price: float           # best ask in probability-dollars (0..1), the buy cost
    size: float | None = None


@dataclass(frozen=True)
class Bucket:
    """A Kalshi range bucket [lower, upper] (inclusive both ends; matches the load-bearing settlement convention). Open-ended sides use None."""
    lower: float | None
    upper: float | None

    def contains(self, x: float) -> bool:
        if self.lower is not None and x < self.lower:
            return False
        if self.upper is not None and x > self.upper:
            return False
        return True


@dataclass
class ReplicatedArb:
    """A 3-leg (or 2-leg edge) arb: one Kalshi bucket leg + 1-2 ForecastEx legs."""
    canonical_event: str
    bucket: Bucket
    kalshi_market_id: str
    kalshi_price: float          # bucket-YES ask
    forecastex_legs: list[LadderLeg]
    cost: float                  # total cost to buy one guaranteed-$1 set
    gross_edge: float            # 1 - cost
    net_edge: float              # after fees
    contracts: float = 1.0       # sets to actually take (stake- and depth-capped)
    max_contracts: float = 1.0   # depth ceiling (50% of thinnest leg)


def _find(ladder: list[LadderLeg], strike: float, right: str,
          *, tol: float = 1e-6) -> LadderLeg | None:
    """Exact-strike lookup (within tol) for a given right on the ladder."""
    best = None
    for leg in ladder:
        if leg.right == right and abs(leg.strike - strike) <= tol:
            if best is None or (leg.price or 1.0) < (best.price or 1.0):
                best = leg
    return best


def replicate_complement(ladder: list[LadderLeg], bucket: Bucket) -> list[LadderLeg]:
    """ForecastEx legs whose union is the COMPLEMENT of `bucket` (all buyable).

    Returns the P@lower (below) and/or C@upper (above) legs. Raises ValueError if a
    needed strike is missing from the ladder (caller must not trade a partial hedge).
    """
    legs: list[LadderLeg] = []
    if bucket.lower is not None:
        leg = _find(ladder, bucket.lower, BELOW)
        if leg is None:
            raise ValueError(f"ladder missing P@{bucket.lower} (below) leg for complement")
        legs.append(leg)
    if bucket.upper is not None:
        leg = _find(ladder, bucket.upper, ABOVE)
        if leg is None:
            raise ValueError(f"ladder missing C@{bucket.upper} (above) leg for complement")
        legs.append(leg)
    if not legs:
        raise ValueError("bucket is unbounded on both sides — not a real bucket")
    return legs


def build_replicated_arb(*, canonical_event: str, kalshi_market_id: str,
                         kalshi_yes_price: float, ladder: list[LadderLeg],
                         bucket: Bucket, kalshi_size: float | None = None,
                         total_stake: float | None = None) -> ReplicatedArb | None:
    """Construct the 3-leg replicated arb for a Kalshi bucket-YES vs a ForecastEx ladder.

    Returns None if there's no positive gross edge (cost >= $1). Raises ValueError if
    the ladder can't supply the complement legs (a partial hedge must never trade).
    """
    fx_legs = replicate_complement(ladder, bucket)
    cost = kalshi_yes_price + sum(leg.price for leg in fx_legs)
    gross_edge = 1.0 - cost
    if gross_edge <= 0:
        return None

    # Size like build_complete_set_arb: a "set" is one contract of EVERY leg, so the whole
    # set is bounded by the THINNEST leg's depth (never take >50%); unknown depth falls back
    # to a stake-derived cap. Fees are then computed at the ACTUAL contract count, not at a
    # hardcoded 1 — the old behaviour pinned every replicated-range arb to a single ~$0.90
    # contract regardless of MAX_STAKE_USD or book depth.
    stake = config.MAX_STAKE_USD if total_stake is None else total_stake
    sizes = [leg.size for leg in fx_legs if leg.size]
    if kalshi_size:
        sizes.append(kalshi_size)
    max_contracts = (0.5 * min(sizes)) if sizes else (stake / cost if cost > 0 else 0.0)
    want = min(max_contracts, stake / cost) if cost > 0 else 0.0
    want = max(want, 0.0)

    fee_legs = [{"platform": "kalshi", "contracts": want, "price": kalshi_yes_price}]
    fee_legs += [{"platform": "forecastex", "contracts": want, "price": leg.price} for leg in fx_legs]
    actual_stake = want * cost
    net = fees.net_edge(fee_legs, actual_stake or cost, want or 1.0)  # $1 payout per set

    return ReplicatedArb(
        canonical_event=canonical_event, bucket=bucket,
        kalshi_market_id=kalshi_market_id, kalshi_price=kalshi_yes_price,
        forecastex_legs=fx_legs, cost=cost, gross_edge=gross_edge, net_edge=net,
        contracts=want, max_contracts=max_contracts,
    )


