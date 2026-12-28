"""Estimated daily bicycle volume for every street segment. Build-time only, no network.

Toronto counts bicycles in two ways, and neither covers the whole map:

* **Turning movement counts** (TMC): one day at one intersection, 8 or 14 hours long, with
  the bicycles entering from each approach (north, east, south, west). Thousands of sites,
  but each is a snapshot of one day.
* **Permanent counters**: about 30 places, every day of the year, bike lanes only.

How a count becomes a volume
----------------------------
1. A short count is scaled to a whole average day: divided by the share of a day's cycling
   that falls inside its counting hours, by its month's seasonal factor, and by its
   day-of-week factor. All three come from the permanent counters.
2. Counts from different years are put on one footing with a citywide year-over-year level,
   and the older 8-hour manual counts with the newer 14-hour video counts, both fitted on
   intersections that were counted more than once (`fit_levels`).
3. A site's volume is the median of its scaled counts. A street leg's two-way volume is
   twice the bicycles that entered the intersection from it (once, on a one-way street).

Where there is no count
-----------------------
The map is divided into junctions (graph nodes within 25 m of each other) and the segments
between neighbouring junctions. A segment with no count takes, in order:

* ``same_street``: the distance-weighted average of counted segments on the same named
  street within 750 m;
* ``class``: the median for its road class and bike-lane type, nudged by how counted
  segments within 800 m compare with their own class medians.

Every segment says which it is (``measured``, ``same_street``, ``class``). Estimates are
rough: `cross_validate` hides each counted site in turn and reports how far off they are.
"""
from __future__ import annotations

import csv
import math
import statistics
from collections import Counter, defaultdict
from datetime import date

from scipy.spatial import cKDTree

from geo import PROJECT

# TMC counting hours by `count_duration` (checked against the raw 15-minute rows).
TMC_WINDOWS = {
    "8R": ((7.5, 9.5), (10, 12), (13, 15), (16, 18)),
    "8S": ((7.5, 9.5), (10, 11), (12, 13.5), (14.25, 15.75), (16, 18)),
    "14": ((6, 20),),
}
FIRST_COUNT_YEAR = 2010           # earlier counts rarely recorded bicycles
BIKES_ALWAYS_COUNTED_FROM = 2014  # before this, a zero usually means "bicycles not counted"
JUNCTION_RADIUS_M = 25.0
SITE_MATCH_M = 30.0               # a count site belongs to the junction of a node this close
COUNTER_MATCH_M = 40.0
LEG_PROBE_M = 40.0                # how far along a leg its compass bearing is read
LEG_TOLERANCE_DEG = 45.0
SAME_STREET_M = 750.0
NEARBY_M = 800.0
NEARBY_SHRINK = 2.0               # local adjustment = n / (n + this) of the observed ratio
MIN_CLASS_SAMPLES = 8             # a (road class, lane type) cell needs this many counts
MIN_COUNTER_COMPARISONS = 5       # counter-vs-intersection pairs needed before rescaling counters
VOLUME_FLOOR = 1.0                # bicycles per day; keeps logs and rates finite
COMPASS = {"n": 0.0, "e": 90.0, "s": 180.0, "w": 270.0}

ROAD_CLASSES = ("major", "minor", "collector", "local", "service", "path")
_HIGHWAY_CLASS = {
    "motorway": "major", "trunk": "major", "primary": "major", "primary_link": "major",
    "trunk_link": "major", "motorway_link": "major",
    "secondary": "minor", "secondary_link": "minor",
    "tertiary": "collector", "tertiary_link": "collector",
    "residential": "local", "unclassified": "local", "living_street": "local", "road": "local",
    "service": "service", "track": "service",
    "cycleway": "path", "path": "path", "pedestrian": "path", "footway": "path",
    "bridleway": "path", "steps": "path",
}
LANE_TYPES = ("protected", "painted", "none")


def road_class(highway):
    """OSM `highway` tag (or list of tags) -> one of ROAD_CLASSES; the busiest class wins."""
    values = highway if isinstance(highway, (list, tuple)) else [highway]
    ranks = [ROAD_CLASSES.index(_HIGHWAY_CLASS.get(str(value), "local")) for value in values]
    return ROAD_CLASSES[min(ranks)] if ranks else "local"


def edge_road_class(data):
    """An edge's road class: stored by the build (`road_class`), else from its OSM tag."""
    return data.get("road_class") or road_class(data.get("highway"))


# Corridors whose bike lanes can be switched for a with/without comparison, by the street
# names OpenStreetMap gives their edges. Add a corridor here to make it overridable.
CORRIDORS = {
    "bloor": ("Bloor Street West", "Bloor Street East"),
    "yonge": ("Yonge Street",),
    "university": ("University Avenue", "Queen's Park Crescent East", "Queen's Park Crescent West",
                   "Queen's Park"),
}


def corridor_of(data):
    """The CORRIDORS key an edge belongs to, by street name, or None."""
    name = data.get("name")
    names = name if isinstance(name, (list, tuple)) else [name]
    for key, streets in CORRIDORS.items():
        if any(street in streets for street in names):
            return key
    return None


def lane_type_as_of(data, year=None, overrides=None):
    """An edge's bike-lane type in `year` (None = today): protected, painted, or none.

    Uses the City's install and upgrade years. A lane upgraded after `year` is taken to
    have been a painted lane before the upgrade (the City file records only today's type).
    A lane removed since (lane_corrections.json) still counts in the years before its
    removal. Trails count as protected.

    `overrides` ({corridor: lane type}, e.g. {"bloor": "none"}) replaces the lane type on a
    whole named corridor, for comparing routes with and without its lanes. It changes the
    lane only: the ridership estimate still reflects the street as counted.
    """
    if overrides:
        corridor = corridor_of(data)
        if corridor in overrides:
            return overrides[corridor]
    lane = data.get("lane_type")
    if lane is None:                       # graphs from before lane types: only the multiplier
        multiplier = float(data.get("lane_multiplier", 1.0))
        lane = "protected" if multiplier <= 0.55 else "painted" if multiplier < 1.0 else "none"
    removed = data.get("lane_removed")     # a lane_corrections.json entry: the lane was there before
    if removed is not None and year is not None and year < removed:
        lane = data.get("lane_was", lane)
    if lane == "none" or year is None:
        return lane
    installed, upgraded = data.get("lane_installed"), data.get("lane_upgraded")
    if installed is not None and installed > year:
        return "none"
    if lane == "protected" and upgraded is not None and upgraded > year and not data.get("lane_trail"):
        return "painted"
    return lane


# --------------------------------------------------------------------------- temporal factors

def _read(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def _window_share(profile, windows):
    """Share of a day's volume inside `windows`, from a 96-bin (15-minute) daily profile."""
    return sum(profile[b] for b in range(96)
               if any(start <= b / 4 and (b + 1) / 4 <= end for start, end in windows))


def temporal_factors(daily_rows, bin_rows):
    """Hour-window shares, month factors, and day-of-week factors from the permanent counters.

    * window share: bicycles inside the TMC counting hours / bicycles all day, pooled over
      every complete counter-day in the 15-minute file;
    * month factor: a month's mean daily volume / that counter-year's mean of monthly means,
      median over counter-years with all 12 months;
    * day-of-week factor: a weekday's mean / the counter-month's mean, median over
      counter-months.

    Days with a zero total are detector faults or blocked lanes and are left out.
    """
    profile = [0.0] * 96
    days = defaultdict(list)
    for row in bin_rows:
        stamp = row["datetime_bin"]
        days[(row["location_dir_id"], stamp[:10])].append((int(stamp[11:13]) * 4 + int(stamp[14:16]) // 15,
                                                           float(row["bin_volume"] or 0)))
    complete_days = 0
    for bins in days.values():
        if len(bins) != 96 or sum(volume for _, volume in bins) <= 0:
            continue
        complete_days += 1
        for index, volume in bins:
            profile[index] += volume
    total = sum(profile)
    if not total:
        raise ValueError("No complete counter-days in the 15-minute file.")
    profile = [value / total for value in profile]
    shares = {name: _window_share(profile, windows) for name, windows in TMC_WINDOWS.items()}

    by_month = defaultdict(list)       # (counter, year, month) -> daily volumes
    for row in daily_rows:
        volume = float(row["daily_volume"] or 0)
        if volume <= 0:
            continue
        day = date.fromisoformat(row["dt"][:10])
        by_month[(row["location_dir_id"], day.year, day.month)].append((day.weekday(), volume))
    month_ratios, dow_ratios = defaultdict(list), defaultdict(list)
    counter_years = defaultdict(dict)
    for (counter, year, month), values in by_month.items():
        if len(values) < 20:
            continue
        mean = statistics.fmean(volume for _, volume in values)
        counter_years[(counter, year)][month] = mean
        by_dow = defaultdict(list)
        for weekday, volume in values:
            by_dow[weekday].append(volume)
        if len(by_dow) == 7:
            for weekday, volumes in by_dow.items():
                dow_ratios[weekday].append(statistics.fmean(volumes) / mean)
    for months in counter_years.values():
        if len(months) == 12:
            year_mean = statistics.fmean(months.values())
            for month, mean in months.items():
                month_ratios[month].append(mean / year_mean)
    if len(month_ratios) != 12 or len(dow_ratios) != 7:
        raise ValueError("Permanent counters do not cover every month and weekday.")
    return {"window_share": shares,
            "month": {month: statistics.median(values) for month, values in sorted(month_ratios.items())},
            "weekday": {day: statistics.median(values) for day, values in sorted(dow_ratios.items())},
            "counter_days": complete_days,
            "counter_years": sum(len(months) == 12 for months in counter_years.values())}


# --------------------------------------------------------------------------- count observations

def _int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def tmc_observations(rows, factors, year_max=None):
    """Each usable TMC, with the share of an average day it is expected to have seen.

    Kept: counts from FIRST_COUNT_YEAR on (to `year_max` inclusive), with a known duration
    and a bicycle total. Before BIKES_ALWAYS_COUNTED_FROM a zero total is dropped, because
    the City did not record bicycles in every study then.
    """
    observations, skipped = [], Counter()
    for row in rows:
        try:
            day = date.fromisoformat(row["count_date"][:10])
            lat, lng = float(row["latitude"]), float(row["longitude"])
        except (KeyError, TypeError, ValueError):
            skipped["unparseable"] += 1
            continue
        if day.year < FIRST_COUNT_YEAR or (year_max is not None and day.year > year_max):
            skipped["outside_years"] += 1
            continue
        total = _int(row.get("total_bike"))
        share = factors["window_share"].get(str(row.get("count_duration", "")).strip())
        if total is None or share is None:
            skipped["no_bike_total_or_duration"] += 1
            continue
        if total == 0 and day.year < BIKES_ALWAYS_COUNTED_FROM:
            skipped["zero_before_2014"] += 1
            continue
        duration = str(row["count_duration"]).strip()
        # Expected share of an average day's bicycles this count would see, before the
        # year and counting-method levels fitted in fit_levels.
        offset = share * factors["month"][day.month] * factors["weekday"][day.weekday()]
        observations.append({"site": (str(row.get("centreline_id", "")).strip(), round(lat, 5), round(lng, 5)),
                             "lat": lat, "lng": lng, "year": day.year, "raw_total": total, "offset": offset,
                             "raw_legs": {leg: _int(row.get(f"{leg}_appr_bike")) or 0 for leg in COMPASS},
                             "duration": duration, "method": "video14" if duration == "14" else "manual8"})
    return observations, dict(skipped)


def fit_levels(observations, iterations=200):
    """Year and counting-method levels, so counts from different years can be compared.

    Model: bicycles counted = site volume x seasonal share x year level x method level,
    fitted as a Poisson model by alternating proportional updates (each level becomes
    observed / expected given the others). Only sites counted more than once inform the
    levels, so they are not confused with which sites happened to be counted that year.
    Poisson fitting lets busy sites, where counts are reliable, carry the weight.

    * year level: citywide cycling in that year relative to the latest year (= 1);
    * method level: the 8-hour counts (manual until 2023) relative to the 14-hour video
      counts (= 1) after allowing for their shorter hours. Video sees more bicycles.

    Returns ({year: level}, {method: level}, counts used). Years or methods with no
    repeat-site data take the nearest fitted year, or 1.
    """
    per_site = Counter(obs["site"] for obs in observations)
    usable = [obs for obs in observations if per_site[obs["site"]] > 1]
    years = sorted({obs["year"] for obs in observations})
    methods = sorted({obs["method"] for obs in observations})
    level = {"site": defaultdict(lambda: 1.0), "year": defaultdict(lambda: 1.0),
             "method": defaultdict(lambda: 1.0)}
    for _ in range(iterations):
        change = 0.0
        for name in ("site", "year", "method"):
            observed, expected = defaultdict(float), defaultdict(float)
            for obs in usable:
                mean = obs["offset"]
                for other in ("site", "year", "method"):
                    if other != name:
                        mean *= level[other][obs[other]]
                observed[obs[name]] += obs["raw_total"]
                expected[obs[name]] += mean
            for key, total in observed.items():
                updated = total / expected[key] if expected[key] > 0 else 1.0
                if name != "site":
                    change = max(change, abs(updated - level[name][key]))
                level[name][key] = updated
        if change < 1e-7:
            break
    year_level = {year: level["year"][year] for year in years if year in level["year"] and level["year"][year] > 0}
    for year in years:
        if year not in year_level:
            year_level[year] = (year_level[min(year_level, key=lambda known: (abs(known - year), known))]
                                if year_level else 1.0)
    reference = year_level[years[-1]] if years else 1.0
    year_level = {year: value / reference for year, value in sorted(year_level.items())}
    method_level = {method: (level["method"][method] if level["method"].get(method, 0) > 0 else 1.0)
                    for method in methods}
    base = method_level.get("video14") or 1.0
    method_level = {method: value / base for method, value in method_level.items()}
    return year_level, method_level, len(usable)


def site_volumes(observations, year_level, method_level):
    """One average-day volume per site: the median of its counts, each scaled to a whole
    average day at the latest year's level."""
    grouped = defaultdict(list)
    for obs in observations:
        grouped[obs["site"]].append(obs)
    sites = []
    for site, group in sorted(grouped.items()):
        scale = [1.0 / (obs["offset"] * year_level[obs["year"]] * method_level[obs["method"]]) for obs in group]
        sites.append({"site": site, "lat": group[0]["lat"], "lng": group[0]["lng"], "counts": len(group),
                      "latest_year": max(obs["year"] for obs in group),
                      "total": statistics.median(obs["raw_total"] * s for obs, s in zip(group, scale)),
                      "legs": {leg: statistics.median(obs["raw_legs"][leg] * s for obs, s in zip(group, scale))
                               for leg in COMPASS}})
    return sites


def counter_volumes(location_rows, daily_rows, factors, trend, year_max=None):
    """Average daily volume at each permanent counter site, both directions together.

    Each day is divided by its month and weekday factors so a counter with a partial year
    is not biased by which months it ran. A site needs 60 days. One-direction sites are
    doubled and flagged.
    """
    per_direction = defaultdict(list)
    for row in daily_rows:
        volume = float(row["daily_volume"] or 0)
        day = date.fromisoformat(row["dt"][:10])
        if volume <= 0 or day.year < FIRST_COUNT_YEAR or (year_max is not None and day.year > year_max):
            continue
        level = trend.get(day.year) or trend[min(trend, key=lambda known: abs(known - day.year))]
        per_direction[row["location_dir_id"]].append(
            volume / (factors["month"][day.month] * factors["weekday"][day.weekday()] * level))
    grouped = defaultdict(list)
    for row in location_rows:
        values = per_direction.get(row["location_dir_id"], [])
        if len(values) < 60:
            continue
        key = (round(float(row["latitude"]), 3), round(float(row["longitude"]), 3))
        grouped[key].append({"name": row["location_name"], "street": row["linear_name_full"],
                             "lat": float(row["latitude"]), "lng": float(row["longitude"]),
                             "bidirectional": row.get("bidirectional") == "t",
                             "volume": statistics.fmean(values), "days": len(values)})
    counters = []
    for directions in grouped.values():
        both = sum(item["volume"] for item in directions)
        one_sided = len(directions) == 1 and not directions[0]["bidirectional"]
        counters.append({"name": directions[0]["name"], "street": directions[0]["street"],
                         "lat": directions[0]["lat"], "lng": directions[0]["lng"],
                         "volume": both * (2 if one_sided else 1), "one_direction_doubled": one_sided,
                         "days": sum(item["days"] for item in directions)})
    return sorted(counters, key=lambda item: item["name"])


# --------------------------------------------------------------------------- junctions and segments

def assign_junctions(graph):
    """Group nodes that form one physical intersection; sets node['junction'].

    OpenStreetMap draws a divided road as two lines, so one intersection can be four nodes.
    Collisions and counts are per intersection, so nodes are grouped: taking nodes from the
    most connected down, each unassigned node claims every unassigned node within
    JUNCTION_RADIUS_M. Deterministic for a given graph.
    """
    nodes = list(graph)
    points = [PROJECT.transform(graph.nodes[n]["x"], graph.nodes[n]["y"]) for n in nodes]
    tree = cKDTree(points)
    order = sorted(range(len(nodes)), key=lambda i: (-graph.degree(nodes[i]), str(nodes[i])))
    junction = {}
    for i in order:
        if nodes[i] in junction:
            continue
        for j in tree.query_ball_point(points[i], JUNCTION_RADIUS_M):
            junction.setdefault(nodes[j], nodes[i])
    for node, centre in junction.items():
        graph.nodes[node]["junction"] = centre
    return junction


def _names(data):
    name = data.get("name")
    values = name if isinstance(name, (list, tuple)) else [name]
    return {str(value) for value in values if value}


def build_segments(graph, year=None):
    """Segments between neighbouring junctions.

    Returns {(a, b): segment} with a < b by string order. A segment gathers every edge that
    joins the two junctions, in either direction (both carriageways of a divided road, or a
    street and the cycle track beside it), and carries the busiest road class, the best
    lane type as of `year`, and the street names.
    """
    segments = {}
    for u, v, key, data in graph.edges(keys=True, data=True):
        a, b = graph.nodes[u]["junction"], graph.nodes[v]["junction"]
        if a == b:
            continue
        pair = (a, b) if str(a) < str(b) else (b, a)
        segment = segments.setdefault(pair, {"edges": [], "directions": set(), "names": set(),
                                             "class_rank": len(ROAD_CLASSES), "lane_rank": len(LANE_TYPES),
                                             "length": 0.0})
        segment["edges"].append((u, v, key))
        segment["directions"].add((a, b))
        segment["names"] |= _names(data)
        segment["class_rank"] = min(segment["class_rank"], ROAD_CLASSES.index(edge_road_class(data)))
        segment["lane_rank"] = min(segment["lane_rank"], LANE_TYPES.index(lane_type_as_of(data, year)))
        segment["length"] = max(segment["length"], float(data["length"]))
    for pair, segment in segments.items():
        segment["road_class"] = ROAD_CLASSES[segment.pop("class_rank")]
        segment["lane_type"] = LANE_TYPES[segment.pop("lane_rank")]
        xs, ys = zip(*(PROJECT.transform(graph.nodes[n]["x"], graph.nodes[n]["y"]) for n in pair))
        segment["xy"] = (sum(xs) / 2, sum(ys) / 2)
    return segments


def _bearing(origin, point):
    """Compass bearing in degrees from one UTM point to another (0 = north, 90 = east)."""
    return math.degrees(math.atan2(point[0] - origin[0], point[1] - origin[1])) % 360


def _leg_point(graph, node, other, data):
    """The point LEG_PROBE_M along an edge from `node` (or its far end if shorter), in UTM."""
    start = PROJECT.transform(graph.nodes[node]["x"], graph.nodes[node]["y"])
    geometry = data.get("geometry")
    if geometry is None:
        coords = [start, PROJECT.transform(graph.nodes[other]["x"], graph.nodes[other]["y"])]
    else:
        coords = [PROJECT.transform(x, y) for x, y in geometry.coords]
        if math.dist(coords[-1], start) < math.dist(coords[0], start):
            coords.reverse()
    walked = 0.0
    for p, q in zip(coords, coords[1:]):
        step = math.dist(p, q)
        if walked + step >= LEG_PROBE_M and step > 0:
            t = (LEG_PROBE_M - walked) / step
            return (p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1]))
        walked += step
    return coords[-1]


class Network:
    """Junctions, segments, and the lookups the matching and estimation steps share."""

    def __init__(self, graph, year=None):
        self.graph = graph
        self.junction = ({n: graph.nodes[n]["junction"] for n in graph}
                         if all("junction" in graph.nodes[n] for n in graph) else assign_junctions(graph))
        self.segments = build_segments(graph, year)
        self.nodes = list(graph)
        self.points = [PROJECT.transform(graph.nodes[n]["x"], graph.nodes[n]["y"]) for n in self.nodes]
        self.tree = cKDTree(self.points)
        self.members = defaultdict(list)
        for node, centre in self.junction.items():
            self.members[centre].append(node)
        self.by_junction = defaultdict(list)
        for pair in self.segments:
            self.by_junction[pair[0]].append(pair)
            self.by_junction[pair[1]].append(pair)

    def junction_at(self, lat, lng, radius=SITE_MATCH_M):
        point = PROJECT.transform(lng, lat)
        metres, index = self.tree.query(point, distance_upper_bound=radius)
        return (self.junction[self.nodes[index]], point) if index < len(self.nodes) else (None, point)

    def legs(self, centre, point):
        """{compass leg: segment pair} for the junction at `point`.

        Each segment leaving the junction is given the compass direction it heads in. If
        two head the same way (a street and a path beside it), the busier road class wins,
        then the one closer to the compass direction.
        """
        best = {}
        for pair in self.by_junction[centre]:
            other = pair[1] if pair[0] == centre else pair[0]
            bearings = []
            for u, v, key in self.segments[pair]["edges"]:
                inside, outside = (u, v) if self.junction[u] == centre else (v, u)
                bearings.append(_bearing(point, _leg_point(self.graph, inside, outside, self.graph[u][v][key])))
            # circular mean of the edges' bearings
            x = sum(math.sin(math.radians(b)) for b in bearings)
            y = sum(math.cos(math.radians(b)) for b in bearings)
            bearing = math.degrees(math.atan2(x, y)) % 360
            for leg, compass in COMPASS.items():
                off = abs((bearing - compass + 180) % 360 - 180)
                if off <= LEG_TOLERANCE_DEG:
                    rank = (ROAD_CLASSES.index(self.segments[pair]["road_class"]), off, str(other))
                    if leg not in best or rank < best[leg][0]:
                        best[leg] = (rank, pair)
        return {leg: pair for leg, (_, pair) in best.items()}


def match_sites(network, sites):
    """Measured volumes from TMC sites: per junction (bicycles entering) and per segment.

    A leg's two-way volume is twice the bicycles that entered from it. On a one-way street
    running towards the intersection it is the entering count itself; a one-way street
    running away from it says nothing here (its bicycles are counted at its other end).
    """
    junction_values, segment_values = defaultdict(list), defaultdict(list)
    matched = []
    for site in sites:
        centre, point = network.junction_at(site["lat"], site["lng"])
        if centre is None:
            continue
        matched.append(site["site"])
        junction_values[centre].append(site["total"])
        for leg, pair in network.legs(centre, point).items():
            other = pair[1] if pair[0] == centre else pair[0]
            directions = network.segments[pair]["directions"]
            if (other, centre) not in directions:
                continue                                     # one-way, leaving the intersection
            factor = 2.0 if (centre, other) in directions else 1.0
            segment_values[pair].append((site["site"], site["legs"][leg] * factor))
    return junction_values, segment_values, matched


def match_counters(network, counters):
    """Each permanent counter -> the segment it sits on (nearest edge, same street name preferred)."""
    values, matched = defaultdict(list), []
    edge_segment = {edge: pair for pair, segment in network.segments.items() for edge in segment["edges"]}
    for counter in counters:
        point = PROJECT.transform(counter["lng"], counter["lat"])
        best = None
        for index in network.tree.query_ball_point(point, 400.0):
            node = network.nodes[index]
            for _, other, key, data in network.graph.out_edges(node, keys=True, data=True):
                pair = edge_segment.get((node, other, key))
                if pair is None:
                    continue
                geometry = data.get("geometry")
                coords = ([PROJECT.transform(x, y) for x, y in geometry.coords] if geometry is not None
                          else [network.points[index],
                                PROJECT.transform(network.graph.nodes[other]["x"], network.graph.nodes[other]["y"])])
                metres = min(_point_segment_m(point, p, q) for p, q in zip(coords, coords[1:]))
                same_name = any(_street_key(counter["street"]) == _street_key(name) for name in _names(data))
                rank = (not same_name, metres)
                if metres <= COUNTER_MATCH_M and (best is None or rank < best[0]):
                    best = (rank, pair)
        if best is not None:
            values[best[1]].append((("counter", counter["name"]), counter["volume"]))
            matched.append(counter["name"])
    return values, matched


def _point_segment_m(point, a, b):
    ax, ay, bx, by, px, py = *a, *b, *point
    dx, dy = bx - ax, by - ay
    if dx == dy == 0:
        return math.dist(point, a)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.dist(point, (ax + t * dx, ay + t * dy))


_ABBREVIATIONS = {"st": "street", "ave": "avenue", "rd": "road", "blvd": "boulevard", "dr": "drive",
                  "cres": "crescent", "crt": "court", "pl": "place", "pkwy": "parkway", "trl": "trail",
                  "sq": "square", "ter": "terrace", "ln": "lane", "w": "west", "e": "east",
                  "n": "north", "s": "south"}


def _street_key(name):
    words = str(name).lower().replace(".", "").split()
    return " ".join(_ABBREVIATIONS.get(word, word) for word in words)


# --------------------------------------------------------------------------- estimation

def _geometric_mean(values, weights=None):
    weights = weights or [1.0] * len(values)
    return math.exp(sum(w * math.log(max(v, VOLUME_FLOOR)) for v, w in zip(values, weights)) / sum(weights))


def _cell_medians(network, measured):
    """Median measured volume per (road class, lane type), with fallbacks for thin cells."""
    cells, by_class = defaultdict(list), defaultdict(list)
    for pair, volume in measured.items():
        segment = network.segments[pair]
        cells[(segment["road_class"], segment["lane_type"])].append(volume)
        by_class[segment["road_class"]].append(volume)
    overall = statistics.median(measured.values()) if measured else VOLUME_FLOOR
    medians, basis = {}, {}
    for road in ROAD_CLASSES:
        for lane in LANE_TYPES:
            if len(cells[(road, lane)]) >= MIN_CLASS_SAMPLES:
                medians[(road, lane)], basis[(road, lane)] = statistics.median(cells[(road, lane)]), "cell"
            elif len(by_class[road]) >= MIN_CLASS_SAMPLES:
                medians[(road, lane)], basis[(road, lane)] = statistics.median(by_class[road]), "road_class"
            else:
                medians[(road, lane)], basis[(road, lane)] = overall, "all_counts"
    return medians, basis, {cell: len(values) for cell, values in cells.items()}


def estimate_segments(network, measured, exclude=None):
    """Volume and source for every segment. `measured` is {pair: volume}.

    `exclude` hides some measured segments (cross-validation): they are estimated as if
    they had never been counted.
    """
    known = {pair: volume for pair, volume in measured.items() if not exclude or pair not in exclude}
    medians, basis, _ = _cell_medians(network, known)
    pairs = list(known)
    tree = cKDTree([network.segments[pair]["xy"] for pair in pairs]) if pairs else None
    ratios = [math.log(max(known[pair], VOLUME_FLOOR)
                       / max(medians[(network.segments[pair]["road_class"], network.segments[pair]["lane_type"])],
                             VOLUME_FLOOR)) for pair in pairs]
    names = [{_street_key(name) for name in network.segments[pair]["names"]} for pair in pairs]
    result = {}
    for pair, segment in network.segments.items():
        if pair in known:
            result[pair] = (max(known[pair], VOLUME_FLOOR), "measured")
            continue
        base = medians[(segment["road_class"], segment["lane_type"])]
        if tree is None:
            result[pair] = (max(base, VOLUME_FLOOR), "class")
            continue
        own_names = {_street_key(name) for name in segment["names"]}
        near = tree.query_ball_point(segment["xy"], max(SAME_STREET_M, NEARBY_M))
        distances = {i: math.dist(segment["xy"], network.segments[pairs[i]]["xy"]) for i in near}
        same = [i for i in near if distances[i] <= SAME_STREET_M and own_names & names[i]]
        if same:
            weights = [1.0 / (distances[i] + 100.0) for i in same]
            result[pair] = (_geometric_mean([known[pairs[i]] for i in same], weights), "same_street")
            continue
        local = [i for i in near if distances[i] <= NEARBY_M]
        if local:
            weights = [1.0 / (distances[i] + 100.0) for i in local]
            mean_ratio = sum(w * ratios[i] for w, i in zip(weights, local)) / sum(weights)
            base *= math.exp(mean_ratio * len(local) / (len(local) + NEARBY_SHRINK))
        result[pair] = (max(base, VOLUME_FLOOR), "class")
    return result


def cross_validate(network, measured, site_of, folds=5):
    """Hide a fifth of the counted sites at a time and predict their segments.

    `site_of` maps each measured segment to the site(s) that measured it; a segment is
    held out when any of its sites is. Returns error summaries overall and by the source
    the hidden segment fell back to.
    """
    sites = sorted({site for values in site_of.values() for site in values}, key=str)
    errors = defaultdict(list)
    pairs_true, pairs_pred = [], []
    for fold in range(folds):
        hidden_sites = {site for index, site in enumerate(sites) if index % folds == fold}
        hidden = {pair for pair, owners in site_of.items() if hidden_sites & set(owners)}
        if not hidden:
            continue
        estimate = estimate_segments(network, measured, exclude=hidden)
        for pair in hidden:
            predicted, source = estimate[pair]
            actual = max(measured[pair], VOLUME_FLOOR)
            errors[source].append(math.log(predicted / actual))
            errors["all"].append(math.log(predicted / actual))
            pairs_true.append(actual)
            pairs_pred.append(predicted)

    def summary(values):
        absolute = sorted(abs(value) for value in values)
        return {"segments": len(values),
                "median_factor_off": round(math.exp(absolute[len(absolute) // 2]), 2),
                "p90_factor_off": round(math.exp(absolute[int(0.9 * (len(absolute) - 1))]), 2),
                "within_factor_2": round(sum(value <= math.log(2) for value in absolute) / len(absolute), 3),
                "median_bias_factor": round(math.exp(statistics.median(values)), 2)}

    report = {source: summary(values) for source, values in errors.items() if values}
    if len(pairs_true) > 2:
        report["spearman"] = round(float(_spearman(pairs_true, pairs_pred)), 3)
    return report


def _spearman(a, b):
    from scipy.stats import spearmanr
    return spearmanr(a, b).statistic


# --------------------------------------------------------------------------- putting it on the graph

def count_inputs(tmc_rows, counter_locations, counter_daily, factors, year_max=None, bounds=None):
    """Counts up to `year_max`, reduced to one volume per site: the input to apply_exposure.

    The levels are fitted on every count in the city; `bounds` ([[south, west], [north,
    east]]) then keeps only sites on or near the map, so the result is small enough to
    commit for the backtest (aggregate counts only, no raw rows).
    """
    observations, skipped = tmc_observations(tmc_rows, factors, year_max)
    trend, method_level, trend_counts = fit_levels(observations)
    sites = site_volumes(observations, trend, method_level)
    counters = counter_volumes(counter_locations, counter_daily, factors, trend, year_max) if trend else []
    summary = {
        "count_years": [min((o["year"] for o in observations), default=None),
                        max((o["year"] for o in observations), default=None)],
        "tmc_counts_used_citywide": len(observations), "tmc_counts_skipped": skipped,
        "tmc_sites_citywide": len(sites),
        "tmc_counts_by_duration": dict(Counter(o["duration"] for o in observations)),
        "repeat_site_counts_for_levels": trend_counts,
        "year_level": {str(year): round(value, 3) for year, value in trend.items()},
        "method_level": {method: round(value, 3) for method, value in method_level.items()},
        "permanent_counters_citywide": len(counters),
    }
    if bounds:
        (south, west), (north, east) = bounds
        margin = 0.002

        def inside(item):
            return south - margin <= item["lat"] <= north + margin and west - margin <= item["lng"] <= east + margin
        sites, counters = [s for s in sites if inside(s)], [c for c in counters if inside(c)]
    sites = [{"site": "|".join(str(part) for part in site["site"]), "lat": site["lat"], "lng": site["lng"],
              "counts": site["counts"], "latest_year": site["latest_year"], "total": round(site["total"], 1),
              "legs": {leg: round(value, 1) for leg, value in site["legs"].items()}} for site in sites]
    counters = [{**counter, "volume": round(counter["volume"], 1)} for counter in counters]
    return {"year_max": year_max, "sites": sites, "counters": counters, "summary": summary}


def build_exposure(graph, tmc_rows, counter_locations, counter_daily, factors, year_max=None,
                   lane_year=None, validate=False):
    """count_inputs + apply_exposure in one call (the data build's path)."""
    inputs = count_inputs(tmc_rows, counter_locations, counter_daily, factors, year_max)
    return apply_exposure(graph, inputs, lane_year, validate)


def apply_exposure(graph, inputs, lane_year=None, validate=False):
    """Write estimated volumes onto the graph from count_inputs output.

    Sets, on every edge: ``bike_volume`` (two-way bicycles per average day on its street
    segment, at the latest count year's level), ``volume_source`` and ``road_class``. On
    every node: ``junction``, ``junction_volume`` (bicycles entering the intersection per
    day) and ``junction_volume_source``. `lane_year` uses the bike lanes that existed then.
    Returns a report of coverage and data quality.
    """
    sites, counters = inputs["sites"], inputs["counters"]
    network = Network(graph, lane_year)
    junction_values, segment_values, matched_sites = match_sites(network, sites)
    counter_values, matched_counters = match_counters(network, counters)

    measured, site_of = {}, {}
    for pair, values in segment_values.items():
        measured[pair] = _geometric_mean([volume for _, volume in values])
        site_of[pair] = [site for site, _ in values]
    # Permanent counters see every bicycle all year, and read higher than the one-day
    # intersection counts beside them. Mixing the two would make counter streets (all of
    # them bike-lane streets) look busier than their neighbours for no real reason. So
    # intersection counts stay the common yardstick: a counter only fills a segment that
    # has no intersection count, scaled by the typical gap where both exist.
    comparison = []
    for pair, values in counter_values.items():
        if pair in measured:
            counter_volume = _geometric_mean([volume for _, volume in values])
            comparison.append({"counter": values[0][0][1], "counter_volume": round(counter_volume),
                               "tmc_volume": round(measured[pair]),
                               "ratio": round(measured[pair] / counter_volume, 2)})
    counter_scale = (statistics.median(item["ratio"] for item in comparison)
                     if len(comparison) >= MIN_COUNTER_COMPARISONS else 1.0)
    counter_filled = 0
    for pair, values in counter_values.items():
        if pair not in measured:
            measured[pair] = _geometric_mean([volume for _, volume in values]) * counter_scale
            site_of[pair] = [site for site, _ in values]
            counter_filled += 1

    estimate = estimate_segments(network, measured)
    for _, _, data in graph.edges(data=True):
        data["road_class"] = edge_road_class(data)
        data.pop("bike_volume", None)
        data.pop("volume_source", None)
    for pair, segment in network.segments.items():
        volume, source = estimate[pair]
        for u, v, key in segment["edges"]:
            graph[u][v][key]["bike_volume"] = round(volume, 1)
            graph[u][v][key]["volume_source"] = source

    junction_volume = {}
    for centre, members in network.members.items():
        if centre in junction_values:
            junction_volume[centre] = (max(_geometric_mean(junction_values[centre]), VOLUME_FLOOR), "measured")
            continue
        legs = [estimate[pair] for pair in network.by_junction[centre]]
        if not legs:
            junction_volume[centre] = (VOLUME_FLOOR, "estimated")
            continue
        # Every bicycle through an intersection uses two legs: entering = half the leg total.
        total = sum(volume for volume, _ in legs) / 2.0
        all_measured = all(source == "measured" for _, source in legs)
        junction_volume[centre] = (max(total, VOLUME_FLOOR), "measured_legs" if all_measured else "estimated")
    for node, centre in network.junction.items():
        volume, source = junction_volume[centre]
        graph.nodes[node]["junction_volume"] = round(volume, 1)
        graph.nodes[node]["junction_volume_source"] = source
    # Edges inside one junction are a few metres long; give them the junction's volume.
    for u, v, key, data in graph.edges(keys=True, data=True):
        if "bike_volume" not in data:
            data["bike_volume"] = graph.nodes[u]["junction_volume"]
            data["volume_source"] = "junction"

    length_by_source, edges_by_source = Counter(), Counter()
    for _, _, data in graph.edges(data=True):
        length_by_source[data["volume_source"]] += float(data["length"])
        edges_by_source[data["volume_source"]] += 1
    total_length = sum(length_by_source.values()) or 1.0
    medians, basis, cell_counts = _cell_medians(network, measured)
    report = {
        **inputs.get("summary", {}),
        "tmc_sites_on_map": len(matched_sites), "permanent_counters_on_map": len(matched_counters),
        "counter_vs_tmc_same_segment": comparison,
        "counter_scale_applied": round(counter_scale, 3), "segments_filled_by_counter": counter_filled,
        "junctions": len(network.members), "segments": len(network.segments),
        "junctions_by_source": dict(Counter(source for _, source in junction_volume.values())),
        "segments_by_source": dict(Counter(source for _, source in estimate.values())),
        "edges_by_source": dict(edges_by_source),
        "length_share_by_source": {source: round(length / total_length, 4)
                                   for source, length in sorted(length_by_source.items())},
        "class_medians": {f"{road}/{lane}": {"bikes_per_day": round(medians[(road, lane)], 1),
                                             "basis": basis[(road, lane)],
                                             "measured_segments": cell_counts.get((road, lane), 0)}
                          for road in ROAD_CLASSES for lane in LANE_TYPES},
    }
    if validate:
        report["cross_validation"] = cross_validate(network, measured, site_of)
    return report


def nearest_junctions(graph, coordinates, radius=SITE_MATCH_M):
    """For each (lat, lng): the junction of the nearest node within `radius`, else None."""
    nodes = list(graph)
    tree = cKDTree([PROJECT.transform(graph.nodes[n]["x"], graph.nodes[n]["y"]) for n in nodes])
    result = []
    for lat, lng in coordinates:
        _, index = tree.query(PROJECT.transform(lng, lat), distance_upper_bound=radius)
        result.append(graph.nodes[nodes[index]]["junction"] if index < len(nodes) else None)
    return result


def load_count_files(tmc_path, locations_path, daily_path, bins_path):
    """Read the four count CSVs once; returns (tmc_rows, locations, daily, factors)."""
    daily = _read(daily_path)
    return _read(tmc_path), _read(locations_path), daily, temporal_factors(daily, _read(bins_path))
