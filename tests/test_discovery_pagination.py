"""Discovery pagination: the cursor must actually advance (it was a latent bug),
and discover_all_open must walk the whole open catalog."""
import discovery


class PagedClient:
    """Fake Kalshi client that returns one page per cursor step."""

    def __init__(self, pages):
        # pages: list of (markets, next_cursor). next_cursor "" / None ends it.
        self.pages = pages
        self.seen_cursors = []
        self.seen_series = []

    async def list_markets(self, *, limit=100, status="open",
                           series_ticker=None, cursor=None):
        self.seen_cursors.append(cursor)
        self.seen_series.append(series_ticker)
        idx = 0 if cursor in (None, "") else int(cursor)
        markets, nxt = self.pages[idx]
        return {"markets": markets, "cursor": nxt}


def _mkt(ticker, event_ticker, title):
    return {"ticker": ticker, "event_ticker": event_ticker, "series_ticker":
            ticker.split("-", 1)[0], "title": title, "yes_sub_title": "Above 3%",
            "strike_type": "greater", "floor_strike": 3.0, "status": "open"}


async def test_discover_all_open_walks_every_page():
    pages = [
        ([_mkt("KXCPIYOY-26JUL-T3.0", "KXCPIYOY-26JUL", "CPI above 3%")], "1"),
        ([_mkt("KXFOO-26JUL-T1.0", "KXFOO-26JUL", "Foo above 1%")], ""),  # last page
    ]
    client = PagedClient(pages)
    events = await discovery.discover_all_open(client, pause_sec=0)
    # Both pages consumed -> both event ladders present.
    tickers = {e.event_ticker for e in events}
    assert tickers == {"KXCPIYOY-26JUL", "KXFOO-26JUL"}
    # Cursor advanced: first call None, second call "1".
    assert client.seen_cursors == [None, "1"]
    # No series filter on the all-open path.
    assert client.seen_series == [None, None]


def test_merge_events_unions_buckets_and_fills_suggestion():
    # The "see all" merge must union buckets (dedupe by ticker) and not lose a
    # ForecastEx suggestion that only one source had — so the matchable econ ladders
    # survive even when the huge sports catalog is merged in.
    def bucket(t, strike):
        return discovery.KalshiBucket(t, "EVT", "S", "title", "Above", "greater",
                                      strike, None, None, None, "open")

    a = discovery.KalshiEvent("EVT", "S", "title", buckets=[bucket("EVT-T1", 1.0)],
                              suggested_forecastex=None)
    b = discovery.KalshiEvent("EVT", "S", "title",
                              buckets=[bucket("EVT-T1", 1.0), bucket("EVT-T2", 2.0)],
                              suggested_forecastex="CPIY")
    c = discovery.KalshiEvent("OTHER", "S2", "other", buckets=[bucket("OTHER-T1", 1.0)])

    merged = discovery._merge_events([a], [b, c])
    by = {e.event_ticker: e for e in merged}
    assert set(by) == {"EVT", "OTHER"}
    assert len(by["EVT"].buckets) == 2                 # T1 deduped, T2 unioned in
    assert by["EVT"].suggested_forecastex == "CPIY"    # filled from the second source


def test_suggest_forecastex_tiebreak_is_deterministic():
    # FFDEC ["fed","rate"] and UNR ["unemployment","rate"] both share "rate". A title
    # matching both with equal keyword count must resolve deterministically (by symbol
    # name), not by dict order.
    title = "Will the fed rate rise as the unemployment rate climbs?"
    assert discovery.suggest_forecastex(title) == "FFDEC"  # lexicographically first of the tie
    # Single-symbol matches are unaffected.
    assert discovery.suggest_forecastex("US House control 2026") == "HORC"


async def test_discover_kalshi_advances_cursor_within_a_series():
    # Regression: the per-series loop used to read the cursor but never pass it back,
    # so only the first page of each series was ever fetched.
    pages = [
        ([_mkt("KXCPIYOY-26JUL-T3.0", "KXCPIYOY-26JUL", "CPI above 3%")], "1"),
        ([_mkt("KXCPIYOY-26JUL-T4.0", "KXCPIYOY-26JUL", "CPI above 4%")], ""),
    ]
    client = PagedClient(pages)
    events = await discovery.discover_kalshi(client, series_tickers=["KXCPIYOY"], pause_sec=0)
    # Both buckets from both pages must be grouped into the one ladder.
    assert len(events) == 1
    assert len(events[0].buckets) == 2
    assert client.seen_cursors == [None, "1"]
