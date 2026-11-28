"""One-call data preparation: roads, sensitive sites, mock data.

    from terrashield_routing import setup
    setup()                       # only what is missing
    setup(roads=True)             # force a fresh road download
or  python -m terrashield_routing setup
"""

from __future__ import annotations

from .config import Config, get_config


def setup(roads: bool = False, sensitive: bool = False, mock: bool = False, cfg: Config | None = None) -> dict:
    """Create missing data files (True = refresh even if present). Returns {file: status}."""
    from .local_router import download_roads
    from .mock import make_mock_sites, make_mock_zones
    from .sensitive import build_sensitive_sites

    cfg = cfg or get_config()
    done = {}
    jobs = [("roads", roads, lambda p: download_roads(p, cfg)),
            ("sensitive_sites", sensitive, lambda p: build_sensitive_sites(p, cfg=cfg)),
            ("danger_zones_mock", mock, lambda p: make_mock_zones(p, cfg=cfg)),
            ("clearance_sites_mock", mock, lambda p: make_mock_sites(p, cfg=cfg))]
    for key, force, make in jobs:
        path = cfg.path(key)
        if path.exists() and not force:
            done[key] = f"exists: {path}"
            continue
        print(f"creating {key} -> {path} ...")
        make(path)
        done[key] = f"created: {path}"
    return done
