"""
TerraShield v2: Mehrtagesmodell (3D-Partikel x, y, z) fuer die windgetriebene Ausbreitung von
Asbestfasern aus beschaedigten Gebaeuden. Korrigierte Fassung von terrashield_multiday_3d.py,
gerechnet auf echten Gebaeuden aus terrashield_buildings.geojson (OSM / UNOSAT / GHSL).

Korrekturen gegenueber der Vorversion (Nummern wie im Physik-Check):
 1  Kein Durchtunneln von Gebaeuden: jeder Partikelweg wird in Abstaenden <= RES/2 auf
    Waende geprueft (vorher nur der Endpunkt; Schritte bis 18 m bei ~10 m breiten Bauten).
 3  Trockene Ablagerung V_DEP = 1e-3 m/s statt 5e-3 (lungengaengige Fasern, d_ae ~1-3 um).
 4  Auswaschen regenabhaengig: Lambda = SCAV_A * R^SCAV_B (R in mm/h), statt fest 1/1800 s.
 5  Atmosphaerische Stabilitaet: Pasquill-Klasse aus Wind, Bewoelkung und Sonnenstand
    (Turner), Obukhov-Laenge (Golder), u*, Mischungshoehe; hoehenabhaengiges K_Z(z) mit
    Drift-Korrektur (Visser 1997), damit die Partikel physikalisch richtig mischen.
 6  Windprofil: ueber den Daechern logarithmisch mit Stabilitaetskorrektur, unter Dachhoehe
    exponentiell abnehmend (Macdonald) mit Strassenkanalisierung wie bisher.
 7  Quellen aus den Gebaeudedaten: Hoehe = floors * floor_height_m, Flaeche, Schadensklasse,
    Asbest-Einstufung; Freisetzung ueber die ganze Gebaeudehoehe bzw. vom Dach; Arbeits-
    emission unabhaengig vom Wind; mechanische Wiederaufwirbelung um aktive Baustellen.
Unveraendert: Grenzwertlinien, Wind-Wiederaufwirbelung, Bestandsbilanz, Arbeitszeiten.

Aufruf:  python terrashield_multiday_3d_v2.py [Stunden] [wetter.csv|demo] [gebaeude.geojson]
  Im TerraShield-Repo (vom Repo-Ordner aus):
    python scripts/terrashield_multiday_3d_v2.py 96 demo
    python scripts/terrashield_multiday_3d_v2.py 96 data/wetter.csv
    python scripts/terrashield_multiday_3d_v2.py 72 data/wetter.csv - all   (ganzes Gebiet, alle Gebaeude)
  Standard-Gebaeudedatei: layers/terrashield_buildings.geojson ("-" = Standard)
  Gebiet: Standard = die 20 Gebaeude in AREA_IDS; "all" = alle Gebaeude der Datei (laenger)
  Ausgabe: layers/wind/ (oder $TS_OUT): multiday_maps.png, multiday_timeseries.png,
           wind_zones.geojson (Tageswerte + Ampel je Gebaeude), wind_frames.json (Animation)

ANNAHMEN (keine Messwerte, NICHT validiert; Ergebnis = relative Warnzone). Asbest zerfaellt
nicht; der Rueckgang des Bestands steht fuer Bindung/Abtrag/Raeumung.
"""
import os, sys, time, json
import numpy as np
from scipy.ndimage import gaussian_filter, maximum_filter, binary_dilation, distance_transform_edt
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import LogNorm
import shapely
from shapely.geometry import shape

# ---------------------------------------------------------------- Parameter
# TerraShield-Repo: Pfade relativ zum Repo-Ordner (vorher OUT = "/mnt/user-data/outputs").
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.environ.get("TS_OUT", os.path.join(ROOT, "layers", "wind"))
DEFAULT_GEOJSON = os.path.join(ROOT, "layers", "terrashield_buildings.geojson")
RES, DT, SNAP = 2.0, 2.0, 5
BLOCK = 600.0                       # Wetter-/Bestandsaktualisierung alle 10 min (s)
WP = 1e6                            # Fasern pro Partikel
MARGIN = 150.0                      # Rand um das Gebaeudegebiet (m)
F_ALONG, F_CROSS, F_COURT = 0.7, -0.2, 0.2   # Strassenwind-Faktoren relativ zum Kronenwind
K_STREET, K_OPEN = 3.0, 3.0         # horizontale Diffusion (m2/s)
Z_SAMPLE, Z_DEP = 4.0, 2.0          # Atemschicht; Bodenschicht fuer Ablagerung (m)
V_DEP = 1e-3                        # (3) Ablagerungsgeschwindigkeit (m/s)
SCAV_A, SCAV_B = 2.6e-5, 0.7        # (4) Auswaschkoeffizient Lambda = A * R^B (1/s, R in mm/h)
H_ENV_R = 20.0                      # Radius fuer "umgebende Gebaeudehoehe" (m)
K_RAIN_EMIS, RAIN_MIN = 0.2, 0.1
U_CRIT, K_RES = 4.0, 2e-5           # Wind-Wiederaufwirbelung (wie Vorversion)
T_WET, T_DRY = 1800.0, 12 * 3600.0
T_WASHOFF = 24 * 3600.0
T_HALF_ATT = 3 * 86400.0
WORK = (8, 16)
NO_WORK_DAYS = (4,)
R_REC = 12.0
F_PER_CC = 1e6

# (5) und (6) Grenzschicht
KAPPA = 0.4
Z0_RUR = 0.1                        # Rauigkeit, auf die sich der 10-m-Wind bezieht (m)
Z0_URB = 0.5                        # Rauigkeit des Viertels (offene Plattenbausiedlung) (m)
Z_BLEND = 60.0                      # Hoehe, in der Land- und Stadtprofil gleichen Wind haben (m)
A_CAN = 1.0                         # Abnahme des Windes unter Dachhoehe: U = U_H exp(A (z/H - 1))
C_CAN = 0.1                         # durch Gebaeude erzeugte Turbulenz: K_can = C_CAN u* H
K_MIN, K_MAX = 0.01, 150.0          # Grenzen fuer K_Z (m2/s)
Z_MAX = 3000.0                      # Modelloberkante (m); die Mischungshoehe wirkt ueber K_Z(z)
F_COR = 2 * 7.292e-5 * np.sin(np.radians(50.04))
U10_MIN = 0.5

# (7) Quellen
Q_WORK_SITE = 1.5e7                 # Fasern/s je aktive Baustelle (= 0,1 f/cc * 3 m/s * 50 m2, fest)
# Passive Freisetzung, Fasern (> 5 um) je m2 beschaedigter Flaeche und h. Standard = Maximum der gemessenen
# Spanne 1e6 - 1e8 f/(m2 h) fuer verwitterte/korrodierte Asbestzement-Daecher (Spurny 1989, Environ. Res. 48:100-116,
# doi:10.1016/S0013-9351(89)80089-1). Vorsichtig gewaehlt; zerbrochenes Material kann mehr freisetzen. (vorher 1e7)
RATE_PASS = 1e8
ASB_FACTOR = {"high": 1.0, "medium": 0.5, "low": 0.0}
WORK_ZMAX = 15.0                    # Arbeitsemission von 0 bis min(Hoehe, 15 m)
K_MECH, R_MECH = 5e-5, 30.0         # mechanische Wiederaufwirbelung um aktive Baustellen (1/s, m)

# Gebiet: 20 benachbarte Gebaeude (Natalii Uzhvii / Lesia Serdiuka / Metrobudivnykiv)
AREA_IDS = ["w89677360", "w89677501", "w89678246", "w89678262", "w89678273", "w89736891",
            "w89736922", "w89736964", "w89737018", "w89737058", "w89737095", "w89737124",
            "w89760847", "w252358654", "w252358668", "w252358691", "w856333304", "w856333305",
            "w958819720", "w1021765785"]
SITE_LABEL = {"school": "Schule", "kindergarten": "Kita", "hospital": "Klinik"}

# TerraShield-Repo: nur Ausgabe fuer die Webkarte (Animation, Ampel je Gebaeude); Physik unveraendert
FRAME_PARTICLES = 1000              # Partikel-Stichprobe je Stunde fuer die Animation

# TerraShield-Repo: optionales Demo-Szenario (hypothetisch): nur EIN Gebaeude ist Quelle, Freisetzung x Faktor.
# Ohne TS_SCENARIO bleibt alles wie im Originalmodell.
SCEN_ID = os.environ.get("TS_SCENARIO") or None
SCEN_FACTOR = float(os.environ.get("TS_SCENARIO_FACTOR", "10"))


# ---------------------------------------------------------------- Gebaeude aus GeoJSON
def load_area(path, ids=AREA_IDS):
    d = json.load(open(path, encoding="utf-8"))   # TerraShield-Repo: utf-8 (kyrillische Namen, Windows)
    meta = d.get("metadata", {})
    par = meta.get("parameters", {})
    floor_h = par.get("floor_height_m", 3.0)
    share = par.get("damage_share", {"destroyed": 1.0, "severe": 0.6, "moderate": 0.25, "minor": 0.05, "none": 0.0})
    feats = {f["properties"]["id"]: f for f in d["features"] if "id" in f["properties"]}
    if ids == "all":                                    # TerraShield-Repo: ganzes Gebiet (alle Gebaeude der Datei)
        ids = list(feats)
    sel = [feats[i] for i in ids]
    lon0 = np.mean([f["properties"]["lon"] for f in sel]); lat0 = np.mean([f["properties"]["lat"] for f in sel])
    kx, ky = 111320 * np.cos(np.radians(lat0)), 110540.0

    def to_xy(lon, lat):
        return (np.asarray(lon) - lon0) * kx, (np.asarray(lat) - lat0) * ky

    buildings = []
    for f in sel:
        p = f["properties"]
        rings = [np.c_[to_xy(*np.array(r).T)] for r in f["geometry"]["coordinates"]]
        poly = shape({"type": "Polygon", "coordinates": [r.tolist() for r in rings]})
        dmg = p["damage"]
        b = dict(id=p["id"], name=p["name"] or p["type"], poly=poly, height=p["floors"] * floor_h,
                 floors=p["floors"], damage=dmg, asbestos=p["asbestos"], footprint=p["footprint_m2"],
                 debris_t=p["debris_t"], rank=p["priority_rank"])
        b["A_damaged"] = share.get(dmg, 0.0) * p["footprint_m2"]          # beschaedigte Flaeche (m2)
        fa = ASB_FACTOR.get(p["asbestos"], 1.0)
        b["source"] = p["debris_t"] > 0 and fa > 0
        b["Q_pass"] = b["A_damaged"] * RATE_PASS / 3600.0 * fa if b["source"] else 0.0
        b["Q_work"] = Q_WORK_SITE * fa if b["source"] else 0.0
        if SCEN_ID:                                         # TerraShield-Repo: Demo-Szenario
            if p["id"] == SCEN_ID:
                b["Q_pass"] *= SCEN_FACTOR; b["Q_work"] *= SCEN_FACTOR
            else:
                b["source"] = False; b["Q_pass"] = b["Q_work"] = 0.0
        buildings.append(b)
    if SCEN_ID and SCEN_ID not in ids:
        sys.exit(f"TS_SCENARIO={SCEN_ID} ist nicht im gewaehlten Gebiet.")
    sites = []
    for f in d["features"]:
        if "site" in f["properties"]:
            x, y = to_xy(*f["geometry"]["coordinates"])
            sites.append(dict(kind=f["properties"]["site"], name=f["properties"]["name"], x=float(x), y=float(y)))
    return dict(buildings=buildings, sites=sites, lon0=lon0, lat0=lat0, ids=list(ids))


def short_name(s):
    import re
    m = re.search(r"№\s*(\d+)", s["name"])
    return f"{SITE_LABEL[s['kind']]} {('Nr. ' + m.group(1)) if m else s['name'][:18]}"


# ---------------------------------------------------------------- Stroemungsklassen (wie Vorversion)
def classify(mask, wall_dist=40.0):
    k = int(wall_dist / RES)

    def hit(axis, sign):
        h = np.zeros_like(mask, dtype=bool)
        for s in range(1, k + 1):
            sh = np.roll(mask, sign * s, axis=axis)
            if axis == 0:
                if sign > 0: sh[:s, :] = False
                else: sh[-s:, :] = False
            else:
                if sign > 0: sh[:, :s] = False
                else: sh[:, -s:] = False
            h |= sh
        return h

    by = hit(0, 1) & hit(0, -1); bx = hit(1, 1) & hit(1, -1)
    ew = by & ~bx & ~mask
    ns = bx & ~by & ~mask
    enc = bx & by & ~mask
    near = int(20 / RES) * 2 + 1
    inter = maximum_filter(ew, size=near) & maximum_filter(ns, size=near) & ~ew & ~ns & ~enc & ~mask
    return ew, ns, inter, enc


def canopy_factors(shape_, ew, ns, inter, enc, wdir):
    """Richtungsfaktoren des Windes unter Dachhoehe (dimensionslos, Betrag 1 im Freien)."""
    th = np.radians(wdir); d = np.array([-np.sin(th), -np.cos(th)])
    ux = np.full(shape_, d[0]); uy = np.full(shape_, d[1])
    ew_u = (F_ALONG * d[0], F_CROSS * d[1]); ns_u = (F_CROSS * d[0], F_ALONG * d[1])
    for m, (a, b) in [(ew, ew_u), (ns, ns_u)]:
        ux[m], uy[m] = a, b
    ux[inter] = (ew_u[0] + ns_u[0]) / 2; uy[inter] = (ew_u[1] + ns_u[1]) / 2
    ux[enc] = F_COURT * d[0]; uy[enc] = F_COURT * d[1]
    K = np.where(ew | ns | inter | enc, K_STREET, K_OPEN)
    return ux, uy, K, d


# ---------------------------------------------------------------- (5) Grenzschicht
def solar_elevation(epoch_utc, lat, lon):
    t = np.datetime64(int(epoch_utc), "s")
    doy = (t - t.astype("datetime64[Y]")).astype("timedelta64[D]").astype(int) + 1
    hour = (t - t.astype("datetime64[D]")).astype(int) / 3600.0
    decl = np.radians(23.44) * np.sin(2 * np.pi * (284 + doy) / 365)
    B = 2 * np.pi * (doy - 81) / 364
    eot = 9.87 * np.sin(2 * B) - 7.53 * np.cos(B) - 1.5 * np.sin(B)
    ha = np.radians(15 * (hour + lon / 15 + eot / 60 - 12))
    phi = np.radians(lat)
    return np.degrees(np.arcsin(np.sin(phi) * np.sin(decl) + np.cos(phi) * np.cos(decl) * np.cos(ha)))


def pasquill(u, clouds, elev):
    """Pasquill-Klasse 1=A ... 6=F nach Turner (Wind 10 m, Bewoelkung %, Sonnenhoehe Grad)."""
    iu = 0 if u < 2 else 1 if u < 3 else 2 if u < 5 else 3 if u < 6 else 4
    if clouds >= 90:
        return 4.0
    if elev > 0:
        ins = 3 if elev > 60 else 2 if elev > 35 else 1 if elev > 15 else 0
        if clouds > 50: ins = max(ins - 1, 0)
        if ins == 0: return 4.0
        return {3: [1, 1.5, 2, 3, 3], 2: [1.5, 2, 2.5, 3.5, 4], 1: [2, 3, 3, 4, 4]}[ins][iu]
    return ([5, 5, 4, 4, 4] if clouds >= 50 else [6, 6, 5, 4, 4])[iu]


def psi_m(zeta):
    zeta = np.asarray(zeta, dtype=float)
    out = np.empty_like(zeta)
    st = zeta >= 0
    zs = zeta[st]                                          # Beljaars & Holtslag (1991)
    out[st] = -(zs + 2 / 3 * (zs - 5 / 0.35) * np.exp(-0.35 * zs) + 2 / 3 * 5 / 0.35)
    x = (1 - 16 * zeta[~st]) ** 0.25                        # Paulson (1970)
    out[~st] = 2 * np.log((1 + x) / 2) + np.log((1 + x * x) / 2) - 2 * np.arctan(x) + np.pi / 2
    return out


def phi_h(zeta):
    zeta = np.asarray(zeta, dtype=float)
    return np.where(zeta >= 0, 1 + 5 * np.minimum(zeta, 5.0), (1 - 16 * np.minimum(zeta, 0)) ** -0.5)


def met_state(u10, clouds, elev):
    u10 = max(u10, U10_MIN)
    pg = pasquill(u10, clouds, elev)
    a = np.interp(pg, [1, 2, 3, 4, 5, 6], [-0.096, -0.037, -0.002, 0, 0.004, 0.035])
    b = np.interp(pg, [1, 2, 3, 4, 5, 6], [0.029, 0.029, 0.018, 0, -0.018, -0.036])
    inv_l = a + b * np.log10(Z0_URB)                       # Golder (1972)
    us_r = KAPPA * u10 / (np.log(10 / Z0_RUR) - psi_m(10 * inv_l))
    u_bl = us_r / KAPPA * (np.log(Z_BLEND / Z0_RUR) - psi_m(Z_BLEND * inv_l))
    us = float(KAPPA * u_bl / (np.log(Z_BLEND / Z0_URB) - psi_m(Z_BLEND * inv_l)))
    if inv_l > 1e-4:
        h = np.clip(0.4 * np.sqrt(us / (inv_l * F_COR)), 50, 500)
    elif inv_l < -1e-4:
        h = np.clip(0.3 * us / F_COR, 400, 1500)
    else:
        h = np.clip(0.3 * us / F_COR, 200, 1500)
    return dict(pg=pg, inv_l=float(inv_l), ustar=us, h=float(h))


def u_above(z, met):
    """(6) Windbetrag ueber den Daechern (log-Profil mit Stabilitaetskorrektur)."""
    z = np.asarray(z, dtype=float)
    u = met["ustar"] / KAPPA * (np.log((z + Z0_URB) / Z0_URB) - psi_m(z * met["inv_l"]))
    return np.maximum(u, 0.05)


def wind_speed(z, hc, met):
    """(6) Windbetrag in Hoehe z bei lokaler Dachhoehe hc (Kronenprofil unterhalb)."""
    u = u_above(z, met)
    below = (hc > 0) & (z < hc)
    if below.any():
        u[below] = u_above(hc[below], met) * np.exp(A_CAN * (z[below] / hc[below] - 1))
    return u


def k_z(z, hc, met):
    """(5) Vertikale Diffusion K_Z(z): Grenzschichtprofil + gebaeudeerzeugte Turbulenz."""
    z = np.maximum(z, 0.0)
    us, h = met["ustar"], met["h"]
    kp = KAPPA * us * (z + Z0_URB) / phi_h(z * met["inv_l"]) * np.clip(1 - z / h, 0, None) ** 2
    hcs = np.maximum(hc, 1e-6)
    kc = np.where(hc > 0, C_CAN * us * hc / (1 + (z / hcs) ** 4), 0.0)
    return np.clip(kp + kc + K_MIN, K_MIN, K_MAX)


def vertical_step(z, hc, met, dt, rng, ztop=Z_MAX):
    """Visser-Schema (well-mixed): dz = K' dt + sqrt(2 K(z + K' dt/2) dt) xi; Reflexion unten/oben."""
    dlt = 0.25
    dk = (k_z(z + dlt, hc, met) - k_z(np.maximum(z - dlt, 0), hc, met)) / (z + dlt - np.maximum(z - dlt, 0))
    km = k_z(z + 0.5 * dk * dt, hc, met)
    zn = z + dk * dt + np.sqrt(2 * km * dt) * rng.standard_normal(len(z))
    zn = np.abs(zn)
    zn = np.where(zn > ztop, 2 * ztop - zn, zn)
    return np.clip(zn, 0.0, ztop)


def scav_rate(rain_mm_h):
    """(4) Auswaschkoeffizient (1/s)."""
    return SCAV_A * rain_mm_h ** SCAV_B if rain_mm_h > RAIN_MIN else 0.0


# ---------------------------------------------------------------- Wetter
def _to_10min(hour, ws, wd, rain, clouds, t0):
    t = np.arange(0, hour[-1] + 1e-9, 1 / 6)
    wdi = np.degrees(np.interp(t, hour, np.unwrap(np.radians(wd)))) % 360
    wsi = np.interp(t, hour, ws)
    ri = rain[np.clip(np.searchsorted(hour, t, side="right") - 1, 0, len(hour) - 1)]
    ci = np.interp(t, hour, clouds)
    return dict(t=t, ws=wsi, wd=wdi, rain=ri, clouds=ci, t0=t0)


def demo_weather(days, t0=1795384800):                     # 2026-11-23 00:00 Ortszeit (UTC+2)
    hour = np.arange(0, days * 24 + 1, 1.0)
    key_h = [0, 24, 30, 44, 50, 72, 78, 86, 96, 120]
    key_d = np.degrees(np.unwrap(np.radians([250, 250, 20, 20, 120, 150, 270, 270, 270, 270])))
    key_u = [3.0, 3.0, 4.5, 4.0, 2.0, 2.5, 4.0, 9.0, 5.0, 5.0]
    wd = np.interp(hour, key_h, key_d) % 360; ws = np.interp(hour, key_h, key_u)
    rain = np.where((hour >= 30) & (hour < 36), 1.5, 0.0)
    clouds = np.where((hour >= 26) & (hour < 40), 100.0, np.where(hour % 24 < 12, 30.0, 70.0))
    return _to_10min(hour, ws, wd, rain, clouds, t0)


def load_weather_csv(path):
    """CSV mit hour (oder epoch_utc), wind_speed_ms, wind_dir_deg, rain_mm_h[, clouds_pct]."""
    d = np.genfromtxt(path, delimiter=",", names=True)
    names = d.dtype.names
    if "epoch_utc" in names:
        t0 = float(d["epoch_utc"][0]); hour = (d["epoch_utc"] - t0) / 3600.0
    else:
        t0 = 1795384800.0; hour = d["hour"]
    clouds = d["clouds_pct"] if "clouds_pct" in names else np.full(len(d), 75.0)
    return _to_10min(hour, d["wind_speed_ms"], d["wind_dir_deg"], np.nan_to_num(d["rain_mm_h"]), clouds, t0)


# ---------------------------------------------------------------- Simulation
def run(hours, weather, area, seed=1, log=True):
    W = weather
    bl = area["buildings"]
    allxy = np.vstack([np.array(b["poly"].exterior.coords) for b in bl])
    x0g, y0g = allxy.min(0) - MARGIN; x1g, y1g = allxy.max(0) + MARGIN
    xs = np.arange(np.floor(x0g / RES) * RES, x1g, RES); ys = np.arange(np.floor(y0g / RES) * RES, y1g, RES)
    nx, ny = len(xs), len(ys); X, Y = np.meshgrid(xs, ys)
    mask = np.zeros_like(X, dtype=bool); h_map = np.zeros_like(X)
    bmask = []
    for b in bl:
        m = shapely.contains_xy(b["poly"], X, Y)
        if not m.any():                                    # sehr kleines Gebaeude: mindestens eine Zelle
            c = b["poly"].representative_point()
            m[np.argmin(abs(ys - c.y)), np.argmin(abs(xs - c.x))] = True
        bmask.append(m); mask |= m; h_map[m] = np.maximum(h_map[m], b["height"])
    ew, ns, inter, enc = classify(mask)
    r_env = int(H_ENV_R / RES)
    h_env = maximum_filter(h_map, size=2 * r_env + 1)
    maskf, hmf, henvf = mask.ravel(), h_map.ravel(), h_env.ravel()
    HMAX = h_map.max()
    distf = (distance_transform_edt(~mask) * RES).ravel()  # Abstand zum naechsten Gebaeude (m)
    cxf, cyf = X.ravel(), Y.ravel()
    rng = np.random.default_rng(seed)
    rng_frames = np.random.default_rng(seed + 1000)    # TerraShield-Repo: eigener Generator, aendert rng nicht
    frames_c, frames_p = [], []                        # TerraShield-Repo: Stundenbilder fuer die Animation
    xmin, xmax, ymin, ymax = xs[0] - RES / 2, xs[-1] + RES / 2, ys[0] - RES / 2, ys[-1] + RES / 2

    def flat(px, py):
        ix = np.clip(((px - xs[0]) / RES + .5).astype(int), 0, nx - 1)
        iy = np.clip(((py - ys[0]) / RES + .5).astype(int), 0, ny - 1)
        return iy * nx + ix

    # Quellen (7)
    src = []
    mech_zone = np.zeros_like(mask)
    for b, m in zip(bl, bmask):
        if not b["source"]:
            continue
        ring = binary_dilation(m, iterations=2) & ~mask
        src.append(dict(b=b, roof=np.flatnonzero(m.ravel()), ring=np.flatnonzero(ring.ravel())))
        mech_zone |= binary_dilation(m, iterations=int(R_MECH / RES)) & ~mask
    mechf = mech_zone.ravel()

    # Empfaenger: Einrichtungen im Gebiet; liegt der Punkt im Gebaeude -> naechste Freiflaeche
    receptors = {}
    free_idx = np.flatnonzero(~maskf)
    for s in area["sites"]:
        if not (xs[0] + 20 < s["x"] < xs[-1] - 20 and ys[0] + 20 < s["y"] < ys[-1] - 20):
            continue
        name = short_name(s)
        i = flat(np.array([s["x"]]), np.array([s["y"]]))[0]
        x, y = s["x"], s["y"]
        if maskf[i]:
            j = free_idx[np.argmin((cxf[free_idx] - x) ** 2 + (cyf[free_idx] - y) ** 2)]
            x, y = float(cxf[j]), float(cyf[j])
        while name in receptors: name += "'"
        receptors[name] = (x, y)

    pos = np.empty((0, 3)); acc = np.zeros(nx * ny); dep = np.zeros(nx * ny)
    pend_pos = np.empty((0, 3)); pend_t = np.empty(0, dtype=int)
    M = 0.0; bud = dict(dep_in=0.0, res=0.0, wash=0.0, att=0.0)
    nsnap = 0; rec_sum = dict.fromkeys(receptors, 0.0)
    hourly = {k: [] for k in receptors}; ndays = int(np.ceil(hours / 24))
    work_sum = [np.zeros(nx * ny) for _ in range(ndays)]; work_n = [0] * ndays
    day_dep, day_bud = [], []
    q_hour, inv_hour, m_hour, res_hour, pg_hour, h_hour, us_hour = [], [], [], [], [], [], []
    res_acc = 0.0
    scale = WP / (RES ** 2 * Z_SAMPLE) / 1e6
    nsteps = int(round(hours * 3600 / DT)); steps_h = int(3600 / DT); steps_b = int(BLOCK / DT)
    k_att = np.log(2) / T_HALF_ATT; t0 = time.time()
    q_now = 0.0

    def blocked(xa, ya, za, xb, yb, zb):
        """(1) True, wenn der Weg a->b irgendwo eine Wand unterhalb ihrer Dachhoehe schneidet."""
        L = np.hypot(xb - xa, yb - ya)
        hit = np.zeros(len(xa), dtype=bool)
        cand = np.flatnonzero(distf[flat(xa, ya)] <= L + RES)    # nur Partikel in Reichweite eines Gebaeudes
        if not len(cand):
            return hit
        xa, ya, za, xb, yb, zb = xa[cand], ya[cand], za[cand], xb[cand], yb[cand], zb[cand]
        n = int(np.ceil(L[cand].max() / (0.5 * RES)))
        h = np.zeros(len(cand), dtype=bool)
        for k in range(1, n + 1):
            s = k / n
            i = flat(xa + s * (xb - xa), ya + s * (yb - ya))
            h |= maskf[i] & ((za + s * (zb - za)) < hmf[i])
        hit[cand] = h
        return hit

    for step in range(nsteps):
        t = step * DT
        hod = (t / 3600) % 24; day_no = int(t // 86400) + 1
        working = (day_no not in NO_WORK_DAYS) and (WORK[0] <= hod < WORK[1])
        if step % steps_b == 0:
            k = min(int(t / BLOCK), len(W["ws"]) - 1)
            u10, wdir, R, cl = W["ws"][k], W["wd"][k], W["rain"][k], W["clouds"][k]
            elev = solar_elevation(W["t0"] + t, area["lat0"], area["lon0"])
            met = met_state(u10, cl, elev)
            fxg, fyg, Kg, dvec = canopy_factors(mask.shape, ew, ns, inter, enc, wdir)
            fxf, fyf, Kf = fxg.ravel(), fyg.ravel(), Kg.ravel()
            raining = R > RAIN_MIN; lam = scav_rate(R)
            M = M + (1 - M) * (1 - np.exp(-BLOCK / T_WET)) if raining else M * np.exp(-BLOCK / T_DRY)
            speed = np.hypot(fxf, fyf) * u10                   # Wind-Wiederaufwirbelung wie Vorversion
            fac = np.clip((speed - U_CRIT) / U_CRIT, 0, None) ** 2
            k_res = K_RES * (1 - M) * fac + (K_MECH * (1 - M) * mechf if working else 0.0)
            k_wash = (1 / T_WASHOFF) if raining else 0.0
            k_tot = k_res + k_wash + k_att
            lost = dep * (1 - np.exp(-k_tot * BLOCK)); res_part = lost * k_res / k_tot
            bud["res"] += res_part.sum() * RES ** 2
            bud["wash"] += (lost * k_wash / k_tot).sum() * RES ** 2
            bud["att"] += (lost * k_att / k_tot).sum() * RES ** 2
            res_acc += res_part.sum() * RES ** 2; dep -= lost
            cnt = rng.poisson(res_part * RES ** 2 / WP); nz = np.nonzero(cnt)[0]
            if len(nz):
                idx = np.repeat(nz, cnt[nz])
                newp = np.c_[cxf[idx] + rng.uniform(-RES / 2, RES / 2, len(idx)) * 0.99,
                             cyf[idx] + rng.uniform(-RES / 2, RES / 2, len(idx)) * 0.99,
                             hmf[idx] + rng.uniform(0.0, 1.0, len(idx))]
                pend_pos = np.vstack([pend_pos, newp])
                pend_t = np.concatenate([pend_t, step + rng.integers(0, steps_b, len(idx))])
        if len(pend_t):
            rel = pend_t <= step
            if rel.any():
                pos = np.vstack([pos, pend_pos[rel]]); pend_pos = pend_pos[~rel]; pend_t = pend_t[~rel]
        # Emission (7)
        fr = K_RAIN_EMIS if raining else 1.0
        new = []; q_now = 0.0
        for s in src:
            b = s["b"]; q_p = b["Q_pass"] * fr; q_w = b["Q_work"] * fr if working else 0.0
            q_now += q_p + q_w
            n_p = rng.poisson(q_p * DT / WP); n_w = rng.poisson(q_w * DT / WP)
            if n_p:
                n_roof = rng.binomial(n_p, 0.5)
                c = rng.choice(s["roof"], n_roof)
                new.append(np.c_[cxf[c], cyf[c], b["height"] + rng.uniform(0, 1, n_roof)])
                c = rng.choice(s["ring"], n_p - n_roof)
                new.append(np.c_[cxf[c], cyf[c], rng.uniform(0, b["height"], n_p - n_roof)])
            if n_w:
                c = rng.choice(s["ring"], n_w)
                new.append(np.c_[cxf[c], cyf[c], rng.uniform(0, min(b["height"], WORK_ZMAX), n_w)])
        if new:
            nw = np.vstack(new)
            nw[:, :2] += rng.uniform(-RES / 2, RES / 2, (len(nw), 2)) * 0.99
            pos = np.vstack([pos, nw])
        if len(pos):
            x0, y0, zo = pos[:, 0], pos[:, 1], pos[:, 2]
            f = flat(x0, y0)
            hc = henvf[f]
            above = zo >= hc
            us_ = wind_speed(zo, hc, met)
            ux = np.where(above, dvec[0], fxf[f]) * us_; uy = np.where(above, dvec[1], fyf[f]) * us_
            sg = np.sqrt(2 * np.where(above, K_OPEN, Kf[f]) * DT)
            nxp = x0 + ux * DT + sg * rng.standard_normal(len(pos))
            nyp = y0 + uy * DT + sg * rng.standard_normal(len(pos))
            nzp = zo
            nsub = 4 if met["inv_l"] < -1e-4 else 1            # labil: K waechst am Boden steil an
            for _ in range(nsub):
                nzp = vertical_step(nzp, hc, met, DT / nsub, rng)
            # (1) Wandpruefung entlang des Weges, nur fuer Partikel unter der hoechsten Dachhoehe
            ox, oy = nxp.copy(), nyp.copy()
            low = np.flatnonzero(np.minimum(zo, nzp) < HMAX)
            if len(low):
                a, b_, c_, d_, e_, g_ = x0[low], y0[low], zo[low], nxp[low], nyp[low], nzp[low]
                hit = blocked(a, b_, c_, d_, e_, g_)
                if hit.any():
                    hi = np.flatnonzero(hit)
                    ax_free = ~blocked(a[hi], b_[hi], c_[hi], d_[hi], b_[hi], g_[hi])
                    by_free = ~blocked(a[hi], b_[hi], c_[hi], a[hi], e_[hi], g_[hi])
                    gi = low[hi]
                    ox[gi] = np.where(ax_free, d_[hi], a[hi])
                    oy[gi] = np.where(~ax_free & by_free, e_[hi], b_[hi])
            i = flat(ox, oy); inside = maskf[i] & (nzp < hmf[i])
            nzp = np.where(inside, 2 * hmf[i] - nzp, nzp)
            pos = np.c_[ox, oy, nzp]
            r = rng.random(len(pos))
            p_dry = np.where(pos[:, 2] < Z_DEP, V_DEP * DT / Z_DEP, 0.0)
            p_wet = 1 - np.exp(-lam * DT) if raining else 0.0
            dpos = r < p_dry + p_wet
            if dpos.any():
                dep += np.bincount(flat(pos[dpos, 0], pos[dpos, 1]), minlength=nx * ny) * WP / RES ** 2
                bud["dep_in"] += dpos.sum() * WP
            ok = ~dpos & (pos[:, 0] > xmin) & (pos[:, 0] < xmax) & (pos[:, 1] > ymin) & (pos[:, 1] < ymax)
            pos = pos[ok]
        if step % SNAP == 0:
            nsnap += 1
            if len(pos):
                ng = pos[:, 2] < Z_SAMPLE
                if ng.any():
                    acc += np.bincount(flat(pos[ng, 0], pos[ng, 1]), minlength=nx * ny)
                    for name, (rx, ry) in receptors.items():
                        n = ((pos[ng, 0] - rx) ** 2 + (pos[ng, 1] - ry) ** 2 < R_REC ** 2).sum()
                        rec_sum[name] += n * WP / (np.pi * R_REC ** 2 * Z_SAMPLE) / 1e6
        if (step + 1) % steps_h == 0:
            h = (step + 1) // steps_h - 1; d = h // 24
            if WORK[0] <= h % 24 < WORK[1]:
                work_sum[d] += acc / max(nsnap, 1) * scale; work_n[d] += 1
            for name in receptors:
                hourly[name].append(rec_sum[name] / max(nsnap, 1)); rec_sum[name] = 0.0
            q_hour.append(q_now); inv_hour.append(dep.sum() * RES ** 2); m_hour.append(M)
            pg_hour.append(met["pg"]); h_hour.append(met["h"]); us_hour.append(met["ustar"])
            # TerraShield-Repo: Stundenbild (Konzentration Atemschicht + Partikel-Stichprobe), nur Ausgabe
            frames_c.append((acc / max(nsnap, 1) * scale).reshape(ny, nx).astype(np.float32))
            sel = pos if len(pos) <= FRAME_PARTICLES else pos[rng_frames.choice(len(pos), FRAME_PARTICLES, replace=False)]
            frames_p.append(sel.astype(np.float32).copy())
            res_hour.append(res_acc / 3600.0); res_acc = 0.0; acc[:] = 0; nsnap = 0
            if (h + 1) % 24 == 0 or h + 1 == hours:
                day_dep.append(dep.copy().reshape(ny, nx)); day_bud.append(dict(bud, inv=dep.sum() * RES ** 2))
            if log:
                print(f"  {h + 1:3d} h, {len(pos):6d} Partikel, Klasse {'ABCDEF'[int(round(met['pg'])) - 1]}, "
                      f"h_mix {met['h']:5.0f} m, u* {met['ustar']:.2f}, {time.time() - t0:6.0f} s", flush=True)
    work = [(w / max(n, 1)).reshape(ny, nx) for w, n in zip(work_sum, work_n)]
    return dict(X=X, Y=Y, mask=mask, h_map=h_map, buildings=bl, receptors=receptors, work=work, dep=day_dep,
                bud=day_bud, hourly={k: np.array(v) for k, v in hourly.items()}, q=np.array(q_hour),
                inv=np.array(inv_hour), M=np.array(m_hour), res=np.array(res_hour), pg=np.array(pg_hour),
                hmix=np.array(h_hour), ustar=np.array(us_hour), runtime_s=time.time() - t0, n_final=len(pos),
                frames_c=frames_c, frames_p=frames_p)


# ---------------------------------------------------------------- Auswertung
def summarize(res, hours):
    print("\nQuellen (aus den Gebaeudedaten):")
    for b in res["buildings"]:
        if b["source"]:
            print(f"  {b['id']:12s} {b['name'][:30]:30s} {b['damage']:9s} H={b['height']:4.0f} m  "
                  f"Asbest {b['asbestos']:6s} passiv {b['Q_pass']:.2e} f/s, Arbeit {b['Q_work']:.2e} f/s")
    print("\nTageswerte an den Empfaengerpunkten (f/cc, Stundenmittel, relative Warnzone):")
    print(f"{'Tag':>3} {'Punkt':22s} {'Mittel 8-16h':>13} {'Max Stunde':>11} {'h>0,01':>7} {'h>0,1':>6}")
    for d in range(int(np.ceil(hours / 24))):
        for name, v in res["hourly"].items():
            day = v[d * 24:(d + 1) * 24]; w = day[WORK[0]:WORK[1]]
            mean = w.mean() if len(w) else float("nan")
            print(f"{d + 1:3d} {name:22s} {mean:13.2e} {day.max():11.2e} {(day > 0.01).sum():7d} {(day > 0.1).sum():6d}")
    print("\nBilanz des Ablagerungsbestands je Tag (Fasern, relative Groesse):")
    print(f"{'Tag':>3} {'neu abgelagert':>15} {'wieder aufgewirbelt':>20} {'abgewaschen':>12} {'gebunden/abgetragen':>20} {'Bestand Tagesende':>18}")
    prev = dict(dep_in=0, res=0, wash=0, att=0)
    for d, b in enumerate(res["bud"]):
        print(f"{d + 1:3d} {b['dep_in'] - prev['dep_in']:15.2e} {b['res'] - prev['res']:20.2e} "
              f"{b['wash'] - prev['wash']:12.2e} {b['att'] - prev['att']:20.2e} {b['inv']:18.2e}")
        prev = b


def _draw(ax, res):
    for b in res["buildings"]:
        xy = np.array(b["poly"].exterior.coords)
        ax.fill(xy[:, 0], xy[:, 1], fc="0.35", ec="red" if b["source"] else "k", lw=1.0 if b["source"] else 0.3)
    for name, (rx, ry) in res["receptors"].items():
        ax.plot(rx, ry, "wo", ms=5, mec="k")


def plot(res, W, hours, tag=""):
    os.makedirs(OUT, exist_ok=True)
    t_w, ws, wd, rain = W["t"], W["ws"], W["wd"], W["rain"]
    nd = len(res["work"]); X, Y, mask = res["X"], res["Y"], res["mask"]
    fig, axs = plt.subplots(2, nd, figsize=(4.6 * nd + 1.5, 8.5), sharex=True, sharey=True, squeeze=False)
    for d in range(nd):
        sl = (t_w >= d * 24 + WORK[0]) & (t_w < d * 24 + WORK[1])
        if sl.any():
            mu = ws[sl].mean(); mdir = np.degrees(np.arctan2(np.sin(np.radians(wd[sl])).mean(), np.cos(np.radians(wd[sl])).mean())) % 360
            wtxt = f"Wind aus {mdir:.0f} Grad, {mu:.1f} m/s"
        else:
            wtxt = "keine Arbeitszeit simuliert"
        c = np.where(mask, np.nan, gaussian_filter(np.nan_to_num(res["work"][d]), 2))
        m1 = axs[0, d].pcolormesh(X, Y, np.maximum(c, 1e-5), norm=LogNorm(1e-4, 1), shading="auto")
        axs[0, d].contour(X, Y, np.nan_to_num(c), levels=[0.01, 0.1], colors="k", linewidths=0.7)
        axs[0, d].set_title(f"Tag {d + 1}: Mittel 8-16 Uhr" + (" (keine Arbeit)" if (d + 1) in NO_WORK_DAYS else "") + f"\n{wtxt}", fontsize=10)
        dp = np.where(mask, np.nan, gaussian_filter(np.nan_to_num(res["dep"][d]), 2)) if d < len(res["dep"]) else np.full(X.shape, np.nan)
        m2 = axs[1, d].pcolormesh(X, Y, np.maximum(dp, 1e3), norm=LogNorm(1e4, 1e8), shading="auto", cmap="magma")
        axs[1, d].set_title(f"Ablagerungsbestand Ende Tag {d + 1}", fontsize=10)
        for ax in axs[:, d]:
            _draw(ax, res); ax.set_aspect("equal")
        axs[1, d].set_xlabel("Ost (m)")
    axs[0, 0].set_ylabel("Nord (m)"); axs[1, 0].set_ylabel("Nord (m)")
    fig.colorbar(m1, ax=axs[0, :], label="f/cc (relative Warnzone)", shrink=0.8)
    fig.colorbar(m2, ax=axs[1, :], label="Fasern/m2 (relativ, nicht validiert)", shrink=0.8)
    fig.savefig(f"{OUT}/multiday_maps{tag}.png", dpi=110, bbox_inches="tight"); plt.close(fig)

    h = np.arange(len(res["q"])) + 0.5
    fig, (a1, a5, a2, a3, a4) = plt.subplots(5, 1, figsize=(12, 14), sharex=True,
                                             gridspec_kw=dict(height_ratios=[1.2, 0.8, 0.9, 2, 1.1]))
    n6 = min(hours * 6, len(t_w))
    k = (np.arange(0, hours, 3) * 6).astype(int); k = k[k < len(t_w)]
    a1.plot(t_w[:n6], ws[:n6], "k-"); a1.set_ylabel("Wind 10 m (m/s)")
    a1.quiver(t_w[k], np.full(len(k), ws.max() * 1.15), -np.sin(np.radians(wd[k])), -np.cos(np.radians(wd[k])),
              scale=40, width=0.003, color="tab:blue")
    a1.set_ylim(0, ws.max() * 1.35); a1b = a1.twinx(); a1b.bar(t_w[:n6], rain[:n6], width=1 / 6, color="tab:cyan")
    a1b.set_ylabel("Regen (mm/h)"); a1b.set_ylim(0, 6)
    a5.step(h, res["pg"], where="mid", color="tab:green"); a5.set_ylim(6.5, 0.5)
    a5.set_yticks(range(1, 7)); a5.set_yticklabels(list("ABCDEF")); a5.set_ylabel("Pasquill-Klasse")
    a5b = a5.twinx(); a5b.plot(h, res["hmix"], color="tab:olive", ls="--"); a5b.set_ylabel("Mischungshoehe (m)")
    a2.step(h, res["q"], where="mid", color="tab:red", label="Quellen (Arbeit/passiv)")
    a2.plot(h, np.where(res["res"] > 0, res["res"], np.nan), color="tab:purple", label="Wiederaufwirbelung")
    a2.set_yscale("log"); a2.set_ylim(1e3, 5e8); a2.set_ylabel("Emission (Fasern/s)"); a2.legend(loc="upper right", fontsize=8)
    for name, v in res["hourly"].items():
        a3.semilogy(h, np.maximum(v, 1e-6), label=name)
    for val, lab in [(0.01, "0,01 (EU/Korea)"), (0.1, "0,1 (OSHA 8 h)")]:
        a3.axhline(val, color="k", ls="--", lw=0.8); a3.text(0.5, val * 1.15, lab, fontsize=8)
    a3.set_ylim(1e-5, 1); a3.set_ylabel("Konzentration (f/cc, Stundenmittel)"); a3.legend(loc="lower right", fontsize=8)
    a4.semilogy(h, np.maximum(res["inv"], 1), color="tab:brown"); a4.set_ylabel("Ablagerungsbestand (Fasern)")
    a4b = a4.twinx(); a4b.plot(h, res["M"], color="tab:cyan", ls="--"); a4b.set_ylim(0, 1.05); a4b.set_ylabel("Bodenfeuchte-Index M")
    for d in range(int(np.ceil(hours / 24))):
        for ax in (a1, a5, a2, a3, a4):
            if (d + 1) not in NO_WORK_DAYS:
                ax.axvspan(d * 24 + WORK[0], d * 24 + WORK[1], color="orange", alpha=0.10)
            ax.axvline(d * 24, color="gray", lw=0.6)
    a4.set_xlabel("Stunden seit Beginn (orange = Arbeitszeit)")
    fig.savefig(f"{OUT}/multiday_timeseries{tag}.png", dpi=110, bbox_inches="tight"); plt.close(fig)


def export_zones(res, area, W, path, cell=20.0):
    """TerraShield-Repo: Rasterwerte fuer die Webkarte als GeoJSON (lon/lat).

    Je Zelle (cell x cell m, ohne Gebaeudezellen) und Tag: Luftkonzentration im Mittel 8-16 Uhr
    (f/cc, geglaettet wie in plot()) und Ablagerungsbestand am Tagesende (Fasern/m2), jeweils
    der hoechste Wert in der Zelle (vorsichtig). Physik unveraendert; nur Ausgabe.
    """
    X, Y, mask = res["X"], res["Y"], res["mask"]
    lon0, lat0 = area["lon0"], area["lat0"]
    kx, ky = 111320 * np.cos(np.radians(lat0)), 110540.0          # wie in load_area()
    to_ll = lambda x, y: [round(lon0 + float(x) / kx, 6), round(lat0 + float(y) / ky, 6)]
    k = max(1, int(round(cell / RES)))
    ny, nx = mask.shape
    smooth = lambda g: np.where(mask, np.nan, gaussian_filter(np.nan_to_num(g), 2))   # wie in plot()
    air = [smooth(w) for w in res["work"]]
    dep = [smooth(d) for d in res["dep"]]
    sig = lambda v: float(f"{v:.3g}")

    # Zellen (gleiche Reihenfolge in wind_zones.geojson und wind_frames.json)
    cells = []
    for iy in range(0, ny - k + 1, k):
        for ix in range(0, nx - k + 1, k):
            blk = (slice(iy, iy + k), slice(ix, ix + k))
            if mask[blk].mean() > 0.5:
                continue
            x0, y0 = X[iy, ix] - RES / 2, Y[iy, ix] - RES / 2
            ring = [(x0, y0), (x0 + cell, y0), (x0 + cell, y0 + cell), (x0, y0 + cell), (x0, y0)]
            cells.append((blk, [[to_ll(x, y) for x, y in ring]]))
    feats = []
    for blk, coords in cells:
        props = {}
        for d in range(len(air)):
            props[f"air_d{d + 1}"] = sig(np.nanmax(air[d][blk]))
            props[f"dep_d{d + 1}"] = sig(np.nanmax(dep[d][blk])) if d < len(dep) else None
        feats.append({"type": "Feature", "properties": props, "geometry": {"type": "Polygon", "coordinates": coords}})

    # Ampel je beschaedigtem Gebaeude: hoechster Luftwert im Ring von R_MECH (30 m) um das Gebaeude
    ring_px = max(1, int(R_MECH / RES))
    bstat = []
    for b in res["buildings"]:
        if b["damage"] == "none":
            continue
        m = shapely.contains_xy(b["poly"], X, Y)
        if not m.any():
            c = b["poly"].representative_point()
            m[np.argmin(abs(Y[:, 0] - c.y)), np.argmin(abs(X[0] - c.x))] = True
        ring = binary_dilation(m, iterations=ring_px) & ~mask
        c = b["poly"].centroid
        bstat.append(dict(id=b["id"], name=b["name"], damage=b["damage"], asbestos=b["asbestos"], source=bool(b["source"]),
                          lonlat=to_ll(c.x, c.y), air_ring=[sig(np.nanmax(a[ring])) for a in air]))

    t0 = np.datetime64(int(W["t0"]), "s") + np.timedelta64(2, "h")   # Ortszeit Kharkiv (UTC+2)
    days = [str((t0 + np.timedelta64(d, "D")).astype("datetime64[D]")) for d in range(len(air))]
    meta = {"title": "TerraShield wind model: asbestos fibre warning zones",
            "model": "scripts/terrashield_multiday_3d_v2.py", "days": days, "cell_m": cell,
            "air": "mean concentration 8-16 h in the breathing layer (0-4 m), f/cc, highest value in the cell",
            "dep": "deposited fibres at the end of the day, fibres/m2, highest value in the cell",
            "thresholds_f_per_cc": {"0.01": "EU/Korea", "0.1": "OSHA 8 h"},
            "work_hours": list(WORK), "no_work_days": list(NO_WORK_DAYS), "area_ids": area["ids"],
            "source_buildings": [b["id"] for b in res["buildings"] if b["source"]],
            "building_ring_m": R_MECH,
            "buildings": bstat,
            "scenario": ({"building_id": SCEN_ID, "emission_factor": SCEN_FACTOR,
                          "description": "Hypothetical demo: only this building releases fibres, emission x factor"}
                         if SCEN_ID else None),
            "receptors": [dict(name=n, lonlat=to_ll(x, y),
                               day_mean_8_16=[sig(np.mean(v[d * 24 + WORK[0]:d * 24 + WORK[1]]))
                                              if len(v[d * 24 + WORK[0]:d * 24 + WORK[1]]) else None for d in range(len(air))],
                               day_max_hour=[sig(np.max(v[d * 24:(d + 1) * 24])) if len(v[d * 24:(d + 1) * 24]) else None
                                             for d in range(len(air))])
                          for n, (x, y) in res["receptors"].items() for v in [res["hourly"][n]]],
            "disclaimer": "Assumptions, not measurements; NOT validated. Relative warning zone only."}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"type": "FeatureCollection", "metadata": meta, "features": feats}, fh, ensure_ascii=False)
    print(f"Webkarte: {len(feats)} Zellen ({cell:.0f} m), {len(bstat)} Gebaeude-Ampeln -> {path}")

    # Animation: je Stunde Zellwerte (Atemschicht, f/cc) + Partikel-Stichprobe [lon, lat, z]
    frames = []
    for h, (fc, fp) in enumerate(zip(res["frames_c"], res["frames_p"])):
        g = smooth(fc)
        kk = min(h * 6, len(W["ws"]) - 1)                           # Wetter zu Stundenbeginn (10-min-Raster)
        frames.append(dict(h=h, ws=round(float(W["ws"][kk]), 1), wd=round(float(W["wd"][kk])),
                           rain=round(float(W["rain"][kk]), 1),
                           c=[sig(np.nanmax(g[blk])) for blk, _ in cells],
                           p=[to_ll(x, y) + [round(float(z), 1)] for x, y, z in fp]))
    fpath = os.path.join(os.path.dirname(path), "wind_frames.json")
    with open(fpath, "w", encoding="utf-8") as fh:
        json.dump(dict(start_local=str(t0), hours=len(frames), cell_order="same as wind_zones.geojson features",
                       c_unit="f/cc, hourly mean in the breathing layer (0-4 m)", p="sample of particles [lon, lat, z_m]",
                       z_sample_m=Z_SAMPLE, frames=frames,
                       receptors=[dict(name=n, hourly=[sig(v) for v in res["hourly"][n]]) for n in res["receptors"]]),
                  fh, separators=(",", ":"))
    print(f"Animation: {len(frames)} Stunden -> {fpath}")


if __name__ == "__main__":
    hours = int(sys.argv[1]) if len(sys.argv) > 1 else 96
    wsrc = sys.argv[2] if len(sys.argv) > 2 else "demo"
    gj = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] != "-" else DEFAULT_GEOJSON   # TerraShield-Repo: layers/
    scope = sys.argv[4] if len(sys.argv) > 4 else "area20"     # TerraShield-Repo: "all" = alle Gebaeude der Datei
    W = demo_weather(int(np.ceil(hours / 24)) + 1) if wsrc == "demo" else load_weather_csv(wsrc)
    area = load_area(gj, "all") if scope == "all" else load_area(gj)
    print(f"Simuliere {hours} h (Zeitschritt {DT:.0f} s, {len(area['buildings'])} Gebaeude, Wetter: {wsrc}) ...")
    res = run(hours, W, area)
    summarize(res, hours); plot(res, W, hours)
    export_zones(res, area, W, os.path.join(OUT, "wind_zones.geojson"))   # TerraShield-Repo: fuer index.html
    print(f"Laufzeit {res['runtime_s']:.0f} s. Gespeichert in {OUT}: multiday_maps.png, multiday_timeseries.png")
