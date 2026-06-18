"""State-aware geofencing for the sportsbook leg.

memory/operator-trading-states.md: operator trades from NJ, NY, PA — all three
have full coverage of the 5 majors, so cross-bucket arb is reachable. But:

  - The sportsbook leg must be suppressed if the operator is in a state where
    book B does not accept wagers.
  - PA disallows the state-level gambling-loss deduction — flag PA-resident
    cross-bucket arbs as tax-hostile at the state level (surfaced, not blocked).

Kalshi <-> Polymarket pairs (single_bucket) are CFTC-regulated exchange trades,
not sportsbook wagers, so they are NOT geofenced here.
"""
from __future__ import annotations

import config

ALLOWED_STATES = set(config.SUPPORTED_STATES)  # {NJ, NY, PA}

# Per memory/operator-trading-states.md + sibling bot's ALL_BOOKS licensing.
BOOK_STATE_COVERAGE: dict[str, set[str]] = {
    "draftkings": {"NJ", "NY", "PA"},
    "fanduel": {"NJ", "NY", "PA"},
    "betmgm": {"NJ", "NY", "PA"},
    "caesars": {"NJ", "NY", "PA"},
    "fanatics": {"NJ", "NY", "PA"},
    "betrivers": {"NJ", "NY", "PA"},
    "espnbet": {"NJ", "NY", "PA"},
    "hardrockbet": {"NJ", "PA"},      # not licensed in NY
    "betparx": {"NJ", "PA"},
    "bet365": {"PA"},                 # PA-only
}

# States that disallow the state-level gambling-loss deduction.
NO_STATE_LOSS_DEDUCTION = {"PA"}


def operator_state() -> str:
    return config.OPERATOR_STATE


def state_allowed(state: str | None = None) -> bool:
    """Is the operator currently in a state the bot is configured to trade from?"""
    state = (state or operator_state()).upper()
    return state in ALLOWED_STATES


def sportsbook_reachable(book_key: str, state: str | None = None) -> bool:
    """Can the sportsbook leg be legally placed from this state on this book?

    Returns False (clean-abort, hedge-bailout.md Playbook D) if either the state
    is outside the allow-list or the book isn't licensed there.
    """
    state = (state or operator_state()).upper()
    if state not in ALLOWED_STATES:
        return False
    coverage = BOOK_STATE_COVERAGE.get(book_key.lower())
    if coverage is None:
        return False
    return state in coverage


def state_tax_hostile_for_cross_bucket(state: str | None = None) -> bool:
    """True if this state disallows the gambling-loss deduction (PA).

    Surfaced in dashboard/alerts for cross-bucket arbs; does not block.
    """
    state = (state or operator_state()).upper()
    return state in NO_STATE_LOSS_DEDUCTION
