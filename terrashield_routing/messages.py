"""Warning / error catalogue (§6). One place for all user-facing text, so Ukrainian can be added.

Every warning has a stable machine `code`, a `severity` (info | caution | danger) and an English
`message`. Never call anything "safe": say "no modelled exposure".
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

SEVERITIES = ("info", "caution", "danger")

# code -> (default severity, message template)
WARNINGS: dict[str, tuple[str, str]] = {
    "ZONES_UNAVAILABLE": (
        "danger",
        "No danger-zone data is available ({reason}). The route has no zone penalties: exposure is "
        "unknown, not absent.",
    ),
    "ZONES_STALE": ("caution", "Danger-zone data may be out of date: {reason}."),
    "ZONES_MOCK": ("caution", "Danger zones are MOCK test data, not model output."),
    "ZONES_INVALID_FEATURES": ("caution", "{count} danger-zone feature(s) were invalid and skipped."),
    "ORIGIN_IN_RED": ("info", "You start inside a red zone. The route leaves it by the shortest way out."),
    "DESTINATION_ADJUSTED": (
        "caution",
        "The destination is inside a red zone. The route ends at the nearest reachable point outside "
        "it, {distance_m} m from the requested destination.",
    ),
    "DESTINATION_IN_ORANGE": ("caution", "The destination lies in an orange zone."),
    "DESTINATION_IN_YELLOW": ("caution", "The destination lies in a yellow zone."),
    "CROSSES_RED_UNPROTECTED": (
        "danger",
        "No route avoids red zones. This route crosses a red zone; consider postponing or using a car.",
    ),
    "CROSSES_RED_CAR": (
        "caution",
        "No route avoids red zones. This route crosses a red zone; keep windows closed, set ventilation "
        "to recirculation, don't stop inside the zone.",
    ),
    "ROUTE_LEAK": (
        "danger",
        "The routing engine returned a route that enters a red zone for {distance_m} m although red "
        "zones were blocked. Treat this route with caution.",
    ),
    "TRUCK_IN_ZONE": ("info", "The route passes through {levels} zone(s). Wear PPE and keep the load covered."),
    "PARTIAL_CAPACITY": (
        "caution",
        "Site {site} has {remaining_t} t remaining capacity, less than the {debris_t} t of debris.",
    ),
    "NO_ELIGIBLE_SITE": ("danger", "No candidate clearance site passes the exclusion rules."),
    "NO_DEBRIS": ("info", "This building has no estimated debris (debris_t = 0)."),
    "SENSITIVE_SITES_INCOMPLETE": (
        "caution",
        "No city-wide sensitive-site file found; only the {count} sites from the building file were "
        "checked. Schools, kindergartens and hospitals outside the study area are not considered.",
    ),
    "CLEARANCE_SITES_MOCK": ("caution", "Candidate clearance sites are MOCK test data."),
    "FASTEST_UNAVAILABLE": ("info", "The fastest-route comparison could not be computed."),
    "ZONES_CHANGED": ("info", "Danger zones were updated since this route was planned."),
    "POSITION_UNTRUSTED": (
        "caution",
        "The reported position is not precise enough near a red-zone edge ({reason}). No automatic reroute.",
    ),
}

# code -> message template, for RoutingError
ERRORS: dict[str, str] = {
    "INVALID_INPUT": "Invalid input: {reason}",
    "LATLON_SWAPPED": "The {name} point looks like [lat, lon]; expected [lon, lat].",
    "POINT_OUT_OF_AREA": "The {name} point {point} is outside the routing area.",
    "POINT_NOT_ROUTABLE": "The {name} point {point} cannot be matched to the road network.",
    "DESTINATION_IN_RED_NO_ALTERNATIVE": (
        "The destination is inside a red zone and no reachable point outside red was found within {max_m} m."
    ),
    "NO_ROUTE": "No route found between the points.",
    "UNKNOWN_BUILDING": "Building {building_id} is not in the building file.",
    "ROUTER_UNAVAILABLE": "The routing engine is not reachable: {reason}",
    "CLEARANCE_SITES_UNAVAILABLE": "Clearance-site file {path} not found (pass sites=\"mock\" to use mock sites).",
}

# mode -> advice shown when the route touches any zone
ADVICE: dict[str, list[str]] = {
    "foot": [
        "Minimise time inside marked zones and don't stop there.",
        "Check for updated zones before you set off.",
    ],
    "bike": [
        "Minimise time inside marked zones and don't stop there.",
        "Check for updated zones before you set off.",
    ],
    "car": [
        "Keep windows closed and set ventilation to recirculation inside marked zones.",
        "Don't stop inside marked zones.",
    ],
    "clearance_truck": [
        "Wear PPE inside marked zones.",
        "Keep the load covered and wetted according to site rules.",
    ],
}

NO_EXPOSURE_TEXT = "no modelled exposure"


@dataclass(frozen=True)
class Warning:
    code: str
    severity: str
    message: str

    def to_dict(self) -> dict:
        return asdict(self)


def warn(code: str, severity: str | None = None, **fmt) -> Warning:
    default_sev, template = WARNINGS[code]
    sev = severity or default_sev
    if sev not in SEVERITIES:
        raise ValueError(f"bad severity {sev!r}")
    return Warning(code, sev, template.format(**fmt))


class RoutingError(Exception):
    """Error with a stable code. HTTP body: {error_code, message, details}."""

    def __init__(self, error_code: str, details: dict | None = None, **fmt):
        self.error_code = error_code
        self.details = details or {}
        self.message = ERRORS[error_code].format(**fmt)
        super().__init__(f"{error_code}: {self.message}")

    def to_dict(self) -> dict:
        return {"error_code": self.error_code, "message": self.message, "details": self.details}
