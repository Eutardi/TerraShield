"""Router port (engine-agnostic) and the GraphHopper adapter (§4.2, §8).

Only this module talks to GraphHopper, so the engine can be swapped.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from .config import Config, get_config
from .geo import LonLat


class RouterError(Exception):
    """kind: no_route | point_not_found | out_of_bounds | unavailable | bad_request"""

    def __init__(self, kind: str, message: str = "", point_index: int | None = None):
        self.kind, self.message, self.point_index = kind, message, point_index
        super().__init__(f"{kind}: {message}")


@dataclass
class RawRoute:
    coords: list[LonLat]                  # [lon, lat]
    distance_m: float
    time_s: float
    time_details: list[tuple[int, int, float]] = field(default_factory=list)  # (from, to, ms)
    instructions: list[dict] = field(default_factory=list)
    snapped: list[LonLat] = field(default_factory=list)   # snapped waypoints


class Router(Protocol):
    def route(self, points: list[LonLat], profile: str, custom_model: dict | None = None) -> RawRoute: ...

    def info(self) -> dict: ...


class GraphHopperRouter:
    """POST /route with a per-request custom_model (flex mode, `ch.disable: true`)."""

    def __init__(self, cfg: Config | None = None, base_url: str | None = None,
                 client: httpx.Client | None = None, api_key: str | None = None):
        self.cfg = cfg or get_config()
        gh = self.cfg["graphhopper"]
        self.base_url = (base_url or gh["base_url"]).rstrip("/")
        self.client = client or httpx.Client(timeout=gh["timeout_s"])
        # Hosted API (graphhopper.com): key as query parameter, read from an env var, never from a file.
        self.api_key = api_key or (os.environ.get(gh["api_key_env"]) if gh.get("api_key_env") else None)
        self._info: dict | None = None

    def _request(self, method: str, path: str, **kw) -> httpx.Response:
        retries = self.cfg["graphhopper"]["retries"]
        if self.api_key:
            kw["params"] = {**kw.get("params", {}), "key": self.api_key}
        last: Exception | None = None
        for attempt in range(retries + 1):
            try:
                resp = self.client.request(method, self.base_url + path, **kw)
                if resp.status_code < 500:
                    return resp
                last = RouterError("unavailable", f"HTTP {resp.status_code}")
            except httpx.TransportError as exc:
                last = exc
            if attempt < retries:
                time.sleep(0.2 * (attempt + 1))
        raise RouterError("unavailable", f"{type(last).__name__}: {last}")

    def info(self) -> dict:
        if self._info is None:
            resp = self._request("GET", "/info")
            self._info = resp.json() if resp.status_code == 200 else {}
        return self._info

    def route(self, points: list[LonLat], profile: str, custom_model: dict | None = None) -> RawRoute:
        gh = self.cfg["graphhopper"]
        body: dict = {
            "points": [[lon, lat] for lon, lat in points],
            "profile": profile,
            "points_encoded": False,
            "instructions": True,
            "calc_points": True,
            "locale": gh["locale"],
            "details": list(gh["path_details"]),
        }
        if gh["ch_disable"]:
            body["ch.disable"] = True
        if custom_model:
            body["custom_model"] = custom_model
        resp = self._request("POST", "/route", json=body)
        if resp.status_code == 429:
            raise RouterError("unavailable", "rate limit or daily credits used up (HTTP 429)")
        if resp.status_code in (401, 403):
            raise RouterError("unavailable", f"API key missing or rejected (HTTP {resp.status_code})")
        try:
            data = resp.json()
        except ValueError:
            raise RouterError("bad_request", f"HTTP {resp.status_code}, non-JSON body") from None
        if resp.status_code != 200:
            raise _classify_error(data)
        if not data.get("paths"):
            raise RouterError("no_route", "empty paths")
        p = data["paths"][0]
        coords = [(c[0], c[1]) for c in p["points"]["coordinates"]]
        snapped = [(c[0], c[1]) for c in (p.get("snapped_waypoints") or {}).get("coordinates", [])]
        details = [(int(a), int(b), float(ms)) for a, b, ms in (p.get("details") or {}).get("time", [])]
        return RawRoute(coords, float(p["distance"]), float(p["time"]) / 1000.0, details,
                        p.get("instructions") or [], snapped)


def _classify_error(data: dict) -> RouterError:
    """Map a GraphHopper error body {"message", "hints": [...]} to a RouterError kind.

    The docs don't list exception class names, so match both hint details and message text.
    """
    msg = str(data.get("message", ""))
    hints = data.get("hints") or []
    text = " ".join([msg] + [str(h.get("details", "")) + " " + str(h.get("message", "")) for h in hints])
    idx = next((h.get("point_index") for h in hints if "point_index" in h), None)
    if idx is None and (m := re.search(r"[Pp]oint (\d+)", msg)):
        idx = int(m.group(1))
    if "OutOfBounds" in text or "out of bounds" in text:
        return RouterError("out_of_bounds", msg, idx)
    if "PointNotFound" in text or "Cannot find point" in text:
        return RouterError("point_not_found", msg, idx)
    if "ConnectionNotFound" in text or "Connection between locations not found" in text:
        return RouterError("no_route", msg, idx)
    return RouterError("bad_request", msg, idx)
