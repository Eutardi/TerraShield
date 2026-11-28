#!/usr/bin/env python3
"""
Damage layer for TerraShield, built from the precomputed ETH Zurich building damage estimates.

Source (please credit in app and pitch):
  Dietrich et al. (2025), "An open-source tool for mapping war destruction at scale in Ukraine
  using Sentinel-1 time series", Communications Earth & Environment.
  Data: Zenodo record 15088349, file buildings_preds.parquet, licence CC BY 4.0.
  Code/model: https://github.com/prs-eth/ukraine-damage-mapping-tool (MIT)

The parquet holds Overture building footprints (geometry_wkb, EPSG:4326) and one column per
time period (named by the period's start date, e.g. "2023-02-24") with the area-weighted mean
damage prediction for that building.

Usage:
  # 1) look at the file (only reads the parquet footer, cheap even over HTTP)
  python scripts/damage_eth.py inspect --source data/buildings_preds.parquet

  # 2) cut out the AOI and write the layer for the app
  python scripts/damage_eth.py extract --aoi data/aoi_saltivka.geojson \
      --source data/buildings_preds.parquet --out layers/damage_eth.geojson

--source can be a local path (recommended, download once) or the Zenodo URL.
"""

import argparse
import re
import sys
from pathlib import Path

import duckdb

ZENODO_URL = "https://zenodo.org/records/15088349/files/buildings_preds.parquet?download=1"
DATE_COL = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Assumption: 0.655 is the threshold ETH used for "likely damaged"
# (their aggregated file is called n_buildings_damaged_adm3_t0_655.geojson).
# Confirm against the paper before quoting numbers in the pitch.
DEFAULT_THRESHOLD = 0.655

# Rough bounding box of Ukraine, used only as a sanity check for the AOI.
UKRAINE_BBOX = (22.0, 44.0, 41.0, 53.0)


def connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial; INSTALL httpfs; LOAD httpfs;")
    return con


def q(name: str) -> str:
    """Quote a column name for SQL (date columns contain dashes)."""
    return '"' + name.replace('"', '""') + '"'


def columns(con, source: str) -> list[str]:
    return [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{source}')").fetchall()]


def cmd_inspect(con, source: str) -> None:
    print(f"Source: {source}\n")
    for name, typ, *_ in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{source}')").fetchall():
        print(f"  {name:30s} {typ}")

    meta = con.execute(
        f"""
        SELECT count(DISTINCT row_group_id) AS row_groups, max(row_group_num_rows) AS rows_per_group
        FROM parquet_metadata('{source}')
        """
    ).fetchone()
    n_rows = con.execute(f"SELECT count(*) FROM read_parquet('{source}')").fetchone()[0]
    print(f"\nRows: {n_rows:,}   Row groups: {meta[0]}   Max rows per group: {meta[1]:,}")

    dates = [c for c in columns(con, source) if DATE_COL.match(c)]
    print(f"Time periods ({len(dates)}): {', '.join(dates)}")

    # Value range per period from the footer statistics (no data scan).
    if dates:
        print("\nValue range per period (from parquet statistics):")
        stats = con.execute(
            f"""
            SELECT path_in_schema, min(TRY_CAST(stats_min_value AS DOUBLE)), max(TRY_CAST(stats_max_value AS DOUBLE))
            FROM parquet_metadata('{source}')
            WHERE path_in_schema IN ({', '.join("'" + d + "'" for d in dates)})
            GROUP BY 1 ORDER BY 1
            """
        ).fetchall()
        for name, lo, hi in stats:
            print(f"  {name}: {lo} .. {hi}")


def cmd_extract(con, source: str, aoi: Path, out: Path, threshold: float, buffer_deg: float) -> None:
    if not aoi.exists():
        sys.exit(f"AOI file not found: {aoi}")
    out.parent.mkdir(parents=True, exist_ok=True)
    (out.parent / "aoi.geojson").unlink(missing_ok=True)

    cols = columns(con, source)
    dates = sorted(c for c in cols if DATE_COL.match(c))
    if "geometry_wkb" not in cols:
        sys.exit(f"Expected a geometry_wkb column, found: {cols}. Run 'inspect' and adapt the script.")
    if not dates:
        sys.exit("No date columns found. Run 'inspect' and adapt the script.")

    # AOI as one geometry. GeoJSON is EPSG:4326 by spec, same as the ETH data.
    # If the file only has points (e.g. UNOSAT damage points), use their convex hull plus a buffer.
    only_points = con.execute(
        f"SELECT bool_and(ST_GeometryType(geom)::VARCHAR IN ('POINT', 'MULTIPOINT')) FROM ST_Read('{aoi}')"
    ).fetchone()[0]
    if only_points:
        print(f"AOI file has only points: using convex hull + {buffer_deg} deg buffer")
        con.execute(
            f"CREATE TABLE aoi AS SELECT ST_Buffer(ST_ConvexHull(ST_Union_Agg(geom)), {buffer_deg}) AS geom "
            f"FROM ST_Read('{aoi}')"
        )
    else:
        con.execute(f"CREATE TABLE aoi AS SELECT ST_Union_Agg(geom) AS geom FROM ST_Read('{aoi}')")
    con.execute(f"COPY aoi TO '{out.parent / 'aoi.geojson'}' WITH (FORMAT GDAL, DRIVER 'GeoJSON')")
    xmin, ymin, xmax, ymax = con.execute(
        "SELECT ST_XMin(geom), ST_YMin(geom), ST_XMax(geom), ST_YMax(geom) FROM aoi"
    ).fetchone()
    print(f"AOI bbox: {xmin:.4f}, {ymin:.4f}, {xmax:.4f}, {ymax:.4f}")
    bx0, by0, bx1, by1 = UKRAINE_BBOX
    if not (bx0 <= xmin and xmax <= bx1 and by0 <= ymin and ymax <= by1):
        sys.exit("AOI is not inside Ukraine in lon/lat. Is the GeoJSON in EPSG:4326?")

    period_cols = ",\n            ".join(
        f"round({q(d)}, 3) AS d_{d.replace('-', '_')}" for d in dates
    )
    greatest = ", ".join(q(d) for d in dates)
    first_damaged = " ".join(f"WHEN {q(d)} >= {threshold} THEN '{d}'" for d in dates)
    latest = q(dates[-1])

    # Cheap bbox prefilter on the decoded geometry, then the exact AOI intersection.
    con.execute(
        f"""
        CREATE TABLE layer AS
        WITH b AS (
            SELECT *, ST_GeomFromWKB(geometry_wkb) AS geom
            FROM read_parquet('{source}')
        )
        SELECT
            b.building_id,
            round(greatest({greatest}), 3)              AS damage_max,
            round({latest}, 3)                          AS damage_latest,
            greatest({greatest}) >= {threshold}         AS damaged,
            CASE {first_damaged} ELSE NULL END          AS first_damaged_period,
            {period_cols},
            b.geom
        FROM b, aoi
        WHERE ST_XMax(b.geom) >= {xmin} AND ST_XMin(b.geom) <= {xmax}
          AND ST_YMax(b.geom) >= {ymin} AND ST_YMin(b.geom) <= {ymax}
          AND ST_Intersects(b.geom, aoi.geom)
        """
    )

    n, n_dmg, n_null, vmax = con.execute(
        """
        SELECT count(*), count(*) FILTER (WHERE damaged), count(*) FILTER (WHERE damage_max IS NULL),
               max(damage_max)
        FROM layer
        """
    ).fetchone()
    if n == 0:
        sys.exit("No buildings found in the AOI. Check the AOI file.")
    if vmax is not None and vmax > 1:
        print(f"WARNING: values go up to {vmax}, so they are not 0..1. Check the threshold.")

    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    con.execute(f"COPY layer TO '{out}' WITH (FORMAT GDAL, DRIVER 'GeoJSON')")

    print(f"\nBuildings in AOI:      {n:,}")
    print(f"Likely damaged (>= {threshold}): {n_dmg:,} ({n_dmg / n:.1%})")
    print(f"Without prediction:    {n_null:,}")
    print(f"Periods:               {dates[0]} .. {dates[-1]}")
    print(f"Written:               {out}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("inspect", help="show columns, periods and value ranges")
    pi.add_argument("--source", default=ZENODO_URL)

    pe = sub.add_parser("extract", help="cut out the AOI and write the damage layer")
    pe.add_argument("--aoi", type=Path, required=True, help="AOI GeoJSON (EPSG:4326)")
    pe.add_argument("--source", default=ZENODO_URL)
    pe.add_argument("--out", type=Path, default=Path("layers/damage_eth.geojson"))
    pe.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    pe.add_argument("--buffer-deg", type=float, default=0.005,
                    help="buffer around point AOIs in degrees (0.005 is about 350-550 m in Kharkiv)")

    args = p.parse_args()
    con = connect()
    if args.cmd == "inspect":
        cmd_inspect(con, args.source)
    else:
        cmd_extract(con, args.source, args.aoi, args.out, args.threshold, args.buffer_deg)


if __name__ == "__main__":
    main()
