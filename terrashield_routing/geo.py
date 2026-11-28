"""All coordinate handling (§4.3).

External I/O: GeoJSON, EPSG:4326, [lon, lat]. Metric work: EPSG:32637 (UTM 37N).
Every transform in the package goes through this module.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache

import numpy as np
import shapely
from pyproj import Transformer
from shapely.geometry import Point, box, mapping
from shapely.geometry.base import BaseGeometry

from .config import Config
from .messages import RoutingError

LonLat = tuple[float, float]


@lru_cache(maxsize=4)
def _transformer(src: str, dst: str) -> Transformer:
    return Transformer.from_crs(src, dst, always_xy=True)  # always_xy: (lon, lat) order


def _apply(geom: BaseGeometry, src: str, dst: str) -> BaseGeometry:
    t = _transformer(src, dst)

    def fn(coords: np.ndarray) -> np.ndarray:
        x, y = t.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    return shapely.transform(geom, fn)


def lonlat_array_to_metric(lonlat: np.ndarray, cfg: Config) -> np.ndarray:
    """N x 2 array of [lon, lat] -> N x 2 array of metric x, y."""
    t = _transformer(cfg["crs"]["external"], cfg["crs"]["metric"])
    x, y = t.transform(lonlat[:, 0], lonlat[:, 1])
    return np.column_stack([x, y])


def to_metric(geom: BaseGeometry, cfg: Config) -> BaseGeometry:
    return _apply(geom, cfg["crs"]["external"], cfg["crs"]["metric"])


def to_wgs84(geom: BaseGeometry, cfg: Config) -> BaseGeometry:
    return _apply(geom, cfg["crs"]["metric"], cfg["crs"]["external"])


def lonlat_to_metric(lon: float, lat: float, cfg: Config) -> Point:
    return to_metric(Point(lon, lat), cfg)


def distance_m(a: LonLat, b: LonLat, cfg: Config) -> float:
    return lonlat_to_metric(*a, cfg).distance(lonlat_to_metric(*b, cfg))


def routing_area(cfg: Config) -> BaseGeometry:
    """The routing area as a WGS84 box."""
    return box(*cfg["routing_area"]["bbox"])


def parse_point(value, name: str = "point") -> LonLat:
    """Accept [lon, lat], (lon, lat), {"lon":..,"lat":..}, a GeoJSON Point or a Point Feature."""
    try:
        if isinstance(value, dict):
            if value.get("type") == "Feature":
                value = value["geometry"]
            if value.get("type") == "Point":
                value = value["coordinates"]
            elif "lon" in value and "lat" in value:
                value = (value["lon"], value["lat"])
        if isinstance(value, Point):
            value = (value.x, value.y)
        if not isinstance(value, Sequence) or len(value) < 2:
            raise ValueError
        lon, lat = float(value[0]), float(value[1])
    except (TypeError, ValueError, KeyError):
        raise RoutingError("INVALID_INPUT", {"name": name}, reason=f"{name} must be [lon, lat]") from None
    if not (-180 <= lon <= 180 and -90 <= lat <= 90):
        raise RoutingError("INVALID_INPUT", {"name": name}, reason=f"{name} out of range")
    return lon, lat


def check_point(value, cfg: Config, name: str = "point") -> LonLat:
    """Parse a point and reject lat/lon swaps and points outside the routing area (E7)."""
    lon, lat = parse_point(value, name)
    lo0, la0, lo1, la1 = cfg["routing_area"]["bbox"]
    inside = lo0 <= lon <= lo1 and la0 <= lat <= la1
    swapped_inside = lo0 <= lat <= lo1 and la0 <= lon <= la1
    if not inside:
        if swapped_inside:
            raise RoutingError("LATLON_SWAPPED", {"name": name, "point": [lon, lat]}, name=name)
        pt = [round(lon, 3), round(lat, 3)]
        raise RoutingError("POINT_OUT_OF_AREA", {"name": name, "point": [lon, lat]}, name=name, point=pt)
    return lon, lat


def round_coords(coords: Sequence[Sequence[float]], ndigits: int = 6) -> list[list[float]]:
    return [[round(float(c[0]), ndigits), round(float(c[1]), ndigits)] for c in coords]


def geojson_geometry(geom: BaseGeometry, ndigits: int = 6) -> dict:
    """WGS84 shapely geometry -> GeoJSON dict with rounded coordinates (topology unchanged)."""

    def rnd(c):
        if isinstance(c[0], (int, float)):
            return [round(float(c[0]), ndigits), round(float(c[1]), ndigits)]
        return [rnd(x) for x in c]

    m = mapping(geom)
    return {"type": m["type"], "coordinates": rnd(m["coordinates"])}
