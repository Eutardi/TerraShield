"""Local router: OpenStreetMap roads + A* in plain Python. No server, no key, no limits.

It implements the same Router interface as GraphHopperRouter and understands the same
per-request custom_model the rest of the package builds:
    {"priority": [{"if": "in_a || in_b", "multiply_by": 0.1}, ...], "areas": FeatureCollection}
A road segment touching an area gets that multiplier (0 = blocked). Cost = travel time / priority.

Roads come from Overpass once (download_roads) and are cached as a gzipped JSON file.
Access and speeds per profile are in routing.yaml -> local_router.
"""

from __future__ import annotations

import gzip
import heapq
import json
import math
import re
from collections import deque
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import numpy as np
import shapely
from shapely.geometry import Point, shape
from shapely.strtree import STRtree

from . import geo, overpass
from .config import Config, get_config
from .router import RawRoute, RouterError

KEEP_TAGS = ("highway", "name", "access", "foot", "bicycle", "vehicle", "motor_vehicle", "motorcar", "hgv",
             "oneway", "oneway:bicycle", "junction", "maxspeed")


def download_roads(out_path: str | Path | None = None, cfg: Config | None = None) -> Path:
    """Fetch all roads in local_router.bbox (default: routing_area.bbox) and write the cache file.

    Public Overpass servers time out on a whole city, so the box is fetched in tiles and merged.
    """
    cfg = cfg or get_config()
    lc = cfg["local_router"]
    bbox = lc["bbox"] or cfg["routing_area"]["bbox"]
    ignore = "|".join(lc["ignore_highways"])
    step = lc["download_tile_deg"]
    nodes: dict[int, list[float]] = {}
    ways: dict[int, list] = {}
    stamp = None
    lons = np.arange(bbox[0], bbox[2], step)
    lats = np.arange(bbox[1], bbox[3], step)
    for i, lo in enumerate(lons):
        for j, la in enumerate(lats):
            tile = [lo, la, min(lo + step, bbox[2]), min(la + step, bbox[3])]
            print(f"roads tile {i * len(lats) + j + 1}/{len(lons) * len(lats)}", flush=True)
            ql = (f'[out:json][timeout:{cfg["overpass"]["timeout_s"]}];'
                  f'way["highway"]["highway"!~"^({ignore})$"]["area"!="yes"]({overpass.bbox_ql(tile)})->.w;'
                  '.w out body qt;node(w.w);out skel qt;')
            data = overpass.query(cfg, ql)
            stamp = (data.get("osm3s") or {}).get("timestamp_osm_base") or stamp
            for el in data.get("elements", []):
                if el["type"] == "node":
                    nodes[el["id"]] = [round(el["lon"], 7), round(el["lat"], 7)]
                elif el["type"] == "way":
                    tags = {k: v for k, v in (el.get("tags") or {}).items() if k in KEEP_TAGS}
                    ways[el["id"]] = [el["nodes"], tags]
    out = Path(out_path or cfg.path("roads"))
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {"meta": {"bbox": bbox, "osm_timestamp": stamp,
                        "downloaded": datetime.now(UTC).replace(microsecond=0).isoformat(),
                        "attribution": "(c) OpenStreetMap contributors, ODbL-1.0"},
               "nodes": nodes, "ways": list(ways.values())}
    with gzip.open(out, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"), ensure_ascii=False)
    return out


def _speed_limit(tags: dict) -> float | None:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)", str(tags.get("maxspeed", "")))
    return float(m.group(1)) if m else None


class LocalRouter:
    """A* on the OSM road graph. Loads the cache on first use (downloads it if allowed)."""

    def __init__(self, cfg: Config | None = None, roads_path: str | Path | None = None):
        self.cfg = cfg or get_config()
        self.roads_path = Path(roads_path) if roads_path else self.cfg.path("roads")
        self._loaded = False

    # ---- graph --------------------------------------------------------------------------
    def _load(self) -> None:
        if self._loaded:
            return
        lc = self.cfg["local_router"]
        if not self.roads_path.exists():
            if not lc["auto_download"]:
                raise RouterError("unavailable", f"road file {self.roads_path} missing; run setup()")
            download_roads(self.roads_path, self.cfg)
        with gzip.open(self.roads_path, "rt", encoding="utf-8") as fh:
            data = json.load(fh)
        self.meta = data["meta"]
        ids = list(data["nodes"])
        index = {int(k): i for i, k in enumerate(ids)}
        ll = np.array([data["nodes"][k] for k in ids], dtype=float)
        xy = geo.lonlat_array_to_metric(ll, self.cfg)
        self.lonlat, self.xy = ll, xy
        self.X, self.Y = xy[:, 0].tolist(), xy[:, 1].tolist()

        u, v, way_of = [], [], []
        self.way_tags = []
        for w, (nds, tags) in enumerate(data["ways"]):
            self.way_tags.append(tags)
            idx = [index[n] for n in nds if n in index]
            for a, b in pairwise(idx):
                if a != b:
                    u.append(a)
                    v.append(b)
                    way_of.append(w)
        self.u, self.v, self.way_of = np.array(u), np.array(v), np.array(way_of)
        self.length = np.hypot(xy[self.v, 0] - xy[self.u, 0], xy[self.v, 1] - xy[self.u, 1])
        self.segments = shapely.linestrings(np.stack([xy[self.u], xy[self.v]], axis=1))
        self.tree = STRtree(self.segments)
        lo, hi = xy.min(axis=0), xy.max(axis=0)
        self.bounds = (lo[0], lo[1], hi[0], hi[1])

        n = len(ll)
        self.adj: list[list[tuple[int, int, bool]]] = [[] for _ in range(n)]
        for e, (a, b) in enumerate(zip(u, v, strict=True)):
            self.adj[a].append((b, e, True))
            self.adj[b].append((a, e, False))

        self.profiles = {}
        for name, pc in lc["profiles"].items():
            self.profiles[name] = self._profile_arrays(pc, lc)
        self._loaded = True

    def _profile_arrays(self, pc: dict, lc: dict) -> dict:
        """Per profile: allowed forward/backward per segment, travel time per segment, max speed."""
        allow_v, deny_v = set(lc["allow_values"]), set(lc["deny_values"])
        speeds = pc["speed_kmh"]
        exclude = set(pc.get("exclude_highways", []))
        per_way = []
        for tags in self.way_tags:
            hw = tags.get("highway", "")
            ok = hw not in exclude and (hw in speeds if pc["only_listed_highways"] else True)
            if ok:
                for t in pc["access_tags"]:
                    val = tags.get(t)
                    if val in allow_v:
                        break
                    if val in deny_v:
                        ok = False
                        break
            kmh = speeds.get(hw, speeds.get("default", 0))
            if pc.get("use_maxspeed") and (lim := _speed_limit(tags)):
                kmh = min(kmh, lim)
            per_way.append((ok and kmh > 0, kmh, self._oneway(tags, pc)))
        ok = np.array([per_way[w][0] for w in self.way_of], dtype=bool)
        kmh = np.array([per_way[w][1] for w in self.way_of], dtype=float)
        ow = np.array([per_way[w][2] for w in self.way_of], dtype=int)
        fwd, bwd = ok & (ow >= 0), ok & (ow <= 0)
        fwd, bwd = self._drop_islands(fwd, bwd, lc["min_network_size"])
        with np.errstate(divide="ignore", invalid="ignore"):   # 0-length / 0-speed edges -> inf via where
            t = np.where(kmh > 0, self.length / (kmh / 3.6), np.inf)
        return {"fwd": fwd, "bwd": bwd, "time": t, "vmax": max(speeds.values()) / 3.6}

    @staticmethod
    def _oneway(tags: dict, pc: dict) -> int:
        """+1 = only along the way, -1 = only against it, 0 = both directions."""
        if not pc["oneway"]:
            return 0
        if pc.get("oneway_exception_tag") and tags.get(pc["oneway_exception_tag"]) == "no":
            return 0
        o = tags.get("oneway")
        if o in ("yes", "true", "1") or tags.get("junction") == "roundabout" or tags.get("highway") == "motorway":
            return 1
        return -1 if o == "-1" else 0

    def _drop_islands(self, fwd, bwd, min_size):
        """Remove small disconnected pieces (like GraphHopper's min_network_size)."""
        usable = fwd | bwd
        n = len(self.X)
        comp = [-1] * n
        sizes = []
        ulist, vlist = self.u.tolist(), self.v.tolist()
        nbr: list[list[int]] = [[] for _ in range(n)]
        for e in np.flatnonzero(usable).tolist():
            nbr[ulist[e]].append(vlist[e])
            nbr[vlist[e]].append(ulist[e])
        for s in range(n):
            if comp[s] != -1 or not nbr[s]:
                continue
            cid, size, q = len(sizes), 0, deque([s])
            comp[s] = cid
            while q:
                a = q.popleft()
                size += 1
                for b in nbr[a]:
                    if comp[b] == -1:
                        comp[b] = cid
                        q.append(b)
            sizes.append(size)
        keep = np.array([comp[a] != -1 and sizes[comp[a]] >= min_size for a in ulist], dtype=bool)
        return fwd & keep, bwd & keep

    # ---- per request --------------------------------------------------------------------
    def _priority(self, custom_model: dict | None) -> np.ndarray:
        prio = np.ones(len(self.u))
        if not custom_model:
            return prio
        areas = {f["id"]: geo.to_metric(shape(f["geometry"]), self.cfg)
                 for f in custom_model.get("areas", {}).get("features", [])}
        for st in custom_model.get("priority", []):
            hit = np.zeros(len(self.u), dtype=bool)
            for aid in re.findall(r"in_(\w+)", st["if"]):
                if aid in areas:
                    hit[self.tree.query(areas[aid], predicate="intersects")] = True
            prio[hit] *= float(st["multiply_by"])
        return prio

    def _snap(self, lonlat, idx: int, usable: np.ndarray) -> int:
        p = geo.lonlat_to_metric(*lonlat, self.cfg)
        x0, y0, x1, y1 = self.bounds
        if not (x0 <= p.x <= x1 and y0 <= p.y <= y1):
            raise RouterError("out_of_bounds", f"Point {idx} is out of bounds", idx)
        cand = self.tree.query(p, predicate="dwithin", distance=self.cfg["local_router"]["max_snap_m"])
        cand = cand[usable[cand]]
        if len(cand) == 0:
            raise RouterError("point_not_found", f"Cannot find point {idx}", idx)
        e = int(cand[np.argmin(shapely.distance(self.segments[cand], p))])
        a, b = int(self.u[e]), int(self.v[e])
        return a if Point(self.X[a], self.Y[a]).distance(p) <= Point(self.X[b], self.Y[b]).distance(p) else b

    def info(self) -> dict:
        self._load()
        return {"version": "local-osm", "osm_timestamp": self.meta.get("osm_timestamp"), "bbox": self.meta.get("bbox")}

    def route(self, points, profile: str, custom_model: dict | None = None) -> RawRoute:
        self._load()
        if profile not in self.profiles:
            raise RouterError("bad_request", f"unknown profile {profile}")
        pa = self.profiles[profile]
        prio = self._priority(custom_model)
        fwd, bwd = pa["fwd"] & (prio > 0), pa["bwd"] & (prio > 0)
        s = self._snap(points[0], 0, fwd | bwd)
        t = self._snap(points[-1], len(points) - 1, fwd | bwd)
        with np.errstate(divide="ignore"):
            w = np.where(prio > 0, pa["time"] / prio, np.inf).tolist()
        path = self._astar(s, t, w, fwd.tolist(), bwd.tolist(), pa["vmax"])
        if path is None:
            raise RouterError("no_route", "Connection between locations not found")
        nodes, edges = path
        coords = [tuple(self.lonlat[n]) for n in nodes]
        times = [float(pa["time"][e]) for e in edges]
        details = [(i, i + 1, tm * 1000) for i, tm in enumerate(times)]
        dist = float(self.length[edges].sum()) if edges else 0.0
        return RawRoute(coords, dist, sum(times), details, self._instructions(edges, times),
                        [coords[0], coords[-1]])

    def _astar(self, s, t, w, fwd, bwd, vmax):
        X, Y, adj = self.X, self.Y, self.adj
        tx, ty = X[t], Y[t]
        g = {s: 0.0}
        prev: dict[int, tuple[int, int]] = {}
        pq = [(math.hypot(X[s] - tx, Y[s] - ty) / vmax, 0.0, s)]
        closed = set()
        while pq:
            _, d, a = heapq.heappop(pq)
            if a == t:
                nodes, edges = [t], []
                while nodes[-1] != s:
                    p, e = prev[nodes[-1]]
                    nodes.append(p)
                    edges.append(e)
                return nodes[::-1], edges[::-1]
            if a in closed:
                continue
            closed.add(a)
            for b, e, forward in adj[a]:
                if not (fwd[e] if forward else bwd[e]):
                    continue
                nd = d + w[e]
                if nd < g.get(b, math.inf):
                    g[b] = nd
                    prev[b] = (a, e)
                    heapq.heappush(pq, (nd + math.hypot(X[b] - tx, Y[b] - ty) / vmax, nd, b))
        return None

    def _instructions(self, edges, times) -> list[dict]:
        out: list[dict] = []
        for e, tm in zip(edges, times, strict=True):
            name = self.way_tags[int(self.way_of[e])].get("name", "")
            if out and out[-1]["street_name"] == name:
                out[-1]["distance"] += float(self.length[e])
                out[-1]["time"] += tm * 1000
            else:
                out.append({"text": f"Follow {name}" if name else "Continue", "street_name": name,
                            "distance": float(self.length[e]), "time": tm * 1000})
        for i in out:
            i["distance"], i["time"] = round(i["distance"], 1), round(i["time"])
        out.append({"text": "Arrive at destination", "street_name": "", "distance": 0, "time": 0})
        return out
