"""Optical & chlorophyll look-alike checks via CDSE openEO (Sentinel-3 OLCI L2 & Sentinel-2 L2A)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from pyproj import CRS, Transformer
from rasterio.features import rasterize
from shapely.geometry import shape
from shapely.ops import transform as shapely_transform

from .openeo_client import fetch_olci_l2_subset, fetch_s2_l2a_subset

# Standard ESA OLCI Level-2 WQSF / FLAGS bits to mask out (land, clouds, invalid, failed NN)
_OLCI_MASK_BITS = (0, 2, 3, 4, 19, 23, 24)  # INVALID, LAND, CLOUD, SNOW_ICE, OCNN_FAIL, CLOUD_AMBIGUOUS, CLOUD_MARGIN
_OLCI_MASK_BITMASK = sum(1 << b for b in _OLCI_MASK_BITS)


@dataclass
class OpticalAssessment:
    olci_status: str  # ok | cloudy | skipped | error
    olci_chl_mg_m3: float | None
    olci_clear_fraction: float | None
    bloom_risk: bool
    s2_status: str  # confirmed_sheen | clear_no_sheen | cloudy | skipped | error
    s2_clear_water_fraction: float | None
    s2_glint_contrast: float | None
    credits_est: float
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "olci_status": self.olci_status,
            "olci_chl_mg_m3": round(self.olci_chl_mg_m3, 2) if self.olci_chl_mg_m3 is not None else None,
            "olci_clear_fraction": round(self.olci_clear_fraction, 3) if self.olci_clear_fraction is not None else None,
            "bloom_risk": self.bloom_risk,
            "s2_status": self.s2_status,
            "s2_clear_water_fraction": round(self.s2_clear_water_fraction, 3) if self.s2_clear_water_fraction is not None else None,
            "s2_glint_contrast": round(self.s2_glint_contrast, 4) if self.s2_glint_contrast is not None else None,
            "credits_est": round(self.credits_est, 2),
            "note": self.note,
        }


def analyze_olci_geotiff(
    tif_path: Path,
    slick_geom_wgs84: dict[str, Any] | None = None,
    bloom_threshold_mg_m3: float = 3.0,
) -> tuple[str, float | None, float | None, bool]:
    """Read OLCI L2 GeoTIFF (CHL_NN, CHL_OC4ME, FLAGS) and return (status, chl_mg_m3, clear_frac, bloom_risk)."""
    with rasterio.open(tif_path) as src:
        arr = src.read()
        descs = [str(d or "").upper() for d in (src.descriptions or ())]
        transform = src.transform
        crs = src.crs

    idx_nn = next((i for i, d in enumerate(descs) if "CHL_NN" in d), 0)
    idx_oc = next((i for i, d in enumerate(descs) if "CHL_OC4ME" in d), min(1, arr.shape[0] - 1))
    idx_fl = next((i for i, d in enumerate(descs) if "FLAG" in d or "WQSF" in d), arr.shape[0] - 1)

    chl_log = arr[idx_nn].astype(np.float32)
    if np.all(~np.isfinite(chl_log)) and idx_oc != idx_nn:
        chl_log = arr[idx_oc].astype(np.float32)
    flags = np.nan_to_num(arr[idx_fl], nan=1.0).astype(np.uint64)

    clear = (flags & _OLCI_MASK_BITMASK) == 0
    valid = clear & np.isfinite(chl_log) & (chl_log > -4.0) & (chl_log < 3.5)

    roi_mask = np.ones(chl_log.shape, dtype=bool)
    if slick_geom_wgs84 and crs is not None:
        try:
            to_grid = Transformer.from_crs(CRS.from_epsg(4326), CRS.from_user_input(crs), always_xy=True)
            g = shapely_transform(to_grid.transform, shape(slick_geom_wgs84)).buffer(0.015 if CRS.from_user_input(crs).is_geographic else 1500.0)
            roi_mask = rasterize([(g, 1)], out_shape=chl_log.shape, transform=transform, fill=0, dtype=np.uint8) == 1
            if not np.any(roi_mask):
                roi_mask = np.ones(chl_log.shape, dtype=bool)
        except Exception:
            pass

    clear_frac = float(np.mean(valid & roi_mask)) / max(float(np.mean(roi_mask)), 1e-6)
    vals = chl_log[valid & roi_mask]
    if vals.size == 0:
        return "cloudy", None, clear_frac, False

    chl_mg = float(np.nanmedian(np.power(10.0, vals)))
    return "ok", chl_mg, min(1.0, clear_frac), (chl_mg >= bloom_threshold_mg_m3)


def analyze_s2_geotiff(
    tif_path: Path,
    slick_geom_wgs84: dict[str, Any],
) -> tuple[str, float | None, float | None]:
    """Read S2 L2A GeoTIFF (SCL, B02, B03, B04, B08, B11) and check optical sheen/glint contrast."""
    with rasterio.open(tif_path) as src:
        arr = src.read().astype(np.float32)
        descs = [str(d or "").upper() for d in (src.descriptions or ())]
        transform = src.transform
        crs = src.crs

    idx_scl = next((i for i, d in enumerate(descs) if "SCL" in d), 0)
    idx_b02 = next((i for i, d in enumerate(descs) if "B02" in d), 1)
    idx_b08 = next((i for i, d in enumerate(descs) if "B08" in d), min(4, arr.shape[0] - 1))

    scl = arr[idx_scl]
    # SCL == 6 is water; 4,5,6,7 are cloud-free non-snow pixels
    water = (scl == 6)
    clear_frac = float(np.mean(water))
    if clear_frac < 0.25 or np.sum(water) < 50:
        return "cloudy", clear_frac, None

    to_grid = Transformer.from_crs(CRS.from_epsg(4326), CRS.from_user_input(crs), always_xy=True)
    g = shapely_transform(to_grid.transform, shape(slick_geom_wgs84))
    in_mask = rasterize([(g, 1)], out_shape=scl.shape, transform=transform, fill=0, dtype=np.uint8) == 1

    b02 = arr[idx_b02] / 10000.0
    b08 = arr[idx_b08] / 10000.0
    in_water = in_mask & water & np.isfinite(b08) & np.isfinite(b02)
    out_water = (~in_mask) & water & np.isfinite(b08) & np.isfinite(b02)
    if np.sum(in_water) < 10 or np.sum(out_water) < 25:
        return "cloudy", clear_frac, None

    # Optical oil/glint signature: measurable B08/B02 reflectance contrast (positive sun glint or dark thick crude)
    contrast_b08 = abs(float(np.nanmedian(b08[in_water]) - np.nanmedian(b08[out_water])))
    contrast_b02 = abs(float(np.nanmedian(b02[in_water]) - np.nanmedian(b02[out_water])))
    glint_contrast = max(contrast_b08, contrast_b02)
    status = "confirmed_sheen" if glint_contrast >= 0.012 else "clear_no_sheen"
    return status, clear_frac, glint_contrast


def assess_optical_lookalikes(
    connection: Any | None,
    slick_geom_wgs84: dict[str, Any],
    acq_time_utc: datetime,
    out_dir: Path,
    tag: str,
    enable_olci: bool = True,
    enable_s2: bool = True,
    bloom_threshold_mg_m3: float = 3.0,
) -> OpticalAssessment:
    """Query targeted OLCI L2 / S2 L2A subsets over a candidate slick bbox (0 work if connection is None)."""
    if connection is None or (not enable_olci and not enable_s2):
        return OpticalAssessment(
            olci_status="skipped",
            olci_chl_mg_m3=None,
            olci_clear_fraction=None,
            bloom_risk=False,
            s2_status="skipped",
            s2_clear_water_fraction=None,
            s2_glint_contrast=None,
            credits_est=0.0,
            note="Optical/chlorophyll check skipped (offline/disabled).",
        )

    geom = shape(slick_geom_wgs84)
    w, s, e, n = geom.bounds
    pad = 0.03
    bbox = (w - pad, s - pad, e + pad, n + pad)

    olci_status, chl_val, olci_clear, bloom = "skipped", None, None, False
    s2_status, s2_clear, s2_contrast = "skipped", None, None
    credits = 0.0

    if enable_olci:
        try:
            tif, cr = fetch_olci_l2_subset(connection, bbox, acq_time_utc, out_dir, tag=tag)
            credits += cr if cr is not None else 2.5
            if tif and tif.exists():
                olci_status, chl_val, olci_clear, bloom = analyze_olci_geotiff(
                    tif, slick_geom_wgs84, bloom_threshold_mg_m3=bloom_threshold_mg_m3
                )
            else:
                olci_status = "error"
        except Exception:
            olci_status = "error"

    if enable_s2:
        try:
            tif, cr = fetch_s2_l2a_subset(connection, bbox, acq_time_utc, out_dir, tag=tag)
            credits += cr if cr is not None else 2.5
            if tif and tif.exists():
                s2_status, s2_clear, s2_contrast = analyze_s2_geotiff(tif, slick_geom_wgs84)
            else:
                s2_status = "error"
        except Exception:
            s2_status = "error"

    notes = []
    if olci_status == "ok" and chl_val is not None:
        notes.append(f"OLCI Chl-a {chl_val:.2f} mg/m³ ({'bloom risk' if bloom else 'normal'})")
    else:
        notes.append(f"OLCI {olci_status}")
    if s2_status in {"confirmed_sheen", "clear_no_sheen"} and s2_contrast is not None:
        notes.append(f"S2 {s2_status} (dR={s2_contrast:.3f})")
    else:
        notes.append(f"S2 {s2_status}")

    return OpticalAssessment(
        olci_status=olci_status,
        olci_chl_mg_m3=chl_val,
        olci_clear_fraction=olci_clear,
        bloom_risk=bloom,
        s2_status=s2_status,
        s2_clear_water_fraction=s2_clear,
        s2_glint_contrast=s2_contrast,
        credits_est=credits,
        note="; ".join(notes),
    )
