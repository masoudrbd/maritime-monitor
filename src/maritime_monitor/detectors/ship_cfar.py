"""2D annulus CFAR vessel detector on Sentinel-1 VV/VH ocean pixels."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from affine import Affine
from pyproj import CRS, Transformer
from scipy import ndimage

from ..config import ShipCFARConfig


@dataclass
class ShipDetection:
    detection_id: str
    lon: float
    lat: float
    estimated_length_m: float
    estimated_width_m: float
    heading_deg: float  # 0..180 deg axis orientation (bow/stern ambiguous in static SAR)
    pixel_count: int
    peak_vv_db: float
    peak_vh_db: float | None
    snr_db: float
    trigger_band: str  # VH | VV | VV+VH
    ais_status: str = "unverified"
    matched_mmsi: str | None = None
    matched_ship_name: str | None = None
    matched_sog_kn: float | None = None
    matched_dist_m: float | None = None

    def to_geojson_feature(self) -> dict[str, Any]:
        return {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [round(self.lon, 6), round(self.lat, 6)],
            },
            "properties": {
                "feature_type": "vessel_detection",
                "detection_id": self.detection_id,
                "lon": round(self.lon, 6),
                "lat": round(self.lat, 6),
                "estimated_length_m": round(self.estimated_length_m, 1),
                "estimated_width_m": round(self.estimated_width_m, 1),
                "heading_deg_180": round(self.heading_deg, 1),
                "pixel_count": self.pixel_count,
                "peak_vv_db": round(self.peak_vv_db, 2),
                "peak_vh_db": round(self.peak_vh_db, 2) if self.peak_vh_db is not None else None,
                "snr_db": round(self.snr_db, 2),
                "trigger_band": self.trigger_band,
                "ais_status": self.ais_status,
                "matched_mmsi": self.matched_mmsi,
                "matched_ship_name": self.matched_ship_name,
                "matched_sog_kn": self.matched_sog_kn,
                "matched_dist_m": round(self.matched_dist_m, 1) if self.matched_dist_m is not None else None,
            },
        }


def _annulus_stats(
    band_db: np.ndarray,
    bg_mask: np.ndarray,
    guard_px: int,
    outer_px: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute local annulus (outer box minus guard box) mean and std over bg_mask pixels."""
    w_outer = 2 * outer_px + 1
    w_guard = 2 * guard_px + 1
    area_outer = float(w_outer * w_outer)
    area_guard = float(w_guard * w_guard)

    val = np.where(bg_mask, band_db, 0.0).astype(np.float64)
    val2 = val * val
    m = bg_mask.astype(np.float64)

    sum_out = ndimage.uniform_filter(val, size=w_outer, mode="nearest") * area_outer
    sum_grd = ndimage.uniform_filter(val, size=w_guard, mode="nearest") * area_guard
    sum2_out = ndimage.uniform_filter(val2, size=w_outer, mode="nearest") * area_outer
    sum2_grd = ndimage.uniform_filter(val2, size=w_guard, mode="nearest") * area_guard
    cnt_out = ndimage.uniform_filter(m, size=w_outer, mode="nearest") * area_outer
    cnt_grd = ndimage.uniform_filter(m, size=w_guard, mode="nearest") * area_guard

    cnt = cnt_out - cnt_grd
    s1 = sum_out - sum_grd
    s2 = sum2_out - sum2_grd

    mean = np.full(band_db.shape, np.nan, dtype=np.float32)
    std = np.full(band_db.shape, np.nan, dtype=np.float32)

    ok = cnt >= 25.0
    mu = np.zeros_like(cnt)
    mu[ok] = s1[ok] / cnt[ok]
    var = np.zeros_like(cnt)
    var[ok] = np.maximum((s2[ok] / cnt[ok]) - mu[ok] * mu[ok], 0.0)

    mean[ok] = mu[ok].astype(np.float32)
    std[ok] = np.sqrt(var[ok]).astype(np.float32)
    return mean, std


def _estimate_dimensions(
    ys: np.ndarray,
    xs: np.ndarray,
    weights: np.ndarray,
    pixel_size_m: float,
) -> tuple[float, float, float]:
    """Weighted PCA to estimate vessel length, width (m), and 180-deg heading."""
    w = np.maximum(weights, 1e-3)
    w = w / w.sum()
    mx = float(np.sum(xs * w))
    my = float(np.sum(ys * w))

    if len(xs) < 2:
        return pixel_size_m, pixel_size_m, 0.0

    dx = (xs - mx) * pixel_size_m
    dy = (ys - my) * pixel_size_m
    cxx = float(np.sum(w * dx * dx))
    cyy = float(np.sum(w * dy * dy))
    cxy = float(np.sum(w * dx * dy))

    cov = np.array([[cxx, cxy], [cxy, cyy]], dtype=np.float64)
    eigvals, eigvecs = np.linalg.eigh(cov)
    idx_max = int(np.argmax(eigvals))
    idx_min = 1 - idx_max

    # Project pixel centres onto major and minor axes and add 1 pixel extent
    vx, vy = eigvecs[:, idx_max]
    ux, uy = eigvecs[:, idx_min]
    proj_maj = dx * vx + dy * vy
    proj_min = dx * ux + dy * uy
    length_m = max(pixel_size_m, float(proj_maj.max() - proj_maj.min()) + pixel_size_m)
    width_m = max(pixel_size_m, float(proj_min.max() - proj_min.min()) + pixel_size_m)

    # Heading clockwise from North (note image y increases downward, map y increases upward)
    # Using pixel coords where row increases southward -> North vector is (vx, -vy)
    angle_rad = math.atan2(vx, -vy)
    heading_deg = (math.degrees(angle_rad) % 180.0)
    return length_m, width_m, heading_deg


def detect_ships_cfar(
    vv_db: np.ndarray,
    ocean_mask: np.ndarray,
    transform: Affine,
    crs: CRS | str,
    pixel_size_m: float,
    cfg: ShipCFARConfig | None = None,
    vh_db: np.ndarray | None = None,
    pass_id: str = "pass",
) -> list[ShipDetection]:
    """Detect vessel targets in ocean pixels via 2D censored annulus CFAR."""
    cfg = cfg or ShipCFARConfig()
    valid_vv = ocean_mask & np.isfinite(vv_db) & (vv_db > -38.0)
    if not np.any(valid_vv):
        return []

    guard_px = max(2, int(round(cfg.guard_radius_m / pixel_size_m)))
    outer_px = max(guard_px + 4, int(round(cfg.bg_outer_radius_m / pixel_size_m)))

    # Censored background: exclude obvious bright ship/platform peaks from clutter estimate
    bg_vv_mask = valid_vv & (vv_db < cfg.min_vv_db)
    mu_vv, sd_vv = _annulus_stats(vv_db, bg_vv_mask, guard_px, outer_px)
    sd_vv = np.maximum(sd_vv, 1.0)
    z_vv = (vv_db - mu_vv) / sd_vv
    hit_vv = valid_vv & np.isfinite(z_vv) & (z_vv >= cfg.k_vv) & (vv_db >= cfg.min_vv_db)

    hit_vh = np.zeros_like(hit_vv)
    has_vh = vh_db is not None and np.any(np.isfinite(vh_db))
    if has_vh and vh_db is not None:
        valid_vh = ocean_mask & np.isfinite(vh_db) & (vh_db > -42.0)
        bg_vh_mask = valid_vh & (vh_db < cfg.min_vh_db)
        mu_vh, sd_vh = _annulus_stats(vh_db, bg_vh_mask, guard_px, outer_px)
        sd_vh = np.maximum(sd_vh, 0.8)
        z_vh = (vh_db - mu_vh) / sd_vh
        hit_vh = valid_vh & np.isfinite(z_vh) & (z_vh >= cfg.k_vh) & (vh_db >= cfg.min_vh_db)

    hits = hit_vv | hit_vh
    if not np.any(hits):
        return []

    labeled, num_features = ndimage.label(hits, structure=np.ones((3, 3), dtype=int))
    if num_features == 0:
        return []

    counts = np.bincount(labeled.ravel())
    slices = ndimage.find_objects(labeled)

    crs_obj = CRS.from_user_input(crs)
    to_wgs = Transformer.from_crs(crs_obj, CRS.from_epsg(4326), always_xy=True)

    detections: list[ShipDetection] = []
    idx_out = 0

    for label_id in range(1, num_features + 1):
        npx = int(counts[label_id])
        if npx < cfg.min_pixels or npx > cfg.max_pixels:
            continue
        sl = slices[label_id - 1]
        if sl is None:
            continue

        sub_lbl = labeled[sl] == label_id
        ys_local, xs_local = np.nonzero(sub_lbl)
        ys = ys_local + sl[0].start
        xs = xs_local + sl[1].start

        vv_vals = vv_db[ys, xs]
        peak_vv = float(np.nanmax(vv_vals))
        trig_vv = bool(np.any(hit_vv[ys, xs]))
        trig_vh = bool(np.any(hit_vh[ys, xs])) if has_vh else False

        if has_vh and vh_db is not None:
            vh_vals = vh_db[ys, xs]
            peak_vh = float(np.nanmax(vh_vals)) if np.any(np.isfinite(vh_vals)) else None
            # Weight centroid/PCA by linear VH (cleaner than VV sea-clutter sidelobes)
            w_src = np.where(np.isfinite(vh_vals), vh_vals, vv_vals)
            snr_db = float(np.nanmax(vh_vals - mu_vh[ys, xs])) if trig_vh else float(np.nanmax(vv_vals - mu_vv[ys, xs]))
        else:
            peak_vh = None
            w_src = vv_vals
            snr_db = float(np.nanmax(vv_vals - mu_vv[ys, xs]))

        weights = np.power(10.0, np.clip(w_src, -35.0, 25.0) / 10.0)
        length_m, width_m, heading_deg = _estimate_dimensions(ys, xs, weights, pixel_size_m)
        if length_m < cfg.min_length_m or length_m > cfg.max_length_m:
            continue

        # Intensity-weighted centroid
        wn = weights / max(float(weights.sum()), 1e-12)
        cy = float(np.sum(ys * wn)) + 0.5
        cx = float(np.sum(xs * wn)) + 0.5
        map_x, map_y = transform * (cx, cy)
        lon, lat = to_wgs.transform(map_x, map_y)

        if trig_vv and trig_vh:
            trig = "VV+VH"
        elif trig_vh:
            trig = "VH"
        else:
            trig = "VV"

        idx_out += 1
        detections.append(
            ShipDetection(
                detection_id=f"{pass_id}_ship_{idx_out:04d}",
                lon=float(lon),
                lat=float(lat),
                estimated_length_m=length_m,
                estimated_width_m=width_m,
                heading_deg=heading_deg,
                pixel_count=npx,
                peak_vv_db=peak_vv,
                peak_vh_db=peak_vh,
                snr_db=snr_db,
                trigger_band=trig,
            )
        )

    detections.sort(key=lambda d: d.estimated_length_m, reverse=True)
    return detections
