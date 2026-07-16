import database


def test_connect_enables_wal_and_busy_timeout():
    # Multiple processes (live loop + dashboard + discord_bot) write this DB; WAL +
    # a busy timeout keep a concurrent writer from instantly losing an approval/position.
    database.init_db()
    with database.connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000


def test_migrate_backfills_missing_columns(tmp_path, monkeypatch):
    # R42: an OLD db whose positions table predates arb_dedup_key must get the column
    # backfilled by the generalized migration, not fail with 'no such column'.
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, status TEXT)")
    con.commit()
    con.close()
    monkeypatch.setattr(database, "DATABASE_PATH", db)
    database.init_db()
    with database.connect() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(positions)")}
    assert "arb_dedup_key" in cols and "failure_mode" in cols


def test_positions_open_unfinalized_detects_midwrite_crash():
    # R19: an 'open' position with no failure_mode = inserted but never finalized (crash).
    database.init_db()
    with database.connect() as c:
        c.execute("DELETE FROM tax_ledger")
        c.execute("DELETE FROM arb_legs")
        c.execute("DELETE FROM positions")
    database.insert_position(canonical_event="ok", status="open", failure_mode=1)  # finalized
    stuck_id = database.insert_position(canonical_event="stuck", status="open")     # crashed mid-write
    flagged = database.positions_open_unfinalized()
    assert [p["id"] for p in flagged] == [stuck_id]


def _insert_at(conn, *, platform, side, price, age_sec, event, market_id="M1"):
    """Insert a snapshot with fetched_at backdated by age_sec (UTC, like CURRENT_TIMESTAMP)."""
    conn.execute(
        "INSERT INTO market_snapshots "
        "(platform, market_id, canonical_event, side, best_price, best_size, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, datetime('now', ?))",
        (platform, market_id, event, side, price, 500, f"-{age_sec} seconds"),
    )


def test_latest_snapshots_drops_stale_when_max_age_set():
    database.init_db()
    event = "freshness-test-event"
    with database.connect() as conn:
        conn.execute("DELETE FROM market_snapshots WHERE canonical_event = ?", (event,))
        # Live ForecastEx YES (5s old) + 2-day-stale Polymarket NO — the phantom-arb shape.
        _insert_at(conn, platform="forecastex", side="yes", price=0.24, age_sec=5,
                   event=event, market_id="HORC")
        _insert_at(conn, platform="polymarket", side="no", price=0.28, age_sec=172800,
                   event=event, market_id="house-2026")

    # No cutoff: both legs come back (old behaviour, used by backtests).
    both = database.latest_snapshots(event)
    assert {r["platform"] for r in both} == {"forecastex", "polymarket"}

    # 10-minute cutoff: the 2-day-old Polymarket leg is excluded -> no phantom pair.
    fresh = database.latest_snapshots(event, max_age_sec=600)
    assert {r["platform"] for r in fresh} == {"forecastex"}
