"""Per-trade tax ledger.

research/tax-treatment.md: tax reporting for cross-platform arb CANNOT be
reconstructed from 1099s alone, so the bot writes its own per-leg ledger as trades
settle. Each leg maps to an IRS line target:

  - Kalshi / Polymarket (CFTC-regulated event contracts) -> Section 1256 candidates,
    reported on **Form 6781** (60/40 long/short capital gains), flowing to 8949/Sch D.
  - Sportsbook winnings (cross-bucket) -> gambling income on **Schedule 1**;
    losses (if itemizing) on Schedule A. These do NOT net against 1256 gains —
    the structural asymmetry behind the single-bucket-first strategy
    (memory/default-tax-strategy.md).

This module classifies a settled leg and writes the ledger row. It is NOT tax
advice — the operator confirms treatment with a CPA before flipping tax mode.
"""
from __future__ import annotations

from datetime import datetime

import database

# Which IRS form each platform's leg lands on.
FORM_6781 = "6781"          # Section 1256 contracts (Kalshi, Polymarket, ForecastEx)
FORM_8949 = "8949"          # non-1256 capital disposition (fallback)
SCHEDULE_1 = "schedule_1"   # gambling income (sportsbook)

PLATFORM_FORM = {
    "kalshi": FORM_6781,
    "polymarket": FORM_6781,
    "forecastex": FORM_6781,
    "sportsbook": SCHEDULE_1,
}


def form_for_platform(platform: str) -> str:
    return PLATFORM_FORM.get(platform, FORM_8949)


def record_leg(
    *,
    position_id: int | None,
    leg_id: int | None,
    platform: str,
    tax_bucket: str,
    description: str,
    proceeds_cents: int,
    cost_basis_cents: int,
    acquired_at: str | None,
    disposed_at: str | None,
    tax_year: int | None = None,
) -> int:
    """Write one settled leg to the tax ledger. Amounts are INTEGER CENTS (money is carried
    as cents end-to-end so per-leg rows sum exactly to the position-level realized P&L — no
    round-each-leg vs round-the-sum drift on an IRS document, R18)."""
    if tax_year is None and disposed_at:
        tax_year = _year_of(disposed_at)
    return database.insert_tax_row(
        position_id=position_id,
        leg_id=leg_id,
        platform=platform,
        tax_bucket=tax_bucket,
        tax_form=form_for_platform(platform),
        description=description,
        proceeds_cents=proceeds_cents,
        cost_basis_cents=cost_basis_cents,
        gain_loss_cents=proceeds_cents - cost_basis_cents,
        acquired_at=acquired_at,
        disposed_at=disposed_at,
        tax_year=tax_year,
    )


def _year_of(iso_ts: str) -> int | None:
    try:
        return datetime.fromisoformat(iso_ts.replace("Z", "")).year
    except ValueError:
        return None


def year_summary(tax_year: int) -> dict:
    """Aggregate gain/loss per form for a tax year. Surfaces the bucket split so
    the dashboard can show that 1256 and gambling income do NOT net."""
    rows = database.tax_rows_for_year(tax_year)
    summary: dict[str, dict] = {}
    for r in rows:
        form = r["tax_form"]
        bucket = summary.setdefault(form, {"gain_loss_cents": 0, "legs": 0})
        bucket["gain_loss_cents"] += r["gain_loss_cents"] or 0
        bucket["legs"] += 1
    return {
        "tax_year": tax_year,
        "by_form": {f: {"gain_loss": v["gain_loss_cents"] / 100, "legs": v["legs"]}
                    for f, v in summary.items()},
        "note": "Section 1256 (Form 6781) gains do NOT net against gambling income "
                "(Schedule 1). See research/tax-treatment.md.",
    }
