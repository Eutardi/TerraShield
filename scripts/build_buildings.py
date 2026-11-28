#!/usr/bin/env python3
"""
TerraShield: building dataset for Nord-Saltivka, Kharkiv (schema 1.0).

Builds layers/terrashield_buildings.geojson: every building with UNOSAT damage, age and height from
Copernicus GHSL, debris, asbestos likelihood, destination, truck trips and clearance priority,
plus schools / kindergartens / hospitals as point features.

Steps: 1. OSM buildings  2. footprints in meters  3. UNOSAT damage  4. GHSL age + height
       5. model  6. save GeoJSON + metadata + JSON Schema

Inputs  (data/, see README "Raw data download"):
  unosat_kharkiv.geojson
  GHS_AGE_1975052020_GLOBE_R2025A_54009_100_V1_0.tif
  GHS_BUILT_H_ANBH_E2018_GLOBE_R2023A_54009_100_V1_0_R3_C21.tif
  GHS_BUILT_H_ANBH_E2018_GLOBE_R2023A_54009_100_V1_0_R4_C21.tif
  osm_cache_<bbox>.json   (downloaded from Overpass on the first run if missing)

Outputs (layers/):
  terrashield_buildings.geojson, terrashield_buildings_metadata.json, terrashield_buildings.schema.json

Usage:
  python scripts/build_buildings.py

Then add the ETH damage estimates (schema 1.1):
  python scripts/add_eth_damage.py --buildings layers/terrashield_buildings.geojson --eth data/buildings_preds.parquet

Converted from terrashield.ipynb: same calculation, paths changed to data/ and layers/, plots removed.
"""

import json, math, os, platform, re, sys, time, datetime as dt
from pathlib import Path

import requests, rasterio, pandas as pd
from rasterio.warp import transform

# ---- Folders (relative to the repo root, so the script runs from any working directory)
ROOT   = Path(__file__).resolve().parent.parent
DATA   = ROOT / "data"
LAYERS = ROOT / "layers"

# ---- Area: Pivnichna Saltivka 1-5, Kharkiv (lon_min, lat_min, lon_max, lat_max), about 1600 x 1200 m
BBOX = (36.3482, 50.0316, 36.3706, 50.0424)

# ---- Input files (in data/)
# UNOSAT layer Kharkiv_CDA_20220424 (imagery 24 April 2022), converted from the UNOSAT .gdb with:
#   ogr2ogr -f GeoJSON -t_srs EPSG:4326 unosat_kharkiv.geojson CE20220223UKR_UNOSAT_Damage.gdb Kharkiv_CDA_20220424
DAMAGE_FILE    = DATA / "unosat_kharkiv.geojson"
GHS_AGE_TIF    = DATA / "GHS_AGE_1975052020_GLOBE_R2025A_54009_100_V1_0.tif"
GHS_HEIGHT_TIF = [DATA / "GHS_BUILT_H_ANBH_E2018_GLOBE_R2023A_54009_100_V1_0_R3_C21.tif",   # list of tiles: each building
                  DATA / "GHS_BUILT_H_ANBH_E2018_GLOBE_R2023A_54009_100_V1_0_R4_C21.tif"]   # uses the tile it lies on
OUT = LAYERS / "terrashield_buildings.geojson"

# ---- Model
MATCH_M         = 15      # max distance (m) from a UNOSAT point to a building
PREFER_OSM      = False   # False = GHS-AGE overwrites the OSM start_date
FACTOR          = 1.0     # debris tonnes per m2 floor area  (PLACEHOLDER, replace with a cited value)
DAMAGE_SHARE    = {"destroyed": 1.0, "severe": 0.6, "moderate": 0.25, "minor": 0.05, "none": 0.0}
FLOOR_HEIGHT_M  = 3.0     # height (m) -> floors
DEFAULT_FLOORS  = {"apartments": 9, "residential": 9, "house": 2, "detached": 2, "garage": 1, "garages": 1, "shed": 1,
                   "school": 3, "kindergarten": 2, "hospital": 5, "commercial": 3, "retail": 2, "industrial": 2}
DEFAULT_FLOORS_OTHER = 3
ASBESTOS_WEIGHT = {"high": 1.5, "medium": 1.15, "low": 0.8}   # planning weights in the priority score
SENSITIVE_RADIUS_M, SENSITIVE_BOOST = 250, 1.4                # school / kindergarten / hospital nearby
TRUCK_T         = {"storage": 10, "recycling": 25}            # sealed asbestos trucks vs normal trucks


# ---- Check inputs before doing any work
missing = [p.name for p in [DAMAGE_FILE, GHS_AGE_TIF, *GHS_HEIGHT_TIF] if not p.exists()]
if missing:
    sys.exit("Missing input files in data/:\n  " + "\n  ".join(missing) + "\nSee README, section 'Raw data download'.")
LAYERS.mkdir(parents=True, exist_ok=True)


# ==============================================================================================
# Helpers
# LocalProj turns degrees into meters around the middle of the box (accurate enough for one district).
# ==============================================================================================

class LocalProj:
    """lon/lat (degrees) <-> x/y (meters) around a reference point."""
    def __init__(self, lon0, lat0):
        self.lon0, self.lat0 = lon0, lat0
        self.kx, self.ky = 111320.0 * math.cos(math.radians(lat0)), 110574.0   # meters per degree
    def fwd(self, lon, lat): return (lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky
    def inv(self, x, y):     return self.lon0 + x / self.kx, self.lat0 + y / self.ky

def area_and_centroid(ring):
    """Shoelace formula: polygon area (m2) and centroid."""
    a = cx = cy = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        k = x1 * y2 - x2 * y1; a += k; cx += (x1 + x2) * k; cy += (y1 + y2) * k
    if abs(a) < 1e-9:
        xs, ys = zip(*ring); return 0.0, (sum(xs) / len(xs), sum(ys) / len(ys))
    return abs(a) / 2, (cx / (3 * a), cy / (3 * a))

def point_in_ring(x, y, ring):
    """Ray casting: is the point inside the polygon?"""
    inside = False
    for (xi, yi), (xj, yj) in zip(ring, ring[-1:] + ring[:-1]):
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi: inside = not inside
    return inside

def dist_to_ring(x, y, ring):
    """Shortest distance (m) from a point to the polygon edge."""
    best = 1e18
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        dx, dy = x2 - x1, y2 - y1; L = dx * dx + dy * dy
        t = 0 if L == 0 else max(0, min(1, ((x - x1) * dx + (y - y1) * dy) / L))
        best = min(best, math.hypot(x - x1 - t * dx, y - y1 - t * dy))
    return best

def sample_raster(paths, lonlats):
    """Pixel value under each lon/lat point. `paths` = one file or a list of tiles; nodata -> None."""
    out = [None] * len(lonlats)
    for path in paths if isinstance(paths, list) else [paths]:
        with rasterio.open(path) as src:
            xs, ys = transform("EPSG:4326", src.crs, [p[0] for p in lonlats], [p[1] for p in lonlats])
            L, B, R, T = src.bounds
            for i, (x, y) in enumerate(zip(xs, ys)):
                if out[i] is None and L <= x < R and B < y <= T:
                    v = float(next(src.sample([(x, y)]))[0])
                    if v != src.nodata: out[i] = v
    return out


# ==============================================================================================
# 1. OpenStreetMap buildings, schools, kindergartens, hospitals
# Downloaded once from Overpass and saved as a cache file in data/; later runs read the cache
# (delete it for fresh data).
# ==============================================================================================

w, s, e, n = BBOX
m = 0.006   # ~500 m margin for schools / hospitals just outside the box
QUERY = f"""[out:json][timeout:180];
(way["building"]({s},{w},{n},{e}); relation["building"]["type"="multipolygon"]({s},{w},{n},{e});
 nwr["amenity"~"^(school|hospital|kindergarten|clinic|college)$"]({s-m},{w-m},{n+m},{e+m}););
out tags geom;"""
CACHE = DATA / "osm_cache_{:.4f}_{:.4f}_{:.4f}_{:.4f}.json".format(*BBOX)

if os.path.exists(CACHE):
    osm = json.load(open(CACHE, encoding="utf-8")); print("OSM from cache:", CACHE.name)
else:
    for url in ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter"] * 2:
        try:
            r = requests.post(url, data={"data": QUERY}, headers={"User-Agent": "TerraShield-hackathon"}, timeout=240)
            r.raise_for_status(); osm = r.json(); break
        except Exception as ex:
            print("failed:", url, ex); time.sleep(5)
    else:
        raise RuntimeError("Overpass is down, try again in a few minutes")
    json.dump(osm, open(CACHE, "w", encoding="utf-8")); print("OSM downloaded, saved to", CACHE.name)

def outer_ring(el):
    if el["type"] == "way": return [(g["lon"], g["lat"]) for g in el.get("geometry", [])]
    for mem in el.get("members", []):
        if mem.get("role") == "outer" and mem.get("geometry"): return [(g["lon"], g["lat"]) for g in mem["geometry"]]
    return []

buildings, sites = [], []
for el in osm["elements"]:
    tags, ring = el.get("tags", {}), outer_ring(el) if el["type"] != "node" else []
    amen = tags.get("amenity")
    if amen in {"school", "hospital", "kindergarten", "clinic", "college"} and (ring or el["type"] == "node"):
        lon, lat = (el["lon"], el["lat"]) if el["type"] == "node" else (sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring))
        sites.append({"site": {"clinic": "hospital", "college": "school"}.get(amen, amen), "name": tags.get("name") or amen.title(), "lon": lon, "lat": lat})
    if "building" in tags and len(ring) >= 4:
        buildings.append({"id": f"{el['type'][0]}{el['id']}", "tags": tags, "ring_ll": ring[:-1] if ring[0] == ring[-1] else ring})

print(f"{len(buildings)} buildings, {len(sites)} schools / kindergartens / hospitals")


# ==============================================================================================
# 2. Footprints and centroids in meters
# ==============================================================================================

lons = [p[0] for b in buildings for p in b["ring_ll"]]; lats = [p[1] for b in buildings for p in b["ring_ll"]]
proj = LocalProj((min(lons) + max(lons)) / 2, (min(lats) + max(lats)) / 2)
for b in buildings:
    b["ring"] = [proj.fwd(*p) for p in b["ring_ll"]]
    b["area"], (b["cx"], b["cy"]) = area_and_centroid(b["ring"])
    b["c_ll"] = proj.inv(b["cx"], b["cy"])
    b["damage"], b["damage_date"], b["damage_match_m"] = "none", None, None
for st in sites: st["x"], st["y"] = proj.fwd(st["lon"], st["lat"])
print(f"footprints: median {pd.Series([b['area'] for b in buildings]).median():.0f} m2")


# ==============================================================================================
# 3. UNOSAT damage
# Each point goes to the building it lies in, or the nearest one within MATCH_M. Several points:
# the worst damage wins. Codes: 1 destroyed, 2 severe, 3 moderate, 4 possible (= minor);
# 5 / 7 craters are ignored.
# ==============================================================================================

CODES = {1: "destroyed", 2: "severe", 3: "moderate", 4: "minor"}
SEVERITY = {"none": 0, "minor": 1, "moderate": 2, "severe": 3, "destroyed": 4}
dmg = json.load(open(DAMAGE_FILE, encoding="utf-8"))["features"]

points, matched = [], 0
for f in dmg:
    (lon, lat), p = f["geometry"]["coordinates"][:2], f["properties"]
    cls = CODES.get(p.get("Main_Damage_Site_Class"))
    if not cls or not (w <= lon <= e and s <= lat <= n): continue      # crater, or outside the box
    x, y = proj.fwd(lon, lat); points.append((x, y))
    best, best_d = None, MATCH_M
    for b in buildings:
        if abs(b["cx"] - x) > 300 or abs(b["cy"] - y) > 300: continue     # skip far buildings quickly
        d = 0 if point_in_ring(x, y, b["ring"]) else dist_to_ring(x, y, b["ring"])
        if d <= best_d: best, best_d = b, d
        if d == 0: break
    if best:
        matched += 1
        if SEVERITY[cls] > SEVERITY[best["damage"]]:
            best.update(damage=cls, damage_date=(p.get("SensorDate") or "")[:10] or None, damage_match_m=round(best_d, 1))

DAMAGE_STATS = {"points_in_file": len(dmg), "points_in_bbox": len(points), "matched_to_building": matched, "unmatched": len(points) - matched}
print(DAMAGE_STATS, " (unmatched = probably not mapped in OSM)")


# ==============================================================================================
# 4. Copernicus GHSL: age and height
# Pixel under each building centroid. GHS-AGE period -> middle year (code 1 "before 1975" -> 1970).
# ANBH = average height in m.
# ==============================================================================================

GHS_AGE = {1: (1970, "before 1975"), 2: (1977, "1975-1980"), 3: (1982, "1980-1985"), 4: (1987, "1985-1990"),
           5: (1992, "1990-1995"), 6: (1997, "1995-2000"), 7: (2002, "2000-2005"), 8: (2007, "2005-2010"),
           9: (2012, "2010-2015"), 10: (2017, "2015-2020")}            # 0 = not built-up
centroids = [b["c_ll"] for b in buildings]
for b, a, h in zip(buildings, sample_raster(GHS_AGE_TIF, centroids), sample_raster(GHS_HEIGHT_TIF, centroids)):
    b["ghs_age"], b["ghs_height"] = GHS_AGE.get(int(a) if a is not None else None), h
print("age classes:", pd.Series([b["ghs_age"][1] if b["ghs_age"] else "none" for b in buildings]).value_counts().to_dict())
print(f"GHSL height: median {pd.Series([b['ghs_height'] for b in buildings if b['ghs_height']]).median():.1f} m")


# ==============================================================================================
# 5. Model
# Age: GHS-AGE (or OSM start_date if PREFER_OSM)
# Floors: OSM levels -> OSM height / 3 -> GHSL height / 3 -> default
# Asbestos: before 1991 high, 1991-2022 medium, after 2022 low, unknown high (precaution)
# Debris (t) = footprint x floors x FACTOR x damage share; asbestos-likely -> storage (10 t), else recycling (25 t)
# Priority = debris x asbestos weight x 1.4 if a school / kindergarten / hospital is within 250 m
# ==============================================================================================

def num(v):
    mm = re.search(r"[\d.]+", str(v).replace(",", ".")) if v else None
    return float(mm.group(0)) if mm else None

for b in buildings:
    t = b["tags"]; btype = t.get("building", "yes")
    mm = re.search(r"(1[89]\d\d|20\d\d)", t.get("start_date") or t.get("building:year") or "")
    oy = int(mm.group(1)) if mm else None
    if PREFER_OSM and oy or not b["ghs_age"]: year, src, label = oy, "OSM start_date" if oy else "unknown", None
    else:                                     (year, label), src = b["ghs_age"], "GHSL GHS-AGE"
    floors, fsrc = num(t.get("building:levels")), "OSM building:levels"
    if not floors and num(t.get("height")): floors, fsrc = round(num(t["height"]) / FLOOR_HEIGHT_M), "OSM height"
    if not floors and b["ghs_height"]:      floors, fsrc = round(b["ghs_height"] / FLOOR_HEIGHT_M), "GHSL ANBH"
    if not floors:                          floors, fsrc = DEFAULT_FLOORS.get(btype, DEFAULT_FLOORS_OTHER), "default"
    floors = max(1, int(floors))
    asb = "high" if year is None or year < 1991 else "medium" if year <= 2022 else "low"
    debris = b["area"] * floors * FACTOR * DAMAGE_SHARE[b["damage"]]
    dest = ("recycling" if asb == "low" else "storage") if debris else None
    near = min((math.hypot(st["x"] - b["cx"], st["y"] - b["cy"]) for st in sites), default=None)
    street, hn = t.get("addr:street"), t.get("addr:housenumber")
    b.update(type=btype, year=year, year_source=src, age_class=label, osm_year=oy, floors=floors, floors_source=fsrc,
             asbestos=asb, debris=debris, dest=dest, trips=math.ceil(debris / TRUCK_T[dest]) if debris else 0, near=near,
             score=debris * ASBESTOS_WEIGHT[asb] * (SENSITIVE_BOOST if near is not None and near < SENSITIVE_RADIUS_M else 1),
             name=t.get("name") or (f"{street} {hn}" if street and hn else street or ""), rank=None, priority=None,
             next_step="No clearance needed" if not debris else {"high": "Survey first", "medium": "Sample, then decide"}.get(asb, "Release for recycling"))

ranked = sorted([b for b in buildings if b["debris"]], key=lambda b: -b["score"])
for i, b in enumerate(ranked):
    b["rank"], b["priority"] = i + 1, ["High", "Medium", "Low"][min(2, 3 * i // len(ranked))]

print(f"damaged {len(ranked)} of {len(buildings)} | debris {sum(b['debris'] for b in ranked):,.0f} t | "
      f"truck trips {sum(b['trips'] for b in ranked)} | next steps {pd.Series([b['next_step'] for b in ranked]).value_counts().to_dict()}")


# ==============================================================================================
# 6. Save GeoJSON + metadata + JSON Schema
# terrashield_buildings.geojson          the data, with a metadata block (sources, fields, parameters, quality)
# terrashield_buildings_metadata.json    the same metadata as its own file (GIS tools ignore the block in the GeoJSON)
# terrashield_buildings.schema.json      JSON Schema so other programs can validate the file
# ==============================================================================================

def F(type_, description, unit=None, enum=None, nullable=False, fmt=None):
    return {"type": type_, "nullable": nullable, "description": description} | \
           ({"unit": unit} if unit else {}) | ({"enum": enum} if enum else {}) | ({"format": fmt} if fmt else {})

BUILDING_FIELDS = {
    "id":                  F("string",  "OSM id: 'w' = way or 'r' = relation, followed by the OSM number"),
    "name":                F("string",  "OSM name, or street + house number; empty string if unknown"),
    "type":                F("string",  "OSM building tag (apartments, house, garage, yes = unspecified, ...)"),
    "damage":              F("string",  "UNOSAT damage class (worst point matched to the building)", enum=list(SEVERITY)),
    "damage_date":         F("string",  "Date of the satellite image showing the damage", nullable=True, fmt="date"),
    "damage_match_m":      F("number",  "Distance from the UNOSAT point to the building outline; 0 = inside", "m", nullable=True),
    "year":                F("integer", "Estimated construction year", nullable=True),
    "year_source":         F("string",  "Origin of 'year'", enum=["GHSL GHS-AGE", "OSM start_date", "unknown"]),
    "age_class":           F("string",  "GHS-AGE period, e.g. '1980-1985'", nullable=True),
    "osm_year":            F("integer", "Construction year from OSM start_date, if mapped", nullable=True),
    "floors":              F("integer", "Number of floors used in the calculation"),
    "floors_source":       F("string",  "Origin of 'floors'", enum=["OSM building:levels", "OSM height", "GHSL ANBH", "default"]),
    "asbestos":            F("string",  "Asbestos likelihood from construction year (not a measurement)", enum=["high", "medium", "low"]),
    "footprint_m2":        F("integer", "Area of the building outline", "m2"),
    "floor_area_m2":       F("integer", "footprint_m2 x floors", "m2"),
    "debris_t":            F("integer", "Estimated debris; 0 = no clearance needed", "t"),
    "destination":         F("string",  "Where the debris goes; null if no debris", enum=["storage", "recycling"], nullable=True),
    "truck_trips":         F("integer", "Number of truck loads", "trips"),
    "nearest_sensitive_m": F("integer", "Distance from the centroid to the nearest school, kindergarten or hospital", "m", nullable=True),
    "priority_rank":       F("integer", "Clearance order, 1 = first; null if no debris", nullable=True),
    "priority":            F("string",  "Priority class; null if no debris", enum=["High", "Medium", "Low"], nullable=True),
    "next_step":           F("string",  "Recommended action", enum=["No clearance needed", "Survey first", "Sample, then decide", "Release for recycling"]),
    "lon":                 F("number",  "Centroid longitude (EPSG:4326)", "degree"),
    "lat":                 F("number",  "Centroid latitude (EPSG:4326)", "degree"),
}
SITE_FIELDS = {"site": F("string", "Kind of site", enum=["school", "kindergarten", "hospital"]),
               "name": F("string", "OSM name, or a generic name")}

close = lambda ring: [[round(x, 7), round(y, 7)] for x, y in ring + ring[:1]]
features = [{"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [close(b["ring_ll"])]}, "properties": {
    "id": b["id"], "name": b["name"], "type": b["type"], "damage": b["damage"], "damage_date": b["damage_date"],
    "damage_match_m": b["damage_match_m"], "year": b["year"], "year_source": b["year_source"], "age_class": b["age_class"],
    "osm_year": b["osm_year"], "floors": b["floors"], "floors_source": b["floors_source"], "asbestos": b["asbestos"],
    "footprint_m2": round(b["area"]), "floor_area_m2": round(b["area"] * b["floors"]), "debris_t": round(b["debris"]),
    "destination": b["dest"], "truck_trips": b["trips"], "nearest_sensitive_m": None if b["near"] is None else round(b["near"]),
    "priority_rank": b["rank"], "priority": b["priority"], "next_step": b["next_step"],
    "lon": round(b["c_ll"][0], 6), "lat": round(b["c_ll"][1], 6)}} for b in buildings]
features += [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [st["lon"], st["lat"]]},
              "properties": {"site": st["site"], "name": st["name"]}} for st in sites]

# ---- self-check: every feature must match its field definitions
PY = {"string": str, "integer": int, "number": (int, float)}
problems = []
for f in features:
    props = f["properties"]; spec = BUILDING_FIELDS if "id" in props else SITE_FIELDS
    if set(props) != set(spec): problems.append((props.get("id"), "fields", set(props) ^ set(spec)))
    for k, d in spec.items():
        v = props.get(k)
        if (v is None and not d["nullable"]) or (v is not None and (not isinstance(v, PY[d["type"]]) or v not in d.get("enum", [v]))):
            problems.append((props.get("id"), k, v))
print("self-check:", "OK" if not problems else f"{len(problems)} PROBLEMS, e.g. {problems[:3]}")

# ---- metadata
P = [f["properties"] for f in features if "id" in f["properties"]]
D = [p for p in P if p["debris_t"]]
count = lambda key: pd.Series([p[key] for p in P], dtype=object).fillna("none").value_counts().to_dict()
SCHEMA_FILE = OUT.with_name(OUT.stem + ".schema.json")
META_FILE   = OUT.with_name(OUT.stem + "_metadata.json")
meta = {
    "schema_version": "1.0",
    "dataset_id": "terrashield-buildings-nord-saltivka",
    "title": "TerraShield building dataset: war-damage debris, asbestos likelihood and clearance priority",
    "area": "Pivnichna Saltivka (Nord-Saltivka), Kharkiv, Ukraine",
    "description": "One Polygon per OSM building with UNOSAT damage, Copernicus GHSL age and height, estimated debris, "
                   "asbestos likelihood, destination, truck trips and clearance priority. Point features with a 'site' "
                   "property are schools, kindergartens and hospitals.",
    "status": "prototype", "disclaimer": "Planning estimates, not measurements. Verify on site before any work.",
    "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "crs": {"name": "EPSG:4326", "uri": "http://www.opengis.net/def/crs/OGC/1.3/CRS84", "axis_order": "lon, lat"},
    "bbox": list(BBOX), "bbox_order": "lon_min, lat_min, lon_max, lat_max",
    "temporal": {"damage_imagery_date": "2022-04-24", "osm_data_timestamp": osm.get("osm3s", {}).get("timestamp_osm_base"),
                 "ghsl_age_epochs": "1975-2020", "ghsl_height_epoch": "2018"},
    "feature_kinds": {"building": {"geometry": "Polygon", "identified_by": "properties.id", "fields": BUILDING_FIELDS},
                      "site": {"geometry": "Point", "identified_by": "properties.site", "fields": SITE_FIELDS}},
    "json_schema": SCHEMA_FILE.name,
    "sources": [
        {"id": "osm", "used_for": ["buildings", "sites", "floors", "names"], "name": "OpenStreetMap via Overpass API",
         "licence": "ODbL-1.0", "attribution": "(c) OpenStreetMap contributors"},
        {"id": "unosat", "used_for": ["damage"], "name": "UNITAR-UNOSAT Comprehensive Damage Assessment, Kharkiv",
         "layer": "Kharkiv_CDA_20220424", "event_code": "CE20220223UKR", "licence": None, "attribution": "UNITAR-UNOSAT",
         "note": "check UNOSAT terms of use before redistribution"},
        {"id": "ghs_age", "used_for": ["year"], "name": "Copernicus GHSL GHS-AGE R2025A", "resolution_m": 100,
         "producer": "European Commission, Joint Research Centre", "licence": "CC-BY-4.0"},
        {"id": "ghs_built_h", "used_for": ["floors"], "name": "Copernicus GHSL GHS-BUILT-H ANBH R2023A", "resolution_m": 100,
         "producer": "European Commission, Joint Research Centre", "licence": "CC-BY-4.0"}],
    "parameters": {
        "damage_match_max_m": MATCH_M, "unosat_class_map": {str(k): v for k, v in CODES.items()} | {"5": None, "7": None},
        "prefer_osm_year": PREFER_OSM, "ghs_age_classes": {str(k): {"period": v[1], "year_used": v[0]} for k, v in GHS_AGE.items()},
        "floor_height_m": FLOOR_HEIGHT_M, "floors_order": ["OSM building:levels", "OSM height", "GHSL ANBH", "default"],
        "default_floors": DEFAULT_FLOORS | {"other": DEFAULT_FLOORS_OTHER},
        "asbestos_rule": {"high": "year < 1991 or unknown", "medium": "1991 <= year <= 2022", "low": "year > 2022"},
        "debris_factor_t_per_m2": FACTOR, "debris_factor_is_placeholder": True, "damage_share": DAMAGE_SHARE,
        "destination_rule": {"storage": "asbestos high or medium", "recycling": "asbestos low"}, "truck_capacity_t": TRUCK_T,
        "asbestos_weight": ASBESTOS_WEIGHT, "sensitive_radius_m": SENSITIVE_RADIUS_M, "sensitive_boost": SENSITIVE_BOOST,
        "priority_classes": "damaged buildings ranked by score, split into thirds"},
    "formulas": {
        "debris_t": "footprint_m2 * floors * debris_factor_t_per_m2 * damage_share[damage]",
        "truck_trips": "ceil(debris_t / truck_capacity_t[destination])",
        "priority_score": "debris_t * asbestos_weight[asbestos] * (sensitive_boost if nearest_sensitive_m < sensitive_radius_m else 1)"},
    "quality": {"self_check_passed": not problems, "buildings": len(P), "sites": len(features) - len(P),
                "damage_points": DAMAGE_STATS, "year_source": count("year_source"), "floors_source": count("floors_source"),
                "damaged_buildings": len(D), "debris_t_total": sum(p["debris_t"] for p in D),
                "truck_trips_total": sum(p["truck_trips"] for p in D)},
    "limitations": [
        "Damage shows the situation on 2022-04-24 only; later damage is not included.",
        f"UNOSAT points more than {MATCH_M} m from any OSM building are not counted (structure probably missing in OSM).",
        "GHSL values are 100 m averages: GHSL height / 3 tends to underestimate floors of tall blocks.",
        "Asbestos likelihood is inferred from construction year only.",
        "The debris factor is a placeholder; tonnages are indicative only."],
    "software": {"name": "scripts/build_buildings.py", "python": platform.python_version()},
}

# ---- JSON Schema built from the same field definitions
def schema_of(spec):
    props = {k: {"type": [d["type"], "null"] if d["nullable"] else d["type"], "description": d["description"]}
                | ({"enum": d["enum"] + [None] * d["nullable"]} if "enum" in d else {}) | ({"format": d["format"]} if "format" in d else {})
             for k, d in spec.items()}
    return {"type": "object", "properties": props, "required": list(spec), "additionalProperties": False}
kind = lambda geom, spec: {"type": "object", "properties": {"geometry": {"properties": {"type": {"const": geom}}}, "properties": schema_of(spec)}}
schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "title": f"{meta['title']} (schema {meta['schema_version']})",
          "type": "object", "required": ["type", "features"],
          "properties": {"type": {"const": "FeatureCollection"}, "metadata": {"type": "object"},
                         "features": {"type": "array", "items": {"oneOf": [kind("Polygon", BUILDING_FIELDS), kind("Point", SITE_FIELDS)]}}}}

def save(obj, path, **kw):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, **kw)

save({"type": "FeatureCollection", "metadata": meta, "features": features}, OUT)
save(meta, META_FILE, indent=2)
save(schema, SCHEMA_FILE, indent=2)
print(f"saved {OUT.relative_to(ROOT)} + metadata + schema (schema 1.0)")
print("next: python scripts/add_eth_damage.py --buildings layers/terrashield_buildings.geojson --eth data/buildings_preds.parquet")
