"""Build all routing artifacts from official sources; run once before serving."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import pickle
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import geopandas as gpd
import osmnx as ox

import ridership
import sources
from collisions import load_tps, merge_collisions
from routing import attach_collisions, load_collisions, serialize_records

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
# Ridership is rebuilt from counts up to each of these years for the backtest
# (scripts/backtest.py), so a model tested on later years never sees later counts.
# The two years before each backtest cutoff are there for choosing parameters.
BACKTEST_COUNT_YEARS = (2012, 2014, 2016, 2018)
# The street graph's box, [[south, west], [north, east]]. Until December 2026 it was 4 km
# around U of T (west edge at -79.4454, near Roncesvalles). The west edge now lies past
# Islington Avenue, so Bloor Street West through Etobicoke is on the map. The other three
# sides are unchanged. `--refresh-graph` downloads this box again.
CORE_BOUNDS = [[43.6269, -79.4454], [43.6989, -79.3459]]
MAP_BOUNDS = [[43.6269, -79.5350], [43.6989, -79.3459]]


def download(name, extension=None, refresh=False):
    """Kept for callers of the old signature; the downloads live in sources.py."""
    return sources.download(name, refresh)


def infra_multiplier(value):
    value = str(value).lower()
    if any(tag in value for tag in ("cycle track", "multi-use trail", "bike trail", "protected")):
        return 0.55
    if "bike lane" in value or "bicycle lane" in value:
        return 0.80
    return 1.0


def _year(value):
    """The City file's install/upgrade year, or None (blank, null, and 1 all mean unknown)."""
    try:
        year = int(float(value))
    except (TypeError, ValueError):
        return None
    return year if 1900 < year < 2100 else None


def lane_record(row):
    """One cycling-network row -> multiplier, type, and dates.

    The row gives the best and the worst bikeway on the segment (the two sides of a street
    can differ); the worse one is used. A blank or null low-order type means there is one
    facility for the whole segment (a trail or a two-way cycle track), so the high-order
    type applies; earlier builds read that blank as "no lane" and dropped those segments.
    """
    high = str(row.get("INFRA_HIGHORDER") or "").strip()
    low = str(row.get("INFRA_LOWORDER") or "").strip()
    if not low or "null" in low.lower():
        low = high
    multiplier = max(infra_multiplier(low), infra_multiplier(high))
    return {"multiplier": multiplier,
            "lane_type": "protected" if multiplier == 0.55 else "painted" if multiplier == 0.80 else "none",
            "trail": "trail" in low.lower() and "trail" in high.lower(),
            "installed": _year(row.get("INSTALLED")), "upgraded": _year(row.get("UPGRADED")),
            "street": str(row.get("STREET_NAME") or "").strip()}


def apply_infrastructure(graph, path):
    """Match the City's bikeways to street edges.

    Sets on every edge: `lane_multiplier` (0.55 separated, 0.8 painted, 1 none), `lane_type`
    (protected, painted, none), and for edges with a lane `lane_installed`, `lane_upgraded`
    (years, None when the City file has none) and `lane_trail`.
    """
    network = gpd.read_file(path).to_crs(26917)
    records = [lane_record(row) for _, row in network.iterrows()]
    for field in ("multiplier", "lane_type", "trail", "installed", "upgraded"):
        network[field] = [record[field] for record in records]
    network = network[network.multiplier < 1].reset_index(drop=True)
    edges = ox.graph_to_gdfs(graph, nodes=False).to_crs(26917)
    index = network.sindex
    counts = Counter()
    for (u, v, key), row in edges.iterrows():
        geometry = row.geometry
        best = None
        # Require sustained overlap: crossing a bike lane at a junction is not a lane.
        for candidate in index.query(geometry.buffer(12)):
            lane = network.iloc[candidate]
            overlap = geometry.intersection(lane.geometry.buffer(12)).length
            if geometry.length > 0 and overlap / geometry.length >= 0.65:
                if best is None or lane.multiplier < best.multiplier:
                    best = lane
        data = graph[u][v][key]
        for stale in ("lane_installed", "lane_upgraded", "lane_trail"):
            data.pop(stale, None)
        data["lane_multiplier"] = float(best.multiplier) if best is not None else 1.0
        data["lane_type"] = best.lane_type if best is not None else "none"
        if best is not None:
            data["lane_installed"] = None if best.installed is None or best.installed != best.installed else int(best.installed)
            data["lane_upgraded"] = None if best.upgraded is None or best.upgraded != best.upgraded else int(best.upgraded)
            data["lane_trail"] = bool(best.trail)
        counts[data["lane_multiplier"]] += 1
    return dict(counts)


LANE_MULTIPLIER = {"protected": 0.55, "painted": 0.80, "none": 1.0}
CORRECTION_MARGIN = 0.0002         # about 16 m: an edge ending at the limit's cross street still counts


def load_lane_corrections(path=None):
    path = path or ROOT / "lane_corrections.json"
    return json.loads(path.read_text())["corrections"] if path.exists() else []


def _in_correction(graph, u, v, data, correction):
    name = data.get("name")
    if correction["street"] not in (name if isinstance(name, (list, tuple)) else [name]):
        return False
    if "west" in correction:
        low, high, axis = correction["west"], correction["east"], "x"
    else:
        low, high, axis = correction["south"], correction["north"], "y"
    return all(low - CORRECTION_MARGIN <= graph.nodes[n][axis] <= high + CORRECTION_MARGIN for n in (u, v))


def apply_lane_corrections(graph, corrections):
    """Override the City file's lane type on listed stretches (lane_corrections.json).

    The City's bikeway file lags the street: a removed lane can stay in it for months. A
    corrected edge takes the stated `lane_type`, and remembers what the file said
    (`lane_was`) and from which year the correction holds (`lane_removed`), so the lane
    still exists for models of earlier years. Returns one report row per correction;
    `redundant` is true when the City file already agrees and the entry can be deleted.
    """
    report = []
    for correction in corrections:
        edges = metres = disagreeing = 0
        for u, v, data in graph.edges(data=True):
            if not _in_correction(graph, u, v, data, correction):
                continue
            edges += 1
            metres += float(data["length"])
            if data.get("lane_type", "none") == correction["lane_type"]:
                continue
            disagreeing += 1
            data["lane_was"] = data.get("lane_type", "none")
            data["lane_removed"] = int(correction["since_year"])
            data["lane_type"] = correction["lane_type"]
            data["lane_multiplier"] = LANE_MULTIPLIER[correction["lane_type"]]
        report.append({"id": correction["id"], "street": correction["street"], "lane_type": correction["lane_type"],
                       "effective": correction.get("effective"), "edges_in_stretch": edges,
                       "metres_in_stretch": round(metres), "edges_corrected": disagreeing,
                       "redundant": edges > 0 and disagreeing == 0, "matched_nothing": edges == 0})
    return report


def file_sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_entry(name, path, package=None):
    """Where a raw file came from, for the metadata: catalogue page, checksum, retrieval time."""
    entry = {"sha256": file_sha256(path)}
    if package:
        entry["catalogue"] = sources.CATALOGUE.format(package)
    sidecar = path.with_name(f"{name}-source.json")
    if sidecar.exists():
        details = json.loads(sidecar.read_text())
        entry.update({key: details[key] for key in ("retrieved_at", "licence", "last_refreshed", "url")
                      if details.get(key) and (key != "url" or not package)})
    if "retrieved_at" not in entry:
        # A file downloaded before sidecars recorded the time: its modification time is when it arrived.
        entry["retrieved_at"] = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    return entry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="Refresh the official data files (reuse graph)")
    parser.add_argument("--refresh-graph", action="store_true", help="Download the bounded street graph again")
    args = parser.parse_args()
    for folder in [DATA / "raw", DATA / "processed", ROOT / "static"]:
        folder.mkdir(parents=True, exist_ok=True)
    csv_path = sources.download("ksi", args.refresh)
    ksi, counts = load_collisions(csv_path)
    print(f"KSI: {counts}", flush=True)
    if not ksi:
        raise RuntimeError("No cyclist collisions loaded; inspect the source schema.")
    tps_path = sources.download_tps_cyclist(args.refresh)
    records, merge_stats = merge_collisions(ksi, load_tps(tps_path))
    print(f"All-severity merge: {merge_stats}", flush=True)
    graph_path = DATA / "raw" / "bike-graph.pkl"
    if graph_path.exists() and not args.refresh_graph:
        # Trusted local build artifact only. Never unpickle uploads or remote files.
        with graph_path.open("rb") as source:
            graph = pickle.load(source)
    else:
        ox.settings.cache_folder = str(DATA / "osm-cache")
        ox.settings.log_console = True
        ox.settings.requests_timeout = 180
        (south, west), (north, east) = MAP_BOUNDS
        graph = ox.graph_from_bbox((west, south, east, north), network_type="bike")
        with graph_path.open("wb") as target:
            pickle.dump(graph, target, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"Graph: {len(graph):,} nodes / {graph.number_of_edges():,} edges", flush=True)
    west = min(d["x"] for _, d in graph.nodes(data=True))
    east = max(d["x"] for _, d in graph.nodes(data=True))
    south = min(d["y"] for _, d in graph.nodes(data=True))
    north = max(d["y"] for _, d in graph.nodes(data=True))
    bounds = [[south, west], [north, east]]
    local = [r for r in records if west <= r.lng <= east and south <= r.lat <= north]
    local_ksi = [r for r in local if r.ksi]
    # The router finds each collision's junction itself; these counts are for the metadata.
    matched_ksi = attach_collisions(graph, local_ksi)
    matched = attach_collisions(graph, local)
    for _, data in graph.nodes(data=True):
        data.pop("collision_ids", None)
    print(f"Collisions in coverage: {len(local)} all severities ({matched} within 30m of a graph node), "
          f"{len(local_ksi)} KSI ({matched_ksi} within 30m)", flush=True)
    cycling_path = sources.download("cycling", args.refresh)
    apply_infrastructure(graph, cycling_path)
    corrections = apply_lane_corrections(graph, load_lane_corrections())
    lane_counts = dict(Counter(float(data["lane_multiplier"]) for _, _, data in graph.edges(data=True)))
    print(f"Infrastructure edge multipliers: {lane_counts}", flush=True)
    for row in corrections:
        print(f"Lane correction {row['id']}: {row['edges_corrected']} of {row['edges_in_stretch']} edges changed "
              f"({row['metres_in_stretch']} m in stretch)"
              + ("; REDUNDANT, the City file already agrees" if row["redundant"] else "")
              + ("; MATCHED NO EDGES, check the street name and bounds" if row["matched_nothing"] else ""),
              flush=True)

    count_paths = [sources.download(name, args.refresh)
                   for name in ("tmc", "counters-locations", "counters-daily", "counters-15min")]
    tmc_rows, counter_locations, counter_daily, factors = ridership.load_count_files(*count_paths)
    backtest_counts = {str(year): ridership.count_inputs(tmc_rows, counter_locations, counter_daily, factors,
                                                         year, bounds) for year in BACKTEST_COUNT_YEARS}
    current = ridership.count_inputs(tmc_rows, counter_locations, counter_daily, factors, None, bounds)
    backtest_counts["all"] = current
    exposure = ridership.apply_exposure(graph, current, validate=True)
    print(f"Ridership: {exposure['segments_by_source']} segments; "
          f"cross-validation {exposure['cross_validation'].get('all')}", flush=True)

    quality = data_quality(graph, local, merge_stats, exposure, factors, backtest_counts)
    source_files = [("ksi", csv_path, sources.CKAN_RESOURCES["ksi"][0]),
                    ("cycling", cycling_path, sources.CKAN_RESOURCES["cycling"][0]),
                    ("tps-cyclist", tps_path, None),
                    *[(name, path, sources.CKAN_RESOURCES[name][0])
                      for name, path in zip(("tmc", "counters-locations", "counters-daily", "counters-15min"),
                                            count_paths)]]
    metadata = {"built_at": datetime.now(timezone.utc).isoformat(), "city": "toronto",
                "graph_nodes": len(graph), "graph_edges": graph.number_of_edges(),
                "collision_records": len(local_ksi), "matched_collision_records": matched_ksi,
                "all_severity_records": len(local), "matched_all_severity_records": matched,
                "years": [min(r.year for r in ksi), max(r.year for r in ksi)],
                "all_severity_years": merge_stats["tps_years"],
                "latest_collision_date": max(r.date for r in local if r.date),
                # The police file ends earlier than the KSI file; rates over all severities
                # must use its end date, not the latest KSI record's.
                "all_severity_latest_date": merge_stats["tps_latest_date"],
                "bounds": bounds, "core_bounds": CORE_BOUNDS, "source_counts": counts,
                "infrastructure_edges": lane_counts, "lane_corrections": corrections,
                "ridership": {"segments_by_source": exposure["segments_by_source"],
                              "count_years": exposure["count_years"]},
                "sources": {name: source_entry(name, path, package) for name, path, package in source_files}}
    metadata["sources"]["tps-cyclist"]["catalogue"] = sources.TPS_LAYER
    # "Data updated" on the website: the oldest download in this build, so the date never
    # claims more freshness than the stalest source has.
    retrieved = [entry["retrieved_at"] for entry in metadata["sources"].values() if entry.get("retrieved_at")]
    metadata["data_updated"] = min(retrieved) if len(retrieved) == len(metadata["sources"]) else None
    bundle = {"graph": graph, "records": serialize_records(local), "metadata": metadata}
    target = DATA / "processed" / "toronto.pkl"
    temporary = target.with_suffix(".tmp")
    with temporary.open("wb") as output:
        pickle.dump(bundle, output, protocol=pickle.HIGHEST_PROTOCOL)
    temporary.replace(target)
    # Public, minimal, real records remain available independently of the route API.
    (ROOT / "static" / "collisions.json").write_text(json.dumps({"metadata": metadata,
        "risk_points": [{**r.public(), "lat": round(r.lat, 5), "lng": round(r.lng, 5)} for r in local]},
        separators=(",", ":")))
    (DATA / "processed" / "metadata.json").write_text(json.dumps(metadata, indent=2))
    (DATA / "processed" / "data-quality.json").write_text(json.dumps(quality, indent=2) + "\n")
    (DATA / "processed" / "backtest-counts.json.gz").write_bytes(gzip.compress(
        json.dumps(backtest_counts, separators=(",", ":")).encode(), mtime=0))
    print("Ready. Run .venv/bin/python app.py and open http://127.0.0.1:5001", flush=True)


def data_quality(graph, local, merge_stats, exposure, factors, backtest_counts):
    """Coverage and quality of the collision and ridership data, for docs/data-quality.json.

    Aggregates only: no coordinates, ids, or rows.
    """
    by_year = {}
    for record in local:
        row = by_year.setdefault(str(record.year), Counter())
        row[record.severity] += 1
    junction_source = {graph.nodes[n]["junction"]: graph.nodes[n]["junction_volume_source"] for n in graph}
    near = Counter()
    lookup = ridership.nearest_junctions(graph, [(r.lat, r.lng) for r in local])
    for record, centre in zip(local, lookup):
        near["no_junction_within_30m" if centre is None else junction_source[centre]] += 1
    return {
        "collisions": {
            "merge": merge_stats,
            "in_coverage": len(local),
            "in_coverage_by_severity": dict(Counter(r.severity for r in local)),
            "in_coverage_by_source": dict(Counter(r.source for r in local)),
            "in_coverage_by_year": {year: dict(row) for year, row in sorted(by_year.items())},
            "by_ridership_basis_of_nearest_junction": dict(near),
        },
        "ridership": {**exposure,
                      "temporal_factors": {
                          "window_share": {k: round(v, 3) for k, v in factors["window_share"].items()},
                          "month": {str(k): round(v, 3) for k, v in factors["month"].items()},
                          "weekday": {str(k): round(v, 3) for k, v in factors["weekday"].items()},
                          "complete_counter_days": factors["counter_days"],
                          "full_counter_years": factors["counter_years"]},
                      "counts_available_by_cutoff": {
                          key: {"tmc_sites_near_map": len(value["sites"]),
                                "counters_near_map": len(value["counters"]),
                                "tmc_counts_citywide": value["summary"]["tmc_counts_used_citywide"]}
                          for key, value in backtest_counts.items()}},
    }


if __name__ == "__main__":
    main()
