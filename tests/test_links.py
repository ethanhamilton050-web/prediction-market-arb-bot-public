"""Live-link builder: correct per-venue URLs, safe None when not buildable."""
import links


def test_kalshi_url_uses_series_lowercased():
    # Bucket ticker -> series page (the part before the first '-').
    assert links.market_url("kalshi", "KXCPIYOY-26JUL-T3.0") == "https://kalshi.com/markets/kxcpiyoy"
    assert links.market_url("kalshi", "KXFEDDECISION-26JUL") == "https://kalshi.com/markets/kxfeddecision"


def test_forecastex_url_strips_strike_suffix():
    # Strike-matched ingestion stores SYMBOL@strike; the URL is symbol-only.
    assert links.market_url("forecastex", "CPIY@3.0") == "https://forecastex.com/markets/CPIY"
    assert links.market_url("forecastex", "CPIY") == "https://forecastex.com/markets/CPIY"


def test_platform_casing_is_tolerated():
    assert links.market_url("Kalshi", "KXU3-26JUL-T5.0") == "https://kalshi.com/markets/kxu3"
    assert links.market_url("FORECASTEX", "ffdec@25") == "https://forecastex.com/markets/FFDEC"


def test_unbuildable_returns_none_not_a_bad_link():
    assert links.market_url("polymarket", "0xabc123") is None  # token id, no public slug
    assert links.market_url("kalshi", "") is None
    assert links.market_url("forecastex", None) is None
