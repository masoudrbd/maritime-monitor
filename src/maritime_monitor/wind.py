"""Wind speed & direction retrieval for SAR oil-slick look-alike filtering.

Sources supported (all optional/pluggable, zero crashes if keys absent):
  1. Sentinel-1 Level-2 OCN (`IW_OCN__2S` OWI wind field) from CDSE OData (free CDSE account).
  2. ERA5 10 m u10/v10 wind via Copernicus CDS (`cdsapi`, `CDSAPI_KEY`, ~5-day lag).
  3. Copernicus Marine wind via `copernicusmarine` (`CMEMS_USERNAME` / `CMEMS_PASSWORD`).
  4. SAR-derived CMOD5.n wind speed at ~1 km from VV sigma0 + incidence angle, using
     external wind direction when available or bounding across [upwind, crosswind, 45 deg].
     CDSE openEO does not emit an incidence band; we estimate IW incidence from the
     right-looking swath geometry and orbit direction (near ~29.1°, far ~46°).
  5. Fallback ocean backscatter heuristic when incidence/wind data are unavailable.
"""

from __future__ import annotations

import math
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import requests


from .config import CDSE_ODATA_URL, CDSE_TOKEN_URL, CDSE_ZIPPER_URL

# Typical Sentinel-1 IW GRD full-swath ellipsoid incidence (degrees).
IW_INC_NEAR_DEG = 29.1
IW_INC_FAR_DEG = 46.0
IW_INC_MID_DEG = 0.5 * (IW_INC_NEAR_DEG + IW_INC_FAR_DEG)


def estimate_iw_incidence_grid(
    width: int,
    height: int,
    transform,
    crs,
    orbit_direction: str = "DESCENDING",
    swath_west: float | None = None,
    swath_east: float | None = None,
    inc_near: float = IW_INC_NEAR_DEG,
    inc_far: float = IW_INC_FAR_DEG,
) -> "np.ndarray":
    """Estimate a per-pixel IW incidence-angle grid (degrees) from right-looking geometry.

    Sentinel-1 looks to the right of the flight direction:
      * DESCENDING (southbound): near range is the eastern edge, far range the western edge.
      * ASCENDING (northbound): near range is the western edge, far range the eastern edge.

    ``swath_west`` / ``swath_east`` should be the full GRD footprint longitudes, not
    just the AOI tile. If they are missing, a constant mid-swath angle is returned.
    """
    from pyproj import CRS, Transformer

    rows, cols = np.meshgrid(np.arange(height), np.arange(width), indexing="ij")
    xs = transform.c + (cols + 0.5) * transform.a + (rows + 0.5) * transform.b
    ys = transform.f + (cols + 0.5) * transform.d + (rows + 0.5) * transform.e
    crs_obj = CRS.from_user_input(crs) if crs is not None else None
    if crs_obj is None or crs_obj.is_geographic:
        lons = np.asarray(xs, dtype=np.float64)
    else:
        to_wgs = Transformer.from_crs(crs_obj, CRS.from_epsg(4326), always_xy=True)
        lons, _ = to_wgs.transform(xs, ys)
        lons = np.asarray(lons, dtype=np.float64)

    mid = 0.5 * (inc_near + inc_far)
    if swath_west is None or swath_east is None or float(swath_east) <= float(swath_west):
        return np.full((height, width), mid, dtype=np.float32)

    west = float(swath_west)
    east = float(swath_east)
    span = east - west
    # Fraction 0 at near range, 1 at far range.
    if str(orbit_direction or "").upper().startswith("DES"):
        frac = (east - lons) / span
    else:
        frac = (lons - west) / span
    frac = np.clip(frac, 0.0, 1.0)
    return (inc_near + frac * (inc_far - inc_near)).astype(np.float32)


# CMOD5.n 28 coefficients (Hersbach 2010 / Verhoef et al. 2008)
_CMOD5N_C = (
    0.0,
    -0.6878, -0.7957, 0.3380, -0.1728, 0.0000, 0.0040, 0.1103, 0.0159,
    6.7329, 2.7713, -2.2885, 0.4971, -0.7250, 0.0450,
    0.0066, 0.3222, 0.0120, 22.7000, 2.0813, 3.0000, 8.3659,
    -3.3428, 1.3236, 6.2437, 2.3893, 0.3249, 4.1590, 1.6930,
)


def cmod5n_forward(v: np.ndarray | float, phi_deg: np.ndarray | float, theta_deg: np.ndarray | float) -> np.ndarray:
    """Exact CMOD5.n forward GMF returning linear VV NRCS sigma0."""
    c = _CMOD5N_C
    v_arr = np.asarray(v, dtype=np.float64)
    phi_arr = np.asarray(phi_deg, dtype=np.float64)
    theta_arr = np.asarray(theta_deg, dtype=np.float64)

    dtor = 57.29577951
    x = (theta_arr - 40.0) / 25.0
    xx = x * x

    fi = phi_arr / dtor
    csfi = np.cos(fi)
    cs2fi = 2.0 * csfi * csfi - 1.0

    a0 = c[1] + c[2] * x + c[3] * xx + c[4] * x * xx
    a1 = c[5] + c[6] * x
    a2 = c[7] + c[8] * x
    gam = c[9] + c[10] * x + c[11] * xx
    s0 = c[12] + c[13] * x

    s = a2 * v_arr
    s_safe = np.maximum(s, s0)
    a3 = 1.0 / (1.0 + np.exp(-s_safe))
    below = s < s0
    if np.any(below):
        ratio = np.clip(s / np.maximum(s0, 1e-6), 1e-9, 1.0)
        a3 = np.where(below, a3 * np.power(ratio, s0 * (1.0 - a3)), a3)

    b0 = np.power(a3, gam) * np.power(10.0, a0 + a1 * v_arr)

    b1 = c[15] * v_arr * (0.5 + x - np.tanh(4.0 * (x + c[16] + c[17] * v_arr)))
    b1 = (c[14] * (1.0 + x) - b1) / (np.exp(0.34 * (v_arr - c[18])) + 1.0)

    y0 = c[19]
    pn = c[20]
    a_coef = y0 - (y0 - 1.0) / pn
    b_coef = 1.0 / (pn * (y0 - 1.0) ** 2)

    v0 = c[21] + c[22] * x + c[23] * xx
    d1 = c[24] + c[25] * x + c[26] * xx
    d2 = c[27] + c[28] * x
    v2 = v_arr / v0 + 1.0
    v2 = np.where(v2 < y0, a_coef + b_coef * np.power(v2 - 1.0, pn), v2)
    b2 = (-d1 + d2 * v2) * np.exp(-v2)

    return b0 * np.power(np.maximum(1.0 + b1 * csfi + b2 * cs2fi, 1e-6), 1.6)


def cmod5n_inverse(
    sigma0_lin: np.ndarray | float,
    phi_deg: np.ndarray | float,
    theta_deg: np.ndarray | float,
    iterations: int = 16,
) -> np.ndarray:
    """Invert CMOD5.n via vectorized bisection over [0.1, 40.0] m/s."""
    obs = np.asarray(sigma0_lin, dtype=np.float64)
    lo = np.full_like(obs, 0.1, dtype=np.float64)
    hi = np.full_like(obs, 40.0, dtype=np.float64)
    for _ in range(iterations):
        mid = 0.5 * (lo + hi)
        pred = cmod5n_forward(mid, phi_deg, theta_deg)
        lo = np.where(pred < obs, mid, lo)
        hi = np.where(pred >= obs, mid, hi)
    return 0.5 * (lo + hi)


@dataclass
class OCNWindSlice:
    product_name: str
    lon: np.ndarray
    lat: np.ndarray
    wind_speed: np.ndarray
    wind_dir: np.ndarray
    mask: np.ndarray
    ecmwf_speed: np.ndarray | None = None
    ecmwf_dir: np.ndarray | None = None

    def sample(self, target_lon: float, target_lat: float, max_deg: float = 0.25) -> tuple[float, dict[str, float | None]] | None:
        d2 = (self.lon - target_lon) ** 2 + (self.lat - target_lat) ** 2
        valid = np.isfinite(self.wind_speed) & (self.wind_speed >= 0.0) & (self.wind_speed < 60.0) & (self.mask == 0)
        if not np.any(valid):
            valid = np.isfinite(self.wind_speed) & (self.wind_speed >= 0.0) & (self.wind_speed < 60.0)
        if not np.any(valid):
            return None
        d2_masked = np.where(valid, d2, np.inf)
        idx = np.unravel_index(int(np.argmin(d2_masked)), d2_masked.shape)
        best_d2 = float(d2_masked[idx])
        if best_d2 > max_deg * max_deg:
            return None
        out: dict[str, float | None] = {
            "ocn_wind_ms": float(self.wind_speed[idx]),
            "ocn_dir_deg": float(self.wind_dir[idx]) if np.isfinite(self.wind_dir[idx]) else None,
        }

        return best_d2, out


@dataclass
class OCNWindGrid:
    slices: list[OCNWindSlice]

    @property
    def product_name(self) -> str:
        return ", ".join(s.product_name for s in self.slices)

    def sample(self, target_lon: float, target_lat: float, max_deg: float = 0.25) -> dict[str, float | None]:
        best_d2 = float("inf")
        best_res: dict[str, float | None] | None = None
        for sl in self.slices:
            hit = sl.sample(target_lon, target_lat, max_deg=max_deg)
            if hit is not None and hit[0] < best_d2:
                best_d2 = hit[0]
                best_res = hit[1]
        return best_res or {"ocn_wind_ms": None, "ocn_dir_deg": None}


@dataclass
class WindAssessment:
    source: str
    wind_speed_ms: float | None
    wind_dir_deg: float | None = None
    cmod5n_wind_ms: float | None = None
    cmod5n_range_ms: tuple[float, float] | None = None
    ocn_wind_ms: float | None = None
    era5_wind_ms: float | None = None
    cmems_wind_ms: float | None = None
    dark_ocean_fraction: float = 0.0
    low_wind_risk: bool = False
    high_wind_risk: bool = False
    note: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "wind_speed_ms": round(self.wind_speed_ms, 2) if self.wind_speed_ms is not None else None,
            "wind_dir_deg": round(self.wind_dir_deg, 1) if self.wind_dir_deg is not None else None,
            "cmod5n_wind_ms": round(self.cmod5n_wind_ms, 2) if self.cmod5n_wind_ms is not None else None,
            "cmod5n_range_ms": [round(x, 2) for x in self.cmod5n_range_ms] if self.cmod5n_range_ms else None,
            "ocn_wind_ms": round(self.ocn_wind_ms, 2) if self.ocn_wind_ms is not None else None,
            "era5_wind_ms": round(self.era5_wind_ms, 2) if self.era5_wind_ms is not None else None,
            "cmems_wind_ms": round(self.cmems_wind_ms, 2) if self.cmems_wind_ms is not None else None,
            "dark_ocean_fraction": round(self.dark_ocean_fraction, 4),
            "low_wind_risk": self.low_wind_risk,
            "high_wind_risk": self.high_wind_risk,
            "note": self.note,
        }


def _get_cdse_bearer_token() -> str | None:
    user = (os.getenv("CDSE_USER") or "").strip()
    pw = (os.getenv("CDSE_PASSWORD") or "").strip()
    if user and pw:
        r = requests.post(
            CDSE_TOKEN_URL,
            data={"client_id": "cdse-public", "username": user, "password": pw, "grant_type": "password"},
            timeout=25,
        )
        if r.ok:
            return r.json().get("access_token")
    cid = (os.getenv("OPENEO_CLIENT_ID") or "").strip()
    csec = (os.getenv("OPENEO_CLIENT_SECRET") or "").strip()
    if cid and csec:
        r = requests.post(
            CDSE_TOKEN_URL,
            data={"client_id": cid, "client_secret": csec, "grant_type": "client_credentials"},
            timeout=25,
        )
        if r.ok:
            return r.json().get("access_token")
    return None


def fetch_s1_ocn_wind_grid(
    bbox: tuple[float, float, float, float],
    acq_time_utc: datetime,
    cache_dir: Path | None = None,
) -> OCNWindGrid | None:
    """Query CDSE OData for Sentinel-1 IW_OCN__2S near acq_time_utc and read OWI NetCDF (~14 MB)."""
    try:
        token = _get_cdse_bearer_token()
        if not token:
            return None
        minx, miny, maxx, maxy = bbox
        poly = f"POLYGON(({minx} {miny}, {maxx} {miny}, {maxx} {maxy}, {minx} {maxy}, {minx} {miny}))"
        t0 = (acq_time_utc - timedelta(minutes=25)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        t1 = (acq_time_utc + timedelta(minutes=25)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.999Z")
        flt = (
            "Collection/Name eq 'SENTINEL-1' "
            "and Attributes/OData.CSC.StringAttribute/any(att:att/Name eq 'productType' and att/Value eq 'OCN') "
            "and Attributes/OData.CSC.StringAttribute/any(att:att/Name eq 'operationalMode' and att/Value eq 'IW') "
            f"and ContentDate/Start ge {t0} and ContentDate/Start le {t1} "
            f"and OData.CSC.Intersects(area=geography'SRID=4326;{poly}')"
        )
        ro = requests.get(
            CDSE_ODATA_URL,
            params={"$filter": flt, "$top": "5"},
            timeout=25,
        )
        ro.raise_for_status()
        items = ro.json().get("value") or []
        if not items:
            return None

        # Merge/take first matching OCN product's merged -ocn-vv-*.nc node
        import netCDF4

        collected_slices: list[OCNWindSlice] = []
        for item in items:
            pid = item["Id"]
            pname = item["Name"]
            rn = requests.get(
                f"{CDSE_ODATA_URL}({pid})/Nodes({pname})/Nodes(measurement)/Nodes",
                timeout=20,
            )
            if not rn.ok:
                continue
            nodes = rn.json().get("result") or []
            ocn_nc = next((n["Name"] for n in nodes if "-ocn-" in n["Name"].lower() and n["Name"].endswith(".nc")), None)
            if not ocn_nc:
                continue

            if cache_dir:
                cache_dir.mkdir(parents=True, exist_ok=True)
                nc_path = cache_dir / ocn_nc
            else:
                tmp = tempfile.NamedTemporaryFile(suffix=".nc", delete=False)
                nc_path = Path(tmp.name)
                tmp.close()

            if not nc_path.exists() or nc_path.stat().st_size == 0:
                dl_url = f"{CDSE_ZIPPER_URL}({pid})/Nodes({pname})/Nodes(measurement)/Nodes({ocn_nc})/$value"
                with requests.get(dl_url, headers={"Authorization": f"Bearer {token}"}, stream=True, timeout=60) as r:
                    r.raise_for_status()
                    with open(nc_path, "wb") as f:
                        for chunk in r.iter_content(256 * 1024):
                            f.write(chunk)

            with netCDF4.Dataset(nc_path) as ds:
                if "owiWindSpeed" not in ds.variables:
                    continue
                ws = np.ma.filled(ds.variables["owiWindSpeed"][:], np.nan).astype(np.float32)
                wd = np.ma.filled(ds.variables["owiWindDirection"][:], np.nan).astype(np.float32)
                lon = np.ma.filled(ds.variables["owiLon"][:], np.nan).astype(np.float32)
                lat = np.ma.filled(ds.variables["owiLat"][:], np.nan).astype(np.float32)
                msk = np.ma.filled(ds.variables["owiMask"][:], 1).astype(np.int16)
                ew_s = np.ma.filled(ds.variables["oswEcmwfWindSpeed"][:], np.nan).astype(np.float32) if "oswEcmwfWindSpeed" in ds.variables else None
                ew_d = np.ma.filled(ds.variables["oswEcmwfWindDirection"][:], np.nan).astype(np.float32) if "oswEcmwfWindDirection" in ds.variables else None
                collected_slices.append(
                    OCNWindSlice(
                        product_name=pname,
                        lon=lon,
                        lat=lat,
                        wind_speed=ws,
                        wind_dir=wd,
                        mask=msk,
                        ecmwf_speed=ew_s,
                        ecmwf_dir=ew_d,
                    )
                )
        if collected_slices:
            return OCNWindGrid(slices=collected_slices)
    except Exception:
        return None
    return None


def fetch_era5_wind(lon: float, lat: float, acq_time_utc: datetime) -> tuple[float | None, float | None]:
    """Optional ERA5 10 m wind (speed m/s, meteorological direction deg) via cdsapi."""
    key = (os.getenv("CDSAPI_KEY") or "").strip()
    if not key:
        return None, None
    age_days = (datetime.now(timezone.utc) - acq_time_utc).total_seconds() / 86400.0
    if age_days < 5.0:
        return None, None
    try:
        import cdsapi
        import netCDF4

        url = (os.getenv("CDSAPI_URL") or "https://cds.climate.copernicus.eu/api").strip()
        client = cdsapi.Client(url=url, key=key, quiet=True)
        hour_str = f"{acq_time_utc.hour:02d}:00"
        with tempfile.NamedTemporaryFile(suffix=".nc") as tmp:
            client.retrieve(
                "reanalysis-era5-single-levels",
                {
                    "product_type": ["reanalysis"],
                    "variable": ["10m_u_component_of_wind", "10m_v_component_of_wind"],
                    "year": [acq_time_utc.strftime("%Y")],
                    "month": [acq_time_utc.strftime("%m")],
                    "day": [acq_time_utc.strftime("%d")],
                    "time": [hour_str],
                    "area": [lat + 0.3, lon - 0.3, lat - 0.3, lon + 0.3],
                    "data_format": "netcdf",
                },
                tmp.name,
            )
            with netCDF4.Dataset(tmp.name) as ds:
                u = float(np.nanmean(ds.variables["u10"][:]))
                v = float(np.nanmean(ds.variables["v10"][:]))
                spd = math.hypot(u, v)
                # Meteorological direction (from which wind blows): 270 - atan2(v, u)
                wdir = (270.0 - math.degrees(math.atan2(v, u))) % 360.0
                return spd, wdir
    except Exception:
        return None, None


def fetch_cmems_wind(lon: float, lat: float, acq_time_utc: datetime) -> tuple[float | None, float | None]:
    """Optional Copernicus Marine NRT/MY ocean wind via copernicusmarine toolbox."""
    user = (os.getenv("CMEMS_USERNAME") or "").strip()
    pw = (os.getenv("CMEMS_PASSWORD") or "").strip()
    if not (user and pw):
        return None, None
    try:
        import copernicusmarine

        t0 = (acq_time_utc - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")
        t1 = (acq_time_utc + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")
        ds = copernicusmarine.open_dataset(
            dataset_id="cmems_obs-wind_glo_phy_nrt_l4_0.125deg_PT1H",
            username=user,
            password=pw,
            minimum_longitude=lon - 0.25,
            maximum_longitude=lon + 0.25,
            minimum_latitude=lat - 0.25,
            maximum_latitude=lat + 0.25,
            start_datetime=t0,
            end_datetime=t1,
            variables=["eastward_wind", "northward_wind"],
        )
        u = float(ds["eastward_wind"].mean().values)
        v = float(ds["northward_wind"].mean().values)
        if not (math.isfinite(u) and math.isfinite(v)):
            return None, None
        spd = math.hypot(u, v)
        wdir = (270.0 - math.degrees(math.atan2(v, u))) % 360.0
        return spd, wdir
    except Exception:
        return None, None


def assess_wind_context(
    vv_db: np.ndarray,
    ocean_mask: np.ndarray,
    center_lon: float,
    center_lat: float,
    acq_time_utc: datetime,
    incidence_deg: np.ndarray | None = None,
    ocn_grid: OCNWindGrid | None = None,
    low_wind_ocean_dark_frac: float = 0.35,
    orbit_direction: str = "DESCENDING",
) -> WindAssessment:
    """Scene-level ocean wind assessment combining OCN, ERA5/CMEMS, CMOD5.n, and VV stats."""
    valid = ocean_mask & np.isfinite(vv_db) & (vv_db > -38.0) & (vv_db < -3.0)
    if not np.any(valid):
        return WindAssessment(source="none", wind_speed_ms=None, note="No valid ocean pixels.")

    vals = vv_db[valid]
    dark_frac = float(np.mean(vals < -21.0))
    med_vv_db = float(np.median(vals))
    med_sigma0 = 10.0 ** (med_vv_db / 10.0)

    med_inc = 38.0
    if incidence_deg is not None:
        iv = valid & np.isfinite(incidence_deg) & (incidence_deg > 15.0) & (incidence_deg < 55.0)
        if np.any(iv):
            med_inc = float(np.median(incidence_deg[iv]))

    ocn_ws: float | None = None
    ocn_wd: float | None = None
    if ocn_grid is not None:
        s = ocn_grid.sample(center_lon, center_lat)
        ocn_ws = s.get("ocn_wind_ms")
        ocn_wd = s.get("ocn_dir_deg")

    era5_ws, era5_wd = fetch_era5_wind(center_lon, center_lat, acq_time_utc)
    cmems_ws, cmems_wd = fetch_cmems_wind(center_lon, center_lat, acq_time_utc)

    # Approximate Sentinel-1 right-looking range azimuth: ~100 deg for DESC, ~80 deg for ASC
    look_az = 100.0 if orbit_direction.upper().startswith("DES") else 80.0
    best_dir = era5_wd or cmems_wd or ocn_wd

    if best_dir is not None:
        phi = (best_dir - look_az) % 360.0
        cmod_ws = float(cmod5n_inverse(med_sigma0, phi, med_inc))
        cmod_range = (cmod_ws, cmod_ws)
    else:
        w_up = float(cmod5n_inverse(med_sigma0, 0.0, med_inc))
        w_45 = float(cmod5n_inverse(med_sigma0, 45.0, med_inc))
        w_cross = float(cmod5n_inverse(med_sigma0, 90.0, med_inc))
        cmod_ws = w_45
        cmod_range = (min(w_up, w_cross), max(w_up, w_cross))

    chosen_ws = ocn_ws if ocn_ws is not None else (era5_ws or cmems_ws or cmod_ws)
    src = (
        "s1_ocn_owi" if ocn_ws is not None
        else ("era5+cmod5n" if era5_ws is not None
              else ("cmems+cmod5n" if cmems_ws is not None else "cmod5n_sar"))
    )
    low_risk = (chosen_ws < 3.0) or (dark_frac >= low_wind_ocean_dark_frac)
    high_risk = chosen_ws > 10.5

    notes = [f"Wind ({src}): {chosen_ws:.1f} m/s (CMOD5.n ~{cmod_ws:.1f} m/s @ {med_inc:.1f}°)"]
    if low_risk:
        notes.append("LOW WIND (<3 m/s): high calm-sea look-alike risk.")
    elif high_risk:
        notes.append("HIGH WIND (>10.5 m/s): wave dispersion / clutter may fragment or mask slicks.")

    return WindAssessment(
        source=src,
        wind_speed_ms=chosen_ws,
        wind_dir_deg=best_dir,
        cmod5n_wind_ms=cmod_ws,
        cmod5n_range_ms=cmod_range,
        ocn_wind_ms=ocn_ws,
        era5_wind_ms=era5_ws,
        cmems_wind_ms=cmems_ws,
        dark_ocean_fraction=dark_frac,
        low_wind_risk=low_risk,
        high_wind_risk=high_risk,
        note=" ".join(notes),
    )


def assess_slick_wind(
    slick_lon: float,
    slick_lat: float,
    bg_1km_vv_db: float,
    incidence_deg: float | None,
    scene_wind: WindAssessment,
    ocn_grid: OCNWindGrid | None = None,
    orbit_direction: str = "DESCENDING",
    low_thresh_ms: float = 3.0,
    high_thresh_ms: float = 10.5,
) -> WindAssessment:
    """Compute per-slick local ~1 km wind assessment via OCN + CMOD5.n + ERA5/CMEMS."""
    inc = incidence_deg if incidence_deg is not None else 38.0
    sigma0 = 10.0 ** (bg_1km_vv_db / 10.0)
    look_az = 100.0 if orbit_direction.upper().startswith("DES") else 80.0

    ocn_ws = scene_wind.ocn_wind_ms
    wdir = scene_wind.wind_dir_deg
    if ocn_grid is not None:
        s = ocn_grid.sample(slick_lon, slick_lat)
        if s.get("ocn_wind_ms") is not None:
            ocn_ws = s["ocn_wind_ms"]
        if s.get("ocn_dir_deg") is not None:
            wdir = s["ocn_dir_deg"]

    if wdir is not None:
        phi = (wdir - look_az) % 360.0
        cmod_ws = float(cmod5n_inverse(sigma0, phi, inc))
        cmod_range = (cmod_ws, cmod_ws)
    else:
        w0 = float(cmod5n_inverse(sigma0, 0.0, inc))
        w45 = float(cmod5n_inverse(sigma0, 45.0, inc))
        w90 = float(cmod5n_inverse(sigma0, 90.0, inc))
        cmod_ws = w45
        cmod_range = (min(w0, w90), max(w0, w90))

    chosen_ws = ocn_ws if ocn_ws is not None else cmod_ws
    src = "s1_ocn_owi" if ocn_ws is not None else ("cmod5n_with_dir" if wdir is not None else "cmod5n_sar_1km")
    low_risk = chosen_ws < low_thresh_ms
    high_risk = chosen_ws > high_thresh_ms

    return WindAssessment(
        source=src,
        wind_speed_ms=chosen_ws,
        wind_dir_deg=wdir,
        cmod5n_wind_ms=cmod_ws,
        cmod5n_range_ms=cmod_range,
        ocn_wind_ms=ocn_ws,
        era5_wind_ms=scene_wind.era5_wind_ms,
        cmems_wind_ms=scene_wind.cmems_wind_ms,
        dark_ocean_fraction=scene_wind.dark_ocean_fraction,
        low_wind_risk=low_risk,
        high_wind_risk=high_risk,
        note=(
            f"Local 1 km wind {chosen_ws:.1f} m/s ({src}); "
            + ("<3 m/s low-wind look-alike penalty" if low_risk else (">10.5 m/s high-wind dispersion risk" if high_risk else "favorable 3–10.5 m/s"))
        ),
    )
