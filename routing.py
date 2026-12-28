"""Collision parsing and deterministic routing on the local street graph. No network access.

The route model (`ridership-risk-v4`)
-------------------------------------
Every route minimises

    cost = sum over streets of  length x lane factor
         + sum over intersections entered of  risk_m x relative risk

* `relative risk` is the intersection's recorded cyclist collisions per rider, shrunk
  toward similar intersections, 1.0 being the map average (risk.py).
* `lane factor` makes a metre on a bike lane count as less than a metre without one.
* `risk_m` is how many metres of extra riding one average intersection crossing is worth.

The fastest route has no lane factor and no risk term. Each riding style sets how hard
the other two pull, and how much longer than the fastest route the result may be: if
the best-cost route is over the limit, the lane and risk terms are scaled back until it
fits. Confident riders always get the fastest route.
"""
from __future__ import annotations

import csv
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import networkx as nx
import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra
from scipy.spatial import cKDTree

from geo import PROJECT
from ridership import LANE_TYPES, lane_type_as_of
from risk import MATCH_RADIUS_M, RiskModel, RiskParams
from scoring import MIN_DISTANCE_KM, safety_score

CENTER = (43.6629, -79.3957)
SELECTION_VERSION = "ridership-risk-v4"
RISK_PARAMS = RiskParams()


@dataclass(frozen=True)
class Style:
    """How one riding style trades distance for bike lanes and fewer recorded collisions."""
    name: str
    risk_m: float                      # metres one average intersection crossing is worth
    lane_factor: dict = field(default_factory=dict)   # lane type -> multiplier on length
    max_detour: float = 0.0            # how much longer than the fastest route, as a share


# The request's `level` -> style. None = always the fastest route.
# Chosen on pre-cutoff validation years only (see README, "Choosing the parameters"):
# past these values the recorded-collision rate barely improves and detours keep growing.
STYLES = {
    1: Style("Beginner", risk_m=20.0, lane_factor={"protected": 0.6, "painted": 0.8}, max_detour=0.25),
    2: Style("Intermediate", risk_m=7.0, lane_factor={"protected": 0.8, "painted": 0.9}, max_detour=0.10),
    3: None,
}
# A short trip may always go this much further than the fastest route: a quarter more of
# 400 m is not enough to go round one block.
MIN_DETOUR_ALLOWANCE_M = 150.0
CAP_SEARCH_STEPS = 5               # bisection steps when a route is over its detour limit
# Bike parking near the destination (the yellow leg). A destination with a spot within
# PARKING_AT_DESTINATION_M of the pin needs no separate path. Otherwise the nearest spot by
# riding distance within PARKING_SEARCH_M wins. A spot joins the street network only if a
# street node lies within PARKING_SNAP_M; the last stretch is a straight connector.
PARKING_AT_DESTINATION_M = 30.0
PARKING_SEARCH_M = 1500.0
PARKING_SNAP_M = 90.0
SPEED_MPS = 14000 / 3600


@dataclass(frozen=True)
class Collision:
    id: str
    lat: float
    lng: float
    year: int
    hour: int | None
    fatal: bool
    injury: str = ""
    impact: str = ""
    light: str = ""
    visibility: str = ""
    road_class: str = ""
    # All-severity fields (collisions.py). KSI-only records keep the defaults.
    severity: str = ""       # fatal | major | injury | pdo ("" = a KSI record from an older build)
    source: str = "ksi"      # ksi | tps | both: which official dataset(s) hold the record
    date: str = ""           # ISO date, used only to match the two sources at build time

    @property
    def ksi(self):
        """In the City's killed-or-seriously-injured dataset (alone or matched to a police record)."""
        return self.source != "tps"

    def public(self):
        severity = "fatal" if self.fatal else "serious" if self.ksi else self.severity
        return {"lat": self.lat, "lng": self.lng, "year": self.year, "severity": severity}


def parse_hour(value):
    value = str(value or "").strip()
    try:
        if ":" in value:
            hour, minute = (int(x) for x in value.split(":")[:2])
        else:
            number = float(value)
            if not number.is_integer():
                return None
            hour, minute = divmod(int(number), 100)
        return hour if 0 <= hour <= 23 and 0 <= minute <= 59 else None
    except (ValueError, OverflowError):
        return None


def load_collisions(path: Path):
    """Group person rows before filtering so flags/severity cannot be lost."""
    groups = {}
    row_count = 0
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        fields = {x.lower() for x in reader.fieldnames or []}
        if not fields.intersection({"accnum", "collision_id"}) or "cyclist" not in fields:
            raise ValueError("KSI CSV needs ACCNUM/collision_id and CYCLIST/cyclist columns")
        for raw in reader:
            row_count += 1
            row = {k.lower(): (v or "").strip() for k, v in raw.items() if k}
            identifier = row.get("collision_id") or row.get("accnum")
            if not identifier:
                continue
            group = groups.setdefault(identifier, {"cyclist": False, "fatal": False, "row": {}})
            group["cyclist"] |= row.get("cyclist", "").lower() in {"yes", "true", "1"}
            group["fatal"] |= row.get("acclass", "").lower() in {"fatal", "fatal injury"}
            for key, value in row.items():
                if value and not group["row"].get(key):
                    group["row"][key] = value
    records = []
    invalid = 0
    for identifier, group in groups.items():
        if not group["cyclist"]:
            continue
        row = group["row"]
        try:
            lat, lng = float(row["latitude"]), float(row["longitude"])
            if not (math.isfinite(lat) and math.isfinite(lng) and 43 < lat < 45 and -81 < lng < -78):
                raise ValueError("Invalid Toronto coordinates")
            date_value = row.get("accdate") or row.get("date", "")
            date = datetime.fromisoformat(date_value.replace("Z", "+00:00"))
            hour = parse_hour(row["time"]) if "time" in row else (
                date.hour if "accdate" in row and ("T" in date_value or " " in date_value) else None)
            records.append(Collision(identifier, lat, lng, date.year, hour, group["fatal"],
                                     row.get("injury", ""), row.get("impactype", ""),
                                     row.get("light", ""), row.get("visibility", row.get("visible", "")),
                                     row.get("road_class", ""),
                                     severity="fatal" if group["fatal"] else "major",
                                     source="ksi", date=date.date().isoformat()))
        except (KeyError, ValueError, OverflowError):
            invalid += 1
    records.sort(key=lambda item: item.id)
    return records, {"person_rows": row_count, "unique_collisions": len(groups),
                     "cyclist_collisions": len(records), "invalid_cyclist_records": invalid}


def time_weight(record_hour: int | None, hour: int):
    if record_hour is None:
        return 1.0
    delta = abs(record_hour - hour)
    return 2.0 if min(delta, 24 - delta) <= 2 else 1.0


def attach_collisions(graph, records, radius=30):
    nodes = list(graph)
    tree = cKDTree([PROJECT.transform(graph.nodes[n]["x"], graph.nodes[n]["y"]) for n in nodes])
    for node in nodes:
        graph.nodes[node]["collision_ids"] = []
    matched = set()
    for record in records:
        nearby = tree.query_ball_point(PROJECT.transform(record.lng, record.lat), radius)
        for index in nearby:
            graph.nodes[nodes[index]]["collision_ids"].append(record.id)
            matched.add(record.id)
    return len(matched)


class RouteError(ValueError):
    pass


class Router:
    """Fastest route and riding-style route on one graph.

    `records` are the collisions the model may see. `as_of_year` is "now" for the age
    decay and `lane_year` the year whose bike lanes apply (both None in production; the
    backtest sets them to its cutoff). `lane_overrides` ({"bloor": "none"}) switches a
    named corridor's lanes for a with/without comparison; build a second Router for the
    other case. The graph is never modified.
    """

    def __init__(self, graph, records, metadata=None, parking=None, params=RISK_PARAMS, styles=None,
                 as_of_year=None, lane_year=None, lane_overrides=None):
        self.graph = graph
        records = list(records)
        self.records = {r.id: r for r in records}
        self.metadata = dict(metadata or {})
        self.styles = styles or STYLES
        self.nodes = list(graph)
        self.node_index = {node: i for i, node in enumerate(self.nodes)}
        points = [PROJECT.transform(graph.nodes[n]["x"], graph.nodes[n]["y"]) for n in self.nodes]
        self.tree = cKDTree(points) if points else None
        self.model = RiskModel(graph, records, as_of_year, params, lane_year, lane_overrides)
        self._index_edges(lane_year, lane_overrides)
        self._index_collisions(records)
        self.metadata["routing_model"] = {
            "version": SELECTION_VERSION, "risk": asdict(params),
            "styles": {str(level): (None if style is None else
                                    {"name": style.name, "risk_m": style.risk_m, "lane_factor": style.lane_factor,
                                     "max_detour": style.max_detour}) for level, style in self.styles.items()},
            "typical_risk_per_km": round(self.typical_risk_per_km, 3),
            "lane_overrides": dict(lane_overrides or {})}
        self.points = [record.public() for record in records if record.ksi]
        self._index_parking(parking)

    # ------------------------------------------------------------------ indexing

    def _index_edges(self, lane_year, lane_overrides):
        """Flat arrays for every edge, grouped so parallel edges share one graph entry."""
        graph, model = self.graph, self.model
        rows = []
        for u, v, key, data in graph.edges(keys=True, data=True):
            ju, jv = graph.nodes[u]["junction"], graph.nodes[v]["junction"]
            rows.append((self.node_index[u], self.node_index[v], key, float(data["length"]),
                         LANE_TYPES.index(lane_type_as_of(data, lane_year, lane_overrides)),
                         model.index[jv] if ju != jv else -1, float(data.get("bike_volume", 1.0))))
        rows.sort(key=lambda row: (row[0], row[1]))
        self.edge_u = np.array([row[0] for row in rows], dtype=np.int32)
        self.edge_v = np.array([row[1] for row in rows], dtype=np.int32)
        self.edge_key = [row[2] for row in rows]
        self.edge_length = np.array([row[3] for row in rows], dtype=float)
        self.edge_lane = np.array([row[4] for row in rows], dtype=np.int8)
        self.edge_enters = np.array([row[5] for row in rows], dtype=np.int64)
        count = len(self.nodes)
        if rows:
            pair = self.edge_u.astype(np.int64) * count + self.edge_v
            first = np.concatenate(([True], pair[1:] != pair[:-1]))
        else:
            first = np.zeros(0, dtype=bool)
        self.group_start = np.flatnonzero(first)
        self.group_of = {(int(self.edge_u[i]), int(self.edge_v[i])): g for g, i in enumerate(self.group_start)}
        self._group_end = np.append(self.group_start[1:], len(rows))
        self._indices = self.edge_v[self.group_start]
        self._indptr = np.searchsorted(self.edge_u[self.group_start], np.arange(count + 1)).astype(np.int32)
        self._edge_risk = {}
        # What a rider typically meets: relative risk per km, weighted by where people ride.
        volume = np.array([row[6] for row in rows], dtype=float)
        ridden_km = float((volume * self.edge_length).sum()) / 1000.0
        self.typical_risk_per_km = (float((volume * self.edge_risk(None)).sum()) / ridden_km) if ridden_km else 0.0

    def _index_collisions(self, records):
        """Node -> collisions within 30 m, for the counts shown on a route."""
        self.node_collisions = {}
        if self.tree is None:
            return
        for record in records:
            for index in self.tree.query_ball_point(PROJECT.transform(record.lng, record.lat), MATCH_RADIUS_M):
                self.node_collisions.setdefault(index, []).append(record.id)

    def _index_parking(self, parking):
        """Keep every spot for the at-destination check, and attach each to its nearest street node."""
        self.parking = list(parking or [])
        self.parking_enabled = bool(self.parking)
        self.parking_tree = None
        self._spots_by_node = {}
        if not self.parking:
            return
        xs, ys = PROJECT.transform([s["lng"] for s in self.parking], [s["lat"] for s in self.parking])
        points = list(zip(xs, ys))
        self.parking_tree = cKDTree(points)
        distances, indexes = self.tree.query(points, distance_upper_bound=PARKING_SNAP_M)
        for spot_index, (metres, node_index) in enumerate(zip(distances, indexes)):
            if node_index < len(self.nodes):
                self._spots_by_node.setdefault(self.nodes[node_index], []).append((spot_index, float(metres)))

    # ------------------------------------------------------------------ costs and search

    def edge_risk(self, hour):
        """Per edge: the relative risk of the junction it enters (0 inside one junction)."""
        if hour not in self._edge_risk:
            relative = self.model.relative(hour)
            self._edge_risk[hour] = np.where(self.edge_enters >= 0, relative[self.edge_enters], 0.0) \
                if len(relative) else np.zeros(len(self.edge_length))
        return self._edge_risk[hour]

    def edge_costs(self, style, hour, strength=1.0):
        """Cost of every edge for a riding style. `strength` 0 is pure distance, 1 the full style."""
        if style is None or strength <= 0:
            return self.edge_length
        factors = np.array([style.lane_factor.get(lane, 1.0) for lane in LANE_TYPES])
        lane = 1.0 + strength * (factors[self.edge_lane] - 1.0)
        return self.edge_length * lane + strength * style.risk_m * self.edge_risk(hour)

    def nearest(self, coordinate):
        if self.tree is None:
            raise RouteError("Choose points inside the downtown coverage area, closer to a street.")
        distance, index = self.tree.query(PROJECT.transform(coordinate[1], coordinate[0]))
        if distance > 250:
            raise RouteError("Choose points inside the downtown coverage area, closer to a street.")
        return self.nodes[index]

    def _search(self, start, end, costs):
        """Cheapest path between two nodes as a list of edge indexes (cheapest parallel edge)."""
        source, target = self.node_index[start], self.node_index[end]
        if source == target:
            return []
        if not len(self.group_start):
            raise RouteError("No cycling route between those points. Try moving one closer to a street.")
        grouped = np.maximum(np.minimum.reduceat(costs, self.group_start), 1e-9)
        matrix = csr_matrix((grouped, self._indices, self._indptr), shape=(len(self.nodes),) * 2)
        _, before = dijkstra(matrix, directed=True, indices=source, return_predecessors=True)
        if before[target] < 0:
            raise RouteError("No cycling route between those points. Try moving one closer to a street.")
        edges, node = [], target
        while node != source:
            previous = int(before[node])
            group = self.group_of[(previous, int(node))]
            low, high = self.group_start[group], self._group_end[group]
            edges.append(int(low + np.argmin(costs[low:high])))
            node = previous
        edges.reverse()
        return edges

    def _trace(self, path, edge_cost):
        """Coordinates and length of a node path, using the cheapest of any parallel edges."""
        coordinates = []
        length = 0.0
        for u, v in zip(path, path[1:]):
            data = min(self.graph[u][v].values(), key=lambda d: edge_cost(v, d))
            length += data["length"]
            coordinates = self._extend(coordinates, u, v, data)
        if not coordinates:
            node = self.graph.nodes[path[0]]
            coordinates = [(node["x"], node["y"])] * 2
        return coordinates, length

    def _extend(self, coordinates, u, v, data):
        source = (self.graph.nodes[u]["x"], self.graph.nodes[u]["y"])
        target = (self.graph.nodes[v]["x"], self.graph.nodes[v]["y"])
        segment = list(data["geometry"].coords) if data.get("geometry") is not None else [source, target]
        if math.dist(segment[-1], source) < math.dist(segment[0], source):
            segment.reverse()
        coordinates.extend(segment if not coordinates else segment[1:])
        return coordinates

    def describe(self, start, edges, hour):
        """A route dict for a list of edge indexes leaving `start`."""
        coordinates = []
        for index in edges:
            u, v = self.nodes[self.edge_u[index]], self.nodes[self.edge_v[index]]
            coordinates = self._extend(coordinates, u, v, self.graph[u][v][self.edge_key[index]])
        if not coordinates:
            node = self.graph.nodes[start]
            coordinates = [(node["x"], node["y"])] * 2
        chosen = np.array(edges, dtype=int)
        length = float(self.edge_length[chosen].sum())
        lanes = self.edge_lane[chosen]
        shares = {name: (float(self.edge_length[chosen][lanes == code].sum()) / length if length else 0.0)
                  for code, name in enumerate(LANE_TYPES) if name != "none"}
        relative = float(self.edge_risk(hour)[chosen].sum())
        per_km = relative / max(length / 1000.0, MIN_DISTANCE_KM)
        ratio = per_km / self.typical_risk_per_km if self.typical_risk_per_km else 0.0
        nodes = [self.node_index[start], *(int(self.edge_v[index]) for index in edges)]
        ids = {i for node in nodes for i in self.node_collisions.get(node, ())}
        ksi = [i for i in ids if self.records[i].ksi]
        return {"geometry": {"type": "LineString", "coordinates": coordinates},
                "distance_m": round(length, 1), "duration_s": round(length / SPEED_MPS),
                "collisions_total": len(ids), "ksi_total": len(ksi),
                "ksi_fatal": sum(self.records[i].fatal for i in ksi),
                "lane_share": {name: round(share, 3) for name, share in shares.items()},
                "risk": {"relative": round(relative, 2), "per_km": round(per_km, 2), "ratio": round(ratio, 3)}}

    def _parking(self, end, destination):
        """The bike parking to use at the destination, or None when there is no parking data.

        Independent of riding style and hour: it never changes the blue routes. A spot within
        PARKING_AT_DESTINATION_M of the pin means no separate path. Otherwise the nearest spot
        by riding distance from the destination's street node, with the path to it.
        """
        if not self.parking_enabled:
            return None
        pin = PROJECT.transform(destination[1], destination[0])
        metres, index = self.parking_tree.query(pin, distance_upper_bound=PARKING_AT_DESTINATION_M)
        if index < len(self.parking):
            return {"at_destination": True, "spot": dict(self.parking[index]),
                    "distance_m": round(float(metres), 1), "duration_s": round(metres / SPEED_MPS),
                    "geometry": None}

        def length(u, v, edges):
            return min(float(data["length"]) for data in edges.values())

        reach, paths = nx.single_source_dijkstra(self.graph, end, cutoff=PARKING_SEARCH_M, weight=length)
        best = None
        for node, ridden in reach.items():
            for spot_index, connector in self._spots_by_node.get(node, ()):
                total = ridden + connector
                if total <= PARKING_SEARCH_M and (best is None or (total, spot_index) < best[:2]):
                    best = (total, spot_index, node)
        if best is None:
            return {"at_destination": False, "spot": None, "distance_m": None,
                    "duration_s": None, "geometry": None}
        total, spot_index, node = best
        spot = self.parking[spot_index]
        coordinates, _ = self._trace(paths[node], lambda v, data: float(data["length"]))
        line = []
        for point in [*coordinates, (spot["lng"], spot["lat"])]:
            if not line or list(point) != line[-1]:
                line.append(list(point))
        return {"at_destination": False, "spot": dict(spot), "distance_m": round(total, 1),
                "duration_s": round(total / SPEED_MPS),
                "geometry": {"type": "LineString", "coordinates": line}}

    # ------------------------------------------------------------------ the two routes

    def detour_limit(self, style, fastest_m):
        """The longest a styled route may be, in metres."""
        return fastest_m + max(style.max_detour * fastest_m, MIN_DETOUR_ALLOWANCE_M)

    def _styled(self, start, end, style, hour, fastest_m):
        """The style's best-cost route, scaled back until it fits the detour limit.

        Returns (edge indexes, capped, searches). Bisection on the strength of the lane and
        risk terms: 0 is the fastest route, which always fits.
        """
        limit = self.detour_limit(style, fastest_m) + 0.05
        length = lambda found: float(self.edge_length[found].sum()) if found else 0.0
        best = self._search(start, end, self.edge_costs(style, hour))
        searches = 1
        if length(best) <= limit:
            return best, False, searches
        low, high, best = 0.0, 1.0, None
        for _ in range(CAP_SEARCH_STEPS):
            middle = (low + high) / 2
            found = self._search(start, end, self.edge_costs(style, hour, middle))
            searches += 1
            if length(found) <= limit:
                low, best = middle, found
            else:
                high = middle
        return best, True, searches

    def choose(self, start, end, level, hour, score_fn=None):
        """The fastest and the styled route between two nodes, as edge lists and route dicts.

        Returns (fastest edges, chosen edges, fastest route, chosen route, selection). A
        styled route that scores below the fastest one is dropped in favour of the fastest:
        nobody is sent further for a lower score.
        """
        score_fn = score_fn or default_score
        style = self.styles[level]
        fastest_edges = self._search(start, end, self.edge_length)
        direct = self.describe(start, fastest_edges, hour)
        direct["safety"] = score_fn(direct)
        chosen, chosen_edges, capped, kept_fastest, searches = direct, fastest_edges, False, False, 1
        if style is not None and fastest_edges:
            styled_edges, capped, extra = self._styled(start, end, style, hour, direct["distance_m"])
            searches += extra
            if styled_edges is not None and styled_edges != fastest_edges:
                candidate = self.describe(start, styled_edges, hour)
                candidate["safety"] = score_fn(candidate)
                if candidate["safety"]["score"] >= direct["safety"]["score"]:
                    chosen, chosen_edges = candidate, styled_edges
                else:
                    kept_fastest = True
        extra_m = round(chosen["distance_m"] - direct["distance_m"], 1)
        selection = {
            "style": None if style is None else style.name,
            # same_route: the fastest route itself. A different route of equal length (common on
            # Toronto's grid) is not the same route, and the page must not say it is.
            "same_route": chosen is direct,
            "extra_distance_m": extra_m,
            "extra_distance_pct": round(100 * extra_m / direct["distance_m"], 1) if direct["distance_m"] else 0.0,
            "detour_limit_pct": None if style is None else round(100 * style.max_detour),
            "capped": capped, "kept_fastest": kept_fastest, "searches": searches}
        return fastest_edges, chosen_edges, direct, chosen, selection

    def route(self, origin, destination, level, hour, score_fn=None):
        """The fastest route and the route chosen for the rider's style.

        `score_fn(route)` returns the score dict for a route; by default the score without
        live traffic.
        """
        start, end = self.nearest(origin), self.nearest(destination)
        _, _, direct, chosen, selection = self.choose(start, end, level, hour, score_fn)
        return {"direct": direct, "safer": chosen, "selection": selection,
                "parking": self._parking(end, destination),
                "risk_points": self.points,
                "snapped": {"origin": [self.graph.nodes[start]["y"], self.graph.nodes[start]["x"]],
                            "destination": [self.graph.nodes[end]["y"], self.graph.nodes[end]["x"]]},
                "metadata": self.metadata}


def default_score(route):
    return safety_score(route["risk"]["ratio"], route["lane_share"].get("protected", 0.0),
                        route["lane_share"].get("painted", 0.0))


def serialize_records(records):
    return [asdict(record) for record in records]
