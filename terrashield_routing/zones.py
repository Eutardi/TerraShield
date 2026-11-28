"""Danger zones from part C (§3.2): load, validate tolerantly, normalise, version.

Part D never decides levels. It only:
- keeps zones valid at the relevant time,
- resolves overlaps (worst wins): red, orange - red, yellow - (red | orange),
- repairs geometry, splits MultiPolygons, simplifies without ever shrinking red,
- computes `zones_version`.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Any

import httpx
import shapely
from shapely.geometry import Polygon, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union
from shapely.prepared import prep

from . import geo
from .config import Config, get_config
from .messages import Warning, warn
from .wind_cells import is_wind_cells, wind_cells_to_zones

LEVELS = ("red", "orange", "yellow")
LEVEL_RANK = {"none": 0, "yellow": 1, "orange": 2, "red": 3}


def parse_time(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def polygon_parts(geom: BaseGeometry) -> list[Polygon]:
    """All Polygon parts of any geometry (drops points/lines left by make_valid)."""
    if geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom]
    if hasattr(geom, "geoms"):
        return [p for g in geom.geoms for p in polygon_parts(g)]
    return []


@dataclass
class ZoneSet:
    """Normalised, non-overlapping zone polygons in metric CRS (EPSG:32637)."""

    polygons: dict[str, list[Polygon]]
    cfg: Config
    metadata: dict[str, Any] = field(default_factory=dict)
    version: str = "none"
    generated: datetime | None = None
    is_mock: bool = False
    available: bool = True
    unavailable_reason: str = ""
    stale_reasons: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    valid_to: datetime | None = None
    evaluated_at: datetime | None = None

    # ---- construction -------------------------------------------------------------
    @classmethod
    def unavailable(cls, reason: str, cfg: Config, at: datetime | None = None) -> ZoneSet:
        return cls({lv: [] for lv in LEVELS}, cfg, available=False, unavailable_reason=reason,
                   evaluated_at=at)

    # ---- queries -------------------------------------------------------------------
    def area_ids(self, level: str) -> list[str]:
        return [f"{level}_{i}" for i in range(len(self.polygons[level]))]

    def polygon(self, area_id: str) -> Polygon:
        level, i = area_id.rsplit("_", 1)
        return self.polygons[level][int(i)]

    @cached_property
    def _unions(self) -> dict[str, BaseGeometry]:
        return {lv: unary_union(self.polygons[lv]) for lv in LEVELS}

    def union(self, level: str) -> BaseGeometry:
        return self._unions[level]

    @cached_property
    def _prepared(self):
        return {lv: prep(self._unions[lv]) for lv in LEVELS}

    def level_at(self, pt_metric: BaseGeometry) -> str:
        for lv in LEVELS:
            if not self._unions[lv].is_empty and self._prepared[lv].intersects(pt_metric):
                return lv
        return "none"

    def containing(self, pt_metric: BaseGeometry, level: str) -> list[str]:
        return [f"{level}_{i}" for i, p in enumerate(self.polygons[level]) if p.intersects(pt_metric)]

    @property
    def polygon_count(self) -> int:
        return sum(len(v) for v in self.polygons.values())

    def has(self, level: str) -> bool:
        return bool(self.polygons[level])

    # ---- reporting -----------------------------------------------------------------
    def warnings(self) -> list[Warning]:
        out: list[Warning] = []
        if not self.available:
            out.append(warn("ZONES_UNAVAILABLE", reason=self.unavailable_reason))
        out.extend(warn("ZONES_STALE", reason=r) for r in self.stale_reasons)
        if self.is_mock:
            out.append(warn("ZONES_MOCK"))
        if self.problems:
            out.append(warn("ZONES_INVALID_FEATURES", count=len(self.problems)))
        return out

    def meta(self) -> dict[str, Any]:
        return {
            "zones_version": self.version,
            "zones_generated": self.generated.isoformat() if self.generated else None,
            "zones_is_mock": self.is_mock,
            "zones_available": self.available,
            "zones_valid_to": self.valid_to.isoformat() if self.valid_to else None,
            "model_run_id": self.metadata.get("model_run_id"),
        }

    def to_geojson(self) -> dict:
        feats = []
        for lv in LEVELS:
            for i, p in enumerate(self.polygons[lv]):
                feats.append({
                    "type": "Feature",
                    "geometry": geo.geojson_geometry(geo.to_wgs84(p, self.cfg)),
                    "properties": {"area_id": f"{lv}_{i}", "level": lv},
                })
        return {
            "type": "FeatureCollection",
            "metadata": {**self.meta(), "problems": self.problems,
                         "stale_reasons": self.stale_reasons,
                         "disclaimer": self.cfg["disclaimer"]},
            "features": feats,
        }


def normalize(fc: dict, at: datetime | None = None, cfg: Config | None = None) -> ZoneSet:
    """Validate (tolerantly) and normalise a danger-zone FeatureCollection."""
    cfg = cfg or get_config()
    zc = cfg["zones"]
    at = parse_time(at) or datetime.now(UTC)
    problems: list[str] = []

    if not isinstance(fc, dict) or fc.get("type") != "FeatureCollection":
        return ZoneSet.unavailable("zone data is not a GeoJSON FeatureCollection", cfg, at)
    if is_wind_cells(fc):        # part C's own cell export (wind_zones.geojson) -> zone format
        fc = wind_cells_to_zones(fc, cfg)
    meta = fc.get("metadata") or {}
    for key in ("schema_version", "model_run_id", "generated", "source", "is_mock"):
        if key not in meta:
            problems.append(f"metadata.{key} missing")
    if meta.get("schema_version") not in (None, *zc["supported_schema_versions"]):
        problems.append(f"metadata.schema_version {meta.get('schema_version')!r} not supported")

    valid_now: dict[str, list[BaseGeometry]] = {lv: [] for lv in LEVELS}
    any_time: dict[str, list[BaseGeometry]] = {lv: [] for lv in LEVELS}
    valid_to: datetime | None = None
    for i, f in enumerate(fc.get("features") or []):
        try:
            props = f.get("properties") or {}
            level = props.get("level")
            if level not in LEVELS:
                problems.append(f"feature {i}: level {level!r} not red/orange/yellow")
                continue
            vf, vt = parse_time(props.get("valid_from")), parse_time(props.get("valid_to"))
            if vf is None or vt is None or vt <= vf:
                problems.append(f"feature {i}: missing or empty valid_from/valid_to")
                continue
            g = shape(f["geometry"])
            if g.geom_type not in ("Polygon", "MultiPolygon"):
                problems.append(f"feature {i}: geometry {g.geom_type} is not (Multi)Polygon")
                continue
            parts = polygon_parts(shapely.make_valid(g))
            if not parts:
                problems.append(f"feature {i}: empty geometry after repair")
                continue
            gm = geo.to_metric(unary_union(parts), cfg)
            any_time[level].append(gm)
            if vf <= at < vt:
                valid_now[level].append(gm)
                valid_to = vt if valid_to is None else min(valid_to, vt)
        except Exception as exc:  # tolerant: report and skip
            problems.append(f"feature {i}: {type(exc).__name__}: {exc}")

    stale: list[str] = []
    use = valid_now
    if not any(valid_now.values()):
        if any(any_time.values()):
            use = any_time  # E6: keep the last available set rather than pretending it's clear
            stale.append(f"no zone is valid at {at.isoformat()}; using the last available set")
        else:
            stale.append("the zone file contains no valid zones")
    generated = None
    try:
        generated = parse_time(meta.get("generated"))
    except ValueError:
        problems.append("metadata.generated is not ISO-8601")
    if generated is None:
        stale.append("zone file has no generation time")
    elif at - generated > timedelta(minutes=zc["max_age_minutes"]):
        age = int((at - generated).total_seconds() // 60)
        stale.append(f"zones generated {age} min ago (limit {zc['max_age_minutes']} min)")

    tol, pre, min_area = zc["simplify_tolerance_m"], zc["red_pre_buffer_m"], zc["min_area_m2"]
    red = unary_union(use["red"])
    if not red.is_empty:
        # Buffer first, then simplify by at most the same tolerance: red never shrinks.
        red = red.buffer(max(pre, tol)).simplify(tol, preserve_topology=True)
    orange = unary_union(use["orange"])
    if not orange.is_empty:
        orange = orange.simplify(tol, preserve_topology=True).difference(red)
    yellow = unary_union(use["yellow"])
    if not yellow.is_empty:
        yellow = yellow.simplify(tol, preserve_topology=True).difference(unary_union([red, orange]))

    polys = {
        lv: sorted((p for p in polygon_parts(g) if p.area >= min_area), key=lambda p: p.bounds)
        for lv, g in (("red", red), ("orange", orange), ("yellow", yellow))
    }

    h = hashlib.sha256(str(meta.get("model_run_id", "")).encode())
    for lv in LEVELS:
        for p in polys[lv]:
            h.update(lv.encode() + shapely.to_wkt(p, rounding_precision=2).encode())
    return ZoneSet(
        polygons=polys, cfg=cfg, metadata=meta, version=h.hexdigest()[:16], generated=generated,
        is_mock=bool(meta.get("is_mock", False)), stale_reasons=stale, problems=problems,
        valid_to=valid_to, evaluated_at=at,
    )


def load_zones(source: Any = None, at: datetime | str | None = None, cfg: Config | None = None) -> ZoneSet:
    """Load zones from: None (configured file/URL), "mock", a path, a URL, a GeoJSON dict or a ZoneSet.

    A missing configured file gives an *unavailable* ZoneSet (ZONES_UNAVAILABLE), never mock data.
    """
    cfg = cfg or get_config()
    at_dt = parse_time(at) or datetime.now(UTC)
    if isinstance(source, ZoneSet):
        return source
    if isinstance(source, dict):
        return normalize(source, at_dt, cfg)
    if source is None:
        zc = cfg["zones"]
        source = zc["url"] if zc["source"] == "url" else cfg.path("danger_zones")
    elif source == "mock":
        source = cfg.path("danger_zones_mock")
        if not source.exists():
            from .mock import make_mock_zones
            make_mock_zones(source, cfg=cfg)
    src = str(source)
    if src.startswith(("http://", "https://")):
        try:
            resp = httpx.get(src, timeout=cfg["graphhopper"]["timeout_s"])
            resp.raise_for_status()
            return normalize(resp.json(), at_dt, cfg)
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            return ZoneSet.unavailable(f"zone URL failed: {type(exc).__name__}", cfg, at_dt)
    path = Path(src)
    if not path.is_absolute():
        path = cfg.base_dir / path
    if not path.exists():
        return ZoneSet.unavailable(f"zone file {path.name} not found", cfg, at_dt)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return ZoneSet.unavailable(f"zone file is not valid JSON ({exc.msg})", cfg, at_dt)
    return normalize(data, at_dt, cfg)
