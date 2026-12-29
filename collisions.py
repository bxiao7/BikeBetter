"""Combine Toronto Police all-severity cyclist collisions with the City's KSI records.

Two official sources describe overlapping events:

* **KSI** (City of Toronto, 2006 on): collisions where someone was killed or seriously
  injured, with a location close to where it happened.
* **Toronto Police Traffic Collisions** (2014 on): every reported collision, with only
  yes/no injury and fatality flags. Locations are offset to the nearest intersection and
  some records have no coordinates at all.

The two share **no identifier**: the City's ``collision_id`` and the police
``EVENT_UNIQUE_ID`` are unrelated numbering schemes. So a serious collision since 2014
appears in both, and must be matched by what the two do share: the date, the hour, and
roughly where. ``merge_collisions`` does that and keeps one record per event. A matched
pair keeps the KSI location (it is not offset) and the KSI severity.

No network access. Police event ids stay inside the git-ignored local build: the public
bundle re-numbers every record (see ``graph_bundle.export_bundle``).
"""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from datetime import datetime, timezone

from routing import PROJECT, Collision

MATCH_M = 500.0          # a matched pair is the same date, within an hour, and this close
LOOSE_HOUR_M = 150.0     # ...or this close when either source has no hour
FATAL_MATCH_M = 1500.0   # two fatal records on the same date and hour are the same event
FIRST_TPS_YEAR = 2014
SEVERITIES = ("fatal", "major", "injury", "pdo")


def _hour(value):
    try:
        hour = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return hour if 0 <= hour <= 23 else None


def parse_tps(rows):
    """Police rows -> plain dicts. Rows flagged BICYCLE != YES are ignored.

    OCC_DATE is local midnight stored as UTC milliseconds (04:00 or 05:00 UTC), so its UTC
    calendar date is the local date. Zero or missing coordinates mean "not located".
    """
    parsed = []
    for row in rows:
        if str(row.get("BICYCLE", "")).upper() != "YES":
            continue
        try:
            date = datetime.fromtimestamp(row["OCC_DATE"] / 1000, timezone.utc).date()
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        lat, lng = row.get("LAT_WGS84"), row.get("LONG_WGS84")
        located = (isinstance(lat, (int, float)) and isinstance(lng, (int, float))
                   and 43 < lat < 45 and -81 < lng < -78)
        fatal = (row.get("FATALITIES") or 0) > 0
        injury = str(row.get("INJURY_COLLISIONS", "")).upper() == "YES"
        parsed.append({"event": str(row["EVENT_UNIQUE_ID"]), "date": date, "hour": _hour(row.get("OCC_HOUR")),
                       "lat": float(lat) if located else None, "lng": float(lng) if located else None,
                       "severity": "fatal" if fatal else "injury" if injury else "pdo"})
    return parsed


def load_tps(path):
    return parse_tps(json.loads(path.read_text()))


def _hours_agree(a, b):
    if a is None or b is None:
        return None
    delta = abs(a - b)
    return min(delta, 24 - delta) <= 1


def merge_collisions(ksi, tps):
    """One record per collision event from both sources, plus matching statistics.

    `ksi` is the cyclist KSI list from routing.load_collisions (all years); `tps` is
    parse_tps output. Matching is one-to-one and deterministic: all same-date candidate
    pairs within MATCH_M are sorted by distance and taken greedily (fatal collisions are
    rare enough that two fatal records on the same date and hour match up to FATAL_MATCH_M
    apart: the police offset can move a mid-block location a long way). A KSI record that is
    still unmatched may pair with a police record that has **no coordinates**, but only
    when exactly one such record shares its date and hour.
    """
    by_date = defaultdict(list)
    for index, row in enumerate(tps):
        by_date[row["date"].isoformat()].append(index)
    ksi_xy = [PROJECT.transform(record.lng, record.lat) for record in ksi]
    tps_xy = [PROJECT.transform(row["lng"], row["lat"]) if row["lat"] is not None else None for row in tps]

    pairs = []
    for k, record in enumerate(ksi):
        for t in by_date.get(record.date, ()):
            if tps_xy[t] is None:
                continue
            metres = math.dist(ksi_xy[k], tps_xy[t])
            agree = _hours_agree(record.hour, tps[t]["hour"])
            both_fatal = record.fatal and tps[t]["severity"] == "fatal"
            if ((metres <= MATCH_M and (agree or (agree is None and metres <= LOOSE_HOUR_M)))
                    or (both_fatal and agree and metres <= FATAL_MATCH_M)):
                pairs.append((metres, k, t))
    pairs.sort()
    ksi_match, tps_used, distances = {}, set(), []
    for metres, k, t in pairs:
        if k not in ksi_match and t not in tps_used:
            ksi_match[k] = t
            tps_used.add(t)
            distances.append(metres)
    unlocated_matches = 0
    for k, record in enumerate(ksi):
        if k in ksi_match:
            continue
        candidates = [t for t in by_date.get(record.date, ()) if tps_xy[t] is None and t not in tps_used
                      and _hours_agree(record.hour, tps[t]["hour"])]
        if len(candidates) == 1:
            ksi_match[k] = candidates[0]
            tps_used.add(candidates[0])
            unlocated_matches += 1

    records = []
    for k, record in enumerate(ksi):
        matched = ksi_match.get(k)
        fatal = record.fatal or (matched is not None and tps[matched]["severity"] == "fatal")
        records.append(Collision(record.id, record.lat, record.lng, record.year, record.hour, fatal,
                                 record.injury, record.impact, record.light, record.visibility,
                                 record.road_class, severity="fatal" if fatal else "major",
                                 source="both" if matched is not None else "ksi", date=record.date))
    dropped_unlocated = 0
    for t, row in enumerate(tps):
        if t in tps_used:
            continue
        if row["lat"] is None:
            dropped_unlocated += 1
            continue
        records.append(Collision(f"tps:{row['event']}", row["lat"], row["lng"], row["date"].year, row["hour"],
                                 row["severity"] == "fatal", severity=row["severity"], source="tps",
                                 date=row["date"].isoformat()))
    records.sort(key=lambda item: item.id)

    overlap = [record for record in ksi if record.year >= FIRST_TPS_YEAR]
    distances.sort()

    def quantile(q):
        return round(distances[min(len(distances) - 1, int(q * len(distances)))], 1) if distances else None

    stats = {
        "ksi_cyclist_collisions": len(ksi),
        "tps_cyclist_collisions": len(tps),
        "tps_without_coordinates": sum(row["lat"] is None for row in tps),
        "tps_years": [min((row["date"].year for row in tps), default=None),
                      max((row["date"].year for row in tps), default=None)],
        "tps_latest_date": max((row["date"].isoformat() for row in tps), default=None),
        "ksi_in_overlap_years": len(overlap),
        "ksi_matched_to_tps": len(ksi_match),
        "ksi_matched_to_unlocated_tps": unlocated_matches,
        "ksi_unmatched_in_overlap_years": sum(1 for k, record in enumerate(ksi)
                                              if record.year >= FIRST_TPS_YEAR and k not in ksi_match),
        "match_distance_m": {"median": quantile(0.5), "p90": quantile(0.9), "p99": quantile(0.99)},
        "tps_fatal": sum(row["severity"] == "fatal" for row in tps),
        "tps_fatal_matched_to_ksi": sum(tps[t]["severity"] == "fatal" for t in tps_used),
        "tps_unlocated_dropped": dropped_unlocated,
        "merged_records": len(records),
        "merged_by_severity": dict(Counter(record.severity for record in records)),
        "merged_by_source": dict(Counter(record.source for record in records)),
    }
    return records, stats
