"""
Fetch hourly past weather for the wind model from Open-Meteo (free, no API key needed).

Writes the same CSV format as fetch_openweather.py, so terrashield_multiday_3d_v2.py reads it unchanged:
  epoch_utc, hour, wind_speed_ms (10 m), wind_dir_deg (from), rain_mm_h, clouds_pct

Usage (from the repo root):
  python scripts/fetch_openmeteo.py 2023-11-24 1 data/wetter_2023-11-24.csv
  -> start = local midnight in Kharkiv (UTC+2 in winter), writes days*24+1 hourly rows (hour 0 .. days*24)

Source: Open-Meteo Historical Weather API (https://open-meteo.com), data licence CC BY 4.0.
Point: same as fetch_openweather.py (centre of the wind model area in Nord-Saltivka).
"""
import csv, json, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

LAT, LON = 50.0410, 36.3527
LOCAL = timezone(timedelta(hours=2))          # Kharkiv winter time (EET)
URL = "https://archive-api.open-meteo.com/v1/archive"
VARS = ["wind_speed_10m", "wind_direction_10m", "precipitation", "cloud_cover"]


def fetch(start_local: str, days: int):
    t0 = int(datetime.fromisoformat(start_local).replace(tzinfo=LOCAL).timestamp())
    t1 = t0 + days * 86400
    d0 = datetime.fromtimestamp(t0, timezone.utc).date().isoformat()
    d1 = datetime.fromtimestamp(t1, timezone.utc).date().isoformat()
    params = dict(latitude=LAT, longitude=LON, start_date=d0, end_date=d1, hourly=",".join(VARS),
                  wind_speed_unit="ms", precipitation_unit="mm", timezone="GMT", timeformat="unixtime")
    req = urllib.request.Request(f"{URL}?{urllib.parse.urlencode(params)}", headers={"User-Agent": "TerraShield-hackathon"})
    with urllib.request.urlopen(req, timeout=60) as r:
        h = json.load(r)["hourly"]

    rows = []
    for i, t in enumerate(h["time"]):
        if t0 <= t <= t1:
            vals = [h[v][i] for v in VARS]
            if any(v is None for v in vals):
                sys.exit(f"Open-Meteo has no data yet for {datetime.fromtimestamp(t, timezone.utc)} UTC. Pick an earlier date.")
            ws, wd, rain, cloud = vals
            # precipitation = sum over the preceding hour (mm) = mm/h, same convention as OpenWeather rain.1h
            rows.append(dict(epoch_utc=t, hour=(t - t0) / 3600, wind_speed_ms=ws, wind_dir_deg=wd,
                             rain_mm_h=rain, clouds_pct=cloud))
    if len(rows) != days * 24 + 1:
        sys.exit(f"Expected {days * 24 + 1} hourly rows, got {len(rows)}.")
    return rows


def write(rows, out):
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["epoch_utc", "hour", "wind_speed_ms", "wind_dir_deg", "rain_mm_h", "clouds_pct"])
        w.writeheader()
        w.writerows(rows)
    ws = [r["wind_speed_ms"] for r in rows]
    print(f"{out}: {len(rows)} hours | wind {min(ws):.1f}-{max(ws):.1f} m/s | "
          f"rain {sum(r['rain_mm_h'] for r in rows):.1f} mm | clouds avg {sum(r['clouds_pct'] for r in rows) / len(rows):.0f} %")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    start, days, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    write(fetch(start, days), out)
