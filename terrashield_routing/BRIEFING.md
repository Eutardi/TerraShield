# terrashield_routing: briefing for the integrating agent

> **Who this is for:** a Claude Code agent that gets this folder together with the teammates'
> code and has to connect them for a **hackathon prototype**.
> **Status:** 2026-11-28. This is the only document for this package.
> **If something here conflicts with what you find, stop and ask the user. Don't guess.**
> This is a safety-related prototype.

## 1. What this is

TerraShield helps war-damaged Kharkiv (study area: Pivnichna Saltivka) deal with asbestos debris.
Teammates own: **A** the building file (damage, asbestos, debris, priority), **B** a debris model
that feeds A, and **C** a danger-zone model (red/orange/yellow from asbestos + weather). This
folder is **part D: routing**.

There will be **two separate apps**, both using this package:

| App | Functions it uses |
|---|---|
| **Civilian app** (foot / bike / car) | `plan_civilian_route`, `check_route` |
| **Clearance-truck app** | `plan_clearance`, `plan_clearance_batch`, `clearance_sites_status`, `allowed_clearance_area` |

Both share the zone handling, so both react the same way to part C's zones.

**Routing runs in plain Python on OpenStreetMap roads (`local_router.py`)**: no server, no API key,
no usage limits, works offline. Zones change the cost of each road segment: red blocked for
civilians, orange and yellow penalised; trucks may cross red at a high cost. Travel times come from
simple per-road-type speeds (in `routing.yaml`). There is no live traffic, and turn-by-turn is
basic ("Follow <street>").

## 2. Files

```
terrashield_routing/
  BRIEFING.md          this file
  routing.yaml         ALL settings (penalties, radii, speeds, paths); PLACEHOLDER = not decided yet
  __init__.py          public API (section 4)
  civilian.py          civilian routes: edge cases, fallback, leak check, fastest comparison, check_route
  clearance.py         truck site choice + routes, allowed area, batch
  zones.py             reads part C's zone file: validate, worst-level-wins, never shrink red, zones_version
  custom_model.py      zones -> per-request penalties (format understood by both engines)
  local_router.py      the routing engine: OSM roads + A*, download_roads()
  router.py            Router interface + optional GraphHopperRouter (only if engine: graphhopper)
  exposure.py          metres/seconds per level on a route, exposure_score
  data.py              readers for buildings, storage sites, sensitive sites
  messages.py          every warning/error code and text (add Ukrainian here)
  geo.py               all coordinate conversion ([lon, lat] <-> metres, EPSG:32637)
  results.py           result objects with .to_geojson()
  mock.py              mock zones / sites (is_mock: true)
  sensitive.py         schools, kindergartens, hospitals, ... from OSM
  overpass.py          OSM download client (tries several servers)
  prepare.py           setup(): creates missing data files
  data/sensitive_sites.geojson   1,872 sensitive sites in Kharkiv (OSM, 2026-11-28)
  data/roads_kharkiv.json.gz     Kharkiv road network (OSM); downloaded again by setup() if missing
  contracts/           JSON Schemas + examples: the agreed file formats
    danger_zones.schema.json      part C -> D (NOT yet signed off by part C)
    clearance_sites.schema.json   storage sites -> D
    sensitive_sites.schema.json   format of data/sensitive_sites.geojson
```

Install: `pip install shapely pyproj httpx pyyaml` (Python ≥ 3.12; the teammates use 3.14).

## 3. Input files (relative to the working directory, e.g. the notebook folder)

| Path (routing.yaml -> paths) | From | If missing |
|---|---|---|
| `data/terrashield_buildings.geojson` | part A, **read-only** | clearance by building id fails |
| `data/danger_zones.geojson` | part C, format = `contracts/danger_zones.schema.json` | routes get **no zone penalties** + `ZONES_UNAVAILABLE` warning |
| `data/clearance_sites.geojson` | real storage sites (none exist yet) | error; use `sites="mock"` |
| `data/mock/*.mock.geojson` | created automatically by `zones="mock"` / `sites="mock"` | — |

If the teammates' files are elsewhere, don't move them. Point the config at them instead:

```python
from terrashield_routing import load_config, set_config
set_config(load_config(base_dir="<project root>",
                       overrides={"paths": {"buildings": "<part A output>", "danger_zones": "<part C output>"}}))
```

## 4. Public API

All points are **[lon, lat]** (GeoJSON order). `zones=` accepts `None` (configured file),
`"mock"`, a path, a URL, a GeoJSON dict or a `ZoneSet`. Every result has `.to_geojson()`,
which returns a FeatureCollection with top-level `metadata`, ready for a web map or geojson.io.

```python
from terrashield_routing import setup, plan_civilian_route, check_route, plan_clearance

setup()   # first time only: creates whatever data is missing (roads, sensitive sites, mock data)

r = plan_civilian_route([36.3440, 50.0400], [36.3740, 50.0400], "foot", zones="mock")
r.recommended.status        # ok | origin_in_red | destination_adjusted | lowest_exposure_fallback
r.recommended.exposure      # {"red": {"distance_m", "duration_s"}, "orange": ..., "yellow": ..., "none": ...}
r.recommended.crosses_red, r.recommended.max_level, r.recommended.advice
r.fastest                   # plain fastest route for comparison
r.metadata["comparison"]    # extra seconds, metres of each level avoided vs fastest
[w.code for w in r.warnings]
r.to_geojson()

check_route(r, position=[36.35, 50.04], zones=new_zones)   # E8: still_valid, reroute_recommended, new_route

plan = plan_clearance("w89677381", depot=None, zones="mock", sites="mock")   # building id or [lon, lat]
plan["chosen_site_id"], plan["alternative_site_ids"]
plan["excluded_sites"]      # [{"site_id", "reasons": ["TOO_CLOSE_TO:school:<name>:<m>", "WRONG_MATERIAL", ...]}]
plan["building"]            # debris_t, truck_trips, priority, next_step from part A
plan.to_geojson()           # loaded leg(s), empty leg if depot, pickup, all sites with role + eligibility
```

Other functions:
- `plan_clearance_batch(zones, limit=None)`: every damaged building in priority order.
- `clearance_sites_status(material="storage")`: eligibility of every site.
- `allowed_clearance_area(zones)`: where new storage sites could go, plus exclusion buffers.
- `load_zones(source, at=None)`.

**Errors** raise `RoutingError` with `.error_code`: `POINT_OUT_OF_AREA`, `LATLON_SWAPPED`,
`POINT_NOT_ROUTABLE`, `DESTINATION_IN_RED_NO_ALTERNATIVE`, `NO_ROUTE`, `UNKNOWN_BUILDING`,
`ROUTER_UNAVAILABLE`, `CLEARANCE_SITES_UNAVAILABLE`, `INVALID_INPUT`.
Warnings: see `messages.py::WARNINGS`. Each has a `code`, a `severity`
(`info`/`caution`/`danger`) and a `message`.

## 5. Behaviour (already implemented; don't re-derive)

- **Penalties** (`routing.yaml -> multipliers`):
  - foot/bike: red blocked, orange ×0.1, yellow ×0.5
  - car: red blocked, orange ×0.3, yellow ×0.8
  - truck: red ×0.1, orange ×0.4, yellow ×0.8; loaded trucks also ×0.3 within 150 m of sensitive sites
- **Edge cases:**
  - start in red → leave by the shortest way;
  - destination in red → nearest reachable point outside red (≤ 500 m);
  - no route avoids red → lowest-exposure route with a `danger` (foot/bike) or `caution` (car) warning;
  - route still enters blocked red → retry, then a `ROUTE_LEAK` warning;
  - zones missing or old → `ZONES_UNAVAILABLE` / `ZONES_STALE`.
- **Exposure** is measured on the final route line. `exposure_score` = Σ seconds × weight (red 10,
  orange 3, yellow 1). It is a relative index, **not a dose**.
- **Storage sites** are excluded when they are:
  - within 500 m of a school, kindergarten, hospital or care home;
  - within 300 m of a playground or clinic;
  - inside red;
  - for the wrong material, out of capacity, or unreachable.

  The remaining sites are ranked by time, exposure, km near sensitive sites, and a bonus for extra distance.

## 6. Rules (non-negotiable)

- **Never call a route "safe".** Say "no modelled exposure". Keep the disclaimer: *"Planning
  estimates, not measurements. Verify on site before any work."*
- **Part D never decides danger levels or thresholds.** Levels come only from part C. If part C's
  output isn't red/orange/yellow polygons, don't invent a classification. Ask the user.
- **Don't modify the teammates' files**, and don't change `contracts/` without the user's OK.
- **Mock data is explicit** (`zones="mock"`, `sites="mock"`), always `is_mock: true`. Never
  substitute it silently. Results report `zones_is_mock`.
- [lon, lat] everywhere outside `geo.py`. All tunables live in `routing.yaml`. Ask before adding
  dependencies. No paid or Google routing APIs.

## 7. Your tasks

1. Read the teammates' notebook/code. Find where part A writes the building file and what part C
   outputs. Compare part C's output with `contracts/danger_zones.schema.json` and report the gaps.
   If they differ, propose a fix (part C writes the contract format, or a small adapter) and let
   the user decide.
2. Wire paths with `set_config(load_config(...))` (section 3).
3. In each app (or the notebook), call only the functions listed in section 1 for that app. Show
   `status`, the warnings and `.to_geojson()` on a map. Use `zones="mock"` / `sites="mock"`
   until real data exists, and label it as mock in the UI.
4. Smoke check:
   ```python
   setup()
   plan_civilian_route([36.3440, 50.0400], [36.3740, 50.0400], "foot", zones="mock")
   ```
   It should return status `ok` and `crosses_red == False`, while `r.fastest.crosses_red` is `True`.
   Then run `plan_clearance("w89677381", zones="mock", sites="mock")` and check that a site is chosen
   and `mock-near-school` is excluded.

## 8. Limits and open questions

- Road speeds are simple defaults per road type (no traffic, no turn costs). Treat durations as rough.
- The first route after start-up loads the road graph (a few seconds). After that, routes take
  well under a second to a few seconds, depending on distance.
- Without `data/danger_zones.geojson` every route carries `ZONES_UNAVAILABLE`, which is intended.
- Optional upgrade: set `routing.engine: graphhopper` to use a self-hosted GraphHopper 11.1
  (Java ≥ 25). GraphHopper's hosted **free** plan can't avoid zones, so don't use it.
- Open questions:
  - Has part C signed off the zone format?
  - Where are the real storage sites, and what are their capacities?
  - What are the final exclusion radii?
  - Are the PLACEHOLDER values in `routing.yaml` acceptable?
