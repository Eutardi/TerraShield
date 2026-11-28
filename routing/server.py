"""Local web server for the TerraShield web app (index.html) with a JSON routing API.

    python -m routing serve            # http://localhost:8000 (only this computer)
    python -m routing serve --port 8080
    HOST=0.0.0.0 PORT=10000 python -m routing serve   # reachable from other computers

Serves the web app (index.html + layers/) from the repo root, like `python -m http.server`, plus:

  GET /api/health
  GET /api/zones?zones=file|mock[&day=YYYY-MM-DD]           zones as used by the routing (normalised)
  GET /api/route?from=LON,LAT&to=LON,LAT&mode=foot|bike|car&zones=file|mock[&day=...]
  GET /api/clearance?building=w123&zones=file|mock[&day=...]&sites=mock|file
  GET /api/storage_area?zones=file|mock[&day=...]       where a storage site is allowed + exclusion buffers
  GET /api/site_check?at=LON,LAT[&building=w123]&zones=...  check one place; with building: truck route there

zones=file uses part C's zone file; with day=... the file of that demo day from
layers/wind/days.json (paths.wind_days), as chosen in the web app's day picker.

Responses are the results' .to_geojson(). Errors: HTTP 400 {"error_code", "message"}.
Listens on 127.0.0.1 unless HOST/--host says otherwise. Standard library only (no extra packages).
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import traceback
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .civilian import default_router, plan_civilian_route
from .clearance import _active_categories, allowed_clearance_area, clearance_sites_status, plan_clearance
from .config import Config, get_config
from .messages import RoutingError
from .zones import load_zones

STATIC_FILES = {"/", "/index.html", "/favicon.ico"}
STATIC_PREFIXES = ("/layers/", "/assets/")
ZONE_CHOICES = {"file": None, "mock": "mock"}
SITE_CHOICES = {"mock": "mock", "file": None}
MODES = {"foot", "bike", "car"}
BUILDING_ID = re.compile(r"^[wr]\d{1,15}$")

_lock = threading.Lock()   # one routing call at a time (the road graph is loaded once, lazily)


class BadRequest(Exception):
    pass


def _one(q: dict, key: str, default: str | None = None) -> str:
    v = q.get(key, [default])[0]
    if v is None:
        raise BadRequest(f"missing parameter '{key}'")
    return v


def _choice(q: dict, key: str, choices: dict, default: str):
    v = _one(q, key, default)
    if v not in choices:
        raise BadRequest(f"'{key}' must be one of {sorted(choices)}")
    return choices[v]


def _point(q: dict, key: str) -> list[float]:
    try:
        lon, lat = (float(x) for x in _one(q, key).split(","))
    except ValueError:
        raise BadRequest(f"'{key}' must be 'lon,lat'") from None
    return [lon, lat]


def _zones(q: dict, cfg: Config):
    """zones=mock -> mock; zones=file -> configured file, or the file of `day` from days.json."""
    choice = _choice(q, "zones", ZONE_CHOICES, "file")
    day = q.get("day", [None])[0]
    if choice == "mock" or not day:
        return choice
    manifest_path = cfg.path("wind_days")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BadRequest(f"day given, but {manifest_path.name} is missing or invalid") from None
    entry = next((d for d in manifest.get("days") or [] if d.get("date") == day), None)
    if entry is None:
        raise BadRequest(f"unknown day {day!r}")
    path = (cfg.base_dir / str(entry.get("path", ""))).resolve()
    if not path.is_relative_to((cfg.base_dir / "layers").resolve()):
        raise BadRequest("zone file of that day is outside layers/")
    return path


def handle_api(path: str, q: dict, cfg: Config) -> dict:
    if path == "/api/health":
        zs = load_zones(None, cfg=cfg)
        return {"ok": True, "roads_ready": cfg.path("roads").exists(), "zones": zs.meta(),
                "zones_warnings": [w.to_dict() for w in zs.warnings()], "disclaimer": cfg["disclaimer"]}
    if path == "/api/zones":
        zs = load_zones(_zones(q, cfg), cfg=cfg)
        fc = zs.to_geojson()
        fc["metadata"]["warnings"] = [w.to_dict() for w in zs.warnings()]
        return fc
    if path == "/api/route":
        mode = _one(q, "mode", "foot")
        if mode not in MODES:
            raise BadRequest(f"'mode' must be one of {sorted(MODES)}")
        res = plan_civilian_route(_point(q, "from"), _point(q, "to"), mode,
                                  zones=_zones(q, cfg), cfg=cfg)
        return res.to_geojson()
    if path == "/api/clearance":
        bid = _one(q, "building")
        if not BUILDING_ID.match(bid):
            raise BadRequest("'building' must be an id like w89677381")
        plan = plan_clearance(bid, zones=_zones(q, cfg),
                              sites=_choice(q, "sites", SITE_CHOICES, "mock"), cfg=cfg)
        return plan.to_geojson()
    if path == "/api/storage_area":
        return allowed_clearance_area(_zones(q, cfg), cfg=cfg).to_geojson()
    if path == "/api/site_check":
        return _site_check(q, cfg)
    raise BadRequest(f"unknown endpoint {path}")


def _site_check(q: dict, cfg: Config) -> dict:
    """Check a place proposed on the map against the storage-site rules; if it passes and a
    building is given, plan the loaded truck route from that building to it."""
    at = _point(q, "at")
    bid = q.get("building", [""])[0]
    if bid and not BUILDING_ID.match(bid):
        raise BadRequest("'building' must be an id like w89677381")
    site = {"type": "FeatureCollection",
            "metadata": {"is_mock": False, "source": "place proposed in the web app"},
            "features": [{"type": "Feature", "geometry": {"type": "Point", "coordinates": at},
                          "properties": {"site_id": "proposed", "name": "Proposed site",
                                         "accepts": ["storage", "recycling"], "capacity_t": None,
                                         "remaining_capacity_t": None, "is_mock": False}}]}
    zones = _zones(q, cfg)
    status = clearance_sites_status("storage", zones=zones, sites=site, cfg=cfg).to_geojson()
    out = {"point": at, "eligibility": status["features"][0]["properties"], "metadata": status["metadata"],
           "rules_m": {cat: r["exclusion_m"] for cat, r in _active_categories(cfg).items()},
           "plan": None, "plan_error": None}
    if bid and out["eligibility"]["eligible"]:
        try:
            out["plan"] = plan_clearance(bid, zones=zones, sites=site, cfg=cfg).to_geojson()
        except RoutingError as exc:
            out["plan_error"] = exc.to_dict()
    return out


def make_handler(cfg: Config):
    root = str(cfg.base_dir)

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=root, **kw)

        def end_headers(self):
            # Page and data files: the browser must ask again on every load (new zones, new page
            # version show up after a normal reload). API answers already send no-store.
            if not self.path.startswith("/api/"):
                self.send_header("Cache-Control", "no-cache")
            super().end_headers()

        def log_message(self, fmt, *args):   # quieter: one line per API call only
            if self.path.startswith("/api/"):
                sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

        def _json(self, status: int, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path.startswith("/api/"):
                try:
                    with _lock:
                        body = handle_api(url.path, parse_qs(url.query), cfg)
                    self._json(200, body)
                except BadRequest as exc:
                    self._json(400, {"error_code": "INVALID_INPUT", "message": str(exc)})
                except RoutingError as exc:
                    self._json(400, exc.to_dict())
                except Exception as exc:  # report, keep serving
                    traceback.print_exc()
                    self._json(500, {"error_code": "SERVER_ERROR", "message": f"{type(exc).__name__}: {exc}"})
                return
            if url.path in STATIC_FILES or (url.path.startswith(STATIC_PREFIXES) and ".." not in url.path):
                return super().do_GET()
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_HEAD(self):
            path = urlparse(self.path).path
            if path in STATIC_FILES or (path.startswith(STATIC_PREFIXES) and ".." not in path):
                return super().do_HEAD()
            self.send_error(HTTPStatus.NOT_FOUND)

    return Handler


def serve(port: int = 8000, host: str = "127.0.0.1", cfg: Config | None = None) -> None:
    cfg = cfg or get_config()
    if not cfg.path("roads").exists():
        print("Road network missing: run `python -m routing setup` first "
              "(the web app works, but routes will fail until then).")
    else:
        try:   # load the road graph now, so the first visitor does not wait
            info = default_router(cfg).info()
            print(f"road network loaded (OSM {info.get('osm_timestamp')}, bbox {info.get('bbox')})")
        except Exception as exc:
            print(f"road network could not be loaded: {exc}")
    try:
        httpd = ThreadingHTTPServer((host, port), make_handler(cfg))
    except OSError as exc:
        if exc.errno in (48, 98):   # address already in use (macOS 48, Linux 98)
            sys.exit(f"Port {port} is already in use – another server is still running "
                     f"(e.g. `python -m http.server` or an older `serve` in another terminal).\n"
                     f"Stop it with Ctrl+C in that terminal, or start on another port: "
                     f"python -m routing serve --port {port + 1}")
        raise
    shown = "localhost" if host in ("127.0.0.1", "localhost") else host
    print(f"TerraShield web app: http://{shown}:{port}   (serving {Path(cfg.base_dir)}; Ctrl+C to stop)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()


def main(argv: list[str]) -> None:
    """--port / --host, or the environment variables PORT / HOST.
    Default: 127.0.0.1:8000 (only this computer). HOST=0.0.0.0 makes it reachable from other computers."""
    port = int(argv[argv.index("--port") + 1]) if "--port" in argv else int(os.environ.get("PORT", 8000))
    host = argv[argv.index("--host") + 1] if "--host" in argv else os.environ.get("HOST", "127.0.0.1")
    serve(port, host)
