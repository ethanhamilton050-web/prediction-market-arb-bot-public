"""Strike-matched ingestion: the two legs of a pair land under ONE canonical_event,
with the ForecastEx leg carrying its strike — so the scanner can never pair a Kalshi
bucket with an unrelated ForecastEx strike (the old whole-ladder phantom-arb bug)."""
import database
import ingest
from orderbook import OrderBook


class _FakeKalshi:
    async def get_orderbook(self, ticker, **kw):
        # YES ask 0.40 on the bucket.
        return OrderBook(ticker, yes=[(0.40, 100)], no=[(0.61, 100)])


class _FakeForecastEx:
    def __init__(self):
        self.calls = []

    async def get_orderbook(self, symbol, strike=None, *, month=None, flip=False):
        self.calls.append((symbol, strike, month))
        return OrderBook(symbol, yes=[(0.55, 80)], no=[(0.46, 80)])


async def test_pair_legs_share_canonical_and_forecastex_keeps_strike():
    database.init_db()
    plan = [{
        "canonical_event": "KXCPIYOY-26JUL — Above 3.0%",
        "kalshi_ticker": "KXCPIYOY-26JUL-T3.0",
        "forecastex_symbol": "CPIY",
        "forecastex_strike": 3.0,
    }]
    fx = _FakeForecastEx()
    written = await ingest.ingest_discovered_pairs(_FakeKalshi(), fx, plan)
    assert written == 4  # yes+no on each of the two venues

    # ForecastEx was fetched AT the matched strike, not the ladder's first contract.
    # (legacy plan entry has no month -> None, so behaviour is unchanged.)
    assert fx.calls == [("CPIY", 3.0, None)]

    rows = [dict(r) for r in database.latest_snapshots(canonical_event="KXCPIYOY-26JUL — Above 3.0%")]
    by_platform = {(r["platform"], r["side"]): r for r in rows}
    # Both venues grouped under the same canonical event.
    assert {p for (p, _s) in by_platform} == {"kalshi", "forecastex"}
    # The ForecastEx market_id carries the strike so different buckets stay distinct.
    assert all(r["market_id"] == "CPIY@3.0" for r in rows if r["platform"] == "forecastex")


async def test_pair_with_month_pins_expiry_and_encodes_in_market_id():
    database.init_db()
    plan = [{
        "canonical_event": "KXCPIYOY-26AUG — Above 3.0%",
        "kalshi_ticker": "KXCPIYOY-26AUG-T3.0",
        "forecastex_symbol": "CPIY",
        "forecastex_strike": 3.0,
        "forecastex_month": "0826",
    }]
    fx = _FakeForecastEx()
    await ingest.ingest_discovered_pairs(_FakeKalshi(), fx, plan)
    # The reference month is threaded to the fetch AND baked into the market_id, so the
    # double-look later re-fetches the same expiry.
    assert fx.calls == [("CPIY", 3.0, "0826")]
    rows = [dict(r) for r in database.latest_snapshots(canonical_event="KXCPIYOY-26AUG — Above 3.0%")]
    assert all(r["market_id"] == "CPIY@3.0@0826" for r in rows if r["platform"] == "forecastex")


async def test_range_replication_entry_ingests_three_legs():
    database.init_db()
    plan = [{
        "canonical_event": "KXCPIYOY-26JUL — 2.0% to 3.0%",
        "kalshi_ticker": "KXCPIYOY-26JUL-B2",
        "forecastex_symbol": "CPIY",
        "pair_kind": "range_replication",
        "lower_strike": 2.0, "upper_strike": 3.0,
        "forecastex_month": "0726",
    }]
    fx = _FakeForecastEx()
    written = await ingest.ingest_discovered_pairs(_FakeKalshi(), fx, plan)
    # Kalshi bucket-YES + ForecastEx P@lower (no) + ForecastEx C@upper (yes) = 3 legs.
    assert written == 3
    # Both boundary strikes fetched at the pinned month.
    assert ("CPIY", 2.0, "0726") in fx.calls and ("CPIY", 3.0, "0726") in fx.calls
    rows = [dict(r) for r in database.latest_snapshots(
        canonical_event="KXCPIYOY-26JUL — 2.0% to 3.0%")]
    sides = {(r["platform"], r["side"]) for r in rows}
    assert sides == {("kalshi", "yes"), ("forecastex", "no"), ("forecastex", "yes")}
    assert all(r["pair_kind"] == "range_replication" for r in rows)
    # Strikes ride in the ForecastEx market_ids so the legs stay distinct + re-fetchable.
    fx_ids = {r["market_id"] for r in rows if r["platform"] == "forecastex"}
    assert fx_ids == {"CPIY@2.0@0726", "CPIY@3.0@0726"}


async def test_missing_client_skips_that_venue_no_fabricated_leg():
    database.init_db()
    plan = [{
        "canonical_event": "KXU3-26JUL — Above 5.0%",
        "kalshi_ticker": "KXU3-26JUL-T5.0",
        "forecastex_symbol": "UNR",
        "forecastex_strike": 5.0,
    }]
    # Kalshi client absent (e.g. demo env / 404 ladder): only ForecastEx is ingested,
    # so no cross-venue pair can form -> safe, no phantom arb.
    written = await ingest.ingest_discovered_pairs(None, _FakeForecastEx(), plan)
    assert written == 2
    rows = [dict(r) for r in database.latest_snapshots(canonical_event="KXU3-26JUL — Above 5.0%")]
    assert {r["platform"] for r in rows} == {"forecastex"}


def test_pairs_from_discovery_degrades_on_corrupt_file(tmp_path):
    # A partial/corrupt discovered_markets.json (e.g. interrupted write) must degrade to
    # [] like a missing file, not raise JSONDecodeError into the caller.
    bad = tmp_path / "discovered_markets.json"
    bad.write_text('{"pair_plan": [ truncated', encoding="utf-8")
    assert ingest.pairs_from_discovery(path=bad) == []
