"""Optional openEO sigma0 backend (CDSE openEO, costs credits). OFF by default.

Default backend is the free CDSE COG partial read (s1_cog_read), which produced every
pass already on the site. This backend is only used when pipeline.json sigma0.backend
is "openeo" (or --backend openeo) AND MM_ALLOW_OPENEO=1, and it refuses to start when
the estimated credits for this run exceed sigma0.openeo.max_credits_per_run.

It requests VV+VH sigma0 (ellipsoid, thermal noise removed) resampled to 20 m EPSG:32640,
then warps the result onto the same common orbit grid as the COG backend and applies the
sea mask, so the downstream steps see the same raster layout. Not exercised in tests:
starting a job would spend credits.
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np

from .settings import mask_path, paths, pipeline_cfg, study_area


class BudgetError(RuntimeError):
    pass


def budget_check(n_passes: int) -> float:
    cfg = pipeline_cfg()["sigma0"]["openeo"]
    est = float(cfg["est_credits_per_pass"]) * n_passes
    if os.environ.get("MM_ALLOW_OPENEO") != "1":
        raise BudgetError("openEO backend is disabled (set MM_ALLOW_OPENEO=1 only with approval)")
    if est > float(cfg["max_credits_per_run"]):
        raise BudgetError(f"estimated {est:.0f} credits > max_credits_per_run {cfg['max_credits_per_run']}")
    return est


def fetch_pass(pid: str, t_start_utc: str, t_end_utc: str, orbit_code: str) -> Path:
    budget_check(1)
    import rasterio
    from rasterio.warp import Resampling, reproject

    from .. import openeo_client as OC

    sa = study_area()
    grid = sa["orbit_grids"][orbit_code]
    P = paths().ensure()
    conn = OC.connect_openeo()
    w, s, e, n = sa["processing_bbox"]
    cube = conn.load_collection(
        "SENTINEL1_GRD",
        spatial_extent={"west": w, "south": s, "east": e, "north": n, "crs": "EPSG:4326"},
        temporal_extent=[t_start_utc[:19] + "Z", t_end_utc[:19] + "Z"],
        bands=["VV", "VH"],
    )
    cube = cube.sar_backscatter(**OC.CDSE_SAR_BACKSCATTER_KWARGS)
    cube = cube.resample_spatial(resolution=20, projection=32640).reduce_dimension("t", reducer="first")
    job = OC.start_job_and_wait(cube.save_result(format="GTiff"), title=f"mem_{pid}_sigma0", label=pid,
                                job_options=OC.DEFAULT_JOB_OPTIONS)
    raw_dir = P.raw_grd / pid / "openeo"
    raw_dir.mkdir(parents=True, exist_ok=True)
    job.get_results().download_files(raw_dir)
    src_tif = sorted(raw_dir.glob("*.tif"))[0]
    out = P.sigma0_tif(pid)
    W, H = int(grid["width"]), int(grid["height"])
    from affine import Affine

    tr = Affine(*grid["transform"][:6])
    with rasterio.open(mask_path("landmask_core_20m_tif")) as m:
        land = np.zeros((H, W), np.uint8)
        reproject(m.read(1), land, src_transform=m.transform, src_crs=m.crs, dst_transform=tr,
                  dst_crs="EPSG:32640", resampling=Resampling.nearest)
    prof = dict(driver="GTiff", width=W, height=H, count=2, dtype="float32", crs="EPSG:32640",
                transform=tr, nodata=np.nan, tiled=True, blockxsize=512, blockysize=512,
                compress="ZSTD", BIGTIFF="IF_SAFER")
    with rasterio.open(src_tif) as src, rasterio.open(out, "w", **prof) as dst:
        for b in (1, 2):
            band = np.full((H, W), np.nan, np.float32)
            reproject(rasterio.band(src, b), band, dst_transform=tr, dst_crs="EPSG:32640",
                      resampling=Resampling.bilinear, dst_nodata=np.nan)
            band[land == 1] = np.nan  # landmask_core_20m: 1 = land
            dst.write(band, b)
            del band
    return out
