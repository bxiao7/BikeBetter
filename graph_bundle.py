"""Portable routing data: JSON, never executable pickle in hosted deployments."""
import gzip
import json

import networkx as nx
from shapely.geometry import LineString

VERSION = 2
# What a route request or the backtest needs, and nothing else from the build graph.
NODE_FIELDS = ("junction", "junction_volume", "junction_volume_source")
EDGE_FIELDS = ("length", "lane_multiplier", "name", "road_class", "lane_type", "lane_installed",
               "lane_upgraded", "lane_trail", "lane_removed", "lane_was", "bike_volume", "volume_source")
RECORD_FIELDS = ("lat", "lng", "year", "hour", "fatal", "severity", "source")


def export_bundle(bundle, path):
    graph = bundle["graph"]
    # Local opaque IDs preserve deduplication without publishing source event IDs.
    ids = {row["id"]: str(i) for i, row in enumerate(bundle["records"])}
    # Node `collision_ids` are not exported: the router places each collision itself.
    nodes = [[n, {"x": float(d["x"]), "y": float(d["y"]), **{k: d[k] for k in NODE_FIELDS if k in d}}]
             for n, d in graph.nodes(data=True)]
    edges = []
    for u, v, key, data in graph.edges(keys=True, data=True):
        attrs = {k: data[k] for k in EDGE_FIELDS if data.get(k) is not None}
        if data.get("geometry") is not None:
            attrs["geometry"] = list(data["geometry"].coords)
        edges.append([u, v, key, attrs])
    # Year, hour, and coarse severity only: no dates, no person-level fields, no source ids.
    records = [{**{k: row[k] for k in RECORD_FIELDS if k in row}, "id": ids[row["id"]]}
               for row in bundle["records"]]
    value = {"version": VERSION, "nodes": nodes, "edges": edges,
             "records": records, "metadata": bundle["metadata"]}
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(encoded, mtime=0))


def load_bundle(path):
    with gzip.open(path, "rt", encoding="utf-8") as source:
        value = json.load(source)
    if value.get("version") not in (1, VERSION):
        raise ValueError("Unsupported routing bundle version")
    graph = nx.MultiDiGraph()
    graph.add_nodes_from(value["nodes"])
    for u, v, key, attrs in value["edges"]:
        if "geometry" in attrs:
            attrs["geometry"] = LineString(attrs["geometry"])
        graph.add_edge(u, v, key=key, **attrs)
    return {"graph": graph, "records": value["records"], "metadata": value["metadata"]}
