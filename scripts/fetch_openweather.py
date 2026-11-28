"""
Holt stuendliche Wetterdaten von OpenWeather (One Call API 3.0, Endpunkt timemachine) und
schreibt die CSV fuer terrashield_multiday_3d_v2.py.

Aufruf:
  OWM_API_KEY=... python fetch_openweather.py 2026-11-23T00:00 96 wetter.csv [lat lon]
  python fetch_openweather.py --from-json antworten/*.json wetter.csv   (bereits geladene Antworten)
  Im TerraShield-Repo (PowerShell, vom Repo-Ordner aus; API-Key nie committen):
    $env:OWM_API_KEY = "..."
    python scripts/fetch_openweather.py 2026-11-23T00:00 96 data/wetter.csv
Ein Aufruf je Stunde (96 h = 96 Aufrufe; 1.000 pro Tag sind im "One Call by Call"-Abo frei).
Startzeit in Ortszeit Kharkiv (UTC+2 im Winter).
Spalten: epoch_utc, hour, wind_speed_ms (10 m), wind_dir_deg (aus), rain_mm_h, clouds_pct
"""
import csv, json, os, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

LAT, LON = 50.0410, 36.3527            # Mitte des Testgebiets
URL = "https://api.openweathermap.org/data/3.0/onecall/timemachine?lat={lat}&lon={lon}&dt={dt}&units=metric&appid={key}"


def rows_from_payload(p):
    for r in p.get("data", []) + p.get("hourly", []):
        rain = r.get("rain", {})
        rain = rain.get("1h", 0.0) if isinstance(rain, dict) else float(rain or 0)
        snow = r.get("snow", {})
        snow = snow.get("1h", 0.0) if isinstance(snow, dict) else float(snow or 0)
        yield dict(epoch_utc=int(r["dt"]), wind_speed_ms=float(r["wind_speed"]), wind_dir_deg=float(r["wind_deg"]),
                   rain_mm_h=float(rain) + float(snow), clouds_pct=float(r.get("clouds", 75)))


def write(rows, out):
    rows = sorted({r["epoch_utc"]: r for r in rows}.values(), key=lambda r: r["epoch_utc"])
    t0 = rows[0]["epoch_utc"]
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["epoch_utc", "hour", "wind_speed_ms", "wind_dir_deg", "rain_mm_h", "clouds_pct"])
        w.writeheader()
        for r in rows:
            w.writerow(dict(r, hour=(r["epoch_utc"] - t0) / 3600))
    print(f"{len(rows)} Stunden geschrieben nach {out}")


if __name__ == "__main__":
    if sys.argv[1] == "--from-json":
        rows = [r for p in sys.argv[2:-1] for r in rows_from_payload(json.load(open(p)))]
        write(rows, sys.argv[-1]); sys.exit()
    start, hours, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    lat, lon = (float(sys.argv[4]), float(sys.argv[5])) if len(sys.argv) > 5 else (LAT, LON)
    key = os.environ["OWM_API_KEY"]
    t0 = datetime.fromisoformat(start).replace(tzinfo=timezone(timedelta(hours=2)))
    rows = []
    for h in range(hours + 1):
        dt = int((t0 + timedelta(hours=h)).timestamp())
        with urllib.request.urlopen(URL.format(lat=lat, lon=lon, dt=dt, key=key), timeout=30) as r:
            rows += list(rows_from_payload(json.load(r)))
        time.sleep(0.2)
    write(rows, out)
