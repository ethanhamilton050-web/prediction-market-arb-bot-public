"""Bidirectional Discord bot: human-in-the-loop approval + autonomous mode.

This is the approval layer described in SESSION_HANDOFF step 3. It logs in as a
real bot user (DISCORD_BOT_TOKEN), runs the detection loop (live.scan_once), and
for every VALIDATED arb either:

  * MANUAL mode (default): posts an Approve/Reject card to #commands. Only the
    operator (DISCORD_OPERATOR_USER_ID) may decide. Approve -> execute_arb.
  * AUTONOMOUS mode (/autonomous on): arbs that clear EVERY guardrail auto-fire;
    anything that doesn't still falls back to a manual card.

Guardrails apply in BOTH modes and cannot be bypassed from chat:
    - per-trade stake cap        config.MAX_STAKE_USD ($100)
    - net-edge floor (auto)      config.MIN_EDGE_AUTONOMOUS
    - bucket edge floor          enforced inside executor.preflight_check
    - kill switch                /halt  (and STATE.halted)
    - approval card timeout      config.APPROVAL_TIMEOUT_SEC

IMPORTANT: this layer sits IN FRONT of executor.execute_arb, whose real
order-placement code is still a Phase-1 stub (executor.py). Approving today runs
the full pipeline and reports what *would* happen; no real order is sent until
(a) the executor's placement code is written, (b) EXECUTION_ENABLED=true, and
(c) venue credentials are set. The approval UX and audit trail are fully live now.

Run:  py discord_bot.py
Deps: pip install discord.py  (already in requirements.txt)
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import traceback

import discord
from discord import app_commands
from discord.ext import commands

import config
import database
import discord_alerter
import event_matcher
import executor
import live
import reporting
import settlement
from arb_scanner import ArbLeg, BinaryArb

_money = discord_alerter._money
_pct = discord_alerter._pct


# --------------------------------------------------------------------------- #
# Runtime state
# --------------------------------------------------------------------------- #
class BotState:
    """Mutable in-memory switches the operator flips from chat."""

    def __init__(self) -> None:
        self.autonomous = config.AUTONOMOUS_MODE
        self.halted = False
        # Accumulated realized LOSS (a positive number) for the current day; guards
        # DAILY_LOSS_STOP. record_realized() feeds it from settled/unwound outcomes and
        # resets it on a day boundary.
        self.daily_realized_loss = 0.0
        self.loss_day = _dt.date.today()

    def record_realized(self, realized_pnl: float) -> None:
        """Fold one position's realized P&L into the daily loss accumulator.

        Rolls the accumulator to 0 on a new calendar day, then adds the loss (only
        negative P&L counts, stored as a positive number) so the DAILY_LOSS_STOP_USD
        guardrail in _execute_and_report becomes effective.
        """
        today = _dt.date.today()
        if today != self.loss_day:
            self.loss_day = today
            self.daily_realized_loss = 0.0
        if realized_pnl < 0:
            self.daily_realized_loss += -realized_pnl

    def mode(self) -> str:
        return "autonomous" if self.autonomous else "manual"


STATE = BotState()


def _is_operator(user_id: int) -> bool:
    op = config.DISCORD_OPERATOR_USER_ID
    return bool(op) and str(user_id) == str(op)


def _arb_embed(arb, verdict: str, *, title: str, color: int, verification=None) -> discord.Embed:
    embed = discord.Embed(title=title, color=color)
    embed.add_field(name="Event", value=arb.canonical_event, inline=False)
    embed.add_field(name="Edge (gross → net)",
                    value=f"{_pct(arb.gross_edge)} → {_pct(arb.net_edge)}", inline=True)
    embed.add_field(name="Stake", value=_money(arb.total_stake), inline=True)
    # When a verification is available, show the accuracy evidence on the card too,
    # so the operator approves against the math, not just a price.
    if verification is not None:
        depth = verification.math.min_depth
        embed.add_field(name="Depth",
                        value=f"{depth:.0f} ct" if depth is not None else "unknown", inline=True)
        embed.add_field(name="Math — do the legs agree?",
                        value=discord_alerter._agreement_line(verification.math), inline=False)
        embed.add_field(name="Double-look",
                        value=discord_alerter._relook_line(verification.relook), inline=False)
    legs = "\n".join(discord_alerter._leg_line(leg) for leg in arb.legs)
    embed.add_field(name="Legs", value=legs or "—", inline=False)
    return embed


# --------------------------------------------------------------------------- #
# Execution + guardrails (shared by manual approve and autonomous auto-fire)
# --------------------------------------------------------------------------- #
async def _execute_and_report(channel, arb, verdict, pair, *, mode: str, decided_by: str) -> None:
    """Run guardrails, then executor.execute_arb, then report + audit the outcome."""
    # --- guardrails (enforced regardless of mode) ---
    if STATE.halted:
        database.record_approval(
            arb_dedup_key=arb.dedup_key, canonical_event=arb.canonical_event,
            tax_bucket=arb.tax_bucket, net_edge=arb.net_edge, total_stake=arb.total_stake,
            decision="blocked", mode=mode, decided_by=decided_by, detail="bot halted",
        )
        if channel:
            await channel.send("⛔ Halted — ignoring approval.")
        return

    if arb.total_stake > config.MAX_STAKE_USD:
        detail = f"stake {_money(arb.total_stake)} exceeds MAX_STAKE_USD {_money(config.MAX_STAKE_USD)}"
        database.record_approval(
            arb_dedup_key=arb.dedup_key, canonical_event=arb.canonical_event,
            tax_bucket=arb.tax_bucket, net_edge=arb.net_edge, total_stake=arb.total_stake,
            decision="blocked", mode=mode, decided_by=decided_by, detail=detail,
        )
        if channel:
            await channel.send(f"⛔ Blocked: {detail}")
        return

    if STATE.daily_realized_loss >= config.DAILY_LOSS_STOP_USD > 0:
        detail = f"daily loss stop hit ({_money(STATE.daily_realized_loss)})"
        database.record_approval(
            arb_dedup_key=arb.dedup_key, canonical_event=arb.canonical_event,
            tax_bucket=arb.tax_bucket, net_edge=arb.net_edge, total_stake=arb.total_stake,
            decision="blocked", mode=mode, decided_by=decided_by, detail=detail,
        )
        if channel:
            await channel.send(f"⛔ Blocked: {detail}")
        return

    # --- record the authorization, then attempt execution ---
    decision = "auto_approved" if mode == "autonomous" else "approved"
    database.record_approval(
        arb_dedup_key=arb.dedup_key, canonical_event=arb.canonical_event,
        tax_bucket=arb.tax_bucket, net_edge=arb.net_edge, total_stake=arb.total_stake,
        decision=decision, mode=mode, decided_by=decided_by, detail="passed guardrails",
    )

    try:
        outcome = await executor.execute_arb(arb, verdict, pair)
    except Exception as e:  # noqa: BLE001 — never let one bad arb kill the loop
        await discord_alerter.send("error", "[EXECUTION ERROR]", f"{arb.canonical_event}\n`{e}`")
        return

    pos = outcome.get("position_id")
    # Feed any realized P&L the executor reports (e.g. a bailout unwind loss) into the
    # daily-loss accumulator so DAILY_LOSS_STOP_USD can halt further trading. Settled
    # positions are also folded in via STATE.record_realized in the /settle handler.
    if outcome.get("realized_pnl") is not None:
        STATE.record_realized(outcome["realized_pnl"])
    if outcome.get("bailout"):
        # execute_arb already fired the detailed [BAILOUT EXECUTED] / [UNHEDGED] alert.
        return
    if outcome.get("placed"):
        re = outcome.get("realized_edge")
        re_txt = f" · realized edge {_pct(re)}" if re is not None else ""
        await discord_alerter.send(
            "settled", "[ARB EXECUTED — BOTH LEGS FILLED]",
            f"{arb.canonical_event}\nAuthorized by **{decided_by}** ({mode}). "
            f"Position #{pos} open{re_txt}.",
            fields=discord_alerter.arb_fields(arb),
        )
    else:
        reasons = ", ".join(outcome.get("reasons", [])) or "preflight blocked"
        await discord_alerter.send(
            "info", "[APPROVED — NOT PLACED]",
            f"{arb.canonical_event}\nAuthorized by **{decided_by}** ({mode}), but execution "
            f"was not completed:\n`{reasons}`",
        )


# --------------------------------------------------------------------------- #
# Approval card (buttons)
# --------------------------------------------------------------------------- #
class ApprovalView(discord.ui.View):
    """An Approve/Reject card for one validated arb. Operator-only buttons."""

    def __init__(self, arb, verdict, pair):
        super().__init__(timeout=config.APPROVAL_TIMEOUT_SEC)
        self.arb = arb
        self.verdict = verdict
        self.pair = pair
        self.decided = False
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not _is_operator(interaction.user.id):
            await interaction.response.send_message(
                "🚫 You're not the configured operator — only they can approve trades.",
                ephemeral=True,
            )
            return False
        return True

    def _disable(self) -> None:
        for child in self.children:
            child.disabled = True

    @discord.ui.button(label="✅ Approve", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.decided:
            await interaction.response.send_message("Already decided.", ephemeral=True)
            return
        self.decided = True
        self._disable()
        await interaction.response.edit_message(
            content=f"✅ Approved by {interaction.user.mention} — executing…", view=self
        )
        await _execute_and_report(
            interaction.channel, self.arb, self.verdict, self.pair,
            mode="manual", decided_by=str(interaction.user),
        )
        self.stop()

    @discord.ui.button(label="❌ Reject", style=discord.ButtonStyle.danger)
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.decided:
            await interaction.response.send_message("Already decided.", ephemeral=True)
            return
        self.decided = True
        self._disable()
        database.record_approval(
            arb_dedup_key=self.arb.dedup_key, canonical_event=self.arb.canonical_event,
            tax_bucket=self.arb.tax_bucket, net_edge=self.arb.net_edge,
            total_stake=self.arb.total_stake, decision="rejected", mode="manual",
            decided_by=str(interaction.user), detail="operator rejected",
        )
        await interaction.response.edit_message(
            content=f"❌ Rejected by {interaction.user.mention}.", view=self
        )
        self.stop()

    async def on_timeout(self) -> None:
        if self.decided:
            return
        self.decided = True
        self._disable()
        database.record_approval(
            arb_dedup_key=self.arb.dedup_key, canonical_event=self.arb.canonical_event,
            tax_bucket=self.arb.tax_bucket, net_edge=self.arb.net_edge,
            total_stake=self.arb.total_stake, decision="expired", mode="manual",
            decided_by="SYSTEM", detail=f"no response in {config.APPROVAL_TIMEOUT_SEC}s",
        )
        if self.message:
            try:
                await self.message.edit(content="⌛ Expired — not approved in time.", view=self)
            except discord.HTTPError:
                pass


# --------------------------------------------------------------------------- #
# Bot wiring
# --------------------------------------------------------------------------- #
intents = discord.Intents.default()  # default is enough for slash commands + buttons
bot = commands.Bot(command_prefix="!", intents=intents)


def _commands_channel():
    cid = config.DISCORD_CHANNEL_COMMANDS_ID
    return bot.get_channel(int(cid)) if cid else None


async def _post_approval_request(arb, verdict, pair, verification=None) -> None:
    channel = _commands_channel()
    if channel is None:
        # No channel configured — degrade to a plain alert so nothing is silently lost.
        if verification is not None:
            await discord_alerter.alert_verified(verdict, verification, pair=pair)
        else:
            await discord_alerter.alert_arb(verdict, arb, pair=pair)
        return
    embed = _arb_embed(arb, verdict, title="🔔 APPROVAL NEEDED — Confirmed arb",
                       color=0x57F287, verification=verification)
    view = ApprovalView(arb, verdict, pair)
    view.message = await channel.send(
        content="A confirmed, validated arb is ready. Approve to execute, or reject.",
        embed=embed, view=view,
    )


async def approval_handler(arb, verdict, pair, verification=None) -> None:
    """Routed here by live.scan_once for every CONFIRMED + VALIDATED arb."""
    if STATE.halted:
        return

    if STATE.autonomous:
        within_guardrails = (
            arb.net_edge >= config.MIN_EDGE_AUTONOMOUS
            and arb.total_stake <= config.MAX_STAKE_USD
        )
        if within_guardrails:
            await _execute_and_report(
                _commands_channel(), arb, verdict, pair,
                mode="autonomous", decided_by="AUTONOMOUS",
            )
            return
        # Edge/stake outside the auto envelope -> fall back to a manual card.
    await _post_approval_request(arb, verdict, pair, verification)


async def _scan_loop() -> None:
    database.init_db()
    memory = live.AlertMemory(last_seen={})
    print(f"scan loop started (interval={config.SCAN_INTERVAL_SEC}s, mode={STATE.mode()})")
    while True:
        if not STATE.halted:
            try:
                await live.scan_once(
                    memory, min_net_edge=0.0, cooldown_min=live.DEFAULT_COOLDOWN_MIN,
                    approval_handler=approval_handler,
                )
            except Exception:  # noqa: BLE001 — a scan error must not kill the bot
                traceback.print_exc()
        await asyncio.sleep(config.SCAN_INTERVAL_SEC)


@bot.event
async def on_ready() -> None:
    print(f"logged in as {bot.user} (id={bot.user.id})")
    guilds = list(bot.guilds)
    print(f"in {len(guilds)} server(s): "
          + (", ".join(f"{g.name!r} (id={g.id})" for g in guilds) or "(none!)"))
    if not config.DISCORD_OPERATOR_USER_ID:
        print("WARNING: DISCORD_OPERATOR_USER_ID is empty — nobody can approve trades. "
              "Set it in .env to your Discord user id.")
    # Sync slash commands to every server the bot is actually a member of, so they
    # appear regardless of whether DISCORD_GUILD_ID matches. A 403 here means the
    # bot was invited WITHOUT the applications.commands scope — re-invite to fix.
    invite_url = (f"https://discord.com/api/oauth2/authorize?client_id={bot.user.id}"
                  "&permissions=84992&scope=bot%20applications.commands")
    for g in guilds:
        guild = discord.Object(id=g.id)
        try:
            bot.tree.copy_global_to(guild=guild)
            cmds = await bot.tree.sync(guild=guild)
            print(f"synced {len(cmds)} command(s) to {g.name!r}: "
                  + ", ".join(f"/{c.name}" for c in cmds))
        except discord.Forbidden:
            print(f"ERROR: 403 syncing to {g.name!r} — this bot is MISSING the "
                  "'applications.commands' scope in that server.\n"
                  f"  Fix: re-invite via this URL (pick {g.name!r}), then restart:\n"
                  f"  {invite_url}")
    if not getattr(bot, "_scan_started", False):
        bot._scan_started = True
        bot.loop.create_task(_scan_loop())


# --------------------------------------------------------------------------- #
# Slash commands (operator-gated where they change behaviour)
# --------------------------------------------------------------------------- #
def _require_operator(interaction: discord.Interaction) -> bool:
    return _is_operator(interaction.user.id)


@bot.tree.command(description="Show the bot's current mode, guardrails, and recent activity.")
async def status(interaction: discord.Interaction) -> None:
    recent = database.list_approvals(limit=5)
    lines = "\n".join(
        f"• {r['decided_at']} — {r['decision']} ({r['mode']}) {r['canonical_event']}"
        for r in recent
    ) or "—"
    embed = discord.Embed(title="Arb bot status", color=0x5865F2)
    embed.add_field(name="Mode", value=STATE.mode().upper(), inline=True)
    embed.add_field(name="Halted", value="YES" if STATE.halted else "no", inline=True)
    embed.add_field(name="Execution", value="ON" if config.EXECUTION_ENABLED else "off (detection)", inline=True)
    embed.add_field(name="Max stake", value=_money(config.MAX_STAKE_USD), inline=True)
    embed.add_field(name="Auto min edge", value=_pct(config.MIN_EDGE_AUTONOMOUS), inline=True)
    embed.add_field(name="Daily loss stop", value=_money(config.DAILY_LOSS_STOP_USD), inline=True)
    embed.add_field(name="Recent decisions", value=lines, inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(description="OPERATOR: stop all approvals and auto-execution immediately.")
async def halt(interaction: discord.Interaction) -> None:
    if not _require_operator(interaction):
        await interaction.response.send_message("🚫 Operator only.", ephemeral=True)
        return
    STATE.halted = True
    await interaction.response.send_message("⛔ **HALTED.** No arbs will be acted on until `/resume`.")


@bot.tree.command(description="OPERATOR: resume after a halt.")
async def resume(interaction: discord.Interaction) -> None:
    if not _require_operator(interaction):
        await interaction.response.send_message("🚫 Operator only.", ephemeral=True)
        return
    STATE.halted = False
    await interaction.response.send_message(f"▶️ Resumed in **{STATE.mode()}** mode.")


@bot.tree.command(description="OPERATOR: turn autonomous (auto-execute within guardrails) on/off.")
@app_commands.describe(switch="on or off")
async def autonomous(interaction: discord.Interaction, switch: str) -> None:
    if not _require_operator(interaction):
        await interaction.response.send_message("🚫 Operator only.", ephemeral=True)
        return
    want = switch.strip().lower() in ("on", "true", "yes", "1")
    STATE.autonomous = want
    if want:
        await interaction.response.send_message(
            "⚠️ **AUTONOMOUS MODE ON.** Arbs clearing all guardrails will execute without a click.\n"
            f"Guardrails: max {_money(config.MAX_STAKE_USD)}/trade · min edge "
            f"{_pct(config.MIN_EDGE_AUTONOMOUS)} · daily loss stop {_money(config.DAILY_LOSS_STOP_USD)} · "
            "`/halt` to kill instantly."
        )
    else:
        await interaction.response.send_message("✅ Autonomous mode **off** — back to manual approval.")


@bot.tree.command(description="OPERATOR: post a fake validated arb to test the approve/reject flow.")
async def testarb(interaction: discord.Interaction) -> None:
    if not _require_operator(interaction):
        await interaction.response.send_message("🚫 Operator only.", ephemeral=True)
        return
    contracts, cost = 100.0, 0.96
    arb = BinaryArb(
        canonical_event="TEST — synthetic arb (drill, not a real market)",
        legs=[
            ArbLeg("kalshi", "TEST-KALSHI", "yes", 0.58, 500, contracts),
            ArbLeg("forecastex", "TEST-FORECASTEX", "no", 0.38, 500, contracts),
        ],
        gross_edge=0.04, net_edge=0.035, cost_per_pair=cost, tax_bucket="single_bucket",
        total_stake=round(contracts * cost, 2), max_contracts=contracts, meets_floor=True,
        platforms=("forecastex", "kalshi"),
    )
    await interaction.response.send_message("Posting a test approval card to the commands channel…", ephemeral=True)
    await _post_approval_request(arb, event_matcher.VALIDATED, None)


@bot.tree.command(description="Show open positions awaiting settlement.")
async def positions(interaction: discord.Interaction) -> None:
    rows = database.list_positions(status="open", limit=15)
    lines = "\n".join(
        f"#{r['id']} {r['canonical_event']} — fm {r['failure_mode'] or '—'}"
        f"{' (BAILOUT)' if r['bailout_invoked'] else ''}"
        for r in rows
    ) or "No open positions."
    await interaction.response.send_message(f"**Open positions**\n{lines}", ephemeral=True)


@bot.tree.command(description="Realized P&L and edge stats from the measurement window.")
async def pnl(interaction: discord.Interaction) -> None:
    rep = reporting.measurement_window_report()
    e, p = rep["edge"], rep["pnl"]
    embed = discord.Embed(title="P&L / measurement window", color=0x57F287)
    embed.add_field(name="Realized P&L", value=_money(p["total_pnl"]), inline=True)
    embed.add_field(name="Positions w/ realized", value=str(e["positions"]), inline=True)
    embed.add_field(name="Realized / expected edge",
                    value=f"{_pct(e['mean_realized'])} / {_pct(e['mean_expected'])}", inline=False)
    embed.add_field(name="Bailouts / unhedged",
                    value=f"{rep['bailouts']['bailouts']} / {rep['bailouts']['unhedged']}", inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(description="Recent approval decisions.")
async def approvals(interaction: discord.Interaction) -> None:
    rows = database.list_approvals(limit=10)
    lines = "\n".join(
        f"{r['decided_at']} — {r['decision']} ({r['mode']}) {r['canonical_event']}"
        for r in rows
    ) or "No approval decisions yet."
    await interaction.response.send_message(f"**Recent approvals**\n{lines}", ephemeral=True)


@bot.tree.command(description="OPERATOR: settle a position by id. winners='K1=yes,F1=yes'")
@app_commands.describe(position_id="position id", winners="comma list of market_id=side")
async def settle(interaction: discord.Interaction, position_id: int, winners: str) -> None:
    if not _require_operator(interaction):
        await interaction.response.send_message("🚫 Operator only.", ephemeral=True)
        return
    try:
        winning_sides = dict(part.split("=", 1) for part in winners.split(",") if "=" in part)
    except ValueError:
        await interaction.response.send_message("Bad format. Use `K1=yes,F1=yes`.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    out = await settlement.settle_position(position_id, winning_sides)
    if out.get("settled"):
        STATE.record_realized(out["realized_pnl"])
        await interaction.followup.send(
            f"✅ Settled #{position_id}: realized {_money(out['realized_pnl'])} "
            f"({_pct(out['realized_edge'])}).", ephemeral=True)
    else:
        await interaction.followup.send(f"⚠️ {out.get('error', 'could not settle')}", ephemeral=True)


def main() -> None:
    token = config.DISCORD_BOT_TOKEN
    if not token:
        raise SystemExit("DISCORD_BOT_TOKEN is empty in .env — set it first.")
    bot.run(token)


if __name__ == "__main__":
    main()
