"""SQLite schema + helpers for the prediction-market arb bot.

Reuses the sibling sportsbook bot's pattern (contextmanager connect, raw SQL,
forward-only migrations) but with a prediction-market schema:

  - market_snapshots carry a `platform` column (kalshi | polymarket | sportsbook)
    and store binary YES/NO books rather than American odds.
  - arbs carry a `tax_bucket` column (single_bucket | cross_bucket) so execution
    paths can be routed per memory/default-tax-strategy.md.
  - positions / arb_legs track post-fill state for the hedge-bailout ledger.
  - tax_ledger stores per-trade Schedule 1 / Form 8949 / Form 6781 lines.

The approved-pairs registry is NOT in SQLite — it lives on disk under
safety/approved-pairs/ (human-auditable) and is read by event_matcher.py.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

from config import DATABASE_PATH

PLATFORMS = ("kalshi", "polymarket", "sportsbook", "forecastex")
TAX_BUCKETS = ("single_bucket", "cross_bucket")
POSITION_STATUSES = ("open", "settled", "bailed_out", "unhedged")

# Failure-mode catalogue from research/hedge-bailout.md (1-7).
FAILURE_MODES = {
    1: "both_filled",
    2: "both_filled_slippage",
    3: "leg_a_rejected_clean_abort",
    4: "kalshi_filled_hedge_rejected",
    5: "hedge_filled_kalshi_unfilled",
    6: "geo_block_clean_abort",
    7: "spec_change_suspended",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'sent',
    sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- One row per (platform, market, side, price-level top-of-book) observed.
-- Binary contracts: side is 'yes' or 'no', price is a probability in [0,1].
CREATE TABLE IF NOT EXISTS market_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    market_id TEXT NOT NULL,          -- kalshi ticker / polymarket market id / odds-api id
    canonical_event TEXT,             -- human label from the approved pair, if any
    side TEXT NOT NULL,               -- 'yes' | 'no'
    best_price REAL NOT NULL,         -- probability 0..1 (best ask you can BUY at)
    best_size REAL,                   -- contracts/shares available at best_price
    expires_at TEXT,                  -- ISO-8601 market close/expiry; drives the duration floor
    pair_kind TEXT,                   -- NULL/single_leg | range_replication (groups a multi-leg shape)
    fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_snap_market ON market_snapshots(platform, market_id, side);
CREATE INDEX IF NOT EXISTS idx_snap_time ON market_snapshots(fetched_at);
CREATE INDEX IF NOT EXISTS idx_snap_canon ON market_snapshots(canonical_event);

-- Detected arbs (shape-only at detection; validated flag set after registry lookup).
CREATE TABLE IF NOT EXISTS arbs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_id TEXT,                     -- approved-pair slug, or NULL if unvalidated
    canonical_event TEXT,
    tax_bucket TEXT NOT NULL DEFAULT 'single_bucket',
    validated INTEGER NOT NULL DEFAULT 0,
    gross_edge REAL NOT NULL,         -- 1 - inverse_sum, before fees
    net_edge REAL,                    -- after fees.py
    total_stake REAL,
    legs_json TEXT NOT NULL,          -- serialized leg detail
    detected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_arbs_pair ON arbs(pair_id);
CREATE INDEX IF NOT EXISTS idx_arbs_time ON arbs(detected_at);

-- Executed positions (one per arb attempt that placed at least one leg).
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    arb_id INTEGER,
    pair_id TEXT,
    canonical_event TEXT,
    tax_bucket TEXT NOT NULL DEFAULT 'single_bucket',
    status TEXT NOT NULL DEFAULT 'open',
    failure_mode INTEGER,             -- 1-7 per FAILURE_MODES
    bailout_invoked INTEGER NOT NULL DEFAULT 0,
    bailout_playbook TEXT,
    expected_edge REAL,
    realized_edge REAL,
    geo_state TEXT,
    opened_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed_at TEXT,
    FOREIGN KEY (arb_id) REFERENCES arbs(id)
);

CREATE INDEX IF NOT EXISTS idx_pos_status ON positions(status);

-- Individual legs of a position (one per platform side).
CREATE TABLE IF NOT EXISTS arb_legs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    market_id TEXT NOT NULL,
    side TEXT NOT NULL,               -- 'yes' | 'no'
    intended_price REAL,
    fill_price REAL,
    intended_size REAL,
    fill_size REAL,
    slippage REAL,
    latency_ms INTEGER,
    order_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending|filled|rejected|cancelled
    placed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (position_id) REFERENCES positions(id)
);

CREATE INDEX IF NOT EXISTS idx_legs_pos ON arb_legs(position_id);

-- Per-trade tax ledger. Written by tax_ledger.py. tax_form is the IRS line target.
CREATE TABLE IF NOT EXISTS tax_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER,
    leg_id INTEGER,
    platform TEXT NOT NULL,
    tax_bucket TEXT NOT NULL,
    tax_form TEXT NOT NULL,           -- '6781' | '8949' | 'schedule_1'
    description TEXT,
    proceeds_cents INTEGER,
    cost_basis_cents INTEGER,
    gain_loss_cents INTEGER,
    acquired_at TEXT,
    disposed_at TEXT,
    tax_year INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (position_id) REFERENCES positions(id)
);

CREATE INDEX IF NOT EXISTS idx_tax_year ON tax_ledger(tax_year, tax_form);

-- Spec-change watch: lets the bot freeze a pair (Playbook E / Phase F revalidation).
CREATE TABLE IF NOT EXISTS spec_change_flags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_id TEXT,
    platform TEXT NOT NULL,
    market_id TEXT NOT NULL,
    detail TEXT,
    flagged_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    cleared_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_spec_market ON spec_change_flags(market_id, cleared_at);

-- Human-in-the-loop approval audit. One row per decision on a validated arb
-- (manual click, autonomous auto-fire, rejection, timeout, or guardrail block).
-- Written by discord_bot.py so every trade authorization is traceable.
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    arb_dedup_key TEXT,
    canonical_event TEXT,
    tax_bucket TEXT,
    net_edge REAL,
    total_stake REAL,
    decision TEXT NOT NULL,           -- approved|auto_approved|rejected|expired|blocked
    mode TEXT,                        -- manual|autonomous
    decided_by TEXT,                  -- discord user, 'AUTONOMOUS', or 'SYSTEM'
    detail TEXT,
    decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_approvals_time ON approvals(decided_at);
"""


@contextmanager
def connect():
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def _migrate(conn) -> None:
    """Idempotent column adds for DBs created before a schema change.

    CREATE TABLE IF NOT EXISTS never alters an existing table, so a column added to
    SCHEMA must also be ALTER-ed onto older databases. Each add is guarded by a
    PRAGMA check so this is safe to run on every startup.
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(market_snapshots)")}
    if "expires_at" not in cols:
        conn.execute("ALTER TABLE market_snapshots ADD COLUMN expires_at TEXT")
    if "pair_kind" not in cols:
        conn.execute("ALTER TABLE market_snapshots ADD COLUMN pair_kind TEXT")


# ---- settings ----

def get_setting(key: str, default: str | None = None) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def log_alert(alert_type: str, title: str, body: str, status: str = "sent") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO alerts (type, title, body, status) VALUES (?, ?, ?, ?)",
            (alert_type, title, body, status),
        )


# ---- snapshots ----

def insert_snapshot(
    *,
    platform: str,
    market_id: str,
    side: str,
    best_price: float,
    best_size: float | None = None,
    canonical_event: str | None = None,
    expires_at: str | None = None,
    pair_kind: str | None = None,
) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO market_snapshots "
            "(platform, market_id, canonical_event, side, best_price, best_size, expires_at, pair_kind) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (platform, market_id, canonical_event, side, best_price, best_size, expires_at, pair_kind),
        )
        return cur.lastrowid


def latest_snapshots(
    canonical_event: str | None = None, *, max_age_sec: int | None = None
) -> list[sqlite3.Row]:
    """Newest snapshot per (platform, market_id, side).

    canonical_event: optionally scope to one event.
    max_age_sec: if set, ignore snapshots older than this many seconds (compared
        against SQLite's CURRENT_TIMESTAMP, which is UTC just like fetched_at).
        This stops a venue we've STOPPED ingesting — e.g. Polymarket while its API
        key is unset — from having day-old quotes resurrected and paired with live
        quotes from another venue into a phantom arb. None = no age filter (used by
        backtests, which want the full history).
    """
    clauses, params = [], []
    if canonical_event:
        clauses.append("canonical_event = ?")
        params.append(canonical_event)
    if max_age_sec is not None:
        clauses.append(f"fetched_at >= datetime('now', '-{int(max_age_sec)} seconds')")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with connect() as conn:
        return conn.execute(
            f"""
            SELECT s.*
            FROM market_snapshots s
            JOIN (
                SELECT platform, market_id, side, MAX(fetched_at) AS mx
                FROM market_snapshots {where}
                GROUP BY platform, market_id, side
            ) latest
              ON s.platform = latest.platform
             AND s.market_id = latest.market_id
             AND s.side = latest.side
             AND s.fetched_at = latest.mx
            {where}
            ORDER BY s.canonical_event, s.platform, s.side
            """,
            params + params,
        ).fetchall()


# ---- generic insert ----

def _insert(table: str, fields: dict) -> int:
    """INSERT a row into `table` from a column->value dict, returning the new id.

    `table` is always a hardcoded literal at the call sites below (never user
    input), so the f-string interpolation is safe from injection.
    """
    columns = ", ".join(fields.keys())
    placeholders = ", ".join("?" * len(fields))
    with connect() as conn:
        cur = conn.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
            tuple(fields.values()),
        )
        return cur.lastrowid


# ---- arbs ----

def insert_arb(**fields) -> int:
    return _insert("arbs", fields)


def list_arbs(limit: int = 200, validated_only: bool = False) -> list[sqlite3.Row]:
    where = "WHERE validated = 1" if validated_only else ""
    with connect() as conn:
        return conn.execute(
            f"SELECT * FROM arbs {where} ORDER BY detected_at DESC LIMIT ?",
            (limit,),
        ).fetchall()


# ---- positions / legs ----

def insert_position(**fields) -> int:
    return _insert("positions", fields)


def insert_leg(**fields) -> int:
    return _insert("arb_legs", fields)


def update_position(position_id: int, **fields) -> None:
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    with connect() as conn:
        conn.execute(
            f"UPDATE positions SET {sets} WHERE id = ?",
            (*fields.values(), position_id),
        )


def list_positions(status: str | None = None, limit: int = 200) -> list[sqlite3.Row]:
    where = "WHERE status = ?" if status else ""
    params = (status, limit) if status else (limit,)
    with connect() as conn:
        return conn.execute(
            f"SELECT * FROM positions {where} ORDER BY opened_at DESC LIMIT ?",
            params,
        ).fetchall()


def legs_for_position(position_id: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM arb_legs WHERE position_id = ? ORDER BY id", (position_id,)
        ).fetchall()


# ---- tax ledger ----

def insert_tax_row(**fields) -> int:
    return _insert("tax_ledger", fields)


def tax_rows_for_year(tax_year: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM tax_ledger WHERE tax_year = ? ORDER BY tax_form, disposed_at",
            (tax_year,),
        ).fetchall()


# ---- approvals (human-in-the-loop audit) ----

def record_approval(**fields) -> int:
    return _insert("approvals", fields)


def list_approvals(limit: int = 50) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM approvals ORDER BY decided_at DESC LIMIT ?", (limit,)
        ).fetchall()


# ---- spec-change flags ----

def flag_spec_change(*, platform: str, market_id: str, detail: str, pair_id: str | None = None) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO spec_change_flags (pair_id, platform, market_id, detail) "
            "VALUES (?, ?, ?, ?)",
            (pair_id, platform, market_id, detail),
        )
        return cur.lastrowid


def active_spec_flags(market_id: str) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM spec_change_flags WHERE market_id = ? AND cleared_at IS NULL",
            (market_id,),
        ).fetchall()


if __name__ == "__main__":
    init_db()
    print(f"Initialized DB at {DATABASE_PATH}")
