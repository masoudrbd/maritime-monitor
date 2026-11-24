"""Adaptive dark-patch oil slick candidate detector with SAR look-alike features."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from affine import Affine
from pyproj import CRS, Transformer
from rasterio.features import shapes
from scipy import ndimage
from shapely.geometry import mapping, shape
from shapely.ops import transform as shapely_transform
from shapely.ops import unary_union

from ..config import OilSpillConfig


@dataclass
class OilSpillCandidate:
    detection_id: str
    lon: float
    lat: float
    area_km2: float
    perimeter_km: float
    major_axis_km: float
    minor_axis_km: float
    major_axis_deg_180: float
    elongation: float
    compactness: float
    filament_score: float
    mean_vv_db: float
    min_vv_db: float
    bg_vv_db: float
    bg_1km_vv_db: float
    contrast_db: float
    edge_sharpness_db_per_100m: float
    bright_rim_excess_db: float
    incidence_angle_deg: float | None
    mean_vh_db: float | None
    confidence_score: float
    confidence: str
    low_wind_caveat: bool
    caveat_note: str
    geometry_wgs84: dict[str, Any]
    enrichment: dict[str, Any] = field(default_factory=dict)
    score_breakdown: dict[str, Any] = field(default_factory=dict)
    local_wind_ms: float | None = None
    low_wind_unreliable: bool = False
    nearest_ship_km: float | None = None

    def to_geojson_feature(self) -> dict[str, Any]:
        props: dict[str, Any] = {
            "feature_type": "oil_spill_candidate",
            "detection_id": self.detection_id,
            "lon": round(self.lon, 6),
            "lat": round(self.lat, 6),
            "area_km2": round(self.area_km2, 3),
            "perimeter_km": round(self.perimeter_km, 3),
            "major_axis_km": round(self.major_axis_km, 3),
            "minor_axis_km": round(self.minor_axis_km, 3),
            "major_axis_deg_180": round(self.major_axis_deg_180, 1),
            "elongation": round(self.elongation, 2),
            "compactness": round(self.compactness, 3),
            "filament_score": round(self.filament_score, 3),
            "mean_vv_db": round(self.mean_vv_db, 2),
            "min_vv_db": round(self.min_vv_db, 2),
            "bg_vv_db": round(self.bg_vv_db, 2),
            "bg_1km_vv_db": round(self.bg_1km_vv_db, 2),
            "contrast_db": round(self.contrast_db, 2),
            "edge_sharpness_db_per_100m": round(self.edge_sharpness_db_per_100m, 2),
            "bright_rim_excess_db": round(self.bright_rim_excess_db, 2),
            "incidence_angle_deg": round(self.incidence_angle_deg, 2) if self.incidence_angle_deg is not None else None,
            "mean_vh_db": round(self.mean_vh_db, 2) if self.mean_vh_db is not None else None,
            "confidence_score": round(self.confidence_score, 3),
            "confidence": self.confidence,
            "low_wind_caveat": self.low_wind_caveat,
            "low_wind_unreliable": self.low_wind_unreliable,
            "local_wind_ms": round(self.local_wind_ms, 2) if self.local_wind_ms is not None else None,
            "nearest_ship_km": round(self.nearest_ship_km, 2) if self.nearest_ship_km is not None else None,
            "caveat_note": self.caveat_note,
        }
        if self.score_breakdown:
            props["score_breakdown"] = self.score_breakdown
        if self.enrichment:
            props["lookalike_factors"] = self.enrichment
        return {
            "type": "Feature",
            "geometry": self.geometry_wgs84,
            "properties": props,
        }


def _block_downsample_db(
    arr_db: np.ndarray,
    valid_mask: np.ndarray,
    factor: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Average sigma0 in linear power domain over factor x factor blocks."""
    if factor <= 1:
        return arr_db.copy(), valid_mask.copy()

    h, w = arr_db.shape
    h2 = (h // factor) * factor
    w2 = (w // factor) * factor
    sub_db = arr_db[:h2, :w2]
    sub_valid = valid_mask[:h2, :w2]

    lin = np.where(sub_valid, np.power(10.0, np.clip(sub_db, -45.0, 20.0) / 10.0), 0.0)
    lin_blk = lin.reshape(h2 // factor, factor, w2 // factor, factor).sum(axis=(1, 3))
    cnt_blk = sub_valid.reshape(h2 // factor, factor, w2 // factor, factor).sum(axis=(1, 3))

    out_valid = cnt_blk > 0
    out_db = np.full(lin_blk.shape, np.nan, dtype=np.float32)
    with np.errstate(divide="ignore", invalid="ignore"):
        mean_lin = np.where(out_valid, lin_blk / np.maximum(cnt_blk, 1), np.nan)
        out_db[out_valid] = 10.0 * np.log10(np.maximum(mean_lin[out_valid], 1e-6))
    return out_db, out_valid


def _block_downsample_linear_mean(
    arr: np.ndarray,
    valid_mask: np.ndarray,
    factor: int,
) -> np.ndarray:
    if factor <= 1:
        return arr.copy()
    h, w = arr.shape
    h2 = (h // factor) * factor
    w2 = (w // factor) * factor
    sub = np.where(valid_mask[:h2, :w2], arr[:h2, :w2], 0.0)
    cnt = valid_mask[:h2, :w2].reshape(h2 // factor, factor, w2 // factor, factor).sum(axis=(1, 3))
    sm = sub.reshape(h2 // factor, factor, w2 // factor, factor).sum(axis=(1, 3))
    out = np.full(sm.shape, np.nan, dtype=np.float32)
    ok = cnt > 0
    out[ok] = (sm[ok] / cnt[ok]).astype(np.float32)
    return out


def _normalized_uniform_mean(values: np.ndarray, mask: np.ndarray, size: int) -> np.ndarray:
    num = ndimage.uniform_filter(np.where(mask, values, 0.0).astype(np.float64), size=size, mode="nearest")
    den = ndimage.uniform_filter(mask.astype(np.float64), size=size, mode="nearest")
    out = np.full(values.shape, np.nan, dtype=np.float32)
    ok = den > 0.05
    out[ok] = (num[ok] / den[ok]).astype(np.float32)
    return out


def _pca_geometry_km(ys: np.ndarray, xs: np.ndarray, pixel_size_m: float) -> tuple[float, float, float, float]:
    """Return (major_km, minor_km, elongation, major_axis_deg_180)."""
    if len(xs) < 3:
        side_km = math.sqrt(len(xs)) * pixel_size_m / 1000.0
        return side_km, side_km, 1.0, 0.0
    dx = (xs - xs.mean()) * (pixel_size_m / 1000.0)
    dy = (ys - ys.mean()) * (pixel_size_m / 1000.0)
    cov = np.cov(np.vstack([dx, dy]))
    eigvals, eigvecs = np.linalg.eigh(cov)
    idx_max = int(np.argmax(eigvals))
    idx_min = 1 - idx_max
    major = max(pixel_size_m / 1000.0, 4.0 * math.sqrt(max(0.0, float(eigvals[idx_max]))))
    minor = max(pixel_size_m / 1000.0, 4.0 * math.sqrt(max(0.0, float(eigvals[idx_min]))))
    elong = major / max(minor, 1e-4)

    vx, vy = float(eigvecs[0, idx_max]), float(eigvecs[1, idx_max])
    heading_deg = math.degrees(math.atan2(vx, -vy)) % 180.0
    return major, minor, elong, heading_deg


def detect_oil_spills(
    vv_db: np.ndarray,
    ocean_mask: np.ndarray,
    transform: Affine,
    crs: CRS | str,
    pixel_size_m: float,
    cfg: OilSpillConfig | None = None,
    vh_db: np.ndarray | None = None,
    incidence_deg: np.ndarray | None = None,
    wind: Any | None = None,
    pass_id: str = "pass",
) -> list[OilSpillCandidate]:
    """Detect dark-slick oil spill candidates in ocean VV backscatter with look-alike SAR features."""
    cfg = cfg or OilSpillConfig()
    factor = max(1, int(cfg.downsample_factor))

    raw_valid = ocean_mask & np.isfinite(vv_db) & (vv_db > cfg.min_abs_vv_db)
    vv_ds, valid_ds = _block_downsample_db(vv_db, raw_valid, factor)
    eff_px_m = pixel_size_m * factor
    eff_transform = transform * Affine.scale(factor)

    vh_ds: np.ndarray | None = None
    if vh_db is not None:
        vh_valid = raw_valid & np.isfinite(vh_db) & (vh_db > -42.0)
        vh_ds, _ = _block_downsample_db(vh_db, vh_valid, factor)

    inc_ds: np.ndarray | None = None
    if incidence_deg is not None:
        inc_valid = raw_valid & np.isfinite(incidence_deg) & (incidence_deg > 10.0) & (incidence_deg < 65.0)
        inc_ds = _block_downsample_linear_mean(incidence_deg, inc_valid, factor)

    bg_valid = valid_ds & (vv_ds < -6.0)
    if not np.any(bg_valid):
        return []

    win_5km = max(15, int(round((cfg.bg_window_km * 1000.0) / eff_px_m)))
    if win_5km % 2 == 0:
        win_5km += 1
    bg_vv = _normalized_uniform_mean(vv_ds, bg_valid, size=win_5km)

    # Local 1 km background (excluding dark candidate cores later via bg_1km_valid)
    win_1km = max(7, int(round(1000.0 / eff_px_m)))
    if win_1km % 2 == 0:
        win_1km += 1

    cand = (
        valid_ds
        & np.isfinite(bg_vv)
        & (vv_ds <= cfg.max_abs_vv_db)
        & (vv_ds <= (bg_vv - cfg.delta_db))
    )
    if not np.any(cand):
        return []

    if cfg.morph_close_px > 0:
        struct = np.ones((3, 3), dtype=bool)
        cand = ndimage.binary_closing(cand, structure=struct, iterations=cfg.morph_close_px)
        cand &= valid_ds
    if cfg.morph_open_px > 0:
        struct = np.ones((3, 3), dtype=bool)
        cand = ndimage.binary_opening(cand, structure=struct, iterations=cfg.morph_open_px)

    # 1 km clean ocean background excluding candidate dark patches & bright targets
    clean_ocean = bg_valid & (~ndimage.binary_dilation(cand, iterations=2))
    bg_1km_vv = _normalized_uniform_mean(vv_ds, clean_ocean, size=win_1km)

    labeled, num_features = ndimage.label(cand, structure=np.ones((3, 3), dtype=int))
    if num_features == 0:
        return []

    px_area_km2 = (eff_px_m * eff_px_m) / 1e6
    min_px = max(4, int(math.ceil(cfg.min_area_km2 / px_area_km2)))
    max_px = int(math.floor(cfg.max_area_km2 / px_area_km2))

    crs_obj = CRS.from_user_input(crs)
    to_wgs = Transformer.from_crs(crs_obj, CRS.from_epsg(4326), always_xy=True)

    counts = np.bincount(labeled.ravel())
    slices = ndimage.find_objects(labeled)
    h_ds, w_ds = vv_ds.shape

    candidates: list[OilSpillCandidate] = []
    idx_out = 0
    low_wind_flag = bool(getattr(wind, "low_wind_risk", False)) if wind is not None else False

    rim_inner_px = max(1, int(round(160.0 / eff_px_m)))
    rim_outer_px = max(rim_inner_px + 3, int(round(680.0 / eff_px_m)))
    far_inner_px = max(rim_outer_px + 2, int(round(1200.0 / eff_px_m)))
    far_outer_px = max(far_inner_px + 4, int(round(2600.0 / eff_px_m)))
    pad_px = far_outer_px + 2

    for label_id in range(1, num_features + 1):
        npx = int(counts[label_id])
        if npx < min_px or npx > max_px:
            continue
        sl = slices[label_id - 1]
        if sl is None:
            continue

        # Padded slice for boundary edge sharpness & bright-rim gust-front analysis
        r0 = max(0, sl[0].start - pad_px)
        r1 = min(h_ds, sl[0].stop + pad_px)
        c0 = max(0, sl[1].start - pad_px)
        c1 = min(w_ds, sl[1].stop + pad_px)

        sub_lbl_full = labeled[r0:r1, c0:c1] == label_id
        sub_vv_full = vv_ds[r0:r1, c0:c1]
        sub_bg_full = bg_vv[r0:r1, c0:c1]
        sub_valid_full = valid_ds[r0:r1, c0:c1]

        sub_vv = sub_vv_full[sub_lbl_full]
        sub_bg = sub_bg_full[sub_lbl_full]
        mean_vv = float(np.nanmean(sub_vv))
        min_vv = float(np.nanmin(sub_vv))
        mean_bg = float(np.nanmean(sub_bg))
        contrast = mean_bg - mean_vv

        # 1 km clean background immediately around the slick
        sub_bg1 = bg_1km_vv[r0:r1, c0:c1][sub_lbl_full]
        bg_1km_val = float(np.nanmean(sub_bg1)) if np.any(np.isfinite(sub_bg1)) else mean_bg

        # Incidence angle
        inc_val: float | None = None
        if inc_ds is not None:
            sub_inc = inc_ds[r0:r1, c0:c1][sub_lbl_full]
            if np.any(np.isfinite(sub_inc)):
                inc_val = float(np.nanmean(sub_inc))

        # Edge sharpness (dB per 100 m): 2 px outside rim minus 1 px inside rim
        inner_rim = sub_lbl_full & (~ndimage.binary_erosion(sub_lbl_full, iterations=1))
        outer_1_2 = ndimage.binary_dilation(sub_lbl_full, iterations=2) & (~sub_lbl_full) & sub_valid_full
        if np.any(inner_rim) and np.any(outer_1_2):
            v_in = float(np.nanmean(sub_vv_full[inner_rim]))
            v_out = float(np.nanmean(sub_vv_full[outer_1_2]))
            step_m = max(eff_px_m * 1.5, 20.0)
            edge_sharp = max(0.0, (v_out - v_in) * (100.0 / step_m))
        else:
            edge_sharp = 0.0

        # Rain gust-front bright rim check (160..680 m rim outside slick vs 1.2..2.6 km far ocean ring)
        dil_out = ndimage.binary_dilation(sub_lbl_full, iterations=rim_outer_px)
        dil_in = ndimage.binary_dilation(sub_lbl_full, iterations=rim_inner_px)
        annulus = dil_out & (~dil_in) & sub_valid_full & (sub_vv_full < -4.0)
        far_out = ndimage.binary_dilation(sub_lbl_full, iterations=far_outer_px)
        far_in = ndimage.binary_dilation(sub_lbl_full, iterations=far_inner_px)
        far_ring = far_out & (~far_in) & sub_valid_full & (sub_vv_full < -6.0)
        if np.any(annulus) and np.any(far_ring):
            bright_rim_excess = float(np.nanmean(sub_vv_full[annulus]) - np.nanmean(sub_vv_full[far_ring]))
        elif np.any(annulus):
            bright_rim_excess = float(np.nanmean(sub_vv_full[annulus] - sub_bg_full[annulus]))
        else:
            bright_rim_excess = 0.0

        mean_vh: float | None = None
        if vh_ds is not None:
            sub_vh = vh_ds[r0:r1, c0:c1][sub_lbl_full]
            if np.any(np.isfinite(sub_vh)):
                mean_vh = float(np.nanmean(sub_vh))

        sub_lbl_tight = labeled[sl] == label_id
        ys, xs = np.nonzero(sub_lbl_tight)
        major_km, minor_km, elong, major_deg = _pca_geometry_km(ys, xs, eff_px_m)

        sub_transform = eff_transform * Affine.translation(sl[1].start, sl[0].start)
        mask_u8 = sub_lbl_tight.astype(np.uint8)
        poly_parts = [shape(g) for g, val in shapes(mask_u8, mask=sub_lbl_tight, transform=sub_transform) if val == 1]
        if not poly_parts:
            continue
        geom_proj = unary_union(poly_parts)
        area_km2 = geom_proj.area / 1e6 if not crs_obj.is_geographic else npx * px_area_km2
        perim_km = geom_proj.length / 1000.0 if not crs_obj.is_geographic else 0.0
        if area_km2 < cfg.min_area_km2 or area_km2 > cfg.max_area_km2:
            continue

        compactness = (4.0 * math.pi * area_km2) / max(perim_km * perim_km, 1e-6)
        # Filament score: high elongation + low circularity + substantial length
        filament = min(
            1.0,
            0.55 * min(1.0, max(0.0, (elong - 1.2) / 4.5))
            + 0.30 * min(1.0, max(0.0, 1.0 - compactness))
            + 0.15 * min(1.0, major_km / 3.0),
        )

        geom_wgs = shapely_transform(to_wgs.transform, geom_proj).simplify(0.0002, preserve_topology=True)
        centroid = geom_wgs.centroid

        # Initial baseline SAR score (updated later by confidence.py with wind/rain/optical/context)
        sar_score = 0.0
        sar_score += min(0.30, max(0.0, (contrast - 3.0) / 6.0) * 0.30)
        sar_score += min(0.20, max(0.0, (-mean_vv - 19.0) / 6.0) * 0.20)
        sar_score += min(0.15, max(0.0, edge_sharp / 4.0) * 0.15)
        sar_score += 0.20 * filament
        sar_score += 0.10 if area_km2 >= 0.4 else 0.05

        prelim = sar_score * (0.55 if low_wind_flag else 1.0)
        conf_label = "high" if prelim >= 0.68 else ("medium" if prelim >= 0.42 else "low")
        caveat = (
            "Low-wind look-alike risk flagged from ocean backscatter; verify against wind/rain/optical filters."
            if low_wind_flag
            else "SAR dark patch: check wind, rain, chlorophyll, and vessel context."
        )

        idx_out += 1
        candidates.append(
            OilSpillCandidate(
                detection_id=f"{pass_id}_spill_{idx_out:03d}",
                lon=float(centroid.x),
                lat=float(centroid.y),
                area_km2=float(area_km2),
                perimeter_km=float(perim_km),
                major_axis_km=float(major_km),
                minor_axis_km=float(minor_km),
                major_axis_deg_180=float(major_deg),
                elongation=float(elong),
                compactness=float(compactness),
                filament_score=float(filament),
                mean_vv_db=mean_vv,
                min_vv_db=min_vv,
                bg_vv_db=mean_bg,
                bg_1km_vv_db=bg_1km_val,
                contrast_db=contrast,
                edge_sharpness_db_per_100m=float(edge_sharp),
                bright_rim_excess_db=float(bright_rim_excess),
                incidence_angle_deg=inc_val,
                mean_vh_db=mean_vh,
                confidence_score=float(prelim),
                confidence=conf_label,
                low_wind_caveat=low_wind_flag,
                caveat_note=caveat,
                geometry_wgs84=mapping(geom_wgs),
            )
        )

    candidates.sort(key=lambda c: (c.confidence_score, c.area_km2), reverse=True)
    return candidates
