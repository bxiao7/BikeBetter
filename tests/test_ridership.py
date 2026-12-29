"""Ridership estimates: scaling counts, matching them to streets, and filling the gaps."""
import math

import networkx as nx
import pytest

import ridership
from prepare_data import lane_record
from ridership import (Network, apply_exposure, assign_junctions, cross_validate, estimate_segments, fit_levels,
                       lane_type_as_of, match_sites, road_class, temporal_factors, tmc_observations)

LAT, LNG = 43.6600, -79.3900
DLAT, DLNG = 0.0009, 0.00124          # about 100 m north and 100 m east


def grid(two_way=True):
    """A plus-shaped street grid: junction 0 in the middle, arms to N, E, S, W (100 m each),
    and a second block further east on the same street (E -> E2)."""
    g = nx.MultiDiGraph(crs="EPSG:4326")
    points = {0: (0, 0), "N": (0, 1), "E": (1, 0), "S": (0, -1), "W": (-1, 0), "E2": (2, 0), "X": (2, 1)}
    for node, (dx, dy) in points.items():
        g.add_node(node, x=LNG + dx * DLNG, y=LAT + dy * DLAT)
    streets = [(0, "N", "Side Street", "residential"), (0, "S", "Side Street", "residential"),
               (0, "E", "Main Street", "secondary"), (0, "W", "Main Street", "secondary"),
               ("E", "E2", "Main Street", "secondary"), ("E2", "X", "Other Road", "residential")]
    for a, b, name, highway in streets:
        g.add_edge(a, b, length=100.0, name=name, highway=highway, lane_type="none")
        if two_way or name != "Side Street":
            g.add_edge(b, a, length=100.0, name=name, highway=highway, lane_type="none")
    return g


def site(total=1000.0, legs=None, lat=LAT, lng=LNG, name="s"):
    return {"site": name, "lat": lat, "lng": lng, "counts": 1, "latest_year": 2024, "total": total,
            "legs": legs or {"n": 50.0, "e": 400.0, "s": 60.0, "w": 490.0}}


def test_road_class_takes_the_busiest_tag_and_keeps_a_stored_class():
    assert road_class("primary") == "major" and road_class(["service", "tertiary"]) == "collector"
    assert road_class("cycleway") == "path" and road_class("something_new") == "local"
    assert ridership.edge_road_class({"road_class": "minor", "highway": "service"}) == "minor"


def test_lane_type_in_an_earlier_year_uses_install_and_upgrade_dates():
    track = {"lane_type": "protected", "lane_installed": 2016, "lane_upgraded": 2019}
    assert lane_type_as_of(track) == "protected" and lane_type_as_of(track, 2020) == "protected"
    assert lane_type_as_of(track, 2017) == "painted"       # a lane before it became a track
    assert lane_type_as_of(track, 2015) == "none"
    assert lane_type_as_of({"lane_type": "painted", "lane_installed": None}, 2010) == "painted"
    trail = {"lane_type": "protected", "lane_installed": 2001, "lane_upgraded": 2020, "lane_trail": True}
    assert lane_type_as_of(trail, 2010) == "protected"


def test_blank_low_order_bikeway_means_one_facility_not_no_lane():
    both = lane_record({"INFRA_HIGHORDER": "Bi-Directional Cycle Track", "INFRA_LOWORDER": " ",
                        "INSTALLED": 2022, "UPGRADED": None})
    assert both["lane_type"] == "protected" and both["installed"] == 2022 and both["upgraded"] is None
    assert lane_record({"INFRA_HIGHORDER": "Multi-Use Trail", "INFRA_LOWORDER": "<Null>"})["trail"]
    mixed = lane_record({"INFRA_HIGHORDER": "Bike Lane - Contraflow", "INFRA_LOWORDER": "Sharrows",
                         "INSTALLED": 2001, "UPGRADED": 1})
    assert mixed["lane_type"] == "none" and mixed["upgraded"] is None      # the worse side decides


def counter_data():
    """One counter, a full year: flat within a day except double volume 08:00-09:00;
    January half of July; Sundays half of weekdays."""
    from datetime import date, timedelta
    daily, bins = [], []
    day = date(2024, 1, 1)
    while day.year == 2024:
        month = 0.5 if day.month == 1 else 1.0
        weekday = 0.5 if day.weekday() == 6 else 1.0
        daily.append({"location_dir_id": "1", "dt": day.isoformat(), "daily_volume": str(1000 * month * weekday)})
        day += timedelta(days=1)
    for b in range(96):
        volume = 20 if 32 <= b < 36 else 10
        bins.append({"location_dir_id": "1", "datetime_bin": f"2024-06-03T{b // 4:02d}:{b % 4 * 15:02d}:00",
                     "bin_volume": str(volume)})
    return daily, bins


def test_temporal_factors_from_counters():
    factors = temporal_factors(*counter_data())
    total = 96 * 10 + 4 * 10
    assert factors["window_share"]["14"] == pytest.approx((56 * 10 + 40) / total)
    assert factors["window_share"]["8R"] == pytest.approx((32 * 10 + 40) / total)
    assert factors["month"][1] < factors["month"][7] and factors["month"][1] / factors["month"][7] == pytest.approx(0.5, rel=0.05)
    assert factors["weekday"][6] / factors["weekday"][2] == pytest.approx(0.5, rel=0.05)


def tmc_row(day, total, duration="8R", cid="1", **legs):
    row = {"count_date": day, "latitude": str(LAT), "longitude": str(LNG), "centreline_id": cid,
           "count_duration": duration, "total_bike": str(total)}
    row.update({f"{leg}_appr_bike": str(legs.get(leg, 0)) for leg in "nesw"})
    return row


FLAT = {"window_share": {"8R": 0.5, "8S": 0.5, "14": 0.8}, "month": {m: 1.0 for m in range(1, 13)},
        "weekday": {d: 1.0 for d in range(7)}}


def test_observations_respect_the_cutoff_year_and_the_pre_2014_zero_rule():
    rows = [tmc_row("2009-06-01", 50), tmc_row("2012-06-01", 0), tmc_row("2012-06-02", 40),
            tmc_row("2015-06-01", 0), tmc_row("2019-06-01", 80), tmc_row("2015-06-03", "None")]
    observations, skipped = tmc_observations(rows, FLAT, year_max=2016)
    assert [(o["year"], o["raw_total"]) for o in observations] == [(2012, 40), (2015, 0)]
    assert skipped == {"outside_years": 2, "zero_before_2014": 1, "no_bike_total_or_duration": 1}


def test_fit_levels_recovers_a_known_trend_and_the_video_uplift():
    rows = []
    for cid, volume in (("a", 1000), ("b", 200), ("c", 50)):
        rows.append(tmc_row("2020-06-01", round(volume * 0.5 * 0.5 * 0.8), "8R", cid))   # 2020 at half level
        rows.append(tmc_row("2023-06-01", round(volume * 0.5 * 0.8), "8R", cid))
        rows.append(tmc_row("2023-06-02", round(volume * 0.8), "14", cid))
    observations, _ = tmc_observations(rows, FLAT)
    years, methods, used = fit_levels(observations)
    assert used == 9 and years[2023] == 1.0
    assert years[2020] == pytest.approx(0.5, rel=0.03)
    assert methods == {"manual8": pytest.approx(0.8, rel=0.03), "video14": 1.0}
    sites = ridership.site_volumes(observations, years, methods)
    assert {s["site"][0]: round(s["total"], -1) for s in sites} == {"a": 1000, "b": 200, "c": 50}


def test_nodes_of_one_intersection_share_a_junction():
    g = grid()
    g.add_node("0b", x=LNG + 0.1 * DLNG, y=LAT + 0.1 * DLAT)        # 14 m away: same intersection
    g.add_edge(0, "0b", length=14.0)
    junction = assign_junctions(g)
    assert junction["0b"] == junction[0] == 0
    assert len({junction[n] for n in ("N", "E", "S", "W", "E2", "X")}) == 6


def test_count_legs_land_on_the_right_streets():
    network = Network(grid())
    junction_values, segment_values, matched = match_sites(network, [site()])
    assert matched == ["s"] and junction_values[0] == [1000.0]
    volumes = {tuple(sorted(pair, key=str)): values[0][1] for pair, values in segment_values.items()}
    # two-way streets: twice the bicycles that entered from that side
    assert volumes == {(0, "N"): 100.0, (0, "E"): 800.0, (0, "S"): 120.0, (0, "W"): 980.0}


def test_one_way_legs_count_once_towards_the_intersection_and_not_at_all_leaving_it():
    network = Network(grid(two_way=False))       # Side Street runs 0 -> N and 0 -> S only
    _, segment_values, _ = match_sites(network, [site()])
    assert {pair for pair in segment_values} == {(0, "E"), (0, "W")}
    g = grid(two_way=False)
    g.remove_edge(0, "N")
    g.add_edge("N", 0, length=100.0, name="Side Street", highway="residential", lane_type="none")
    _, segment_values, _ = match_sites(Network(g), [site()])
    assert dict(segment_values)[(0, "N")] == [("s", 50.0)]


def test_a_site_far_from_any_node_is_not_matched():
    _, _, matched = match_sites(Network(grid()), [site(lat=LAT + 5 * DLAT)])
    assert matched == []


def test_unmeasured_segments_say_how_they_were_estimated():
    g = grid()
    report = apply_exposure(g, {"sites": [site()], "counters": [], "summary": {}})
    source = {(u, v): d["volume_source"] for u, v, d in g.edges(data=True)}
    volume = {(u, v): d["bike_volume"] for u, v, d in g.edges(data=True)}
    assert source[(0, "E")] == source[("E", 0)] == "measured" and volume[(0, "E")] == volume[("E", 0)] == 800.0
    assert source[("E", "E2")] == "same_street"                 # Main Street continues uncounted
    assert volume[("E", "E2")] == pytest.approx(math.sqrt(800 * 980), rel=0.2)
    assert source[("E2", "X")] == "class"                       # no count on Other Road
    assert g.nodes[0]["junction_volume"] == 1000.0 and g.nodes[0]["junction_volume_source"] == "measured"
    assert g.nodes["X"]["junction_volume_source"] == "estimated"
    assert all(d["bike_volume"] >= ridership.VOLUME_FLOOR and d["road_class"] for _, _, d in g.edges(data=True))
    assert report["segments_by_source"] == {"measured": 4, "same_street": 1, "class": 1}
    assert sum(report["length_share_by_source"].values()) == pytest.approx(1.0, abs=1e-3)


def test_hidden_counts_are_not_used_to_estimate_themselves():
    network = Network(grid())
    measured = {(0, "E"): 800.0, (0, "W"): 980.0, (0, "N"): 100.0, (0, "S"): 120.0}
    estimate = estimate_segments(network, measured, exclude={(0, "E")})
    assert estimate[(0, "E")] == (pytest.approx(980.0), "same_street")
    report = cross_validate(network, measured, {pair: [str(pair)] for pair in measured}, folds=4)
    assert report["all"]["segments"] == 4 and report["all"]["median_factor_off"] >= 1.0


def test_exposure_as_of_an_earlier_year_ignores_lanes_built_later():
    g = grid()
    for u, v, d in g.edges(data=True):
        if d["name"] == "Main Street":
            d.update(lane_type="protected", lane_installed=2020, lane_upgraded=None)
    assert Network(g, 2016).segments[(0, "E")]["lane_type"] == "none"
    assert Network(g, None).segments[(0, "E")]["lane_type"] == "protected"
