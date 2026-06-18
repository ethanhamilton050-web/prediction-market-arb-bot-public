"""Seed sample snapshots so the detection path runs without API credentials.

Inserts a believable Kalshi<->Polymarket divergence on the FOMC market that
produces a single-bucket arb (cheapest YES + cheapest NO < $1.00), plus a
no-arb event for contrast. Use during the KYC/funding wait (build order steps 1-2)
to exercise ingest->scan->gate->alert end to end.

    py seed_sample.py
    py live.py --once
"""
from __future__ import annotations

import database
import event_matcher


def seed() -> None:
    database.init_db()
    em = event_matcher.load_event_map()

    fomc = "FOMC rate decision — July 2026 meeting"
    # Kalshi YES at 0.47, Polymarket NO at 0.50 -> cost 0.97 -> 3% gross arb.
    samples = [
        ("kalshi", "KXFEDDECISION-26JUL", "yes", 0.47, 800.0, fomc),
        ("kalshi", "KXFEDDECISION-26JUL", "no", 0.55, 800.0, fomc),
        ("polymarket", "fed-decision-july-2026", "yes", 0.52, 1200.0, fomc),
        ("polymarket", "fed-decision-july-2026", "no", 0.50, 1200.0, fomc),
    ]
    # A no-arb event (prices sum to >= 1.00) for contrast.
    house = "2026 House control — which party wins majority"
    samples += [
        ("kalshi", "controlh-2026", "yes", 0.73, 500.0, house),
        ("kalshi", "controlh-2026", "no", 0.29, 500.0, house),
        ("polymarket", "which-party-wins-house-2026", "yes", 0.74, 900.0, house),
        ("polymarket", "which-party-wins-house-2026", "no", 0.28, 900.0, house),
    ]

    for platform, mid, side, price, size, canon in samples:
        canon_label = event_matcher.canonical_for(platform, mid, em) or canon
        database.insert_snapshot(
            platform=platform, market_id=mid, side=side,
            best_price=price, best_size=size, canonical_event=canon_label,
        )
    print(f"seeded {len(samples)} snapshot rows "
          f"(expect a single-bucket arb on '{fomc}')")


if __name__ == "__main__":
    seed()
