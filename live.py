"""Live detection daemon.

Pipeline: ingest (Kalshi + Polymarket + ForecastEx) -> arb_scanner -> event_matcher.gate ->
discord_alerter -> DB. Async per the locked tooling stack.

Phase 1 default is DETECTION-ONLY (build order step 10 / config.EXECUTION_ENABLED
false): the daemon detects, gates, alerts, and records "would-be" arbs but never
places an order. The executor's preflight independently enforces this.

Run:
    py live.py --once                 # single pass (good for testing / cron)
    py live.py                        # loop every 60s
    py live.py --interval 30          # custom interval
    py live.py --min-net-edge 0.02    # only alert >= 2% net

If Kalshi/Polymarket keys aren't set yet, the daemon skips live ingestion and
scans whatever snapshots already exist (e.g. from seed_sample.py) so the full
detection path is exercisable before KYC/funding completes.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import arb_scanner
import complete_set
import config
import database
import discord_alerter
import event_matcher
import ingest
import venue_clients
import verifier

DEFAULT_INTERVAL_SEC = 60
DEFAULT_COOLDOWN_MIN = 30
DEFAULT_REMARGIN_BUMP = 0.005  # re-alert sooner if net edge improved this much


@dataclass
class AlertMemory:
    last_seen: dict  # dedup_key -> (datetime, net_edge)

    def should_alert(self, key: str, net_edge: float, cooldown_min: int) -> bool:
        prev = self.last_seen.get(key)
        now = datetime.now(UTC)
        if prev is None:
            self.last_seen[key] = (now, net_edge)
            return True
        when, prev_edge = prev
        fresh = now - when > timedelta(minutes=cooldown_min)
        improved = net_edge >= prev_edge + DEFAULT_REMARGIN_BUMP
        if fresh or improved:
            self.last_seen[key] = (now, net_edge)
            return True
        return False


async def _maybe_ingest(clients: venue_clients.VenueClients) -> int:
    """Ingest from the shared, already-open venue clients; no-op when none are open.

    The clients are opened ONCE in run() and held across passes (so the IBKR Gateway
    isn't re-handshaked every 60s and ForecastEx's strike-ladder cache stays warm), so
    this function neither opens nor closes them. Prefers the strike-matched discovered
    plan (each pair = one bucket <-> one ForecastEx strike, the SAME proposition); falls
    back to the static event_map only if discovery hasn't been generated. ingest skips a
    venue whose client is None, so an unconfigured venue simply contributes nothing.
    """
    kc, pc, fx = clients.kalshi, clients.polymarket, clients.forecastex
    if not (kc or pc or fx):
        return 0

    plan = ingest.pairs_from_discovery() if config.USE_DISCOVERED_PAIRS else []
    if plan:
        return await ingest.ingest_discovered_pairs(kc, fx, plan)
    return await ingest.ingest_all_mapped(
        kalshi_client=kc, polymarket_client=pc, forecastex_client=fx
    )


async def scan_once(memory: AlertMemory, *, min_net_edge: float, cooldown_min: int,
                    approval_handler=None, clients: venue_clients.VenueClients | None = None) -> int:
    """One detection pass. Returns number of arbs alerted.

    clients: the shared venue-client holder opened by run(). When None (standalone use),
    this opens its own clients for the pass and closes them after.

    approval_handler: optional async callable (arb, verdict, pair, verification)
    -> awaitable. When provided, CONFIRMED + VALIDATED arbs are routed to it (the
    Discord approval layer) instead of a plain alert; unvalidated/stale/REVIEW arbs
    still get the normal alert. When None (the CLI default), everything alertable is
    alerted (after the accuracy filter drops REJECTED phantoms).
    """
    owns_clients = clients is None
    if owns_clients:
        clients = await venue_clients.open_clients()
    try:
        return await _scan_once_inner(
            memory, min_net_edge=min_net_edge, cooldown_min=cooldown_min,
            approval_handler=approval_handler, clients=clients,
        )
    finally:
        if owns_clients:
            await venue_clients.close_clients(clients)


async def _scan_once_inner(memory: AlertMemory, *, min_net_edge: float, cooldown_min: int,
                           approval_handler, clients: venue_clients.VenueClients) -> int:
    try:
        rows_written = await _maybe_ingest(clients)
        if rows_written:
            print(f"ingested {rows_written} snapshot rows")
    except Exception as e:  # network/key errors must not kill the loop
        print(f"ingest skipped/failed: {e}")

    # Only scan fresh snapshots: a venue we've stopped ingesting (e.g. Polymarket
    # with no API key) must not have day-old quotes paired with live ones.
    max_age = config.SNAPSHOT_MAX_AGE_SEC or None  # 0 -> None disables the filter
    rows = database.latest_snapshots(max_age_sec=max_age)
    arbs = arb_scanner.scan_snapshots(rows)

    # Intra-Kalshi complete-set (Dutch-book) arbs: a separate, single-venue scan that
    # reaches the categories ForecastEx never lists (crypto price ladders, multi-candidate
    # races). Merged into the same ranked alert stream as the cross-venue arbs. Live-fetched
    # each pass, so no staleness filter is needed; the verifier still re-confirms it.
    if config.ENABLE_COMPLETE_SET and clients.kalshi is not None:
        try:
            set_arbs = await complete_set.scan_complete_sets(clients.kalshi)
            if set_arbs:
                arbs = sorted(arbs + set_arbs,
                              key=lambda a: (config.tier_index_for(a.days_to_expiry), -a.net_edge))
                print(f"complete-set: {len(set_arbs)} intra-Kalshi set arb(s) detected")
        except Exception as e:  # a bad ladder must not kill the loop
            print(f"complete-set scan skipped/failed: {e}")

    approved = event_matcher.load_approved_pairs()

    # Pass 1 (cheap, no network): log every detected arb and decide its gate verdict.
    # Keep only above-floor arbs as candidates for the (networked) accuracy filter.
    gated = []  # (arb, verdict, pair)
    for arb in arbs:
        verdict, pair = event_matcher.gate(arb.legs, approved)

        # Persist every detected arb (the "would-have-been" log, step 10).
        database.insert_arb(
            pair_id=pair.pair_id if pair else None,
            canonical_event=arb.canonical_event,
            tax_bucket=arb.tax_bucket,
            validated=1 if verdict == event_matcher.VALIDATED else 0,
            gross_edge=arb.gross_edge,
            net_edge=arb.net_edge,
            total_stake=arb.total_stake,
            legs_json=json.dumps([leg.__dict__ for leg in arb.legs]),
        )

        # Legacy coarse cap (off by default; the verifier's implied-prob agreement
        # check below supersedes it). Logged above, never alerted.
        if config.MAX_GROSS_EDGE_ALERT > 0 and arb.gross_edge > config.MAX_GROSS_EDGE_ALERT:
            continue
        if arb.net_edge < min_net_edge:
            continue
        # Duration-aware floor: a far-out arb must clear a higher edge than a near-term
        # one. meets_floor already encodes the sliding tier (config.min_edge_for).
        if not arb.meets_floor:
            continue
        # Optional hard horizon cap: ignore anything expiring beyond MAX_DAYS_TO_EXPIRY
        # regardless of edge (0 = disabled). Dateless arbs are not dropped by this.
        if (config.MAX_DAYS_TO_EXPIRY > 0 and arb.days_to_expiry is not None
                and arb.days_to_expiry > config.MAX_DAYS_TO_EXPIRY):
            continue
        gated.append((arb, verdict, pair))

    # Pass 2 — accuracy filter: "just math + double-looking". The math gate rejects
    # mismatched/stale phantoms (legs that don't price the same probability, ~0/~1
    # quotes, no depth); the double-look re-fetches both legs live and reconfirms the
    # edge. Only CONFIRMED (held) / REVIEW (couldn't re-fetch) reach Discord; REJECTED
    # phantoms are dropped with a logged reason.
    verifications = await verifier.verify_candidates([a for a, _, _ in gated], clients=clients)
    vmap = {id(v.arb): v for v in verifications}

    alerted = 0
    for arb, verdict, pair in gated:
        v = vmap[id(arb)]
        if not v.alertable:
            print(f"filtered phantom {arb.canonical_event!r}: "
                  f"{'; '.join(v.reasons) or 'failed verification'}")
            continue
        if not memory.should_alert(arb.dedup_key, arb.net_edge, cooldown_min):
            continue
        # Only a CONFIRMED + approved arb may reach the execution/approval path. A
        # REVIEW arb (math ok but the re-look couldn't run) is surfaced as a flagged
        # alert, never auto-traded.
        if (approval_handler is not None and verdict == event_matcher.VALIDATED
                and v.confidence == verifier.CONFIRMED):
            await approval_handler(arb, verdict, pair, v)  # human-in-the-loop / autonomous
        else:
            await discord_alerter.alert_verified(verdict, v, pair=pair)
        alerted += 1

    print(f"scan: {len(arbs)} detected, {len(gated)} above floor, {alerted} alerted "
          f"(execution_enabled={config.EXECUTION_ENABLED})")
    return alerted


async def run(args) -> None:
    database.init_db()
    print("config:", config.config_summary())
    missing = config.missing_required()
    if missing:
        print(f"WARNING missing env: {missing} (detection still runs)")

    memory = AlertMemory(last_seen={})
    # Open the venue clients ONCE and hold them across passes: the IBKR Gateway connects a
    # single time (not twice per 60s pass), and ForecastEx's strike-ladder + quote caches
    # survive between passes instead of being rebuilt every loop.
    clients = await venue_clients.open_clients()
    try:
        if args.once:
            await scan_once(memory, min_net_edge=args.min_net_edge,
                            cooldown_min=args.cooldown, clients=clients)
            return
        while True:
            await venue_clients.ensure_healthy(clients)  # reconnect a dropped IBKR socket
            await scan_once(memory, min_net_edge=args.min_net_edge,
                            cooldown_min=args.cooldown, clients=clients)
            await asyncio.sleep(args.interval)
    finally:
        await venue_clients.close_clients(clients)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Prediction-market arb detection daemon")
    p.add_argument("--once", action="store_true", help="single pass then exit")
    p.add_argument("--interval", type=int, default=DEFAULT_INTERVAL_SEC)
    p.add_argument("--cooldown", type=int, default=DEFAULT_COOLDOWN_MIN)
    p.add_argument("--min-net-edge", type=float, default=0.0,
                   help="only alert arbs with net edge >= this (default 0 = all positive)")
    return p


def main() -> None:
    args = build_parser().parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
