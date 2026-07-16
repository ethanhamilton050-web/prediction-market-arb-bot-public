"""Tests for the ForecastEx client's PURE logic (no live Gateway / no ib_async).

The live socket paths (connect, resolve_yes_no, get_orderbook against a real IBKR
Gateway) are intentionally NOT covered here — they're blocked on operator-side
verification V1/V2 (see forecastex_api.py docstring). What IS locked down:

  - price normalization (dollars vs cents vs IBKR's NaN/-1 "no quote" sentinels)
  - orderbook assembly from duck-typed quote objects
  - Yes/No leg selection from contractDetails by `right`
  - that a forecastex leg flows through the scanner as single_bucket and that a
    real Kalshi<->ForecastEx divergence is detected as an arb
"""
import asyncio
from types import SimpleNamespace

import arb_scanner
import forecastex_api as fx

# ---- price normalization ----

def test_to_prob_dollars_passthrough_dollars():
    assert fx._to_prob_dollars(0.47) == 0.47


def test_to_prob_dollars_converts_cents():
    assert fx._to_prob_dollars(47) == 0.47


def test_to_prob_dollars_rejects_no_quote_sentinels():
    assert fx._to_prob_dollars(None) is None
    assert fx._to_prob_dollars(-1) is None          # IBKR "no data"
    assert fx._to_prob_dollars(float("nan")) is None
    assert fx._to_prob_dollars(0) is None           # degenerate / not a real ask
    assert fx._to_prob_dollars(150) is None         # 150c = $1.50 > $1, impossible


# ---- orderbook assembly ----

def _quote(ask, ask_size):
    return SimpleNamespace(ask=ask, askSize=ask_size)


def test_orderbook_from_quotes_both_sides():
    ob = fx._orderbook_from_quotes("CPIY", _quote(0.47, 800), _quote(0.50, 600))
    assert ob.best_yes_ask() == (0.47, 800.0)
    assert ob.best_no_ask() == (0.50, 600.0)


def test_orderbook_from_quotes_cents_and_missing_side():
    # Yes quoted in cents; No side has no live ask -> empty, scanner skips it.
    ob = fx._orderbook_from_quotes("CPIY", _quote(47, 800), _quote(float("nan"), 0))
    assert ob.best_yes_ask() == (0.47, 800.0)
    assert ob.best_no_ask() is None


def test_orderbook_empty_when_no_quotes():
    ob = fx._orderbook_from_quotes("CPIY", None, None)
    assert ob.best_yes_ask() is None and ob.best_no_ask() is None


# ---- Yes/No leg selection ----

def _detail(right, strike=None, local_symbol=""):
    return SimpleNamespace(contract=SimpleNamespace(
        right=right, strike=strike, localSymbol=local_symbol,
        conId=hash((right, strike, local_symbol)) & 0xffff))


def test_pick_yes_no_by_right():
    yes, no = fx._pick_yes_no([_detail("P"), _detail("C")])
    assert yes.right == "C" and no.right == "P"


def test_pick_yes_no_handles_word_rights_and_missing():
    yes, no = fx._pick_yes_no([_detail("YES")])
    assert yes.right == "YES" and no is None


# ---- strike-aware leg selection (laddered CPI/Fed events) ----

def test_pick_yes_no_for_strike_selects_matching_strike():
    ladder = [_detail("C", 4.8), _detail("P", 4.8),
              _detail("C", 4.9), _detail("P", 4.9),
              _detail("C", 5.0), _detail("P", 5.0)]
    yes, no = fx._pick_yes_no_for_strike(ladder, 4.9)
    assert yes.strike == 4.9 and yes.right == "C"
    assert no.strike == 4.9 and no.right == "P"


def test_pick_yes_no_for_strike_returns_none_when_absent():
    # No leg at the requested strike -> (None, None) so the caller emits no leg
    # (no arb) rather than pairing the wrong threshold.
    ladder = [_detail("C", 4.8), _detail("P", 4.8)]
    assert fx._pick_yes_no_for_strike(ladder, 4.9) == (None, None)


# ---- month-aware leg selection (laddered MONTHLY events: the CPIY cross-month phantom) ----

def _ladder_two_months():
    # Same strike (3.0) listed for both Aug-2026 and Dec-2026 -> a strike-only match
    # could grab the wrong month. This is the real CPIY shape.
    return [
        _detail("C", 3.0, "CPIY_0826_3.0_YES"), _detail("P", 3.0, "CPIY_0826_3.0_NO"),
        _detail("C", 3.0, "CPIY_1226_3.0_YES"), _detail("P", 3.0, "CPIY_1226_3.0_NO"),
    ]


def test_pick_yes_no_for_strike_pins_requested_month():
    yes, no = fx._pick_yes_no_for_strike(_ladder_two_months(), 3.0, month="0826")
    assert yes.localSymbol == "CPIY_0826_3.0_YES"
    assert no.localSymbol == "CPIY_0826_3.0_NO"


def test_pick_yes_no_for_strike_other_month():
    yes, no = fx._pick_yes_no_for_strike(_ladder_two_months(), 3.0, month="1226")
    assert yes.localSymbol == "CPIY_1226_3.0_YES"
    assert no.localSymbol == "CPIY_1226_3.0_NO"


def test_pick_yes_no_for_strike_missing_month_emits_no_leg():
    # The requested month isn't listed at this strike -> (None, None), NOT a wrong-month
    # leg. This is what kills the phantom instead of pairing an unrelated expiry.
    assert fx._pick_yes_no_for_strike(_ladder_two_months(), 3.0, month="0926") == (None, None)


def test_pick_yes_no_for_strike_no_month_is_legacy_first_cp():
    # month=None keeps the prior behaviour (first C/P at strike) for binary/undated events.
    yes, no = fx._pick_yes_no_for_strike(_ladder_two_months(), 3.0)
    assert yes.localSymbol == "CPIY_0826_3.0_YES"  # first-seen
    assert no.localSymbol == "CPIY_0826_3.0_NO"


# ---- market_id encode/decode (symbol + strike + month round-trips) ----

def test_fx_market_id_roundtrip():
    assert fx.fx_market_id("CPIY", 3.0, "0826") == "CPIY@3.0@0826"
    assert fx.fx_market_id("CPIY", 3.0) == "CPIY@3.0"
    assert fx.fx_market_id("HORC") == "HORC"
    assert fx.parse_fx_market_id("CPIY@3.0@0826") == ("CPIY", 3.0, "0826", False)
    assert fx.parse_fx_market_id("CPIY@3.0") == ("CPIY", 3.0, None, False)   # legacy 2-part id
    assert fx.parse_fx_market_id("HORC") == ("HORC", None, None, False)


def test_fx_market_id_flip_roundtrip():
    # A 'Below X' pair flips Yes/No; the flip rides in a 4th '@F' segment so it never
    # collides with the same-strike 'Above X' leg on (platform, market_id, side).
    assert fx.fx_market_id("CPIY", 3.0, "0826", flip=True) == "CPIY@3.0@0826@F"
    assert fx.fx_market_id("CPIY", 3.0, flip=True) == "CPIY@3.0@@F"  # no month, still flips
    assert fx.parse_fx_market_id("CPIY@3.0@0826@F") == ("CPIY", 3.0, "0826", True)
    assert fx.parse_fx_market_id("CPIY@3.0@@F") == ("CPIY", 3.0, None, True)
    assert fx.fx_market_id("CPIY", 3.0, "0826", flip=True) != fx.fx_market_id("CPIY", 3.0, "0826")


# ---- integration with the scanner (forecastex counts as single_bucket) ----

def test_forecastex_leg_is_single_bucket():
    assert "forecastex" in arb_scanner.SINGLE_BUCKET_PLATFORMS
    assert arb_scanner.classify_tax_bucket(("kalshi", "forecastex")) == "single_bucket"


def test_kalshi_forecastex_divergence_detected():
    # Kalshi YES at 0.47 + ForecastEx NO at 0.50 -> cost 0.97 -> ~3% gross arb.
    snaps = [
        {"platform": "kalshi", "market_id": "KXCPIYOY-NEXT", "side": "yes",
         "best_price": 0.47, "best_size": 800, "canonical_event": "CPI YoY"},
        {"platform": "forecastex", "market_id": "CPIY", "side": "no",
         "best_price": 0.50, "best_size": 600, "canonical_event": "CPI YoY"},
    ]
    arb = arb_scanner.find_binary_arb(snaps)
    assert arb is not None
    assert arb.tax_bucket == "single_bucket"
    assert round(arb.gross_edge, 4) == 0.03
    assert {leg.platform for leg in arb.legs} == {"kalshi", "forecastex"}


# ---- catalog enumeration (pure parts; live socket paths not covered) ----

def _match(symbol, primary="FORECASTX", sec_type="IND"):
    contract = SimpleNamespace(symbol=symbol, primaryExchange=primary, secType=sec_type, conId=1)
    return SimpleNamespace(contract=contract, derivativeSecTypes=[])


def test_match_to_product_keeps_only_forecastx():
    assert fx._match_to_product(_match("CPIY"))["symbol"] == "CPIY"
    assert fx._match_to_product(_match("AAPL", primary="NASDAQ")) is None
    assert fx._match_to_product(SimpleNamespace(contract=None)) is None
    assert fx._match_to_product(_match("")) is None


# ---- batched quotes + TTL cache (the speed path; fake _ib, no live Gateway) ----

class _FakeIB:
    """Minimal ib_async stand-in: serves a cached ladder + counts reqTickers batches."""
    def __init__(self, tickers_by_conid):
        self._tickers = tickers_by_conid
        self.reqtickers_calls = 0

    def isConnected(self):
        return True

    async def reqTickersAsync(self, *contracts):
        self.reqtickers_calls += 1
        return [self._tickers[c.conId] for c in contracts if c.conId in self._tickers]


def _ticker(conid, ask, ask_size):
    return SimpleNamespace(contract=SimpleNamespace(conId=conid), ask=ask, askSize=ask_size)


def _client_with_cpiy_ladder():
    """A ForecastExClient whose CPIY ladder (strikes 3.0 + 4.0) is pre-resolved.

    Pre-seeding _contract_cache makes resolve_yes_no return early — before its lazy
    `from ib_async import Contract` — so the test never needs ib_async installed.
    """
    c3 = SimpleNamespace(conId=1003, right="C", strike=3.0)
    p3 = SimpleNamespace(conId=2003, right="P", strike=3.0)
    c4 = SimpleNamespace(conId=1004, right="C", strike=4.0)
    p4 = SimpleNamespace(conId=2004, right="P", strike=4.0)
    by_conid = {
        1003: _ticker(1003, 0.55, 800), 2003: _ticker(2003, 0.46, 800),
        1004: _ticker(1004, 0.30, 800), 2004: _ticker(2004, 0.71, 800),
    }
    client = fx.ForecastExClient()
    client._ib = _FakeIB(by_conid)
    client._contract_cache[("CPIY", 3.0, None)] = (c3, p3)
    client._contract_cache[("CPIY", 4.0, None)] = (c4, p4)
    return client


async def test_get_orderbooks_batches_into_one_req_tickers(monkeypatch):
    monkeypatch.setattr(fx.config, "FORECASTEX_QUOTE_TTL_SEC", 5.0)
    client = _client_with_cpiy_ladder()
    books = await client.get_orderbooks([
        ("CPIY", 3.0, None, False),
        ("CPIY", 4.0, None, False),
    ])
    # ONE reqTickers call for BOTH strikes (4 contracts), not one call per pair.
    assert client._ib.reqtickers_calls == 1
    assert books[("CPIY", 3.0, None, False)].best_yes_ask() == (0.55, 800.0)
    assert books[("CPIY", 3.0, None, False)].best_no_ask() == (0.46, 800.0)
    assert books[("CPIY", 4.0, None, False)].best_yes_ask() == (0.30, 800.0)


async def test_quote_cache_serves_repeat_within_ttl(monkeypatch):
    monkeypatch.setattr(fx.config, "FORECASTEX_QUOTE_TTL_SEC", 5.0)
    client = _client_with_cpiy_ladder()
    first = await client.get_orderbook("CPIY", strike=3.0)
    assert client._ib.reqtickers_calls == 1
    # Second read within the TTL is served from cache — no new reqTickers round-trip.
    second = await client.get_orderbook("CPIY", strike=3.0)
    assert client._ib.reqtickers_calls == 1
    assert second.best_yes_ask() == first.best_yes_ask() == (0.55, 800.0)


async def test_quote_cache_disabled_when_ttl_zero(monkeypatch):
    monkeypatch.setattr(fx.config, "FORECASTEX_QUOTE_TTL_SEC", 0.0)
    client = _client_with_cpiy_ladder()
    await client.get_orderbook("CPIY", strike=3.0)
    await client.get_orderbook("CPIY", strike=3.0)
    assert client._ib.reqtickers_calls == 2  # no caching -> fetched each time


# ---- a connected-but-unresponsive Gateway must time out, not hang forever ----

class _HangingIB:
    """Stays isConnected() True but never answers reqTickers/reqContractDetails."""
    def isConnected(self):
        return True

    async def reqTickersAsync(self, *contracts):
        await asyncio.sleep(10)  # would hang forever without a wait_for around it
        raise AssertionError("should have timed out before this returned")

    async def reqContractDetailsAsync(self, contract):
        await asyncio.sleep(10)
        raise AssertionError("should have timed out before this returned")


async def test_get_orderbook_times_out_instead_of_hanging():
    # Gateway socket connected but a request never answers -> get_orderbook must return
    # an empty ladder within self.timeout, not hang the scan loop forever.
    client = fx.ForecastExClient(timeout=0.05)
    client._ib = _HangingIB()
    call = SimpleNamespace(conId=1, right="C", strike=3.0)
    put = SimpleNamespace(conId=2, right="P", strike=3.0)
    client._contract_cache[("CPIY", 3.0, None)] = (call, put)
    ob = await client.get_orderbook("CPIY", strike=3.0)
    assert ob.best_yes_ask() is None and ob.best_no_ask() is None


async def test_resolve_yes_no_times_out_instead_of_hanging():
    # Same failure mode one level down: reqContractDetails itself never answers.
    client = fx.ForecastExClient(timeout=0.05)
    client._ib = _HangingIB()
    yes, no = await client.resolve_yes_no("CPIY", 3.0)
    assert yes is None and no is None
    assert ("CPIY", 3.0, None) not in client._contract_cache  # not cached; can retry later


# ---- place_order decodes the encoded market_id + honours flip (the execution-path bug) ----

class _FakeTrade:
    """A done ib_async Trade stand-in reporting a full fill."""
    def __init__(self, count):
        self.orderStatus = SimpleNamespace(
            status="Filled", filled=float(count), remaining=0.0, avgFillPrice=0.5)

    def isDone(self):
        return True


class _FakePlacingIB:
    """ib_async stand-in that records which contract place_order selected."""
    def __init__(self):
        self.isConnected = lambda: True
        self.placed_contract = None

    def placeOrder(self, contract, order):
        self.placed_contract = contract
        return _FakeTrade(order.totalQuantity)

    def cancelOrder(self, order):  # pragma: no cover - not hit on a full fill
        pass


async def _place(client, market_id, side):
    return await client.place_order(symbol=market_id, side=side, count=10,
                                    limit_price=0.5, time_in_force="FOK")


async def test_place_order_decodes_encoded_market_id(monkeypatch):
    # The executor passes the ENCODED market_id ('CPIY@3.0@0826') as `symbol`; place_order
    # must decode it (symbol='CPIY', strike=3.0, month='0826') before resolving contracts —
    # passing the whole encoded string to resolve_yes_no resolves nothing and errors out.
    client = fx.ForecastExClient(readonly=False)
    client._ib = _FakePlacingIB()
    call = SimpleNamespace(conId=1, right="C", strike=3.0)
    put = SimpleNamespace(conId=2, right="P", strike=3.0)
    seen = {}

    async def fake_resolve(symbol, strike=None, *, month=None):
        seen.update(symbol=symbol, strike=strike, month=month)
        return call, put

    monkeypatch.setattr(client, "resolve_yes_no", fake_resolve)
    out = await _place(client, "CPIY@3.0@0826", "yes")
    assert seen == {"symbol": "CPIY", "strike": 3.0, "month": "0826"}
    assert out["status"] == "filled"
    assert client._ib.placed_contract is call  # non-flipped 'yes' -> the call


async def test_place_order_honours_flip_orientation(monkeypatch):
    # A 'Below X' (flip) pair records its leg side in FLIPPED terms: flipped 'yes' is the
    # put (no_c), flipped 'no' is the call (yes_c). place_order must mirror the swap that
    # get_orderbook(flip=True) applies, or it places the OPPOSITE proposition (unhedged).
    client = fx.ForecastExClient(readonly=False)
    client._ib = _FakePlacingIB()
    call = SimpleNamespace(conId=1, right="C", strike=3.0)
    put = SimpleNamespace(conId=2, right="P", strike=3.0)

    async def fake_resolve(symbol, strike=None, *, month=None):
        return call, put

    monkeypatch.setattr(client, "resolve_yes_no", fake_resolve)

    out_yes = await _place(client, "CPIY@3.0@0826@F", "yes")
    assert out_yes["status"] == "filled"
    assert client._ib.placed_contract is put   # flipped 'yes' -> the put

    await _place(client, "CPIY@3.0@0826@F", "no")
    assert client._ib.placed_contract is call  # flipped 'no' -> the call


class _FakePartialTrade:
    """FOK-emulated partial: fills `filled` of `count`, then cancels the rest."""
    def __init__(self, count, filled):
        self.orderStatus = SimpleNamespace(status="Cancelled", filled=float(filled),
                                           remaining=float(count - filled), avgFillPrice=0.5)

    def isDone(self):
        return True


class _FakePartialIB(_FakePlacingIB):
    def __init__(self, filled):
        super().__init__()
        self._filled = filled

    def placeOrder(self, contract, order):
        self.placed_contract = contract
        return _FakePartialTrade(order.totalQuantity, self._filled)


async def test_place_order_partial_fill_reported_as_held(monkeypatch):
    # FOK emulation can leave a PARTIAL fill (3 of 10) the timeout cancel can't claw back.
    # ForecastEx is buy-only, so those 3 contracts are genuinely held — the executor must
    # see filled=True (not 'rejected'), or it abandons a silent naked leg.
    client = fx.ForecastExClient(readonly=False)
    client._ib = _FakePartialIB(filled=3)
    call = SimpleNamespace(conId=1, right="C", strike=3.0)
    put = SimpleNamespace(conId=2, right="P", strike=3.0)

    async def fake_resolve(symbol, strike=None, *, month=None):
        return call, put

    monkeypatch.setattr(client, "resolve_yes_no", fake_resolve)
    out = await _place(client, "CPIY@3.0@0826", "yes")
    assert out["filled"] is True
    assert out["status"] == "partial"
    assert out["fill_size"] == 3


def test_dedupe_products_collapses_and_backfills_description():
    out = fx._dedupe_products([
        {"symbol": "CPIY"},
        {"symbol": "CPIY", "description": "US CPI Yearly"},   # backfills the first
        {"symbol": "HORC", "description": "House Control"},
        None,
        {"symbol": ""},
    ])
    by = {p["symbol"]: p for p in out}
    assert set(by) == {"CPIY", "HORC"}
    assert by["CPIY"]["description"] == "US CPI Yearly"
    # deterministic order (sorted by symbol)
    assert [p["symbol"] for p in out] == ["CPIY", "HORC"]
