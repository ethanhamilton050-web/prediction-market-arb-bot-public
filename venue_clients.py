"""A long-lived holder for the per-venue read clients, shared across a whole scan pass
and across loop iterations.

WHY THIS EXISTS (a speed fix)
-----------------------------
The detection loop used to open AND close a Kalshi/ForecastEx client inside _maybe_ingest
every pass, and the verifier then opened its OWN set again for the double-look. So each
60s pass paid for the IBKR Gateway handshake (expensive — often 1-3s) TWICE and threw away
ForecastEx's per-symbol contract-ladder cache (_details_cache / _contract_cache), forcing a
full re-download of every strike ladder on the very next pass.

Holding the clients open once in live.run and threading this holder into both ingest and
the verifier fixes all of that: the Gateway connects once, the ForecastEx caches stay warm
across passes, and the same client instance's short-TTL quote cache lets the verifier's
re-look reuse a just-fetched ForecastEx quote instead of re-handshaking.

ensure_healthy() reconnects an IBKR socket that dropped between passes (it can), so a long-
running daemon self-heals. Kalshi is plain httpx with no liveness notion — kept open; a
transport error on a request just raises and is handled by the caller's try/except.
"""
from __future__ import annotations

from dataclasses import dataclass

import config


@dataclass
class VenueClients:
    """Open read clients for the venues this run uses (any may be None / unopened)."""
    kalshi: object | None = None
    polymarket: object | None = None
    forecastex: object | None = None


async def _ops_alert(msg: str) -> None:
    """Fire-and-forget ops alert. An EXPECTED venue failing to open/reconnect is a degraded
    daemon the operator must see (R30) — a print to stdout is easy to miss on a long run."""
    try:
        import discord_alerter
        await discord_alerter.send("error", "[VENUE DEGRADED]", msg)
    except Exception:  # noqa: BLE001 — alerting must never break venue setup
        pass


async def open_clients(*, want_kalshi: bool | None = None,
                       want_fx: bool | None = None) -> VenueClients:
    """Open whichever venue clients this run needs (defaults gate on config).

    Each open is independent and best-effort: a venue that can't connect (no key, Gateway
    down) is left None so the rest of the pass still runs. Imports are lazy so a missing
    optional dependency (ib_async / websockets) never breaks a seed-only scan.
    """
    want_kalshi = bool(config.KALSHI_API_KEY_ID) if want_kalshi is None else want_kalshi
    want_fx = config.FORECASTEX_ENABLED if want_fx is None else want_fx

    # Print the exception TYPE only, not str(e): raw transport/auth exception text can carry
    # request context (URLs, headers) we don't want echoed to stdout/Discord (R32).
    vc = VenueClients()
    if want_kalshi:
        try:
            import kalshi_api
            vc.kalshi = await kalshi_api.KalshiClient().__aenter__()
        except Exception as e:  # noqa: BLE001 — a down venue must not abort the pass
            print(f"venue_clients: kalshi unavailable: {type(e).__name__}")
            await _ops_alert(f"Kalshi client unavailable ({type(e).__name__}) — cross-venue arbs degraded.")
    # ponytail: the old api.polymarket.us open path was removed with that client.
    # The new read client (polymarket_clob.PolymarketCLOB) wires in here when integrated.
    if want_fx:
        try:
            import forecastex_api
            vc.forecastex = await forecastex_api.ForecastExClient().__aenter__()
        except Exception as e:  # noqa: BLE001
            print(f"venue_clients: forecastex unavailable: {type(e).__name__}")
            await _ops_alert(f"ForecastEx client unavailable ({type(e).__name__}) — cross-venue arbs degraded.")
    return vc


async def ensure_healthy(vc: VenueClients) -> VenueClients:
    """Reconnect any client whose socket dropped between passes (currently IBKR/ForecastEx).

    The IBKR socket can die silently while idle; a dead client would make every ForecastEx
    leg UNAVAILABLE. We detect a disconnected IB and reopen it, preserving the held Kalshi
    client (httpx has no persistent socket to check).
    """
    fx = vc.forecastex
    if fx is not None:
        ib = getattr(fx, "_ib", None)
        connected = bool(ib is not None and getattr(ib, "isConnected", lambda: False)())
        if not connected:
            try:
                await fx.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001 — best-effort close before reopen
                pass
            try:
                import forecastex_api
                vc.forecastex = await forecastex_api.ForecastExClient().__aenter__()
                print("venue_clients: reconnected ForecastEx Gateway")
            except Exception as e:  # noqa: BLE001
                print(f"venue_clients: ForecastEx reconnect failed: {type(e).__name__}")
                await _ops_alert(f"ForecastEx reconnect FAILED ({type(e).__name__}) — "
                                 "running without the second venue; cross-venue arbs degraded.")
                vc.forecastex = None
    return vc


async def close_clients(vc: VenueClients) -> None:
    """Close every open client (best-effort; called once when the daemon stops)."""
    for c in (vc.kalshi, vc.polymarket, vc.forecastex):
        if c is not None:
            try:
                await c.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001 — best-effort
                pass
