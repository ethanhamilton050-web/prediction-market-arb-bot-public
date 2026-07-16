"""Limitless parsing: no-ask complement (1 - bid) and market/price normalization.

Pure dict-in/dataclass-out — no network. Regression guard for the 1-price complement
that feeds every cross-venue arb built on a Limitless leg (see limitless_api.py:137)."""
from limitless_api import _book, _market, _norm_price


def test_book_no_side_is_one_minus_bid_ascending():
    raw = {
        "asks": [{"price": "0.60", "size": "100000000"}, {"price": "0.65", "size": "5"}],
        "bids": [{"price": "0.55", "size": "10"}, {"price": "0.40", "size": "20"}],
    }
    ob = _book("mkt", raw)
    # yes = asks, sorted ascending by price, size passed through raw (unscaled).
    assert ob.best_yes_ask() == (0.60, 100000000.0)
    assert ob.yes == sorted(ob.yes)
    # no = 1 - bid price, so the best (lowest) no-ask comes from the highest bid.
    assert ob.best_no_ask() == (1.0 - 0.55, 10.0)
    assert ob.no == sorted(ob.no)
    assert ob.market_id == "mkt"


def test_book_empty_sides_yield_no_legs():
    ob = _book("mkt", {"asks": [], "bids": []})
    assert ob.best_yes_ask() is None
    assert ob.best_no_ask() is None


def test_norm_price_fraction_passthrough_and_percent_scaled():
    assert _norm_price(0.42) == 0.42                  # CLOB: already a fraction
    assert round(_norm_price(57.2), 6) == 0.572       # AMM: percent, needs /100
    assert _norm_price(None) is None
    assert _norm_price("bad") is None


def test_market_parses_clob_dict():
    raw = {
        "slug": "will-x-happen",
        "address": "0xabc",
        "conditionId": "0xdef",
        "title": "Will X happen?",
        "tradeType": "CLOB",
        "marketType": "single",
        "tokens": {"yes": 111, "no": 222},
        "prices": [0.42, 0.58],
        "volumeFormatted": "1234.5",
        "categories": ["crypto"],
        "expirationTimestamp": 1234567890,
        "priceOracleMetadata": {"chartSource": "pyth", "symbol": "BTCUSD"},
    }
    m = _market(raw)
    assert m.is_clob is True
    assert m.yes_token == "111" and m.no_token == "222"
    assert m.yes_price == 0.42 and m.no_price == 0.58
    assert m.oracle_symbol == "BTCUSD"
    assert m.volume == 1234.5


def test_market_parses_amm_dict_with_percent_prices_and_missing_fields():
    raw = {
        "slug": "amm-market",
        "tradeType": "amm",
        "prices": [42.8, 57.2],  # AMM: percent, not fraction
    }
    m = _market(raw)
    assert m.is_clob is False
    assert round(m.yes_price, 6) == 0.428 and round(m.no_price, 6) == 0.572
    assert m.yes_token == "" and m.no_token == ""
    assert m.categories == []
    assert m.expiration_ts is None
