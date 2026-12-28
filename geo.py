"""Shared map projection: WGS84 longitude/latitude to UTM zone 17N metres."""
from pyproj import Transformer

PROJECT = Transformer.from_crs(4326, 26917, always_xy=True)
