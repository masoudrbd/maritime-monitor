"""Main orchestrator for the Maritime Environmental Monitor SAR pipeline."""

from __future__ import annotations

import argparse
import math
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from dotenv import load_dotenv
from pyproj import CRS, Transformer
from shapely.geometry import box, shape

from .ais import AISMatchReport, ais_only_feature, cross_check_ships, haversine_m
from .alerts import dispatch_alerts
from .catalog import SatellitePass, group_scenes_into_passes, search_scenes
from .confidence import score_slick_confidence
from .config import (
    DEFAULT_LAND_MASK_PATH,
    DEFAULT_STATE_PATH,
    OUTPUT_DIR,
    PRODUCT_NAME,
    USER_TZ,
    PipelineConfig,
    parse_bbox,
)
from .context import assess_slick_context, load_maritime_context
from .detectors.oil_spill import OilSpillCandidate, detect_oil_spills
from .detectors.ship_cfar import ShipDetection, detect_ships_cfar
from .land_mask import build_ocean_mask, filter_coastal_slicks, load_land_union
from .openeo_client import (
    TileSpec,
    connect_openeo,
    fetch_pass_tiles,
    plan_tiles,
    validate_tile_graph,
)
from .optical import assess_optical_lookalikes
from .publish import publish_remote, write_outputs
from .web_export import export_pass_products
from .rain import assess_rain_cell
from .state import (
    get_month_credits_used,
    load_state,
    mark_pass_processed,
    save_state,
)
from .visualize import render_quicklook
from .wind import (
    OCNWindGrid,
    WindAssessment,
    assess_slick_wind,
    assess_wind_context,
    estimate_iw_incidence_grid,
    fetch_s1_ocn_wind_grid,
)


def _read_geotiff_bands(
    tif_path: Path,
    units: str = "auto",
) -> tuple[np.ndarray, np.ndarray | None, np.ndarray | None, Any, CRS, float]:
    """Read VV, optional VH (dB), and optional incidence angle (deg) from GeoTIFF."""
    with rasterio.open(tif_path) as src:
        arr = src.read().astype(np.float32)
        transform = src.transform
        crs = src.crs
        nodata = src.nodata
        descs = [str(d or "").upper() for d in (src.descriptions or ())]

    if arr.shape[0] == 0:
        raise ValueError(f"Empty GeoTIFF: {tif_path}")

    vv_idx = 0
    vh_idx: int | None = None
    inc_idx: int | None = None

    for i, d in enumerate(descs):
        if "VV" in d:
            vv_idx = i
        elif "VH" in d:
            vh_idx = i
        elif "INCIDENCE" in d or "ANGLE" in d:
            inc_idx = i

    if vh_idx is None and arr.shape[0] >= 2 and inc_idx != 1:
        vh_idx = 1
    if inc_idx is None and arr.shape[0] >= 3:
        # Check if 3rd band looks like incidence angles (15..55 deg)
        cand_band = arr[2]
        fin = np.isfinite(cand_band)
        if np.any(fin):
            med3 = float(np.nanmedian(cand_band[fin]))
            if 15.0 <= med3 <= 60.0:
                inc_idx = 2

    def _to_db(band: np.ndarray) -> np.ndarray:
        b = band.copy()
        if nodata is not None and np.isfinite(nodata):
            b[b == nodata] = np.nan
        valid = np.isfinite(b)
        if not np.any(valid):
            return b

        mode = units.lower().strip()
        if mode == "auto":
            med = float(np.nanmedian(b[valid]))
            mode = "linear" if med >= 0.0 else "db"

        if mode == "linear":
            out = np.full(b.shape, np.nan, dtype=np.float32)
            pos = valid & (b > 0.0)
            out[pos] = (10.0 * np.log10(np.maximum(b[pos], 1e-6))).astype(np.float32)
            return out
        return b

    vv_db = _to_db(arr[vv_idx])
    vh_db = _to_db(arr[vh_idx]) if vh_idx is not None else None

    inc_deg: np.ndarray | None = None
    if inc_idx is not None:
        inc_deg = arr[inc_idx].copy()
        if nodata is not None and np.isfinite(nodata):
            inc_deg[inc_deg == nodata] = np.nan

    if crs is None:
        raise ValueError(f"GeoTIFF missing CRS: {tif_path}")
    crs_obj = CRS.from_user_input(crs)
    if crs_obj.is_geographic:
        mid_lat = transform.f + 0.5 * arr.shape[1] * transform.e
        px_m = abs(transform.a) * 111_320.0 * max(0.1, float(np.cos(math.radians(mid_lat))))
    else:
        px_m = 0.5 * (abs(transform.a) + abs(transform.e))

    return vv_db, vh_db, inc_deg, transform, crs_obj, float(px_m)


def _deduplicate_ships(ships: list[ShipDetection], radius_m: float = 120.0) -> list[ShipDetection]:
    kept: list[ShipDetection] = []
    for sh in sorted(ships, key=lambda s: s.snr_db, reverse=True):
        if not any(haversine_m(sh.lon, sh.lat, k.lon, k.lat) <= radius_m for k in kept):
            kept.append(sh)
    return kept


def analyze_raster_tile(
    tif_path: Path,
    cfg: PipelineConfig,
    pass_id: str,
    tile_id: str,
    acq_time_utc: datetime,
    tiff_units: str = "auto",
    ocn_grid: OCNWindGrid | None = None,
    orbit_direction: str = "DESCENDING",
    quicklook_path: Path | None = None,
    swath_west: float | None = None,
    swath_east: float | None = None,
) -> tuple[list[OilSpillCandidate], list[ShipDetection], WindAssessment, Path | None]:
    """Run land mask, wind context, oil spill detector, and ship CFAR on a single GeoTIFF."""
    vv_db, vh_db, inc_deg, transform, crs, px_m = _read_geotiff_bands(tif_path, units=tiff_units)
    h, w = vv_db.shape
    if inc_deg is None:
        inc_deg = estimate_iw_incidence_grid(
            width=w,
            height=h,
            transform=transform,
            crs=crs,
            orbit_direction=orbit_direction,
            swath_west=swath_west,
            swath_east=swath_east,
        )

    ocean_mask = build_ocean_mask(
        width=w,
        height=h,
        transform=transform,
        crs=crs,
        land_mask_path=cfg.land_mask_path,
        coastal_buffer_m=cfg.coastal_buffer_m,
    )

    to_wgs = Transformer.from_crs(crs, CRS.from_epsg(4326), always_xy=True)
    cx, cy = transform * (w * 0.5, h * 0.5)
    c_lon, c_lat = to_wgs.transform(cx, cy)

    wind = assess_wind_context(
        vv_db=vv_db,
        ocean_mask=ocean_mask,
        center_lon=float(c_lon),
        center_lat=float(c_lat),
        acq_time_utc=acq_time_utc,
        incidence_deg=inc_deg,
        ocn_grid=ocn_grid,
        low_wind_ocean_dark_frac=cfg.oil_spill.low_wind_ocean_dark_frac,
        orbit_direction=orbit_direction,
    )

    tag = f"{pass_id}_{tile_id}"
    spills = detect_oil_spills(
        vv_db=vv_db,
        ocean_mask=ocean_mask,
        transform=transform,
        crs=crs,
        pixel_size_m=px_m,
        cfg=cfg.oil_spill,
        vh_db=vh_db,
        incidence_deg=inc_deg,
        wind=wind,
        pass_id=tag,
    )
    ships = detect_ships_cfar(
        vv_db=vv_db,
        ocean_mask=ocean_mask,
        transform=transform,
        crs=crs,
        pixel_size_m=px_m,
        cfg=cfg.ship_cfar,
        vh_db=vh_db,
        pass_id=tag,
    )

    # Drop slicks that touch the buffered coastline / tidal flats (vector safety net).
    xs = [transform.c, transform.c + w * transform.a]
    ys = [transform.f, transform.f + h * transform.e]
    lons, lats = to_wgs.transform([min(xs), max(xs), max(xs), min(xs)], [min(ys), min(ys), max(ys), max(ys)])
    tile_bounds = (min(lons), min(lats), max(lons), max(lats))
    try:
        land = load_land_union(cfg.land_mask_path, tile_bounds)
        spills, dropped_coast = filter_coastal_slicks(
            spills, land, buffer_m=cfg.coastal_buffer_m, bounds_wgs84=tile_bounds
        )
        if dropped_coast:
            print(f"  Coastal filter: dropped {len(dropped_coast)} slick(s) touching the {cfg.coastal_buffer_m:.0f} m shoreline buffer.", flush=True)
    except Exception as exc:
        print(f"  Coastal filter skipped ({type(exc).__name__}: {exc})", flush=True)

    rendered: Path | None = None
    if quicklook_path is not None:
        rendered = render_quicklook(
            out_png=quicklook_path,
            spills=spills,
            ships=ships,
            acq_utc=acq_time_utc,
            pass_id=f"{pass_id} ({tile_id})" if tile_id else pass_id,
            vv_db=vv_db,
            ocean_mask=ocean_mask,
            transform=transform,
            crs=crs,
            land_geom=None,
            wind=wind,
        )

    return spills, ships, wind, rendered


def _enrich_and_score_spills(
    spills: list[OilSpillCandidate],
    ships: list[ShipDetection],
    scene_wind: WindAssessment,
    ocn_grid: OCNWindGrid | None,
    bbox: tuple[float, float, float, float],
    acq_time_utc: datetime,
    orbit_direction: str,
    cfg: PipelineConfig,
    connection: Any | None,
    out_dir: Path,
) -> float:
    """Apply look-alike filters (wind, rain, OLCI/S2 optical, OSM/ship context) and score each slick."""
    if not spills:
        return 0.0

    infra = (
        load_maritime_context(bbox, cfg.context_geojson_path)
        if cfg.lookalike.enable_context_boosts
        else []
    )

    optical_credits = 0.0
    optical_used = 0

    # Prioritize larger/stronger preliminary slicks for targeted optical checks
    for sp in sorted(spills, key=lambda s: (s.area_km2, s.contrast_db), reverse=True):
        slick_wind = assess_slick_wind(
            slick_lon=sp.lon,
            slick_lat=sp.lat,
            bg_1km_vv_db=sp.bg_1km_vv_db,
            incidence_deg=sp.incidence_angle_deg,
            scene_wind=scene_wind,
            ocn_grid=ocn_grid,
            orbit_direction=orbit_direction,
            low_thresh_ms=cfg.lookalike.low_wind_threshold_ms,
            high_thresh_ms=cfg.lookalike.high_wind_threshold_ms,
        )

        sp_bbox = shape(sp.geometry_wgs84).bounds
        rain = assess_rain_cell(
            bbox=sp_bbox,
            acq_time_utc=acq_time_utc,
            elongation=sp.elongation,
            compactness=sp.compactness,
            bright_rim_excess_db=sp.bright_rim_excess_db,
            enable_imerg=cfg.lookalike.enable_imerg_rain,
            rain_threshold_mm_hr=cfg.lookalike.imerg_rain_threshold_mm_hr,
        )

        do_opt = (
            connection is not None
            and (cfg.lookalike.enable_olci_chl or cfg.lookalike.enable_s2_optical)
            and sp.area_km2 >= cfg.lookalike.min_area_for_optical_km2
            and optical_used < cfg.lookalike.max_optical_checks_per_run
        )
        optical = assess_optical_lookalikes(
            connection=connection if do_opt else None,
            slick_geom_wgs84=sp.geometry_wgs84,
            acq_time_utc=acq_time_utc,
            out_dir=out_dir,
            tag=sp.detection_id,
            enable_olci=cfg.lookalike.enable_olci_chl,
            enable_s2=cfg.lookalike.enable_s2_optical,
            bloom_threshold_mg_m3=cfg.lookalike.olci_chl_bloom_threshold_mg_m3,
        )
        if do_opt:
            optical_used += 1
            optical_credits += optical.credits_est

        ctx = (
            assess_slick_context(
                slick=sp,
                ships=ships,
                infra_features=infra,
                ship_proximity_km=cfg.lookalike.ship_proximity_km,
                platform_proximity_km=cfg.lookalike.platform_proximity_km,
                lane_proximity_km=cfg.lookalike.lane_proximity_km,
            )
            if cfg.lookalike.enable_context_boosts
            else None
        )

        score_slick_confidence(
            slick=sp,
            wind=slick_wind,
            rain=rain,
            optical=optical,
            context=ctx,
            cfg=cfg.lookalike,
            scene_wind=scene_wind,
        )

    spills.sort(key=lambda c: (c.confidence_score, c.area_km2), reverse=True)
    return optical_credits


def _alertable_spill_counts(spills: list[OilSpillCandidate]) -> tuple[int, int, int]:
    high = sum(1 for s in spills if s.confidence == "high" and not s.low_wind_unreliable)
    med = sum(1 for s in spills if s.confidence == "medium" and not s.low_wind_unreliable)
    unreliable = sum(1 for s in spills if s.low_wind_unreliable)
    return high, med, unreliable


def _format_alert_message(summary: dict[str, Any], remote_urls: dict[str, str]) -> tuple[str, str, bool]:
    spills = summary["spill_count"]
    high_spills = summary.get("high_conf_spills_alertable", summary["high_conf_spills"])
    med_spills = summary.get("med_conf_spills_alertable", summary["med_conf_spills"])
    ships = summary["ship_count"]
    n_unmatched = summary["ais_unmatched_vessels"]
    suppressed = int(summary.get("low_wind_unreliable_count") or 0)

    high_priority = (high_spills > 0) or (med_spills > 0) or (n_unmatched > 0)
    title = (
        f"{PRODUCT_NAME}: {high_spills + med_spills} alertable slick(s), {ships} vessel(s)"
        + (f", {n_unmatched} with no AIS broadcast observed" if n_unmatched else "")
        + f" — {summary['pass_id']}"
    )
    lines = [
        f"Area: {summary['aoi_name']} ({summary['zone_id']})",
        f"Time: {summary['acq_rome']} ({summary['acq_utc']})",
        f"Platform/Orbit: {summary['platform']} rel {summary['relative_orbit']} {summary['orbit_direction']}",
        f"Alertable slicks: {high_spills} high / {med_spills} medium "
        f"(of {spills} candidates; {suppressed} not alerted due to wind < 3 m/s)",
        f"Vessels (CFAR): {ships} | AIS matched={summary['ais_matched']} | "
        f"No AIS broadcast observed={n_unmatched} | AIS-only={summary.get('ais_only_count', 0)}",
        f"Wind: {summary['wind_summary']}",
        f"AIS: {summary['ais']['note']}",
    ]
    if remote_urls:
        for k, u in remote_urls.items():
            lines.append(f"{k}: {u}")
    return title, "\n".join(lines), high_priority


def run_local_tiff(
    tif_path: Path,
    cfg: PipelineConfig,
    acq_time_utc: datetime | None = None,
    tiff_units: str = "auto",
    send_alerts: bool = False,
) -> dict[str, Any]:
    """Run detection, look-alike scoring, AIS matching, quicklook, and output generation on a local GeoTIFF."""
    ts = acq_time_utc or datetime.now(timezone.utc)
    pass_id = tif_path.stem
    run_dir = cfg.output_dir / f"local_{pass_id}"
    run_dir.mkdir(parents=True, exist_ok=True)

    with rasterio.open(tif_path) as src:
        to_wgs = Transformer.from_crs(src.crs, CRS.from_epsg(4326), always_xy=True)
        b = src.bounds
        lons, lats = to_wgs.transform([b.left, b.right, b.right, b.left], [b.bottom, b.bottom, b.top, b.top])
        bbox = (min(lons), min(lats), max(lons), max(lats))
        aoi_geom = box(*bbox)

    spills, ships, wind, _ = analyze_raster_tile(
        tif_path=tif_path,
        cfg=cfg,
        pass_id=pass_id,
        tile_id="tile_01",
        acq_time_utc=ts,
        tiff_units=tiff_units,
        quicklook_path=None,
    )

    _enrich_and_score_spills(
        spills=spills,
        ships=ships,
        scene_wind=wind,
        ocn_grid=None,
        bbox=bbox,
        acq_time_utc=ts,
        orbit_direction="LOCAL",
        cfg=cfg,
        connection=None,
        out_dir=run_dir,
    )

    ais_report = cross_check_ships(
        ships=ships,
        aoi_geom=aoi_geom,
        bbox=bbox,
        pass_time_utc=ts,
        provider=cfg.ais_provider,
        match_radius_m=cfg.ais_match_radius_m,
        ais_cache_file=cfg.ais_cache_file,
        live_listen_sec=cfg.ais_live_listen_sec,
        pass_id=pass_id,
    )

    vv_db, _, _, transform, crs, px_m = _read_geotiff_bands(tif_path, units=tiff_units)
    ocean_mask = build_ocean_mask(
        width=vv_db.shape[1],
        height=vv_db.shape[0],
        transform=transform,
        crs=crs,
        land_mask_path=cfg.land_mask_path,
        coastal_buffer_m=cfg.coastal_buffer_m,
    )
    png_path = run_dir / "quicklook.png"
    try:
        land_geom = load_land_union(cfg.land_mask_path, bbox)
    except Exception:
        land_geom = None
    render_quicklook(
        out_png=png_path,
        spills=spills,
        ships=ships,
        acq_utc=ts,
        pass_id=pass_id,
        aoi_name=cfg.aoi_name,
        vv_db=vv_db,
        ocean_mask=ocean_mask,
        transform=transform,
        crs=crs,
        land_geom=land_geom,
        wind=wind,
        ais_report=ais_report,
    )

    summary = _build_summary(
        pass_id=pass_id,
        platform="LOCAL",
        relative_orbit=0,
        orbit_direction="LOCAL",
        acq_utc=ts,
        cfg=cfg,
        spills=spills,
        ships=ships,
        wind_notes=[wind.note],
        ais_report=ais_report,
        credits_used=0.0,
        quicklook_file=png_path.name,
    )
    fc = _build_geojson(spills, ships, ais_only=ais_report.ais_only)
    write_outputs(run_dir, pass_id, summary, fc)
    export_pass_products(
        run_dir,
        summary,
        fc,
        output_root=cfg.output_dir,
        land_geom=land_geom,
        coastal_buffer_m=cfg.coastal_buffer_m,
        vv_db=vv_db,
        ocean_mask=ocean_mask,
        transform=transform,
        crs=crs,
        bounds_wgs84=bbox,
        acq_utc=ts,
        write_quicklook=False,  # already written above
    )

    if send_alerts and cfg.enable_alerts:
        title, msg, high_prio = _format_alert_message(summary, {})
        # Slicks below 3 m/s are not alerted; vessel-only alerts may still go out.
        if high_prio:
            summary["alert_results"] = dispatch_alerts(title, msg, image_path=png_path, high_priority=high_prio)
            write_outputs(run_dir, pass_id, summary, fc)
        elif summary.get("alerts_suppressed_low_wind"):
            summary["alert_results"] = [{"status": "skipped", "reason": "low_wind_unreliable: slicks retained in data only"}]

    return summary


def _build_summary(
    pass_id: str,
    platform: str,
    relative_orbit: int,
    orbit_direction: str,
    acq_utc: datetime,
    cfg: PipelineConfig,
    spills: list[OilSpillCandidate],
    ships: list[ShipDetection],
    wind_notes: list[str],
    ais_report: AISMatchReport,
    credits_used: float,
    quicklook_file: str | None,
) -> dict[str, Any]:
    high_s = sum(1 for s in spills if s.confidence == "high")
    med_s = sum(1 for s in spills if s.confidence == "medium")
    low_s = sum(1 for s in spills if s.confidence == "low")
    high_alert, med_alert, unreliable = _alertable_spill_counts(spills)
    slick_summaries = [
        {
            "detection_id": s.detection_id,
            "lon": round(s.lon, 5),
            "lat": round(s.lat, 5),
            "area_km2": round(s.area_km2, 3),
            "confidence": s.confidence,
            "confidence_score": round(s.confidence_score, 3),
            "local_wind_ms": round(s.local_wind_ms, 2) if s.local_wind_ms is not None else None,
            "low_wind_unreliable": s.low_wind_unreliable,
            "nearest_ship_km": round(s.nearest_ship_km, 2) if s.nearest_ship_km is not None else None,
            "score_breakdown": s.score_breakdown,
            "caveat_note": s.caveat_note,
        }
        for s in spills
    ]
    return {
        "pass_id": pass_id,
        "platform": platform,
        "relative_orbit": relative_orbit,
        "orbit_direction": orbit_direction,
        "acq_utc": acq_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "acq_rome": acq_utc.astimezone(USER_TZ).strftime("%Y-%m-%d %H:%M %Z"),
        "zone_id": cfg.zone_id,
        "aoi_name": cfg.aoi_name,
        "resolution_m": cfg.resolution_m,
        "spill_count": len(spills),
        "high_conf_spills": high_s,
        "med_conf_spills": med_s,
        "low_conf_spills": low_s,
        "high_conf_spills_alertable": high_alert,
        "med_conf_spills_alertable": med_alert,
        "low_wind_unreliable_count": unreliable,
        "alerts_suppressed_low_wind": bool(unreliable > 0 and high_alert == 0 and med_alert == 0),
        "total_spill_area_km2": round(sum(s.area_km2 for s in spills), 3),
        "slick_candidates": slick_summaries,
        "ship_count": len(ships),
        "ais_matched": ais_report.matched_count,
        "ais_unmatched_vessels": ais_report.ais_unmatched_count,
        "no_ais_broadcast_observed": ais_report.ais_unmatched_count,
        "ais_only_count": ais_report.ais_only_count,
        "ais_unverified": ais_report.unverified_count,
        "ais": ais_report.to_dict(),
        "wind_summary": " | ".join(dict.fromkeys(wind_notes)),
        "credits_used_or_est": round(credits_used, 2),
        "quicklook_file": quicklook_file,
    }


def _build_geojson(
    spills: list[OilSpillCandidate],
    ships: list[ShipDetection],
    ais_only: list | None = None,
) -> dict[str, Any]:
    features = [s.to_geojson_feature() for s in spills] + [v.to_geojson_feature() for v in ships]
    for pos in ais_only or []:
        features.append(ais_only_feature(pos))
    return {"type": "FeatureCollection", "features": features}


def run_pipeline(
    cfg: PipelineConfig,
    dry_run: bool = False,
    target_date: str | None = None,
    validate_openeo: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Execute one cycle of catalog check -> openEO -> detection -> look-alike filtering -> AIS -> publish/alert."""
    aoi_name, aoi_geom, aoi_bbox = cfg.resolved_aoi()
    cfg.aoi_name = aoi_name
    cfg.aoi_bbox = aoi_bbox

    state = load_state(cfg.state_path)
    now_utc = datetime.now(timezone.utc)

    if target_date:
        day = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        start_utc = day - timedelta(hours=6)
        end_utc = day + timedelta(hours=30)
    else:
        start_utc = now_utc - timedelta(hours=cfg.lookback_hours)
        end_utc = now_utc

    print(f"AOI: {aoi_name} bbox={[round(x, 3) for x in aoi_bbox]}")
    print(f"Searching CDSE catalog ({start_utc.strftime('%Y-%m-%d %H:%M UTC')} .. {end_utc.strftime('%Y-%m-%d %H:%M UTC')})...")
    scenes = search_scenes(aoi_bbox, start_utc, end_utc)
    passes = group_scenes_into_passes(scenes, aoi_geom, min_overlap_km2=cfg.min_overlap_km2)
    print(f"Found {len(scenes)} GRD slices grouped into {len(passes)} pass(es) overlapping AOI >= {cfg.min_overlap_km2:.0f} km2.")

    processed_map = state.get("processed_passes") or {}
    pending: list[SatellitePass] = [p for p in passes if force or p.pass_id not in processed_map]

    print(f"Pending unprocessed passes: {len(pending)}")
    if not pending:
        state["last_checked_utc"] = now_utc.isoformat()
        if not dry_run:
            save_state(cfg.state_path, state)
        return {"status": "no_new_passes", "catalog_passes": len(passes), "processed": []}

    pending.sort(key=lambda p: p.acq_start, reverse=True)
    month_credits = get_month_credits_used(state, now_utc)
    print(f"Monthly openEO credit estimate so far: {month_credits:.1f} / {cfg.monthly_credit_budget:.0f}")

    if dry_run:
        conn = connect_openeo(cfg.openeo_url, authenticate=False) if validate_openeo else None
        planned = []
        for p in pending:
            tiles = plan_tiles(p, max_tile_km=cfg.max_tile_km)
            val_errors: dict[str, Any] = {}
            if conn is not None and tiles:
                val_errors[tiles[0].tile_id] = validate_tile_graph(conn, p, tiles[0], resolution_m=cfg.resolution_m)
            planned.append(
                {
                    "pass_id": p.pass_id,
                    "acq_utc": p.acq_utc_str,
                    "acq_rome": p.acq_rome_str,
                    "overlap_km2": p.overlap_km2,
                    "slices": len(p.scenes),
                    "tiles": [t.tile_id for t in tiles],
                    "est_credits": round(len(tiles) * cfg.estimated_credits_per_job, 1),
                    "validation": val_errors,
                }
            )
            print(
                f"  [DRY-RUN] {p.pass_id} | {p.acq_rome_str} | overlap={p.overlap_km2} km2 | "
                f"tiles={len(tiles)} | est_credits={len(tiles) * cfg.estimated_credits_per_job:.1f}"
            )
        return {"status": "dry_run", "planned_passes": planned}

    if month_credits >= cfg.monthly_credit_budget:
        raise RuntimeError(
            f"Monthly credit guard reached ({month_credits:.1f} >= {cfg.monthly_credit_budget:.0f})."
        )

    conn = connect_openeo(cfg.openeo_url, authenticate=True)
    jobs_submitted = 0
    summaries: list[dict[str, Any]] = []

    for p in pending:
        tiles = plan_tiles(p, max_tile_km=cfg.max_tile_km)
        if not tiles:
            continue
        if jobs_submitted > 0 and jobs_submitted + len(tiles) > cfg.max_jobs_per_run:
            print(f"Stopping before {p.pass_id}: max_jobs_per_run={cfg.max_jobs_per_run} reached.")
            break
        est_cost = len(tiles) * cfg.estimated_credits_per_job
        if month_credits + est_cost > cfg.monthly_credit_budget:
            print(f"Stopping before {p.pass_id}: monthly credit guard would be exceeded.")
            break

        print(f"\nProcessing {p.pass_id} ({p.acq_rome_str}, {len(tiles)} tile(s))...")
        pass_dir = cfg.output_dir / p.pass_id
        pass_dir.mkdir(parents=True, exist_ok=True)

        pass_bbox = p.aoi_intersection.bounds if p.aoi_intersection else aoi_bbox
        ocn_grid = (
            fetch_s1_ocn_wind_grid(pass_bbox, p.acq_mid, cache_dir=pass_dir / "ocn_cache")
            if cfg.lookalike.enable_ocn_wind
            else None
        )

        tile_results = fetch_pass_tiles(
            connection=conn,
            pass_obj=p,
            tiles=tiles,
            out_dir=pass_dir / "tiles",
            resolution_m=cfg.resolution_m,
            max_concurrent_jobs=cfg.max_concurrent_jobs,
        )
        jobs_submitted += len(tiles)

        all_spills: list[OilSpillCandidate] = []
        all_ships: list[ShipDetection] = []
        wind_notes: list[str] = []
        actual_credits = 0.0
        tile_rasters: list[tuple[TileSpec, Path, list[OilSpillCandidate], list[ShipDetection], WindAssessment]] = []
        first_wind: WindAssessment | None = None

        for tile, tif_path, credits in tile_results:
            actual_credits += credits if credits is not None else cfg.estimated_credits_per_job
            swath = p.swath_lon_range
            spills, ships, wind, _ = analyze_raster_tile(
                tif_path=tif_path,
                cfg=cfg,
                pass_id=p.pass_id,
                tile_id=tile.tile_id,
                acq_time_utc=p.acq_mid,
                tiff_units="linear",
                ocn_grid=ocn_grid,
                orbit_direction=p.orbit_direction,
                quicklook_path=None,
                swath_west=None if swath is None else swath[0],
                swath_east=None if swath is None else swath[1],
            )
            if first_wind is None:
                first_wind = wind
            all_spills.extend(spills)
            all_ships.extend(ships)
            wind_notes.append(wind.note)
            tile_rasters.append((tile, tif_path, spills, ships, wind))

        all_ships = _deduplicate_ships(all_ships)
        if first_wind is not None:
            opt_credits = _enrich_and_score_spills(
                spills=all_spills,
                ships=all_ships,
                scene_wind=first_wind,
                ocn_grid=ocn_grid,
                bbox=pass_bbox,
                acq_time_utc=p.acq_mid,
                orbit_direction=p.orbit_direction,
                cfg=cfg,
                connection=conn,
                out_dir=pass_dir,
            )
            actual_credits += opt_credits

        ais_report = cross_check_ships(
            ships=all_ships,
            aoi_geom=p.aoi_intersection or aoi_geom,
            bbox=pass_bbox,
            pass_time_utc=p.acq_mid,
            provider=cfg.ais_provider,
            match_radius_m=cfg.ais_match_radius_m,
            ais_cache_file=cfg.ais_cache_file,
            live_listen_sec=cfg.ais_live_listen_sec,
            pass_id=p.pass_id,
        )

        primary_png: Path | None = None
        best_score = -1
        for tile, tif_path, t_spills, _, wind in tile_rasters:
            vv_db, _, _, transform, crs, px_m = _read_geotiff_bands(tif_path, units="linear")
            ocean_mask = build_ocean_mask(
                width=vv_db.shape[1],
                height=vv_db.shape[0],
                transform=transform,
                crs=crs,
                land_mask_path=cfg.land_mask_path,
                coastal_buffer_m=cfg.coastal_buffer_m,
            )
            tile_png = pass_dir / f"quicklook_{tile.tile_id}.png"
            render_quicklook(
                out_png=tile_png,
                spills=t_spills,
                ships=[s for s in all_ships if tile.bbox[0] <= s.lon <= tile.bbox[2] and tile.bbox[1] <= s.lat <= tile.bbox[3]],
                acq_utc=p.acq_mid,
                pass_id=f"{p.pass_id} ({tile.tile_id})",
                aoi_name=cfg.aoi_name,
                vv_db=vv_db,
                ocean_mask=ocean_mask,
                transform=transform,
                crs=crs,
                wind=wind,
                ais_report=ais_report,
            )
            score = len(t_spills) * 10 + len(all_ships)
            if score > best_score or primary_png is None:
                best_score = score
                primary_png = tile_png

        main_png = pass_dir / "quicklook.png"
        if primary_png is not None and primary_png != main_png:
            main_png.write_bytes(primary_png.read_bytes())

        summary = _build_summary(
            pass_id=p.pass_id,
            platform=p.platform,
            relative_orbit=p.relative_orbit,
            orbit_direction=p.orbit_direction,
            acq_utc=p.acq_mid,
            cfg=cfg,
            spills=all_spills,
            ships=all_ships,
            wind_notes=wind_notes,
            ais_report=ais_report,
            credits_used=actual_credits,
            quicklook_file=main_png.name if main_png.exists() else None,
        )
        fc = _build_geojson(all_spills, all_ships, ais_only=ais_report.ais_only)
        paths = write_outputs(pass_dir, p.pass_id, summary, fc)
        # Public web layout (index.json, detections_web, radar overlay)
        try:
            last_vv, last_mask, last_tr, last_crs = None, None, None, None
            if tile_rasters:
                tif_for_overlay = tile_rasters[0][1]
                last_vv, _, _, last_tr, last_crs, _ = _read_geotiff_bands(tif_for_overlay, units="linear")
                last_mask = build_ocean_mask(
                    width=last_vv.shape[1],
                    height=last_vv.shape[0],
                    transform=last_tr,
                    crs=last_crs,
                    land_mask_path=cfg.land_mask_path,
                    coastal_buffer_m=cfg.coastal_buffer_m,
                )
            export_pass_products(
                pass_dir,
                summary,
                fc,
                output_root=cfg.output_dir,
                coastal_buffer_m=cfg.coastal_buffer_m,
                vv_db=last_vv,
                ocean_mask=last_mask,
                transform=last_tr,
                crs=last_crs,
                bounds_wgs84=pass_bbox,
                acq_utc=p.acq_mid,
                write_quicklook=False,
            )
        except Exception as exc:
            print(f"  Web export skipped ({type(exc).__name__}: {exc})", flush=True)

        remote_urls: dict[str, str] = {}
        if cfg.enable_publish_remote:
            pub_files = [paths["summary"], paths["geojson"]]
            if main_png.exists():
                pub_files.append(main_png)
            pub_res = publish_remote(p.pass_id, summary, pub_files)
            summary["publish_results"] = pub_res
            for r in pub_res:
                if isinstance(r, dict) and isinstance(r.get("urls"), dict):
                    remote_urls.update(r["urls"])

        if cfg.enable_alerts:
            title, msg, high_prio = _format_alert_message(summary, remote_urls)
            if high_prio:
                click_url = remote_urls.get("quicklook.png") or next(iter(remote_urls.values()), None)
                summary["alert_results"] = dispatch_alerts(
                    title=title,
                    message=msg,
                    image_path=main_png if main_png.exists() else None,
                    click_url=click_url,
                    high_priority=high_prio,
                )
            elif summary.get("alerts_suppressed_low_wind"):
                summary["alert_results"] = [{"status": "skipped", "reason": "low_wind_unreliable: slicks retained in data only"}]
            else:
                summary["alert_results"] = [{"status": "skipped", "reason": "no alertable slicks or vessels"}]

        write_outputs(pass_dir, p.pass_id, summary, fc)
        mark_pass_processed(
            state=state,
            pass_id=p.pass_id,
            summary_meta={
                "acq_utc": summary["acq_utc"],
                "spill_count": summary["spill_count"],
                "ship_count": summary["ship_count"],
            },
            product_ids=[s.product_id for s in p.scenes],
            credits_est=actual_credits,
        )
        month_credits = get_month_credits_used(state, now_utc)
        summaries.append(summary)

        if jobs_submitted >= cfg.max_jobs_per_run:
            break

    state["last_checked_utc"] = now_utc.isoformat()
    save_state(cfg.state_path, state)
    return {"status": "ok", "processed": summaries}


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Maritime Environmental Monitor — Sentinel-1 SAR slick & vessel traffic pipeline",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Check catalog and process pending passes once")
    mode.add_argument("--dry-run", action="store_true", help="Check catalog and plan tiles without running jobs")
    mode.add_argument("--local-tiff", type=Path, help="Run detectors/AIS/quicklook on a local GeoTIFF")
    mode.add_argument(
        "--predict-passes",
        action="store_true",
        help="Predict upcoming Sentinel-1 IW passes over the AOI (ESA plans, catalog fallback)",
    )

    p.add_argument("--date", type=str, default=None, help="Target UTC date YYYY-MM-DD")
    p.add_argument("--zone", type=str, default="hormuz", help="Zone ID from data/aoi_zones.geojson")
    p.add_argument("--bbox", type=str, default=None, help="Override AOI with west,south,east,north")
    p.add_argument("--aoi", type=Path, default=None, help="Override AOI with a GeoJSON path")
    p.add_argument("--days", type=int, default=14, help="Forecast horizon in days for --predict-passes (default 14)")
    p.add_argument("--lookback-hours", type=int, default=72, help="Catalog search window in hours (default 72)")
    p.add_argument("--resolution", type=int, default=20, help="openEO spatial resolution in metres (default 20)")
    p.add_argument("--max-jobs", type=int, default=4, help="Max openEO jobs per run (default 4)")
    p.add_argument("--validate", action="store_true", help="With --dry-run, validate openEO process graph online (0 credits)")
    p.add_argument("--force", action="store_true", help="Reprocess passes even if listed in state/last_seen.json")
    p.add_argument("--ais-provider", type=str, default="auto", choices=["auto", "aisstream", "gfw", "file", "none"])
    p.add_argument("--ais-file", type=Path, default=None, help="Path to local AIS JSONL/CSV cache")
    p.add_argument("--tiff-units", type=str, default="auto", choices=["auto", "linear", "db"])
    p.add_argument("--no-optical", action="store_true", help="Skip targeted Sentinel-2 (and OLCI) optical checks")
    p.add_argument("--enable-olci", action="store_true", help="Enable Sentinel-3 OLCI chlorophyll checks (off by default; uses openEO credits)")
    p.add_argument("--no-ocn", action="store_true", help="Skip Sentinel-1 L2 OCN wind download")
    p.add_argument("--no-rain", action="store_true", help="Skip GPM IMERG rain-cell query")
    p.add_argument("--no-alerts", action="store_true", help="Disable ntfy/Telegram/SMTP alerts")
    p.add_argument("--no-publish", action="store_true", help="Disable WordPress/SFTP remote uploads")
    p.add_argument("--send-alerts", action="store_true", help="Send alerts during --local-tiff runs")
    p.add_argument("--out-dir", type=Path, default=OUTPUT_DIR)
    p.add_argument("--state-path", type=Path, default=DEFAULT_STATE_PATH)
    return p


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = build_arg_parser().parse_args(argv)

    cfg = PipelineConfig(
        zone_id=args.zone,
        lookback_hours=args.lookback_hours,
        resolution_m=args.resolution,
        max_jobs_per_run=args.max_jobs,
        ais_provider=args.ais_provider,
        ais_cache_file=args.ais_file or PipelineConfig().ais_cache_file,
        state_path=args.state_path,
        output_dir=args.out_dir,
        land_mask_path=DEFAULT_LAND_MASK_PATH,
        enable_alerts=not args.no_alerts,
        enable_publish_remote=not args.no_publish,
    )
    cfg.lookalike.enable_olci_chl = bool(args.enable_olci) and not args.no_optical
    cfg.lookalike.enable_s2_optical = not args.no_optical
    cfg.lookalike.enable_ocn_wind = not args.no_ocn
    cfg.lookalike.enable_imerg_rain = not args.no_rain

    if args.aoi is not None:
        cfg.aoi_geojson_path = args.aoi
    elif args.bbox is not None:
        name, _, bbox = parse_bbox(args.bbox)
        cfg.zone_id = "custom"
        cfg.aoi_name = name
        cfg.aoi_bbox = bbox

    if args.predict_passes:
        from .pass_predictor import predict_passes

        result = predict_passes(zone_id=cfg.zone_id, days=args.days, min_overlap_km2=cfg.min_overlap_km2)
        result.pop("_passes", None)
        print(json.dumps(result, indent=2))
        return 0

    if args.local_tiff is not None:
        acq_dt = (
            datetime.strptime(args.date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if args.date
            else datetime.now(timezone.utc)
        )
        res = run_local_tiff(
            tif_path=args.local_tiff,
            cfg=cfg,
            acq_time_utc=acq_dt,
            tiff_units=args.tiff_units,
            send_alerts=args.send_alerts,
        )
        print(json.dumps(res, indent=2))
        return 0

    result = run_pipeline(
        cfg=cfg,
        dry_run=args.dry_run,
        target_date=args.date,
        validate_openeo=args.validate,
        force=args.force,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
