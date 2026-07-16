"""Binary YES/NO cross-platform arb detector.

Extends the sibling bot's inverse-sum logic (research/next-steps.md reuse plan)
to binary prediction-market contracts and adds tax-bucket awareness.

The math for binary contracts
-----------------------------
A YES contract priced at p (a probability in dollars) costs $p and pays $1 if the
event resolves YES. Its decimal-odds equivalent is 1/p, so the inverse-sum is just
the sum of the prices:

    cost_per_pair = cheapest_YES_anywhere + cheapest_NO_anywhere
    gross_edge    = 1 - cost_per_pair          (profit per $1 of guaranteed payout)

If gross_edge > 0 you can buy 1 YES + 1 NO and lock $1 regardless of outcome.

Tax bucket (memory/default-tax-strategy.md)
-------------------------------------------
  - Both legs on kalshi/polymarket/forecastex  -> single_bucket (Section 1256 candidates)
  - Any leg on a sportsbook                     -> cross_bucket (gambling-income bucket)

The detector is PURE: it reads snapshot dicts and returns Arb objects. It does not
hit the network, the approval registry, or fire alerts — that is the job of
event_matcher.py (gate) and live.py (orchestration).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

import config
import fees

SINGLE_BUCKET_PLATFORMS = {"kalshi", "polymarket", "forecastex"}


def _parse_iso(ts: str | None) -> datetime | None:
    """Lenient ISO-8601 parse -> aware UTC datetime, or None. Accepts a trailing 'Z'."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.strip())  # py3.11+ parses a trailing 'Z' natively
    except (ValueError, TypeError):
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def days_to_expiry(expires_at: str | None, *, now: datetime | None = None) -> float | None:
    """Fractional days from now until `expires_at` (ISO-8601), or None if unparseable.

    Drives the duration-aware edge floor and near-term-first ranking. Can be negative for
    an already-closed market (the caller still applies the far-out floor to it).
    """
    dt = _parse_iso(expires_at)
    if dt is None:
        return None
    now = now or datetime.now(UTC)
    return (dt - now).total_seconds() / 86400.0


@dataclass
class ArbLeg:
    platform: str
    market_id: str
    side: str            # 'yes' | 'no'
    price: float         # probability in dollars (best ask you BUY at)
    size: float | None   # contracts available at price
    contracts: float = 0.0  # contracts the arb wants on this leg (filled by sizing)


@dataclass
class BinaryArb:
    canonical_event: str
    legs: list[ArbLeg]
    gross_edge: float           # 1 - (p_yes + p_no)
    net_edge: float             # after fees, as fraction of payout (same basis as gross_edge)
    cost_per_pair: float
    tax_bucket: str             # single_bucket | cross_bucket
    total_stake: float
    max_contracts: float        # bounded by depth (sizing rule 1)
    meets_floor: bool           # net_edge clears the duration-aware min-edge floor
    platforms: tuple[str, ...] = field(default_factory=tuple)
    days_to_expiry: float | None = None  # earliest leg expiry; None if no leg carries a date
    # Detection shape. "binary_pair" is the proven 1-YES + 1-NO cross-venue hedge
    # (find_binary_arb). "replicated_range" is a Kalshi range bucket hedged by 2-3
    # buy-only ForecastEx ladder legs (range_replication). "complete_set" is an
    # intra-Kalshi Dutch-book over a full mutually-exclusive outcome set (complete_set).
    # The verifier branches on this so the strict 2-leg implied-prob check is applied ONLY
    # to binary_pair; multi-leg shapes get a set-level plausibility check instead.
    arb_kind: str = "binary_pair"

    @property
    def dedup_key(self) -> str:
        legs = sorted(f"{leg.platform}:{leg.market_id}:{leg.side}" for leg in self.legs)
        return f"{self.canonical_event}|" + "|".join(legs)


def classify_tax_bucket(platforms) -> str:
    return "single_bucket" if all(p in SINGLE_BUCKET_PLATFORMS for p in platforms) else "cross_bucket"


def _cheapest_per_platform(snaps: list[dict], side: str) -> dict[str, dict]:
    """Cheapest (best-buy) snapshot for `side`, keyed by platform."""
    out: dict[str, dict] = {}
    for s in snaps:
        if s["side"] != side or s["best_price"] is None:
            continue
        cur = out.get(s["platform"])
        if cur is None or s["best_price"] < cur["best_price"]:
            out[s["platform"]] = s
    return out


def _drop_wide_two_sided(snapshots: list[dict], cap: float) -> list[dict]:
    """Drop every snapshot of any market that quotes BOTH sides implausibly wide.

    A real two-sided market's yes_ask + no_ask sits just above $1 (the spread); a sum far
    above 1 means a stale/illiquid book whose synthesized ask (1 - the opposite side's bid)
    isn't a real tradeable price. Pairing off such a quote makes an alert reference a cost
    that won't match the live market — so the whole market (both sides) is removed before it
    can seed an arb. Only markets quoting BOTH sides can be judged; a one-sided quote (e.g.
    ForecastEx often reports a single side) is left untouched. `cap` <= 0 disables.
    """
    if cap <= 0:
        return snapshots
    best: dict[tuple[str, str], dict[str, float]] = {}
    for s in snapshots:
        p = s.get("best_price")
        if p is None:
            continue
        sides = best.setdefault((s["platform"], s["market_id"]), {})
        if s["side"] not in sides or p < sides[s["side"]]:
            sides[s["side"]] = p
    wide = {
        mk for mk, sides in best.items()
        if "yes" in sides and "no" in sides and (sides["yes"] + sides["no"]) > cap
    }
    if not wide:
        return snapshots
    for plat, mid in sorted(wide):
        s = best[(plat, mid)]
        print(f"scan: dropping {plat}:{mid} — stale/illiquid quote "
              f"(yes_ask {s['yes']:.2f} + no_ask {s['no']:.2f} = {s['yes'] + s['no']:.2f} > {cap:.2f})")
    return [s for s in snapshots if (s["platform"], s["market_id"]) not in wide]


def _best_cross_venue_pair(snaps: list[dict]) -> tuple[dict | None, dict | None]:
    """Cheapest YES+NO pair whose two legs are on DIFFERENT venues.

    A cross-platform arb must hedge across two venues — pairing YES and NO on the
    SAME site is not a hedge, and a single-venue yes_ask + no_ask < 1 is a crossed
    or stale book (e.g. ForecastEx returning 0.02/0.03 on a multi-outcome market),
    never a capturable edge. Returns (yes_snap, no_snap) or (None, None) if no two
    distinct venues can supply the legs.
    """
    yes_by = _cheapest_per_platform(snaps, "yes")
    no_by = _cheapest_per_platform(snaps, "no")
    best: tuple[float, dict, dict] | None = None
    for yp, ys in yes_by.items():
        for np_, ns in no_by.items():
            if yp == np_:
                continue  # same venue — not a cross-venue hedge
            cost = ys["best_price"] + ns["best_price"]
            if best is None or cost < best[0]:
                best = (cost, ys, ns)
    return (best[1], best[2]) if best else (None, None)


def find_binary_arb(
    snapshots: list[dict],
    *,
    total_stake: float | None = None,
) -> BinaryArb | None:
    """Detect a binary arb in one event's snapshots.

    snapshots: rows for ONE canonical_event, each a dict with keys
        platform, market_id, side ('yes'|'no'), best_price, best_size.
    Returns the arb if cost_per_pair < 1, else None. Edge-floor is reported on the
    object (meets_floor) rather than filtered here, so the caller can still log
    sub-floor near-misses during detection-only weeks.
    """
    if not snapshots:
        return None

    # Strip stale/illiquid markets (yes_ask + no_ask implausibly wide) before pairing, so a
    # bad quote never becomes a leg whose referenced cost won't match the live market.
    snapshots = _drop_wide_two_sided(snapshots, config.ARB_MAX_SAME_MARKET_ASK_SUM)

    best_yes, best_no = _best_cross_venue_pair(snapshots)
    if not best_yes or not best_no:
        return None

    cost = best_yes["best_price"] + best_no["best_price"]
    gross_edge = 1.0 - cost
    if gross_edge <= 0:
        return None

    platforms = (best_yes["platform"], best_no["platform"])
    tax_bucket = classify_tax_bucket(platforms)

    stake = total_stake if total_stake is not None else config.MAX_STAKE_USD

    # Sizing rule 1 (hedge-bailout.md): never take more than 50% of the thinner
    # side's visible depth. If size is unknown, fall back to a stake-derived cap.
    sizes = [s for s in (best_yes.get("best_size"), best_no.get("best_size")) if s]
    if sizes:
        max_contracts = 0.5 * min(sizes)
    else:
        max_contracts = stake / cost if cost > 0 else 0.0

    # Contracts the stake buys (capped by depth). Each pair costs `cost` dollars.
    want_contracts = min(max_contracts, stake / cost) if cost > 0 else 0.0
    want_contracts = max(want_contracts, 0.0)

    legs = [
        ArbLeg(
            platform=best_yes["platform"], market_id=best_yes["market_id"],
            side="yes", price=best_yes["best_price"],
            size=best_yes.get("best_size"), contracts=want_contracts,
        ),
        ArbLeg(
            platform=best_no["platform"], market_id=best_no["market_id"],
            side="no", price=best_no["best_price"],
            size=best_no.get("best_size"), contracts=want_contracts,
        ),
    ]

    actual_stake = want_contracts * cost
    gross_payout = want_contracts * 1.0  # $1 per pair
    net = fees.net_edge(
        [{"platform": leg.platform, "contracts": leg.contracts, "price": leg.price} for leg in legs],
        actual_stake or stake,
        gross_payout if actual_stake else stake / cost,
    )

    # Earliest expiry across the two legs (that's when capital frees up). The duration
    # floor then requires a bigger edge the further out the arb is — a far-out 1-2% edge
    # no longer clears, while a near-term small edge still does. Unknown expiry falls back
    # to the flat single-bucket floor (behavior unchanged for dateless events).
    now = datetime.now(UTC)  # one reference instant so both legs measure from the same now
    dtes = [d for d in (days_to_expiry(best_yes.get("expires_at"), now=now),
                        days_to_expiry(best_no.get("expires_at"), now=now)) if d is not None]
    dte = min(dtes) if dtes else None
    floor = config.min_edge_for(tax_bucket, dte)
    meets_floor = net >= floor

    return BinaryArb(
        canonical_event=snapshots[0].get("canonical_event") or "(unlabeled)",
        legs=legs,
        gross_edge=gross_edge,
        net_edge=net,
        cost_per_pair=cost,
        tax_bucket=tax_bucket,
        total_stake=actual_stake or stake,
        max_contracts=max_contracts,
        meets_floor=meets_floor,
        platforms=tuple(sorted(set(platforms))),
        days_to_expiry=dte,
    )


def scan_snapshots(rows: list, *, total_stake: float | None = None) -> list[BinaryArb]:
    """Group snapshot rows by canonical_event and detect an arb in each group.

    rows may be sqlite3.Row or dict. Returns arbs ranked near-term-first: by duration
    tier ascending (shorter-dated buckets on top), then net_edge desc within a tier.
    Dateless arbs sort after every dated tier so they never outrank a concrete near-term
    one.
    """
    groups: dict[str, list[dict]] = {}
    for r in rows:
        d = dict(r)
        key = d.get("canonical_event") or f"{d['platform']}:{d['market_id']}"
        groups.setdefault(key, []).append(d)

    arbs: list[BinaryArb] = []
    for snaps in groups.values():
        # Route by the snapshot's pairing shape: a range-replication group is a Kalshi
        # bucket + 2 ForecastEx ladder legs (NOT a clean YES/NO pair), so it must NOT go
        # through the binary pairer (which would mis-pick a cross-venue 2-leg combo).
        kind = snaps[0].get("pair_kind") or "single_leg"
        if kind == "range_replication":
            arb = _build_range_arb(snaps, total_stake=total_stake)
        else:
            arb = find_binary_arb(snaps, total_stake=total_stake)
        if arb is not None:
            arbs.append(arb)
    arbs.sort(key=lambda a: (config.tier_index_for(a.days_to_expiry), -a.net_edge))
    return arbs


def _build_range_arb(snaps: list[dict], *, total_stake: float | None = None) -> BinaryArb | None:
    """Build a 3-leg replicated-range arb from one canonical_event's snapshots.

    Uses range_replication for the buy-only complement math (Kalshi bucket-YES + ForecastEx
    P@lower + C@upper). The ForecastEx legs were ingested with their strike in the market_id
    and the right encoded by side ('no' = P/below, 'yes' = C/above), so we reconstruct the
    ladder + bucket from the snapshots. Returns None (skips the group) when the Kalshi leg is
    absent, the ForecastEx ladder can't supply BOTH complement strikes (a partial hedge must
    never surface — range_replication raises ValueError, which we catch), or there's no edge.
    """
    import range_replication as rr
    from forecastex_api import parse_fx_market_id

    kalshi = next((s for s in snaps if s["platform"] == "kalshi" and s["side"] == "yes"), None)
    fx_snaps = [s for s in snaps if s["platform"] == "forecastex"]
    if kalshi is None or not fx_snaps:
        return None
    # A 'between' bucket's complement needs BOTH sides: P@lower (a 'no'/below leg) AND
    # C@upper (a 'yes'/above leg). If ForecastEx was missing either strike, ingest wrote
    # only one — building from that would silently treat the range as open-ended and
    # manufacture a false edge. Refuse the partial hedge.
    has_below = any(s["side"] == "no" for s in fx_snaps)
    has_above = any(s["side"] == "yes" for s in fx_snaps)
    if not (has_below and has_above):
        return None

    ladder: list[rr.LadderLeg] = []
    lower = upper = None
    for s in fx_snaps:
        _sym, strike, _month, _flip = parse_fx_market_id(s["market_id"])
        if strike is None:
            continue
        right = rr.ABOVE if s["side"] == "yes" else rr.BELOW  # 'yes'=C@upper, 'no'=P@lower
        ladder.append(rr.LadderLeg(strike=strike, right=right,
                                   price=s["best_price"], size=s.get("best_size")))
        if s["side"] == "no":
            lower = strike
        else:
            upper = strike

    bucket = rr.Bucket(lower=lower, upper=upper)
    try:
        rarb = rr.build_replicated_arb(
            canonical_event=kalshi.get("canonical_event") or "(unlabeled)",
            kalshi_market_id=kalshi["market_id"], kalshi_yes_price=kalshi["best_price"],
            kalshi_size=kalshi.get("best_size"), ladder=ladder, bucket=bucket,
            total_stake=total_stake,
        )
    except ValueError as e:  # ladder missing a complement strike -> never hedge partially
        print(f"range arb skipped ({kalshi.get('canonical_event')}): {e}")
        return None
    if rarb is None:
        return None

    now = datetime.now(UTC)
    dtes = [d for d in (days_to_expiry(s.get("expires_at"), now=now) for s in snaps)
            if d is not None]
    dte = min(dtes) if dtes else None
    legs = [
        ArbLeg(platform=s["platform"], market_id=s["market_id"], side=s["side"],
               price=s["best_price"], size=s.get("best_size"), contracts=rarb.contracts)
        for s in snaps
    ]
    return BinaryArb(
        canonical_event=rarb.canonical_event,
        legs=legs,
        gross_edge=rarb.gross_edge,
        net_edge=rarb.net_edge,
        cost_per_pair=rarb.cost,
        tax_bucket="single_bucket",
        total_stake=rarb.cost * rarb.contracts,
        max_contracts=rarb.max_contracts,
        meets_floor=rarb.net_edge >= config.min_edge_for("single_bucket", dte),
        platforms=tuple(sorted({s["platform"] for s in snaps})),
        days_to_expiry=dte,
        arb_kind="replicated_range",
    )
