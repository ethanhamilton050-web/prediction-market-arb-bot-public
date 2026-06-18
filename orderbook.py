"""Shared order-book shape emitted by every venue client.

Kalshi, Polymarket and ForecastEx clients all normalize their native quotes into
this one dataclass so `arb_scanner` / `ingest` can treat the venues uniformly.
Previously each client defined its own identical copy; this is the single source.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class OrderBook:
    """Best-ask ladders, normalized across venues.

    Prices are probability-dollars (0..1): the cost to BUY one contract of that
    side, which is what an arb leg actually pays. `market_id` is the venue's own
    identifier (Kalshi ticker, Polymarket id, ForecastEx symbol).
    """
    market_id: str
    yes: list[tuple[float, float]]  # [(price_dollars, size)] ascending price
    no: list[tuple[float, float]]

    def best_yes_ask(self) -> tuple[float, float] | None:
        return self.yes[0] if self.yes else None

    def best_no_ask(self) -> tuple[float, float] | None:
        return self.no[0] if self.no else None
