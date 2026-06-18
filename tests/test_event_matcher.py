from datetime import date, timedelta

import arb_scanner
import event_matcher
from event_matcher import ApprovedPair


def _legs():
    return [
        arb_scanner.ArbLeg("kalshi", "KXFEDDECISION-26JUL", "yes", 0.47, 800, 10),
        arb_scanner.ArbLeg("polymarket", "fed-decision-july-2026", "no", 0.50, 800, 10),
    ]


def _pair(revalidate_after):
    return ApprovedPair(
        pair_id="kalshi-poly-fomc-26jul",
        canonical_event="FOMC July 2026",
        platform_a="Kalshi", platform_a_market_id="KXFEDDECISION-26JUL",
        platform_b="Polymarket", platform_b_market_id="fed-decision-july-2026",
        approved_for_max_position=50.0,
        revalidate_after=revalidate_after, raw={},
    )


def test_event_map_loads_shortlist():
    em = event_matcher.load_event_map()
    assert em["kalshi"]["KXFEDDECISION-26JUL"].startswith("FOMC")
    # v1 pivot 2026-05-28: Polymarket -> ForecastEx as the second venue.
    assert "forecastex" in em


def test_load_event_map_degrades_on_corrupt_file(monkeypatch, tmp_path):
    # A truncated/malformed event_map.json must degrade to an empty map (like a missing
    # file), not raise JSONDecodeError into the caller (seed_sample etc.).
    bad = tmp_path / "event_map.json"
    bad.write_text("{ this is not valid json", encoding="utf-8")
    monkeypatch.setattr(event_matcher, "EVENT_MAP_PATH", bad)
    assert event_matcher.load_event_map() == {}


def test_unvalidated_when_no_approved_pairs():
    # disk only has _TEMPLATE.md (blank market ids -> skipped)
    verdict, pair = event_matcher.gate(_legs(), approved={})
    assert verdict == event_matcher.UNVALIDATED
    assert pair is None


def test_validated_when_pair_matches_and_fresh():
    approved = {"p": _pair(date.today() + timedelta(days=30))}
    verdict, pair = event_matcher.gate(_legs(), approved=approved)
    assert verdict == event_matcher.VALIDATED
    assert pair.pair_id == "kalshi-poly-fomc-26jul"


def test_extra_unapproved_leg_is_not_validated():
    # Regression: a 2-market approved pair must NOT validate an arb that also
    # carries a third, unapproved leg (subset match would have wrongly authorized
    # the extra market to trade).
    approved = {"p": _pair(date.today() + timedelta(days=30))}
    legs = [*_legs(),
            arb_scanner.ArbLeg("forecastex", "UNAPPROVED-LEG", "yes", 0.40, 800, 10)]
    verdict, pair = event_matcher.gate(legs, approved=approved)
    assert verdict == event_matcher.UNVALIDATED
    assert pair is None


def test_stale_when_revalidate_after_passed():
    approved = {"p": _pair(date.today() - timedelta(days=1))}
    verdict, _ = event_matcher.gate(_legs(), approved=approved)
    assert verdict == event_matcher.STALE


def test_template_is_skipped_by_loader():
    # The real on-disk registry must not authorize anything (blank market ids).
    approved = event_matcher.load_approved_pairs()
    assert "_TEMPLATE" not in approved
    for p in approved.values():
        assert p.platform_a_market_id and p.platform_b_market_id
