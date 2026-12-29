"""Measure what the hosted site pays for: bundle size, cold start, and route time.

Everything is measured the way Vercel runs the app: from the committed JSON bundle
(`VERCEL=1`), through the Flask app and its `/api/route` endpoint.

* Bundle size: `routing-data/toronto.json.gz` on disk.
* Cold start: a fresh Python process importing `app` (which loads the bundle and builds
  the router), repeated; the median is reported. A real cold start on Vercel adds the
  platform's own start-up and runs on a slower, shared CPU, so read these as a floor
  and compare them with each other, not with production.
* Route time: seeded random trips of 1.5-5 km straight-line distance, one request per
  riding style, timed inside the process (no network).

Usage:
    .venv/bin/python scripts/benchmark.py
    .venv/bin/python scripts/benchmark.py --label "extended map" --output docs/performance.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
BUNDLE = ROOT / "routing-data" / "toronto.json.gz"
COLD_STARTS = 5
TRIPS = 100
SEED = 11
LEVELS = {"beginner": 1, "intermediate": 2, "confident": 3}


def cold_start_seconds():
    code = "import time; t = time.perf_counter(); import app; print(time.perf_counter() - t)"
    env = {**os.environ, "VERCEL": "1"}
    env.pop("HERE_API_KEY", None)
    runs = []
    for _ in range(COLD_STARTS):
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                                check=True)
        runs.append(float(result.stdout.strip().splitlines()[-1]))
    return runs


def trips(graph, count=TRIPS, seed=SEED):
    """Seeded pairs of graph-node coordinates 1.5-5 km apart (straight line)."""
    rng = random.Random(seed)
    nodes = list(graph)
    pairs = []
    while len(pairs) < count:
        a, b = (graph.nodes[rng.choice(nodes)] for _ in range(2))
        metres = math.hypot((a["x"] - b["x"]) * 80_400, (a["y"] - b["y"]) * 111_200)
        if 1500 <= metres <= 5000:
            pairs.append(([a["y"], a["x"]], [b["y"], b["x"]]))
    return pairs


def quantiles(values):
    ordered = sorted(values)
    return {"median": round(statistics.median(ordered), 1), "p90": round(ordered[int(0.9 * (len(ordered) - 1))], 1),
            "max": round(ordered[-1], 1)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--label", default="current")
    parser.add_argument("--output", type=Path, help="Append this run to a JSON file of runs")
    args = parser.parse_args()

    starts = cold_start_seconds()
    os.environ["VERCEL"] = "1"
    os.environ.pop("HERE_API_KEY", None)
    import app as website
    from graph_bundle import load_bundle

    graph = load_bundle(BUNDLE)["graph"]
    client = website.app.test_client()
    health = client.get("/api/health").json
    timings = {name: [] for name in LEVELS}
    sizes, failed = [], 0
    for origin, destination in trips(graph):
        for name, level in LEVELS.items():
            body = {"origin": origin, "destination": destination, "level": level, "hour": 13}
            started = time.perf_counter()
            response = client.post("/api/route", json=body)
            elapsed = (time.perf_counter() - started) * 1000
            if response.status_code != 200:
                failed += 1
                continue
            timings[name].append(elapsed)
            sizes.append(len(response.data))
    run = {"label": args.label, "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "python": sys.version.split()[0],
           "bundle_bytes": BUNDLE.stat().st_size,
           "graph_nodes": health.get("graph_nodes"), "graph_edges": graph.number_of_edges(),
           "collision_records": health.get("collision_records"),
           "cold_start_s": {"median": round(statistics.median(starts), 2), "min": round(min(starts), 2),
                            "max": round(max(starts), 2), "runs": len(starts)},
           "route_ms": {name: quantiles(values) for name, values in timings.items() if values},
           "route_requests": sum(len(values) for values in timings.values()), "route_failures": failed,
           "response_kb_median": round(statistics.median(sizes) / 1024, 1) if sizes else None}
    print(json.dumps(run, indent=2))
    if args.output:
        runs = json.loads(args.output.read_text()) if args.output.exists() else []
        runs = [item for item in runs if item["label"] != args.label] + [run]
        args.output.write_text(json.dumps(runs, indent=2) + "\n")


if __name__ == "__main__":
    main()
