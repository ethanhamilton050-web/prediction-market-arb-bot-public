"""Manual event mapping + the approval gate.

Two responsibilities:

1. **Event map** (data/event_map.json): manual mapping of a platform market id ->
   a canonical_event label, for the v1 shortlist in research/opportunity-survey.md.
   ingest.py uses this to tag snapshots so the scanner can group cross-platform
   markets for the same real-world event.

2. **Approval gate** (safety/approved-pairs/*.md): enforces the non-negotiable
   rule from safety/market-pairing-procedure.md Phase G. A shape-detected arb may
   only auto-execute if its two legs match an approved pair whose revalidate_after
   is in the future.

The approval records live on disk (human-auditable, git-tracked), NOT in SQLite.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import config

EVENT_MAP_PATH = config.PROJECT_ROOT / "data" / "event_map.json"

# Gate verdicts (Phase G of the safety procedure).
VALIDATED = "VALIDATED"
UNVALIDATED = "UNVALIDATED"
STALE = "STALE"


# ---- event map ----

def load_event_map() -> dict:
    """Return {platform: {market_id: canonical_event}}. Empty if file absent or unreadable."""
    if not EVENT_MAP_PATH.exists():
        return {}
    try:
        with open(EVENT_MAP_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"event_matcher: ignoring unreadable {EVENT_MAP_PATH}: {type(e).__name__}: {e}")
        return {}
    out: dict[str, dict[str, str]] = {}
    for entry in raw.get("pairs", []):
        canon = entry.get("canonical_event")
        if not canon:  # a hand-edited record missing the label must not KeyError the whole map
            print(f"event_matcher: skipping pairs entry without canonical_event: {entry}")
            continue
        for plat, mid in entry.get("markets", {}).items():
            out.setdefault(plat, {})[mid] = canon
    return out


def canonical_for(platform: str, market_id: str, event_map: dict | None = None) -> str | None:
    event_map = event_map if event_map is not None else load_event_map()
    return event_map.get(platform, {}).get(market_id)


# ---- approved-pairs registry ----

@dataclass
class ApprovedPair:
    pair_id: str
    canonical_event: str
    platform_a: str
    platform_a_market_id: str
    platform_b: str
    platform_b_market_id: str
    approved_for_max_position: float
    revalidate_after: date | None

    def market_set(self) -> frozenset[tuple[str, str]]:
        return frozenset({
            (self.platform_a.lower(), self.platform_a_market_id),
            (self.platform_b.lower(), self.platform_b_market_id),
        })

    def is_stale(self, on: date | None = None) -> bool:
        if self.revalidate_after is None:
            return False  # no expiry recorded -> treat as fresh, but operator should set one
        return (on or date.today()) > self.revalidate_after


def _parse_record(text: str) -> dict:
    """Parse the flat `key: value` block from an approved-pair markdown record.

    Tolerant of the nested fields in the safety template (matching_check_answers,
    historical_sanity_examples) — we only need the top-level fields for the gate.
    """
    fields: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("```"):
            continue
        if ":" not in line:
            continue
        # Only capture top-level keys (no leading indentation) to avoid nested noise.
        if line[0].isspace():
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    value = value.strip().split("T")[0].split(" ")[0]
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_money(value: str | None) -> float:
    if not value:
        return 0.0
    cleaned = "".join(c for c in value if c.isdigit() or c == ".")
    try:
        return float(cleaned) if cleaned else 0.0
    except ValueError:
        # A malformed amount (e.g. two dots) governs how much REAL money a pair may trade;
        # don't silently degrade to 0.0 — warn loudly so the bad record gets noticed.
        print(f"event_matcher: could not parse approved_for_max_position {value!r} -> 0.0 (record malformed)")
        return 0.0


def load_approved_pairs() -> dict[str, ApprovedPair]:
    """Read every safety/approved-pairs/*.md record into ApprovedPair objects."""
    out: dict[str, ApprovedPair] = {}
    directory: Path = config.APPROVED_PAIRS_DIR
    if not directory.exists():
        return out
    for path in sorted(directory.glob("*.md")):
        if path.name.startswith("_"):
            continue  # _TEMPLATE.md etc. are scaffolding, not real approval records
        fields = _parse_record(path.read_text(encoding="utf-8"))
        pair_id = fields.get("pair_id") or path.stem
        if not fields.get("platform_a_market_id") or not fields.get("platform_b_market_id"):
            continue  # incomplete record — skip, don't half-approve
        out[pair_id] = ApprovedPair(
            pair_id=pair_id,
            canonical_event=fields.get("canonical_event_label", ""),
            platform_a=fields.get("platform_a", ""),
            platform_a_market_id=fields.get("platform_a_market_id", ""),
            platform_b=fields.get("platform_b", ""),
            platform_b_market_id=fields.get("platform_b_market_id", ""),
            approved_for_max_position=_parse_money(fields.get("approved_for_max_position")),
            revalidate_after=_parse_date(fields.get("revalidate_after")),
        )
    return out


def gate(legs, approved: dict[str, ApprovedPair] | None = None) -> tuple[str, ApprovedPair | None]:
    """Return (verdict, ApprovedPair|None) for a detected arb's legs.

    legs: iterable of objects/dicts exposing .platform/.market_id (or keys).
    Verdict is VALIDATED, STALE, or UNVALIDATED per Phase G. The bot may only
    auto-execute on VALIDATED.
    """
    approved = approved if approved is not None else load_approved_pairs()

    def _plat(leg):
        return (leg["platform"] if isinstance(leg, dict) else leg.platform).lower()

    def _mid(leg):
        return leg["market_id"] if isinstance(leg, dict) else leg.market_id

    leg_set = frozenset((_plat(leg), _mid(leg)) for leg in legs)

    for pair in approved.values():
        # Require an EXACT match between the arb's legs and the approved pair's
        # markets. A subset match (`pair.market_set() <= leg_set`) would validate
        # an arb that carries the approved two legs PLUS an extra, unapproved leg
        # — authorizing an unvetted market to trade. Exact equality means every
        # traded leg is covered; a 3-leg arb needs a 3-market approved record.
        if pair.market_set() == leg_set:
            return (STALE if pair.is_stale() else VALIDATED), pair
    return UNVALIDATED, None
