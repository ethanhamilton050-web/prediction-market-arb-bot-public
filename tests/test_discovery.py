import config
import discovery


def _cpi_market(threshold, yes_ask, no_ask):
    return {
        "ticker": f"KXCPIYOY-26JUL-T{threshold}",
        "event_ticker": "KXCPIYOY-26JUL",
        "series_ticker": "KXCPIYOY",
        "title": f"Will the rate of CPI inflation be above {threshold}% for the year ending in Jul",
        "yes_sub_title": f"Above {threshold}%",
        "subtitle": str(threshold),
        "strike_type": "greater",
        "floor_strike": threshold,
        "yes_ask_dollars": yes_ask,
        "no_ask_dollars": no_ask,
        "status": "active",
    }


def test_series_of():
    assert discovery.series_of("KXCPIYOY-26JUL-T5.0") == "KXCPIYOY"
    assert discovery.series_of("controlh-2026") == "controlh"


def test_parse_market_extracts_strike_and_prices():
    b = discovery.parse_market(_cpi_market(5.0, 0.29, 0.98))
    assert b.event_ticker == "KXCPIYOY-26JUL"
    assert b.series_ticker == "KXCPIYOY"
    assert b.floor_strike == 5.0
    assert b.strike_type == "greater"
    assert b.yes_ask == 0.29 and b.no_ask == 0.98
    assert b.sub_title == "Above 5.0%"


def test_parse_market_handles_blank_strike():
    m = _cpi_market(4.9, "", "")
    m["floor_strike"] = ""
    b = discovery.parse_market(m)
    assert b.floor_strike is None
    assert b.yes_ask is None and b.no_ask is None


def test_group_by_event_builds_sorted_ladder():
    markets = [_cpi_market(5.0, 0.29, 0.98),
               _cpi_market(4.8, 0.55, 0.47),
               _cpi_market(4.9, 0.40, 0.62)]
    events = discovery.group_by_event(markets)
    assert len(events) == 1
    ev = events[0]
    assert ev.event_ticker == "KXCPIYOY-26JUL"
    assert len(ev.buckets) == 3
    # sorted ascending by floor_strike
    assert [b.floor_strike for b in ev.buckets] == [4.8, 4.9, 5.0]
    assert ev.suggested_forecastex == "CPIY"  # title has 'cpi' + 'inflation'


def test_suggest_forecastex_matches_and_misses():
    assert discovery.suggest_forecastex("Will the Federal Reserve hike rates by 25bps") == "FFDEC"
    assert discovery.suggest_forecastex("US House of Representatives control 2026") == "HORC"
    assert discovery.suggest_forecastex("Will the Lakers win the title?") is None


def test_build_pair_plan_only_greater_buckets_with_match():
    markets = [_cpi_market(5.0, 0.29, 0.98), _cpi_market(4.9, 0.40, 0.62)]
    # add a 'less' bucket and an unmatched-series event that must both be excluded
    less = _cpi_market(4.8, 0.55, 0.47)
    less["strike_type"] = "less"
    nomatch = _cpi_market(4.7, 0.5, 0.5)
    nomatch["title"] = "Will the Lakers win?"
    nomatch["event_ticker"] = "KXNBA-X"
    events = discovery.group_by_event(markets + [less, nomatch])
    plan = discovery.build_pair_plan(events)
    # only the two 'greater' CPI buckets (5.0, 4.9) survive; 'less' and NBA dropped
    strikes = sorted(c.forecastex_strike for c in plan)
    assert strikes == [4.9, 5.0]
    assert all(c.forecastex_symbol == "CPIY" for c in plan)
    assert all(c.strike_type == "greater" for c in plan)
    assert plan[0].kalshi_ticker.startswith("KXCPIYOY-26JUL-T")


def _below_and_between():
    below = _cpi_market(3.0, 0.60, 0.42)
    below["yes_sub_title"] = "Below 3.0%"
    below["strike_type"] = "less"
    below["floor_strike"] = ""        # 'less' buckets carry the threshold as cap_strike
    below["cap_strike"] = 3.0
    between = _cpi_market(2.5, 0.5, 0.5)
    between["strike_type"] = "between"
    between["floor_strike"] = 2.0
    between["cap_strike"] = 3.0
    return discovery.group_by_event([below, between])


def test_build_pair_plan_emits_below_as_flip_and_between_as_range():
    # A 'Below X' bucket pairs as fx_side='flip' (single leg); a 'between' bucket now pairs
    # as a range_replication candidate carrying BOTH bounds (range replication is on).
    plan = discovery.build_pair_plan(_below_and_between())
    assert len(plan) == 2
    flip = next(c for c in plan if c.strike_type == "less")
    assert flip.fx_side == "flip" and flip.forecastex_strike == 3.0
    assert flip.pair_kind == "single_leg"
    rng = next(c for c in plan if c.strike_type == "between")
    assert rng.pair_kind == "range_replication"
    assert rng.lower_strike == 2.0 and rng.upper_strike == 3.0
    assert rng.forecastex_symbol == "CPIY"


def test_build_pair_plan_drops_between_when_range_replication_disabled(monkeypatch):
    # With the toggle off, behaviour reverts: 'between' buckets are skipped entirely.
    monkeypatch.setattr(config, "ENABLE_RANGE_REPLICATION", False)
    plan = discovery.build_pair_plan(_below_and_between())
    assert len(plan) == 1
    assert plan[0].strike_type == "less" and plan[0].fx_side == "flip"


def test_build_pair_plan_stamps_close_time():
    m = _cpi_market(5.0, 0.29, 0.98)
    m["close_time"] = "2026-07-31T16:00:00Z"
    events = discovery.group_by_event([m])
    plan = discovery.build_pair_plan(events)
    assert plan and plan[0].close_time == "2026-07-31T16:00:00Z"
    assert plan[0].fx_side == "same"            # 'greater' bucket stays unflipped


def test_build_pair_plan_same_strike_above_below_no_canonical_collision():
    # Same numeric threshold, opposite bucket directions, BOTH title fields blank (a real
    # Kalshi possibility) must not collide onto the same canonical_event -- otherwise
    # ingest merges an 'Above' candidate's snapshots with a 'Below' candidate's under one
    # key and the scanner can cross-pair legs neither candidate intended.
    above = _cpi_market(4.0, 0.5, 0.5)
    above["yes_sub_title"] = ""
    above["subtitle"] = ""
    below = _cpi_market(4.0, 0.5, 0.5)
    below["ticker"] = "KXCPIYOY-26JUL-T4.0-BELOW"
    below["yes_sub_title"] = ""
    below["subtitle"] = ""
    below["strike_type"] = "less"
    below["floor_strike"] = ""
    below["cap_strike"] = 4.0
    events = discovery.group_by_event([above, below])
    plan = discovery.build_pair_plan(events)
    assert len(plan) == 2
    canon = {c.canonical_event for c in plan}
    assert len(canon) == 2, f"canonical_event collided: {canon}"


def test_forecastex_month_of_parses_kalshi_period():
    assert discovery.forecastex_month_of("KXCPIYOY-26AUG") == "0826"
    assert discovery.forecastex_month_of("KXCPIYOY-26JUL-T3.0") == "0726"
    assert discovery.forecastex_month_of("KXFEDDECISION-26JAN") == "0126"
    # Binary / undated events carry no YYMON segment -> None (no month pin).
    assert discovery.forecastex_month_of("KXHOUSE-26") is None
    assert discovery.forecastex_month_of("KXSENATE") is None


def test_build_pair_plan_stamps_reference_month():
    # The Aug-2026 CPI ladder must carry month '0826' so the FX leg pins that expiry
    # instead of pairing against an unrelated month at the same strike.
    markets = [_cpi_market(5.0, 0.29, 0.98)]
    for m in markets:
        m["ticker"] = m["ticker"].replace("26JUL", "26AUG")
        m["event_ticker"] = "KXCPIYOY-26AUG"
    plan = discovery.build_pair_plan(discovery.group_by_event(markets))
    assert plan and all(c.forecastex_month == "0826" for c in plan)


def test_suggest_prefers_more_specific_match():
    # A title with both 'senate' and 'house'+'control' should still resolve; HORC needs
    # both 'house' and 'control', SENM needs only 'senate'. Most-keywords wins.
    title = "Which party controls the House — Senate also discussed"
    assert discovery.suggest_forecastex(title) == "HORC"


# ---- ForecastEx catalog auto-discovery (pure parts) ----

def test_keywords_from_description_strips_noise():
    # generic tokens (us, index, of) and short tokens drop out; meaningful ones stay, in order
    assert discovery.keywords_from_description("US CPI Yearly Index") == ["cpi"]
    assert discovery.keywords_from_description("US House of Representatives Control") == [
        "house", "representatives", "control"]
    assert discovery.keywords_from_description("") == []
    # caps the number of keywords
    assert len(discovery.keywords_from_description(
        "alpha bravo charlie delta echo foxtrot", max_keywords=3)) == 3


def test_build_forecastex_catalog_curated_wins_and_adds():
    curated = {"CPIY": ["cpi", "inflation"]}
    products = [
        {"symbol": "CPIY", "description": "US CPI Yearly"},      # curated -> keywords untouched
        {"symbol": "GDPQ", "description": "US GDP Quarterly"},   # new -> auto keywords
        {"symbol": "JUNK", "description": "of the"},             # no usable keywords -> skipped
    ]
    cat = discovery.build_forecastex_catalog(products, curated=curated)
    assert cat["CPIY"] == ["cpi", "inflation"]                   # curated authoritative
    assert cat["GDPQ"] == ["gdp", "quarterly"]                   # auto-derived added
    assert "JUNK" not in cat                                     # empty-keyword product dropped


def test_build_forecastex_catalog_falls_back_to_symbol_for_blank_desc():
    cat = discovery.build_forecastex_catalog([{"symbol": "SENM", "description": ""}], curated={})
    assert cat["SENM"] == ["senm"]
