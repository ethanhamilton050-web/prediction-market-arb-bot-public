"""The redesigned alert surfaces the math + double-look evidence, not raw noise."""
import arb_scanner
import discord_alerter
import verifier
from orderbook import OrderBook


def _arb(yes_plat, yes_mid, yes_px, no_plat, no_mid, no_px, size=500):
    snaps = [
        {"platform": yes_plat, "market_id": yes_mid, "side": "yes",
         "best_price": yes_px, "best_size": size, "canonical_event": "House control"},
        {"platform": no_plat, "market_id": no_mid, "side": "no",
         "best_price": no_px, "best_size": size, "canonical_event": "House control"},
    ]
    return arb_scanner.find_binary_arb(snaps, total_stake=100)


async def _confirmed_verification():
    arb = _arb("kalshi", "controlh", 0.73, "forecastex", "HORC", 0.21)
    kc_book = OrderBook("controlh", yes=[(0.73, 500)], no=[(0.27, 500)])
    fx_book = OrderBook("HORC", yes=[(0.79, 500)], no=[(0.21, 500)])

    class FakeKalshi:
        async def get_orderbook(self, ticker, **kw):
            return kc_book

    class FakeFx:
        async def get_orderbook(self, symbol, strike=None, *, month=None, flip=False, fresh=False):
            return fx_book

    relook = await verifier.double_look(arb, kalshi_client=FakeKalshi(), forecastex_client=FakeFx())
    return verifier.classify(arb, verifier.evaluate_math(arb), relook)


async def test_agreement_and_relook_lines_are_human_readable():
    v = await _confirmed_verification()
    assert v.confidence == verifier.CONFIRMED

    agree = discord_alerter._agreement_line(v.math)
    assert "implied YES" in agree and "gap" in agree
    assert "agree" in agree  # the legs agree (math ok)

    relook = discord_alerter._relook_line(v.relook)
    assert relook.startswith("✅") and "held" in relook


async def test_verified_fields_carry_edge_agreement_and_relook():
    v = await _confirmed_verification()
    fields = discord_alerter.verified_fields(v)
    names = [f["name"] for f in fields]
    assert "Edge (gross → net)" in names
    assert "Math — do the legs agree?" in names
    assert "Double-look" in names
    # No tax-bucket noise in the redesigned layout (operator: "I don't care").
    assert not any("tax" in n.lower() or "bucket" in n.lower() for n in names)


def test_review_relook_line_flags_unconfirmed():
    unavail = verifier.RelookReport(verifier.UNAVAILABLE, None, None, {}, detail="IB Gateway offline")
    line = discord_alerter._relook_line(unavail)
    assert line.startswith("⚠️") and "Gateway" in line


def test_leg_line_shows_refetched_price_when_it_moved():
    # The double-look's fresher price is shown as the headline cost (with the ingest price
    # noted) so the alert tracks the live venue page, not the stale ingest snapshot.
    leg = arb_scanner.ArbLeg("forecastex", "UNR@4.0@0926", "no", 0.21, 500, contracts=10)
    line = discord_alerter._leg_line(leg, {"forecastex:UNR@4.0@0926:no": 0.18})
    assert "@ 0.180" in line and "(was 0.210)" in line


def test_leg_line_no_overlay_when_price_unchanged():
    leg = arb_scanner.ArbLeg("kalshi", "K", "yes", 0.73, 500, contracts=10)
    line = discord_alerter._leg_line(leg, {"kalshi:K:yes": 0.73})
    assert "@ 0.730" in line and "was" not in line
