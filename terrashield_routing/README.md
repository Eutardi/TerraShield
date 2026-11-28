# terrashield_routing (part D): routing around asbestos danger zones

Python package that plans routes in Kharkiv on OpenStreetMap roads and steers them around the
danger zones from the wind model. Plain Python (A* on OSM roads): no server, no API key, works
offline once the roads are downloaded.

- **Civilians** (foot / bike / car): red zones are blocked, orange and yellow are avoided where possible.
- **Clearance trucks**: choose a storage site that respects the distance rules around schools,
  hospitals, ..., then route there. Trucks may cross red, at a high cost.

*Planning estimates, not measurements. Verify on site before any work.* Never call a route
"safe"; say "no modelled exposure".

## Run it

From the repo root, with the project's virtual environment:

```bash
source .venv/bin/activate
pip install shapely pyproj httpx pyyaml       # once (Python >= 3.12)
python -m terrashield_routing setup           # once: downloads roads + schools/hospitals from OSM (several minutes)
```

```python
from terrashield_routing import plan_civilian_route, plan_clearance

r = plan_civilian_route([36.3440, 50.0400], [36.3740, 50.0400], "foot", zones="mock")
r.recommended.status, r.recommended.crosses_red, r.fastest.crosses_red   # ('ok', False, True)
[w.code for w in r.warnings]
r.to_geojson()                                 # FeatureCollection for a web map / geojson.io

plan = plan_clearance("w89677381", zones="mock", sites="mock")
plan["chosen_site_id"], plan["excluded_sites"]
```

The first route after start-up loads the road graph (a few seconds); later routes take well under
a second to a few seconds.

### In the web app

```bash
python -m terrashield_routing serve        # then open http://localhost:8000
```

Serves the web app (`index.html`, `layers/`) like `python -m http.server`, plus a JSON API that
the page calls (`server.py`, standard library only, listens on 127.0.0.1):

- **Civilian → Route**: tap start and destination; foot / bike / car; wind-model or test zones.
  Blue = recommended route, grey dashed = fastest route for comparison; dashed areas = the zones
  exactly as the routing uses them. The panel shows status, whether red is crossed, metres per
  zone level, the comparison with the fastest route and all warnings.
- **Authorities → Clearance trucks**: pick a damaged building (priority order) → chosen storage
  site, alternatives, excluded sites with reasons, loaded truck route.

API (all GET, results are `.to_geojson()`; errors: HTTP 400 `{error_code, message}`):
`/api/health`, `/api/zones?zones=file|mock`,
`/api/route?from=LON,LAT&to=LON,LAT&mode=foot|bike|car&zones=file|mock`,
`/api/clearance?building=w89677381&zones=file|mock&sites=mock|file`.

## Files it reads

All paths are in `routing.yaml -> paths`, relative to the repo root (works from any working dir).

| Path | From | If missing |
|---|---|---|
| `layers/terrashield_buildings.geojson` | part A (`scripts/build_buildings.py`), read-only | clearance by building id fails |
| `layers/wind/wind_zones.geojson` | part C (`scripts/terrashield_multiday_3d_v2.py`) | routes get **no zone penalties** + `ZONES_UNAVAILABLE` |
| `data/routing/roads_kharkiv.json.gz` | `setup()` (OSM) | downloaded on first use |
| `data/routing/sensitive_sites.geojson` | `setup()` (OSM) | only the 24 sites in the building file, + `SENSITIVE_SITES_INCOMPLETE` |
| `data/routing/clearance_sites.geojson` | real storage sites (none exist yet) | error; use `sites="mock"` |
| `data/routing/mock/*.mock.geojson` | created by `zones="mock"` / `sites="mock"` | — |

`data/` is git-ignored; everything under `data/routing/` is recreated automatically.
Other locations: `set_config(load_config(overrides={"paths": {...}}))`.

### Danger zones from part C

Part C's wind model writes `layers/wind/wind_zones.geojson`: 20 m cells with `air_d1`, `air_d2`, ...
(mean air concentration 8–16 h per model day, f/cc). `wind_cells.py` turns them into zones with the
team's thresholds in `routing.yaml -> zones.wind_cells`, the same as the web map (`index.html`):

| Level | Air value (f/cc) |
|---|---|
| red | ≥ 0.1 ("OSHA 8 h") |
| orange | 0.01 – 0.1 ("EU/Korea") |
| yellow | not defined |

Each day's zones are valid 08:00–16:00 local time (UTC+2). Outside that, or for past runs, part D
keeps the last available zones and warns `ZONES_STALE`; part C's file has no `generated` time, so
`ZONES_STALE` is always present. A run with `TS_SCENARIO` (hypothetical demo) counts as mock (`ZONES_MOCK`).
The model covers only the modelled area (`bbox`); outside it "no zone" means "not modelled".

### Danger-zone format (what `zones.py` accepts directly)

Any other zone source can also deliver this format directly:

```jsonc
{ "type": "FeatureCollection",
  "metadata": { "schema_version": "1.0", "model_run_id": "...", "generated": "2026-11-28T12:00:00Z",
                "source": "...", "is_mock": false, "bbox": [lon_min, lat_min, lon_max, lat_max] },
  "features": [ { "type": "Feature",
                  "geometry": { "type": "Polygon" | "MultiPolygon", "coordinates": [[[lon, lat], ...]] },
                  "properties": { "zone_id": "day1-red", "level": "red" | "orange" | "yellow",
                                  "valid_from": "...Z", "valid_to": "...Z" } } ] }
```

Only red/orange/yellow areas are listed; no feature = no modelled exposure. Part D handles
overlaps (worst wins), repair and simplification (red never shrinks). Invalid features are
reported (`ZONES_INVALID_FEATURES`) and skipped. **Part D never decides levels**: they come from part C.

## API

All points are **[lon, lat]**. `zones=` accepts `None` (configured file), `"mock"`, a path, a URL,
a GeoJSON dict or a `ZoneSet`. Every result has `.to_geojson()`.

| App | Functions |
|---|---|
| Civilian | `plan_civilian_route(origin, destination, mode, zones=)`, `check_route(route, position, zones=)` |
| Clearance truck | `plan_clearance(building_id or [lon, lat], depot=None, zones=, sites=)`, `plan_clearance_batch(zones, limit=)`, `clearance_sites_status(material=)`, `allowed_clearance_area(zones)` |

- Route status: `ok`, `origin_in_red`, `destination_adjusted`, `lowest_exposure_fallback`.
- `exposure`: metres / seconds per level on the final line; `exposure_score` = Σ seconds × weight
  (red 10, orange 3, yellow 1). A relative index, **not a dose**.
- Errors raise `RoutingError` with `.error_code`; warnings have `code`, `severity`
  (`info` / `caution` / `danger`), `message`. All codes and texts: `messages.py`.
- Mock data is never used silently: results report `zones_is_mock` and carry `ZONES_MOCK` /
  `CLEARANCE_SITES_MOCK`.

## Behaviour (settings in `routing.yaml`)

- Penalties: foot/bike red blocked, orange ×0.1, yellow ×0.5; car red blocked, orange ×0.3,
  yellow ×0.8; truck red ×0.1, orange ×0.4, yellow ×0.8, loaded trucks ×0.3 within 150 m of sensitive sites.
- Start in red: leave by the shortest way. Destination in red: nearest reachable point outside
  red (≤ 500 m). No route avoids red: lowest-exposure route with a warning.
- Storage sites are excluded within 500 m of schools, kindergartens, hospitals, care homes; within
  300 m of playgrounds and clinics; inside red; wrong material, full, or unreachable.
- Durations use simple speeds per road type: no traffic, no turn costs. Treat them as rough.
- Values marked `PLACEHOLDER` in `routing.yaml` are not decided by the team yet.

## Modules

`civilian.py` civilian routes · `clearance.py` truck site choice and routes · `zones.py` zone
loading · `wind_cells.py` part C cells → zones · `custom_model.py` zones → penalties · `local_router.py` road graph + A* ·
`router.py` optional self-hosted GraphHopper · `exposure.py` · `data.py` readers · `messages.py`
codes and texts · `geo.py` coordinates (EPSG:32637 for metres) · `results.py` · `mock.py` ·
`sensitive.py` / `overpass.py` OSM download · `prepare.py` `setup()` · `server.py` web server + API.

## Open questions

- Part C: a yellow threshold? A `generated` time (UTC) in `wind_zones.geojson`, so fresh runs are not stale?
- Real storage sites and their capacities; final exclusion radii; the `PLACEHOLDER` values.
