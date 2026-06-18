"""Resolution-boundary model for cross-venue (Kalshi <-> ForecastEx) hedges.

WHY THIS MODULE EXISTS
----------------------
A binary "arb" buys YES on one venue and NO on the other so that exactly one leg
always pays $1. That only holds if the two legs are TRUE complements of the same
real-world outcome. The pure-math gate (verifier.evaluate_math) checks that the
two legs price nearly the SAME probability — but it CANNOT see a one-tick boundary
mismatch: two adjacent strikes (e.g. "above 4.0" vs "above 4.1") price almost
identically, so the implied-probability check passes while the legs leave a hole.
When the underlying prints exactly in that hole, BOTH legs lose — a guaranteed
loss dressed up as free money.

This module encodes the EXACT resolution conventions (verified from the binding
contract PDFs, cited below) and reconstructs each leg's real pay-region, so the
verifier can require a provable no-gap partition before a pair is CONFIRMED.

VERIFIED CONVENTIONS (binding contract terms, 2026-06 research)
--------------------------------------------------------------
Kalshi "Above X%" threshold markets (U-3, CPI YoY, Fed) resolve YES iff the value
is STRICTLY greater than X. The boundary value X resolves NO.
  - U-3 (KXU3): "Payout Criterion ... Expiration Values that are strictly greater
    than <percent>"  -> kalshi-public-docs.s3.amazonaws.com/contract_terms/U3.pdf
  - Fed (KXFED): "... strictly <greater than/less than> <percent>"  -> FED.pdf;
    underlying = target-range UPPER BOUND.
  - CPI YoY (KXCPIYOY): strict ">" (inferred from the sister CPI.pdf "strictly
    greater than" + customer copy; the YoY PDF's clause is templated). Safe either
    way for the "above" pairing — see the inclusivity note in _kalshi_region.

ForecastEx "exceed X" / "set above X" contracts resolve YES iff the value is
STRICTLY greater than X; at exactly X the Outcome is "No", so:
    YES / call (right 'C', the "above" leg): pays $1 iff value  >  X   (strict)
    NO  / put  (right 'P', the "below" leg): pays $1 iff value  <= X   (INCLUSIVE)
The boundary value X belongs to the NO/put side.
  - UNR (unemployment): "Will the US Unemployment Rate exceed [#.#%] ...?"
    -> data.forecastex.com/regulatory/UNRTermsandConditions.pdf
  - CPIY/CPIC: "... exceed [#.#%] ..."  -> CPIYTermsandConditions.pdf
  - FF (Fed funds): "... set above [#.##%] ..."; underlying = target-range MIDPOINT
    -> FFTermsandConditions.pdf

NOTE — this REVERSES the older in-code comments (range_replication.py used to say
the put pays "x < s"). The put is inclusive of the strike (x <= s); the call is the
strict side (x > s). The asymmetry is exactly what creates / closes boundary holes.

THE TWO LOAD-BEARING CONSEQUENCES
---------------------------------
1. ABOVE pair (same strike): Kalshi-YES "above X" (x > X) hedged by ForecastEx-NO
   "exceed X" (x <= X) is an EXACT complement — both use strict ">" on the same
   number, so the boundary X lands on NO for both venues. SAME-STRIKE IS CORRECT;
   never offset the strike by a tick.
2. BELOW pair (same strike): Kalshi-YES "below C" (x < C, strict less) hedged by
   the ForecastEx call (x > C) leaves a HOLE at exactly x = C — both lose. The
   correct below-hedge pairs against the ForecastEx PUT (x <= C) on the other side.

FED is special: Kalshi reads the target-range UPPER BOUND, ForecastEx reads the
MIDPOINT. Same strike number => different real thresholds (e.g. range 4.25-4.50 =>
Kalshi 4.50 vs ForecastEx 4.375). Not hedgeable without a conversion — treated as
INCOMPATIBLE here.

This module is PURE (no network, no DB). It reads an arb's legs (platform,
market_id, side) and a small convention table, and returns a verdict.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from forecastex_api import parse_fx_market_id


def _series_of(ticker: str) -> str:
    """Kalshi series = the segment before the first '-' (KXU3-26SEP-T4.0 -> KXU3).

    Inlined (rather than importing discovery.series_of) so this module stays free of a
    discovery <-> boundaries import cycle — discovery.build_pair_plan imports this module.
    """
    return (ticker or "").split("-", 1)[0]

# ---- verdict statuses ----
OK = "OK"                      # legs provably tile the line with no gap -> may be CONFIRMED
GAP = "GAP"                    # a value exists where BOTH legs lose -> guaranteed-loss false arb
INCOMPATIBLE = "INCOMPATIBLE"  # legs measure different underlyings (e.g. Fed upper vs midpoint)
UNPROVABLE = "UNPROVABLE"      # convention unknown / strike unparseable -> can't prove a hedge
NA = "NA"                      # boundary check doesn't apply (not a Kalshi<->FX threshold pair)


@dataclass(frozen=True)
class BoundaryVerdict:
    status: str
    reason: str

    @property
    def fatal(self) -> bool:
        """A definitely-broken hedge: a both-lose gap or mismatched underlyings."""
        return self.status in (GAP, INCOMPATIBLE)

    @property
    def confirmable(self) -> bool:
        """Whether this verdict permits a CONFIRMED verdict (OK, or not applicable)."""
        return self.status in (OK, NA)


# --------------------------------------------------------------------------- #
# Convention table: contract identity -> underlying id (for hedge compatibility)
# --------------------------------------------------------------------------- #
# Two legs can only hedge if they settle on the SAME underlying number. The id is
# an opaque tag; two contracts hedge iff their ids are equal. Series/symbols absent
# from these tables are UNKNOWN -> the verifier downgrades the pair to REVIEW rather
# than trusting an unverified convention. Extend a row only once its contract terms
# are confirmed (see module docstring for the verified set).
_KALSHI_UNDERLYING = {
    "KXU3": "us_u3_sa",                 # SA U-3, BLS Employment Situation
    "KXCPIYOY": "us_cpi_yoy_nsa",       # CPI-U NSA, 12-month change
    "KXCPICOREYOY": "us_corecpi_yoy_nsa",
    "KXFED": "us_fed_upper",            # target-range UPPER BOUND
    "KXFEDDECISION": "us_fed_action",   # hike/cut/no-change action market (no numeric threshold)
}
_FORECASTEX_UNDERLYING = {
    "UNR": "us_u3_sa",
    "CPIY": "us_cpi_yoy_nsa",
    "CPIC": "us_corecpi_yoy_nsa",
    "FF": "us_fed_mid",                 # target-range MIDPOINT (!= Kalshi upper bound)
    "FFDEC": "us_fed_mid",              # any FX Fed product: midpoint-based, not the Kalshi upper bound
}


def kalshi_underlying(series: str) -> str | None:
    return _KALSHI_UNDERLYING.get(series)


def forecastex_underlying(symbol: str) -> str | None:
    return _FORECASTEX_UNDERLYING.get(symbol)


def plan_pair_incompatible(kalshi_series: str, forecastex_symbol: str) -> bool:
    """True iff BOTH conventions are known AND they settle on different underlyings.

    Used by discovery.build_pair_plan to skip emitting a doomed cross-underlying pair
    (the Fed upper-bound-vs-midpoint trap) at the source. Unknown conventions return
    False here (don't suppress at plan time) — the verifier still downgrades them to
    REVIEW so an unverified pair can never be silently CONFIRMED.
    """
    ku = kalshi_underlying(kalshi_series)
    fu = forecastex_underlying(forecastex_symbol)
    return ku is not None and fu is not None and ku != fu


# --------------------------------------------------------------------------- #
# Interval model: a pay-region is a union of intervals on the extended reals.
# Each interval is (lo, lo_incl, hi, hi_incl) with lo/hi possibly -inf/+inf.
# --------------------------------------------------------------------------- #
_NEG_INF = float("-inf")
_POS_INF = float("inf")


def _upper(strike: float, inclusive: bool) -> tuple[float, bool, float, bool]:
    """Region {x : x > strike} (inclusive=False) or {x : x >= strike} (inclusive=True)."""
    return (strike, inclusive, _POS_INF, False)


def _lower(strike: float, inclusive: bool) -> tuple[float, bool, float, bool]:
    """Region {x : x < strike} (inclusive=False) or {x : x <= strike} (inclusive=True)."""
    return (_NEG_INF, False, strike, inclusive)


def covers_real_line(intervals: list[tuple[float, bool, float, bool]]) -> tuple[bool, str]:
    """Do these intervals cover the ENTIRE real line with no gap? -> (ok, reason).

    A 'gap' is any real value covered by no interval — i.e. a point where every leg
    loses. Overlaps are fine (a value where two legs both pay is extra profit, never
    a loss). Endpoint inclusivity is handled exactly so a single uncovered point
    (e.g. {C} between x<C and x>C) is detected as a gap.
    """
    if not intervals:
        return False, "no legs"
    # Sort by lower edge; at equal lower edge, an inclusive start sorts first.
    ivs = sorted(intervals, key=lambda iv: (iv[0], 0 if iv[1] else 1))

    reach: float = _NEG_INF
    reach_incl = True
    started = False
    for lo, lo_incl, hi, hi_incl in ivs:
        if not started:
            if lo != _NEG_INF:
                return False, f"uncovered below {lo}"
            reach, reach_incl, started = hi, hi_incl, True
            continue
        # Does this interval connect to the coverage reached so far (no gap)?
        connects = lo < reach or (lo == reach and (reach_incl or lo_incl))
        if not connects:
            return False, f"both-lose gap at/just below {lo}"
        # Extend the reach if this interval goes further right.
        if hi > reach or (hi == reach and hi_incl and not reach_incl):
            reach, reach_incl = hi, hi_incl
        if reach == _POS_INF:
            return True, ""
    return (reach == _POS_INF), ("" if reach == _POS_INF else f"uncovered above {reach}")


# --------------------------------------------------------------------------- #
# Per-leg pay-region reconstruction
# --------------------------------------------------------------------------- #
def _forecastex_region(strike: float, side: str, flip: bool):
    """Real pay-region for a ForecastEx leg, accounting for the Yes/No `flip`.

    The contract is "exceed s": the call (right 'C') pays x > s (strict); the put
    (right 'P') pays x <= s (inclusive). get_orderbook(flip=True) swaps which one is
    recorded as the 'yes'/'no' side (forecastex_api._book_from_tickers), so:
        flip=False: side 'yes' -> call (x>s),  side 'no' -> put (x<=s)
        flip=True : side 'yes' -> put  (x<=s), side 'no' -> call (x>s)
    """
    is_call = (side == "yes") != flip  # XOR: 'yes' is the call unless flipped
    return _upper(strike, inclusive=False) if is_call else _lower(strike, inclusive=True)


def _kalshi_region(direction: str, strike: float, side: str):
    """Real pay-region for a Kalshi threshold leg.

    'above' (strike_type 'greater'): YES pays x > strike (strict), NO pays x <= strike.
    'below' (strike_type 'less'):     YES pays x < strike (strict), NO pays x >= strike.

    Inclusivity note: Kalshi's strict ">" for the YoY-CPI "above" leg is inferred, not
    verbatim. It doesn't matter for the ABOVE pairing: if Kalshi were inclusive (x>=X)
    instead, the same-strike hedge would merely OVERLAP at X (both pay) rather than gap —
    still safe. The strict reading is the conservative one for gap-detection.
    """
    if direction == "above":
        return _upper(strike, inclusive=False) if side == "yes" else _lower(strike, inclusive=True)
    # below
    return _lower(strike, inclusive=False) if side == "yes" else _upper(strike, inclusive=True)


# Trailing '-T<number>' threshold token, allowing a NEGATIVE strike (deflationary CPI
# buckets list e.g. '...-T-0.5'). Anchored at end so it's the bucket's own threshold,
# not an interior 'T'. A binary/undated event ('controlh') simply doesn't match.
_KALSHI_STRIKE_RE = re.compile(r"-T(-?\d+(?:\.\d+)?)$", re.IGNORECASE)


def _parse_kalshi_strike(ticker: str) -> float | None:
    """Threshold strike from a Kalshi bucket ticker, e.g. 'KXU3-26SEP-T4.0' -> 4.0.

    Returns None for a binary/undated event (no trailing '-T<num>' token, e.g.
    'controlh') or a range ticker, which the caller treats as 'no threshold to check' (NA).
    """
    m = _KALSHI_STRIKE_RE.search(ticker or "")
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Top-level: judge one detected arb's boundary safety
# --------------------------------------------------------------------------- #
def check_arb(arb) -> BoundaryVerdict:
    """Boundary verdict for a detected arb (see module docstring for statuses).

    Scope: the binary 1-YES + 1-NO cross-venue pair where one leg is Kalshi and the
    other ForecastEx, and BOTH carry a numeric threshold strike. Anything else (binary
    control events with no strike, multi-leg shapes, non-Kalshi/FX venue pairs) returns
    NA — boundary inclusivity simply doesn't apply, so behaviour is unchanged.
    """
    if getattr(arb, "arb_kind", "binary_pair") != "binary_pair":
        return BoundaryVerdict(NA, "not a binary_pair shape")
    legs = list(getattr(arb, "legs", []))
    if len(legs) != 2:
        return BoundaryVerdict(NA, f"{len(legs)} legs (expected 2)")

    kalshi = next((leg for leg in legs if leg.platform == "kalshi"), None)
    fx = next((leg for leg in legs if leg.platform == "forecastex"), None)
    if kalshi is None or fx is None:
        return BoundaryVerdict(NA, "not a kalshi<->forecastex pair")

    fx_symbol, fx_strike, _month, fx_flip = parse_fx_market_id(fx.market_id)
    k_strike = _parse_kalshi_strike(kalshi.market_id)
    if k_strike is None or fx_strike is None:
        # A binary event (party control, recession) has no threshold to compare.
        return BoundaryVerdict(NA, "no numeric strike on one/both legs (binary event)")

    k_series = _series_of(kalshi.market_id)
    ku = kalshi_underlying(k_series)
    fu = forecastex_underlying(fx_symbol)
    if ku is None or fu is None:
        return BoundaryVerdict(
            UNPROVABLE,
            f"unverified resolution convention (kalshi {k_series}={ku}, forecastex {fx_symbol}={fu})",
        )
    if ku != fu:
        return BoundaryVerdict(
            INCOMPATIBLE,
            f"different underlyings: kalshi {k_series} settles on {ku}, forecastex {fx_symbol} on {fu} "
            f"(e.g. Fed upper-bound vs midpoint) — same strike != same threshold",
        )

    # The Kalshi leg's direction comes from the FX leg's flip bit. This is sound ONLY
    # because flip is welded to strike_type at the source: discovery.build_pair_plan emits
    # fx_side='flip' iff strike_type=='less' (below) and 'same' iff 'greater' (above), and
    # ingest bakes that bit into the FX market_id. INVARIANT: if you ever decouple flip
    # from strike_type in build_pair_plan, this derivation breaks — plumb the real
    # strike_type onto the leg instead of trusting flip.
    direction = "below" if fx_flip else "above"
    k_region = _kalshi_region(direction, k_strike, kalshi.side)
    fx_region = _forecastex_region(fx_strike, fx.side, fx_flip)

    ok, why = covers_real_line([k_region, fx_region])
    if ok:
        return BoundaryVerdict(OK, f"complementary {direction} hedge at strike {k_strike}/{fx_strike}")
    return BoundaryVerdict(
        GAP,
        f"{direction} pair leaves a both-lose hole ({why}): "
        f"kalshi {kalshi.side}@{k_strike} vs forecastex {fx.side}@{fx_strike}"
        + (" (flip)" if fx_flip else ""),
    )
