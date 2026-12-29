"""Official data downloads, used only at data-build time. Route requests never import this.

Everything lands in the git-ignored ``data/raw`` folder, with a ``<name>-source.json``
sidecar recording where and when it came from. Raw files can hold police event ids and
person-level rows: they are never committed.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "data" / "raw"
CKAN = "https://ckan0.cf.opendata.inter.prod-toronto.ca/api/3/action/package_show"
# name -> (CKAN package, resource name, file extension)
CKAN_RESOURCES = {
    "ksi": ("motor-vehicle-collisions-involving-killed-or-seriously-injured-persons",
            "Motor Vehicle Collisions with KSI Data - 4326.csv", "csv"),
    "cycling": ("cycling-network", "cycling-network - 4326.geojson", "geojson"),
    "tmc": ("traffic-volumes-at-intersections-for-all-modes", "tmc_summary_data.csv", "csv"),
    "counters-locations": ("permanent-bicycle-counters", "cycling_permanent_counts_locations.csv", "csv"),
    "counters-daily": ("permanent-bicycle-counters", "cycling_permanent_counts_daily.csv", "csv"),
    # One recent year of 15-minute bins is enough for the hour-of-day profile.
    "counters-15min": ("permanent-bicycle-counters", "cycling_permanent_counts_15min_2024_2025.csv", "csv"),
}
CATALOGUE = "https://open.toronto.ca/dataset/{}/"
TPS_LAYER = ("https://services.arcgis.com/S9th0jAJ7bqgIRjw/ArcGIS/rest/services/"
             "Traffic_Collisions_Open_Data/FeatureServer/0")
TPS_PAGE = 2000                       # the layer's maxRecordCount
TPS_FIELDS = ("OBJECTID,EVENT_UNIQUE_ID,OCC_DATE,OCC_YEAR,OCC_HOUR,FATALITIES,INJURY_COLLISIONS,"
              "FTR_COLLISIONS,PD_COLLISIONS,LONG_WGS84,LAT_WGS84,AUTOMOBILE,MOTORCYCLE,BICYCLE,PEDESTRIAN")
# Fields the build depends on. A schema change must fail loudly, not silently drop records.
TPS_REQUIRED = {"OBJECTID", "EVENT_UNIQUE_ID", "OCC_DATE", "OCC_YEAR", "OCC_HOUR", "FATALITIES",
                "INJURY_COLLISIONS", "LONG_WGS84", "LAT_WGS84", "BICYCLE"}


def _sidecar(name, **details):
    (RAW / f"{name}-source.json").write_text(json.dumps(
        {**details, "retrieved_at": datetime.now(timezone.utc).isoformat()}, indent=2))


def _get(url, session=None, **kwargs):
    """GET with a few retries: the open-data hosts drop the odd connection."""
    last = None
    for attempt in range(4):
        try:
            response = (session or requests).get(url, timeout=180, **kwargs)
            response.raise_for_status()
            return response
        except requests.RequestException as error:
            last = error
            time.sleep(2 * (attempt + 1))
    raise last


def download(name, refresh=False):
    """One City of Toronto open-data resource, cached in data/raw."""
    package_id, resource_name, extension = CKAN_RESOURCES[name]
    target = RAW / f"{name}.{extension}"
    if target.exists() and not refresh:
        return target
    RAW.mkdir(parents=True, exist_ok=True)
    package = _get(CKAN, params={"id": package_id}).json()["result"]
    matches = [r for r in package["resources"] if r["name"].lower() == resource_name.lower()]
    if not matches:
        raise RuntimeError(f"{package_id}: resource {resource_name!r} is gone; inspect the package.")
    resource = matches[0]
    print(f"Downloading {resource['name']}", flush=True)
    result = _get(resource["url"])
    partial = target.with_suffix(".tmp")
    partial.write_bytes(result.content)
    partial.replace(target)
    _sidecar(name, url=resource["url"], resource_id=resource["id"], package=package_id,
             licence=package.get("license_title") or package.get("license_id"),
             package_modified=package.get("metadata_modified"),
             last_refreshed=package.get("last_refreshed"))
    return target


def download_tps_cyclist(refresh=False):
    """Every Toronto Police collision record flagged BICYCLE = 'YES', all severities.

    The layer returns at most 2,000 rows per request, so page by OBJECTID order until a
    short page. The count is checked against the server's own count so a dropped page
    cannot pass silently.
    """
    target = RAW / "tps-cyclist.json"
    if target.exists() and not refresh:
        return target
    RAW.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    layer = _get(TPS_LAYER, session, params={"f": "json"}).json()
    fields = {field["name"] for field in layer.get("fields", [])}
    missing = TPS_REQUIRED - fields
    if missing:
        raise RuntimeError(f"Toronto Police collisions layer lost fields: {sorted(missing)}")
    where = "BICYCLE='YES'"
    expected = _get(f"{TPS_LAYER}/query", session,
                    params={"where": where, "returnCountOnly": "true", "f": "json"}).json()["count"]
    rows = []
    while True:
        page = _get(f"{TPS_LAYER}/query", session, params={
            "where": where, "outFields": TPS_FIELDS, "orderByFields": "OBJECTID",
            "resultOffset": len(rows), "resultRecordCount": TPS_PAGE,
            "returnGeometry": "false", "f": "json"}).json()
        if "error" in page:
            raise RuntimeError(f"Toronto Police collisions query failed: {page['error']}")
        features = page.get("features", [])
        rows.extend(feature["attributes"] for feature in features)
        print(f"Toronto Police cyclist collisions: {len(rows):,} / {expected:,}", flush=True)
        if len(features) < TPS_PAGE:
            break
    if len(rows) != expected or len({row["OBJECTID"] for row in rows}) != len(rows):
        raise RuntimeError(f"Paging returned {len(rows)} rows, expected {expected} distinct.")
    partial = target.with_suffix(".tmp")
    partial.write_text(json.dumps(rows, separators=(",", ":")))
    partial.replace(target)
    _sidecar("tps-cyclist", url=TPS_LAYER, rows=len(rows),
             licence="Open Government Licence - Ontario",
             data_last_edit=(layer.get("editingInfo") or {}).get("dataLastEditDate"))
    return target
