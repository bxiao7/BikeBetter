"""Sanity checks on a freshly built routing bundle, before anyone is asked to review it.

Run after `prepare_data.py` and `scripts/export_routing_bundle.py`. Compares the build in
the working tree with the one committed at HEAD and checks:

* **schema**: bundle version and fields; nothing that looks like a police event id or a
  date in the public files;
* **row counts**: collisions, graph size, bike lanes, and counted streets have not
  dropped or jumped beyond what a routine refresh explains;
* **date range**: first years as expected, latest collision not in the future and not
  older than at HEAD, sources downloaded recently;
* **data quality**: the KSI/police match rate and the ridership hidden-count test;
* **lane corrections**: each entry in lane_corrections.json still matches a stretch, and
  which ones the City's file has caught up with (those should be deleted);
* **model targets** on the backtest results, when they were regenerated for this build.

Exit status 1 if an integrity check fails. Model targets and redundant corrections are
reported but do not fail the run unless `--strict` is given: they need a person's
judgment, not a blocked refresh.

Usage:
    .venv/bin/python scripts/check_data.py
    .venv/bin/python scripts/check_data.py --report report.md --max-source-age-days 3
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = "routing-data/toronto.json.gz"
NODE_FIELDS = {"x", "y", "junction", "junction_volume", "junction_volume_source"}
EDGE_FIELDS = {"length", "lane_multiplier", "lane_type", "road_class", "bike_volume", "volume_source"}
RECORD_FIELDS = {"lat", "lng", "year", "hour", "fatal", "severity", "source", "id"}
POINT_FIELDS = {"lat", "lng", "year", "severity"}
SEVERITIES = {"fatal", "major", "injury", "pdo"}
SOURCES = {"ksi", "tps", "both"}
EVENT_ID = re.compile(r'GO-?\d{8,}|"tps:')        # a police event number, or the build's internal id prefix
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
TARGET_PAIRSETS = ("random", "landmarks")


def load_bundle_json(raw):
    return json.loads(gzip.decompress(raw).decode("utf-8"))


def committed(path):
    """A file as committed at HEAD, or None (first build, or not a git checkout)."""
    result = subprocess.run(["git", "show", f"HEAD:{path}"], cwd=ROOT, capture_output=True)
    return result.stdout if result.returncode == 0 else None


class Report:
    def __init__(self):
        self.rows = []          # (level, section, message)

    def add(self, ok, section, message, level="FAIL"):
        self.rows.append(("ok" if ok else level, section, message))
        return ok

    def note(self, section, message):
        self.rows.append(("info", section, message))

    @property
    def failed(self):
        return [row for row in self.rows if row[0] == "FAIL"]

    @property
    def warnings(self):
        return [row for row in self.rows if row[0] == "WARN"]

    def markdown(self):
        icon = {"ok": "✅", "FAIL": "❌", "WARN": "⚠️", "info": "ℹ️"}
        lines, section = [], None
        for level, name, message in self.rows:
            if name != section:
                lines += ["", f"### {name}"]
                section = name
            lines.append(f"- {icon[level]} {message}")
        verdict = ("**Integrity checks failed.** Do not merge." if self.failed else
                   "**Integrity checks passed, with warnings to read.**" if self.warnings else
                   "**All checks passed.**")
        return "\n".join([verdict, *lines]) + "\n"


def within(new, old, drop, rise):
    return old * (1 - drop) <= new <= old * (1 + rise)


def check_schema(report, bundle, raw_text, points):
    section = "Schema"
    report.add(bundle.get("version") == 2, section, f"bundle version is {bundle.get('version')} (expected 2)")
    nodes, edges, records = bundle["nodes"], bundle["edges"], bundle["records"]
    bad_nodes = sum(not NODE_FIELDS <= set(attrs) for _, attrs in nodes)
    report.add(bad_nodes == 0, section, f"{len(nodes):,} nodes, {bad_nodes} missing a required field")
    bad_edges = sum(not EDGE_FIELDS <= set(edge[3]) for edge in edges)
    report.add(bad_edges == 0, section, f"{len(edges):,} edges, {bad_edges} missing a required field")
    bad_records = sum(set(record) != RECORD_FIELDS or record["severity"] not in SEVERITIES
                      or record["source"] not in SOURCES for record in records)
    report.add(bad_records == 0, section,
               f"{len(records):,} collision records, {bad_records} with unexpected fields or values")
    report.add(not EVENT_ID.search(raw_text), section, "no police event ids in the bundle")
    leaked_dates = sum(bool(ISO_DATE.fullmatch(str(value))) for record in records for value in record.values())
    report.add(leaked_dates == 0, section, "no collision dates in the bundle (year and hour only)")
    bad_points = sum(set(point) != POINT_FIELDS for point in points)
    report.add(bad_points == 0 and len(points) == len(records), section,
               f"published collision layer has {len(points):,} points with coordinates, year, and severity only")


def check_counts(report, bundle, previous, quality, previous_quality):
    section = "Row counts"
    meta = bundle["metadata"]
    (south, west), (north, east) = meta["bounds"]
    outside = sum(not (south <= r["lat"] <= north and west <= r["lng"] <= east) for r in bundle["records"])
    report.add(outside == 0, section, f"{outside} collision records outside the map bounds")
    lanes = sum(edge[3]["lane_type"] != "none" for edge in bundle["edges"])
    measured = sum(edge[3]["volume_source"] == "measured" for edge in bundle["edges"])
    ksi = sum(record["source"] != "tps" for record in bundle["records"])
    report.add(ksi > 0 and lanes > 0 and measured > 0, section,
               f"{ksi:,} KSI records, {lanes:,} edges with a bike lane, {measured:,} edges with a count on them")
    merge = quality["collisions"]["merge"]
    report.add(merge["tps_cyclist_collisions"] > 10_000 and merge["ksi_cyclist_collisions"] > 800, section,
               f"citywide sources: {merge['tps_cyclist_collisions']:,} police records, "
               f"{merge['ksi_cyclist_collisions']:,} cyclist KSI collisions")
    if previous is None:
        report.note(section, "no committed bundle to compare with")
        return
    before = previous["metadata"]
    same_map = before.get("bounds") == meta["bounds"]
    if not same_map:
        report.add(False, section, f"map bounds changed from {before.get('bounds')} to {meta['bounds']}: "
                                   "counts are not compared with the previous build", level="WARN")
    checks = [("collision records", len(bundle["records"]), len(previous["records"]), 0.03, 0.15),
              ("KSI records", ksi, sum(r.get("source", "ksi") != "tps" for r in previous["records"]), 0.03, 0.10),
              ("graph nodes", len(bundle["nodes"]), len(previous["nodes"]), 0.10, 0.10),
              ("graph edges", len(bundle["edges"]), len(previous["edges"]), 0.10, 0.10),
              ("edges with a bike lane", lanes,
               sum(edge[3].get("lane_type", "none") != "none" for edge in previous["edges"]), 0.15, 0.25),
              ("edges with a count", measured,
               sum(edge[3].get("volume_source") == "measured" for edge in previous["edges"]), 0.15, 0.30)]
    for name, new, old, drop, rise in checks:
        if not old:
            report.note(section, f"{name}: {new:,} (no earlier figure)")
        elif same_map:
            report.add(within(new, old, drop, rise), section,
                       f"{name}: {old:,} → {new:,} ({100 * (new - old) / old:+.1f}%; allowed −{drop:.0%} to +{rise:.0%})")
        else:
            report.note(section, f"{name}: {old:,} → {new:,}")
    if previous_quality:
        old = previous_quality["collisions"]["merge"]
        for key, label in (("tps_cyclist_collisions", "police records citywide"),
                           ("ksi_cyclist_collisions", "cyclist KSI collisions citywide")):
            report.add(merge[key] >= old[key] * 0.98, section, f"{label}: {old[key]:,} → {merge[key]:,}")


def check_dates(report, bundle, previous, max_source_age_days):
    section = "Date range"
    meta = bundle["metadata"]
    today = datetime.now(timezone.utc).date()
    latest = date.fromisoformat(meta["latest_collision_date"])
    report.add(latest <= today, section, f"latest collision is {latest}, not in the future")
    report.add((today - latest).days <= 400, section,
               f"latest collision is {(today - latest).days} days old (limit 400: the sources lag by months)")
    report.add(meta["years"][0] == 2006, section, f"KSI records start in {meta['years'][0]} (expected 2006)")
    report.add(meta["all_severity_years"][0] == 2014, section,
               f"police all-severity records start in {meta['all_severity_years'][0]} (expected 2014)")
    record_years = [record["year"] for record in bundle["records"]]
    report.add(2006 <= min(record_years) and max(record_years) <= today.year, section,
               f"record years run {min(record_years)}–{max(record_years)}")
    if previous is not None and previous["metadata"].get("latest_collision_date"):
        before = date.fromisoformat(previous["metadata"]["latest_collision_date"])
        report.add(latest >= before, section, f"latest collision did not go backwards ({before} → {latest})")
    updated = meta.get("data_updated")
    if not report.add(bool(updated), section, "the build records when its sources were downloaded"):
        return
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(updated)).days
    if max_source_age_days is None:
        report.note(section, f"stalest source was downloaded {age} days ago ({updated[:10]})")
    else:
        report.add(age <= max_source_age_days, section,
                   f"stalest source was downloaded {age} days ago (limit {max_source_age_days})")
    for name, entry in sorted(meta.get("sources", {}).items()):
        report.note(section, f"{name}: retrieved {str(entry.get('retrieved_at'))[:10]}"
                             + (f", source last refreshed {str(entry['last_refreshed'])[:10]}"
                                if entry.get("last_refreshed") else ""))


def check_quality(report, quality):
    section = "Data quality"
    merge = quality["collisions"]["merge"]
    rate = merge["ksi_matched_to_tps"] / max(merge["ksi_in_overlap_years"], 1)
    report.add(rate >= 0.85, section,
               f"{rate:.0%} of cyclist KSI collisions since 2014 matched a police record (minimum 85%)")
    dropped = merge["tps_unlocated_dropped"] / max(merge["tps_cyclist_collisions"], 1)
    report.add(dropped <= 0.10, section, f"{dropped:.1%} of police records have no location and were dropped (limit 10%)")
    ridership = quality["ridership"]
    hidden = ridership["cross_validation"]["all"]
    report.add(hidden["within_factor_2"] >= 0.50, section,
               f"ridership hidden-count test: {hidden['within_factor_2']:.0%} within a factor of 2 "
               f"(minimum 50%), typical error ×{hidden['median_factor_off']}")
    report.add(ridership["count_years"][1] >= datetime.now(timezone.utc).year - 2, section,
               f"bicycle counts run to {ridership['count_years'][1]}")
    shares = ridership["length_share_by_source"]
    report.note(section, f"street length with a count on it: {shares.get('measured', 0):.0%}; "
                         f"same street: {shares.get('same_street', 0):.0%}; class estimate: {shares.get('class', 0):.0%}")


def check_corrections(report, bundle):
    section = "Lane corrections"
    rows = bundle["metadata"].get("lane_corrections", [])
    if not rows:
        report.note(section, "no corrections in lane_corrections.json")
    for row in rows:
        report.add(not row["matched_nothing"], section,
                   f"`{row['id']}` matches {row['edges_in_stretch']} edges ({row['metres_in_stretch']:,} m)")
        if row["redundant"]:
            report.add(False, section, f"`{row['id']}`: the City's file now agrees. Delete the entry from "
                                       "lane_corrections.json.", level="WARN")
        elif not row["matched_nothing"]:
            report.note(section, f"`{row['id']}`: the City's file still disagrees on {row['edges_corrected']} edges, "
                                 "so the correction is doing work")


def check_targets(report, results, built_at):
    section = "Model targets (backtest)"
    if results is None:
        report.note(section, "no backtest results found")
        return
    if results["data"].get("built_at") != built_at:
        report.add(False, section, "docs/backtest-results.json was not regenerated for this build; "
                                   "run scripts/backtest.py", level="WARN")
        return
    for cut in results["cutoffs"]:
        for pairset in TARGET_PAIRSETS:
            versus = cut["models"]["v4"][pairset]["versus_fastest"]
            beginner, intermediate = versus["beginner"]["adjusted_all"], versus["intermediate"]["adjusted_all"]
            lanes = versus["beginner"]["lane_share"]
            label = f"cutoff {cut['cutoff']}, {pairset}"
            report.add(beginner["ratio_ci95"][1] < 1, section,
                       f"{label}: Beginner rate ×{beginner['ratio']:.2f} of fastest "
                       f"({beginner['ratio_ci95'][0]:.2f}–{beginner['ratio_ci95'][1]:.2f})", level="WARN")
            report.add(lanes["difference"] >= 0, section,
                       f"{label}: Beginner lane share {100 * lanes['difference']:+.1f} points", level="WARN")
            report.add(intermediate["ratio_ci95"][1] < 1, section,
                       f"{label}: Intermediate rate ×{intermediate['ratio']:.2f} "
                       f"({intermediate['ratio_ci95'][0]:.2f}–{intermediate['ratio_ci95'][1]:.2f})", level="WARN")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--report", type=Path, help="Also write the report as Markdown (for a pull request body)")
    parser.add_argument("--max-source-age-days", type=int,
                        help="Fail if any source was downloaded longer ago than this (use in the scheduled build)")
    parser.add_argument("--strict", action="store_true", help="Treat warnings as failures")
    args = parser.parse_args()

    raw = (ROOT / BUNDLE).read_bytes()
    bundle = load_bundle_json(raw)
    old_raw = committed(BUNDLE)
    previous = load_bundle_json(old_raw) if old_raw else None
    if previous is not None and previous.get("version") != 2:
        previous = None
    quality = json.loads((ROOT / "docs/data-quality.json").read_text())
    old_quality = committed("docs/data-quality.json")
    points = json.loads((ROOT / "static/collisions.json").read_text())["risk_points"]
    results_path = ROOT / "docs/backtest-results.json"
    results = json.loads(results_path.read_text()) if results_path.exists() else None

    report = Report()
    check_schema(report, bundle, gzip.decompress(raw).decode("utf-8"), points)
    check_counts(report, bundle, previous, quality, json.loads(old_quality) if old_quality else None)
    check_dates(report, bundle, previous, args.max_source_age_days)
    check_quality(report, quality)
    check_corrections(report, bundle)
    check_targets(report, results, bundle["metadata"]["built_at"])

    text = report.markdown()
    print(text)
    if args.report:
        args.report.write_text(text)
    failed = report.failed or (args.strict and report.warnings)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
