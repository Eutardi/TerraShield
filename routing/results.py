"""Result objects. Every result has .to_geojson() (FeatureCollection + top-level metadata)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .geo import round_coords
from .messages import Warning


@dataclass
class RouteFeature:
    route_role: str           # recommended | fastest_comparison | alternative
    coords: list
    properties: dict[str, Any]
    warnings: list[Warning] = field(default_factory=list)

    def __getattr__(self, name: str):  # convenient access: route.status, route.duration_s, ...
        try:
            return self.__dict__["properties"][name]
        except KeyError:
            raise AttributeError(name) from None

    def to_feature(self) -> dict:
        return {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": round_coords(self.coords)},
            "properties": {"route_role": self.route_role, **self.properties,
                           "warnings": [w.to_dict() for w in self.warnings]},
        }


@dataclass
class RouteResult:
    routes: list[RouteFeature]
    metadata: dict[str, Any]

    @property
    def recommended(self) -> RouteFeature:
        return next(r for r in self.routes if r.route_role == "recommended")

    @property
    def fastest(self) -> RouteFeature | None:
        return next((r for r in self.routes if r.route_role == "fastest_comparison"), None)

    @property
    def warnings(self) -> list[Warning]:
        return self.recommended.warnings

    def to_geojson(self) -> dict:
        return {"type": "FeatureCollection", "metadata": self.metadata,
                "features": [r.to_feature() for r in self.routes]}


@dataclass
class GeoJSONResult:
    """Generic result wrapper for clearance plans, allowed area, etc."""

    features: list[dict]
    metadata: dict[str, Any]

    def to_geojson(self) -> dict:
        return {"type": "FeatureCollection", "metadata": self.metadata, "features": self.features}

    def __getitem__(self, key: str):
        return self.metadata[key]
