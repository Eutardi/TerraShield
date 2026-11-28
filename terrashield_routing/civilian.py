"""Civilian routing (§5, §6): foot / bike / car avoiding danger zones, plus route check (E8)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from shapely.geometry import LineString, Point
from shapely.ops import nearest_points, substring

from . import geo
from .config import Config, get_config
from .custom_model import build_custom_model
from .exposure import Exposure, measure, measure_route
from .messages import ADVICE, RoutingError, Warning, warn
from .results import RouteFeature, RouteResult
from .router import GraphHopperRouter, RawRoute, Router, RouterError
from .zones import LEVEL_RANK, ZoneSet, load_zones, parse_time

CIVILIAN_MODES = ("foot", "bike", "car")

_default_router: Router | None = None


def default_router(cfg: Config) -> Router:
    global _default_router
    if _default_router is None:
        if cfg["routing"]["engine"] == "local":
            from .local_router import LocalRouter
            _default_router = LocalRouter(cfg)
        else:
            _default_router = GraphHopperRouter(cfg)
    return _default_router


def set_router(router: Router | None) -> None:
    """Use another Router (e.g. a test double) as the package default."""
    global _default_router
    _default_router = router


def router_call(router: Router, points, profile: str, cm: dict | None, names=("origin", "destination")) -> RawRoute:
    """router.route with RouterError -> RoutingError mapping (except no_route, re-raised)."""
    try:
        return router.route(points, profile, cm)
    except RouterError as exc:
        if exc.kind == "no_route":
            raise
        i = exc.point_index if exc.point_index is not None and exc.point_index < len(points) else None
        name = names[i] if i is not None and i < len(names) else "point"
        pt = list(points[i]) if i is not None else None
        if exc.kind == "point_not_found":
            raise RoutingError("POINT_NOT_ROUTABLE", {"name": name, "point": pt}, name=name,
                               point=pt) from None
        if exc.kind == "out_of_bounds":
            raise RoutingError("POINT_OUT_OF_AREA", {"name": name, "point": pt}, name=name,
                               point=pt) from None
        if exc.kind == "unavailable":
            raise RoutingError("ROUTER_UNAVAILABLE", reason=exc.message) from None
        raise RoutingError("INVALID_INPUT", {"engine_message": exc.message}, reason="engine rejected request") from None


def graphhopper_version(router: Router) -> str | None:
    try:
        return router.info().get("version")
    except Exception:
        return None


def _route_props(raw: RawRoute, exp: Exposure, user_type: str, mode: str, status: str) -> dict:
    return {
        "user_type": user_type,
        "mode": mode,
        "status": status,
        "distance_m": round(raw.distance_m, 1),
        "duration_s": round(raw.time_s, 1),
        "exposure": exp.to_dict(),
        "exposure_score": round(exp.score, 1),
        "crosses_red": exp.crosses_red,
        "max_level": exp.max_level,
        "instructions": raw.instructions,
    }


def _adjust_destination(router: Router, profile: str, origin, dest, zones: ZoneSet, cfg: Config,
                        model_blocked: dict | None, model_fallback: dict | None):
    """E2: nearest routable point outside red, within destination_adjust_max_m.

    Candidates lie on rings around the red area, nearest first. A candidate is accepted when the
    engine can route to it and its *snapped* position is outside red and within the limit.
    """
    ec = cfg["edge_cases"]
    max_m, step, cap = ec["destination_adjust_max_m"], ec["destination_adjust_step_m"], \
        ec["destination_adjust_max_candidates"]
    d_m = geo.lonlat_to_metric(*dest, cfg)
    red = zones.union("red")
    cands: list[Point] = []
    r = step
    while r <= max_m:
        ring = red.buffer(r).boundary
        near = nearest_points(ring, d_m)[0]
        cands.append(near)
        for g in ([ring] if ring.geom_type == "LineString" else list(ring.geoms)):
            pos = g.project(near)
            for off in (-2 * step, 2 * step):
                cands.append(g.interpolate((pos + off) % g.length))
        r += step
    cands = sorted({(round(p.x, 1), round(p.y, 1)): p for p in cands}.values(), key=d_m.distance)
    cands = [p for p in cands if p.distance(d_m) <= max_m][:cap]
    for c in cands:
        c_ll = geo.to_wgs84(c, cfg)
        for model in (model_blocked, model_fallback):
            try:
                raw = router_call(router, [origin, (c_ll.x, c_ll.y)], profile, model)
            except RouterError:
                continue
            except RoutingError as exc:
                if exc.error_code == "POINT_NOT_ROUTABLE":
                    break
                raise
            end = raw.snapped[-1] if raw.snapped else raw.coords[-1]
            end_m = geo.lonlat_to_metric(*end, cfg)
            if zones.level_at(end_m) != "red" and end_m.distance(d_m) <= max_m:
                return end, end_m.distance(d_m)
            break
    raise RoutingError("DESTINATION_IN_RED_NO_ALTERNATIVE", {"destination": list(dest)}, max_m=max_m)


def plan_civilian_route(origin, destination, mode: str, departure_time=None, zones=None, *,
                        router: Router | None = None, cfg: Config | None = None,
                        position_meta: dict | None = None) -> RouteResult:
    """Route a civilian (foot | bike | car) avoiding red and discouraging orange/yellow.

    origin/destination: [lon, lat]. zones: None (configured source), "mock", path, URL, dict or ZoneSet.
    position_meta is accepted for the later app and ignored by routing.
    """
    cfg = cfg or get_config()
    router = router or default_router(cfg)
    if mode not in CIVILIAN_MODES:
        raise RoutingError("INVALID_INPUT", reason=f"mode must be one of {CIVILIAN_MODES}")
    o = geo.check_point(origin, cfg, "origin")
    d = geo.check_point(destination, cfg, "destination")
    at = parse_time(departure_time) or datetime.now(UTC)
    zs = load_zones(zones, at, cfg)
    profile = cfg["routing"]["profiles"][mode]
    mult = dict(cfg["multipliers"]["civilian"][mode])
    ec = cfg["edge_cases"]

    zone_warnings: list[Warning] = zs.warnings()
    warnings: list[Warning] = list(zone_warnings)
    status = "ok"
    metadata_extra: dict = {}

    # E1: origin inside red -> allow leaving that polygon
    exit_ids = zs.containing(geo.lonlat_to_metric(*o, cfg), "red")
    overrides = {aid: ec["origin_exit_multiplier"] for aid in exit_ids}
    if exit_ids:
        status = "origin_in_red"
        warnings.append(warn("ORIGIN_IN_RED"))

    def model(red_mult=None, red_buffer_m=0.0):
        m = dict(mult) if red_mult is None else {**mult, "red": red_mult}
        return build_custom_model(zs, m, cfg, overrides, red_buffer_m=red_buffer_m)

    blocked_model = model()
    fallback_model = model(cfg["fallback"]["red_multiplier"])

    # E2 / E3: destination level
    target = d
    d_level = zs.level_at(geo.lonlat_to_metric(*d, cfg))
    if d_level == "red":
        target, moved = _adjust_destination(router, profile, o, d, zs, cfg, blocked_model, fallback_model)
        status = "destination_adjusted"
        warnings.append(warn("DESTINATION_ADJUSTED", distance_m=round(moved)))
        metadata_extra = {"original_destination": list(d), "adjusted_destination": list(target),
                          "destination_adjustment_m": round(moved, 1)}
    elif d_level in ("orange", "yellow"):
        warnings.append(warn(f"DESTINATION_IN_{d_level.upper()}", severity="info" if mode == "car" else None))

    # Recommended route, with lowest-exposure fallback (§5.2 / E4)
    used_fallback = False
    try:
        raw = router_call(router, [o, target], profile, blocked_model)
    except RouterError:
        if not (mult["red"] == 0 and zs.has("red")):
            raise RoutingError("NO_ROUTE") from None
        try:
            raw = router_call(router, [o, target], profile, fallback_model)
        except RouterError:
            raise RoutingError("NO_ROUTE") from None
        used_fallback = True
        status = "lowest_exposure_fallback"
    exp = measure_route(raw, zs, cfg, exit_ids)

    # Leak check (§5.4): red was blocked but the geometry enters red anyway
    tol = cfg["exposure"]["leak_tolerance_m"]
    if not used_fallback and mult["red"] == 0 and exp.red_outside_allowed_m > tol:
        try:
            raw2 = router_call(router, [o, target], profile,
                               model(red_buffer_m=cfg["exposure"]["leak_retry_buffer_m"]))
            exp2 = measure_route(raw2, zs, cfg, exit_ids)
            if exp2.red_outside_allowed_m <= exp.red_outside_allowed_m:
                raw, exp = raw2, exp2
        except RouterError:
            pass
        if exp.red_outside_allowed_m > tol:
            warnings.append(warn("ROUTE_LEAK", distance_m=round(exp.red_outside_allowed_m)))

    if used_fallback and exp.red_outside_allowed_m > 0:
        warnings.append(warn("CROSSES_RED_CAR" if mode == "car" else "CROSSES_RED_UNPROTECTED"))

    props = _route_props(raw, exp, "civilian", mode, status)
    props["advice"] = ADVICE[mode] if exp.max_level != "none" else []
    props["exposure_summary"] = "no modelled exposure" if exp.max_level == "none" else f"max level {exp.max_level}"
    routes = [RouteFeature("recommended", raw.coords, props, warnings)]

    # Fastest comparison (§5.3)
    comparison = None
    if cfg["fastest_comparison"]["enabled"]:
        try:
            fraw = router_call(router, [o, target], profile, None)
            fexp = measure_route(fraw, zs, cfg)
            same = False
            if len(fraw.coords) > 1 and len(raw.coords) > 1:
                hd = geo.to_metric(LineString(fraw.coords), cfg).hausdorff_distance(
                    geo.to_metric(LineString(raw.coords), cfg))
                same = hd <= cfg["fastest_comparison"]["same_route_tolerance_m"]
            fprops = _route_props(fraw, fexp, "civilian", mode, "ok")
            fprops["same_as_recommended"] = same
            routes.append(RouteFeature("fastest_comparison", fraw.coords, fprops, list(zone_warnings)))
            comparison = {
                "same_route": same,
                "extra_duration_s": round(raw.time_s - fraw.time_s, 1),
                "extra_distance_m": round(raw.distance_m - fraw.distance_m, 1),
                "avoided_m": {lv: round(fexp.distance_m[lv] - exp.distance_m[lv], 1)
                              for lv in ("red", "orange", "yellow")},
                "exposure_score_reduction": round(fexp.score - exp.score, 1),
            }
        except (RouterError, RoutingError):
            warnings.append(warn("FASTEST_UNAVAILABLE"))

    route_id = uuid.uuid4().hex
    metadata = {
        **zs.meta(),
        "request_id": uuid.uuid4().hex,
        "route_id": route_id,
        "graphhopper_version": graphhopper_version(router),
        "departure_time": at.isoformat(),
        "disclaimer": cfg["disclaimer"],
        "exposure_note": "exposure_score is a relative index (time x level weight), not a dose",
        "comparison": comparison,
        "warnings": [w.to_dict() for w in warnings],
        **metadata_extra,
    }
    return RouteResult(routes, metadata)


def check_route(route, position, *, zones_version: str | None = None, mode: str | None = None,
                destination=None, previous_max_level: str | None = None, zones=None,
                position_meta: dict | None = None, router: Router | None = None,
                cfg: Config | None = None) -> dict:
    """E8: has the remaining route become worse since it was planned? Reroute if so.

    route: a RouteResult, a GeoJSON LineString/Feature/FeatureCollection, or a list of [lon, lat].
    """
    cfg = cfg or get_config()
    pos = geo.check_point(position, cfg, "position")
    coords, prev_level = _route_coords(route)
    if previous_max_level is None:
        previous_max_level = prev_level or "none"
    if isinstance(route, RouteResult):
        mode = mode or route.recommended.mode
        destination = destination or route.metadata.get("adjusted_destination") or route.recommended.coords[-1]
        zones_version = zones_version or route.metadata.get("zones_version")
    zs = load_zones(zones, None, cfg)
    warnings = zs.warnings()
    changed = zones_version is None or zones_version != zs.version
    if changed:
        warnings.append(warn("ZONES_CHANGED"))

    line = geo.to_metric(LineString(coords), cfg)
    pos_m = geo.lonlat_to_metric(*pos, cfg)
    remaining = substring(line, line.project(pos_m), line.length)
    rem_coords = list(geo.to_wgs84(remaining, cfg).coords) if remaining.length > 0 else []
    rem_exp = measure(rem_coords, zs, cfg)
    worse = LEVEL_RANK[rem_exp.max_level] > LEVEL_RANK.get(previous_max_level, 0)

    trusted = True
    acc = (position_meta or {}).get("accuracy_m")
    if acc is not None and acc > cfg["position"]["low_trust_accuracy_m"] and zs.has("red"):
        edge = zs.union("red").boundary.distance(pos_m)
        if edge <= acc:
            trusted = False
            warnings.append(warn("POSITION_UNTRUSTED", reason=f"accuracy {acc:.0f} m, red edge {edge:.0f} m"))

    reroute = changed and worse and trusted
    new_route = None
    if reroute and mode in CIVILIAN_MODES and destination is not None:
        new_route = plan_civilian_route(pos, destination, mode, zones=zs, router=router, cfg=cfg).to_geojson()
    return {
        "still_valid": not worse,
        "reroute_recommended": reroute,
        "zones_changed": changed,
        "zones_version": zs.version,
        "previous_max_level": previous_max_level,
        "remaining_max_level": rem_exp.max_level,
        "remaining_exposure": rem_exp.to_dict(),
        "off_route_m": round(line.distance(pos_m), 1),
        "position_trust": "high" if trusted else "low",
        "warnings": [w.to_dict() for w in warnings],
        "new_route": new_route,
        "disclaimer": cfg["disclaimer"],
    }


def _route_coords(route) -> tuple[list, str | None]:
    if isinstance(route, RouteResult):
        r = route.recommended
        return r.coords, r.max_level
    if isinstance(route, dict):
        if route.get("type") == "FeatureCollection":
            feats = route["features"]
            f = next((x for x in feats if x["properties"].get("route_role") == "recommended"), feats[0])
            return f["geometry"]["coordinates"], f["properties"].get("max_level")
        if route.get("type") == "Feature":
            return route["geometry"]["coordinates"], route["properties"].get("max_level")
        if route.get("type") == "LineString":
            return route["coordinates"], None
    if isinstance(route, list):
        return route, None
    raise RoutingError("INVALID_INPUT", reason="route must be a RouteResult, GeoJSON LineString/Feature or coordinates")
