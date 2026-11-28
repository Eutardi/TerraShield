"""Readers for the input files: the teammate's building file (read-only), clearance sites (§3.3)
and sensitive sites (§3.4). Readers never modify the files."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shapely.geometry import Point, shape
from shapely.geometry.base import BaseGeometry
from shapely.strtree import STRtree

from . import geo
from .config import Config, get_config
from .geo import LonLat
from .messages import RoutingError


def _read(path: str | Path | dict, cfg: Config) -> dict:
    if isinstance(path, dict):
        return path
    p = Path(path)
    if not p.is_absolute():
        p = cfg.base_dir / p
    return json.loads(p.read_text(encoding="utf-8"))


# ---- buildings (part A) ------------------------------------------------------------------
@dataclass(frozen=True)
class Building:
    id: str
    name: str
    damage: str
    asbestos: str
    debris_t: int
    destination: str | None
    truck_trips: int
    priority_rank: int | None
    priority: str | None
    next_step: str
    nearest_sensitive_m: int | None
    lon: float
    lat: float
    geometry: BaseGeometry = field(compare=False, repr=False)

    def summary(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in ("id", "name", "damage", "asbestos", "debris_t", "destination",
                                              "truck_trips", "priority_rank", "priority", "next_step",
                                              "nearest_sensitive_m")}


@dataclass
class BuildingData:
    buildings: dict[str, Building]
    sites: list[dict]            # the school/kindergarten/hospital points in the building file
    metadata: dict

    def damaged(self) -> list[Building]:
        """Buildings with debris, in clearance order (priority_rank)."""
        return sorted((b for b in self.buildings.values() if b.debris_t > 0),
                      key=lambda b: (b.priority_rank is None, b.priority_rank or 0))


def load_buildings(path: str | Path | dict | None = None, cfg: Config | None = None) -> BuildingData:
    cfg = cfg or get_config()
    fc = _read(path or cfg.path("buildings"), cfg)
    buildings, sites = {}, []
    fields = Building.__dataclass_fields__
    for f in fc["features"]:
        p = f["properties"]
        if "site" in p:
            lon, lat = f["geometry"]["coordinates"][:2]
            sites.append({"site": p["site"], "name": p.get("name", ""), "lon": lon, "lat": lat})
            continue
        b = Building(**{k: p.get(k) for k in fields if k != "geometry"}, geometry=shape(f["geometry"]))
        buildings[b.id] = b
    return BuildingData(buildings, sites, fc.get("metadata") or {})


# ---- sensitive sites ---------------------------------------------------------------------
@dataclass
class SensitiveSite:
    site: str
    name: str
    lon: float
    lat: float
    osm_id: str | None
    source: str
    metric: BaseGeometry = field(repr=False)


@dataclass
class SensitiveIndex:
    sites: list[SensitiveSite]
    complete: bool                # False = only the building-file sites (study area) are known
    metadata: dict = field(default_factory=dict)

    def __post_init__(self):
        self._by_cat: dict[str, tuple[list[SensitiveSite], STRtree]] = {}
        cats: dict[str, list[SensitiveSite]] = {}
        for s in self.sites:
            cats.setdefault(s.site, []).append(s)
        for c, lst in cats.items():
            self._by_cat[c] = (lst, STRtree([s.metric for s in lst]))

    def categories(self) -> list[str]:
        return list(self._by_cat)

    def nearest(self, geom_metric: BaseGeometry, category: str) -> tuple[SensitiveSite | None, float]:
        if category not in self._by_cat:
            return None, float("inf")
        lst, tree = self._by_cat[category]
        i = tree.nearest(geom_metric)
        s = lst[int(i)]
        return s, s.metric.distance(geom_metric)

    def within(self, geom_metric: BaseGeometry, distance_m: float, categories=None) -> list[SensitiveSite]:
        out = []
        for c, (lst, tree) in self._by_cat.items():
            if categories is not None and c not in categories:
                continue
            idx = (tree.query(geom_metric, predicate="dwithin", distance=distance_m) if distance_m > 0
                   else tree.query(geom_metric, predicate="intersects"))
            out += [lst[int(i)] for i in idx]
        return out


def load_sensitive_sites(path: str | Path | dict | None = None, cfg: Config | None = None,
                         buildings: BuildingData | None = None) -> SensitiveIndex:
    """City-wide sensitive sites. If the file is missing, fall back to the building-file sites
    and mark the index incomplete (callers add SENSITIVE_SITES_INCOMPLETE)."""
    cfg = cfg or get_config()
    if path is None and not cfg.path("sensitive_sites").exists():
        bd = buildings or load_buildings(cfg=cfg)
        sites = [SensitiveSite(s["site"], s["name"], s["lon"], s["lat"], None, "terrashield_buildings",
                               geo.lonlat_to_metric(s["lon"], s["lat"], cfg)) for s in bd.sites]
        return SensitiveIndex(sites, complete=False)
    fc = _read(path or cfg.path("sensitive_sites"), cfg)
    sites = []
    for f in fc["features"]:
        p = f["properties"]
        sites.append(SensitiveSite(p["site"], p.get("name", ""), p["lon"], p["lat"], p.get("osm_id"),
                                   p.get("source", "osm"), geo.to_metric(shape(f["geometry"]), cfg)))
    return SensitiveIndex(sites, complete=True, metadata=fc.get("metadata") or {})


# ---- clearance sites ---------------------------------------------------------------------
@dataclass
class ClearanceSite:
    site_id: str
    name: str
    accepts: list[str]
    entrance: LonLat
    capacity_t: float | None
    remaining_capacity_t: float | None
    opening_hours: str | None
    is_mock: bool
    geometry: BaseGeometry = field(repr=False)     # WGS84
    metric: BaseGeometry = field(repr=False)

    def summary(self) -> dict[str, Any]:
        return {"site_id": self.site_id, "name": self.name, "accepts": self.accepts,
                "entrance": list(self.entrance), "capacity_t": self.capacity_t,
                "remaining_capacity_t": self.remaining_capacity_t, "opening_hours": self.opening_hours,
                "is_mock": self.is_mock}


@dataclass
class SiteData:
    sites: list[ClearanceSite]
    is_mock: bool
    metadata: dict


def load_clearance_sites(path: str | Path | dict | None = None, cfg: Config | None = None) -> SiteData:
    """path: None (configured file), "mock", a path or a GeoJSON dict."""
    cfg = cfg or get_config()
    if path == "mock":
        path = cfg.path("clearance_sites_mock")
        if not path.exists():
            from .mock import make_mock_sites
            make_mock_sites(path, cfg=cfg)
    src = path or cfg.path("clearance_sites")
    try:
        fc = _read(src, cfg)
    except FileNotFoundError:
        raise RoutingError("CLEARANCE_SITES_UNAVAILABLE", {"path": str(src)}, path=Path(str(src)).name) from None
    meta = fc.get("metadata") or {}
    out = []
    for f in fc["features"]:
        p = f["properties"]
        g = shape(f["geometry"])
        if p.get("entrance"):
            ent = (float(p["entrance"][0]), float(p["entrance"][1]))
        elif isinstance(g, Point):
            ent = (g.x, g.y)
        else:
            rp = g.representative_point()
            ent = (rp.x, rp.y)
        out.append(ClearanceSite(p["site_id"], p.get("name", ""), list(p["accepts"]), ent,
                                 p.get("capacity_t"), p.get("remaining_capacity_t"), p.get("opening_hours"),
                                 bool(p.get("is_mock", meta.get("is_mock", False))), g, geo.to_metric(g, cfg)))
    return SiteData(out, bool(meta.get("is_mock")) or any(s.is_mock for s in out), meta)
