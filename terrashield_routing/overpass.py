"""Minimal Overpass API client: tries each configured server, retries busy ones (429/502/504)."""

from __future__ import annotations

import time

import httpx

from .config import Config


def query(cfg: Config, ql: str) -> dict:
    oc = cfg["overpass"]
    errors = []
    for attempt in range(oc["retries"] + 1):
        for url in oc["urls"]:
            try:
                resp = httpx.post(url, data={"data": ql}, timeout=oc["timeout_s"] + 30,
                                  headers={"User-Agent": "terrashield-routing/0.2"})
                if resp.status_code == 200 and resp.text.lstrip().startswith("{"):
                    return resp.json()
                errors.append(f"{url}: HTTP {resp.status_code}")
            except httpx.HTTPError as exc:
                errors.append(f"{url}: {type(exc).__name__}")
        if attempt < oc["retries"]:
            time.sleep(oc["retry_wait_s"] * (attempt + 1))
    raise RuntimeError("All Overpass servers failed (they are often busy; retry later): " + "; ".join(errors[-3:]))


def bbox_ql(bbox: list[float]) -> str:
    """[lon_min, lat_min, lon_max, lat_max] -> Overpass 'south,west,north,east'."""
    lo0, la0, lo1, la1 = bbox
    return f"{la0},{lo0},{la1},{lo1}"
