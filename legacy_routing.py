"""The route model that scoring-v4 replaced, frozen for comparison. Not used by the website.

`LegacyRouter` is the September 2026 model: KSI collisions per km with no ridership,
node risk within 30 m, no bike-lane preference, and the Beginner > 90 / Intermediate > 70
score thresholds with uncapped detours (`score-threshold-v3`). It also still carries the
older lane-weighted edge cost (`lane-priority-node-penalty-v2`). Two scripts need it:
`scripts/backtest.py` (the baseline the new model must beat) and
`scripts/evaluate_routing.py` (the historical weighting comparison). Do not develop it.
"""
from __future__ import annotations

import math

import networkx as nx
from scipy.spatial import cKDTree

from geo import PROJECT
from routing import RouteError, time_weight

ALPHAS = {1: 0.9, 2: 0.5, 3: 0.2}
# Heuristic metres of lane-weighted distance at maximum normalized node risk.
RISK_PENALTY_M = 600.0
MODEL_VERSION = "lane-priority-node-penalty-v2"
SELECTION_VERSION = "score-threshold-v3"
TARGET_SCORES = {1: 90, 2: 70, 3: None}
CANDIDATE_ALPHAS = (0.05, 0.1, 0.2, 0.35, 0.5, 0.75, 1, 1.5, 2, 3, 5, 8, 13, 20, 40)
REFINE_STEPS = 4
SPEED_MPS = 14000 / 3600
FATAL_WEIGHT = 3
COLLISION_POINTS = 10.0
MAX_COLLISION_PENALTY = 70.0
MIN_DISTANCE_KM = 1.0


def legacy_safety_score(total, fatal, distance_m):
    """The collisions-only score the v3 thresholds were defined on (KSI per km, fatal x3)."""
    weighted = total + (FATAL_WEIGHT - 1) * fatal
    penalty = min(MAX_COLLISION_PENALTY, COLLISION_POINTS * weighted / max(distance_m / 1000.0, MIN_DISTANCE_KM))
    return {"score": int(round(max(0.0, min(100.0, 100.0 - penalty)))), "collision_penalty": round(penalty, 1)}


class LegacyRouter:
    def __init__(self, graph, records, metadata=None):
        self.graph = graph
        self.records = {r.id: r for r in records}
        self.metadata = dict(metadata or {})
        self.nodes = list(graph)
        self.tree = cKDTree([PROJECT.transform(graph.nodes[n]["x"], graph.nodes[n]["y"]) for n in self.nodes])
        raw_risks = {hour: self._raw_risk(hour) for hour in range(24)}
        # One scale across all hours: doubling a record's time weight must not
        # disappear because that hour's maximum also doubled.
        self.risk_scale = max((max(values.values(), default=0) for values in raw_risks.values()), default=0) or 1
        self.risks = {hour: {node: value / self.risk_scale for node, value in values.items()}
                      for hour, values in raw_risks.items()}
        self.metadata["routing_model"] = {"version": SELECTION_VERSION, "risk_penalty_m": RISK_PENALTY_M,
                                          "normalization_peak": self.risk_scale}
        self.points = [record.public() for record in records]

    def _raw_risk(self, hour):
        return {n: sum((3.0 if self.records[i].fatal else 1.0) * time_weight(self.records[i].hour, hour)
                       for i in set(data.get("collision_ids", [])))
                for n, data in self.graph.nodes(data=True)}

    def edge_cost(self, destination, data, alpha, hour, lanes=True):
        length = float(data["length"])
        if alpha == 0:
            return length
        # lanes=False drops the bike-lane discount: route selection compares real distance.
        multiplier = data.get("lane_multiplier", 1.0) if lanes else 1.0
        return length * multiplier + alpha * RISK_PENALTY_M * self.risks[hour][destination]

    def nearest(self, coordinate):
        distance, index = self.tree.query(PROJECT.transform(coordinate[1], coordinate[0]))
        if distance > 250:
            raise RouteError("Choose points inside the downtown coverage area, closer to a street.")
        return self.nodes[index]

    def _trace(self, path, edge_cost):
        """Coordinates and length of a node path, using the cheapest of any parallel edges."""
        coordinates = []
        length = 0.0
        for u, v in zip(path, path[1:]):
            data = min(self.graph[u][v].values(), key=lambda d: edge_cost(v, d))
            length += data["length"]
            source = (self.graph.nodes[u]["x"], self.graph.nodes[u]["y"])
            target = (self.graph.nodes[v]["x"], self.graph.nodes[v]["y"])
            segment = list(data["geometry"].coords) if data.get("geometry") is not None else [source, target]
            if math.dist(segment[-1], source) < math.dist(segment[0], source):
                segment.reverse()
            coordinates.extend(segment if not coordinates else segment[1:])
        if not coordinates:
            node = self.graph.nodes[path[0]]
            coordinates = [(node["x"], node["y"])] * 2
        return coordinates, length

    def _route(self, start, end, alpha, hour):
        return self._route_with_path(start, end, alpha, hour)[0]

    def _route_with_path(self, start, end, alpha, hour, lanes=True):
        """One route and its node path, so callers can tell whether two searches found the same route."""
        def edge_cost(v, data):
            return self.edge_cost(v, data, alpha, hour, lanes)

        def weight(u, v, edges):
            return min(edge_cost(v, data) for data in edges.values())

        try:
            path = nx.shortest_path(self.graph, start, end, weight=weight, method="dijkstra")
        except (nx.NetworkXNoPath, nx.NodeNotFound) as exc:
            raise RouteError("No cycling route between those points. Try moving one closer to a street.") from exc
        coordinates, length = self._trace(path, edge_cost)
        ids = set().union(*(set(self.graph.nodes[n].get("collision_ids", [])) for n in path))
        route = {"geometry": {"type": "LineString", "coordinates": coordinates},
                 "distance_m": round(length, 1), "duration_s": round(length / (14000 / 3600)),
                 "ksi_total": len(ids), "ksi_fatal": sum(self.records[i].fatal for i in ids)}
        return route, tuple(path)

    def _choose(self, start, end, hour, direct, target, score_fn):
        """Pick the shortest route whose score beats `target`; else the highest-scoring one found.

        Candidates run from the fastest route toward the safest by raising the weight on the
        collision penalty. Every candidate is scored with `score_fn`, the same score the
        cards show. The first weight that qualifies is refined by bisection so the route is
        no longer than it has to be. Speed is constant, so the fastest route is the shortest.
        """
        if target is None:
            return direct, {"target": None, "met": True, "extra_distance_m": 0.0,
                            "same_route": True, "candidates": 1}

        def qualifies(route):
            return route["safety"]["score"] > target

        found = {direct["_path"]: direct}

        def run(alpha):
            route, path = self._route_with_path(start, end, alpha, hour, lanes=False)
            if path not in found:
                route["safety"] = score_fn(route)
                found[path] = route
            return found[path]

        if not qualifies(direct):
            low = 0.0
            for alpha in CANDIDATE_ALPHAS:
                if qualifies(run(alpha)):
                    for _ in range(REFINE_STEPS):
                        middle = (low + alpha) / 2
                        if qualifies(run(middle)):
                            alpha = middle
                        else:
                            low = middle
                    break
                low = alpha
        routes = list(found.values())
        meeting = [route for route in routes if qualifies(route)]
        if meeting:
            chosen = min(meeting, key=lambda route: (route["distance_m"], -route["safety"]["score"]))
        else:
            chosen = max(routes, key=lambda route: (route["safety"]["score"], -route["distance_m"]))
        # same_route: the fastest route itself. A different route of equal length (common on
        # Toronto's grid) is not the same route, and the page must not say it is.
        return chosen, {"target": target, "met": bool(meeting),
                        "extra_distance_m": round(chosen["distance_m"] - direct["distance_m"], 1),
                        "same_route": chosen is direct, "candidates": len(routes)}

    def route(self, origin, destination, level, hour, score_fn=None):
        """The fastest route and the route chosen for the rider's style.

        `score_fn(route)` returns the safety score dict for a route; by default the
        collisions-only score. Confident riders (level 3) get the fastest route whatever its
        score; levels 1 and 2 get the shortest route scoring above TARGET_SCORES[level].
        """
        start, end = self.nearest(origin), self.nearest(destination)
        score_fn = score_fn or (lambda r: legacy_safety_score(r["ksi_total"], r["ksi_fatal"], r["distance_m"]))
        direct, direct_path = self._route_with_path(start, end, 0, hour)
        direct["safety"] = score_fn(direct)
        direct["_path"] = direct_path
        chosen, selection = self._choose(start, end, hour, direct, TARGET_SCORES[level], score_fn)
        for route in (direct, chosen):
            route.pop("_path", None)
        return {"direct": direct, "safer": chosen, "selection": selection,
                "risk_points": self.points,
                "snapped": {"origin": [self.graph.nodes[start]["y"], self.graph.nodes[start]["x"]],
                            "destination": [self.graph.nodes[end]["y"], self.graph.nodes[end]["x"]]},
                "metadata": self.metadata}
