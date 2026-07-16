"""Accuracy filter for detected arbs: "just math + double-looking".

A lot of the noise the operator was getting (mismatched-strike phantoms, stale
$0.02 quotes, crossed books) is not a real opportunity. This module is the gate
that keeps those out of Discord, using two independent checks:

1. **Math** (`evaluate_math`, pure, no network). The two legs of a genuine binary
   arb price the SAME probability, so their implied probabilities must nearly
   agree: a YES leg at price p_yes implies P(YES)=p_yes, and a NO leg at p_no
   implies P(YES)=1-p_no. Their disagreement is exactly the gross edge
   (|p_yes - (1 - p_no)| = |p_yes + p_no - 1| = gross_edge). A *small* edge means
   the two venues nearly agree on the probability — a real, capturable spread. A
   *large* edge means they disagree wildly, which is the signature of legs that
   aren't the same proposition (wrong strike, stale quote, crossed book). The math
   gate also rejects near-0/near-1 legs and zero-depth quotes — both un-capturable.

2. **Double-look** (`double_look`, async). Before alerting, re-fetch each leg's
   live order book a second time, independently, and recompute the edge. Only an
   arb that STILL holds — fresh edge positive, in-band, and agreeing with the first
   read within a tolerance — is "confirmed". This catches the stale-snapshot
   phantom that a single read structurally cannot (a quote that was already gone).

`classify` fuses the two into a confidence:
    CONFIRMED  — math ok AND the re-look held       -> alert (trustworthy)
    REVIEW     — math ok but the re-look couldn't run -> alert, flagged "unconfirmed"
    REJECTED   — math failed OR the re-look disproved -> logged, NOT alerted

Nothing here authorizes a trade (that is still event_matcher.gate + the executor);
it only decides what is accurate enough to surface.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import boundaries
import config

CONFIRMED = "CONFIRMED"
REVIEW = "REVIEW"
REJECTED = "REJECTED"

# double-look statuses
HELD = "HELD"
DISPROVED = "DISPROVED"
UNAVAILABLE = "UNAVAILABLE"


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


@dataclass
class MathReport:
    ok: bool
    implied_yes: float | None        # P(YES) from the YES leg's price (binary_pair only)
    implied_yes_from_no: float | None  # P(YES) implied by the NO leg (1 - p_no); binary only
    disagreement: float | None       # |implied_yes - implied_yes_from_no| == gross edge; binary only
    min_depth: float | None
    checks: list[Check] = field(default_factory=list)
    # Multi-leg evidence (None for a binary_pair). A replicated range or a complete
    # mutually-exclusive set has no single implied-prob pair; its evidence is the
    # summed cost of the set and the resulting set edge (1 - cost).
    set_cost: float | None = None
    set_gross: float | None = None
    n_legs: int | None = None

    @property
    def reasons(self) -> list[str]:
        return [f"{c.name}: {c.detail}" for c in self.checks if not c.passed]


@dataclass
class RelookReport:
    status: str                      # HELD | DISPROVED | UNAVAILABLE
    fresh_gross_edge: float | None
    drift: float | None              # |fresh_gross - original_gross|
    fresh_prices: dict               # leg_key -> price (or None if not re-fetched)
    detail: str = ""


@dataclass
class Verification:
    arb: object
    math: MathReport
    relook: RelookReport | None
    confidence: str                  # CONFIRMED | REVIEW | REJECTED
    reasons: list[str] = field(default_factory=list)

    @property
    def alertable(self) -> bool:
        return self.confidence in (CONFIRMED, REVIEW)


# --------------------------------------------------------------------------- #
# leg helpers
# --------------------------------------------------------------------------- #
def _leg_key(leg) -> str:
    return f"{leg.platform}:{leg.market_id}:{leg.side}"


def split_yes_no(arb):
    """Return (yes_leg, no_leg) or (None, None) if the arb isn't a clean YES/NO pair."""
    yes = next((leg for leg in arb.legs if leg.side == "yes"), None)
    no = next((leg for leg in arb.legs if leg.side == "no"), None)
    return yes, no


# --------------------------------------------------------------------------- #
# 1. pure math gate
# --------------------------------------------------------------------------- #
def evaluate_math(arb) -> MathReport:
    """Pure plausibility check on a detected arb. No network.

    Dispatches on arb_kind: the proven binary_pair gets the strict implied-probability
    agreement check (the two legs must price the SAME probability); a multi-leg shape
    (replicated_range / complete_set) has no single implied-prob pair, so it gets a
    set-level plausibility check instead. The two paths are kept separate so widening to
    N legs can never loosen the 2-leg gate that catches the real-world phantoms.
    """
    kind = getattr(arb, "arb_kind", "binary_pair")
    yes_leg, no_leg = split_yes_no(arb)
    if kind == "binary_pair" and yes_leg is not None and no_leg is not None and len(arb.legs) == 2:
        return _evaluate_binary_pair(arb, yes_leg, no_leg)
    if kind in ("replicated_range", "complete_set") and len(arb.legs) >= 2:
        return _evaluate_multi_leg(arb)
    # Unknown/degenerate shape — reject explicitly (never silently trusted).
    return MathReport(
        False, None, None, None, None, None,
        [Check("shape", False,
               f"unsupported leg shape: kind={kind!r}, {len(arb.legs)} leg(s)")],
    )


def _evaluate_multi_leg(arb) -> MathReport:
    """Set-level plausibility check for a replicated range or a complete outcome set.

    There is no single pair of implied probabilities to compare (that's exactly why the
    binary gate rejects multi-leg shapes). Instead we confirm the SET is cheap and real:
    cost = sum of every leg's buy price, set edge = 1 - cost, and we reject when (a) the
    set edge is non-positive, (b) it exceeds the multi-leg plausibility cap (a huge "edge"
    across N legs is a stale/crossed book), (c) any leg prices at ~0/~1 (the classic stale
    phantom that makes a thin set sum look like free money), or (d) a leg reports positive
    size below the depth floor. No cross-venue check — a complete_set is intentionally
    intra-venue.
    """
    checks: list[Check] = []
    legs = list(arb.legs)
    prices = [leg.price for leg in legs]
    set_cost = sum(prices)
    set_gross = 1.0 - set_cost
    reported_sizes = [leg.size for leg in legs if leg.size is not None and leg.size > 0.0]
    min_depth = min(reported_sizes) if reported_sizes else None

    # C1 — at least two legs (a one-leg "set" can't be a hedge).
    checks.append(Check("leg_count", len(legs) >= 2, f"{len(legs)} legs"))

    # C2 — positive set edge.
    checks.append(Check("positive_edge", set_gross > 0, f"set edge {set_gross:.4f}"))

    # C3 — set-edge plausibility cap (the multi-leg analogue of implied_prob_agreement).
    cap = config.ARB_MAX_PLAUSIBLE_EDGE_MULTILEG
    checks.append(Check(
        "set_edge_plausible", cap <= 0 or set_gross <= cap,
        f"set edge {set_gross * 100:.2f}% (cost {set_cost:.3f}); cap {cap * 100:.0f}%",
    ))

    # C4 — neither leg quoted at ~0 / ~1 (stale/illiquid phantom print).
    lo, hi = config.ARB_MIN_LEG_PRICE, config.ARB_MAX_LEG_PRICE
    price_ok = all(lo <= p <= hi for p in prices)
    checks.append(Check(
        "leg_price_band", price_ok,
        f"legs in [{min(prices):.3f}, {max(prices):.3f}]; band [{lo:.2f}, {hi:.2f}]"
        if prices else "no legs",
    ))

    # C5 — capturable depth, enforced only where a venue actually reports a size.
    min_dep = config.ARB_MIN_DEPTH_CONTRACTS
    depth_ok = min_dep <= 0 or all(s >= min_dep for s in reported_sizes)
    checks.append(Check(
        "depth", depth_ok,
        f"min reported size {min_depth if min_depth is not None else 'unknown'}; "
        f"need >= {min_dep:g} where reported",
    ))

    ok = all(c.passed for c in checks)
    return MathReport(ok, None, None, None, min_depth, checks,
                      set_cost=set_cost, set_gross=set_gross, n_legs=len(legs))


def _evaluate_binary_pair(arb, yes_leg, no_leg) -> MathReport:
    """Strict plausibility check for the proven 1-YES + 1-NO cross-venue pair.

    This is the original evaluate_math body, unchanged — the two legs must price the SAME
    probability, so their implied probabilities (p_yes and 1 - p_no) must nearly agree.
    """
    checks: list[Check] = []
    implied_yes = yes_leg.price
    implied_yes_from_no = 1.0 - no_leg.price
    disagreement = abs(implied_yes - implied_yes_from_no)
    leg_prices = [yes_leg.price, no_leg.price]
    sizes = [yes_leg.size, no_leg.size]
    # "Reported" depth = a leg that actually quotes a positive size. ForecastEx often
    # returns 0/None size (unknown, not zero), which must NOT be read as illiquid.
    reported_sizes = [s for s in sizes if s is not None and s > 0.0]
    min_depth = min(reported_sizes) if reported_sizes else None

    # C1 — cross venue (a same-venue YES/NO "sum < 1" is a crossed/stale book).
    checks.append(Check(
        "cross_venue", yes_leg.platform != no_leg.platform,
        f"{yes_leg.platform} vs {no_leg.platform}",
    ))

    # C2 — positive edge at all.
    checks.append(Check("positive_edge", arb.gross_edge > 0, f"gross {arb.gross_edge:.4f}"))

    # C3 — implied probabilities must nearly agree (== plausible-edge band). THE
    # core mismatch filter: a big disagreement means the legs aren't one market.
    cap = config.ARB_MAX_PLAUSIBLE_EDGE
    checks.append(Check(
        "implied_prob_agreement", cap <= 0 or disagreement <= cap,
        f"legs disagree by {disagreement*100:.2f}% "
        f"(implied YES {implied_yes*100:.1f}% vs {implied_yes_from_no*100:.1f}%); "
        f"cap {cap*100:.0f}%",
    ))

    # C4 — neither leg quoted at ~0 / ~1 (stale/illiquid phantom print).
    lo, hi = config.ARB_MIN_LEG_PRICE, config.ARB_MAX_LEG_PRICE
    price_ok = all(lo <= p <= hi for p in leg_prices)
    checks.append(Check(
        "leg_price_band", price_ok,
        f"legs @ {yes_leg.price:.3f}/{no_leg.price:.3f}; band [{lo:.2f}, {hi:.2f}]",
    ))

    # C5 — capturable depth, enforced only where a venue actually reports a size.
    # An unknown size (None/0, e.g. ForecastEx) must not reject a real arb; we only
    # fail a leg that reports a POSITIVE size below the floor (genuinely too thin).
    min_dep = config.ARB_MIN_DEPTH_CONTRACTS
    depth_ok = min_dep <= 0 or all(s >= min_dep for s in reported_sizes)
    checks.append(Check(
        "depth", depth_ok,
        f"min reported size {min_depth if min_depth is not None else 'unknown'}; "
        f"need >= {min_dep:g} where reported",
    ))

    ok = all(c.passed for c in checks)
    return MathReport(ok, implied_yes, implied_yes_from_no, disagreement,
                      min_depth, checks)


# --------------------------------------------------------------------------- #
# 2. double-look (re-fetch and reconfirm)
# --------------------------------------------------------------------------- #
def _split_fx_symbol(market_id: str):
    """ForecastEx market_id -> (symbol, strike, month, flip); 'SYMBOL[@strike[@MMYY[@F]]]'.

    Delegates to forecastex_api.parse_fx_market_id so the double-look re-fetches the
    EXACT same contract (strike + reference month) AND orientation (flip) the detector
    saw — pinning the month stops the re-look confirming against an unrelated expiry, and
    pinning the flip stops it re-fetching a Below pair in the wrong Yes/No orientation.
    """
    from forecastex_api import parse_fx_market_id
    return parse_fx_market_id(market_id)


async def _refetch_leg(leg, *, kalshi_client=None, forecastex_client=None,
                       polymarket_client=None):
    """Re-fetch one leg's live best-ask for its side. (price, size) or (None, None)."""
    try:
        if leg.platform == "kalshi":
            if kalshi_client is None:
                return (None, None)
            ob = await kalshi_client.get_orderbook(leg.market_id)
        elif leg.platform == "forecastex":
            if forecastex_client is None:
                return (None, None)
            sym, strike, month, flip = _split_fx_symbol(leg.market_id)
            # fresh=True bypasses the TTL cache so the re-look is a genuine live re-confirm,
            # not the detector's own cached quote from earlier in this pass (R1).
            ob = await forecastex_client.get_orderbook(sym, strike=strike, month=month,
                                                       flip=flip, fresh=True)
        elif leg.platform == "polymarket":
            # polymarket_clob.PolymarketCLOB.get_orderbook needs the market's separate
            # yes/no CLOB token ids; ArbLeg only carries a single market_id, so a
            # polymarket leg can never actually be re-fetched here. Return missing
            # explicitly (routes to UNAVAILABLE/REVIEW like a down venue) instead of
            # calling the real client with the wrong signature and relying on the
            # except below to swallow the resulting TypeError.
            return (None, None)
        else:
            return (None, None)
    except Exception as e:  # noqa: BLE001 — a fetch error must not reject a real arb; it just can't confirm it
        print(f"double-look: re-fetch {_leg_key(leg)} failed: {type(e).__name__}: {e}")
        return (None, None)

    best = ob.best_yes_ask() if leg.side == "yes" else ob.best_no_ask()
    # A non-positive ask is an empty/stale side or a phantom print, not a buyable price —
    # route it to the UNAVAILABLE/missing path instead of confirming on a fake 0.0.
    if not best or best[0] <= 0:
        return (None, None)
    return best


async def double_look(arb, *, kalshi_client=None, forecastex_client=None,
                      polymarket_client=None, tol: float | None = None) -> RelookReport:
    """Re-fetch both legs and recompute the edge. HELD / DISPROVED / UNAVAILABLE."""
    tol = config.DOUBLE_LOOK_TOLERANCE if tol is None else tol
    clients = dict(kalshi_client=kalshi_client, forecastex_client=forecastex_client,
                   polymarket_client=polymarket_client)

    fresh: dict[str, float | None] = {}
    fresh_list: list[float | None] = []   # aligned to arb.legs — avoids dup-key collapse (R41)
    missing: list[str] = []
    for leg in arb.legs:
        price, _size = await _refetch_leg(leg, **clients)
        fresh[_leg_key(leg)] = price
        fresh_list.append(price)
        if price is None:
            missing.append(_leg_key(leg))

    if missing:
        return RelookReport(UNAVAILABLE, None, None, fresh,
                            detail=f"could not re-fetch {', '.join(missing)}")

    # Recompute the fresh cost from the re-fetched legs. A binary_pair is yes+no; a
    # multi-leg shape (replicated_range / complete_set) is the sum of every leg — the
    # set still costs Σ(prices) to lock its guaranteed $1, exactly like ingest computed it.
    kind = getattr(arb, "arb_kind", "binary_pair")
    if kind == "binary_pair":
        yes_leg, no_leg = split_yes_no(arb)
        if yes_leg is None or no_leg is None:
            return RelookReport(UNAVAILABLE, None, None, fresh, detail="non-binary arb shape")
        fresh_cost = fresh[_leg_key(yes_leg)] + fresh[_leg_key(no_leg)]
    else:
        fresh_cost = sum(fresh_list)  # per-leg sum; immune to two legs sharing a key
    fresh_gross = 1.0 - fresh_cost
    drift = abs(fresh_gross - arb.gross_edge)

    # Use the matching plausibility cap: the strict 2-leg cap for a pair, the looser
    # set cap for a multi-leg shape (an N-leg set's noise floor differs).
    cap = (config.ARB_MAX_PLAUSIBLE_EDGE if kind == "binary_pair"
           else config.ARB_MAX_PLAUSIBLE_EDGE_MULTILEG)
    lo, hi = config.ARB_MIN_LEG_PRICE, config.ARB_MAX_LEG_PRICE
    still_real = fresh_gross > 0
    in_band = cap <= 0 or fresh_gross <= cap
    # Re-apply the per-leg price band to the FRESH prices. The detection-time band check
    # ran on the OLD prices; without this a leg that re-fetched to a ~0/~1 phantom (an ask
    # that collapsed) would pass just because the SUMMED cost still looks plausible.
    fresh_band_ok = all(lo <= p <= hi for p in fresh_list)
    # Require the two reads to AGREE within tolerance in EITHER direction. A large
    # favorable jump is the classic stale-leg signature (one leg's ask collapsed), so it
    # no longer auto-confirms just because the edge "improved".
    acceptable = drift <= tol

    if still_real and in_band and fresh_band_ok and acceptable:
        return RelookReport(HELD, fresh_gross, drift, fresh,
                            detail=f"edge held at {fresh_gross*100:.2f}% (drift {drift*100:.2f}%)")
    if not still_real:
        why = f"edge collapsed to {fresh_gross*100:.2f}% on re-fetch"
    elif not in_band:
        why = f"re-fetched edge {fresh_gross*100:.2f}% exceeds plausibility cap"
    elif not fresh_band_ok:
        why = f"a leg re-fetched outside the price band [{lo:.2f}, {hi:.2f}] (stale/phantom)"
    else:
        why = (f"edge moved beyond tolerance: {arb.gross_edge*100:.2f}% -> {fresh_gross*100:.2f}% "
               f"(drift {drift*100:.2f}% > {tol*100:.2f}%)")
    return RelookReport(DISPROVED, fresh_gross, drift, fresh, detail=why)


# --------------------------------------------------------------------------- #
# 3. synthesis
# --------------------------------------------------------------------------- #
def classify(arb, math: MathReport, relook: RelookReport | None) -> Verification:
    """Fuse the math gate, the boundary gate, and the double-look into a confidence.

    The boundary gate (boundaries.check_arb) is the one check the implied-probability
    math gate structurally can't make: a one-tick strike mismatch, a strict-vs-inclusive
    boundary hole (the 'Below X' both-lose trap), or a same-strike-but-different-underlying
    pair (Fed upper-bound vs midpoint). Those price almost identically, so they sail past
    the agreement check — but they're guaranteed losses, not arbs.
    """
    boundary = boundaries.check_arb(arb)
    # A definitely-broken hedge — a both-lose gap, or legs that measure different
    # underlyings — is never an opportunity. Reject it ahead of the price checks so a
    # guaranteed-loss pair can't be surfaced as an arb.
    if boundary.fatal:
        return Verification(arb, math, relook, REJECTED, [f"boundary: {boundary.reason}"])
    if not math.ok:
        return Verification(arb, math, relook, REJECTED, math.reasons)
    if relook is None:
        return Verification(arb, math, relook, REVIEW, ["double-look not run — math only"])
    if relook.status == HELD:
        # Math + re-look both pass. CONFIRM only when the boundary is a PROVABLE clean
        # hedge; an unverified resolution convention (UNPROVABLE) stays REVIEW so the
        # pair is surfaced but never auto-trusted as a guaranteed $1.
        if boundary.status == boundaries.UNPROVABLE:
            return Verification(arb, math, relook, REVIEW, [f"boundary unverified: {boundary.reason}"])
        return Verification(arb, math, relook, CONFIRMED, [])
    if relook.status == UNAVAILABLE:
        return Verification(arb, math, relook, REVIEW, [relook.detail])
    return Verification(arb, math, relook, REJECTED, [relook.detail])


# --------------------------------------------------------------------------- #
# 4. batch orchestration (open venue clients once, verify all candidates)
# --------------------------------------------------------------------------- #
async def verify_candidates(arbs: list, *, clients=None) -> list[Verification]:
    """Math-gate every arb, then double-look the math-passers.

    `clients`: an optional shared venue-client holder (venue_clients.VenueClients) opened
    once by the live loop. When provided, the double-look reuses those already-open clients
    — so the IBKR Gateway isn't re-connected every pass and the ForecastEx contract/quote
    caches stay warm — and does NOT close them (the loop owns their lifecycle). When None
    (standalone / tests), this opens each venue client itself and closes it after, exactly
    as before. When double-look is disabled or a venue client can't be opened, math-passing
    arbs degrade to REVIEW rather than being dropped.
    """
    # Math first — it's free and lets us skip re-fetching obvious junk.
    math_by_id = {id(a): evaluate_math(a) for a in arbs}
    survivors = [a for a in arbs if math_by_id[id(a)].ok]

    relooks: dict[int, RelookReport | None] = {id(a): None for a in arbs}

    # Cap the (networked) re-look to the K highest-edge survivors; the rest stay math-only
    # (REVIEW), which is still alertable. Bounds per-pass re-fetch cost on a wide scan.
    to_relook = sorted(survivors, key=lambda a: -a.net_edge)
    if config.RELOOK_TOP_K > 0:
        to_relook = to_relook[:config.RELOOK_TOP_K]

    if config.DOUBLE_LOOK_ENABLED and to_relook:
        owns_clients = clients is None
        if owns_clients:
            needed = {leg.platform for a in to_relook for leg in a.legs}
            kc = pc = fx = None
            # Open each venue client independently so one venue being down (e.g. the IB
            # Gateway offline) only makes ITS legs UNAVAILABLE, not the whole batch.
            if "kalshi" in needed and config.KALSHI_API_KEY_ID:
                kc = await _open_client("kalshi")
            if "polymarket" in needed:
                # No key gate: polymarket_clob.PolymarketCLOB is a public read client
                # (no wallet, no API key) — see its module docstring.
                pc = await _open_client("polymarket")
            if "forecastex" in needed and config.FORECASTEX_ENABLED:
                fx = await _open_client("forecastex")
        else:
            kc, pc, fx = clients.kalshi, clients.polymarket, clients.forecastex
        try:
            for a in to_relook:
                relooks[id(a)] = await double_look(
                    a, kalshi_client=kc, forecastex_client=fx, polymarket_client=pc,
                )
        finally:
            if owns_clients:
                for c in (kc, pc, fx):
                    if c is not None:
                        try:
                            await c.__aexit__(None, None, None)
                        except Exception:  # noqa: BLE001 — best-effort close
                            pass

    return [classify(a, math_by_id[id(a)], relooks[id(a)]) for a in arbs]


async def _open_client(platform: str):
    """Open one venue client for re-fetching, or None if it can't connect."""
    try:
        if platform == "kalshi":
            import kalshi_api
            return await kalshi_api.KalshiClient().__aenter__()
        if platform == "polymarket":
            import polymarket_clob
            return await polymarket_clob.PolymarketCLOB().__aenter__()
        if platform == "forecastex":
            import forecastex_api
            return await forecastex_api.ForecastExClient().__aenter__()
    except Exception as e:  # noqa: BLE001 — a down venue -> its legs simply can't be reconfirmed
        print(f"double-look: {platform} client unavailable: {type(e).__name__}: {e}")
    return None
