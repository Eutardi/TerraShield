"""Local web server for the TerraShield web app (index.html) with a JSON routing API.

    python -m terrashield_routing serve            # http://localhost:8000
    python -m terrashield_routing serve --port 8080

Serves the web app (index.html + layers/) from the repo root, like `python -m http.server`, plus:

  GET /api/health
  GET /api/zones?zones=file|mock[&day=YYYY-MM-DD]           zones as used by the routing (normalised)
  GET /api/route?from=LON,LAT&to=LON,LAT&mode=foot|bike|car&zones=file|mock[&day=...]
  GET /api/clearance?building=w123&zones=file|mock[&day=...]&sites=mock|file

zones=file uses part C's zone file; with day=... the file of that demo day from
layers/wind/days.json (paths.wind_days), as chosen in the web app's day picker.

Responses are the results' .to_geojson(). Errors: HTTP 400 {"error_code", "message"}.
Only listens on 127.0.0.1. Standard library only (no extra packages).
"""

from __future__ import annotations

import json
import re
import sys
import threading
import traceback
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .civilian import plan_civilian_route
from .clearance import plan_clearance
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
    raise BadRequest(f"unknown endpoint {path}")


def make_handler(cfg: Config):
    root = str(cfg.base_dir)

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=root, **kw)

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
            self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)

    return Handler


def serve(port: int = 8000, cfg: Config | None = None) -> None:
    cfg = cfg or get_config()
    if not cfg.path("roads").exists():
        print("Road network missing: run `python -m terrashield_routing setup` first "
              "(the web app works, but routes will fail until then).")
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(cfg))
    print(f"TerraShield web app: http://localhost:{port}   (serving {Path(cfg.base_dir)}; Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()


def main(argv: list[str]) -> None:
    port = int(argv[argv.index("--port") + 1]) if "--port" in argv else 8000
    serve(port)
