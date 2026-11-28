"""Mock data (§10) so work isn't blocked by part C. Everything is labelled is_mock: true.

The radii are MADE UP for testing. The real levels come from part C.
zones="mock" / sites="mock" create the files on first use.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

from shapely.affinity import translate

from . import geo
from .config import Config, get_config
from .data import load_buildings


def _stretch(geom, radius: float, wind_deg: float | None, stretch: float):
    """Elongate a buffer downwind. wind_deg is meteorological (direction the wind comes FROM)."""
    if wind_deg is None or stretch <= 1:
        return geom
    to = math.radians((wind_deg + 180) % 360)
    off = (stretch - 1) * radius
    return geom.union(translate(geom, off * math.sin(to), off * math.cos(to))).convex_hull


def make_mock_zones(out_path: str | Path | None = None, *, wind_deg: float | None = None,
                    wind_stretch: float = 1.0, now: datetime | None = None, cfg: Config | None = None) -> dict:
    cfg = cfg or get_config()
    mc = cfg["mock"]["zones"]
    now = now or datetime.now(UTC).replace(microsecond=0)
    vf, vt = now, now + timedelta(hours=mc["valid_hours"])
    feats = []
    for b in load_buildings(cfg=cfg).damaged():
        fp = geo.to_metric(b.geometry, cfg)
        radii = {"red": mc["red_buffer_m"].get(b.damage), "orange": mc["orange_buffer_m"],
                 "yellow": mc["yellow_buffer_m"]}
        for level, r in radii.items():
            if r is None:
                continue
            g = _stretch(fp.buffer(r), r, wind_deg, wind_stretch)
            feats.append({
                "type": "Feature",
                "geometry": geo.geojson_geometry(geo.to_wgs84(g, cfg)),
                "properties": {"zone_id": f"mock-{level}-{b.id}", "level": level,
                               "valid_from": vf.isoformat().replace("+00:00", "Z"),
                               "valid_to": vt.isoformat().replace("+00:00", "Z"),
                               "source_building_ids": [b.id],
                               "note": f"MOCK: {b.damage} damage, footprint buffered {r} m"},
            })
    fc = {
        "type": "FeatureCollection",
        "metadata": {
            "schema_version": "1.0",
            "model_run_id": f"mock-{now.strftime('%Y%m%dT%H%M%SZ')}",
            "generated": now.isoformat().replace("+00:00", "Z"),
            "source": "terrashield_routing.mock (NOT the particle model)",
            "is_mock": True,
            "note": ("MOCK zones for testing only. Radii are made up: red = footprint + "
                     f"{mc['red_buffer_m']} m by damage, orange {mc['orange_buffer_m']} m, "
                     f"yellow {mc['yellow_buffer_m']} m. Real levels come from part C."
                     + (f" Stretched downwind (wind from {wind_deg} deg, x{wind_stretch})."
                        if wind_deg is not None else "")),
        },
        "features": feats,
    }
    _write(fc, out_path or cfg.path("danger_zones_mock"))
    return fc


# Mock candidate sites. Locations are arbitrary points inside the prototype routing area
# (routing.yaml -> routing_area, around Pivnichna Saltivka), NOT real sites.
# One is placed deliberately ~200 m from a school in the study area so exclusion can be tested.
_MOCK_SITES = [
    ("mock-se", "MOCK storage south-east", [36.3950, 50.0120], ["storage"], 60000, 45000),
    ("mock-sw", "MOCK storage south-west", [36.3220, 50.0150], ["storage", "recycling"], 40000, 2000),
    ("mock-n", "MOCK storage north", [36.3450, 50.0620], ["storage"], None, None),
    ("mock-e", "MOCK recycling east", [36.3980, 50.0300], ["recycling"], 80000, 80000),
]


def make_mock_sites(out_path: str | Path | None = None, cfg: Config | None = None) -> dict:
    cfg = cfg or get_config()
    bd = load_buildings(cfg=cfg)
    school = next(s for s in bd.sites if s["site"] == "school")
    near = geo.to_wgs84(translate(geo.lonlat_to_metric(school["lon"], school["lat"], cfg), 200, 0), cfg)
    rows = [*_MOCK_SITES, ("mock-near-school", f"MOCK storage 200 m from {school['name']} (must be excluded)",
                           [round(near.x, 6), round(near.y, 6)], ["storage"], 20000, 20000)]
    feats = [{"type": "Feature", "geometry": {"type": "Point", "coordinates": c},
              "properties": {"site_id": sid, "name": n, "accepts": acc, "capacity_t": cap,
                             "remaining_capacity_t": rem, "opening_hours": None, "is_mock": True}}
             for sid, n, c, acc, cap, rem in rows]
    fc = {"type": "FeatureCollection",
          "metadata": {"schema_version": "1.0",
                       "generated": datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                       "source": "terrashield_routing.mock", "is_mock": True,
                       "note": "MOCK sites at arbitrary locations, for testing only."},
          "features": feats}
    _write(fc, out_path or cfg.path("clearance_sites_mock"))
    return fc


def _write(fc: dict, path: str | Path) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(fc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

