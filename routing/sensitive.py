"""Build the sensitive-sites file (schools, kindergartens, hospitals, ...) for the routing area.

Pulls schools, kindergartens/childcare, hospitals, clinics, care homes and playgrounds (and
optionally residential buildings) from OpenStreetMap via the Overpass API (the same source the
building file uses), merges them with the sites in the building file and drops duplicates
(< dedupe_distance_m and same category). Output: GeoJSON points with site, name, osm_id, osm_tag, source, lon, lat.
Run via setup(sensitive=True).
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from shapely.geometry import Point, Polygon
from shapely.strtree import STRtree

from . import geo, overpass
from .config import Config, get_config
from .data import load_buildings


def _query(cfg: Config, residential: bool) -> str:
    bb = overpass.bbox_ql(cfg["routing_area"]["bbox"])
    parts = []
    for cat, tags in cfg["sensitive_sites"]["osm_tags"].items():
        if cat == "residential" and not residential:
            continue
        for t in tags:
            k, v = t.split("=", 1)
            parts.append(f'nwr["{k}"="{v}"]({bb});')
    return f'[out:json][timeout:{cfg["overpass"]["timeout_s"]}];({"".join(parts)});out geom;'


def _category(tags: dict, cfg: Config, residential: bool) -> tuple[str, str] | None:
    for cat, tl in cfg["sensitive_sites"]["osm_tags"].items():
        if cat == "residential" and not residential:
            continue
        for t in tl:
            k, v = t.split("=", 1)
            if tags.get(k) == v:
                return cat, t
    return None


def _geometry(el: dict):
    if el["type"] == "node":
        return Point(el["lon"], el["lat"])
    if el["type"] == "way" and el.get("geometry"):
        pts = [(g["lon"], g["lat"]) for g in el["geometry"]]
        if len(pts) >= 4 and pts[0] == pts[-1]:
            poly = Polygon(pts)
            return poly if poly.is_valid else poly.buffer(0)
        return Point(pts[0])
    if el["type"] == "relation" and el.get("bounds"):
        b = el["bounds"]
        return Point((b["minlon"] + b["maxlon"]) / 2, (b["minlat"] + b["maxlat"]) / 2)
    return None


def build_sensitive_sites(out_path: str | Path | None = None, *, residential: bool | None = None,
                          cfg: Config | None = None, overpass_json: dict | None = None) -> dict:
    cfg = cfg or get_config()
    residential = cfg["clearance"]["include_residential"] if residential is None else residential
    if overpass_json is None:
        overpass_json = overpass.query(cfg, _query(cfg, residential))

    feats, metric = [], []
    for el in overpass_json.get("elements", []):
        hit = _category(el.get("tags") or {}, cfg, residential)
        g = _geometry(el)
        if not hit or g is None or g.is_empty:
            continue
        cat, tag = hit
        rp = g.centroid if g.contains(g.centroid) or isinstance(g, Point) else g.representative_point()
        feats.append({"type": "Feature", "geometry": geo.geojson_geometry(g),
                      "properties": {"site": cat, "name": (el.get("tags") or {}).get("name", ""),
                                     "osm_id": f"{el['type'][0]}{el['id']}", "osm_tag": tag, "source": "osm",
                                     "lon": round(rp.x, 6), "lat": round(rp.y, 6)}})
        metric.append((cat, geo.to_metric(g, cfg)))

    # Merge the building-file sites, dropping duplicates of OSM sites (< dedupe distance, same category).
    tree = STRtree([m for _, m in metric]) if metric else None
    dd = cfg["sensitive_sites"]["dedupe_distance_m"]
    for s in load_buildings(cfg=cfg).sites:
        pm = geo.lonlat_to_metric(s["lon"], s["lat"], cfg)
        if tree is not None:
            near = tree.query(pm, predicate="dwithin", distance=dd)
            if any(metric[int(i)][0] == s["site"] for i in near):
                continue
        feats.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [s["lon"], s["lat"]]},
                      "properties": {"site": s["site"], "name": s["name"], "osm_id": None, "osm_tag": None,
                                     "source": "terrashield_buildings", "lon": s["lon"], "lat": s["lat"]}})

    osm_ts = (overpass_json.get("osm3s") or {}).get("timestamp_osm_base")
    fc = {"type": "FeatureCollection",
          "metadata": {"schema_version": "1.0",
                       "generated": datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                       "osm_data_timestamp": osm_ts, "bbox": cfg["routing_area"]["bbox"],
                       "categories": dict(Counter(f["properties"]["site"] for f in feats)),
                       "includes_residential": residential,
                       "attribution": "(c) OpenStreetMap contributors, ODbL-1.0"},
          "features": feats}
    p = Path(out_path or cfg.path("sensitive_sites"))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(fc, ensure_ascii=False) + "\n", encoding="utf-8")
    return fc

