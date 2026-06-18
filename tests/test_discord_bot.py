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
