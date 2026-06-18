"""Tests for the shared venue-client holder (open once, reuse across passes)."""
import config
import venue_clients


async def test_open_clients_all_off_returns_empty(monkeypatch):
    # No keys + ForecastEx disabled -> nothing opened, every slot None (seed-only scan).
    monkeypatch.setattr(config, "KALSHI_API_KEY_ID", "")
    monkeypatch.setattr(config, "POLYMARKET_API_KEY_ID", "")
    monkeypatch.setattr(config, "FORECASTEX_ENABLED", False)
    vc = await venue_clients.open_clients()
    assert vc.kalshi is None and vc.polymarket is None and vc.forecastex is None
    await venue_clients.close_clients(vc)  # no-op, must not raise


class _FakeFx:
    def __init__(self, connected):
        self._ib = type("IB", (), {"isConnected": lambda self: connected})()
        self.closed = False

    async def __aexit__(self, *exc):
        self.closed = True


async def test_ensure_healthy_keeps_a_live_forecastex():
    vc = venue_clients.VenueClients(forecastex=_FakeFx(connected=True))
    same = vc.forecastex
    await venue_clients.ensure_healthy(vc)
    assert vc.forecastex is same          # a connected client is left untouched
    assert same.closed is False


async def test_ensure_healthy_replaces_a_dead_forecastex():
    dead = _FakeFx(connected=False)
    vc = venue_clients.VenueClients(forecastex=dead)
    await venue_clients.ensure_healthy(vc)
    # A disconnected socket is closed and a reconnect attempted; with no live Gateway in
    # the test container the reconnect fails, so the slot ends up None (never the dead one).
    assert dead.closed is True
    assert vc.forecastex is not dead
