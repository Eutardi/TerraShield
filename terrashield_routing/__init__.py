"""TerraShield part D: danger-zone-aware routing for civilians and clearance trucks.

Civilian app:   plan_civilian_route(origin, destination, "foot" | "bike" | "car", zones=...)
                check_route(route, position, zones=...)
Truck app:      plan_clearance(building_id_or_point, depot=None, zones=..., sites=...)
                plan_clearance_batch(...), clearance_sites_status(...), allowed_clearance_area(...)
Setup:          setup()   # roads + sensitive sites + mock data (only what is missing)

All points are [lon, lat]. Every result has .to_geojson(). See the "Routing" section of the repo README.
Planning estimates, not measurements. Verify on site before any work.
"""

from .civilian import check_route, plan_civilian_route, set_router
from .clearance import (
    allowed_clearance_area,
    clearance_sites_status,
    plan_clearance,
    plan_clearance_batch,
)
from .config import Config, get_config, load_config, set_config
from .data import load_buildings, load_clearance_sites, load_sensitive_sites
from .local_router import LocalRouter
from .messages import RoutingError
from .prepare import setup
from .router import GraphHopperRouter, RawRoute, Router, RouterError
from .zones import ZoneSet, load_zones

__version__ = "0.2.0"

__all__ = [
    "Config", "GraphHopperRouter", "LocalRouter", "RawRoute", "Router", "RouterError", "RoutingError",
    "ZoneSet", "allowed_clearance_area", "check_route", "clearance_sites_status", "get_config",
    "load_buildings", "load_clearance_sites", "load_config", "load_sensitive_sites", "load_zones",
    "plan_civilian_route", "plan_clearance", "plan_clearance_batch", "set_config", "set_router", "setup",
]
