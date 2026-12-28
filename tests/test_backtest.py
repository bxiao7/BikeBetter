"""The backtest's arithmetic, and the frozen previous model it compares against."""
import sys
from pathlib import Path

import networkx as nx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from legacy_routing import LegacyRouter, TARGET_SCORES, legacy_safety_score
from routing import Collision, attach_collisions
from scripts import backtest

ORIGIN, DESTINATION = [43.66, -79.39], [43.66, -79.388]


def graph():
    g = nx.MultiDiGraph(crs="EPSG:4326")
    for n, x, y in [(1, -79.3900, 43.6600), (2, -79.3890, 43.6600),
                    (3, -79.3895, 43.6605), (4, -79.3880, 43.6600)]:
        g.add_node(n, x=x, y=y, collision_ids=[])
    for u, v, length in [(1, 2, 100), (2, 4, 100), (1, 3, 130), (3, 4, 130)]:
        g.add_edge(u, v, length=length, lane_multiplier=1.0, bike_volume=500.0)
    return g


def test_the_previous_model_is_kept_as_it_was_for_the_baseline():
    # The v3 rules the website used until scoring-v4: thresholds on KSI collisions per km,
    # lanes ignored, detours uncapped. The backtest's "current" rows depend on these.
    assert TARGET_SCORES == {1: 90, 2: 70, 3: None}
    assert legacy_safety_score(2, 1, 2000)["score"] == 80 and legacy_safety_score(1, 0, 300)["score"] == 90
    g = graph()
    records = [Collision("a", 43.66, -79.389, 2024, 8, True)]
    attach_collisions(g, records)
    router = LegacyRouter(g, records)
    confident = router.route(ORIGIN, DESTINATION, 3, 8)
    beginner = router.route(ORIGIN, DESTINATION, 1, 8)
    assert confident["safer"]["distance_m"] == 200 and confident["direct"]["safety"]["score"] == 70
    assert beginner["safer"]["distance_m"] == 260 and beginner["selection"]["target"] == 90
    lanes = graph()
    lanes[1][3][0]["lane_multiplier"] = lanes[3][4][0]["lane_multiplier"] = 0.55
    assert LegacyRouter(lanes, []).route(ORIGIN, DESTINATION, 2, 8)["safer"]["distance_m"] == 200


def row(fastest, beginner):
    fields = ("km", "lane_km", "bike_km_day", "bike_km_day_cutoff", "held_all", "held_ksi", "rider_all",
              "insample_ksi", "extra_ratio")
    make = lambda values: dict(zip(fields, values))
    return {"fastest": make(fastest), "beginner": make(beginner), "intermediate": make(fastest)}


def test_rates_are_pooled_over_pairs_not_averaged():
    #                 km  lane  bike-km  cutoff  all ksi rider insample extra
    rows = [row((1.0, 0.0, 100.0, 100.0, 4, 1, 0.1, 0, 0.0), (1.0, 1.0, 1000.0, 500.0, 8, 0, 0.1, 0, 0.0)),
            row((3.0, 3.0, 900.0, 900.0, 6, 0, 0.1, 0, 0.0), (3.0, 3.0, 1000.0, 500.0, 2, 0, 0.1, 0, 0.0))]
    table = backtest.Table(rows, {"adjusted_all": 1000.0})
    assert table.value("adjusted_all", "fastest") == pytest.approx(10 / 1000 * 1000)
    assert table.value("adjusted_all", "beginner") == pytest.approx(10 / 2000 * 1000)
    assert table.value("per_km_all", "fastest") == table.value("per_km_all", "beginner") == pytest.approx(2.5)
    assert table.value("lane_share", "beginner") == pytest.approx(1.0)
    # Same collisions per km, twice the riders: half the ridership-adjusted rate.
    versus = table.versus_fastest("adjusted_all", "beginner")
    assert versus["ratio"] == pytest.approx(0.5) and versus["difference"] == pytest.approx(-5.0)
    assert table.versus_fastest("adjusted_all_cutoff_ridership", "beginner")["ratio"] == pytest.approx(1.0)


def test_identical_routes_give_a_ratio_of_exactly_one_in_every_resample():
    rows = [row((1.0, 0.2, 100.0 * k, 100.0, k, 0, 0.1, 0, 0.0), (1.0, 0.2, 100.0 * k, 100.0, k, 0, 0.1, 0, 0.0))
            for k in range(1, 30)]
    versus = backtest.Table(rows, {}).versus_fastest("adjusted_all", "beginner")
    assert versus["ratio_ci95"] == [1.0, 1.0] and versus["difference_ci95"] == [0.0, 0.0]


def test_route_measures_follow_the_path_and_count_each_collision_once():
    g = graph()
    g[1][2][0]["lane_multiplier"] = 0.55
    records = [Collision("near", 43.66, -79.389, 2020, 8, False, severity="injury", source="tps"),
               Collision("far", 43.70, -79.39, 2020, 8, False, severity="injury", source="tps")]
    km, lane_km, exposure = backtest.path_measures(g, [1, 2, 4])
    assert (km, lane_km, exposure) == pytest.approx((0.2, 0.1, 100.0))
    lookup = backtest.node_collision_ids(g, records)
    assert backtest.ids_on_path([1, 2, 4], lookup) == {"near"} and backtest.ids_on_path([1, 3, 4], lookup) == set()
    for node in g:
        g.nodes[node]["junction_volume"] = 250.0
    assert backtest.crash_rider_weights(g, records) == {"near": pytest.approx(1 / 250)}


def test_held_out_window_runs_from_new_year_to_the_last_record():
    from datetime import date
    assert backtest.held_out_years(2018, date(2019, 12, 31)) == pytest.approx(1.0, abs=0.01)
    assert backtest.held_out_years(2018, date(2026, 9, 30)) == pytest.approx(7.75, abs=0.01)
