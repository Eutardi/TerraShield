"""Clearance trucks (§7): pick a destination site and route pickup -> site.

The service only SELECTS among candidate sites (§3.3); it never invents locations.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from shapely.geometry import LineString, Point, box
from shapely.ops import unary_union

from . import geo
from .civilian import default_router, graphhopper_version, router_call
from .config import Config, get_config
from .custom_model import build_custom_model
from .data import (
    Building,
    BuildingData,
    ClearanceSite,
    SensitiveIndex,
    SiteData,
    load_buildings,
    load_clearance_sites,
    load_sensitive_sites,
)
from .exposure import measure_route
from .messages import ADVICE, RoutingError, Warning, warn
from .results import GeoJSONResult
from .router import Router, RouterError
from .zones import ZoneSet, load_zones, parse_time, polygon_parts


@dataclass(eq=False)
class SiteEligibility:
    site: ClearanceSite
    eligible: bool
    reasons: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    nearest_m: dict[str, float] = field(default_factory=dict)
    preferred_bonus: float = 0.0

    def to_dict(self) -> dict:
        return {**self.site.summary(), "eligible": self.eligible, "reasons": self.reasons,
                "flags": self.flags, "preferred_distance_bonus": round(self.preferred_bonus, 3),
                "nearest_sensitive_m": {k: (round(v) if v != float("inf") else None)
                                        for k, v in self.nearest_m.items()}}


def _active_categories(cfg: Config) -> dict[str, dict]:
    cats = dict(cfg["clearance"]["categories"])
    if not cfg["clearance"]["include_residential"]:
        cats.pop("residential", None)
    return cats


def site_eligibility(site: ClearanceSite, material: str, debris_t: float, sensitive: SensitiveIndex,
                     zones: ZoneSet, cfg: Config) -> SiteEligibility:
    """§7.1 exclusion rules + preferred-distance bonus (0..1) for scoring."""
    cc = cfg["clearance"]
    e = SiteEligibility(site, True)
    if material not in site.accepts:
        e.reasons.append("WRONG_MATERIAL")
    if not geo.routing_area(cfg).contains(Point(*site.entrance)):
        e.reasons.append("OUTSIDE_ROUTING_AREA")
    rem = site.remaining_capacity_t
    if rem is not None and (rem <= 0 or (cc["require_full_capacity"] and rem < debris_t)):
        e.reasons.append("NO_CAPACITY")
    elif rem is not None and rem < debris_t:
        e.flags.append("PARTIAL_CAPACITY")
    if zones.has("red") and zones.union("red").intersects(site.metric):
        e.reasons.append("IN_RED_ZONE")
    if cc["exclude_sites_in_orange"] and zones.has("orange") and zones.union("orange").intersects(site.metric):
        e.reasons.append("IN_ORANGE_ZONE")
    bonuses = []
    for cat, rule in _active_categories(cfg).items():
        s, d = sensitive.nearest(site.metric, cat)
        e.nearest_m[cat] = d
        if s is not None and d < rule["exclusion_m"]:
            e.reasons.append(f"TOO_CLOSE_TO:{cat}:{s.name}:{round(d)}")
        span = rule["preferred_m"] - rule["exclusion_m"]
        bonuses.append(1.0 if d == float("inf") else max(0.0, min(1.0, (d - rule["exclusion_m"]) / span)))
    e.preferred_bonus = sum(bonuses) / len(bonuses) if bonuses else 1.0
    e.eligible = not e.reasons
    return e


def _sensitive_buffers(points_ll, sensitive: SensitiveIndex, cfg: Config):
    """Union of avoid_sensitive_radius_m buffers for sensitive sites near the trip box (metric)."""
    tc = cfg["truck"]
    pts = [geo.lonlat_to_metric(*p, cfg) for p in points_ll]
    xs, ys = [p.x for p in pts], [p.y for p in pts]
    area = box(min(xs), min(ys), max(xs), max(ys)).buffer(tc["sensitive_corridor_m"])
    cats = list(_active_categories(cfg))
    near = sensitive.within(area, 0, categories=cats)
    if not near:
        return None
    return unary_union([s.metric.buffer(tc["avoid_sensitive_radius_m"]) for s in near])


def _resolve_pickup(pickup, buildings: BuildingData, cfg: Config) -> tuple[tuple[float, float], Building | None]:
    if isinstance(pickup, str):
        b = buildings.buildings.get(pickup)
        if b is None:
            raise RoutingError("UNKNOWN_BUILDING", {"building_id": pickup}, building_id=pickup)
        return geo.check_point((b.lon, b.lat), cfg, "pickup"), b
    return geo.check_point(pickup, cfg, "pickup"), None


def _truck_leg(router, cfg, zones, start, end, mult, extra=None, names=("pickup", "site")):
    exit_ids = zones.containing(geo.lonlat_to_metric(*start, cfg), "red")
    overrides = {a: cfg["edge_cases"]["origin_exit_multiplier"] for a in exit_ids}
    cm = build_custom_model(zones, mult, cfg, overrides, extra_areas=extra)
    raw = router_call(router, [start, end], cfg["routing"]["profiles"]["clearance_truck"], cm, names)
    return raw, measure_route(raw, zones, cfg, exit_ids), bool(exit_ids)


def plan_clearance(pickup, depot=None, zones=None, *, departure_time=None, sites=None, sensitive=None,
                   buildings=None, router: Router | None = None, cfg: Config | None = None) -> GeoJSONResult:
    """Choose a destination site for a pickup (building id like "w89677381", or [lon, lat]).

    Returns the best site, up to `max_alternatives` alternatives, excluded sites with reasons,
    the loaded leg (pickup -> site) and, if `depot` is given, the empty leg (depot -> pickup).
    """
    cfg = cfg or get_config()
    router = router or default_router(cfg)
    at = parse_time(departure_time) or datetime.now(UTC)
    bd = buildings if isinstance(buildings, BuildingData) else load_buildings(buildings, cfg)
    pick, bldg = _resolve_pickup(pickup, bd, cfg)
    zs = load_zones(zones, at, cfg)
    sens = sensitive if isinstance(sensitive, SensitiveIndex) else load_sensitive_sites(sensitive, cfg, bd)
    sd = sites if isinstance(sites, SiteData) else load_clearance_sites(sites, cfg)
    cc, tc = cfg["clearance"], cfg["truck"]

    warnings: list[Warning] = zs.warnings()
    if not sens.complete:
        warnings.append(warn("SENSITIVE_SITES_INCOMPLETE", count=len(sens.sites)))
    if sd.is_mock:
        warnings.append(warn("CLEARANCE_SITES_MOCK"))
    material = (bldg.destination if bldg else None) or cc["default_material_for_coordinate"]
    debris_t = bldg.debris_t if bldg else 0
    if bldg and bldg.debris_t == 0:
        warnings.append(warn("NO_DEBRIS"))

    elig = [site_eligibility(s, material, debris_t, sens, zs, cfg) for s in sd.sites]
    candidates = [e for e in elig if e.eligible]
    excluded = [e for e in elig if not e.eligible]

    loaded = cfg["multipliers"]["clearance_truck"]["loaded"]
    zone_mult = {k: loaded[k] for k in ("red", "orange", "yellow")}
    buffers = _sensitive_buffers([pick] + [e.site.entrance for e in candidates], sens, cfg) if candidates else None
    extra = ([("sens", p, loaded["sensitive_buffer"]) for p in polygon_parts(buffers)]
             if buffers is not None and loaded["sensitive_buffer"] is not None else None)

    scored = []
    for e in candidates:
        try:
            raw, exp, origin_red = _truck_leg(router, cfg, zs, pick, e.site.entrance, zone_mult, extra)
        except (RouterError, RoutingError) as exc:
            if isinstance(exc, RoutingError) and exc.details.get("name") != "site":
                raise  # the pickup itself is the problem
            e.eligible = False
            e.reasons.append("UNREACHABLE" if isinstance(exc, RouterError) else f"SITE_{exc.error_code}")
            excluded.append(e)
            continue
        sens_m = (geo.to_metric(LineString(raw.coords), cfg).intersection(buffers).length
                  if buffers is not None and len(raw.coords) > 1 else 0.0)
        scored.append((e, raw, exp, sens_m, origin_red))

    max_score = max((s[2].score for s in scored), default=0.0)
    sc = cc["scoring"]
    ranked = []
    for e, raw, exp, sens_m, origin_red in scored:
        norm = exp.score / max_score if max_score > 0 else 0.0
        cost = (raw.time_s * (1 + sc["alpha"] * norm) + sc["beta_s_per_km"] * sens_m / 1000
                - sc["gamma_s"] * e.preferred_bonus)
        ranked.append((cost, e, raw, exp, sens_m, origin_red))
    ranked.sort(key=lambda r: r[0])
    candidates = [r[1] for r in ranked]

    features: list[dict] = []
    chosen = None
    if not ranked:
        warnings.append(warn("NO_ELIGIBLE_SITE"))
    for rank, (cost, e, raw, exp, sens_m, origin_red) in enumerate(ranked[: 1 + cc["max_alternatives"]]):
        role = "recommended" if rank == 0 else "alternative"
        rw: list[Warning] = []
        if exp.max_level != "none":
            lv = [x for x in ("red", "orange", "yellow") if exp.distance_m[x] > 0]
            rw.append(warn("TRUCK_IN_ZONE", levels="/".join(lv)))
        if "PARTIAL_CAPACITY" in e.flags:
            rw.append(warn("PARTIAL_CAPACITY", site=e.site.name, remaining_t=e.site.remaining_capacity_t,
                           debris_t=debris_t))
        if rank == 0:
            chosen = e
            warnings.extend(rw)
        features.append(_route_feature(raw, exp, role, "loaded", e, cost, sens_m,
                                       "origin_in_red" if origin_red else "ok", rw))

    if depot is not None:
        dep = geo.check_point(depot, cfg, "depot")
        empty = cfg["multipliers"]["clearance_truck"]["empty"]
        try:
            raw, exp, origin_red = _truck_leg(router, cfg, zs, dep, pick,
                                              {k: empty[k] for k in ("red", "orange", "yellow")},
                                              names=("depot", "pickup"))
            rw = [warn("TRUCK_IN_ZONE", levels="/".join(x for x in ("red", "orange", "yellow")
                                                         if exp.distance_m[x] > 0))] if exp.max_level != "none" else []
            features.append(_route_feature(raw, exp, "recommended", "empty", None, None, 0.0,
                                           "origin_in_red" if origin_red else "ok", rw))
        except RouterError:
            raise RoutingError("NO_ROUTE", {"leg": "empty"}) from None

    features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": list(pick)},
                     "properties": {"role": "pickup", **(bldg.summary() if bldg else {})}})
    for e in elig:
        role = ("chosen_site" if e is chosen else "alternative_site" if e in candidates[1:1 + cc["max_alternatives"]]
                else "candidate_site" if e.eligible else "excluded_site")
        features.append({"type": "Feature", "geometry": geo.geojson_geometry(e.site.geometry),
                         "properties": {"role": role, **e.to_dict()}})

    metadata = {
        **zs.meta(),
        "request_id": uuid.uuid4().hex,
        "route_id": uuid.uuid4().hex,
        "graphhopper_version": graphhopper_version(router),
        "departure_time": at.isoformat(),
        "disclaimer": cfg["disclaimer"],
        "user_type": "clearance_truck",
        "pickup": list(pick),
        "building": bldg.summary() if bldg else None,
        "material": material,
        "chosen_site_id": chosen.site.site_id if chosen else None,
        "alternative_site_ids": [e.site.site_id for e in candidates[1:1 + cc["max_alternatives"]]],
        "excluded_sites": [{"site_id": e.site.site_id, "name": e.site.name, "reasons": e.reasons}
                           for e in excluded],
        "sites_is_mock": sd.is_mock,
        "sensitive_sites_complete": sens.complete,
        "truck": {k: tc[k] for k in ("width_m", "height_m", "weight_t")},
        "advice": ADVICE["clearance_truck"],
        "warnings": [w.to_dict() for w in warnings],
    }
    return GeoJSONResult(features, metadata)


def _route_feature(raw, exp, role, leg, e, cost, sens_m, status, warnings) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": geo.round_coords(raw.coords)},
        "properties": {
            "route_role": role, "leg": leg, "user_type": "clearance_truck", "mode": "truck",
            "status": status, "site_id": e.site.site_id if e else None,
            "distance_m": round(raw.distance_m, 1), "duration_s": round(raw.time_s, 1),
            "exposure": exp.to_dict(), "exposure_score": round(exp.score, 1),
            "crosses_red": exp.crosses_red, "max_level": exp.max_level,
            "sensitive_buffer_m": round(sens_m, 1), "route_cost": round(cost, 1) if cost is not None else None,
            "instructions": raw.instructions, "warnings": [w.to_dict() for w in warnings],
            "advice": ADVICE["clearance_truck"] if exp.max_level != "none" else [],
        },
    }


def clearance_sites_status(material: str = "storage", debris_t: float = 0, zones=None, *, sites=None,
                           sensitive=None, cfg: Config | None = None) -> GeoJSONResult:
    """Every candidate site with its eligibility (GET /clearance/sites)."""
    cfg = cfg or get_config()
    zs = load_zones(zones, None, cfg)
    sens = sensitive if isinstance(sensitive, SensitiveIndex) else load_sensitive_sites(sensitive, cfg)
    sd = sites if isinstance(sites, SiteData) else load_clearance_sites(sites, cfg)
    warnings = zs.warnings() + ([] if sens.complete else [warn("SENSITIVE_SITES_INCOMPLETE", count=len(sens.sites))])
    feats = [{"type": "Feature", "geometry": geo.geojson_geometry(s.geometry),
              "properties": site_eligibility(s, material, debris_t, sens, zs, cfg).to_dict()} for s in sd.sites]
    return GeoJSONResult(feats, {**zs.meta(), "material": material, "sites_is_mock": sd.is_mock,
                                 "disclaimer": cfg["disclaimer"], "warnings": [w.to_dict() for w in warnings]})


def allowed_clearance_area(zones=None, *, sensitive=None, cfg: Config | None = None) -> GeoJSONResult:
    """§7.2: routing area minus exclusion buffers minus red (and orange if configured).

    Also returns the buffers per category so a map can show "why not here".
    """
    cfg = cfg or get_config()
    zs = load_zones(zones, None, cfg)
    sens = sensitive if isinstance(sensitive, SensitiveIndex) else load_sensitive_sites(sensitive, cfg)
    area = geo.to_metric(geo.routing_area(cfg), cfg)
    feats, removed = [], []
    for cat, rule in _active_categories(cfg).items():
        geoms = [s.metric.buffer(rule["exclusion_m"]) for s in sens.sites if s.site == cat]
        if not geoms:
            continue
        u = unary_union(geoms)
        removed.append(u)
        feats.append({"type": "Feature", "geometry": geo.geojson_geometry(geo.to_wgs84(u, cfg)),
                      "properties": {"role": "exclusion_buffer", "category": cat,
                                     "radius_m": rule["exclusion_m"], "site_count": len(geoms)}})
    for lv in ("red", "orange") if cfg["clearance"]["exclude_sites_in_orange"] else ("red",):
        if zs.has(lv):
            removed.append(zs.union(lv))
            feats.append({"type": "Feature", "geometry": geo.geojson_geometry(geo.to_wgs84(zs.union(lv), cfg)),
                          "properties": {"role": "excluded_zone", "level": lv}})
    allowed = area.difference(unary_union(removed)) if removed else area
    feats.insert(0, {"type": "Feature", "geometry": geo.geojson_geometry(geo.to_wgs84(allowed, cfg)),
                     "properties": {"role": "allowed_area", "area_km2": round(allowed.area / 1e6, 2)}})
    warnings = zs.warnings() + ([] if sens.complete else [warn("SENSITIVE_SITES_INCOMPLETE", count=len(sens.sites))])
    return GeoJSONResult(feats, {**zs.meta(), "disclaimer": cfg["disclaimer"],
                                 "note": "Candidate area only; final sites need official designation.",
                                 "warnings": [w.to_dict() for w in warnings]})


def plan_clearance_batch(zones=None, *, depot=None, limit: int | None = None, router: Router | None = None,
                         cfg: Config | None = None, **kw) -> GeoJSONResult:
    """§7.4: plan every damaged building in priority_rank order; one combined GeoJSON."""
    cfg = cfg or get_config()
    bd = load_buildings(kw.pop("buildings", None), cfg)
    zs = load_zones(zones, None, cfg)
    sens = load_sensitive_sites(kw.pop("sensitive", None), cfg, bd)
    sd = load_clearance_sites(kw.pop("sites", None), cfg)
    feats, rows = [], []
    for b in bd.damaged()[:limit]:
        try:
            plan = plan_clearance(b.id, depot, zs, buildings=bd, sensitive=sens, sites=sd, router=router, cfg=cfg)
        except RoutingError as exc:
            rows.append({"building_id": b.id, "error": exc.to_dict()})
            continue
        feats += [f for f in plan.features if f["properties"].get("route_role") == "recommended"]
        rows.append({"building_id": b.id, "priority_rank": b.priority_rank,
                     "chosen_site_id": plan["chosen_site_id"], "debris_t": b.debris_t,
                     "truck_trips": b.truck_trips})
    return GeoJSONResult(feats, {**zs.meta(), "plans": rows, "disclaimer": cfg["disclaimer"]})
