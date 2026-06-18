import geofence


def test_allowed_states():
    assert geofence.state_allowed("NJ")
    assert geofence.state_allowed("NY")
    assert geofence.state_allowed("PA")
    assert not geofence.state_allowed("TX")
    assert not geofence.state_allowed("CA")


def test_sportsbook_reachability():
    assert geofence.sportsbook_reachable("draftkings", "NJ")
    # bet365 is PA-only
    assert geofence.sportsbook_reachable("bet365", "PA")
    assert not geofence.sportsbook_reachable("bet365", "NJ")
    # hardrockbet not in NY
    assert not geofence.sportsbook_reachable("hardrockbet", "NY")
    # unknown book -> not reachable
    assert not geofence.sportsbook_reachable("unknownbook", "NJ")


def test_pa_state_tax_hostile():
    assert geofence.state_tax_hostile_for_cross_bucket("PA")
    assert not geofence.state_tax_hostile_for_cross_bucket("NJ")
    assert not geofence.state_tax_hostile_for_cross_bucket("NY")
