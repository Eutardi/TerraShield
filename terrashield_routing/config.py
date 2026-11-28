"""Load config/routing.yaml. Every tunable value lives there (no magic numbers in code)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path(__file__).with_name("routing.yaml")


class Config(dict):
    """The nested settings from routing.yaml, plus `base_dir` for relative paths."""

    base_dir: Path

    def path(self, key: str) -> Path:
        raw = str(self["paths"][key])
        if raw.startswith("pkg:"):
            return Path(__file__).parent / raw[4:]
        p = Path(raw)
        return p if p.is_absolute() else self.base_dir / p


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in extra.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config(
    path: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
    base_dir: str | Path | None = None,
) -> Config:
    """Read the YAML config (default: the one shipped with the package) and apply overrides."""
    cfg_path = Path(path or DEFAULT_CONFIG_PATH)
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    if overrides:
        raw = _merge(raw, overrides)
    cfg = Config(raw)
    if base_dir:                      # explicit argument: relative to the working directory
        cfg.base_dir = Path(base_dir).resolve()
    elif raw.get("base_dir"):         # from the YAML: relative to the YAML file
        cfg.base_dir = (cfg_path.parent / raw["base_dir"]).resolve()
    else:
        cfg.base_dir = Path.cwd().resolve()
    return cfg


_default: Config | None = None


def get_config() -> Config:
    """The process-wide default config (loaded on first use)."""
    global _default
    if _default is None:
        _default = load_config()
    return _default


def set_config(cfg: Config) -> None:
    """Replace the process-wide default config (e.g. from a notebook)."""
    global _default
    _default = cfg
