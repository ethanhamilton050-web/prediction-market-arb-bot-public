"""Execution + hedge/bailout engine.

Implements research/hedge-bailout.md: the pre-flight checklist, per-pair-type
placement order, time-stops, sizing rules, and Bailout Playbooks A-E.

SAFETY MODEL (two independent gates, both must pass to place a real order):
  1. config.EXECUTION_ENABLED must be true. It defaults to FALSE — the bot runs
     detection-only (build order step 10) until the operator flips it.
  2. event_matcher.gate(...) must return VALIDATED for the arb's legs, and the
     pair's approved_for_max_position must cover the stake.

The decision functions (preflight_check, choose_time_stop, decide_bailout,
size_arb) are pure so they can be unit-tested without any network or keys.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

import config
import database
import event_matcher
import fees

# Time-stop seconds from "decide to execute" to "both legs confirmed", by pair type.
TIME_STOP_SEC = {
    ("kalshi", "polymarket"): 10,
    ("forecastex", "kalshi"): 15,
    ("kalshi", "forecastex"): 15,
    ("kalshi", "sportsbook"): 30,        # pre-game; manual sportsbook leg dominates
}
DEFAULT_TIME_STOP_SEC = 30


def choose_time_stop(platforms: tuple[str, ...]) -> int:
    key = tuple(sorted(platforms))
    for k, v in TIME_STOP_SEC.items():
        if tuple(sorted(k)) == key:
            return v
    return DEFAULT_TIME_STOP_SEC


@dataclass
class PreflightResult:
    ok: bool
    reasons: list[str] = field(default_factory=list)

    def fail(self, reason: str) -> None:
        self.ok = False
        self.reasons.append(reason)


def preflight_check(arb, verdict: str, pair=None, *, spec_flagged: bool = False) -> PreflightResult:
    """The bot-enforced pre-flight checklist (research/hedge-bailout.md).

    Any failure => abort (no leg placed). Pure: pass in the already-fetched arb,
    its gate verdict, and the matched approved pair.
    """
    res = PreflightResult(ok=True)

    if not config.EXECUTION_ENABLED:
        res.fail("EXECUTION_ENABLED is false (detection-only mode)")

    if verdict != event_matcher.VALIDATED:
        res.fail(f"pair not VALIDATED (verdict={verdict})")

    if pair is None:
        res.fail("no approved-pair record matched")
    else:
        if pair.approved_for_max_position <= 0 or arb.total_stake > pair.approved_for_max_position:
            res.fail(
                f"stake {arb.total_stake:.2f} exceeds approved max "
                f"{pair.approved_for_max_position:.2f}"
            )

    # Edge floor for the bucket (sizing rule 4).
    if not arb.meets_floor:
        res.fail(f"net edge {arb.net_edge:.4f} below floor for {arb.tax_bucket}")

    # Tax-mode gate for cross-bucket (memory/default-tax-strategy.md).
    if arb.tax_bucket == "cross_bucket" and not config.cross_bucket_allowed(arb.gross_edge):
        res.fail(f"cross-bucket blocked under OPERATOR_TAX_MODE={config.OPERATOR_TAX_MODE}")

    # Risk budget (sizing rule 3): per-arb stake <= PER_ARB_RISK_PCT of bankroll.
    max_risk = config.BANKROLL_USD * (config.PER_ARB_RISK_PCT / 100.0)
    if arb.total_stake > max_risk > 0:
        res.fail(f"stake {arb.total_stake:.2f} exceeds per-arb risk budget {max_risk:.2f}")

    # Depth: each leg needs enough size for its contracts (sizing rule 1 already
    # capped to 50% of thinner side; here we just confirm non-zero contracts).
    for leg in arb.legs:
        if leg.contracts <= 0:
            res.fail(f"{leg.platform}/{leg.side} has zero sizeable contracts")
        if leg.size is not None and leg.contracts > leg.size:
            res.fail(f"{leg.platform}/{leg.side} contracts exceed visible depth")

    if spec_flagged:
        res.fail("active spec-change flag on a leg within last 24h")

    return res


def order_legs(arb):
    """Return legs in placement order (research/hedge-bailout.md "by pair type").

    Rejection-prone leg FIRST. For Kalshi<->sportsbook, sportsbook goes first
    (slow + 10-20% requote); if it rejects, no Kalshi exposure. For all-API pairs
    (Kalshi<->Polymarket) order is near-simultaneous with FOK on each, but we still
    return a deterministic order for sequencing.
    """
    def rank(leg):
        return {"sportsbook": 0, "forecastex": 1, "polymarket": 2, "kalshi": 3}.get(leg.platform, 5)
    return sorted(arb.legs, key=rank)


def decide_bailout(entry_price: float, current_best_bid: float, contracts: float,
                   position_value: float) -> dict:
    """Playbook B decision: did the Kalshi leg fill but the hedge reject?

    Sell immediately if the loss to unwind exceeds the bailout budget; otherwise
    hold briefly and retry the hedge. Returns the decision + numbers. Pure.
    """
    unwind_loss = (entry_price - current_best_bid) * contracts
    budget = position_value * (config.BAILOUT_BUDGET_PCT / 100.0)
    sell_now = unwind_loss > budget
    return {
        "action": "sell_market_now" if sell_now else "hold_and_retry_hedge_once",
        "unwind_loss": unwind_loss,
        "bailout_budget": budget,
        "exceeds_budget": sell_now,
    }


def size_arb(arb, *, bankroll: float | None = None, max_stake: float | None = None) -> float:
    """Final stake after all sizing caps (rules 1-4). Returns dollars of stake.

    Caps: per-arb risk budget, MAX_STAKE_USD, and (already applied in the scanner)
    50% of thinner-side depth. Floors at 0 if below economic minimum.
    """
    bankroll = bankroll if bankroll is not None else config.BANKROLL_USD
    max_stake = max_stake if max_stake is not None else config.MAX_STAKE_USD
    risk_cap = bankroll * (config.PER_ARB_RISK_PCT / 100.0)
    depth_cap = arb.max_contracts * arb.cost_per_pair if arb.cost_per_pair else 0.0
    stake = min(arb.total_stake, max_stake, risk_cap, depth_cap or arb.total_stake)
    if not arb.meets_floor:
        return 0.0
    return max(stake, 0.0)


# --------------------------------------------------------------------------- #
# Live execution (build order step 11)
# --------------------------------------------------------------------------- #
# The pure decision functions above (preflight_check, order_legs,
# choose_time_stop, decide_bailout, size_arb) are the policy. The functions below
# are the I/O orchestration that drives real venue clients. Everything stays behind
# preflight -> EXECUTION_ENABLED, so this code is inert until the operator flips it.
#
# SAFETY: even with EXECUTION_ENABLED true, orders only reach *real money* when
# KALSHI_ENV=prod AND the IBKR Gateway is on a live port (4001/7496). Demo/paper
# (KALSHI_ENV=demo, port 4002/7497) exercises this whole path with no real funds —
# that is the intended way to first validate it end to end.

_FILLED = "filled"


@dataclass
class LegOutcome:
    """Normalized result of placing one leg, venue-agnostic."""
    platform: str
    market_id: str
    side: str
    intended_price: float
    intended_contracts: float
    status: str = "pending"        # filled|partial|unknown|rejected|cancelled|error|skipped
    fill_price: float | None = None
    fill_size: float | None = None
    order_id: str | None = None
    latency_ms: int | None = None
    error: str | None = None

    @property
    def filled(self) -> bool:
        return self.status == _FILLED

    @property
    def slippage(self) -> float | None:
        if self.fill_price is None:
            return None
        return self.fill_price - self.intended_price


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _coerce_outcome(resp: dict, leg) -> LegOutcome:
    """Map a venue's normalized response dict onto a LegOutcome.

    Kalshi/Polymarket/ForecastEx return slightly different raw shapes; each venue's
    place_order is responsible for emitting {status, filled, fill_price, fill_size,
    order_id}. This tolerates missing keys so a weird response degrades to 'rejected'
    rather than crashing the loop.
    """
    status = str(resp.get("status") or "").lower()
    filled = bool(resp.get("filled")) or status in ("filled", "executed", "matched")
    # 'partial'/'unknown' are deliberate not-fully-filled terminal states the venue
    # clients compute (ForecastExClient.place_order, _normalize_kalshi): a partial hold
    # still reports filled=True ("any contracts actually held"), because the caller must
    # unwind/escalate it, never treat it as a clean fill. Preserve the string instead of
    # collapsing it to _FILLED just because `filled` is truthy.
    if status in ("partial", "unknown"):
        out_status = status
    elif filled:
        out_status = _FILLED
    else:
        out_status = status or "rejected"
    return LegOutcome(
        platform=leg.platform, market_id=leg.market_id, side=leg.side,
        intended_price=leg.price, intended_contracts=leg.contracts,
        status=out_status,
        fill_price=resp.get("fill_price"),
        fill_size=resp.get("fill_size") if resp.get("fill_size") is not None else (leg.contracts if filled else 0.0),
        order_id=str(resp.get("order_id")) if resp.get("order_id") else None,
    )


async def _place_one(leg, client) -> LegOutcome:
    """Place a single leg via its venue client (FOK buy). Never raises."""
    count = int(round(leg.contracts))
    base = LegOutcome(platform=leg.platform, market_id=leg.market_id, side=leg.side,
                      intended_price=leg.price, intended_contracts=leg.contracts)
    if count <= 0:
        base.status, base.error = "error", "rounded contract count <= 0"
        return base

    start = time.monotonic()
    try:
        if leg.platform == "kalshi":
            resp = await client.place_order(
                ticker=leg.market_id, side=leg.side, action="buy", count=count,
                price_dollars=f"{leg.price:.2f}", time_in_force="fill_or_kill")
            resp = _normalize_kalshi(resp, leg)
        elif leg.platform == "forecastex":
            resp = await client.place_order(
                symbol=leg.market_id, side=leg.side, count=count,
                limit_price=leg.price, time_in_force="FOK")
        else:
            base.status, base.error = "error", f"unsupported platform {leg.platform!r}"
            return base
    except Exception as e:  # noqa: BLE001 — a venue error is a rejected leg, not a crash
        # A Kalshi write that MAY have reached the matching engine (timeout after
        # send, lost response, 5xx) cannot be booked as a clean no-fill — the FOK
        # could have matched server-side. Route it to the same 'unknown' →
        # manual-review escalation ForecastEx uses (R13) instead of clean-abort.
        ambiguous = leg.platform == "kalshi" and _kalshi_write_ambiguous(e)
        base.status, base.error = ("unknown" if ambiguous else "error"), str(e)
        base.latency_ms = int((time.monotonic() - start) * 1000)
        return base

    out = _coerce_outcome(resp, leg)
    out.latency_ms = int((time.monotonic() - start) * 1000)
    return out


def _kalshi_write_ambiguous(e: Exception) -> bool:
    """Did this order-write failure leave the fill state unknowable?

    Provably zero exposure (→ clean abort is safe): a connect-phase failure
    (request never reached the venue) or a 4xx response (venue refused it).
    Everything else — read timeout, lost response, 5xx, protocol error — means
    the POST may have matched after we lost the answer, so the caller must
    escalate instead of asserting no fill. Unrecognized errors default to
    ambiguous: a false manual-review alert beats a phantom clean abort.
    """
    if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
        return False
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code >= 500
    return True


def _kalshi_fill_count(resp: dict) -> float | None:
    """Filled contract count from a Kalshi order response, or None if none was reported.

    Returns None — NOT 0 — when the field is absent, so callers can tell "no count
    reported" apart from a genuine zero fill and never paper a zero/partial over as full.
    """
    if not isinstance(resp, dict):
        return None
    order = resp.get("order", resp)
    fc = order.get("fill_count")
    if fc is None:
        fc = resp.get("fill_size")
    return float(fc) if fc is not None else None


def _normalize_kalshi(resp: dict, leg) -> dict:
    """Coerce a Kalshi/Polymarket order response into the common shape.

    VERIFY before live: confirm exact fields against the Kalshi order response
    (research/kalshi-api-spec.md). Kalshi wraps the order under 'order'; an FOK
    that fully matches reports an 'executed'/'filled' status. We read avg fill
    where present and fall back to the limit price.
    """
    order = resp.get("order", resp) if isinstance(resp, dict) else {}
    status = str(order.get("status") or resp.get("status") or "").lower()
    status_says_filled = status in ("executed", "filled", "matched") or bool(resp.get("filled"))
    fc = _kalshi_fill_count(resp)
    # Only fall back to intended size when the venue reported NO count at all; an EXPLICIT
    # 0 (or a partial) must never be promoted to a full fill — that would book a phantom
    # hedge at a size never bought. A leg counts as filled iff a positive quantity exists.
    fill_size = (float(leg.contracts) if status_says_filled else 0.0) if fc is None else fc
    filled = fill_size > 0
    fill_price = order.get("avg_fill_price") or order.get("fill_price") or resp.get("fill_price")
    if fill_price is not None:
        fill_price = float(fill_price)
        if fill_price > 1.5:  # cents -> dollars
            fill_price /= 100.0
    if not filled:
        out_status = "rejected"
    elif fill_size + 1e-9 < float(leg.contracts):
        out_status = "partial"
    else:
        out_status = "filled"
    return {
        "order_id": order.get("order_id") or resp.get("order_id"),
        "status": out_status,
        "filled": filled,
        "fill_price": fill_price if fill_price is not None else (leg.price if filled else None),
        "fill_size": fill_size,
    }


def _sell_price(orderbook, side: str) -> float | None:
    """Best price to SELL `side` into, from a venue OrderBook of ask ladders.

    Binary identity: selling YES == buying NO, so the YES bid = 1 - best NO ask
    (and vice-versa). Returns None if the opposing book is empty.
    """
    opp = orderbook.best_no_ask() if side == "yes" else orderbook.best_yes_ask()
    if not opp:
        return None
    return 1.0 - opp[0]


def _realized_edge(outcomes: list[LegOutcome]) -> float:
    """Locked edge implied by the ACTUAL fills (fraction of stake). Pre-settlement.

    A filled leg whose venue omitted the fill price costs the FOK LIMIT price
    (a fill can't be worse than its limit) — a worst-case bound on the edge.
    Never $0: a free leg would overstate the edge we announce and store.
    """
    legs = [{"platform": o.platform, "contracts": o.fill_size or 0.0,
             "price": o.fill_price or o.intended_price} for o in outcomes if o.filled]
    if not legs:
        return 0.0
    stake = sum(o["price"] * o["contracts"] for o in legs)
    contracts = min(o["contracts"] for o in legs)
    gross_payout = contracts * 1.0  # $1 per locked pair
    return fees.net_edge(legs, stake, gross_payout) if stake > 0 else 0.0


def _record_leg(position_id: int, o: LegOutcome) -> None:
    database.insert_leg(
        position_id=position_id, platform=o.platform, market_id=o.market_id, side=o.side,
        intended_price=o.intended_price, fill_price=o.fill_price,
        intended_size=o.intended_contracts, fill_size=o.fill_size,
        slippage=o.slippage, latency_ms=o.latency_ms, order_id=o.order_id, status=o.status)


async def _alert(alert_type: str, title: str, body: str) -> None:
    """Fire-and-forget execution alert (lazy import so pure functions stay importable)."""
    try:
        import discord_alerter
        await discord_alerter.send(alert_type, title, body)
    except Exception:  # noqa: BLE001 — alerting must never break execution
        pass


def _spec_flagged(arb) -> bool:
    """True if either leg's market has an uncleared spec-change flag (Playbook E)."""
    for leg in arb.legs:
        if database.active_spec_flags(leg.market_id):
            return True
    return False


async def _ensure_clients(arb, provided: dict) -> tuple[dict, list]:
    """Return (clients-by-platform, created-list). Builds trade-ready clients for any
    platform in the arb that the caller didn't inject; created ones are returned so
    the caller can close them."""
    clients = dict(provided)
    created: list = []
    for plat in {leg.platform for leg in arb.legs}:
        if clients.get(plat) is not None:
            continue
        if plat == "kalshi":
            from kalshi_api import KalshiClient
            c = await KalshiClient().__aenter__()
        elif plat == "forecastex":
            from forecastex_api import ForecastExClient
            c = await ForecastExClient(readonly=False).__aenter__()  # readonly off to trade
        else:
            continue  # polymarket trade path returns with py-clob-client (read path: polymarket_clob)
        clients[plat] = c
        created.append(c)
    return clients, created


async def _close_clients(created: list) -> None:
    for c in created:
        try:
            await c.__aexit__(None, None, None)
        except Exception:  # noqa: BLE001
            pass


async def execute_arb(arb, verdict, pair, *, kalshi_client=None, forecastex_client=None,
                      polymarket_client=None, spec_flagged: bool | None = None) -> dict:
    """Attempt to execute a validated arb. Returns a rich outcome dict.

    Flow (all-API FOK pair, e.g. Kalshi<->ForecastEx):
      1. preflight_check (enforces EXECUTION_ENABLED, VALIDATED, floors, risk, depth,
         spec freeze). Any failure => {'placed': False, reasons:[...]}, no order sent.
      2. Open a position row; place legs in order_legs() order (rejection-prone first)
         with FOK on each, under the pair's time-stop.
      3. Branch on fills:
           - both filled            -> position OPEN, failure_mode 1 (or 2 if slippage)
           - first leg not filled   -> clean abort, no exposure (failure_mode 3)
           - a later leg rejected   -> Playbook B/E bailout on the filled leg (#4)
           - time-stop with a fill  -> bailout the filled leg

    Clients are injected in tests / by a long-running caller; if omitted, trade-ready
    clients are built from config (KALSHI_ENV/IBKR ports decide demo-vs-live).
    """
    if spec_flagged is None:
        spec_flagged = _spec_flagged(arb)

    pre = preflight_check(arb, verdict, pair, spec_flagged=spec_flagged)
    if not pre.ok:
        if spec_flagged:
            await _alert("spec_change", "[SPEC CHANGE — MANUAL REVIEW]",
                         f"{arb.canonical_event}: execution blocked, active spec-change flag.")
        return {"placed": False, "reasons": pre.reasons, "failure_mode": None}

    # Idempotency: never open a second position for an arb that already has one open. The
    # autonomous path re-fires the same arb on an edge bump or after a restart (the
    # in-memory dedup is volatile), so this DB check is the durable guard against double
    # exposure on the same legs.
    if database.open_position_exists(getattr(arb, "dedup_key", None)):
        return {"placed": False, "failure_mode": None,
                "reasons": [f"position already open for {getattr(arb, 'dedup_key', '?')}"]}

    clients, created = await _ensure_clients(
        arb, {"kalshi": kalshi_client, "forecastex": forecastex_client,
              "polymarket": polymarket_client})
    try:
        abort = await _revalidate(arb, clients)
        if abort is not None:
            return abort
        return await _run_execution(arb, pair, clients)
    finally:
        await _close_clients(created)


async def _revalidate(arb, clients: dict) -> dict | None:
    """Pre-execution re-confirm (R11). Prices were captured at DETECTION; for a manual
    approval the operator may click minutes later, and even autonomously a leg can move
    between detection and placement. Re-fetch live just before sending orders:
      - DISPROVED (edge demonstrably collapsed) -> abort, place nothing.
      - HELD -> overwrite each leg's price with the fresh quote so the FOK limit matches
        the live book the operator approved, not the stale detection snapshot.
      - UNAVAILABLE (couldn't re-fetch) -> proceed on the detection-time confirmation
        rather than blocking a real arb on a transient fetch hiccup.
    Returns an abort-outcome dict to STOP execution, or None to proceed.
    """
    try:
        import verifier
        relook = await verifier.double_look(
            arb, kalshi_client=clients.get("kalshi"),
            forecastex_client=clients.get("forecastex"),
            polymarket_client=clients.get("polymarket"))
    except Exception as e:  # noqa: BLE001 — a re-look failure must not crash execution
        print(f"pre-execution re-look skipped: {e}")
        return None
    if relook.status == verifier.DISPROVED:
        return {"placed": False, "failure_mode": None,
                "reasons": [f"pre-execution re-look disproved the edge: {relook.detail}"]}
    if relook.status == verifier.HELD and relook.fresh_prices:
        for leg in arb.legs:
            fp = relook.fresh_prices.get(f"{leg.platform}:{leg.market_id}:{leg.side}")
            if fp is not None:
                leg.price = fp
    return None


async def _run_execution(arb, pair, clients: dict) -> dict:
    # The open_position_exists() check in execute_arb is a fast-path, not an atomic
    # guard: two concurrent execute_arb calls for the same arb (a stale Discord
    # approval racing the autonomous scan loop) can both pass it during the awaits in
    # _ensure_clients/_revalidate, before either has inserted a row. The partial UNIQUE
    # index idx_pos_dedup_open_unique (database.py) is the real guard — it rejects the
    # loser of the race right here, before any order is placed.
    try:
        position_id = database.insert_position(
            arb_dedup_key=getattr(arb, "dedup_key", None),
            pair_id=pair.pair_id if pair else None, canonical_event=arb.canonical_event,
            tax_bucket=arb.tax_bucket, status="open", expected_edge=arb.net_edge,
            geo_state=config.OPERATOR_STATE)
    except sqlite3.IntegrityError:
        return {"placed": False, "failure_mode": None,
                "reasons": [f"position already open for "
                            f"{getattr(arb, 'dedup_key', '?')} (race)"]}

    ordered = order_legs(arb)
    deadline = time.monotonic() + choose_time_stop(arb.platforms)
    outcomes: list[LegOutcome] = []
    filled: list[LegOutcome] = []

    for leg in ordered:
        if time.monotonic() > deadline:
            o = LegOutcome(leg.platform, leg.market_id, leg.side, leg.price,
                           leg.contracts, status="skipped", error="time-stop elapsed")
            outcomes.append(o)
            _record_leg(position_id, o)
            break

        client = clients.get(leg.platform)
        if client is None:
            o = LegOutcome(leg.platform, leg.market_id, leg.side, leg.price,
                           leg.contracts, status="error", error="no client for platform")
            outcomes.append(o)
            _record_leg(position_id, o)
            break

        o = await _place_one(leg, client)
        outcomes.append(o)
        _record_leg(position_id, o)

        if o.filled:
            filled.append(o)
            continue
        if o.status == "partial":
            # Real (partial) exposure exists on this leg but its intended contract count
            # never fully filled — the hedge is incomplete. Route it into bailout on its
            # ACTUAL fill_size (unwind/flag the unmatched size), same as a later leg
            # rejecting after an earlier one filled. Never fold this into either the
            # "nothing filled -> clean abort" or the "all legs filled -> success" path.
            filled.append(o)
            return await _bailout(position_id, arb, clients, filled, outcomes)
        if o.status == "unknown":
            # The venue couldn't confirm a terminal state (cancel unacked) — we cannot
            # assert zero exposure on a buy-only venue. Stop and escalate to manual review
            # instead of clean-aborting (which would assume the leg didn't fill). R13.
            database.update_position(position_id, status="unhedged", failure_mode=4,
                                     bailout_invoked=0, closed_at=None)
            await _alert("unhedged", "[UNHEDGED — LEG STATUS UNKNOWN]",
                         f"{arb.canonical_event}: {o.platform}/{o.side} order status is UNKNOWN "
                         f"(write or cancel unconfirmed). Possible open position — MANUAL CHECK NEEDED.")
            return {"placed": False, "position_id": position_id, "failure_mode": 4,
                    "bailout": False,
                    "reasons": [f"{o.platform} leg status unknown — manual review needed"],
                    "outcomes": outcomes}
        # leg did not fill
        if not filled:
            # nothing filled yet -> clean abort, zero exposure (failure mode 3)
            database.update_position(position_id, status="bailed_out", failure_mode=3,
                                     closed_at=_now())
            return {"placed": False, "position_id": position_id, "failure_mode": 3,
                    "bailout": False, "reasons": [f"{leg.platform} leg rejected (clean abort)"],
                    "outcomes": outcomes}
        # an earlier leg is filled and this one rejected -> bailout (failure mode 4)
        return await _bailout(position_id, arb, clients, filled, outcomes)

    # all legs attempted
    if filled and len(filled) == len(ordered):
        realized = _realized_edge(outcomes)
        max_slip = max((abs(o.slippage) for o in outcomes if o.slippage is not None), default=0.0)
        failure_mode = 2 if max_slip > 1e-9 else 1
        database.update_position(position_id, status="open", failure_mode=failure_mode,
                                 realized_edge=realized)
        return {"placed": True, "position_id": position_id, "failure_mode": failure_mode,
                "bailout": False, "realized_edge": realized, "reasons": [], "outcomes": outcomes}

    if filled:  # partial (e.g. time-stop after one fill) -> bailout the open leg
        return await _bailout(position_id, arb, clients, filled, outcomes)

    database.update_position(position_id, status="bailed_out", failure_mode=3, closed_at=_now())
    return {"placed": False, "position_id": position_id, "failure_mode": 3, "bailout": False,
            "reasons": ["no legs filled"], "outcomes": outcomes}


async def _unwind_one(held: LegOutcome, clients: dict) -> tuple[bool, str, str, float]:
    """Unwind a single filled leg. Returns (unwound, detail, playbook, realized_loss).

    - Kalshi-held: sell into the current bid if the unwind loss exceeds the bailout
      budget (decide_bailout); otherwise hold-and-retry-once is logged for the
      monitor to handle (we don't busy-wait the execution path).
    - ForecastEx-held: contracts can't be sold, so the only unwind is buying the
      opposing ForecastEx contract (hedge-bailout.md ForecastEx caveat).

    `unwound` is True ONLY when the venue actually reports the closing order filled — an
    IOC/FOK that returns zero fill leaves the leg open, so we return False and the caller
    routes it to the loud UNHEDGED path instead of marking it flat. `realized_loss` is a
    positive dollar figure for a CONFIRMED unwind (0.0 otherwise — an unhedged leg's loss
    is indeterminate until manual close, so we don't fabricate one). A raised exception
    means the unwind failed -> leg UNHEDGED.
    """
    qty = int(round(held.fill_size or 0.0))
    position_value = (held.fill_price or held.intended_price) * (held.fill_size or 0.0)
    playbook = "B"
    unwound = False
    detail = ""
    realized_loss = 0.0
    try:
        if held.platform == "kalshi":
            kc = clients.get("kalshi")
            ob = await kc.get_orderbook(held.market_id)
            bid = _sell_price(ob, held.side)
            if bid is not None:
                decision = decide_bailout(held.fill_price or held.intended_price, bid,
                                          held.fill_size or 0.0, position_value)
                if decision["action"] == "sell_market_now":
                    resp = await kc.place_order(
                        ticker=held.market_id, side=held.side, action="sell",
                        count=qty, price_dollars=f"{bid:.2f}",
                        time_in_force="immediate_or_cancel")
                    got = _kalshi_fill_count(resp)
                    unwound = got is not None and got + 1e-9 >= qty  # confirmed full unwind only
                    if unwound:
                        realized_loss = max(decision["unwind_loss"], 0.0)
                        detail = f"sold {held.side} into {bid:.3f} (unwind loss {decision['unwind_loss']:.2f})"
                    else:
                        detail = f"sell order did not fill (got {got}); leg still OPEN"
                else:
                    detail = (f"held: unwind loss {decision['unwind_loss']:.2f} <= budget "
                              f"{decision['bailout_budget']:.2f}; monitor retries hedge once")
            else:
                detail = "no opposing book to sell into"
        elif held.platform == "forecastex":
            playbook = "B-fx"
            fx = clients.get("forecastex")
            opp = "no" if held.side == "yes" else "yes"
            resp = await fx.place_order(symbol=held.market_id, side=opp,
                                        count=qty, limit_price=1.0, time_in_force="FOK")
            got = float(resp.get("fill_size") or 0.0) if isinstance(resp, dict) else 0.0
            unwound = got + 1e-9 >= qty  # opposing leg fully bought == closed
            if unwound:
                # Buying the opposite leg locks a guaranteed $1; loss = entry + close - 1.
                close_px = float(resp.get("fill_price") or 1.0) if isinstance(resp, dict) else 1.0
                realized_loss = max(((held.fill_price or held.intended_price) + close_px - 1.0) * got, 0.0)
                detail = f"bought opposing ForecastEx {opp} leg to close (buy-only venue)"
            else:
                detail = f"opposing ForecastEx {opp} buy did not fill (got {got}); leg still OPEN"
        else:
            detail = f"no bailout path for {held.platform}"
    except Exception as e:  # noqa: BLE001 — a failed unwind => unhedged, not a crash
        detail = f"unwind failed: {e}"
    return unwound, f"{held.platform}/{held.side}: {detail}", playbook, realized_loss


async def _bailout(position_id: int, arb, clients: dict, filled: list[LegOutcome],
                   outcomes: list[LegOutcome]) -> dict:
    """Playbook B (failure #4): the hedge rejected while legs are open. Unwind them.

    Unwinds EVERY filled leg, not just the first — a 3+ leg arb (e.g. CPI range
    replication) can have multiple legs open when a later one rejects, and only
    unwinding `filled[0]` would silently leave the rest exposed. The position is
    `bailed_out` only if all held legs unwind; if any fails it is left UNHEDGED
    and alerted loudly.
    """
    results = [await _unwind_one(held, clients) for held in filled]
    unwound = all(r[0] for r in results)
    details = "; ".join(r[1] for r in results)
    playbooks: list[str] = []
    for r in results:
        if r[2] not in playbooks:
            playbooks.append(r[2])
    playbook = "+".join(playbooks)
    realized_loss = sum(r[3] for r in results)  # confirmed unwind losses (positive dollars)

    status = "bailed_out" if unwound else "unhedged"
    database.update_position(position_id, status=status, failure_mode=4, bailout_invoked=1,
                             bailout_playbook=playbook, closed_at=_now() if unwound else None)

    if unwound:
        await _alert("bailout", "[BAILOUT EXECUTED]",
                     f"{arb.canonical_event}: hedge rejected; {len(filled)} leg(s) unwound.\n{details}")
    else:
        await _alert("unhedged", "[UNHEDGED — LEG OPEN]",
                     f"{arb.canonical_event}: hedge rejected and an unwind failed.\n{details}\n"
                     "MANUAL ACTION NEEDED.")
    # Surface the realized unwind loss (negative P&L) so the daily-loss kill-switch in
    # discord_bot._execute_and_report can actually accumulate bailout losses and halt.
    return {"placed": True, "position_id": position_id, "failure_mode": 4, "bailout": True,
            "bailout_playbook": playbook, "unwound": unwound, "realized_pnl": -realized_loss,
            "reasons": [details], "outcomes": outcomes}
