"""Riding-style route selection (ridership-risk-v4).

Confident riders get the fastest route. Beginner and Intermediate riders get the route
with the lowest cost, where bike lanes shorten a street and intersections with a worse
collision record lengthen it, never more than a set share longer than the fastest route.

This file replaces the tests of the v3 rules ("the shortest route scoring above 90 / 70",
uncapped detours, lanes ignored). Those rules are gone from the website; the model that
used them is frozen in legacy_routing.py for the backtest. Each test below notes the v3
test it took over from, where there was one.

Two corridors join nodes 1 and 4: a short one through node 2 and a longer one through
node 3. All data is synthetic; nothing here touches the network.
"""
import networkx as nx
import pytest

from app import create_app
from routing import CAP_SEARCH_STEPS, MIN_DETOUR_ALLOWANCE_M, STYLES, Collision, Router

ORIGIN = [43.66, -79.39]
DESTINATION = [43.66, -79.388]
SHORT_CORRIDOR = (43.66, -79.389)     # node 2
LONG_CORRIDOR = (43.6605, -79.3895)   # node 3


def graph(short=100, long=108, lane_on_long=None, name_on_long=None):
    g = nx.MultiDiGraph(crs="EPSG:4326")
    for n, x, y in [(1, -79.3900, 43.6600), (2, -79.3890, 43.6600),
                    (3, -79.3895, 43.6605), (4, -79.3880, 43.6600)]:
        g.add_node(n, x=x, y=y)
    g.add_edge(1, 2, length=short)
    g.add_edge(2, 4, length=short)
    extra = {}
    if lane_on_long:
        extra.update(lane_type=lane_on_long, lane_multiplier=0.55 if lane_on_long == "protected" else 0.8)
    if name_on_long:
        extra["name"] = name_on_long
    g.add_edge(1, 3, length=long, **extra)
    g.add_edge(3, 4, length=long, **extra)
    return g


def collisions(*places, fatal=True):
    return [Collision(f"c{i}", lat, lng, 2024, 8, fatal) for i, (lat, lng) in enumerate(places)]


def recorded_short_corridor(**kwargs):
    """A fatal collision on the short corridor; the long one is 16 m further."""
    return Router(graph(**kwargs), collisions(SHORT_CORRIDOR))


# --- the rules -------------------------------------------------------------------------------

def test_styles_order_the_riders_from_cautious_to_fastest():
    # Took over from test_targets_follow_the_riding_styles (targets 90 / 70 / none).
    beginner, intermediate, confident = STYLES[1], STYLES[2], STYLES[3]
    assert confident is None
    assert beginner.risk_m > intermediate.risk_m > 0
    assert beginner.max_detour > intermediate.max_detour > 0
    for lane in ("protected", "painted"):
        assert beginner.lane_factor[lane] < intermediate.lane_factor[lane] < 1
    assert beginner.lane_factor["protected"] < beginner.lane_factor["painted"]


def test_confident_always_gets_the_fastest_route_whatever_is_recorded_on_it():
    # Unchanged rule; the selection fields are the new ones.
    result = recorded_short_corridor().route(ORIGIN, DESTINATION, 3, 8)
    assert result["safer"]["distance_m"] == result["direct"]["distance_m"] == 200
    assert result["safer"]["geometry"] == result["direct"]["geometry"]
    assert result["direct"]["ksi_total"] == 1
    assert result["selection"] == {"style": None, "same_route": True, "extra_distance_m": 0.0,
                                   "extra_distance_pct": 0.0, "detour_limit_pct": None,
                                   "capped": False, "kept_fastest": False, "searches": 1}


def test_beginner_goes_round_a_recorded_collision_when_the_detour_is_small():
    # Took over from test_beginner_takes_the_shortest_route_that_beats_ninety.
    result = recorded_short_corridor().route(ORIGIN, DESTINATION, 1, 8)
    assert result["safer"]["distance_m"] == 216 and result["safer"]["ksi_total"] == 0
    assert result["safer"]["safety"]["score"] > result["direct"]["safety"]["score"]
    selection = result["selection"]
    assert selection["style"] == "Beginner" and selection["same_route"] is False
    assert selection["extra_distance_m"] == 16 and selection["extra_distance_pct"] == 8.0
    assert selection["detour_limit_pct"] == 25 and selection["capped"] is False


def test_intermediate_trades_less_distance_than_beginner():
    # Took over from test_intermediate_needs_strictly_more_than_seventy. The same collision
    # that moves a Beginner 16 m further does not move an Intermediate rider...
    result = recorded_short_corridor().route(ORIGIN, DESTINATION, 2, 8)
    assert result["safer"]["distance_m"] == 200 and result["selection"]["same_route"] is True
    # ...but a 4 m detour does.
    result = recorded_short_corridor(long=102).route(ORIGIN, DESTINATION, 2, 8)
    assert result["safer"]["distance_m"] == 204 and result["selection"]["style"] == "Intermediate"


@pytest.mark.parametrize("level", [1, 2, 3])
def test_every_style_keeps_the_fastest_route_when_nothing_tells_the_routes_apart(level):
    # Took over from test_every_style_keeps_the_fastest_route_when_it_already_qualifies.
    result = Router(graph(), []).route(ORIGIN, DESTINATION, level, 8)
    assert result["safer"]["geometry"] == result["direct"]["geometry"]
    assert result["selection"]["same_route"] is True and result["selection"]["extra_distance_m"] == 0


def test_collisions_on_both_corridors_leave_the_beginner_on_the_shorter_one():
    # Took over from test_beginner_gets_the_highest_scoring_route_when_nothing_beats_the_target.
    # There is no target to miss any more: equal records cancel and distance decides.
    both = Router(graph(), collisions(SHORT_CORRIDOR, LONG_CORRIDOR))
    assert both.route(ORIGIN, DESTINATION, 1, 8)["safer"]["distance_m"] == 200
    # A heavier record on the short corridor (two fatal collisions against one that only
    # damaged property) still sends a Beginner round.
    records = collisions(SHORT_CORRIDOR, SHORT_CORRIDOR)
    records.append(Collision("minor", *LONG_CORRIDOR, 2024, 8, False, severity="pdo", source="tps"))
    assert Router(graph(), records).route(ORIGIN, DESTINATION, 1, 8)["safer"]["distance_m"] == 216


def test_a_longer_bike_lane_route_wins_for_cautious_riders_again():
    # REVERSES test_a_qualifying_fastest_route_beats_a_longer_bike_lane_route. v3 ignored
    # lanes ("distance comes first"); the scoring-v4 brief restores lanes as a factor in
    # route choice. Confident riders are unaffected.
    router = Router(graph(long=130, lane_on_long="protected"), [])
    assert router.route(ORIGIN, DESTINATION, 1, 8)["safer"]["distance_m"] == 260
    assert router.route(ORIGIN, DESTINATION, 1, 8)["safer"]["lane_share"]["protected"] == 1.0
    assert router.route(ORIGIN, DESTINATION, 3, 8)["safer"]["distance_m"] == 200


def test_an_equally_short_route_with_fewer_collisions_is_not_reported_as_the_fastest_route():
    # Unchanged property. Toronto's grid has many routes of about the same length. Here the
    # corridor with the record is 0.04 m shorter, so it is the fastest route, yet a beginner
    # should get the other one and the page must not claim they are the same route.
    router = Router(graph(short=99.98, long=100.0), collisions(SHORT_CORRIDOR))
    result = router.route(ORIGIN, DESTINATION, 1, 8)
    selection = result["selection"]
    assert selection["extra_distance_m"] == 0.0        # 0.04 m rounds away...
    assert selection["same_route"] is False            # ...but it is a different route
    assert result["safer"]["geometry"] != result["direct"]["geometry"]
    assert result["safer"]["ksi_total"] == 0 and result["direct"]["ksi_total"] == 1


# --- the detour limit (new: v3 detours were not capped) ---------------------------------------

def long_trip(alternative):
    """Fastest 1,000 m; an alternative with a protected lane the whole way."""
    return Router(graph(short=500, long=alternative / 2, lane_on_long="protected"), [])


def test_a_route_within_the_limit_is_taken_and_one_beyond_it_is_not():
    within = long_trip(1200).route(ORIGIN, DESTINATION, 1, 8)        # 20% longer, limit 25%
    assert within["safer"]["distance_m"] == 1200 and within["selection"]["capped"] is False
    assert within["selection"]["extra_distance_pct"] == 20.0
    beyond = long_trip(1400).route(ORIGIN, DESTINATION, 1, 8)        # 40% longer: the lane is not worth it
    assert beyond["safer"]["distance_m"] == 1000
    assert beyond["selection"]["capped"] is True and beyond["selection"]["same_route"] is True
    # An Intermediate rider's limit is 10% (or 150 m), and a protected lane is worth 20% to
    # them: 1,200 m is wanted but over the limit.
    intermediate = long_trip(1200).route(ORIGIN, DESTINATION, 2, 8)
    assert intermediate["safer"]["distance_m"] == 1000 and intermediate["selection"]["capped"] is True


def test_no_styled_route_is_ever_longer_than_its_limit():
    for alternative in range(1000, 1700, 50):
        router = long_trip(alternative)
        for level in (1, 2):
            result = router.route(ORIGIN, DESTINATION, level, 8)
            limit = router.detour_limit(STYLES[level], result["direct"]["distance_m"])
            assert result["safer"]["distance_m"] <= limit + 0.1
            assert result["selection"]["searches"] <= 2 + CAP_SEARCH_STEPS


def test_short_trips_may_go_a_fixed_distance_further():
    # A quarter more of a 200 m trip is 50 m, too little to go round one block, so short
    # trips get MIN_DETOUR_ALLOWANCE_M instead.
    assert MIN_DETOUR_ALLOWANCE_M == 150
    router = Router(graph(short=100, long=160, lane_on_long="protected"), [])        # 120 m, 60% further
    assert router.detour_limit(STYLES[1], 200) == 350
    result = router.route(ORIGIN, DESTINATION, 1, 8)
    assert result["safer"]["distance_m"] == 320 and result["selection"]["capped"] is False


# --- the score guard ---------------------------------------------------------------------------

def test_a_styled_route_that_scores_lower_is_dropped_for_the_fastest():
    # Took over from test_the_score_function_decides_what_qualifies. The score no longer
    # picks the route; it only vetoes one that would send a rider further for a lower score
    # (which live traffic can cause: lane streets are often the congested ones).
    def prefers_short(route):
        return {"score": 90 if route["distance_m"] < 210 else 40}

    result = recorded_short_corridor().route(ORIGIN, DESTINATION, 1, 8, score_fn=prefers_short)
    assert result["safer"]["distance_m"] == 200 and result["safer"]["safety"] == {"score": 90}
    assert result["selection"]["kept_fastest"] is True and result["selection"]["same_route"] is True
    tie = recorded_short_corridor().route(ORIGIN, DESTINATION, 1, 8, score_fn=lambda r: {"score": 70})
    assert tie["safer"]["distance_m"] == 216 and tie["selection"]["kept_fastest"] is False


def test_every_route_carries_a_score_lane_shares_and_its_risk():
    # Took over from test_every_route_carries_a_safety_score_and_the_search_is_bounded.
    result = recorded_short_corridor().route(ORIGIN, DESTINATION, 1, 8)
    for key in ("direct", "safer"):
        assert set(result[key]["safety"]) >= {"score", "inputs", "collision_penalty", "lane_penalty"}
        assert set(result[key]["lane_share"]) == {"protected", "painted"}
        assert set(result[key]["risk"]) == {"relative", "per_km", "ratio"}
    assert result["direct"]["risk"]["ratio"] > result["safer"]["risk"]["ratio"] > 0
    assert 1 <= result["selection"]["searches"] <= 2 + CAP_SEARCH_STEPS


# --- lanes: past years and per-corridor overrides -----------------------------------------------

def test_a_corridor_lane_can_be_switched_off_for_a_with_and_without_comparison():
    g = graph(long=130, lane_on_long="protected", name_on_long="Bloor Street West")
    with_lane = Router(g, [])
    without = Router(g, [], lane_overrides={"bloor": "none"})
    assert with_lane.route(ORIGIN, DESTINATION, 1, 8)["safer"]["distance_m"] == 260
    result = without.route(ORIGIN, DESTINATION, 1, 8)
    assert result["safer"]["distance_m"] == 200 and result["metadata"]["routing_model"]["lane_overrides"] == {"bloor": "none"}
    other_street = Router(g, [], lane_overrides={"yonge": "none"})
    assert other_street.route(ORIGIN, DESTINATION, 1, 8)["safer"]["distance_m"] == 260
    assert g[1][3][0]["lane_type"] == "protected"                 # the graph itself is untouched
    assert with_lane.route(ORIGIN, DESTINATION, 1, 8)["safer"]["distance_m"] == 260


def test_an_override_can_also_add_a_lane():
    g = graph(long=130, name_on_long="Yonge Street")
    assert Router(g, []).route(ORIGIN, DESTINATION, 1, 8)["safer"]["distance_m"] == 200
    added = Router(g, [], lane_overrides={"yonge": "protected"})
    assert added.route(ORIGIN, DESTINATION, 1, 8)["safer"]["lane_share"]["protected"] == 1.0


def test_a_lane_built_after_the_model_year_is_not_used():
    g = graph(long=130, lane_on_long="protected")
    for u, v in [(1, 3), (3, 4)]:
        g[u][v][0]["lane_installed"] = 2020
    assert Router(g, [], lane_year=2016).route(ORIGIN, DESTINATION, 1, 8)["safer"]["distance_m"] == 200
    assert Router(g, [], lane_year=2021).route(ORIGIN, DESTINATION, 1, 8)["safer"]["distance_m"] == 260


def test_collisions_from_before_a_lane_was_built_count_for_less():
    def weight(installed):
        g = graph(lane_on_long="protected")
        for u, v in [(1, 3), (3, 4)]:
            g[u][v][0]["lane_installed"] = installed
        router = Router(g, [Collision("old", *LONG_CORRIDOR, 2018, 8, False)], as_of_year=2018)
        return router.model.weighted()[router.model.index[3]]

    assert weight(2020) == pytest.approx(0.5 * weight(2015))      # the street has changed since
    assert weight(None) == weight(2015)                           # no date known: no discount


def test_older_collisions_fade():
    def weight(year):
        router = Router(graph(), [Collision("c", *SHORT_CORRIDOR, year, 8, False)], as_of_year=2026)
        return router.model.weighted()[router.model.index[2]]

    assert weight(2020) == pytest.approx(0.5 * weight(2026))      # one six-year half-life
    assert weight(2008) == pytest.approx(0.125 * weight(2026))


# --- API -------------------------------------------------------------------------------------

def body(level, **extra):
    return {"origin": ORIGIN, "destination": DESTINATION, "level": level, "hour": 8, "city": "toronto", **extra}


def test_api_reports_how_the_route_was_chosen():
    client = create_app(recorded_short_corridor()).test_client()
    confident = client.post("/api/route", json=body(3)).json
    beginner = client.post("/api/route", json=body(1)).json
    assert confident["selection"]["style"] is None and confident["safer"]["distance_m"] == 200
    assert beginner["selection"] == {"style": "Beginner", "same_route": False, "extra_distance_m": 16.0,
                                     "extra_distance_pct": 8.0, "detour_limit_pct": 25, "capped": False,
                                     "kept_fastest": False, "searches": beginner["selection"]["searches"]}
    assert beginner["safer"]["distance_m"] == 216
    assert beginner["metadata"]["routing_model"]["version"] == "ridership-risk-v4"
    assert client.post("/api/route", json=body(4)).status_code == 400
