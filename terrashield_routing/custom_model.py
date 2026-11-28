"""Build the per-request GraphHopper custom_model (§4.2, §5.1).

GraphHopper rules this follows (checked against 11.1 docs):
- `areas` is a GeoJSON FeatureCollection; each feature is a single Polygon with an `id`,
  referenced in conditions as `in_<id>`.
- `priority` statements multiply; zone layers are non-overlapping, so each level is one statement.
- multiply_by 0 blocks; values stay in [0, 1].
- Nothing is blocked server-side, so every request can choose its own penalties.
"""

from __future__ import annotations

from shapely.geometry import Polygon

from . import geo
from .config import Config
from .zones import LEVELS, ZoneSet


def _feature(area_id: str, poly_metric: Polygon, cfg: Config) -> dict:
    return {
        "type": "Feature",
        "id": area_id,
        "properties": {},
        "geometry": geo.geojson_geometry(geo.to_wgs84(poly_metric, cfg)),
    }


def build_custom_model(
    zones: ZoneSet,
    multipliers: dict[str, float | None],
    cfg: Config,
    overrides: dict[str, float] | None = None,
    extra_areas: list[tuple[str, Polygon, float]] | None = None,
    red_buffer_m: float = 0.0,
) -> dict | None:
    """Return a custom_model dict, or None if nothing is penalised.

    multipliers: level -> multiplier (None or >= 1 = no penalty).
    overrides:   area_id (e.g. "red_3") -> multiplier for that one polygon (E1 origin exit).
    extra_areas: (group, metric polygon, multiplier), e.g. sensitive-site buffers for trucks.
    red_buffer_m: grow blocked red polygons (leak-check retry).
    """
    overrides = overrides or {}
    features: list[dict] = []
    priority: list[dict] = []

    for level in LEVELS:
        mult = multipliers.get(level)
        grouped: list[str] = []
        for i, poly in enumerate(zones.polygons[level]):
            aid = f"{level}_{i}"
            if aid in overrides:
                m = overrides[aid]
                if m < 1:
                    features.append(_feature(aid, poly, cfg))
                    priority.append({"if": f"in_{aid}", "multiply_by": m})
                continue
            if mult is None or mult >= 1:
                continue
            geom = poly.buffer(red_buffer_m) if (level == "red" and red_buffer_m > 0) else poly
            for j, part in enumerate([geom] if geom.geom_type == "Polygon" else list(geom.geoms)):
                pid = aid if j == 0 else f"{aid}_{j}"
                features.append(_feature(pid, part, cfg))
                grouped.append(pid)
        if grouped:
            priority.append({"if": " || ".join(f"in_{a}" for a in grouped), "multiply_by": mult})

    groups: dict[tuple[str, float], list[str]] = {}
    for n, (group, poly, mult) in enumerate(extra_areas or []):
        if mult is None or mult >= 1:
            continue
        aid = f"{group}_{n}"
        features.append(_feature(aid, poly, cfg))
        groups.setdefault((group, mult), []).append(aid)
    for (_, mult), ids in groups.items():
        priority.append({"if": " || ".join(f"in_{a}" for a in ids), "multiply_by": mult})

    if not priority:
        return None
    for st in priority:
        if not 0 <= st["multiply_by"] <= 1:
            raise ValueError(f"multiplier {st['multiply_by']} outside [0, 1]")
    return {"priority": priority, "areas": {"type": "FeatureCollection", "features": features}}
