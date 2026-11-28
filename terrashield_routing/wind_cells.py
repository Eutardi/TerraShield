"""Adapter for part C's own export: layers/wind/wind_zones.geojson (scripts/terrashield_multiday_3d_v2.py,
export_zones()).

Part C writes square cells (metadata.cell_m, usually 20 m) with one value per model day:
`air_d<N>` = mean air concentration 8-16 h in the breathing layer, f/cc (highest value in the cell).
This module turns those cells into the zone format zones.normalize() reads (red/orange/yellow
(Multi)Polygons with valid_from/valid_to).

Part D does not choose the levels: the thresholds live in routing.yaml -> zones.wind_cells and
are the team's values, the same ones index.html uses (LIMIT_HIGH, LIMIT_LOW).
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone

from shapely.geometry import mapping, shape
from shapely.ops import unary_union

from .config import Config

LEVEL_ORDER = ("red", "orange", "yellow")


def is_wind_cells(fc: dict) -> bool:
    """True for part C's cell file: metadata.cell_m + days, and features without `level`."""
    if not isinstance(fc, dict) or fc.get("type") != "FeatureCollection":
        return False
    meta = fc.get("metadata") or {}
    feats = fc.get("features") or []
    return ("cell_m" in meta and "days" in meta
            and not any("level" in (f.get("properties") or {}) for f in feats[:50]))


def _level(value, thresholds: dict) -> str | None:
    if value is None or value != value:            # None or NaN
        return None
    for lv in LEVEL_ORDER:
        t = thresholds.get(lv)
        if t is not None and value >= t:
            return lv
    return None


def wind_cells_to_zones(fc: dict, cfg: Config) -> dict:
    """Convert part C's cell FeatureCollection into the zone format (one feature per day and level)."""
    wc = cfg["zones"]["wind_cells"]
    thresholds, prefix = wc["thresholds_f_cc"], wc["value_prefix"]
    meta = fc.get("metadata") or {}
    days = meta.get("days") or []
    w0, w1 = (meta.get("work_hours") or wc["default_work_hours"])[:2]
    tz = timezone(timedelta(hours=wc["utc_offset_hours"]))

    cells: dict[tuple[int, str], list] = {}
    bounds = None
    for f in fc.get("features") or []:
        props = f.get("properties") or {}
        geom = None
        for d in range(len(days)):
            lv = _level(props.get(f"{prefix}{d + 1}"), thresholds)
            if lv is None:
                continue
            geom = geom or shape(f["geometry"])
            cells.setdefault((d, lv), []).append(geom)
        if geom is not None or bounds is None:
            b = shape(f["geometry"]).bounds
            bounds = b if bounds is None else (min(bounds[0], b[0]), min(bounds[1], b[1]),
                                               max(bounds[2], b[2]), max(bounds[3], b[3]))

    def utc(day: str, hour: int) -> str:
        local = datetime.fromisoformat(day).replace(hour=hour, tzinfo=tz)
        return local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    features = []
    for (d, lv), geoms in sorted(cells.items(), key=lambda kv: (kv[0][0], LEVEL_ORDER.index(kv[0][1]))):
        features.append({"type": "Feature", "geometry": mapping(unary_union(geoms)), "properties": {
            "zone_id": f"day{d + 1}-{lv}", "level": lv,
            "valid_from": utc(days[d], w0), "valid_to": utc(days[d], w1),
            "source_building_ids": list(meta.get("source_buildings") or []),
            "note": f"{days[d]} (local), mean air {w0}-{w1} h, {len(geoms)} cells",
        }})

    digest = hashlib.sha256(json.dumps(fc.get("features"), sort_keys=True).encode()).hexdigest()[:12]
    th = ", ".join(f"{lv} >= {thresholds[lv]:g}" for lv in LEVEL_ORDER if thresholds.get(lv) is not None)
    scenario = meta.get("scenario")
    return {"type": "FeatureCollection", "metadata": {
        "schema_version": "1.0",
        "model_run_id": f"wind-cells-{days[0] if days else 'nodate'}-{digest}",
        "generated": meta.get("generated"),         # part C writes none -> ZONES_STALE (honest)
        "source": f"{meta.get('model', 'part C wind model')} via wind_zones.geojson "
                  f"({meta.get('cell_m')} m cells, {prefix}N f/cc); levels: {th}",
        "is_mock": bool(meta.get("is_mock", scenario is not None)),   # hypothetical scenario = test data
        "bbox": [round(v, 6) for v in bounds] if bounds else None,
        "converted_from": "part C wind_zones.geojson (terrashield_routing.wind_cells)",
        "scenario": scenario,
        "days_local": days,
        "note": meta.get("disclaimer"),
    }, "features": features}
