# TerraShield

TerraShield helps volunteers and authorities clear war debris safely in Kharkiv, Ukraine.
Pilot area: **Nord-Saltivka**.

We combine building data, damage estimates and asbestos likelihood to estimate
debris volume, truck trips and clearance priority per building.

This repository holds the **data layers** and the **scripts that make them**.
The app is built separately by teammates and reads the files in `layers/`.

Built for the CASSINI Hackathon, Darmstadt (November 2026).

## Quick start

- **Just need the data?** Everything the app uses is in `layers/`. No download needed.
- **Want to rebuild the layers?** Do the Setup below, download the raw data into `data/`,
  then run the scripts in "How to run".

## Folder structure

```
TerraShield/
├── data/        raw inputs – NOT in Git (big files, licences)
├── layers/      small results the app reads – in Git
├── scripts/     one script per step: reads data/, writes layers/
└── routing/   routing around the danger zones (Python package + local web server)
```

| Path | What it is |
|------|------------|
| `layers/terrashield_buildings.geojson` | 361 OSM buildings with damage estimates (schema 1.1) |
| `layers/terrashield_buildings_metadata.json` | Metadata for the building layer |
| `layers/terrashield_buildings.schema.json` | JSON schema for the building layer |
| `scripts/build_buildings.py` | Builds the building layer from OSM, UNOSAT and GHSL (schema 1.0) |
| `scripts/add_eth_damage.py` | Adds ETH Zurich damage estimates to the building layer (schema 1.1) |
| `scripts/damage_eth.py` | Inspects the ETH parquet file (and can cut out an area) |
| `scripts/terrashield_multiday_3d_v2.py` | Wind model: 3D particle simulation of asbestos fibre spread from damaged buildings over several days |
| `scripts/fetch_openmeteo.py` | Downloads hourly past weather from Open-Meteo (free, no API key) as input for the wind model |
| `scripts/fetch_openweather.py` | Alternative: downloads hourly weather from OpenWeather (needs an API key) |
| `layers/wind/` | Wind model results (maps and time series as PNG) |
| `routing/` | Routes for civilians and clearance trucks around the wind model's zones; settings in `routing.yaml` |

## Setup

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```powershell
uv venv --python 3.12
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
uv pip install -r requirements.txt
```

DuckDB downloads its `spatial` extension on the first run (internet needed once).

## Raw data download

The raw data is not in Git: the files are too big (GitHub limit: 100 MB per file) and some
licences do not allow redistribution. Download them yourself and save them in `data/` with
exactly these names:

| File in `data/` | Where to get it |
|-----------------|-----------------|
| `buildings_preds.parquet` (~4.6 GB) | ETH Zurich, https://zenodo.org/records/15088349 |
| `GHS_AGE_1975052020_GLOBE_R2025A_54009_100_V1_0.tif` | Copernicus GHSL download page, https://human-settlement.emergency.copernicus.eu/download.php – product GHS-AGE R2025A, Mollweide (54009), 100 m, global file |
| `GHS_BUILT_H_ANBH_E2018_GLOBE_R2023A_54009_100_V1_0_R3_C21.tif` and `..._R4_C21.tif` | Same page – product GHS-BUILT-H R2023A, ANBH, epoch 2018, 54009, 100 m, tiles R3_C21 and R4_C21 (unzip) |
| `unosat_kharkiv.geojson` | UNITAR-UNOSAT damage assessment CE20220223UKR (file `CE20220223UKR_UNOSAT_Damage.gdb`), converted with GDAL: `ogr2ogr -f GeoJSON -t_srs EPSG:4326 unosat_kharkiv.geojson CE20220223UKR_UNOSAT_Damage.gdb Kharkiv_CDA_20220424` |
| `osm_cache_36.3482_50.0316_36.3706_50.0424.json` | Nothing to do: `build_buildings.py` downloads it from the OpenStreetMap Overpass API on the first run. A fresh download may give slightly different results, because OSM keeps changing. |

## How to run

Run every script from the repository root, with the virtual environment active.

Run them in this order:

```powershell
# 1) Build the building layer from OSM + UNOSAT + GHSL
#    (writes the three terrashield_buildings files in layers/, schema 1.0)
python scripts/build_buildings.py

# 2) Add ETH damage estimates to the building layer
#    (updates the same three files to schema 1.1; safe to re-run, takes a few minutes)
python scripts/add_eth_damage.py --buildings layers/terrashield_buildings.geojson --eth data/buildings_preds.parquet

# Optional: look at the ETH file (columns, time periods, value ranges)
python scripts/damage_eth.py inspect --source data/buildings_preds.parquet
```

Important: step 1 overwrites the layer without the ETH fields, so always run step 2 after it.

### Wind model (asbestos fibre spread)

A 3D particle model that simulates how wind carries asbestos fibres from damaged buildings,
over several days. It reads the building layer (height = floors × 3 m, damage class, asbestos
likelihood, debris) for 20 neighbouring buildings (list `AREA_IDS` in the script) and uses
schools, kindergartens and hospitals as measuring points. It covers wind profile and atmospheric
stability, rain wash-out, deposition, re-suspension and working hours (8–16 h).

```powershell
# With built-in demo weather (no download needed), 96 hours
python scripts/terrashield_multiday_3d_v2.py 96 demo

# With real past weather from Open-Meteo (no API key): one continuous 72 h run, so particles
# in the air and fibres on the ground carry over from one day to the next.
# Dates: 24-26 Nov 2023 = start of the latest ETH damage period (2023-11-24).
python scripts/fetch_openmeteo.py 2023-11-24 3 data/wetter_2023-11-24_3d.csv
python scripts/terrashield_multiday_3d_v2.py 72 data/wetter_2023-11-24_3d.csv - all
# "all" = whole area (all 361 buildings, all 35 damaged asbestos buildings as sources, ~1 h);
# without it the model uses its 20-building test area (AREA_IDS, ~10 min)

# Alternative: OpenWeather (needs an API key, never commit it)
$env:OWM_API_KEY = "<your key>"
python scripts/fetch_openweather.py 2026-11-23T00:00 96 data/wetter.csv
```

Output in `layers/wind/` (or in the folder set with `TS_OUT`), plus a summary table in the terminal:
`multiday_maps.png`, `multiday_timeseries.png`, `wind_zones.geojson` (daily values per 20 m cell and a
traffic light per damaged building, 30 m ring) and `wind_frames.json` (hourly frames for the animation). A 2-hour test takes about 20 s; longer runs with working hours
take much longer, because more particles are released. Comments and output are in German.

## Web map

`index.html` is a simple web map that reads `layers/terrashield_buildings.geojson` and
`layers/wind/wind_zones.geojson`. View it locally with a small web server (opening the file
directly does not work, the browser blocks loading the data):

```powershell
python -m http.server 8000      # then open http://localhost:8000
```

For routing, start `python -m routing serve` instead (same address, see [Routing](#routing)).

- **Civilian tab** (no tonnages – those are for planners)
  - *Help here* (start page): buildings with minor or moderate damage, each with a status ring from
    the wind model (highest air value within 30 m during 8–16 h): green below 0.01 f/cc (help possible),
    orange 0.01–0.1, red above 0.1, plus the fibre cloud on the map. Building details with volunteer
    count, time slot and a safety checklist before signing up. A day picker in the header switches
    between the demo days listed in `layers/wind/days.json`.
  - *Report*: report damage at a place (map or GPS), with description and optional photo.
    Photos are shrunk and re-encoded, which removes their location metadata.
  - *My pass*: volunteer pass with XP (sign-up +10, help done +100, report +30), levels and badges.
  - *Route* (needs `python -m routing serve`): tap start and destination, foot / bike / car; the
    blue route goes around the zones of the selected day, the grey dashed line is the fastest route
    for comparison. Shows whether red is crossed, metres per zone and all warnings.
- **Authorities tab**: Galileo planning view coming soon; *Asbestos storage sites* (needs `python -m routing serve`):
  map of where storage is allowed (not within 500 m of schools, kindergartens, hospitals, care homes,
  300 m of playgrounds and clinics, or in a red zone) and a check for any place on the map, with the
  truck route from a chosen building; *Clearance trucks*: best of the test storage sites; clearance estimate (tonnes, truck trips),
  largest debris first, full damage overview with asbestos and damage filters, and a preview of
  civilian reports and sign-ups.

Demo only: sign-ups and reports are stored in the visitor's browser (localStorage), nothing
is sent anywhere. A real version needs a backend that sends reports only to the authorities.

## Routing

`routing/` plans routes on OpenStreetMap roads around the wind model's zones. Plain
Python, no API key, works offline. Prototype area: Pivnichna Saltivka plus about 2.5 km on each side
(`routing.yaml` → `routing_area`, ~7 × 7 km); the roads and schools/hospitals for it are in
`layers/routing/`.

- **Civilians** (foot, bike, car): red zones are blocked, orange and yellow are avoided where possible.
- **Clearance trucks**: picks a storage site that keeps the distance rules (500 m to schools,
  kindergartens, hospitals, care homes; 300 m to playgrounds and clinics) and routes the loaded
  truck there. Trucks may cross red at a high cost.

```powershell
python -m routing serve            # web map + routing API, open http://localhost:8000
python -m routing setup --force    # only after changing routing_area: downloads roads + schools again
```

`serve` replaces `python -m http.server`: it serves the web map and answers its routing requests
(`/api/route`, `/api/clearance`, `/api/zones`). Locally it is only reachable from your own computer. The zones come from the wind
model's `wind_zones.geojson` of the day chosen in the day picker: air value ≥ 0.1 f/cc = red,
0.01–0.1 = orange, the same limits as the map (`routing.yaml` → `zones.wind_cells`). All other
settings (penalties, distance rules, road speeds) are in `routing.yaml`; values marked
`PLACEHOLDER` are not decided by the team yet. Test data (mock zones and sites) is created in `data/routing/`.

In Python, all points are `[lon, lat]`:

```python
from routing import plan_civilian_route, plan_clearance
r = plan_civilian_route([36.3440, 50.0400], [36.3740, 50.0400], "foot", zones="mock")
r.recommended.status, r.recommended.crosses_red, [w.code for w in r.warnings]
plan = plan_clearance("w89677381", zones="mock", sites="mock")    # sites="mock": no real storage sites yet
```

Results never call a route "safe" (only "no modelled exposure") and say when test data is used.

### Hosting on Render

`render.yaml` describes the whole app (web map + routing) as one free Render web service, so a
single link is enough to try it.

1. Sign in at [render.com](https://render.com) with GitHub.
2. **New → Blueprint**, choose this repository (Render may ask for access to it), then **Apply**.
   Render installs the packages and starts `python -m routing serve`; after a few minutes the app
   runs at `https://terrashield-….onrender.com`.
3. Every push to `main` deploys again.

Free plan: the service sleeps after 15 minutes without visitors; the next visit takes about a
minute. Open the link shortly before a demo. The server uses about 110 MB of the 512 MB.

## Data sources and licences

| Source | Used for | Licence / credit |
|--------|----------|------------------|
| **ETH Zurich** – Dietrich et al. (2025), *Communications Earth & Environment*, [doi:10.1038/s43247-025-02183-7](https://doi.org/10.1038/s43247-025-02183-7). Data: [Zenodo 15088349](https://zenodo.org/records/15088349). Code: [github.com/prs-eth/ukraine-damage-mapping-tool](https://github.com/prs-eth/ukraine-damage-mapping-tool) | Building damage estimates | Data: CC BY 4.0. Code: MIT |
| **OpenStreetMap** | Building footprints and attributes | ODbL – © OpenStreetMap contributors |
| **UNITAR-UNOSAT** – Kharkiv damage assessment, 2022-04-24 | Building damage classes | Check UNOSAT terms before redistribution |
| **Open-Meteo** – Historical Weather API | Hourly wind, rain and clouds for the wind model (24–26 Nov 2023) | CC BY 4.0 – Weather data by [Open-Meteo.com](https://open-meteo.com) |
| **OpenWeather** – One Call API 3.0 (timemachine) | Hourly wind, rain and clouds for the wind model | Check OpenWeather terms; weather files stay in `data/` |
| **Copernicus GHSL** – GHS-AGE and GHS-BUILT-H | Building age and height (asbestos likelihood, debris volume) | CC BY 4.0 – © European Union, European Commission Joint Research Centre (JRC) |

**Note on the layers:** `layers/terrashield_buildings.geojson` is derived from OpenStreetMap,
so it is shared under the **ODbL**: keep the attribution "© OpenStreetMap contributors",
and share derived databases under the same licence.

## Limitations

- All values (damage, asbestos likelihood, debris volume, truck trips, priority) are
  **estimates from models and remote sensing, not measurements**.
- Damage data reflects the date of the satellite imagery, not the current situation.
- ETH: the damage threshold (0.655) is an assumption; check it against the paper.
- ETH: the raw values in `buildings_preds.parquet` run from 0 to 255 and are divided by 255 to get
  0–1. This is inferred from the value range; confirm it against the ETH dataset description.
- ETH: only periods from 2022-02-24 (start of the full-scale invasion) are used. High values in the
  2021 periods are treated as model false alarms.
- ETH and UNOSAT agree on only a few buildings: UNOSAT shows damage on one date (2022-04-24),
  ETH covers 2022–2023 and uses different building outlines.
- Wind model: the emission rates and model parameters are assumptions, not measurements, and
  the model is **not validated**. Read the result as a relative warning zone, not as real fibre
  concentrations.
- Routing: travel times use simple speeds per road type (no traffic). The storage sites are test
  data until real sites and capacities are known.
- **Always verify on site** before acting, especially for asbestos and unexploded ordnance.
  TerraShield supports decisions; it does not replace inspection by qualified people.

## Roadmap

- Galileo positioning layer
- Truck routing with real storage sites (the prototype uses test sites)
- Show the wind model's warning zones on the web map
