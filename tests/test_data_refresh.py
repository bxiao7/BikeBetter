"""The build's sanity checks and the scheduled refresh workflow."""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import check_data

# --- sanity checks --------------------------------------------------------------------------

def tiny_bundle(**metadata):
    node = {"x": -79.39, "y": 43.66, "junction": 1, "junction_volume": 100.0, "junction_volume_source": "measured"}
    edge = {"length": 100.0, "lane_multiplier": 0.55, "lane_type": "protected", "road_class": "minor",
            "bike_volume": 500.0, "volume_source": "measured"}
    record = {"lat": 43.66, "lng": -79.39, "year": 2024, "hour": 8, "fatal": False, "severity": "injury",
              "source": "tps", "id": "0"}
    return {"version": 2, "nodes": [[1, node], [2, dict(node)]], "edges": [[1, 2, 0, edge]],
            "records": [record, {**record, "id": "1", "severity": "major", "source": "both"}],
            "metadata": {"bounds": [[43.6, -79.5], [43.7, -79.3]], "years": [2006, 2026],
                         "all_severity_years": [2014, 2026], "latest_collision_date": "2026-09-30",
                         "built_at": "2026-12-28T00:00:00+00:00", **metadata}}


def points(bundle):
    return [{"lat": r["lat"], "lng": r["lng"], "year": r["year"], "severity": "injury"} for r in bundle["records"]]


def outcome(report):
    return [level for level, _, _ in report.rows]


def test_schema_check_passes_a_clean_bundle_and_catches_leaks_and_missing_fields():
    bundle = tiny_bundle()
    report = check_data.Report()
    check_data.check_schema(report, bundle, json.dumps(bundle), points(bundle))
    assert set(outcome(report)) == {"ok"}
    leaky = tiny_bundle()
    leaky["records"][0]["id"] = "tps:GO-20241234567"
    assert not check_data.EVENT_ID.search('"url":"https://open.toronto.ca/dataset/x"')      # not a false alarm
    leaky["records"][1]["date"] = "2024-06-01"
    del leaky["edges"][0][3]["bike_volume"]
    del leaky["nodes"][0][1]["junction"]
    report = check_data.Report()
    check_data.check_schema(report, leaky, json.dumps(leaky), points(leaky)[:1])
    assert len(report.failed) == 6 and "police event ids" in " ".join(row[2] for row in report.failed)


def quality(matched=95, overlap=100, tps=13000, ksi=900):
    return {"collisions": {"merge": {"tps_cyclist_collisions": tps, "ksi_cyclist_collisions": ksi,
                                     "ksi_matched_to_tps": matched, "ksi_in_overlap_years": overlap,
                                     "tps_unlocated_dropped": 800}},
            "ridership": {"cross_validation": {"all": {"within_factor_2": 0.65, "median_factor_off": 1.5}},
                          "count_years": [2010, 2026],
                          "length_share_by_source": {"measured": 0.3, "same_street": 0.2, "class": 0.45}}}


def test_row_counts_must_not_collapse_between_builds():
    previous = tiny_bundle()
    previous["records"] = previous["records"] * 50
    steady = tiny_bundle()
    steady["records"] = steady["records"] * 51
    report = check_data.Report()
    check_data.check_counts(report, steady, previous, quality(), quality())
    assert not report.failed
    collapsed = tiny_bundle()
    collapsed["records"] = collapsed["records"] * 30            # 40% of the collisions gone
    report = check_data.Report()
    check_data.check_counts(report, collapsed, previous, quality(), quality())
    assert any("collision records" in row[2] for row in report.failed)
    report = check_data.Report()
    check_data.check_counts(report, steady, previous, quality(tps=9000), quality())    # a short download
    assert any("police records" in row[2] for row in report.failed)


def test_a_changed_map_is_flagged_instead_of_failing_the_count_comparison():
    previous = tiny_bundle()
    wider = tiny_bundle()
    wider["metadata"]["bounds"] = [[43.6, -79.6], [43.7, -79.3]]
    wider["records"] = wider["records"] * 3
    report = check_data.Report()
    check_data.check_counts(report, wider, previous, quality(), quality())
    assert not report.failed and any("map bounds changed" in row[2] for row in report.warnings)


def test_dates_must_be_plausible_and_must_not_go_backwards():
    previous = tiny_bundle()
    stale = tiny_bundle(latest_collision_date="2026-06-30", data_updated="2026-01-01T00:00:00+00:00")
    report = check_data.Report()
    check_data.check_dates(report, stale, previous, max_source_age_days=2)
    failed = " ".join(row[2] for row in report.failed)
    assert "went backwards" not in failed and "did not go backwards" in failed and "downloaded" in failed
    future = tiny_bundle(latest_collision_date="2999-01-01", data_updated="2026-12-28T00:00:00+00:00")
    report = check_data.Report()
    check_data.check_dates(report, future, None, None)
    assert any("not in the future" in row[2] for row in report.failed)


def test_quality_thresholds():
    report = check_data.Report()
    check_data.check_quality(report, quality())
    assert not report.failed
    report = check_data.Report()
    check_data.check_quality(report, quality(matched=60))
    assert any("matched a police record" in row[2] for row in report.failed)


def target_results(beginner_high, built_at="2026-12-28T00:00:00+00:00"):
    def versus(high):
        rate = {"ratio": 0.8, "ratio_ci95": [0.7, high]}
        return {"adjusted_all": rate, "lane_share": {"difference": 0.1}}
    pairs = {"versus_fastest": {"beginner": versus(beginner_high), "intermediate": versus(0.9)}}
    return {"data": {"built_at": built_at},
            "cutoffs": [{"cutoff": 2018, "models": {"v4": {"random": pairs, "landmarks": pairs}}}]}


def test_missed_model_targets_warn_but_do_not_block_a_refresh():
    bundle = tiny_bundle()
    report = check_data.Report()
    check_data.check_targets(report, target_results(0.9), bundle["metadata"]["built_at"])
    assert not report.failed and not report.warnings
    report = check_data.Report()
    check_data.check_targets(report, target_results(1.05), bundle["metadata"]["built_at"])
    assert not report.failed and len(report.warnings) == 2
    report = check_data.Report()
    check_data.check_targets(report, target_results(0.9, built_at="older"), bundle["metadata"]["built_at"])
    assert "not regenerated" in report.warnings[0][2]
    assert "Integrity checks passed, with warnings" in report.markdown()


def test_the_committed_build_passes_its_own_integrity_checks():
    import gzip
    raw = (ROOT / check_data.BUNDLE).read_bytes()
    bundle = check_data.load_bundle_json(raw)
    published = json.loads((ROOT / "static/collisions.json").read_text())["risk_points"]
    data_quality = json.loads((ROOT / "docs/data-quality.json").read_text())
    report = check_data.Report()
    check_data.check_schema(report, bundle, gzip.decompress(raw).decode(), published)
    check_data.check_counts(report, bundle, None, data_quality, None)
    check_data.check_dates(report, bundle, None, None)
    check_data.check_quality(report, data_quality)
    check_data.check_corrections(report, bundle)
    assert report.failed == []


# --- the scheduled workflow -------------------------------------------------------------------

WORKFLOW = (ROOT / ".github/workflows/refresh-data.yml").read_text()
# What the workflow runs: no comments, and no lines that only print the pull request's text.
COMMANDS = "\n".join(line for line in WORKFLOW.splitlines()
                     if not line.strip().startswith(("#", "echo ")))


def test_the_refresh_workflow_only_proposes_and_never_merges_or_deploys():
    assert "gh pr create" in COMMANDS
    for forbidden in ("gh pr merge", "--auto", "--admin", "vercel", "git merge", "deploy"):
        assert forbidden not in COMMANDS.lower(), forbidden
    pushes = re.findall(r"git push[^\n]*", COMMANDS)
    assert pushes == ['git push --force origin "$BRANCH"']          # its own branch, nothing else
    assert "BRANCH: data-refresh" in COMMANDS
    assert re.search(r"permissions:\s*\n\s*contents: write[^\n]*\n\s*pull-requests: write", COMMANDS)


def test_the_refresh_workflow_rebuilds_checks_and_tests_before_the_pull_request():
    order = [COMMANDS.index(step) for step in ("prepare_data.py --refresh", "export_routing_bundle.py",
                                               "scripts/check_data.py", "pytest", "gh pr create")]
    assert order == sorted(order)
    assert "schedule:" in COMMANDS and "workflow_dispatch:" in COMMANDS


def test_third_party_actions_are_pinned_to_a_commit():
    uses = re.findall(r"uses:\s*(\S+)", COMMANDS)
    assert uses and all(re.fullmatch(r"actions/[\w-]+@[0-9a-f]{40}", item) for item in uses)


def test_the_workflow_commits_only_build_outputs():
    added = re.search(r"git add ([^\n]*\\\n[^\n]*|[^\n]*)", COMMANDS).group(1)
    assert "data/" not in added.replace("routing-data", "") and ".env" not in added
    for path in ("routing-data", "static/collisions.json", "docs/data-quality.json"):
        assert path in added
    ignored = (ROOT / ".gitignore").read_text().split()
    assert "data/" in ignored
