"""Sourced corrections to the City's bike-lane file (lane_corrections.json)."""
import json
from pathlib import Path

import networkx as nx

from prepare_data import apply_lane_corrections, load_lane_corrections
from ridership import lane_type_as_of
from routing import Router

ROOT = Path(__file__).resolve().parents[1]

BLOOR = {"id": "test", "street": "Bloor Street West", "west": -79.5247, "east": -79.5113,
         "lane_type": "none", "since_year": 2026}


def street():
    """Bloor from west of Clissold to east of Royal York (nodes 0..4), and a cross street."""
    g = nx.MultiDiGraph(crs="EPSG:4326")
    for node, lng in enumerate([-79.5300, -79.5246, -79.5180, -79.5114, -79.5050]):
        g.add_node(node, x=lng, y=43.6460)
    g.add_node("side", x=-79.5180, y=43.6470)
    lane = dict(lane_type="protected", lane_multiplier=0.55, lane_installed=2023)
    for u, v in [(0, 1), (1, 2), (2, 3), (3, 4)]:
        g.add_edge(u, v, length=500.0, name="Bloor Street West", **lane)
        g.add_edge(v, u, length=500.0, name=["Bloor Street West", "Highway 5"], **lane)
    g.add_edge(2, "side", length=110.0, name="Aberfoyle Crescent", **lane)
    return g


def test_a_correction_changes_only_the_named_stretch_and_remembers_the_old_lane():
    g = street()
    report = apply_lane_corrections(g, [BLOOR])
    lanes = {(u, v): data["lane_type"] for u, v, data in g.edges(data=True)}
    assert lanes[(1, 2)] == lanes[(2, 1)] == lanes[(2, 3)] == lanes[(3, 2)] == "none"
    assert lanes[(0, 1)] == lanes[(3, 4)] == lanes[(2, "side")] == "protected"      # outside, or another street
    edge = g[1][2][0]
    assert edge["lane_multiplier"] == 1.0 and edge["lane_was"] == "protected" and edge["lane_removed"] == 2026
    assert report == [{"id": "test", "street": "Bloor Street West", "lane_type": "none", "effective": None,
                       "edges_in_stretch": 4, "metres_in_stretch": 2000, "edges_corrected": 4,
                       "redundant": False, "matched_nothing": False}]


def test_a_removed_lane_still_exists_in_models_of_earlier_years():
    g = street()
    apply_lane_corrections(g, [BLOOR])
    edge = g[1][2][0]
    assert lane_type_as_of(edge) == "none" and lane_type_as_of(edge, 2026) == "none"
    assert lane_type_as_of(edge, 2025) == "protected"          # there from 2023 until its removal
    assert lane_type_as_of(edge, 2022) == "none"               # not yet built
    today = Router(g, []).route([43.6460, -79.5246], [43.6460, -79.5114], 1, 8)
    assert today["safer"]["lane_share"] == {"protected": 0.0, "painted": 0.0}
    before = Router(g, [], lane_year=2025).route([43.6460, -79.5246], [43.6460, -79.5114], 1, 8)
    assert before["safer"]["lane_share"]["protected"] == 1.0


def test_a_correction_the_city_file_already_agrees_with_is_reported_as_redundant():
    g = street()
    for _, _, data in g.edges(data=True):
        data.update(lane_type="none", lane_multiplier=1.0)
    report = apply_lane_corrections(g, [BLOOR])[0]
    assert report["redundant"] is True and report["edges_corrected"] == 0
    assert "lane_removed" not in g[1][2][0]
    nowhere = apply_lane_corrections(street(), [{**BLOOR, "street": "Bloor St W"}])[0]
    assert nowhere["matched_nothing"] is True and nowhere["redundant"] is False


def test_every_committed_correction_cites_a_source_and_matches_the_committed_map():
    corrections = load_lane_corrections()
    for entry in corrections:
        assert {"id", "street", "lane_type", "since_year", "effective", "reason", "sources", "checked"} <= set(entry)
        assert entry["lane_type"] in ("none", "painted", "protected")
        assert entry["sources"] and all(url.startswith("https://") for url in entry["sources"])
        assert ("west" in entry and "east" in entry) or ("south" in entry and "north" in entry)
    built = json.loads((ROOT / "static/collisions.json").read_text())["metadata"]["lane_corrections"]
    assert [row["id"] for row in built] == [entry["id"] for entry in corrections]
    assert all(not row["matched_nothing"] for row in built)
