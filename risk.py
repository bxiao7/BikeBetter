"""Collision risk per intersection, relative to how many people ride through it.

For every junction (the graph nodes that make up one intersection):

    rate = (weighted collisions + a) / (daily bicycles + a / stratum rate)

* **Weighted collisions.** Each recorded cyclist collision at the junction counts by
  severity (killed or seriously injured 3, other injury 1, property damage only 0.5),
  halves for every `half_life_years` of age, and is multiplied by `pre_lane_discount`
  if it happened before the junction's bike lane was built or upgraded: the street it
  happened on has since changed.
* **Daily bicycles.** The estimated bicycles entering the junction on an average day
  (ridership.py). Dividing by it turns a count into a rate per rider.
* **Shrinkage.** `stratum rate` is the pooled rate of similar junctions: same road class
  (the busiest street meeting there) and same bike-lane type. A stratum with few
  collisions is itself pulled toward its road class, and a road class toward the map,
  by the same formula, so laneways and paths with almost no records are not read as
  risk-free. `a` (`prior_strength`) is
  how many weighted collisions' worth of belief that average carries. A junction with
  no collisions and few riders sits at its stratum's rate rather than at zero, and one
  collision on a quiet street cannot push a junction far above it. With plenty of riders
  and collisions, the junction's own record takes over.

`relative` is the rate divided by the ridership-weighted mean rate of the whole map, so
1.0 is an average intersection crossing. It is an index for comparing places, not a
probability of injury.

Time of day: a collision within two hours of the trip's hour counts double
(`routing.time_weight`), so the pattern of risk shifts a little toward places with a
record at that time of day. The index stays relative to that hour's own map mean.

Build-time and request-time safe: no network, no heavy dependencies.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np
from scipy.spatial import cKDTree

from geo import PROJECT
from ridership import LANE_TYPES, ROAD_CLASSES, assign_junctions, edge_road_class, lane_type_as_of

MATCH_RADIUS_M = 30.0            # a collision belongs to the junction of the nearest node this close
SEVERITY_WEIGHT = {"fatal": 3.0, "major": 3.0, "injury": 1.0, "pdo": 0.5, "": 3.0}
STRATUM_STRENGTH = 5.0           # weighted collisions' worth of pull on a stratum's own rate
DEFAULT_VOLUME = 100.0           # graphs built without ridership: every junction equally busy
HOUR_WINDOW = 2                  # hours either side of the trip hour that count double


@dataclass(frozen=True)
class RiskParams:
    half_life_years: float = 6.0     # 0 = collisions never fade
    prior_strength: float = 2.0
    pre_lane_discount: float = 0.5


def node_tree(graph):
    """(nodes, KD-tree of their UTM coordinates): projected in one call, which matters at start-up."""
    nodes = list(graph)
    if not nodes:
        return nodes, None
    xs, ys = PROJECT.transform([graph.nodes[n]["x"] for n in nodes], [graph.nodes[n]["y"] for n in nodes])
    return nodes, cKDTree(np.column_stack([xs, ys]))


def project_records(collisions):
    """UTM coordinates of collisions as an (n, 2) array."""
    if not collisions:
        return np.zeros((0, 2))
    xs, ys = PROJECT.transform([record.lng for record in collisions], [record.lat for record in collisions])
    return np.column_stack([xs, ys])


def collision_junctions(graph, collisions, radius=MATCH_RADIUS_M, index=None):
    """For each collision: the junction of the nearest node within `radius`, else None.

    `index` is an optional (nodes, tree) from node_tree, to avoid building it twice.
    """
    nodes, tree = index or node_tree(graph)
    if tree is None or not collisions:
        return [None] * len(collisions)
    _, nearest = tree.query(project_records(collisions), distance_upper_bound=radius)
    return [graph.nodes[nodes[i]]["junction"] if i < len(nodes) else None for i in nearest]


def junction_profiles(graph, lane_year=None, lane_overrides=None):
    """junction -> {volume, road_class, lane_type, lane_changed}: what kind of place it is.

    Road class is the busiest street meeting there; lane type the best bike lane on any
    street meeting there as of `lane_year`; `lane_changed` the latest year that lane was
    built or upgraded (None when the City file gives no year).
    """
    if any("junction" not in data for _, data in graph.nodes(data=True)):
        assign_junctions(graph)
    profiles = {}
    for node, data in graph.nodes(data=True):
        profile = profiles.setdefault(data["junction"], {"volume": DEFAULT_VOLUME, "class_rank": len(ROAD_CLASSES) - 1,
                                                         "lane_rank": len(LANE_TYPES) - 1, "lane_changed": None,
                                                         "has_edges": False})
        if "junction_volume" in data:
            profile["volume"] = max(float(data["junction_volume"]), 1.0)
    for u, v, data in graph.edges(data=True):
        lane_rank = LANE_TYPES.index(lane_type_as_of(data, lane_year, lane_overrides))
        class_rank = ROAD_CLASSES.index(edge_road_class(data))
        years = [year for year in (data.get("lane_installed"), data.get("lane_upgraded"))
                 if year is not None and (lane_year is None or year <= lane_year)]
        for node in (u, v):
            profile = profiles[graph.nodes[node]["junction"]]
            if not profile["has_edges"]:
                profile["class_rank"], profile["has_edges"] = class_rank, True
            profile["class_rank"] = min(profile["class_rank"], class_rank)
            if lane_rank < profile["lane_rank"]:
                profile["lane_rank"], profile["lane_changed"] = lane_rank, None
            if lane_rank == profile["lane_rank"] and lane_rank < len(LANE_TYPES) - 1 and years:
                profile["lane_changed"] = max(profile["lane_changed"] or 0, max(years))
    for profile in profiles.values():
        profile["road_class"] = ROAD_CLASSES[profile.pop("class_rank")]
        profile["lane_type"] = LANE_TYPES[profile.pop("lane_rank")]
        profile.pop("has_edges")
    return profiles


def collision_weight(record, as_of_year, lane_changed, params):
    """How much one collision counts: severity x age decay x the before-the-lane discount."""
    weight = SEVERITY_WEIGHT.get(record.severity, 1.0)
    age = max(0, as_of_year - record.year)
    if params.half_life_years:
        weight *= 0.5 ** (age / params.half_life_years)
    if lane_changed is not None and record.year < lane_changed:
        weight *= params.pre_lane_discount
    return weight


class RiskModel:
    """Shrunk collision rate per junction, relative to the map mean. See the module docstring.

    `collisions` should already be limited to the years the model may see. `as_of_year`
    (default: the latest collision year) is "now" for the age decay; `lane_year` is the
    year whose bike lanes apply (None = today's); `lane_overrides` treats named corridors
    as having a different lane (ridership.lane_type_as_of).
    """

    def __init__(self, graph, collisions, as_of_year=None, params=RiskParams(), lane_year=None,
                 lane_overrides=None, index=None):
        collisions = list(collisions)
        self.params = params
        self.as_of_year = as_of_year if as_of_year is not None else max((r.year for r in collisions), default=0)
        self.profiles = junction_profiles(graph, lane_year, lane_overrides)
        self.junctions = list(self.profiles)
        self.index = {junction: i for i, junction in enumerate(self.junctions)}
        count = len(self.junctions)
        self.volume = np.array([self.profiles[j]["volume"] for j in self.junctions], dtype=float)
        road = np.array([ROAD_CLASSES.index(self.profiles[j]["road_class"]) for j in self.junctions], dtype=int)
        lane = np.array([LANE_TYPES.index(self.profiles[j]["lane_type"]) for j in self.junctions], dtype=int)
        self._road, self._cell = road, road * len(LANE_TYPES) + lane
        # Weighted collisions by the hour they happened (column 24: hour unknown).
        self.by_hour = np.zeros((count, 25))
        self.matched = 0
        for record, junction in zip(collisions, collision_junctions(graph, collisions, index=index)):
            if junction is None:
                continue
            self.matched += 1
            weight = collision_weight(record, self.as_of_year, self.profiles[junction]["lane_changed"], params)
            self.by_hour[self.index[junction], record.hour if record.hour is not None else 24] += weight
        hours = np.arange(24)
        gap = np.abs(hours[:, None] - hours[None, :])
        self._near = (np.minimum(gap, 24 - gap) <= HOUR_WINDOW).astype(float)     # [collision hour, trip hour]
        self._cell_volume = np.bincount(self._cell, weights=self.volume, minlength=len(ROAD_CLASSES) * len(LANE_TYPES))
        self._class_volume = np.bincount(road, weights=self.volume, minlength=len(ROAD_CLASSES))
        self._cache = {}

    def weighted(self, hour=None):
        """Weighted collisions per junction; with `hour`, those within two hours count double."""
        total = self.by_hour.sum(axis=1)
        return total if hour is None else total + self.by_hour[:, :24] @ self._near[:, hour]

    def _shrunk(self, weighted, volume, toward):
        """(collisions + A) / (riders + A / toward): a group's rate, pulled toward `toward`."""
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(toward > 0, (weighted + STRATUM_STRENGTH) / (volume + STRATUM_STRENGTH / toward), 0.0)

    def _rates(self, hour):
        """(rate, map mean rate, stratum rate) per junction for a trip hour.

        The same shrinkage runs at three levels: a road class toward the map mean, a (road
        class, lane type) cell toward its road class, a junction toward its cell.
        """
        if hour not in self._cache:
            weighted = self.weighted(hour)
            volume_total = self.volume.sum()
            mean = float(weighted.sum() / volume_total) if volume_total else 0.0
            by_class = np.bincount(self._road, weights=weighted, minlength=len(self._class_volume))
            class_rate = self._shrunk(by_class, self._class_volume, np.full(len(by_class), mean))
            by_cell = np.bincount(self._cell, weights=weighted, minlength=len(self._cell_volume))
            cell_rate = self._shrunk(by_cell, self._cell_volume, np.repeat(class_rate, len(LANE_TYPES)))
            prior = cell_rate[self._cell]
            a = self.params.prior_strength
            with np.errstate(divide="ignore", invalid="ignore"):
                rate = np.where(prior > 0, (weighted + a) / (self.volume + a / prior), 0.0)
            self._cache[hour] = (np.nan_to_num(rate), mean, prior)
        return self._cache[hour]

    def rate(self, hour=None):
        return self._rates(hour)[0]

    def mean_rate(self, hour=None):
        return self._rates(hour)[1]

    def relative(self, hour=None):
        """Array over self.junctions: rate / map mean rate (1.0 = an average crossing)."""
        rate, mean, _ = self._rates(hour)
        return rate / mean if mean else np.zeros_like(rate)

    def relative_by_junction(self, hour=None):
        return dict(zip(self.junctions, self.relative(hour).tolist()))

    def strata(self):
        """Each (road class, lane type): its junctions, collisions, and the rate its junctions
        are shrunk toward, relative to the map mean. For the methods page."""
        weighted, (_, mean, prior) = self.weighted(), self._rates(None)
        rows = {}
        for road_index, road in enumerate(ROAD_CLASSES):
            for lane_index, lane in enumerate(LANE_TYPES):
                mask = self._cell == road_index * len(LANE_TYPES) + lane_index
                if mask.any():
                    rows[f"{road}/{lane}"] = {
                        "junctions": int(mask.sum()), "weighted_collisions": round(float(weighted[mask].sum()), 1),
                        "relative_rate": round(float(prior[mask][0] / mean), 3) if mean else None}
        return rows

    def summary(self):
        return {"params": asdict(self.params), "as_of_year": self.as_of_year, "junctions": len(self.junctions),
                "collisions_on_a_junction": self.matched, "strata": self.strata()}
