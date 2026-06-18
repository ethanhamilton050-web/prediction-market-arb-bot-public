import database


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
