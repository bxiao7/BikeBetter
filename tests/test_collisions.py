"""All-severity police collisions: parsing, and deduplication against the KSI records."""
from dataclasses import asdict
from datetime import datetime, timezone
import gzip

import networkx as nx
import pytest

import sources
from collisions import merge_collisions, parse_tps
from graph_bundle import export_bundle
from routing import Collision


def occ(day, hour_utc=5):
    """OCC_DATE as the police layer stores it: local midnight in UTC milliseconds."""
    return int(datetime(*day, hour_utc, tzinfo=timezone.utc).timestamp() * 1000)


def tps_row(event, day=(2020, 6, 1), hour="8", lat=43.66, lng=-79.39, injury="YES", fatal=0, bicycle="YES"):
    return {"OBJECTID": 1, "EVENT_UNIQUE_ID": event, "OCC_DATE": occ(day), "OCC_YEAR": str(day[0]),
            "OCC_HOUR": hour, "FATALITIES": fatal, "INJURY_COLLISIONS": injury,
            "LAT_WGS84": lat, "LONG_WGS84": lng, "BICYCLE": bicycle}


def ksi(identifier, date="2020-06-01", hour=8, lat=43.66, lng=-79.39, fatal=False):
    return Collision(identifier, lat, lng, int(date[:4]), hour, fatal,
                     severity="fatal" if fatal else "major", source="ksi", date=date)


def test_parse_keeps_local_date_severity_and_flags_missing_coordinates():
    rows = [tps_row("GO-1"), tps_row("GO-2", lat=0, lng=0, injury="NO"),
            tps_row("GO-3", fatal=1, hour=""), tps_row("GO-4", bicycle="NO"),
            tps_row("GO-5", day=(2020, 7, 1)) | {"OCC_DATE": occ((2020, 7, 1), 4)}]  # daylight time
    parsed = parse_tps(rows)
    assert [row["event"] for row in parsed] == ["GO-1", "GO-2", "GO-3", "GO-5"]
    assert [row["severity"] for row in parsed] == ["injury", "pdo", "fatal", "injury"]
    assert parsed[0]["date"].isoformat() == "2020-06-01" and parsed[3]["date"].isoformat() == "2020-07-01"
    assert parsed[1]["lat"] is None and parsed[2]["hour"] is None


def test_same_date_hour_and_place_is_one_event_with_the_ksi_location():
    near = tps_row("GO-1", lat=43.6603, lng=-79.39)                 # ~33 m: the intersection offset
    records, stats = merge_collisions([ksi("2020:1")], parse_tps([near]))
    assert len(records) == 1 and stats["ksi_matched_to_tps"] == 1
    assert records[0].id == "2020:1" and records[0].source == "both" and records[0].severity == "major"
    assert (records[0].lat, records[0].lng) == (43.66, -79.39)


@pytest.mark.parametrize("change", [{"day": (2020, 6, 2)}, {"hour": "11"}, {"lat": 43.67}])
def test_a_different_day_hour_or_place_stays_a_separate_event(change):
    records, stats = merge_collisions([ksi("2020:1")], parse_tps([tps_row("GO-1", **change)]))
    assert stats["ksi_matched_to_tps"] == 0
    assert sorted(record.source for record in records) == ["ksi", "tps"]


def test_matching_is_one_to_one_and_takes_the_nearest():
    rows = [tps_row("GO-far", lat=43.6610), tps_row("GO-near", lat=43.6601)]
    records, stats = merge_collisions([ksi("2020:1")], parse_tps(rows))
    assert stats["ksi_matched_to_tps"] == 1
    assert sorted(record.id for record in records) == ["2020:1", "tps:GO-far"]


def test_police_record_without_coordinates_matches_only_when_unambiguous():
    unlocated = tps_row("GO-1", lat=0, lng=0)
    records, stats = merge_collisions([ksi("2020:1")], parse_tps([unlocated]))
    assert stats["ksi_matched_to_unlocated_tps"] == 1 and [r.source for r in records] == ["both"]
    two = [tps_row("GO-1", lat=0, lng=0), tps_row("GO-2", lat=0, lng=0)]
    records, stats = merge_collisions([ksi("2020:1")], parse_tps(two))
    assert stats["ksi_matched_to_unlocated_tps"] == 0 and stats["tps_unlocated_dropped"] == 2
    assert [r.source for r in records] == ["ksi"]         # unlocated police records cannot be mapped


def test_fatal_records_match_across_the_larger_police_offset():
    far = tps_row("GO-1", lat=43.667, fatal=1)                       # ~780 m away
    records, stats = merge_collisions([ksi("2020:1", fatal=True)], parse_tps([far]))
    assert stats["ksi_matched_to_tps"] == 1 and records[0].fatal
    records, stats = merge_collisions([ksi("2020:1")], parse_tps([far]))      # KSI record not fatal
    assert stats["ksi_matched_to_tps"] == 0


def test_ksi_flag_and_public_severity():
    records, _ = merge_collisions([ksi("2020:1")], parse_tps([tps_row("GO-9", day=(2021, 1, 1), injury="NO")]))
    by_source = {record.source: record for record in records}
    assert by_source["ksi"].ksi and not by_source["tps"].ksi
    assert by_source["ksi"].public()["severity"] == "serious"
    assert by_source["tps"].public()["severity"] == "pdo"
    assert Collision("old", 43.66, -79.39, 2010, 8, False).ksi       # records from older builds


def test_police_event_ids_and_dates_never_reach_the_public_bundle(tmp_path):
    records, _ = merge_collisions([], parse_tps([tps_row("GO-20201234567")]))
    graph = nx.MultiDiGraph()
    graph.add_node(1, x=-79.39, y=43.66, collision_ids=[records[0].id])
    path = tmp_path / "bundle.json.gz"
    export_bundle({"graph": graph, "records": [asdict(r) for r in records], "metadata": {}}, path)
    raw = gzip.decompress(path.read_bytes()).decode()
    assert "GO-20201234567" not in raw and "2020-06-01" not in raw and '"severity":"injury"' in raw


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


def fake_layer(total, drop_page=None, fields=sources.TPS_REQUIRED):
    """A stand-in for the police layer: `total` rows, at most TPS_PAGE per request."""
    def get(url, session=None, params=None, **kwargs):
        if not url.endswith("/query"):
            return FakeResponse({"fields": [{"name": name} for name in fields], "editingInfo": {}})
        if params.get("returnCountOnly"):
            return FakeResponse({"count": total})
        start = params["resultOffset"]
        size = min(sources.TPS_PAGE, total - start)
        if drop_page is not None and start == drop_page:
            size -= 1
        return FakeResponse({"features": [{"attributes": {"OBJECTID": start + i}} for i in range(size)]})
    return get


def test_download_pages_past_the_2000_row_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "RAW", tmp_path)
    monkeypatch.setattr(sources, "_get", fake_layer(4500))
    import json
    assert len(json.loads(sources.download_tps_cyclist().read_text())) == 4500


def test_download_fails_loudly_on_a_short_page_or_a_changed_schema(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "RAW", tmp_path)
    monkeypatch.setattr(sources, "_get", fake_layer(4500, drop_page=2000))
    with pytest.raises(RuntimeError, match="expected 4500"):
        sources.download_tps_cyclist()
    monkeypatch.setattr(sources, "_get", fake_layer(10, fields=sources.TPS_REQUIRED - {"BICYCLE"}))
    with pytest.raises(RuntimeError, match="BICYCLE"):
        sources.download_tps_cyclist()
    assert not (tmp_path / "tps-cyclist.json").exists()
