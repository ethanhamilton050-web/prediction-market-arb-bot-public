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

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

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
    ("kalshi", "sportsbook", "futures"): 60,
}
DEFAULT_TIME_STOP_SEC = 30


def choose_time_stop(platforms: tuple[str, ...], *, futures: bool = False) -> int:
    key = tuple(sorted(platforms))
    if futures and "sportsbook" in key:
        return TIME_STOP_SEC[("kalshi", "sportsbook", "futures")]
    # try both orderings
    for k, v in TIME_STOP_SEC.items():
        if tuple(sorted(k[:2])) == key:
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
        if arb.total_stake > pair.approved_for_max_position > 0:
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


def tif_for_pair(platforms: tuple[str, ...]) -> str:
    """Time-in-force per pair type. All-API pairs use FOK (no partial-fill bailout);
    sportsbook pairs use IOC on the Kalshi leg placed after the manual sportsbook leg."""
    if "sportsbook" in platforms:
        return "immediate_or_cancel"
    return "fill_or_kill"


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
# The pure decision functions above (preflight_check, order_legs, tif_for_pair,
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
    status: str = "pending"        # filled|rejected|cancelled|error|skipped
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
    return LegOutcome(
        platform=leg.platform, market_id=leg.market_id, side=leg.side,
        intended_price=leg.price, intended_contracts=leg.contracts,
        status=_FILLED if filled else (status or "rejected"),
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
        elif leg.platform == "polymarket":
            resp = await client.place_order(
                market_id=leg.market_id, side=leg.side, action="buy",
                size=float(leg.contracts), price=leg.price, time_in_force="fill_or_kill")
            resp = _normalize_kalshi(resp, leg)  # tolerant shape parser works for both
        else:
            base.status, base.error = "error", f"unsupported platform {leg.platform!r}"
            return base
    except Exception as e:  # noqa: BLE001 — a venue error is a rejected leg, not a crash
        base.status, base.error = "error", str(e)
        base.latency_ms = int((time.monotonic() - start) * 1000)
        return base

    out = _coerce_outcome(resp, leg)
    out.latency_ms = int((time.monotonic() - start) * 1000)
    return out


def _normalize_kalshi(resp: dict, leg) -> dict:
    """Coerce a Kalshi/Polymarket order response into the common shape.

    VERIFY before live: confirm exact fields against the Kalshi order response
    (research/kalshi-api-spec.md). Kalshi wraps the order under 'order'; an FOK
    that fully matches reports an 'executed'/'filled' status. We read avg fill
    where present and fall back to the limit price.
    """
    order = resp.get("order", resp) if isinstance(resp, dict) else {}
    status = str(order.get("status") or resp.get("status") or "").lower()
    filled = status in ("executed", "filled", "matched") or bool(resp.get("filled"))
    fill_price = order.get("avg_fill_price") or order.get("fill_price") or resp.get("fill_price")
    if fill_price is not None:
        fill_price = float(fill_price)
        if fill_price > 1.5:  # cents -> dollars
            fill_price /= 100.0
    return {
        "order_id": order.get("order_id") or resp.get("order_id"),
        "status": "filled" if filled else (status or "rejected"),
        "filled": filled,
        "fill_price": fill_price if fill_price is not None else (leg.price if filled else None),
        "fill_size": order.get("fill_count") or resp.get("fill_size") or (leg.contracts if filled else 0.0),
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
    """Locked edge implied by the ACTUAL fills (fraction of stake). Pre-settlement."""
    legs = [{"platform": o.platform, "contracts": o.fill_size or 0.0,
             "price": o.fill_price or 0.0} for o in outcomes if o.filled]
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
        elif plat == "polymarket":
            from polymarket_api import PolymarketClient
            c = await PolymarketClient().__aenter__()
        else:
            continue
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

    clients, created = await _ensure_clients(
        arb, {"kalshi": kalshi_client, "forecastex": forecastex_client,
              "polymarket": polymarket_client})
    try:
        return await _run_execution(arb, pair, clients)
    finally:
        await _close_clients(created)


async def _run_execution(arb, pair, clients: dict) -> dict:
    position_id = database.insert_position(
        pair_id=pair.pair_id if pair else None, canonical_event=arb.canonical_event,
        tax_bucket=arb.tax_bucket, status="open", expected_edge=arb.net_edge,
        geo_state=config.OPERATOR_STATE)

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


async def _unwind_one(held: LegOutcome, clients: dict) -> tuple[bool, str, str]:
    """Unwind a single filled leg. Returns (unwound, detail, playbook).

    - Kalshi-held: sell into the current bid if the unwind loss exceeds the bailout
      budget (decide_bailout); otherwise hold-and-retry-once is logged for the
      monitor to handle (we don't busy-wait the execution path).
    - ForecastEx-held: contracts can't be sold, so the only unwind is buying the
      opposing ForecastEx contract (hedge-bailout.md ForecastEx caveat).
    A raised exception means the unwind failed -> caller leaves the leg UNHEDGED.
    """
    position_value = (held.fill_price or held.intended_price) * (held.fill_size or 0.0)
    playbook = "B"
    unwound = False
    detail = ""
    try:
        if held.platform == "kalshi":
            kc = clients.get("kalshi")
            ob = await kc.get_orderbook(held.market_id)
            bid = _sell_price(ob, held.side)
            if bid is not None:
                decision = decide_bailout(held.fill_price or held.intended_price, bid,
                                          held.fill_size or 0.0, position_value)
                if decision["action"] == "sell_market_now":
                    await kc.place_order(
                        ticker=held.market_id, side=held.side, action="sell",
                        count=int(round(held.fill_size or 0.0)),
                        price_dollars=f"{bid:.2f}", time_in_force="immediate_or_cancel")
                    unwound = True
                    detail = f"sold {held.side} into {bid:.3f} (unwind loss {decision['unwind_loss']:.2f})"
                else:
                    detail = (f"held: unwind loss {decision['unwind_loss']:.2f} <= budget "
                              f"{decision['bailout_budget']:.2f}; monitor retries hedge once")
            else:
                detail = "no opposing book to sell into"
        elif held.platform == "forecastex":
            playbook = "B-fx"
            fx = clients.get("forecastex")
            opp = "no" if held.side == "yes" else "yes"
            await fx.place_order(symbol=held.market_id, side=opp,
                                 count=int(round(held.fill_size or 0.0)),
                                 limit_price=1.0, time_in_force="FOK")
            unwound = True
            detail = f"bought opposing ForecastEx {opp} leg to close (buy-only venue)"
        else:
            detail = f"no bailout path for {held.platform}"
    except Exception as e:  # noqa: BLE001 — a failed unwind => unhedged, not a crash
        detail = f"unwind failed: {e}"
    return unwound, f"{held.platform}/{held.side}: {detail}", playbook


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
    unwound = all(ok for ok, _, _ in results)
    details = "; ".join(d for _, d, _ in results)
    playbooks: list[str] = []
    for _, _, pb in results:
        if pb not in playbooks:
            playbooks.append(pb)
    playbook = "+".join(playbooks)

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
    return {"placed": True, "position_id": position_id, "failure_mode": 4, "bailout": True,
            "bailout_playbook": playbook, "unwound": unwound, "reasons": [details],
            "outcomes": outcomes}
