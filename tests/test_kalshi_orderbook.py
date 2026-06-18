"""Kalshi orderbook parsing: arrays are BIDS; asks = 1 - opposite-side bid.

Regression for the phantom-edge bug where YES bids were read as YES asks (and the
prod `orderbook_fp` shape wasn't parsed at all -> empty book / no alerts)."""
from kalshi_api import _parse_orderbook


def test_prod_orderbook_fp_shape_synthesizes_correct_asks():
    # Real prod payload for KXCPIYOY-26JUL-T3.0 (market obj: yes_ask 0.99, no_ask 0.40).
    ob = {"orderbook_fp": {
        "no_dollars": [["0.0100", "70.00"]],
        "yes_dollars": [["0.0100", "10.00"], ["0.6000", "5.00"]],
    }}
    book = _parse_orderbook("KXCPIYOY-26JUL-T3.0", ob)
    # YES ask = 1 - best NO bid (0.01) = 0.99, size carried from that bid.
    assert book.best_yes_ask() == (0.99, 70.0)
    # NO ask = 1 - best YES bid (0.60) = 0.40.
    assert book.best_no_ask() == (0.40, 5.0)


def test_legacy_cents_shape_still_parses_as_bids():
    ob = {"yes": [[60, 5]], "no": [[1, 70]]}  # integer cents
    book = _parse_orderbook("X", ob)
    assert book.best_yes_ask() == (0.99, 70.0)
    assert book.best_no_ask() == (0.40, 5.0)


def test_ws_dollars_fp_shape():
    ob = {"yes_dollars_fp": [[0.60, 5]], "no_dollars_fp": [[0.01, 70]]}
    book = _parse_orderbook("X", ob)
    assert book.best_yes_ask() == (0.99, 70.0)
    assert book.best_no_ask() == (0.40, 5.0)


def test_empty_book_yields_no_legs():
    book = _parse_orderbook("X", {"orderbook_fp": {"yes_dollars": [], "no_dollars": []}})
    assert book.best_yes_ask() is None
    assert book.best_no_ask() is None
