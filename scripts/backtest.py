"""Out-of-time backtest of the route-selection model.

Train the collision-risk model on crashes up to a cutoff year, then evaluate the
routes it produces against the crashes that happened *after* the cutoff. This is
an out-of-time test: a model that only memorises where old crashes were should do
no better than the fastest route on the held-out years.

Metrics
-------
PRIMARY: **ridership-adjusted crash rate** = held-out cyclist collisions (all
severities) near the routes / estimated bicycle-km ridden on the streets the routes
use, pooled over all pairs: sum(crashes) / sum(edge km x daily bike volume x days in
the held-out window), reported per million bike-km. Plain crashes-per-km flatters
empty streets: a deserted laneway has no crashes because nobody rides it. Dividing
by how many people ride a street makes a busy protected lane that carries many
riders per crash look correctly low-risk.

Secondary, reported beside it:

* the same rate on KSI collisions only (far fewer events, so wide intervals);
* a rider-weighted rate: each held-out crash counts 1 / (daily bicycles through the
  intersection it is at), summed along the route, per route km. This is the risk one
  rider bears, rather than the rate on the streets used; it leans harder on the
  ridership estimates for quiet streets, which are the weakest ones;
* the primary rate again with ridership as it was estimated at the cutoff (counts and
  bike lanes up to then), to check that the result does not come from today's ridership
  being higher on streets that got lanes later;
* crashes per km with no ridership adjustment (the Phase 1 metric), lane share, and
  extra distance.

Honesty notes (keep these in mind when reading the output):

* "current" is the model scoring-v4 replaces (legacy_routing.py: KSI per km, node risk
  within 30 m, the Beginner>90 / Intermediate>70 score thresholds). It is the baseline.
  "v4" is the ridership-risk model (routing.py, risk.py). For each cutoff it is built
  from collisions up to the cutoff, ridership estimated from counts up to the cutoff
  (routing-data/backtest-counts.json.gz), and the bike lanes that existed then.
* v4's parameters were chosen on inner validation splits (train to cutoff - 2, validate
  on the next two years), never on a cutoff's held-out years. One setting is used at
  every cutoff, and it was read off all three inner splits, so the 2015-2018 collisions
  that informed it sit inside the held-out windows of the 2014 and 2016 cutoffs. The
  2014 split alone picks the same setting, and the 2018 cutoff is free of this.
* A single recorded crash reused across many overlapping routes is counted each
  time. These are relative comparisons between route types on the same pairs,
  not absolute injury rates. Intervals resample pairs, so they understate the
  uncertainty that comes from the crashes themselves being few.
* The evaluation exposure is today's ridership estimate (all counts, 2010 on),
  standing in for ridership during the held-out years. It is an estimate: 30% of
  street length has a count, the rest is inferred (docs/data-quality.json).
* Leakage to remember: lane share is measured on TODAY's cycling-network map, and
  the evaluation ridership reflects today's lanes. A route chosen in 2016 is
  credited with lanes built later.
* All-severity police records start in 2014, and their locations are offset to the
  nearest intersection.

Data: the committed `routing-data/toronto.json.gz` snapshot, so the numbers are
reproducible without a data rebuild. No raw or person-level data is read or written.

Pairs: "random" is 300 seeded node pairs inside the original map area (4 km around
U of T) and "landmarks" the 132 directed pairs of the 12 landmarks. These are the sets
the targets were set on. The street graph was re-downloaded when the map was widened in
December 2026, so the random pairs are drawn by the same rule from the same area but
are not the identical node pairs of the earlier runs; `docs/backtest-results-original-map.json`
keeps the results on the original graph. "random_whole_map" covers the widened map.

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
from datetime import date
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ridership
from app import LANDMARKS
from geo import PROJECT
from graph_bundle import load_bundle
from legacy_routing import LegacyRouter
from routing import Collision, Router, attach_collisions

BUNDLE_PATH = ROOT / "routing-data" / "toronto.json.gz"
COUNTS_PATH = ROOT / "routing-data" / "backtest-counts.json.gz"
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
# Confident route); Beginner and Intermediate are the model's selections.
ROUTES = ("fastest", "beginner", "intermediate")
PRIMARY = "adjusted_all"
# metric -> (numerator field, denominator field, scale to reported units)
METRICS = {
    "adjusted_all": ("held_all", "bike_km_day"),      # per million bike-km (window scaled below)
    "adjusted_ksi": ("held_ksi", "bike_km_day"),
    "adjusted_all_cutoff_ridership": ("held_all", "bike_km_day_cutoff"),   # leakage check, see below
    "rider_weighted_all": ("rider_all", "km"),        # per million crossings, per route km
    "per_km_all": ("held_all", "km"),                 # no ridership adjustment
    "per_km_ksi": ("held_ksi", "km"),                 # the Phase 1 metric
    "in_sample_per_km_ksi": ("insample_ksi", "km"),
    "lane_share": ("lane_km", "km"),
}


def reconstruct(records):
    """Bundle dicts -> Collision objects (the exported ids are opaque local numbers)."""
    return [Collision(id=str(r.get("id", i)), lat=r["lat"], lng=r["lng"], year=int(r["year"]),
                      hour=r["hour"], fatal=bool(r["fatal"]), severity=r.get("severity", ""),
                      source=r.get("source", "ksi"))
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


def crash_rider_weights(graph, collisions, radius=MATCH_RADIUS_M):
    """collision id -> 1 / (daily bicycles entering the intersection it is at).

    The intersection is the junction of the nearest graph node. Crashes with no node
    within `radius` never reach a route and get no weight.
    """
    nodes = list(graph)
    tree = cKDTree([PROJECT.transform(graph.nodes[n]["x"], graph.nodes[n]["y"]) for n in nodes])
    weights = {}
    for record in collisions:
        metres, index = tree.query(PROJECT.transform(record.lng, record.lat), distance_upper_bound=radius)
        if index < len(nodes):
            weights[record.id] = 1.0 / max(float(graph.nodes[nodes[index]].get("junction_volume", 0)), 1.0)
    return weights


class PathRouter(LegacyRouter):
    """The previous model, remembering the node path behind every route dict it builds, so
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


def random_pairs(graph, count=RANDOM_PAIRS, seed=RANDOM_SEED, bounds=None):
    """`count` node pairs whose straight-line separation is 1.5-5 km, seed fixed.

    `bounds` ([[south, west], [north, east]]) limits both ends to that box. The targets
    were set on the original map (4 km around U of T), so the "random" pairs stay inside
    it after the map was widened; routes between them may still leave it.
    """
    rng = random.Random(seed)
    nodes = list(graph)
    if bounds:
        (south, west), (north, east) = bounds
        nodes = [n for n in nodes if south <= graph.nodes[n]["y"] <= north and west <= graph.nodes[n]["x"] <= east]
    pairs = []
    while len(pairs) < count:
        a, b = rng.choice(nodes), rng.choice(nodes)
        if a != b and MIN_STRAIGHT_M <= straight_m(graph, a, b) <= MAX_STRAIGHT_M:
            pairs.append((a, b))
    return pairs


def landmark_pairs(router):
    nodes = [(name, router.nearest([lat, lng])) for name, lat, lng in LANDMARKS]
    return [(a, b) for _, a in nodes for _, b in nodes if a != b]


def path_measures(graph, path):
    """(km, km on a bike lane, bicycle-km ridden per day on the streets used) along a
    node path, using the shortest of any parallel edges to match how routes are traced."""
    total = lane = exposure = 0.0
    for u, v in zip(path, path[1:]):
        data = min(graph[u][v].values(), key=lambda d: float(d["length"]))
        km = float(data["length"]) / 1000.0
        total += km
        if float(data.get("lane_multiplier", 1.0)) < 1.0:
            lane += km
        exposure += km * float(data.get("bike_volume", 0.0))
    return total, lane, exposure


def ids_on_path(path, lookup):
    ids = set()
    for node in path:
        ids |= lookup.get(node, set())
    return ids


def measure_path(context, path, insample_ksi, direct_km):
    """Every per-route quantity the metrics need, for one node path."""
    km, lane_km, bike_km_day = path_measures(context["graph"], path)
    bike_km_day_cutoff = path_measures(context["past_graph"], path)[2]
    held_all = ids_on_path(path, context["test_all"])
    held_ksi = ids_on_path(path, context["test_ksi"])
    return {"km": km, "lane_km": lane_km, "bike_km_day": bike_km_day, "bike_km_day_cutoff": bike_km_day_cutoff,
            "held_all": len(held_all), "held_ksi": len(held_ksi),
            "rider_all": sum(context["rider_weight"].get(i, 0.0) for i in held_all),
            "insample_ksi": insample_ksi,
            "extra_ratio": (km - direct_km) / direct_km if direct_km else 0.0}


def current_model_routes(context, origin, dest):
    """{route type: (node path, in-sample KSI count)} from the model in production."""
    router = context["router"]
    coord = lambda n: [router.graph.nodes[n]["y"], router.graph.nodes[n]["x"]]
    try:
        beginner = router.route(coord(origin), coord(dest), level=1, hour=HOUR)
        intermediate = router.route(coord(origin), coord(dest), level=2, hour=HOUR)
    except Exception:
        return None
    routes = {"fastest": beginner["direct"], "beginner": beginner["safer"],
              "intermediate": intermediate["safer"]}
    out = {}
    for name, route in routes.items():
        path = router.path_of.get(id(route))
        if path is None:
            return None
        out[name] = (path, route["ksi_total"])
    return out


def v4_model_routes(context, origin, dest):
    """{route type: (node path, in-sample KSI count)} from the ridership-risk-v4 model,
    built only from collisions, counts, and bike lanes up to the cutoff. Uses the same
    `Router.choose` the website does, including the rule that a styled route scoring
    below the fastest one is dropped."""
    router = context["v4_router"]
    out = {}
    try:
        for name, level in (("fastest", 3), ("beginner", 1), ("intermediate", 2)):
            _, edges, _, route, _ = router.choose(origin, dest, level, HOUR)
            out[name] = ([origin, *(router.nodes[router.edge_v[index]] for index in edges)], route["ksi_total"])
    except Exception:
        return None
    return out


# "current" is the model scoring-v4 replaces (legacy_routing.LegacyRouter).
MODELS = {"current": current_model_routes, "v4": v4_model_routes}


def evaluate_pair(context, model, origin, dest):
    """One pair -> per-route-type measurements, or None if unroutable."""
    routes = model(context, origin, dest)
    if routes is None:
        return None
    direct_km = path_measures(context["graph"], routes["fastest"][0])[0]
    return {name: measure_path(context, path, insample, direct_km) for name, (path, insample) in routes.items()}


class Table:
    """Per-pair measurements as arrays, with pooled ratios and a paired bootstrap."""

    def __init__(self, rows, scale):
        self.n = len(rows)
        self.scale = scale
        fields = {field for metric in METRICS.values() for field in metric} | {"extra_ratio"}
        self.data = {name: {field: np.array([row[name][field] for row in rows], dtype=float) for field in fields}
                     for name in ROUTES}
        rng = np.random.default_rng(BOOTSTRAP_SEED)
        self.resamples = rng.integers(0, self.n, size=(BOOTSTRAP_SAMPLES, self.n)) if self.n else None

    def value(self, metric, name):
        top, bottom = METRICS[metric]
        denominator = self.data[name][bottom].sum()
        return float(self.data[name][top].sum() / denominator * self.scale.get(metric, 1.0)) if denominator else float("nan")

    def draws(self, metric, name):
        top, bottom = METRICS[metric]
        numerator = self.data[name][top][self.resamples].sum(axis=1)
        denominator = self.data[name][bottom][self.resamples].sum(axis=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            return numerator / denominator * self.scale.get(metric, 1.0)

    @staticmethod
    def interval(draws):
        draws = draws[np.isfinite(draws)]
        if not len(draws):
            return [float("nan"), float("nan")]
        return [float(np.percentile(draws, 2.5)), float(np.percentile(draws, 97.5))]

    def summary(self, metric, name):
        return {"value": self.value(metric, name), "ci95": self.interval(self.draws(metric, name))}

    def versus_fastest(self, metric, name):
        """Paired comparison on the same resampled pairs: difference and ratio to fastest."""
        own, base = self.draws(metric, name), self.draws(metric, "fastest")
        value, reference = self.value(metric, name), self.value(metric, "fastest")
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio_draws = own / base
        return {"difference": value - reference, "difference_ci95": self.interval(own - base),
                "ratio": value / reference if reference else float("nan"),
                "ratio_ci95": self.interval(ratio_draws)}


def rounded(value, digits=4):
    if isinstance(value, dict):
        return {key: rounded(item, digits) for key, item in value.items()}
    if isinstance(value, list):
        return [rounded(item, digits) for item in value]
    if isinstance(value, float):
        return None if math.isnan(value) else round(value, digits)
    return value


def summarize(rows, scale):
    table = Table(rows, scale)
    block = {"routes": {}, "versus_fastest": {}}
    for name in ROUTES:
        extras = [row[name]["extra_ratio"] for row in rows]
        block["routes"][name] = {
            **{metric: table.summary(metric, name) for metric in METRICS},
            "extra_distance_pct_median": 100 * statistics.median(extras),
            "extra_distance_pct_mean": 100 * statistics.mean(extras),
            "extra_distance_pct_p90": 100 * sorted(extras)[int(0.9 * (len(extras) - 1))],
            "extra_distance_pct_max": 100 * max(extras),
        }
        if name != "fastest":
            block["versus_fastest"][name] = {metric: table.versus_fastest(metric, name)
                                             for metric in METRICS if metric != "in_sample_per_km_ksi"}
    return block


def held_out_years(cutoff, latest):
    """Length of the held-out window in years: 1 January after the cutoff to the last record."""
    return max(((latest - date(cutoff + 1, 1, 1)).days + 1) / 365.25, 1e-9)


def load_counts(path=COUNTS_PATH):
    import gzip
    with gzip.open(path, "rt", encoding="utf-8") as source:
        return json.load(source)


def build_context(bundle, collisions, cutoff, latest, counts=None):
    """Everything the models and the metrics need for one cutoff.

    Two graphs: `graph` carries today's lanes and ridership for scoring routes, and the
    previous model's training KSI ids. `v4_router` is built on a separate copy whose
    ridership comes from counts up to the cutoff, with the bike lanes that existed then,
    and only collisions up to the cutoff.
    """
    ksi = [c for c in collisions if c.ksi]
    train_ksi = [c for c in ksi if c.year <= cutoff]
    train_all = [c for c in collisions if c.year <= cutoff]
    test_all = [c for c in collisions if c.year > cutoff]
    test_ksi = [c for c in test_all if c.ksi]
    graph = copy.deepcopy(bundle["graph"])
    attach_collisions(graph, train_ksi, radius=MATCH_RADIUS_M)   # training risk only
    context = {"graph": graph, "cutoff": cutoff, "collisions": collisions,
               "train_ksi": train_ksi, "train_all": train_all,
               "test_all_records": test_all, "test_ksi_records": test_ksi,
               "test_all": node_collision_ids(graph, test_all), "test_ksi": node_collision_ids(graph, test_ksi),
               "rider_weight": crash_rider_weights(graph, test_all),
               "router": PathRouter(graph, train_ksi), "years": held_out_years(cutoff, latest)}
    if counts is not None:
        if str(cutoff) not in counts:
            raise SystemExit(f"No committed count volumes for cutoff {cutoff}; have {sorted(counts)}. "
                             "Add the year to BACKTEST_COUNT_YEARS in prepare_data.py and rebuild.")
        past = copy.deepcopy(bundle["graph"])
        context["v4_exposure"] = ridership.apply_exposure(past, counts[str(cutoff)], lane_year=cutoff)
        context["v4_router"] = Router(past, train_all, as_of_year=cutoff, lane_year=cutoff)
        context["past_graph"] = past
    return context


def run_cutoff(bundle, collisions, cutoff, latest, counts, models=None):
    context = build_context(bundle, collisions, cutoff, latest, counts)
    days = context["years"] * 365.25
    # bike_km_day is per day; the window has `days` of riding. Report per million bike-km.
    # rider_all is per daily cyclist; report per million crossings.
    scale = {"adjusted_all": 1e6 / days, "adjusted_ksi": 1e6 / days, "rider_weighted_all": 1e6 / days,
             "adjusted_all_cutoff_ridership": 1e6 / days}
    core = bundle["metadata"].get("core_bounds")
    pairsets = {"random": random_pairs(context["graph"], bounds=core), "landmarks": landmark_pairs(context["router"])}
    if core:
        # The widened map as a whole, reported beside the original area. Not one of the target sets.
        pairsets["random_whole_map"] = random_pairs(context["graph"], seed=RANDOM_SEED + 1)
    result = {"cutoff": cutoff,
              "train_years": [min((c.year for c in context["train_ksi"]), default=None), cutoff],
              "test_years": [cutoff + 1, max((c.year for c in context["test_all_records"]), default=None)],
              "held_out_window_years": round(context["years"], 2),
              "train_ksi_crashes": len(context["train_ksi"]),
              "train_all_severity_crashes": len(context["train_all"]),
              "v4_training_ridership": {key: context["v4_exposure"][key] for key in
                                        ("count_years", "tmc_sites_on_map", "segments_by_source")},
              "v4_parameters": context["v4_router"].metadata["routing_model"],
              "test_ksi_crashes": len(context["test_ksi_records"]),
              "test_all_severity_crashes": len(context["test_all_records"]), "models": {}}
    for model_name, model in (models or MODELS).items():
        result["models"][model_name] = {}
        for pairset_name, pairs in pairsets.items():
            rows = [m for m in (evaluate_pair(context, model, a, b) for a, b in pairs) if m]
            block = {"requested_pairs": len(pairs), "routable_pairs": len(rows), **summarize(rows, scale)}
            result["models"][model_name][pairset_name] = rounded(block)
    return result


def format_report(report):
    data = report["data"]
    lines = [f"Backtest on committed snapshot ({data['collision_records']} KSI and "
             f"{data.get('all_severity_records', '?')} all-severity cyclist collisions), hour {HOUR}.",
             "PRIMARY: adj = held-out collisions (all severities) per million estimated bike-km.",
             "ksi-adj = the same on KSI only. rider = per million crossings, per route km.", ""]
    for cut in report["cutoffs"]:
        lines.append(f"=== cutoff {cut['cutoff']}: train <= {cut['cutoff']} ({cut['train_ksi_crashes']} KSI), "
                     f"test {cut['test_years'][0]}-{cut['test_years'][1]} "
                     f"({cut['test_all_severity_crashes']} all-severity, {cut['test_ksi_crashes']} KSI) ===")
        for model_name, pairsets in cut["models"].items():
            for pairset_name, block in pairsets.items():
                lines.append(f"  [{model_name}] {pairset_name}: {block['routable_pairs']}/{block['requested_pairs']} routable")
                lines.append(f"    {'route':<13}{'adj':>7}{'(95% CI)':>16}{'ksi-adj':>9}{'rider':>8}"
                             f"{'all/km':>8}{'ksi/km':>8}{'insamp':>8}{'lane%':>7}{'extra% med/p90/max':>21}")
                for name, r in block["routes"].items():
                    ci = r["adjusted_all"]["ci95"]
                    lines.append(
                        f"    {name:<13}{r['adjusted_all']['value']:>7.2f}  [{ci[0]:>5.2f},{ci[1]:>5.2f}]"
                        f"{r['adjusted_ksi']['value']:>9.3f}{r['rider_weighted_all']['value']:>8.2f}"
                        f"{r['per_km_all']['value']:>8.2f}{r['per_km_ksi']['value']:>8.3f}"
                        f"{r['in_sample_per_km_ksi']['value']:>8.3f}{100 * r['lane_share']['value']:>6.1f}%"
                        f"{r['extra_distance_pct_median']:>9.1f}/{r['extra_distance_pct_p90']:.0f}/"
                        f"{r['extra_distance_pct_max']:.0f}")
                for name, versus in block["versus_fastest"].items():
                    primary, lane = versus[PRIMARY], versus["lane_share"]
                    ksi = versus["per_km_ksi"]
                    past, plain = versus["adjusted_all_cutoff_ridership"], versus["per_km_all"]
                    lines.append(
                        f"    {name} vs fastest: adj x{primary['ratio']:.2f} "
                        f"[{primary['ratio_ci95'][0]:.2f}, {primary['ratio_ci95'][1]:.2f}]; "
                        f"cutoff-ridership adj x{past['ratio']:.2f} [{past['ratio_ci95'][0]:.2f}, {past['ratio_ci95'][1]:.2f}]; "
                        f"all/km x{plain['ratio']:.2f} [{plain['ratio_ci95'][0]:.2f}, {plain['ratio_ci95'][1]:.2f}]; "
                        f"lane share {100 * lane['difference']:+.1f} pts "
                        f"[{100 * lane['difference_ci95'][0]:+.1f}, {100 * lane['difference_ci95'][1]:+.1f}]; "
                        f"ksi/km {ksi['difference']:+.3f} [{ksi['difference_ci95'][0]:+.3f}, {ksi['difference_ci95'][1]:+.3f}]")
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
    # The held-out window ends with the police all-severity file, which the primary metric counts.
    latest = date.fromisoformat(bundle["metadata"].get("all_severity_latest_date")
                                or bundle["metadata"]["latest_collision_date"])
    counts = load_counts()
    report = {"data": bundle["metadata"], "hour": HOUR, "match_radius_m": MATCH_RADIUS_M,
              "random_pairs": RANDOM_PAIRS, "random_seed": RANDOM_SEED,
              "straight_line_m": [MIN_STRAIGHT_M, MAX_STRAIGHT_M],
              "bootstrap_samples": BOOTSTRAP_SAMPLES, "primary_metric": PRIMARY,
              "units": {"adjusted_all": "held-out collisions per million estimated bike-km",
                        "adjusted_ksi": "held-out KSI collisions per million estimated bike-km",
                        "adjusted_all_cutoff_ridership": "as adjusted_all, with ridership estimated from counts "
                                                         "and lanes up to the cutoff",
                        "rider_weighted_all": "held-out collisions per million intersection crossings, per route km",
                        "per_km_all": "held-out collisions per route km",
                        "per_km_ksi": "held-out KSI collisions per route km",
                        "lane_share": "share of route length on a mapped lane or trail (today's map)"},
              "note": "See the module docstring for definitions, caveats, and known leakage.",
              "cutoffs": [run_cutoff(bundle, collisions, c, latest, counts) for c in sorted(args.cutoffs)]}

    text = format_report(report)
    print(text)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(f"\nWrote {args.output}")


if __name__ == "__main__":
    main()
