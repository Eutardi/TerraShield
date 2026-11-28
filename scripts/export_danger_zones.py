"""
Danger-zone export for the wind model (part C -> part D routing).

DRAFT written by part D for part C to review. It does not change terrashield_multiday_3d_v2.py:
it imports the model, runs it once, writes the usual PNGs and a danger-zone GeoJSON that
terrashield_routing (zones.py) reads.

What is exported
  The work-hours mean concentration per day (the top row of multiday_maps.png), smoothed exactly
  like the plot (gaussian_filter, sigma = 2 cells). Each grid cell is classified with the
  thresholds given on the command line, and cells of the same level are merged into polygons.
  One feature per day and level, valid from 08:00 to 16:00 of that model day.

Levels: PART C DECIDES THE THRESHOLDS. There are no defaults on purpose. The values are in the
  model's f/cc unit, which the model itself calls a relative warning zone, not a measurement.

Usage (from the repo root):
  python scripts/export_danger_zones.py 96 demo --red R --orange O --yellow Y
  python scripts/export_danger_zones.py 96 data/wetter.csv --red R --orange O --yellow Y
Options: --buildings <geojson>, --out <path> (default layers/wind/danger_zones.geojson),
         --no-plots, --mock / --no-mock (default: mock if the weather is "demo").

Output format (what terrashield_routing/zones.py validates):
  FeatureCollection with metadata {schema_version "1.0", model_run_id, generated (UTC),
  source, is_mock, bbox, ...}; features with properties {zone_id, level red|orange|yellow,
  valid_from, valid_to (ISO-8601 UTC, to exclusive), source_building_ids}; [lon, lat] (Multi)Polygons.
"""
import argparse
import json
import os
import sys
from datetime import UTC, datetime, timedelta

import numpy as np
from rasterio.features import shapes
from rasterio.transform import Affine
from scipy.ndimage import gaussian_filter
from shapely import transform as shp_transform
from shapely.geometry import mapping, shape
from shapely.geometry.polygon import orient
from shapely.ops import unary_union

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import terrashield_multiday_3d_v2 as wm  # noqa: E402  (part C's model, unchanged)

SCHEMA_VERSION = "1.0"
LEVELS = ("yellow", "orange", "red")          # raster value 1, 2, 3
SMOOTH_SIGMA = 2                               # same smoothing as wm.plot()


def classify(field, thresholds):
    """0 = below yellow, 1 = yellow, 2 = orange, 3 = red."""
    out = np.zeros(field.shape, dtype=np.uint8)
    for i, lv in enumerate(LEVELS, start=1):
        out[field >= thresholds[lv]] = i
    return out


def local_to_lonlat(area):
    """Inverse of the projection in wm.load_area (keep these constants in sync with it)."""
    lon0, lat0 = area["lon0"], area["lat0"]
    kx, ky = 111320 * np.cos(np.radians(lat0)), 110540.0
    return lambda xy: np.c_[lon0 + xy[:, 0] / kx, lat0 + xy[:, 1] / ky]


def export(res, W, area, hours, thresholds, is_mock, weather_label, generated):
    to_ll = local_to_lonlat(area)
    X, Y = res["X"], res["Y"]
    res_m = wm.RES
    # Grid cells are centred on X/Y (see wm.run: flat()); row index grows with y.
    tf = Affine(res_m, 0, X[0, 0] - res_m / 2, 0, res_m, Y[0, 0] - res_m / 2)
    t0 = datetime.fromtimestamp(float(W["t0"]), UTC)
    src_ids = [b["id"] for b in res["buildings"] if b["source"]]

    features = []
    for d, work in enumerate(res["work"]):
        h_from, h_to = d * 24 + wm.WORK[0], min(d * 24 + wm.WORK[1], hours)
        if h_to <= h_from:
            continue                                  # work hours of this day were not simulated
        field = gaussian_filter(np.nan_to_num(work), SMOOTH_SIGMA)
        lv_grid = classify(field, thresholds)
        polys = {lv: [] for lv in LEVELS}
        for geom, val in shapes(lv_grid, mask=lv_grid > 0, transform=tf):
            polys[LEVELS[int(val) - 1]].append(shape(geom))
        for lv in reversed(LEVELS):
            if not polys[lv]:
                continue
            g = shp_transform(unary_union(polys[lv]), to_ll)
            g = orient(g) if g.geom_type == "Polygon" else type(g)([orient(p) for p in g.geoms])
            features.append({"type": "Feature", "geometry": mapping(g), "properties": {
                "zone_id": f"day{d + 1}-{lv}",
                "level": lv,
                "valid_from": (t0 + timedelta(hours=h_from)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "valid_to": (t0 + timedelta(hours=h_to)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source_building_ids": src_ids,
                "note": f"model day {d + 1}, mean {wm.WORK[0]}-{wm.WORK[1]} h"
                        + (" (no-work day)" if (d + 1) in wm.NO_WORK_DAYS else ""),
            }})

    corners = to_ll(np.array([[X.min() - res_m / 2, Y.min() - res_m / 2],
                              [X.max() + res_m / 2, Y.max() + res_m / 2]]))
    th = ", ".join(f"{lv} >= {thresholds[lv]:g}" for lv in reversed(LEVELS))
    return {"type": "FeatureCollection", "metadata": {
        "schema_version": SCHEMA_VERSION,
        "model_run_id": f"wind-v2-{generated:%Y%m%dT%H%M%SZ}-{weather_label}-{hours}h",
        "generated": generated.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": f"terrashield_multiday_3d_v2.py ({len(res['buildings'])} buildings, weather: {weather_label}); "
                  f"work-hours mean f/cc, thresholds set by part C: {th}",
        "is_mock": is_mock,
        "bbox": [round(v, 6) for v in (corners[0, 0], corners[0, 1], corners[1, 0], corners[1, 1])],
        "level_thresholds_f_cc": {lv: thresholds[lv] for lv in reversed(LEVELS)},
        "weather_start_utc": t0.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": "Relative warning zones from a model that is NOT validated; not fibre measurements. "
                "Outside bbox nothing was modelled. Zones cover work hours only.",
    }, "features": features}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("hours", type=int)
    p.add_argument("weather", help='"demo" or a weather CSV')
    p.add_argument("--red", type=float, required=True, help="f/cc threshold, decided by part C")
    p.add_argument("--orange", type=float, required=True, help="f/cc threshold, decided by part C")
    p.add_argument("--yellow", type=float, required=True, help="f/cc threshold, decided by part C")
    p.add_argument("--buildings", default=wm.DEFAULT_GEOJSON)
    p.add_argument("--out", default=os.path.join(wm.ROOT, "layers", "wind", "danger_zones.geojson"))
    p.add_argument("--no-plots", action="store_true")
    p.add_argument("--mock", dest="is_mock", action="store_true", default=None)
    p.add_argument("--no-mock", dest="is_mock", action="store_false")
    a = p.parse_args(argv)
    thresholds = {"red": a.red, "orange": a.orange, "yellow": a.yellow}
    if not 0 < a.yellow < a.orange < a.red:
        p.error("thresholds must satisfy 0 < yellow < orange < red")
    is_mock = (a.weather == "demo") if a.is_mock is None else a.is_mock

    W = wm.demo_weather(int(np.ceil(a.hours / 24)) + 1) if a.weather == "demo" else wm.load_weather_csv(a.weather)
    area = wm.load_area(a.buildings)
    generated = datetime.now(UTC).replace(microsecond=0)
    print(f"Simulating {a.hours} h ({len(area['buildings'])} buildings, weather: {a.weather}) ...")
    res = wm.run(a.hours, W, area)
    if not a.no_plots:
        wm.summarize(res, a.hours)
        wm.plot(res, W, a.hours)
    label = "demo" if a.weather == "demo" else os.path.splitext(os.path.basename(a.weather))[0]
    fc = export(res, W, area, a.hours, thresholds, is_mock, label, generated)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(fc, f, ensure_ascii=False)
    n = {lv: sum(1 for x in fc["features"] if x["properties"]["level"] == lv) for lv in reversed(LEVELS)}
    print(f"Saved {a.out}: {len(fc['features'])} features {n}, is_mock={is_mock}")
    return fc


if __name__ == "__main__":
    main()
