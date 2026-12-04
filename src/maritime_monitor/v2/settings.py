"""Paths and configuration for the v2 pipeline (no hard-wired machine paths).

REPO      repository root (derived from this file)
WORK      scratch directory for large per-pass rasters (env MM_WORK_DIR, default <repo>/work)
SITE      staged web output, i.e. what would be uploaded to the site (env MM_SITE_DIR,
          default <WORK>/site). Per-pass folders live in <SITE>/data/<pass_id>/.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[3]
CONFIG_DIR = REPO / "config" / "v2"
DATA_DIR = REPO / "data" / "v2"
STATE_DIR = REPO / "state" / "v2"
VIEWER_DIR = REPO / "viewer"
ROME = ZoneInfo("Europe/Rome")
PRODUCT = "Maritime Environmental Monitor"


def _env_path(name: str, default: Path) -> Path:
    v = os.environ.get(name, "").strip()
    return Path(v).expanduser().resolve() if v else default


@dataclass(frozen=True)
class Paths:
    work: Path
    site: Path

    @property
    def processed(self) -> Path: return self.work / "processed"
    @property
    def raw_grd(self) -> Path: return self.work / "raw_grd"
    @property
    def logs(self) -> Path: return self.work / "logs"
    @property
    def era5(self) -> Path: return self.work / "era5"
    @property
    def wind(self) -> Path: return self.work / "wind"
    @property
    def slicks(self) -> Path: return self.work / "slicks"
    @property
    def vessels(self) -> Path: return self.work / "vessels"
    @property
    def site_data(self) -> Path: return self.site / "data"

    def sigma0_tif(self, pid: str) -> Path:
        return self.processed / f"{pid}_sea_sigma0_20m.tif"

    def meta_dir(self, pid: str) -> Path:
        return self.raw_grd / pid / "meta"

    def pass_out(self, pid: str) -> Path:
        return self.site_data / pid

    def ensure(self) -> "Paths":
        for p in (self.processed, self.raw_grd, self.logs, self.era5, self.wind, self.slicks, self.vessels, self.site_data):
            p.mkdir(parents=True, exist_ok=True)
        return self


def paths() -> Paths:
    work = _env_path("MM_WORK_DIR", REPO / "work")
    site = _env_path("MM_SITE_DIR", work / "site")
    return Paths(work=work, site=site)


@lru_cache(maxsize=None)
def load_json(name: str) -> dict:
    return json.loads((CONFIG_DIR / name).read_text(encoding="utf-8"))


def study_area() -> dict:
    return load_json("study_area.json")


def pipeline_cfg() -> dict:
    return load_json("pipeline.json")


def v2_params() -> dict:
    return dict(load_json("v2_params.json"))


def mask_path(key: str) -> Path:
    """key in study_area.json paths, e.g. landmask_core_20m_tif; resolved under data/v2."""
    rel = study_area()["paths"][key]
    return DATA_DIR / rel


def rome_now() -> str:
    return datetime.now(ROME).strftime("%Y-%m-%d %H:%M:%S %Z (Europe/Rome)")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(iso: str) -> datetime:
    s = iso.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def rome_date_str(dt_utc: datetime) -> str:
    return dt_utc.astimezone(ROME).strftime("%Y-%m-%d")


def rome_labels(dt_utc: datetime) -> tuple[str, str]:
    r = dt_utc.astimezone(ROME)
    return r.strftime("%Y-%m-%d %H:%M %Z"), r.strftime("%-d %b %Y, %H:%M %Z")


def orbit_code(orbit: int, direction: str) -> str:
    return f"R{int(orbit):03d}_{'ASC' if direction.upper().startswith('ASC') else 'DES'}"


def make_pass_id(t_start_utc: datetime, platform: str, orbit: int, direction: str) -> str:
    """Same convention as the 40 published passes: Rome calendar date, platform, orbit code."""
    return f"{rome_date_str(t_start_utc).replace('-', '')}_{platform.upper()}_{orbit_code(orbit, direction)}"


def parse_pass_id(pid: str) -> dict:
    d, plat, rel, dcode = pid.split("_")
    return dict(date_rome=f"{d[:4]}-{d[4:6]}-{d[6:]}", platform=plat, orbit=int(rel[1:]),
                direction="ASCENDING" if dcode == "ASC" else "DESCENDING", orbit_code=f"{rel}_{dcode}")


