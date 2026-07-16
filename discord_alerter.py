"""Async Discord webhook alerter with prediction-market alert templates.

Lifted in spirit from the sibling bot's discord_alerter.py but async (httpx POST,
no SDK) per the locked tooling stack. The alert PREFIXES are contractual — they
come from safety/market-pairing-procedure.md Phase G and research/hedge-bailout.md
and other code/dashboards key off them:

    [VALIDATED ARB]                              approved pair, may auto-execute
    [POTENTIAL ARB — UNVALIDATED, DO NOT TRADE]  shape arb on an unapproved pair
    [STALE VALIDATION — RE-CHECK BEFORE TRADING] approved but revalidate_after passed
    [POTENTIAL CROSS-BUCKET — TAX MODE NOT CONFIRMED]  cross-bucket under single_only
    [BAILOUT EXECUTED]                           Playbook B/C fired
    [UNHEDGED — SPORTSBOOK LEG OPEN]             Playbook C, leg left open
    [SPEC CHANGE — MANUAL REVIEW]                Playbook E, frozen
    [ARB SETTLED]                                both legs settled, ledger written
"""
from __future__ import annotations

import asyncio

import httpx

import config
import links
import verifier
from database import log_alert

COLOR = {
    "validated": 0x57F287,    # green
    "unvalidated": 0xFEE75C,  # yellow
    "stale": 0xE67E22,        # orange
    "bailout": 0xED4245,      # red
    "unhedged": 0xED4245,
    "spec_change": 0x9B59B6,  # purple
    "settled": 0x5865F2,      # blurple
    "info": 0x95A5A6,
    "error": 0xED4245,
}

PREFIX = {
    "validated": "[VALIDATED ARB]",
    "unvalidated": "[POTENTIAL ARB — UNVALIDATED, DO NOT TRADE]",
    "stale": "[STALE VALIDATION — RE-CHECK BEFORE TRADING]",
    "cross_bucket": "[POTENTIAL CROSS-BUCKET — TAX MODE NOT CONFIRMED]",
    "bailout": "[BAILOUT EXECUTED]",
    "unhedged": "[UNHEDGED — SPORTSBOOK LEG OPEN]",
    "spec_change": "[SPEC CHANGE — MANUAL REVIEW]",
    "settled": "[ARB SETTLED]",
}


async def send(alert_type: str, title: str, body: str,
               fields: list[dict] | None = None, color: int | None = None) -> bool:
    """Fire a Discord embed. Returns True on success. Logs every send to the DB."""
    webhook = config.webhook_for(alert_type)  # routes to #fills or #alerts by type
    if not webhook:
        print(f"[alert:{alert_type}] {title}\n{body}")  # no webhook -> stdout fallback
        log_alert(alert_type, title, body, status="no_webhook")
        return False

    embed = {
        "title": title,
        "description": body,
        "color": color if color is not None else COLOR.get(alert_type, COLOR["info"]),
    }
    if fields:
        embed["fields"] = fields

    # Bounded retry with backoff: a momentary network/Discord blip must not silently drop a
    # critical alert (e.g. [UNHEDGED — LEG OPEN], which needs manual action). 3 attempts. (R50)
    last_err = None
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(webhook, json={"embeds": [embed]})
                r.raise_for_status()
            log_alert(alert_type, title, body, status="sent")
            return True
        except httpx.HTTPError as e:
            last_err = e
            if attempt < 2:
                await asyncio.sleep(0.5 * (attempt + 1))  # 0.5s, then 1.0s

    print(f"Discord webhook failed after retries: {last_err}")
    log_alert(alert_type, title, body, status="failed")
    return False


def _pct(x: float) -> str:
    return f"{x * 100:.2f}%"


def _money(x: float) -> str:
    return f"${x:,.2f}"


def _leg_line(leg, fresh: dict | None = None) -> str:
    """One leg as `venue · market_id · SIDE @ price (ct) · [open ↗](url)`.

    Shows the venue's own market_id so a mismatch is visible at a glance, and a
    clickable link to that leg's live page (omitted when no reliable URL exists).

    When `fresh` (the double-look's re-fetched prices, keyed `platform:market_id:side`)
    carries a newer price for this leg, that price is shown as the headline cost with the
    ingest price noted as `(was …)`. The re-fetch is the most recent live read the bot
    made, so it tracks the venue's page more closely than the ingest snapshot — which is
    exactly the "the cost doesn't match the dropdown" gap.
    """
    price = leg.price
    note = ""
    if fresh:
        # Key must match verifier._leg_key.
        fp = fresh.get(f"{leg.platform}:{leg.market_id}:{leg.side}")
        if fp is not None and abs(fp - leg.price) >= 0.005:
            price, note = fp, f" (was {leg.price:.3f})"
    label = (f"{leg.platform} · {leg.market_id} · {leg.side.upper()} "
             f"@ {price:.3f}{note} ({leg.contracts:.0f} ct)")
    url = links.market_url(leg.platform, leg.market_id)
    return f"{label} · [open ↗]({url})" if url else label


def _horizon(arb) -> str:
    """Human days-to-expiry for the alert, or 'unknown' when no leg carries a date."""
    dte = getattr(arb, "days_to_expiry", None)
    if dte is None:
        return "unknown"
    if dte < 1:
        return "<1 day"
    return f"{dte:.0f} days"


def arb_fields(arb) -> list[dict]:
    legs = "\n".join(_leg_line(leg) for leg in arb.legs)
    return [
        {"name": "Event", "value": arb.canonical_event, "inline": False},
        {"name": "Edge (gross → net)", "value": f"{_pct(arb.gross_edge)} → {_pct(arb.net_edge)}", "inline": True},
        {"name": "Stake", "value": _money(arb.total_stake), "inline": True},
        {"name": "Horizon", "value": _horizon(arb), "inline": True},
        {"name": "Legs", "value": legs or "—", "inline": False},
    ]


async def alert_arb(verdict: str, arb, *, pair=None) -> bool:
    """Dispatch the right templated alert for a detected arb + its gate verdict."""
    if verdict == "VALIDATED":
        atype, prefix = "validated", PREFIX["validated"]
        reason = "Approved pair — cleared validation."
    elif verdict == "STALE":
        atype, prefix = "stale", PREFIX["stale"]
        reason = "Approved pair, but validation has expired — re-check before trading."
    elif arb.tax_bucket == "cross_bucket":
        atype, prefix = "unvalidated", PREFIX["cross_bucket"]
        reason = "Legs sit in different tax buckets and cross-bucket mode isn't confirmed — monitoring only."
    else:
        atype, prefix = "unvalidated", PREFIX["unvalidated"]
        reason = "Market pair isn't approved yet — monitoring only, not tradable."

    # Headline goes in the title + fields (edge, stake, legs). The body is a plain
    # one-liner saying *why* this fired, not a restatement of the numbers.
    title = f"{prefix} {arb.canonical_event}"
    body = reason
    if pair is not None:
        body += f"\nApproved pair `{pair.pair_id}` (max {_money(pair.approved_for_max_position)})."
    return await send(atype, title, body, fields=arb_fields(arb))


_CONFIDENCE_BADGE = {
    verifier.CONFIRMED: "✅ CONFIRMED ARB",
    verifier.REVIEW: "🔎 NEEDS REVIEW",
    verifier.REJECTED: "❌ REJECTED",
}


def _agreement_line(math) -> str:
    """Plain-language version of the implied-probability consistency check.

    Graduated so a near-cap gap (e.g. 9%) doesn't read as confident "agreement":
    a real arb's legs sit within a couple of points of each other.
    """
    # Multi-leg shapes (replicated range / complete set) have no implied-prob pair; show
    # the set cost + edge instead so the alert still carries the math evidence.
    if math.disagreement is None:
        if getattr(math, "set_gross", None) is not None:
            n = math.n_legs or len(getattr(math, "checks", []) or [])
            return (f"{n}-leg set costs ${math.set_cost:.3f} for a guaranteed $1 → "
                    f"set edge {_pct(math.set_gross)}")
        return "—"
    if not math.ok:
        verb = "DISAGREE"
    elif math.disagreement <= 0.03:
        verb = "agree"
    elif math.disagreement <= 0.06:
        verb = "loosely agree"
    else:
        verb = "marginally agree"
    return (f"both legs {verb}: implied YES ~{math.implied_yes * 100:.0f}% "
            f"vs ~{math.implied_yes_from_no * 100:.0f}% (gap {_pct(math.disagreement)})")


def _relook_line(relook) -> str:
    """Plain-language version of the double-look result."""
    if relook is None:
        return "not run (math-only)"
    if relook.status == verifier.HELD:
        return f"✅ price held on a 2nd live read — {relook.detail}"
    if relook.status == verifier.UNAVAILABLE:
        return f"⚠️ couldn't re-fetch a leg — {relook.detail}"
    return f"❌ disproved on re-fetch — {relook.detail}"


def verified_fields(v) -> list[dict]:
    """Fields for a verified arb: the numbers PLUS the math/double-look evidence."""
    arb = v.arb
    # Prefer the double-look's freshest prices in the leg lines so the alert's referenced
    # cost matches the live venue page; falls back to the ingest price when no re-fetch ran.
    fresh = v.relook.fresh_prices if v.relook is not None else None
    legs = "\n".join(_leg_line(leg, fresh) for leg in arb.legs)
    depth = v.math.min_depth
    return [
        {"name": "Event", "value": arb.canonical_event, "inline": False},
        {"name": "Edge (gross → net)",
         "value": f"{_pct(arb.gross_edge)} → {_pct(arb.net_edge)}", "inline": True},
        {"name": "Stake", "value": _money(arb.total_stake), "inline": True},
        {"name": "Depth", "value": f"{depth:.0f} ct" if depth is not None else "unknown",
         "inline": True},
        {"name": "Horizon", "value": _horizon(arb), "inline": True},
        {"name": "Math — do the legs agree?", "value": _agreement_line(v.math), "inline": False},
        {"name": "Double-look", "value": _relook_line(v.relook), "inline": False},
        {"name": "Legs", "value": legs or "—", "inline": False},
    ]


async def alert_verified(verdict: str, v, *, pair=None) -> bool:
    """Dispatch a clean, evidence-first alert for a VERIFIED arb.

    Title leads with the accuracy confidence (CONFIRMED / NEEDS REVIEW); the body
    says in one line why it's trustworthy and what the gate verdict is; the fields
    carry the edge, the implied-probability agreement, and the double-look result so
    the operator can see the math at a glance. Only CONFIRMED/REVIEW are sent here —
    REJECTED phantoms are filtered upstream and never reach Discord.
    """
    arb = v.arb
    # Gate verdict -> alert routing/type + a one-line "is it tradable" reason.
    if verdict == "VALIDATED":
        atype, gate_reason = "validated", "Approved pair — cleared validation."
    elif verdict == "STALE":
        atype, gate_reason = "stale", "Approved pair, but validation expired — re-check before trading."
    elif arb.tax_bucket == "cross_bucket":
        atype, gate_reason = "unvalidated", "Legs cross tax buckets and that mode isn't confirmed — monitoring only."
    else:
        atype, gate_reason = "unvalidated", "Market pair isn't approved yet — monitoring only, not tradable."

    if v.confidence == verifier.CONFIRMED:
        conf_reason = "Math checks out and the price held on a second live read."
        color = COLOR["validated"]
    else:  # REVIEW
        # Surface the SPECIFIC reason a pair couldn't be auto-confirmed. It may be an
        # unavailable double-look OR an unverified resolution boundary (boundaries.py) —
        # the hardcoded "second live read" line was misleading once the boundary gate
        # can also force REVIEW. v.reasons carries the real cause.
        detail = "; ".join(r for r in (v.reasons or []) if r)
        conf_reason = "Math checks out, but this pair isn't auto-confirmable — verify manually."
        if detail:
            conf_reason += f" ({detail})"
        color = COLOR["stale"]

    badge = _CONFIDENCE_BADGE.get(v.confidence, v.confidence)
    title = f"{badge} · {arb.canonical_event}"
    body = f"{conf_reason}\n{gate_reason}"
    if pair is not None:
        body += f"\nApproved pair `{pair.pair_id}` (max {_money(pair.approved_for_max_position)})."
    return await send(atype, title, body, fields=verified_fields(v), color=color)
