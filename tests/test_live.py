"""Coverage for live.py, which had ZERO tests anywhere in the suite before this file:
AlertMemory's peek/cooldown/remargin logic and scan_once's gating pipeline (net_edge
floor, duration floor, MAX_DAYS_TO_EXPIRY hard cap). A regression in either would stay
green on pytest/ruff and silent in --once, since nothing else imports live.py.
"""
from __future__ import annotations

import datetime as _dt

import arb_scanner
import config
import database
import event_matcher
import live
import verifier


def _leg(platform: str, market_id: str, side: str) -> arb_scanner.ArbLeg:
    return arb_scanner.ArbLeg(platform, market_id, side, 0.4, 100, 10)


def _arb(event: str, *, net_edge: float, days_to_expiry: float | None) -> arb_scanner.BinaryArb:
    return arb_scanner.BinaryArb(
        canonical_event=event,
        legs=[_leg("kalshi", f"{event}-Y", "yes"), _leg("forecastex", f"{event}-N", "no")],
        gross_edge=net_edge, net_edge=net_edge, cost_per_pair=1 - net_edge,
        tax_bucket="cross_bucket", total_stake=10.0, max_contracts=10,
        meets_floor=True, platforms=("kalshi", "forecastex"), days_to_expiry=days_to_expiry,
    )


# --------------------------------------------------------------------------- #
# AlertMemory — peek-then-commit cooldown
# --------------------------------------------------------------------------- #

def test_alert_memory_first_sight_always_alerts():
    mem = live.AlertMemory(last_seen={})
    assert mem.should_alert("k", 0.05, 30) is True


def test_alert_memory_blocks_within_cooldown_at_same_or_worse_edge():
    mem = live.AlertMemory(last_seen={})
    mem.record("k", 0.05)
    assert mem.should_alert("k", 0.05, 30) is False
    assert mem.should_alert("k", 0.03, 30) is False


def test_alert_memory_remargins_when_edge_improves_enough():
    mem = live.AlertMemory(last_seen={})
    mem.record("k", 0.05)
    # must clear DEFAULT_REMARGIN_BUMP to re-alert inside the cooldown window
    assert mem.should_alert("k", 0.05 + live.DEFAULT_REMARGIN_BUMP, 30) is True
    assert mem.should_alert("k", 0.05 + live.DEFAULT_REMARGIN_BUMP / 2, 30) is False


def test_alert_memory_realerts_once_cooldown_elapses():
    mem = live.AlertMemory(last_seen={})
    mem.last_seen["k"] = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(minutes=31), 0.05)
    assert mem.should_alert("k", 0.05, 30) is True


def test_alert_memory_record_consumes_the_slot():
    mem = live.AlertMemory(last_seen={})
    mem.should_alert("k", 0.05, 30)  # peek must not itself consume
    assert "k" not in mem.last_seen
    mem.record("k", 0.05)
    assert mem.last_seen["k"][1] == 0.05


# --------------------------------------------------------------------------- #
# scan_once gating: MAX_DAYS_TO_EXPIRY hard cap
# --------------------------------------------------------------------------- #

async def test_scan_once_drops_arbs_beyond_max_days_to_expiry(monkeypatch):
    """A huge-net_edge arb whose days_to_expiry is beyond the configured horizon must
    never reach the verifier/alert stage, even though it clears every other floor. This
    pins live.py:194-196 against a regressed/inverted comparison."""
    database.init_db()
    monkeypatch.setattr(config, "MAX_DAYS_TO_EXPIRY", 5.0)

    near = _arb("near-event", net_edge=0.9, days_to_expiry=2.0)
    far = _arb("far-event", net_edge=0.9, days_to_expiry=30.0)
    monkeypatch.setattr(live.arb_scanner, "scan_snapshots", lambda rows: [near, far])
    monkeypatch.setattr(
        live.event_matcher, "gate", lambda legs, approved: (event_matcher.UNVALIDATED, None)
    )

    seen = []

    async def fake_verify(arbs, *, clients=None):
        seen.extend(arbs)
        return [verifier.Verification(a, None, None, verifier.CONFIRMED, []) for a in arbs]

    monkeypatch.setattr(live.verifier, "verify_candidates", fake_verify)

    async def fake_alert(verdict, v, *, pair=None):
        return True

    monkeypatch.setattr(live.discord_alerter, "alert_verified", fake_alert)

    memory = live.AlertMemory(last_seen={})
    clients = live.venue_clients.VenueClients()
    alerted = await live.scan_once(memory, min_net_edge=0.0, cooldown_min=30, clients=clients)

    assert seen == [near]  # the far-out arb never reached the verifier
    assert alerted == 1
