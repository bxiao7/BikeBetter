"""Junction risk: collisions relative to ridership, shrunk toward similar junctions."""
import networkx as nx
import numpy as np
import pytest

from risk import RiskModel, RiskParams, SEVERITY_WEIGHT, collision_junctions
from routing import Collision

LAT, LNG = 43.66, -79.39


def town(volumes, lane_on=()):
    """A row of separate junctions 200 m apart, joined by local streets, with given volumes."""
    g = nx.MultiDiGraph(crs="EPSG:4326")
    for i, volume in enumerate(volumes):
        g.add_node(i, x=LNG + i * 0.0025, y=LAT, junction=i, junction_volume=volume)
    for i in range(len(volumes) - 1):
        lane = "protected" if i in lane_on else "none"
        g.add_edge(i, i + 1, length=200.0, road_class="local", lane_type=lane)
        g.add_edge(i + 1, i, length=200.0, road_class="local", lane_type=lane)
    return g


def crash(node, year=2024, severity="injury", hour=None, cid=None):
    return Collision(cid or f"{node}-{year}-{severity}-{hour}", LAT, LNG + node * 0.0025, year, hour,
                     severity == "fatal", severity=severity, source="tps")


def test_a_collision_belongs_to_the_nearest_junction_within_thirty_metres():
    g = town([100, 100])
    near, far = crash(0), Collision("far", LAT + 0.001, LNG, 2024, 8, False)     # ~110 m north
    assert collision_junctions(g, [near, far]) == [0, None]


def test_the_same_collisions_are_a_lower_rate_where_more_people_ride():
    g = town([100] * 20 + [1000])
    records = [crash(n, cid=f"{n}-{k}") for n in (0, 20) for k in range(8)]
    model = RiskModel(g, records, params=RiskParams(half_life_years=0))
    relative = model.relative_by_junction()
    assert relative[20] < relative[0] / 2            # ten times the riders, the same eight collisions
    assert relative[0] > 1 > relative[5]             # above and below an average crossing


def test_one_collision_on_a_quiet_street_cannot_dominate():
    # 50 ordinary junctions with a few collisions between them, and one near-empty junction
    # (2 riders a day) with a single injury collision: a raw rate 50 times any other.
    g = town([200] * 50 + [2])
    records = [crash(n, cid=f"{n}-{k}") for n in range(0, 50, 5) for k in range(2)] + [crash(50)]
    model = RiskModel(g, records, params=RiskParams(half_life_years=0, prior_strength=2.0))
    relative = model.relative_by_junction()
    raw_ratio = (1 / 2) / (20 / (200 * 50))
    assert raw_ratio > 200
    assert relative[50] < 1.6                        # at most (1 + weight / a) x its stratum
    # and a quiet junction with no collisions is not read as risk-free either
    quiet = RiskModel(town([200] * 50 + [2]), records[:-1], params=RiskParams(0, 2.0)).relative_by_junction()
    assert 0.5 < quiet[50] < 1.5


def test_plenty_of_riders_and_no_collisions_is_real_evidence():
    g = town([200] * 30 + [20000])
    records = [crash(n, cid=f"{n}-{k}") for n in range(30) for k in range(2)]
    relative = RiskModel(g, records, params=RiskParams(0, 2.0)).relative_by_junction()
    assert relative[30] < 0.2


def test_severity_age_and_lane_date_weights():
    assert SEVERITY_WEIGHT["fatal"] == SEVERITY_WEIGHT["major"] == 3 and SEVERITY_WEIGHT["pdo"] == 0.5
    g = town([100, 100, 100, 100], lane_on=(2,))
    for u, v, data in g.edges(data=True):
        if data["lane_type"] == "protected":
            data["lane_installed"] = 2022
    records = [crash(0, 2026, "major"), crash(1, 2026, "pdo"), crash(0, 2014, "injury", cid="old"),
               crash(3, 2020, "injury", cid="before-lane"), crash(3, 2024, "injury", cid="after-lane")]
    model = RiskModel(g, records, as_of_year=2026, params=RiskParams(6.0, 2.0, 0.5))
    weighted = dict(zip(model.junctions, model.weighted()))
    assert weighted[0] == pytest.approx(3.0 + 0.25)                        # 12 years = two half-lives
    assert weighted[1] == pytest.approx(0.5)
    assert weighted[3] == pytest.approx(0.5 * 0.5 + 0.5 ** (2 / 6))        # the 2020 one predates the lane
    assert model.profiles[3]["lane_type"] == "protected" and model.profiles[3]["lane_changed"] == 2022
    assert model.profiles[0]["lane_type"] == "none"


def test_trip_hour_doubles_collisions_within_two_hours_and_wraps_midnight():
    g = town([100, 100])
    model = RiskModel(g, [crash(0, hour=23), crash(1, hour=None)], params=RiskParams(0))
    index = model.index
    for hour, expected in ((23, 2), (1, 2), (21, 2), (2, 1), (12, 1)):
        assert model.weighted(hour)[index[0]] == expected
        assert model.weighted(hour)[index[1]] == 1                         # no recorded time: never boosted
    assert model.relative(23)[index[0]] > model.relative(12)[index[0]]


def test_strata_group_similar_junctions_and_thin_ones_lean_on_the_map():
    # Three lane junctions carry many riders per collision; plain ones do not.
    g = town([100] * 40 + [2000, 2000, 2000], lane_on=(40, 41))
    records = [crash(n, cid=f"{n}-{k}") for n in range(40) for k in range(2)] + [crash(41), crash(42)]
    model = RiskModel(g, records, params=RiskParams(0))
    strata = model.strata()
    assert strata["local/none"]["junctions"] == 40 and strata["local/protected"]["junctions"] == 3
    assert strata["local/protected"]["relative_rate"] < 0.5 < strata["local/none"]["relative_rate"]
    assert np.isfinite(model.relative()).all() and (model.relative() > 0).all()


def test_a_map_with_no_collisions_has_no_risk_to_compare():
    model = RiskModel(town([100, 100]), [])
    assert list(model.relative()) == [0.0, 0.0] and model.matched == 0


def test_graphs_without_ridership_or_junctions_still_work():
    g = nx.MultiDiGraph(crs="EPSG:4326")
    g.add_node("a", x=LNG, y=LAT)
    g.add_node("b", x=LNG + 0.0025, y=LAT)
    g.add_edge("a", "b", length=200.0)
    model = RiskModel(g, [Collision("c", LAT, LNG, 2024, 8, False)])
    assert model.relative_by_junction()["a"] > model.relative_by_junction()["b"] > 0
