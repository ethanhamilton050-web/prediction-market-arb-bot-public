"""Build canonical public web URLs for a market leg, by platform.

Used by the Discord alerts so the operator can click straight to each leg's live
page and eyeball the quote / resolution rules. Pure string helpers — no network,
unit-tested. Returns None when no reliable public URL can be built, so the alert
omits the link rather than emitting a guessed 404.

URL formats (verified live 2026-06-09):
  - Kalshi:     https://kalshi.com/markets/<series>      e.g. .../kxcpiyoy
                series = the ticker up to the first '-' (KXCPIYOY-26JUL-T3.0 ->
                kxcpiyoy). Lands on the event ladder page, which shows every
                threshold bucket including this leg's. (Kalshi has no stable
                per-bucket public URL; the series page is the reliable target.)
  - ForecastEx: https://forecastex.com/markets/<SYMBOL>  e.g. .../CPIY
                symbol = market_id minus any '@<strike>' suffix that the
                strike-matched ingestion appends (CPIY@3.0 -> CPIY).
  - Polymarket: dormant; its market_ids are token ids with no stable public slug,
                so we return None rather than link to a 404.
"""
from __future__ import annotations


def market_url(platform: str, market_id: str | None) -> str | None:
    """Public web URL for a leg, or None if one can't be built reliably."""
    if not market_id:
        return None
    p = (platform or "").lower()
    if p == "kalshi":
        series = market_id.split("-", 1)[0]
        return f"https://kalshi.com/markets/{series.lower()}" if series else None
    if p == "forecastex":
        symbol = market_id.split("@", 1)[0]
        return f"https://forecastex.com/markets/{symbol.upper()}" if symbol else None
    return None
