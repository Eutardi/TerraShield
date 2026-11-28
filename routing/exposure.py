"""Exposure metrics (§5.4), computed by us from the returned geometry, independent of the engine.

exposure_score = sum(duration_s[level] * weight[level]). It is a RELATIVE INDEX, NOT A DOSE.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np
import shapely
from shapely.geometry import LineString
from shapely.ops import unary_union

from . import geo
from .config import Config
from .router import RawRoute
from .zones import LEVEL_RANK, LEVELS, ZoneSet


@dataclass
class Exposure:
    distance_m: dict[str, float]
    duration_s: dict[str, float]
    score: float
    max_level: str
    red_outside_allowed_m: float  # red metres outside the polygons the request allowed (E1)

    @property
    def crosses_red(self) -> bool:
        return self.distance_m["red"] > 0

    def to_dict(self) -> dict:
        return {lv: {"distance_m": round(self.distance_m[lv], 1), "duration_s": round(self.duration_s[lv], 1)}
                for lv in (*LEVELS, "none")}


def segment_times(seg_len: np.ndarray, details: list[tuple[int, int, float]], total_s: float) -> np.ndarray:
    """Seconds per segment: GraphHopper `time` details, spread over each range by length."""
    t = np.zeros(len(seg_len))
    if details:
        for a, b, ms in details:
            if b <= a:
                continue
            lens = seg_len[a:b]
            tot = lens.sum()
            t[a:b] = (ms / 1000.0) * (lens / tot if tot > 0 else np.full(b - a, 1.0 / (b - a)))
    elif seg_len.sum() > 0:
        t = total_s * seg_len / seg_len.sum()
    return t


def measure(coords: list, zones: ZoneSet, cfg: Config, time_details=None, total_time_s: float = 0.0,
            allowed_red_ids: Iterable[str] = ()) -> Exposure:
    """Distance and duration per level along a [lon, lat] polyline."""
    if len(coords) < 2:
        zero = {lv: 0.0 for lv in (*LEVELS, "none")}
        return Exposure(zero, dict(zero), 0.0, "none", 0.0)
    line = geo.to_metric(LineString(coords), cfg)
    pts = np.asarray(line.coords)[:, :2]
    segs = shapely.linestrings(np.stack([pts[:-1], pts[1:]], axis=1))
    seg_len = shapely.length(segs)
    seg_t = segment_times(seg_len, time_details or [], total_time_s)

    dist, dur = {}, {}
    for lv in LEVELS:
        u = zones.union(lv)
        if u.is_empty:
            dist[lv] = dur[lv] = 0.0
            continue
        inside = shapely.length(shapely.intersection(segs, u))
        frac = np.divide(inside, seg_len, out=np.zeros_like(inside), where=seg_len > 0)
        dist[lv], dur[lv] = float(inside.sum()), float((seg_t * frac).sum())
    dist["none"] = max(0.0, float(seg_len.sum()) - sum(dist[lv] for lv in LEVELS))
    dur["none"] = max(0.0, float(seg_t.sum()) - sum(dur[lv] for lv in LEVELS))

    allowed = set(allowed_red_ids)
    if allowed and zones.has("red"):
        rest = unary_union([p for i, p in enumerate(zones.polygons["red"]) if f"red_{i}" not in allowed])
        red_out = 0.0 if rest.is_empty else float(line.intersection(rest).length)
    else:
        red_out = dist["red"]

    w = cfg["exposure"]["weights"]
    score = sum(dur[lv] * w[lv] for lv in (*LEVELS, "none"))
    max_level = max((lv for lv in LEVELS if dist[lv] > 0), key=LEVEL_RANK.get, default="none")
    return Exposure(dist, dur, float(score), max_level, red_out)


def measure_route(raw: RawRoute, zones: ZoneSet, cfg: Config, allowed_red_ids: Iterable[str] = ()) -> Exposure:
    return measure(raw.coords, zones, cfg, raw.time_details, raw.time_s, allowed_red_ids)
