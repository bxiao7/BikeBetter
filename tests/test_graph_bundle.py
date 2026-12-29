from dataclasses import asdict
import gzip
import json
from pathlib import Path

import networkx as nx
import pytest
from shapely.geometry import LineString

from app import create_app
from graph_bundle import export_bundle, load_bundle
from routing import Collision, Router


def test_export_preserves_routes_parallel_edges_and_collision_deduplication(tmp_path):
    graph = nx.MultiDiGraph()
    graph.add_node(1, x=-79.39, y=43.66, collision_ids=["private-source-id"])
    graph.add_node(2, x=-79.389, y=43.66, collision_ids=["private-source-id"])
    graph.add_edge(1, 2, key=7, length=150, name="Long street")
    line = LineString([(-79.39, 43.66), (-79.3895, 43.6601), (-79.389, 43.66)])
    graph.add_edge(1, 2, key=9, length=100, geometry=line, name="Short street")
    record = Collision("private-source-id", 43.66, -79.39, 2024, 23, True, injury="OMIT")
    bundle = {"graph": graph, "records": [asdict(record)], "metadata": {}}
    path = tmp_path / "graph.json.gz"
    export_bundle(bundle, path)
    raw = gzip.decompress(path.read_bytes()).decode()
    assert "private-source-id" not in raw and "OMIT" not in raw
    restored = load_bundle(path)
    assert set(restored["graph"][1][2]) == {7, 9}
    assert not restored["graph"].has_edge(2, 1)
    assert list(restored["graph"][1][2][9]["geometry"].coords) == list(line.coords)
    original = Router(graph, [record], {})
    portable = Router(restored["graph"], [Collision(**r) for r in restored["records"]], {})
    for hour in (0, 12, 23):
        for level in (1, 2, 3):
            assert original.route([43.66, -79.39], [43.66, -79.389], level, hour) == portable.route(
                [43.66, -79.39], [43.66, -79.389], level, hour)


def test_export_carries_ridership_lanes_and_coarse_severity_but_no_dates(tmp_path):
    graph = nx.MultiDiGraph()
    graph.add_node(1, x=-79.39, y=43.66, junction=1, junction_volume=812.5, junction_volume_source="measured",
                   collision_ids=["tps:GO-1"], street_count=3)
    graph.add_node(2, x=-79.389, y=43.66, junction=2, junction_volume=40.0, junction_volume_source="estimated")
    graph.add_edge(1, 2, key=0, length=100.0, lane_multiplier=0.55, lane_type="protected", lane_installed=2016,
                   lane_upgraded=None, lane_trail=False, road_class="minor", bike_volume=1500.0,
                   volume_source="measured", highway="secondary", osmid=99, name="Bloor Street West")
    record = Collision("tps:GO-1", 43.66, -79.39, 2021, 17, False, severity="injury", source="tps",
                       date="2021-06-04")
    path = tmp_path / "graph.json.gz"
    export_bundle({"graph": graph, "records": [asdict(record)], "metadata": {}}, path)
    raw = gzip.decompress(path.read_bytes()).decode()
    assert "GO-1" not in raw and "2021-06-04" not in raw and "osmid" not in raw and "highway" not in raw
    restored = load_bundle(path)
    assert restored["graph"].nodes[1] == {"x": -79.39, "y": 43.66, "junction": 1, "junction_volume": 812.5,
                                          "junction_volume_source": "measured"}
    edge = restored["graph"][1][2][0]
    assert edge == {"length": 100.0, "lane_multiplier": 0.55, "name": "Bloor Street West", "road_class": "minor",
                    "lane_type": "protected", "lane_installed": 2016, "lane_trail": False,
                    "bike_volume": 1500.0, "volume_source": "measured"}
    assert restored["records"] == [{"lat": 43.66, "lng": -79.39, "year": 2021, "hour": 17, "fatal": False,
                                    "severity": "injury", "source": "tps", "id": "0"}]
    assert Collision(**restored["records"][0]).ksi is False


def test_committed_bundle_serves_routes_without_local_pickle(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("HERE_API_KEY", raising=False)
    client = create_app().test_client()
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json["graph_nodes"] > 10000
    result = client.post("/api/route", json={"origin": [43.6629, -79.3957],
        "destination": [43.6453, -79.3806], "level": 1, "hour": 23})
    assert result.status_code == 200
    # The committed data carries what the ridership model needs, and says how fresh it is.
    assert health.json["all_severity_records"] > health.json["matched_collision_records"] > 0
    assert health.json["data_updated"] and health.json["latest_collision_date"]
    route = result.json
    assert route["metadata"]["routing_model"]["version"] == "ridership-risk-v4"
    assert route["safer"]["distance_m"] <= route["direct"]["distance_m"] * 1.25 + 150.1
    assert route["safer"]["safety"]["score"] >= route["direct"]["safety"]["score"]
    assert len(route["risk_points"]) < 1000          # KSI points only: the full layer is a static file


def test_published_collision_points_have_no_identifiers_and_cover_every_severity():
    data = json.loads((Path(__file__).resolve().parents[1] / "static/collisions.json").read_text())
    points = data["risk_points"]
    assert len(points) == data["metadata"]["all_severity_records"] > 1000
    assert all(set(point) == {"lat", "lng", "year", "severity"} for point in points)
    assert {point["severity"] for point in points} == {"fatal", "serious", "injury", "pdo"}


def test_unknown_bundle_version_is_rejected(tmp_path):
    path = tmp_path / "graph.json.gz"
    path.write_bytes(gzip.compress(json.dumps({"version": 999}).encode()))
    with pytest.raises(ValueError, match="version"):
        load_bundle(path)
