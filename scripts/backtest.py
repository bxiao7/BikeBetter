"""Out-of-time backtest of the route-selection model, before changing it.

Train the collision-risk model on crashes up to a cutoff year, then evaluate the
routes it produces against the crashes that happened *after* the cutoff. This is
an out-of-time test: a model that only memorises where old crashes were should do
no better than the fastest route on the held-out years.

Honesty notes (keep these in mind when reading the output):

* This measures the CURRENT model (collisions-only `safety_score`, node risk
  within 30 m, the Beginner>90 / Intermediate>70 score thresholds). It is the
  baseline we are trying to beat, not the proposed change.
* Crashes-per-km rewards empty streets: a route down a deserted laneway with no
  recorded crashes scores well even if nobody could safely ride it. The honest
  denominator is cyclist exposure, so this script also DEFINES a ridership-
  adjusted metric (crashes per estimated bike-km). That metric is the primary
  one, but it needs the Phase 2 ridership data, so here it only reports that the
  exposure data is missing. See `ridership_adjusted_rate`.
* A single recorded crash reused across many overlapping routes is counted each
  time. These are relative comparisons between route types on the same pairs,
  not absolute injury rates.
* Possible leakage to remember for later phases: `lane_multiplier` comes from
  TODAY's cycling-network map, so evaluating a 2015 route with 2024 lanes
  assumes lanes that may not have existed. Phase 3 addresses lane install dates.

Data source: the committed `routing-data/toronto.json.gz` snapshot (12,294
nodes, 442 KSI collisions, 2006-2026), so the numbers are reproducible without a
data rebuild. No raw or person-level data is read or written.

Usage:
    .venv/bin/python scripts/backtest.py                 # 2014, 2016, 2018
    .venv/bin/python scripts/backtest.py --cutoffs 2016
    .venv/bin/python scripts/backtest.py --output docs/backtest-results.json
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import random
import statistics
import sys
from pathlib import Path

from scipy.spatial import cKDTree

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import LANDMARKS
from graph_bundle import load_bundle
from routing import PROJECT, Collision, Router, attach_collisions, safety_score

BUNDLE_PATH = ROOT / "routing-data" / "toronto.json.gz"
CUTOFFS = (2014, 2016, 2018)
RANDOM_PAIRS = 300
RANDOM_SEED = 1
MIN_STRAIGHT_M = 1500.0
MAX_STRAIGHT_M = 5000.0
HOUR = 13
MATCH_RADIUS_M = 30.0            # same radius the model uses to attach crashes to nodes
BOOTSTRAP_SAMPLES = 2000
BOOTSTRAP_SEED = 7
# Route types to compare. "fastest" is the pure-distance direct route (and the
# Confident route); Beginner and Intermediate are the score-threshold selections.
LEVELS = {"fastest": None, "beginner": 1, "intermediate": 2}


def reconstruct(records):
    """Bundle dicts -> Collision objects (dropping the opaque exported ids, which
    are fine here: we only need year/hour/fatal/location)."""
    return [Collision(id=str(i), lat=r["lat"], lng=r["lng"], year=int(r["year"]),
                      hour=r["hour"], fatal=bool(r["fatal"]))
            for i, r in enumerate(records)]


def node_collision_ids(graph, collisions, radius=MATCH_RADIUS_M):
    """node -> set of collision ids within `radius`, without mutating the graph.

    Mirrors routing.attach_collisions, but returns a lookup so the same graph can
    carry training ids while we separately tally held-out crashes.
    """
    nodes = list(graph)
    tree = cKDTree([PROJECT.transform(graph.nodes[n]["x"], graph.nodes[n]["y"]) for n in nodes])
    lookup = {n: set() for n in nodes}
    for record in collisions:
        for index in tree.query_ball_point(PROJECT.transform(record.lng, record.lat), radius):
            lookup[nodes[index]].add(record.id)
    return lookup


class PathRouter(Router):
    """Router that remembers the node path behind every route dict it builds, so
    the backtest can replay the chosen route over held-out crashes and lanes."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.path_of = {}

    def _route_with_path(self, start, end, alpha, hour, lanes=True):
        route, path = super()._route_with_path(start, end, alpha, hour, lanes)
        self.path_of[id(route)] = path
        return route, path


def straight_m(graph, a, b):
    xa, ya = PROJECT.transform(graph.nodes[a]["x"], graph.nodes[a]["y"])
    xb, yb = PROJECT.transform(graph.nodes[b]["x"], graph.nodes[b]["y"])
    return math.hypot(xa - xb, ya - yb)


def random_pairs(graph, count=RANDOM_PAIRS, seed=RANDOM_SEED):
    """`count` node pairs whose straight-line separation is 1.5-5 km, seed fixed."""
    rng = random.Random(seed)
    nodes = list(graph)
    pairs = []
    while len(pairs) < count:
        a, b = rng.choice(nodes), rng.choice(nodes)
        if a != b and MIN_STRAIGHT_M <= straight_m(graph, a, b) <= MAX_STRAIGHT_M:
            pairs.append((a, b))
    return pairs


def landmark_pairs(router):
    nodes = [(name, router.nearest([lat, lng])) for name, lat, lng in LANDMARKS]
    return [(a, b) for _, a in nodes for _, b in nodes if a != b]


def path_lengths(graph, path):
    """(total length, lane-discounted length) along a node path, using the
    shortest of any parallel edges to match how the route was traced."""
    total = lane = 0.0
    for u, v in zip(path, path[1:]):
        data = min(graph[u][v].values(), key=lambda d: float(d["length"]))
        length = float(data["length"])
        total += length
        if float(data.get("lane_multiplier", 1.0)) < 1.0:
            lane += length
    return total, lane


def held_out_crashes(path, test_lookup):
    ids = set()
    for node in path:
        ids |= test_lookup.get(node, set())
    return len(ids)


def evaluate_pair(router, test_lookup, origin, dest):
    """One pair -> per-route-type measurements, or None if unroutable."""
    coord = lambda n: [router.graph.nodes[n]["y"], router.graph.nodes[n]["x"]]
    try:
        beginner = router.route(coord(origin), coord(dest), level=1, hour=HOUR)
        intermediate = router.route(coord(origin), coord(dest), level=2, hour=HOUR)
    except Exception:
        return None
    routes = {"fastest": beginner["direct"],
              "beginner": beginner["safer"],
              "intermediate": intermediate["safer"]}
    direct_km = beginner["direct"]["distance_m"] / 1000.0
    out = {}
    for name, route in routes.items():
        path = router.path_of.get(id(route))
        if path is None:
            return None
        total_m, lane_m = path_lengths(router.graph, path)
        km = total_m / 1000.0
        out[name] = {
            "km": km,
            "lane_km": lane_m / 1000.0,
            "held_crashes": held_out_crashes(path, test_lookup),
            "insample_crashes": route["ksi_total"],
            "extra_ratio": (km - direct_km) / direct_km if direct_km else 0.0,
        }
    return out


def pooled_rate(rows, name, field="held_crashes"):
    crashes = sum(r[name][field] for r in rows)
    km = sum(r[name]["km"] for r in rows)
    return crashes / km if km else float("nan")


def pooled_lane_share(rows, name):
    lane = sum(r[name]["lane_km"] for r in rows)
    km = sum(r[name]["km"] for r in rows)
    return lane / km if km else float("nan")


def bootstrap_ci(rows, statistic, samples=BOOTSTRAP_SAMPLES, seed=BOOTSTRAP_SEED):
    """95% percentile interval, resampling pairs (not crashes) with replacement."""
    rng = random.Random(seed)
    n = len(rows)
    if n == 0:
        return (float("nan"), float("nan"))
    draws = []
    for _ in range(samples):
        resample = [rows[rng.randrange(n)] for _ in range(n)]
        draws.append(statistic(resample))
    draws.sort()
    return (draws[int(0.025 * samples)], draws[int(0.975 * samples)])


def ridership_adjusted_rate(rows, name, edge_bike_volume=None):
    """PRIMARY metric (crashes per estimated bike-km) - defined now, computed in
    Phase 2 once ridership exists.

    Definition: for each route, exposure = sum over traversed edges of
    (edge length in km) * (estimated daily bike volume on that edge). The rate is
    (held-out crashes) / (exposure), pooled across pairs as sum(crashes) /
    sum(exposure). Bike volume comes from Toronto's permanent bicycle counts where
    measured, and is otherwise estimated from road class, lane type, and nearby
    counts (Phase 2), with every edge flagged measured vs estimated.

    Why it is primary: crashes-per-km flatters empty, low-ridership streets. Divide
    by how many cyclists actually ride an edge and a quiet laneway with one crash
    and almost no riders looks correctly risky, while a busy protected lane that
    absorbs many riders per crash looks correctly low-risk.
    """
    if edge_bike_volume is None:
        return None
    raise NotImplementedError("Phase 2 supplies edge_bike_volume; see docstring.")


def round_ci(ci):
    return [round(ci[0], 3), round(ci[1], 3)]


def run_cutoff(bundle, collisions, cutoff):
    train = [c for c in collisions if c.year <= cutoff]
    test = [c for c in collisions if c.year > cutoff]

    graph = copy.deepcopy(bundle["graph"])
    attach_collisions(graph, train, radius=MATCH_RADIUS_M)   # training risk only
    test_lookup = node_collision_ids(graph, test)
    router = PathRouter(graph, train)

    pairsets = {"random": random_pairs(graph), "landmarks": landmark_pairs(router)}
    result = {"cutoff": cutoff, "train_years": [min((c.year for c in train), default=None), cutoff],
              "test_years": [cutoff + 1, max((c.year for c in test), default=None)],
              "train_crashes": len(train), "test_crashes": len(test), "pairsets": {}}

    for pairset_name, pairs in pairsets.items():
        rows = [m for m in (evaluate_pair(router, test_lookup, a, b) for a, b in pairs) if m]
        block = {"requested_pairs": len(pairs), "routable_pairs": len(rows), "routes": {}}
        for name in LEVELS:
            held = pooled_rate(rows, name, "held_crashes")
            insample = pooled_rate(rows, name, "insample_crashes")
            lane = pooled_lane_share(rows, name)
            extras = [r[name]["extra_ratio"] for r in rows]
            block["routes"][name] = {
                "held_out_crashes_per_km": round(held, 3),
                "held_out_crashes_per_km_ci95": round_ci(
                    bootstrap_ci(rows, lambda rs, n=name: pooled_rate(rs, n, "held_crashes"))),
                "in_sample_crashes_per_km": round(insample, 3),
                "lane_share": round(lane, 4),
                "lane_share_ci95": round_ci(
                    bootstrap_ci(rows, lambda rs, n=name: pooled_lane_share(rs, n))),
                "extra_distance_pct_median": round(100 * statistics.median(extras), 1),
                "extra_distance_pct_mean": round(100 * statistics.mean(extras), 1),
                "extra_distance_pct_max": round(100 * max(extras), 1),
                "ridership_adjusted_crashes_per_bike_km": ridership_adjusted_rate(rows, name),
            }
        # Paired Beginner-vs-fastest gap on held-out crashes (negative = Beginner lower).
        def gap(rs):
            return pooled_rate(rs, "beginner", "held_crashes") - pooled_rate(rs, "fastest", "held_crashes")
        block["beginner_minus_fastest_held_out"] = {
            "point": round(gap(rows), 3), "ci95": round_ci(bootstrap_ci(rows, gap))}
        result["pairsets"][pairset_name] = block
    return result


def format_report(report):
    lines = [f"Backtest on committed snapshot ({report['data']['collision_records']} "
             f"KSI collisions, {report['data']['years'][0]}-{report['data']['years'][1]}), "
             f"hour {HOUR}.", "PRIMARY metric (crashes per bike-km) pending Phase 2 ridership data.", ""]
    for cut in report["cutoffs"]:
        lines.append(f"=== cutoff {cut['cutoff']}: train <= {cut['cutoff']} "
                     f"({cut['train_crashes']} crashes), test {cut['test_years'][0]}-"
                     f"{cut['test_years'][1]} ({cut['test_crashes']} crashes) ===")
        for pairset_name, block in cut["pairsets"].items():
            lines.append(f"  {pairset_name}: {block['routable_pairs']}/{block['requested_pairs']} routable")
            header = f"    {'route':<13}{'held/km':>9}{'  (95% CI)':>18}{'insamp/km':>11}{'lane%':>8}{'extra% med/max':>17}"
            lines.append(header)
            for name, r in block["routes"].items():
                ci = r["held_out_crashes_per_km_ci95"]
                lines.append(f"    {name:<13}{r['held_out_crashes_per_km']:>9.3f}"
                             f"  [{ci[0]:>6.3f},{ci[1]:>6.3f}]"
                             f"{r['in_sample_crashes_per_km']:>11.3f}"
                             f"{100 * r['lane_share']:>7.1f}%"
                             f"{r['extra_distance_pct_median']:>9.1f}/{r['extra_distance_pct_max']:<6.1f}")
            gap = block["beginner_minus_fastest_held_out"]
            lines.append(f"    beginner - fastest held/km: {gap['point']:+.3f} "
                         f"(95% CI [{gap['ci95'][0]:+.3f}, {gap['ci95'][1]:+.3f}])")
        lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cutoffs", type=int, nargs="+", default=list(CUTOFFS))
    parser.add_argument("--output", type=Path, help="Write the full results as JSON")
    args = parser.parse_args()

    bundle = load_bundle(BUNDLE_PATH)
    collisions = reconstruct(bundle["records"])
    report = {"data": bundle["metadata"], "hour": HOUR, "match_radius_m": MATCH_RADIUS_M,
              "random_pairs": RANDOM_PAIRS, "random_seed": RANDOM_SEED,
              "straight_line_m": [MIN_STRAIGHT_M, MAX_STRAIGHT_M],
              "bootstrap_samples": BOOTSTRAP_SAMPLES,
              "note": "Current collisions-only model. crashes/km rewards empty streets; "
                      "the primary ridership-adjusted metric arrives in Phase 2.",
              "cutoffs": [run_cutoff(bundle, collisions, c) for c in sorted(args.cutoffs)]}

    text = format_report(report)
    print(text)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(f"\nWrote {args.output}")


if __name__ == "__main__":
    main()
