import networkx as nx
import pytest
from shapely.geometry import LineString

from app import create_app
from ridership import LANE_TYPES
from routing import Collision, Router, attach_collisions, load_collisions, parse_hour, time_weight

NODES = {1: (-79.3900, 43.6600), 2: (-79.3890, 43.6600), 3: (-79.3895, 43.6605), 4: (-79.3880, 43.6600)}


def record(identifier="a", hour=8, fatal=False):
    return Collision(identifier, 43.66, -79.39, 2024, hour, fatal)


def at(node, identifier="a", hour=8, fatal=False):
    """A KSI collision at one of the test graph's nodes."""
    lng, lat = NODES[node]
    return Collision(identifier, lat, lng, 2024, hour, fatal)


def graph():
    g = nx.MultiDiGraph(crs="EPSG:4326")
    for n, x, y in [(1, -79.3900, 43.6600), (2, -79.3890, 43.6600),
                     (3, -79.3895, 43.6605), (4, -79.3880, 43.6600)]:
        g.add_node(n, x=x, y=y, collision_ids=[])
    g.add_edge(1, 2, length=100)
    g.add_edge(2, 4, length=100)
    g.add_edge(1, 3, length=130)
    g.add_edge(3, 4, length=130)
    return g


def test_current_schema_groups_people_and_preserves_fatal(tmp_path):
    path = tmp_path / "ksi.csv"
    path.write_text("collision_id,cyclist,acclass,latitude,longitude,accdate\n"
                    "2024:1,false,Non-Fatal Injury,43.66,-79.39,2024-02-01T23:10:00\n"
                    "2024:1,true,Fatal Injury,43.66,-79.39,2024-02-01T23:10:00\n"
                    "2024:2,false,Non-Fatal Injury,43.66,-79.39,2024-02-01T08:00:00\n")
    records, counts = load_collisions(path)
    assert len(records) == 1 and records[0].fatal and records[0].hour == 23
    assert counts["person_rows"] == 3


def test_legacy_schema_and_missing_time(tmp_path):
    path = tmp_path / "ksi.csv"
    path.write_text("ACCNUM,CYCLIST,ACCLASS,LATITUDE,LONGITUDE,DATE,TIME\n"
                    "1,Yes,Fatal,43.66,-79.39,2019-01-01T00:00:00,0030\n"
                    "2,Yes,Non-Fatal Injury,43.66,-79.39,2019-01-01T00:00:00,\n")
    records, _ = load_collisions(path)
    assert records[0].hour == 0 and records[0].fatal
    assert records[1].hour is None


def test_invalid_rows_are_counted_and_missing_identifiers_not_merged(tmp_path):
    path = tmp_path / "ksi.csv"
    path.write_text("ACCNUM,CYCLIST,LATITUDE,LONGITUDE,DATE\n"
                    "1,Yes,nan,-79.39,2019-01-01\n"
                    ",Yes,43.66,-79.39,2019-01-01\n")
    records, stats = load_collisions(path)
    assert records == [] and stats["invalid_cyclist_records"] == 1


@pytest.mark.parametrize("value,result", [("0030", 0), ("2359", 23), ("08:30", 8),
                                          ("2400", None), ("1267", None), ("", None)])
def test_hour_parsing(value, result):
    assert parse_hour(value) == result


def test_midnight_and_missing_time():
    assert time_weight(23, 1) == 2
    assert time_weight(1, 23) == 2
    assert time_weight(22, 1) == 1
    assert time_weight(None, 0) == 1


# --- the route model -------------------------------------------------------------------------
# These tests were rewritten for ridership-risk-v4. The old ones drove `Router._route(alpha)`
# and node `collision_ids`, neither of which exists now: routes come from riding styles
# (`route(..., level, hour)`), and the router finds each collision's place from its
# coordinates. Each test keeps the property the old one protected, or says what replaced it.

def beginner(router, hour=8):
    return router.route([43.66, -79.39], [43.66, -79.388], 1, hour)["safer"]


def fastest(router, hour=8):
    return router.route([43.66, -79.39], [43.66, -79.388], 3, hour)["safer"]


def test_node_radius_and_unique_route_counts():
    # Unchanged property: a collision near two route nodes is counted once, and one far away
    # not at all. The route now also reports collisions of every severity.
    g = graph()
    g.nodes[2]["x"] = -79.3899  # same collision attaches to two nearby nodes
    records = [record(), Collision("far", 43.70, -79.39, 2024, 8, False),
               Collision("minor", 43.66, -79.39, 2024, 8, False, severity="injury", source="tps")]
    assert attach_collisions(g, records) == 2
    assert g.nodes[3]["collision_ids"] == []
    route = fastest(Router(g, records))
    assert route["ksi_total"] == 1 and route["collisions_total"] == 2


def test_fastest_is_pure_distance_and_recorded_collisions_move_only_cautious_riders():
    # Was test_distance_baseline_risk_detour_and_level (alpha 0 / 0.9 / 0.2). Same idea with
    # riding styles: the fastest route ignores collisions and lanes; a Beginner goes round a
    # junction with a collision record when the detour is small; an Intermediate rider, who
    # trades less distance for it, does not.
    g = graph()
    for u, v in [(1, 3), (3, 4)]:
        g[u][v][0]["length"] = 108
    router = Router(g, [at(2, "a", fatal=True)])
    assert fastest(router)["distance_m"] == 200
    assert beginner(router)["distance_m"] == 216 and beginner(router)["ksi_total"] == 0
    assert router.route([43.66, -79.39], [43.66, -79.388], 2, 8)["safer"]["distance_m"] == 200
    for u, v in [(1, 3), (3, 4)]:
        g[u][v][0]["lane_multiplier"] = 0.55
    assert fastest(Router(g, [at(2, "a", fatal=True)]))["distance_m"] == 200


def test_hour_changes_route():
    # Unchanged property: collisions near the trip's hour count double, so the same trip can
    # go a different way at 8 am and 10 pm. Two corridors, one collision each.
    g = graph()
    for u, v in [(1, 3), (3, 4)]:
        g[u][v][0]["length"] = 102
    router = Router(g, [at(2, "a", hour=8), at(3, "b", hour=22)])
    assert beginner(router, 8)["distance_m"] == 204
    assert beginner(router, 22)["distance_m"] == 200


@pytest.mark.parametrize("lane,intermediate_m", [(0.55, 240), (0.80, 200)])
def test_lane_priority_accepts_a_longer_route_with_equal_history(lane, intermediate_m):
    # Lanes are back in route choice (the v3 model had dropped them). A Beginner takes a 20%
    # longer route for either kind of lane. An Intermediate rider does so for a protected
    # lane only: a painted lane is worth 10% to them, less than this detour. The old test
    # had every alpha take the lane, because the v2 discount did not depend on the rider.
    g = graph()
    for u, v in [(1, 3), (3, 4)]:
        g[u][v][0].update(length=120, lane_multiplier=lane)
    router = Router(g, [])
    assert beginner(router)["distance_m"] == 240
    assert router.route([43.66, -79.39], [43.66, -79.388], 2, 8)["safer"]["distance_m"] == intermediate_m
    assert fastest(router)["distance_m"] == 200


def test_protected_lane_preferred_over_painted_lane():
    g = graph()
    for u, v in [(1, 2), (2, 4)]:
        g[u][v][0]["lane_multiplier"] = 0.8
    for u, v in [(1, 3), (3, 4)]:
        g[u][v][0]["lane_multiplier"] = 0.55
    route = beginner(Router(g, []))
    assert route["distance_m"] == 260
    assert route["lane_share"] == {"protected": 1.0, "painted": 0.0}


def test_intersection_risk_does_not_depend_on_the_approach_edge():
    # Was test_node_penalty_not_erased_by_a_short_protected_approach. The property is the
    # same: the cost of entering a risky intersection must not shrink because the edge
    # leading to it is short or has a lane, nor when that approach is split into more
    # edges. The old test checked it through the route taken; the new cost has a lane
    # factor strong enough to change that route, so this checks the cost term itself.
    def risk_entering(g, node):
        router = Router(g, [at(2, "a", fatal=True)])
        junction = router.model.index[g.nodes[node]["junction"]]
        entering = [i for i in range(len(router.edge_v)) if router.edge_enters[i] == junction]
        style = router.styles[1]
        extra = router.edge_costs(style, 8) - router.edge_length * [style.lane_factor.get(LANE_TYPES[c], 1.0)
                                                                    for c in router.edge_lane]
        assert len({round(float(extra[i]), 6) for i in entering}) == 1       # same for every approach
        return float(extra[entering[0]]) / style.risk_m, float(router.model.relative(8)[junction])

    plain = graph()
    short_lane = graph()
    short_lane[1][2][0].update(length=1, lane_multiplier=0.55)
    short_lane[2][4][0].update(length=199, lane_multiplier=0.55)
    charged, relative = risk_entering(short_lane, 2)
    assert charged == pytest.approx(relative) and relative > 1.5       # well above an average crossing
    assert risk_entering(plain, 2)[0] > risk_entering(plain, 3)[0]
    # Splitting the approach adds a junction of its own but leaves this one's charge in place.
    split = graph()
    split.add_node(5, x=-79.3895, y=43.66, collision_ids=[])
    split.remove_edge(1, 2)
    split.add_edge(1, 5, length=50)
    split.add_edge(5, 2, length=50)
    assert risk_entering(split, 2)[0] > 1.5


def test_time_boost_doubles_a_collision_at_its_own_hour():
    # Was test_common_scale_preserves_time_boost_even_with_one_risk_node, which guarded the
    # old "divide by one maximum across all hours" normalisation. That normalisation is
    # gone: risk is now relative to the map mean for the trip hour. What still must hold is
    # that the boost reaches the model, and that the index stays finite and positive.
    router = Router(graph(), [at(2, "a", hour=23)])
    junction = router.model.index[2]
    assert router.model.weighted(1)[junction] == 2 * router.model.weighted(12)[junction]
    for hour in (1, 12):
        relative = router.model.relative(hour)
        assert all(value > 0 for value in relative) and relative[junction] == max(relative)


def test_severity_weights_and_missing_time():
    # Was test_fatal_weight_and_missing_time_survive_normalization (fatal x3, others x1).
    # Now killed-or-seriously-injured x3, other injury x1, property damage only x0.5, and a
    # collision with no recorded time is never boosted.
    records = [at(2, "a", hour=None, fatal=True),
               Collision("b", 43.6605, -79.3895, 2024, None, False, severity="injury", source="tps"),
               Collision("c", 43.66, -79.388, 2024, None, False, severity="pdo", source="tps")]
    router = Router(graph(), records)
    weighted = router.model.weighted()
    index = router.model.index
    assert weighted[index[2]] == 3 * weighted[index[3]] == 6 * weighted[index[4]]
    assert list(router.model.weighted(8)) == list(router.model.weighted(22)) == list(weighted)


def test_parallel_edge_selection_preserves_geometry():
    # Unchanged property: with two edges between the same nodes, each route uses the one
    # that is cheapest for it, and its geometry is drawn in the direction of travel.
    g = graph()
    curve = [(-79.3900, 43.6600), (-79.3898, 43.6601), (-79.3890, 43.6600)]
    g.add_edge(1, 2, length=110, lane_multiplier=0.55, geometry=LineString(curve[::-1]))
    router = Router(g, [])
    direct, chosen = fastest(router), beginner(router)
    assert direct["distance_m"] == 200 and chosen["distance_m"] == 210
    assert chosen["geometry"]["coordinates"][:3] == curve
    assert chosen["duration_s"] == round(210 / (14000 / 3600))


def test_routing_never_modifies_the_graph():
    g = graph()
    before = {n: dict(d) for n, d in g.nodes(data=True)}, [dict(d) for *_, d in g.edges(data=True)]
    router = Router(g, [at(2, "a")], lane_overrides={"bloor": "none"})
    beginner(router)
    after = {n: {k: v for k, v in d.items() if k != "junction"} for n, d in g.nodes(data=True)}
    assert after == before[0] and [dict(d) for *_, d in g.edges(data=True)] == before[1]


@pytest.fixture
def client():
    return create_app(Router(graph(), [])).test_client()


def payload():
    return {"origin": [43.66, -79.39], "destination": [43.66, -79.388], "level": 2, "hour": 8, "city": "toronto"}


def test_api_valid_route_and_same_node(client):
    response = client.post("/api/route", json=payload())
    assert response.status_code == 200
    data = response.json
    assert data["direct"]["geometry"]["coordinates"][0] == [-79.39, 43.66]
    same = payload()
    same["destination"] = same["origin"]
    assert client.post("/api/route", json=same).json["direct"]["distance_m"] == 0
    assert client.get("/api/health").json["graph_nodes"] == 4


@pytest.mark.parametrize("field,value", [("level", True), ("level", 4), ("hour", 24), ("hour", 8.5),
                                         ("origin", [float("nan"), 0]), ("origin", [True, 0]),
                                         ("destination", "wrong"), ("city", "nyc")])
def test_api_rejects_invalid_inputs(client, field, value):
    body = payload()
    body[field] = value
    assert client.post("/api/route", json=body).status_code == 400


def test_outside_coverage_and_no_route(client):
    body = payload()
    body["origin"] = [44, -80]
    assert client.post("/api/route", json=body).status_code == 422
    body = payload()
    body["origin"], body["destination"] = body["destination"], body["origin"]
    assert client.post("/api/route", json=body).status_code == 422


def test_absent_cache_keeps_website_available(tmp_path):
    client = create_app(cache_path=tmp_path / "missing").test_client()
    assert client.get("/").status_code == 200
    assert client.get("/api/health").status_code == 503
    assert client.post("/api/route", json=payload()).status_code == 503
    assert client.post("/api/route", data="bad", content_type="application/json").status_code == 400


def test_carto_key_is_optional_browser_configuration(client, monkeypatch):
    monkeypatch.delenv("CARTO_BASEMAP_KEY", raising=False)
    assert client.get("/api/config").json["carto_key"] == ""
    monkeypatch.setenv("CARTO_BASEMAP_KEY", "test-key")
    assert client.get("/api/config").json["carto_key"] == "test-key"


def test_firebase_configuration_never_exposes_server_credentials(monkeypatch):
    # Firebase config is only served when accounts are enabled (it is absent from the
    # routing-only beta's /api/config); this security check targets that mode.
    client = create_app(Router(graph(), []), accounts=True).test_client()
    monkeypatch.setenv("HERE_API_KEY", "server-only-secret")
    monkeypatch.setenv("FIREBASE_API_KEY", "public-firebase-test-key")
    monkeypatch.delenv("FIREBASE_USE_EMULATORS", raising=False)
    result = client.get("/api/config")
    assert result.json["firebase"]["apiKey"] == "public-firebase-test-key"
    assert result.json["firebase"]["projectId"] == "blyatbike"
    assert "server-only-secret" not in result.text
    monkeypatch.setenv("FIREBASE_USE_EMULATORS", "1")
    local = client.get("/api/config").json["firebase"]
    assert local["projectId"] == "demo-bikebetter"
    assert local["apiKey"] == "demo-api-key"
    assert local["useEmulators"] is True
