#!/usr/bin/env python3
"""
Add the ETH Zurich damage estimates to the TerraShield building dataset (schema 1.0 -> 1.1).

For every OSM building in terrashield_buildings.geojson, the script finds the overlapping
Overture buildings in ETH's buildings_preds.parquet and adds their damage estimate, weighted by
overlap area. Existing fields (UNOSAT damage, debris, priority, ...) are not changed.

Source (credit in app and pitch):
  Dietrich et al. (2025), "An open-source tool for mapping war destruction at scale in Ukraine
  using Sentinel-1 time series", Communications Earth & Environment, doi:10.1038/s43247-025-02183-7.
  Data: Zenodo record 15088349 (buildings_preds.parquet), CC BY 4.0.

Usage:
  python scripts/add_eth_damage.py \
      --buildings data/terrashield_buildings.geojson \
      --eth data/buildings_preds.parquet

Writes (in place by default, re-running is safe):
  terrashield_buildings.geojson, terrashield_buildings_metadata.json,
  terrashield_buildings.schema.json  (all next to --buildings, unless --out is given)

Needs: duckdb (with the spatial extension, installed on first run).
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

DATE_COL = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Assumption taken from ETH's file name n_buildings_damaged_adm3_t0_655.geojson.
# Check against the paper before quoting numbers.
DEFAULT_THRESHOLD = 0.655

# Only periods from the full-scale invasion on count as war damage. Earlier periods (2021) are
# pre-war, so high values there are model false alarms.
WAR_START = "2022-02-24"

# The Zenodo file stores the 0-1 damage probability as 0-255 (max value in the file: 250).
# Assumption from the value range; confirm against the ETH dataset description.
RAW_SCALE = 255.0

# Kharkiv lies in UTM zone 37N: metric areas for the overlap weights.
METRIC_CRS = "EPSG:32637"

# Margin around the dataset bbox when reading ETH buildings (degrees).
BBOX_MARGIN = 0.002

ETH_FIELDS = {
    "eth_damage": {
        "type": ["number", "null"],
        "description": "ETH damage estimate (0-1), highest value over all periods, weighted by overlap "
                       "with the matched Overture buildings; null if no match or no prediction",
    },
    "eth_damage_latest": {
        "type": ["number", "null"],
        "description": "ETH damage estimate (0-1) of the last period, weighted like eth_damage",
    },
    "eth_damaged": {
        "type": ["boolean", "null"],
        "description": "true if eth_damage is at least the ETH threshold (see metadata parameters)",
    },
    "eth_first_period": {
        "type": ["string", "null"],
        "format": "date",
        "description": "Start date of the first period in which a matched building passed the threshold",
    },
    "eth_coverage": {
        "type": ["number", "null"],
        "description": "Share of the OSM footprint covered by matched Overture buildings (0-1)",
    },
    "damage_flag": {
        "type": "string",
        "enum": ["both", "unosat_only", "eth_only", "neither", "no_eth"],
        "description": "Agreement between UNOSAT damage and ETH estimate; no_eth = no ETH value",
    },
}


# ----------------------------------------------------------------------------------------------
# Step 1: spatial matching in DuckDB
# ----------------------------------------------------------------------------------------------

def match_eth(buildings: Path, eth: str, bbox: list[float], threshold: float) -> tuple[dict, list[str], float]:
    """Return {osm_id: {eth fields without damage_flag}}, the ETH war periods used, and the value scale."""
    import duckdb

    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial; INSTALL httpfs; LOAD httpfs;")

    cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{eth}')").fetchall()]
    dates = sorted(c for c in cols if DATE_COL.match(c))
    # The Zenodo file stores outlines as text (geometry_wkt); older versions used binary (geometry_wkb).
    if "geometry_wkb" in cols:
        geom_expr = "ST_GeomFromWKB(geometry_wkb)"
    elif "geometry_wkt" in cols:
        geom_expr = "ST_GeomFromText(geometry_wkt)"
    else:
        geom_expr = None
    if geom_expr is None or not dates:
        sys.exit(f"Unexpected ETH columns: {cols}. Run damage_eth.py inspect and adapt the script.")

    q = lambda c: '"' + c + '"'
    war_dates = [d for d in dates if d >= WAR_START]
    if not war_dates:
        sys.exit(f"No ETH periods on or after {WAR_START}. Found: {dates}")
    print(f"Using {len(war_dates)} war periods {war_dates[0]} .. {war_dates[-1]} "
          f"(skipping {len(dates) - len(war_dates)} pre-war periods)")
    x0, y0, x1, y1 = bbox[0] - BBOX_MARGIN, bbox[1] - BBOX_MARGIN, bbox[2] + BBOX_MARGIN, bbox[3] + BBOX_MARGIN

    # Cheap prefilter on the building's lon/lat columns (if present) before decoding any geometry.
    prefilter = ""
    if "lon" in cols and "lat" in cols:
        m = 0.01  # extra margin (~1 km) so large buildings whose centre lies just outside are kept
        prefilter = f"WHERE lon BETWEEN {x0 - m} AND {x1 + m} AND lat BETWEEN {y0 - m} AND {y1 + m}"

    # Value scale: 0-1 probabilities, or stored as 0-255.
    raw_max = con.execute(
        f"SELECT max(greatest({', '.join(q(d) for d in dates)})) FROM read_parquet('{eth}') {prefilter}"
    ).fetchone()[0]
    scale = RAW_SCALE if raw_max is not None and raw_max > 1 else 1.0
    print(f"Highest raw ETH value in area: {raw_max:.1f} -> dividing by {scale:g}")

    v = lambda d: f"({q(d)} / {scale})"
    greatest = ", ".join(v(d) for d in war_dates)
    first = " ".join(f"WHEN {v(d)} >= {threshold} THEN '{d}'" for d in war_dates)

    print(f"Reading ETH buildings in {x0:.4f},{y0:.4f},{x1:.4f},{y1:.4f} (scans the whole file once) ...")
    con.execute(
        f"""
        CREATE TABLE eth AS
        WITH b AS (SELECT *, {geom_expr} AS geom FROM read_parquet('{eth}') {prefilter})
        SELECT building_id,
               geom,
               greatest({greatest})              AS vmax,
               {v(war_dates[-1])}                AS vlast,
               CASE {first} ELSE NULL END        AS first_period
        FROM b
        WHERE ST_XMax(geom) >= {x0} AND ST_XMin(geom) <= {x1}
          AND ST_YMax(geom) >= {y0} AND ST_YMin(geom) <= {y1}
        """
    )
    n_eth = con.execute("SELECT count(*) FROM eth").fetchone()[0]
    print(f"ETH buildings in area: {n_eth:,}")

    con.execute(
        f"""
        CREATE TABLE osm AS
        SELECT id, geom FROM ST_Read('{buildings}')
        WHERE ST_GeometryType(geom)::VARCHAR IN ('POLYGON', 'MULTIPOLYGON')
        """
    )

    to_m = lambda g: f"ST_Transform({g}, 'EPSG:4326', '{METRIC_CRS}', always_xy := true)"
    rows = con.execute(
        f"""
        WITH pairs AS (
            SELECT o.id,
                   ST_Area({to_m('o.geom')})                         AS a_osm,
                   ST_Area({to_m('ST_Intersection(o.geom, e.geom)')}) AS a_int,
                   e.vmax, e.vlast, e.first_period
            FROM osm o JOIN eth e ON ST_Intersects(o.geom, e.geom)
        )
        SELECT id,
               sum(a_int * vmax)  FILTER (WHERE vmax  IS NOT NULL) / nullif(sum(a_int) FILTER (WHERE vmax  IS NOT NULL), 0),
               sum(a_int * vlast) FILTER (WHERE vlast IS NOT NULL) / nullif(sum(a_int) FILTER (WHERE vlast IS NOT NULL), 0),
               min(first_period),
               least(sum(a_int) / nullif(max(a_osm), 0), 1.0)
        FROM pairs
        WHERE a_int > 0
        GROUP BY id
        """
    ).fetchall()

    result = {}
    for osm_id, vmax, vlast, first_period, coverage in rows:
        result[osm_id] = {
            "eth_damage": None if vmax is None else round(float(vmax), 3),
            "eth_damage_latest": None if vlast is None else round(float(vlast), 3),
            "eth_damaged": None if vmax is None else bool(vmax >= threshold),
            "eth_first_period": first_period if vmax is not None else None,
            "eth_coverage": None if coverage is None else round(float(coverage), 2),
        }
    return result, war_dates, scale


# ----------------------------------------------------------------------------------------------
# Step 2: merge into the dataset, update metadata and schema (pure Python)
# ----------------------------------------------------------------------------------------------

def damage_flag(unosat_damage: str, eth: dict) -> str:
    if eth.get("eth_damaged") is None:
        return "no_eth"
    u = unosat_damage != "none"
    e = eth["eth_damaged"]
    return {(True, True): "both", (True, False): "unosat_only",
            (False, True): "eth_only", (False, False): "neither"}[(u, e)]


def merge(fc: dict, matches: dict, dates: list[str], threshold: float, eth_source: str, scale: float) -> dict:
    empty = {k: None for k in ETH_FIELDS if k != "damage_flag"}
    stats = {"both": 0, "unosat_only": 0, "eth_only": 0, "neither": 0, "no_eth": 0}

    for feat in fc["features"]:
        if feat["geometry"]["type"] not in ("Polygon", "MultiPolygon"):
            continue
        props = feat["properties"]
        eth = matches.get(props["id"], empty)
        flag = damage_flag(props["damage"], eth)
        stats[flag] += 1

        # Rebuild the dict so the new fields sit right after the UNOSAT damage fields.
        new = {}
        for k, v in props.items():
            if k in ETH_FIELDS:
                continue  # re-run: drop old values
            new[k] = v
            if k == "damage_match_m":
                new.update(eth)
                new["damage_flag"] = flag
        feat["properties"] = new

    fc["metadata"] = update_metadata(fc.get("metadata", {}), dates, threshold, stats, eth_source, scale)
    return fc


def update_metadata(md: dict, dates: list[str], threshold: float, stats: dict, eth_source: str, scale: float) -> dict:
    md["schema_version"] = "1.1"
    md["generated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    md["description"] = md.get("description", "").replace(
        "with UNOSAT damage,", "with UNOSAT damage, ETH Zurich Sentinel-1 damage estimate,"
    )

    md.setdefault("temporal", {})["eth_periods"] = f"{dates[0]} .. {dates[-1]}" if dates else None

    fields = md.setdefault("feature_kinds", {}).setdefault("building", {}).setdefault("fields", {})
    rebuilt = {}
    for k, v in fields.items():
        if k in ETH_FIELDS:
            continue
        rebuilt[k] = v
        if k == "damage_match_m":
            for name, spec in ETH_FIELDS.items():
                t = spec["type"]
                entry = {"type": t[0] if isinstance(t, list) else t, "nullable": isinstance(t, list),
                         "description": spec["description"]}
                for extra in ("format", "enum"):
                    if extra in spec:
                        entry[extra] = spec[extra]
                rebuilt[name] = entry
    md["feature_kinds"]["building"]["fields"] = rebuilt

    sources = [s for s in md.get("sources", []) if s.get("id") != "eth"]
    sources.append({
        "id": "eth",
        "used_for": ["eth_damage"],
        "name": "ETH Zurich war damage estimates for Ukraine (Sentinel-1 time series, Random Forest)",
        "dataset": "Zenodo 15088349, buildings_preds.parquet",
        "file_used": eth_source,
        "licence": "CC-BY-4.0",
        "attribution": "Dietrich et al. (2025), Communications Earth & Environment, doi:10.1038/s43247-025-02183-7",
        "code": "https://github.com/prs-eth/ukraine-damage-mapping-tool (MIT)",
    })
    md["sources"] = sources

    md.setdefault("parameters", {})["eth_threshold"] = threshold
    md["parameters"]["eth_threshold_is_assumption"] = True
    md["parameters"]["eth_raw_value_divided_by"] = scale
    md["parameters"]["eth_raw_scale_is_assumption"] = scale != 1.0
    md["parameters"]["eth_periods_from"] = WAR_START
    md["parameters"]["eth_matching"] = (
        "Overture buildings intersecting the OSM outline, values weighted by overlap area in "
        f"{METRIC_CRS}"
    )
    md.setdefault("formulas", {})["eth_damage"] = (
        "sum(overlap_m2 * max_over_war_periods(eth_raw / scale)) / sum(overlap_m2) over matched buildings"
    )

    md.setdefault("quality", {})["eth"] = {
        "buildings_with_eth_value": sum(v for k, v in stats.items() if k != "no_eth"),
        "eth_damaged": stats["both"] + stats["eth_only"],
        "damage_flag": stats,
    }

    lim = [l for l in md.get("limitations", []) if not l.startswith("ETH:")]
    lim += [
        "ETH: values are model probabilities from Sentinel-1 radar, not confirmed damage.",
        "ETH: debris, priority and next_step still use UNOSAT damage only; ETH is shown alongside.",
        "ETH: the model was trained on UNOSAT labels, so agreement with UNOSAT is not independent validation.",
        f"ETH: raw values were divided by {scale:g} to get 0-1 (assumed from the value range, to be confirmed).",
        f"ETH: only periods from {WAR_START} are used; earlier (pre-war) high values are treated as false alarms.",
    ]
    md["limitations"] = lim
    return md


def update_schema(schema: dict) -> dict:
    schema["title"] = schema["title"].replace("(schema 1.0)", "(schema 1.1)")
    building = schema["properties"]["features"]["items"]["oneOf"][0]["properties"]["properties"]
    props = building["properties"]
    rebuilt = {}
    for k, v in props.items():
        if k in ETH_FIELDS:
            continue
        rebuilt[k] = v
        if k == "damage_match_m":
            rebuilt.update(ETH_FIELDS)
    building["properties"] = rebuilt

    req = [r for r in building["required"] if r not in ETH_FIELDS]
    i = req.index("damage_match_m") + 1
    building["required"] = req[:i] + list(ETH_FIELDS) + req[i:]
    return schema


# ----------------------------------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--buildings", type=Path, required=True, help="terrashield_buildings.geojson")
    p.add_argument("--eth", required=True, help="path (or URL) of buildings_preds.parquet")
    p.add_argument("--out", type=Path, help="output folder (default: same folder as --buildings)")
    p.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    args = p.parse_args()

    src = args.buildings
    out_dir = args.out or src.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    meta_path = src.with_name(src.stem + "_metadata.json")
    schema_path = src.with_name(src.stem + ".schema.json")

    fc = json.loads(src.read_text(encoding="utf-8"))
    bbox = fc.get("metadata", {}).get("bbox")
    if not bbox:
        sys.exit("No metadata.bbox in the buildings file.")

    matches, dates, scale = match_eth(src, args.eth, bbox, args.threshold)
    fc = merge(fc, matches, dates, args.threshold, Path(args.eth).name, scale)

    (out_dir / src.name).write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")
    (out_dir / meta_path.name).write_text(json.dumps(fc["metadata"], ensure_ascii=False, indent=2), encoding="utf-8")
    if schema_path.exists():
        schema = update_schema(json.loads(schema_path.read_text(encoding="utf-8")))
        (out_dir / schema_path.name).write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        print(f"Note: {schema_path.name} not found, schema not updated.")

    q = fc["metadata"]["quality"]["eth"]
    print(f"\nBuildings with ETH value: {q['buildings_with_eth_value']} of {q['buildings_with_eth_value'] + q['damage_flag']['no_eth']}")
    print(f"ETH likely damaged:       {q['eth_damaged']}")
    print(f"Agreement with UNOSAT:    {q['damage_flag']}")
    print(f"Periods:                  {fc['metadata']['temporal']['eth_periods']}")
    print(f"Written to:               {out_dir}")


if __name__ == "__main__":
    main()
