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

# Failure-mode catalogue from research/hedge-bailout.md. Only 1-4 are ever written by the
# executor/settlement path; the speculative 5-7 rows were never set, so they're dropped.
FAILURE_MODES = {
    1: "both_filled",
    2: "both_filled_slippage",
    3: "leg_a_rejected_clean_abort",
    4: "kalshi_filled_hedge_rejected",
}

SCHEMA = """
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

-- Executed positions (one per arb attempt that placed at least one leg).
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    arb_id INTEGER,
    arb_dedup_key TEXT,               -- leg-precise idempotency key; blocks duplicate open positions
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
"""

# Indexes live separately and are created AFTER _migrate so an index can safely reference a
# column the migration just backfilled onto an older DB (e.g. idx_pos_dedup -> arb_dedup_key).
INDEXES = """
CREATE INDEX IF NOT EXISTS idx_snap_market ON market_snapshots(platform, market_id, side);
CREATE INDEX IF NOT EXISTS idx_snap_time ON market_snapshots(fetched_at);
CREATE INDEX IF NOT EXISTS idx_snap_canon ON market_snapshots(canonical_event);
CREATE INDEX IF NOT EXISTS idx_arbs_pair ON arbs(pair_id);
CREATE INDEX IF NOT EXISTS idx_arbs_time ON arbs(detected_at);
CREATE INDEX IF NOT EXISTS idx_pos_status ON positions(status);
CREATE INDEX IF NOT EXISTS idx_pos_dedup ON positions(arb_dedup_key, status);
-- Atomic idempotency guard (R52): open_position_exists() below is a SELECT-then-INSERT
-- check with a race window — two concurrent execute_arb calls for the same arb (a stale
-- Discord approval racing the autonomous scan loop) can both pass it before either
-- inserts. This partial UNIQUE index makes the DB itself the source of truth: SQLite
-- treats each NULL arb_dedup_key as distinct (never collides), so only two OPEN rows
-- sharing the same real dedup key are rejected, as an IntegrityError on the INSERT.
CREATE UNIQUE INDEX IF NOT EXISTS idx_pos_dedup_open_unique
    ON positions(arb_dedup_key) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS idx_legs_pos ON arb_legs(position_id);
CREATE INDEX IF NOT EXISTS idx_tax_year ON tax_ledger(tax_year, tax_form);
CREATE INDEX IF NOT EXISTS idx_spec_market ON spec_change_flags(market_id, cleared_at);
CREATE INDEX IF NOT EXISTS idx_approvals_time ON approvals(decided_at);
"""


@contextmanager
def connect():
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    # The live loop, Flask dashboard, and discord_bot are separate PROCESSES writing this
    # same file. Without WAL + a busy timeout a concurrent writer fails immediately with
    # "database is locked" and the write (an approval row, a position right after a real
    # order) is lost. WAL lets readers not block writers; busy_timeout gives writers a real
    # wait window. rollback() keeps a crash mid-statement from leaving a half-applied write.
    conn = sqlite3.connect(DATABASE_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    # Tables first, then backfill columns on older DBs, THEN indexes — so an index can
    # reference a column the migration just added (e.g. idx_pos_dedup -> arb_dedup_key)
    # without failing 'no such column' on an upgraded DB (R42).
    with connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.executescript(INDEXES)


def _migrate(conn) -> None:
    """Forward-only column backfill for DBs created before a schema change.

    CREATE TABLE IF NOT EXISTS never alters an existing table, so any column added to SCHEMA
    must also be ALTER-ed onto older databases. Rather than hand-list each add (which silently
    breaks the next time a column is added to a table the list forgot — R42), build the
    canonical schema in a throwaway in-memory DB, read every table's expected columns, and
    ADD any the live DB is missing. Generic: the next added column is covered automatically.
    Added columns are nullable backfills (ALTER ADD can't add NOT NULL without a default).
    """
    ref = sqlite3.connect(":memory:")
    try:
        ref.executescript(SCHEMA)
        tables = [r[0] for r in ref.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        for table in tables:
            want = list(ref.execute(f"PRAGMA table_info({table})"))  # (cid, name, type, ...)
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for col in want:
                name, coltype = col[1], col[2] or ""
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {coltype}")
    finally:
        ref.close()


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


def settled_loss_cents_since(cutoff_iso: str) -> int:
    """Sum of per-position NET LOSSES (positive cents) from tax-ledger rows disposed at or
    after `cutoff_iso` (UTC isoformat — all writers use datetime.now(UTC).isoformat()).
    Gains never offset: this feeds the daily-loss kill switch, which accumulates only
    losses (mirrors BotState.record_realized)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT position_id, SUM(gain_loss_cents) AS gl FROM tax_ledger "
            "WHERE disposed_at >= ? GROUP BY position_id", (cutoff_iso,)).fetchall()
    return sum(-r["gl"] for r in rows if (r["gl"] or 0) < 0)


def bailed_out_positions_since(cutoff_iso: str) -> int:
    """Count of positions bailed out at/after `cutoff_iso`. Their unwind losses are returned
    to the caller at bailout time but NOT persisted anywhere, so a restart cannot recover
    them — callers must treat a rehydrated daily-loss figure as a LOWER BOUND when this is
    nonzero, never as the full day's loss."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM positions WHERE status = 'bailed_out' AND closed_at >= ?",
            (cutoff_iso,)).fetchone()
    return int(row["n"] or 0)


def positions_open_unfinalized() -> list[sqlite3.Row]:
    """Positions left status='open' with NO failure_mode — inserted at execution start but
    never finalized (a crash/kill between placing a leg and recording the terminal status).
    The success path always sets failure_mode, so these are recovery candidates needing manual
    reconciliation against the venues before trading resumes (R19/R26)."""
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM positions WHERE status = 'open' AND failure_mode IS NULL"
        ).fetchall()


def open_position_exists(arb_dedup_key: str | None) -> bool:
    """True if an OPEN (in-flight or live) position already exists for this arb's dedup key.

    Idempotency guard: stops the autonomous path from opening a duplicate position for the
    same arb on an edge re-fire or after a restart (the in-memory AlertMemory dedup is
    volatile and reset every scan-loop start).
    """
    if not arb_dedup_key:
        return False
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM positions WHERE arb_dedup_key = ? AND status = 'open' LIMIT 1",
            (arb_dedup_key,),
        ).fetchone()
    return row is not None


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

def active_spec_flags(market_id: str) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM spec_change_flags WHERE market_id = ? AND cleared_at IS NULL",
            (market_id,),
        ).fetchall()


if __name__ == "__main__":
    init_db()
    print(f"Initialized DB at {DATABASE_PATH}")
