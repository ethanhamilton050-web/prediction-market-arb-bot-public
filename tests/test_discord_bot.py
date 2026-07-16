"""Daily-loss circuit breaker wiring (the previously-dead DAILY_LOSS_STOP guardrail).

BotState.daily_realized_loss used to be initialized to 0.0 and never written, so the
DAILY_LOSS_STOP_USD guardrail in _execute_and_report could never fire. These tests pin
the accumulator (record_realized) and that the guardrail now blocks once it crosses
the configured stop.
"""
import datetime as _dt

import config
import database
import discord_bot


def _arb(stake=10.0):
    return discord_bot.BinaryArb(
        canonical_event="evt — daily-loss test",
        legs=[
            discord_bot.ArbLeg("kalshi", "K1", "yes", 0.45, 500, 10),
            discord_bot.ArbLeg("forecastex", "F1", "no", 0.50, 500, 10),
        ],
        gross_edge=0.05, net_edge=0.05, cost_per_pair=0.95, tax_bucket="single_bucket",
        total_stake=stake, max_contracts=250, meets_floor=True,
        platforms=("forecastex", "kalshi"),
    )


def test_record_realized_accumulates_losses_only():
    s = discord_bot.BotState()
    s.daily_realized_loss = 0.0
    s.record_realized(-100.0)   # a loss
    s.record_realized(20.0)     # a gain — ignored
    s.record_realized(-50.0)    # another loss
    assert s.daily_realized_loss == 150.0  # losses stored as a positive number


def test_record_realized_resets_on_day_rollover():
    s = discord_bot.BotState()
    s.daily_realized_loss = 300.0
    s.loss_day = _dt.date.today() - _dt.timedelta(days=1)  # pretend yesterday
    s.record_realized(-25.0)
    assert s.loss_day == _dt.date.today()
    assert s.daily_realized_loss == 25.0  # reset, then today's loss added


async def test_daily_loss_stop_blocks_execution(monkeypatch):
    database.init_db()
    monkeypatch.setattr(config, "DAILY_LOSS_STOP_USD", 500.0)

    # Sentinel: execution must NOT be attempted once the stop is hit.
    called = {"executed": False}

    async def _boom(*a, **k):
        called["executed"] = True
        return {"placed": True}

    monkeypatch.setattr(discord_bot.executor, "execute_arb", _boom)

    # Push the day's realized loss across the stop via the wired accumulator.
    discord_bot.STATE.halted = False
    discord_bot.STATE.daily_realized_loss = 0.0
    discord_bot.STATE.loss_day = _dt.date.today()
    discord_bot.STATE.record_realized(-600.0)  # cumulative loss > 500 stop

    await discord_bot._execute_and_report(
        None, _arb(), "VALIDATED", None, mode="manual", decided_by="tester")

    assert called["executed"] is False  # blocked before reaching the executor
    last = database.list_approvals(limit=1)[0]
    assert last["decision"] == "blocked"
    assert "daily loss stop hit" in last["detail"]


async def test_execution_error_alert_omits_raw_exception_text(monkeypatch):
    """R32-style leak: alerts must carry exception TYPE only, never str(e), since
    transport errors (e.g. httpx.HTTPStatusError) embed request URLs/headers in str(e)."""
    database.init_db()
    discord_bot.STATE.halted = False
    discord_bot.STATE.autonomous = False
    discord_bot.STATE.daily_realized_loss = 0.0  # a prior test leaves this polluted

    leaky_detail = "https://api.kalshi.com/secret-path?token=abc123"

    async def _boom(*a, **k):
        raise RuntimeError(leaky_detail)

    monkeypatch.setattr(discord_bot.executor, "execute_arb", _boom)

    sent = {}

    async def _fake_send(alert_type, title, body, **kwargs):
        sent["alert_type"] = alert_type
        sent["title"] = title
        sent["body"] = body
        return True

    monkeypatch.setattr(discord_bot.discord_alerter, "send", _fake_send)

    await discord_bot._execute_and_report(
        None, _arb(), "VALIDATED", None, mode="manual", decided_by="tester")

    assert sent["title"] == "[EXECUTION ERROR]"
    assert leaky_detail not in sent["body"]       # no raw exception text to Discord
    assert "RuntimeError" in sent["body"]          # type name only

    # The full detail is still preserved locally (off Discord) for operator debugging.
    last = database.list_approvals(limit=1)[0]
    assert leaky_detail in last["detail"]


# --------------------------------------------------------------------------- #
# approval_handler — routes live.scan_once's CONFIRMED+VALIDATED arbs to
# auto-execution, a manual card, or a no-op drop; return value gates whether
# live.AlertMemory consumes its cooldown. Previously untested end-to-end.
# --------------------------------------------------------------------------- #
async def test_approval_handler_halted_returns_false_and_skips_everything(monkeypatch):
    discord_bot.STATE.halted = True
    discord_bot.STATE.autonomous = True  # even autonomous must not override a halt

    async def _boom(*a, **k):
        raise AssertionError("_execute_and_report must not run while halted")

    async def _boom_post(*a, **k):
        raise AssertionError("_post_approval_request must not run while halted")

    monkeypatch.setattr(discord_bot, "_execute_and_report", _boom)
    monkeypatch.setattr(discord_bot, "_post_approval_request", _boom_post)

    result = await discord_bot.approval_handler(_arb(), "VALIDATED", None)

    assert result is False
    discord_bot.STATE.halted = False  # restore the shared singleton for later tests


async def test_approval_handler_autonomous_within_guardrails_auto_executes(monkeypatch):
    monkeypatch.setattr(config, "MIN_EDGE_AUTONOMOUS", 0.03)
    monkeypatch.setattr(config, "MAX_STAKE_USD", 25.0)
    discord_bot.STATE.halted = False
    discord_bot.STATE.autonomous = True

    called = {}

    async def _fake_execute(channel, arb, verdict, pair, *, mode, decided_by):
        called["mode"] = mode
        called["decided_by"] = decided_by

    monkeypatch.setattr(discord_bot, "_execute_and_report", _fake_execute)

    arb = _arb(stake=10.0)
    arb.net_edge = 0.05  # >= MIN_EDGE_AUTONOMOUS, stake within MAX_STAKE_USD

    result = await discord_bot.approval_handler(arb, "VALIDATED", None)

    assert result is True
    assert called == {"mode": "autonomous", "decided_by": "AUTONOMOUS"}
    discord_bot.STATE.autonomous = False  # restore the shared singleton


async def test_approval_handler_autonomous_below_edge_floor_falls_back_to_card(monkeypatch):
    monkeypatch.setattr(config, "MIN_EDGE_AUTONOMOUS", 0.03)
    monkeypatch.setattr(config, "MAX_STAKE_USD", 25.0)
    discord_bot.STATE.halted = False
    discord_bot.STATE.autonomous = True

    async def _boom(*a, **k):
        raise AssertionError("_execute_and_report must not fire outside the auto envelope")

    monkeypatch.setattr(discord_bot, "_execute_and_report", _boom)

    posted = {"called": False}

    async def _fake_post(arb, verdict, pair, verification=None):
        posted["called"] = True

    monkeypatch.setattr(discord_bot, "_post_approval_request", _fake_post)

    arb = _arb(stake=10.0)
    arb.net_edge = 0.01  # below MIN_EDGE_AUTONOMOUS -> not within guardrails

    result = await discord_bot.approval_handler(arb, "VALIDATED", None)

    assert result is True
    assert posted["called"] is True
    discord_bot.STATE.autonomous = False  # restore the shared singleton


def _wipe_tables():
    database.init_db()
    with database.connect() as c:
        for t in ("tax_ledger", "arb_legs", "approvals", "positions", "arbs"):
            c.execute(f"DELETE FROM {t}")


def test_rehydrate_daily_loss_from_settled_ledger():
    """Restart mid-day must not zero the kill switch: today's settled losses come back
    from tax_ledger, per-position and losses-only (a gain position never offsets a loss
    position, mirroring record_realized), and yesterday's losses don't leak in."""
    _wipe_tables()
    now = _dt.datetime.now(_dt.UTC).isoformat()
    old = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(days=2)).isoformat()

    lossy = database.insert_position(canonical_event="e-loss", tax_bucket="single_bucket",
                                     status="settled", failure_mode=1)
    gainy = database.insert_position(canonical_event="e-gain", tax_bucket="single_bucket",
                                     status="settled", failure_mode=1)
    stale = database.insert_position(canonical_event="e-old", tax_bucket="single_bucket",
                                     status="settled", failure_mode=1)
    # lossy nets -$25 today (its own legs offset within the position: -4000 + 1500)
    database.insert_tax_row(position_id=lossy, platform="kalshi", tax_bucket="single_bucket",
                            tax_form="6781", proceeds_cents=0, cost_basis_cents=4000,
                            gain_loss_cents=-4000, disposed_at=now, tax_year=2026)
    database.insert_tax_row(position_id=lossy, platform="forecastex", tax_bucket="single_bucket",
                            tax_form="6781", proceeds_cents=1500, cost_basis_cents=0,
                            gain_loss_cents=1500, disposed_at=now, tax_year=2026)
    # gainy is +$50 today — must NOT offset lossy
    database.insert_tax_row(position_id=gainy, platform="kalshi", tax_bucket="single_bucket",
                            tax_form="6781", proceeds_cents=9000, cost_basis_cents=4000,
                            gain_loss_cents=5000, disposed_at=now, tax_year=2026)
    # a big loss two days ago — outside today's window
    database.insert_tax_row(position_id=stale, platform="kalshi", tax_bucket="single_bucket",
                            tax_form="6781", proceeds_cents=0, cost_basis_cents=9900,
                            gain_loss_cents=-9900, disposed_at=old, tax_year=2026)

    s = discord_bot.BotState()
    s.daily_realized_loss = 0.0  # the restart wipe this guards against
    restored, bailed = s.rehydrate_daily_loss()
    assert restored == 25.0
    assert bailed == 0
    # a live accumulator larger than the ledger view must never shrink
    s.daily_realized_loss = 70.0
    restored, _ = s.rehydrate_daily_loss()
    assert restored == 70.0


def test_rehydrate_flags_todays_bailouts_as_lower_bound():
    """Bailout unwind losses are not persisted — rehydration must SAY so (count > 0),
    and must not fabricate a number for them."""
    _wipe_tables()
    database.insert_position(canonical_event="e-bail", tax_bucket="single_bucket",
                             status="bailed_out", failure_mode=4, bailout_invoked=1,
                             closed_at=_dt.datetime.now(_dt.UTC).isoformat())
    s = discord_bot.BotState()
    s.daily_realized_loss = 0.0
    restored, bailed = s.rehydrate_daily_loss()
    assert bailed == 1
    assert restored == 0.0
