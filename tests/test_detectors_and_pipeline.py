"""End-to-end synthetic & unit tests for Maritime Environmental Monitor (0 CDSE credits)."""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import rasterio
from affine import Affine
from pyproj import CRS
from shapely.geometry import box

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from maritime_monitor.ais import AISPosition, _match_positions  # noqa: E402
from maritime_monitor.catalog import CatalogScene, group_scenes_into_passes  # noqa: E402
from maritime_monitor.compare_claim import generate_factual_report  # noqa: E402
from maritime_monitor.confidence import score_slick_confidence  # noqa: E402
from maritime_monitor.config import LookalikeConfig, PipelineConfig, load_zone_geometry  # noqa: E402
from maritime_monitor.context import ContextFeature, assess_slick_context  # noqa: E402
from maritime_monitor.detectors.oil_spill import OilSpillCandidate  # noqa: E402
from maritime_monitor.detectors.ship_cfar import ShipDetection  # noqa: E402
from maritime_monitor.optical import OpticalAssessment, analyze_olci_geotiff, analyze_s2_geotiff  # noqa: E402
from maritime_monitor.pipeline import run_local_tiff  # noqa: E402
from maritime_monitor.rain import (  # noqa: E402
    RainAssessment,
    _IMERG_CACHE,
    _parse_opendap_ascii_values,
    assess_rain_cell,
    fetch_gpm_imerg_precip,
)
from maritime_monitor.openeo_client import (  # noqa: E402
    CDSE_SAR_BACKSCATTER_KWARGS,
    format_failed_job_report,
)
from maritime_monitor.wind import (  # noqa: E402
    IW_INC_FAR_DEG,
    IW_INC_MID_DEG,
    IW_INC_NEAR_DEG,
    WindAssessment,
    cmod5n_forward,
    cmod5n_inverse,
    estimate_iw_incidence_grid,
)


def _make_synthetic_hormuz_tiff(path: Path) -> None:
    """Create a 500x500 @ 20 m UTM 40N synthetic VV+VH+incidence GeoTIFF in Strait of Hormuz."""
    px_m = 20.0
    width, height = 500, 500
    x0, y0 = 440_000.0, 2_936_000.0
    transform = Affine(px_m, 0.0, x0, 0.0, -px_m, y0)
    crs = CRS.from_epsg(32640)

    rng = np.random.default_rng(42)
    # Ocean background around -13.5 dB (~6 m/s wind at 38 deg)
    vv_db = -13.5 + rng.normal(0.0, 0.85, size=(height, width))
    vh_db = -22.5 + rng.normal(0.0, 0.8, size=(height, width))
    inc_deg = np.full((height, width), 38.0, dtype=np.float32)

    # Slick 1: elongated ship-trail filament (~2.4 km x 0.34 km) at row 170..290, col 155..185
    for r in range(170, 290):
        c_center = int(155 + (r - 170) * 0.25)
        vv_db[r, c_center - 8 : c_center + 9] = -23.5 + rng.normal(0.0, 0.35, size=17)
        vh_db[r, c_center - 8 : c_center + 9] = -28.0 + rng.normal(0.0, 0.35, size=17)

    # Ship 1 aligned right at the southern end of Slick 1 (row 298, col 188) -> vessel trail boost
    vv_db[294:302, 187:190] = 2.0
    vh_db[294:302, 187:190] = -4.0

    # Ship 2 & Ship 3 in open water
    vv_db[118:127, 299:302] = 2.0
    vh_db[118:127, 299:302] = -4.0
    vv_db[348:354, 239:241] = 0.5
    vh_db[348:354, 239:241] = -6.0

    # Slick 2: roundish convective rain-cell candidate with bright gust-front rim at (row 390, col 380)
    yy, xx = np.ogrid[:height, :width]
    dist = np.sqrt((yy - 390) ** 2 + (xx - 380) ** 2)
    vv_db[dist <= 16] = -23.0 + rng.normal(0.0, 0.35, size=int(np.sum(dist <= 16)))
    rim = (dist >= 22) & (dist <= 45)
    vv_db[rim] = -10.5 + rng.normal(0.0, 0.4, size=int(np.sum(rim)))

    vv_lin = np.power(10.0, vv_db / 10.0).astype(np.float32)
    vh_lin = np.power(10.0, vh_db / 10.0).astype(np.float32)

    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=3,
        dtype="float32",
        crs=crs,
        transform=transform,
    ) as dst:
        dst.write(vv_lin, 1)
        dst.write(vh_lin, 2)
        dst.write(inc_deg, 3)
        dst.set_band_description(1, "VV")
        dst.set_band_description(2, "VH")
        dst.set_band_description(3, "ellipsoid_incidence_angle")


def test_cmod5n_roundtrip() -> None:
    for true_v in (2.5, 6.0, 12.0):
        s0 = cmod5n_forward(true_v, 45.0, 38.0)
        est_v = float(cmod5n_inverse(s0, 45.0, 38.0))
        assert abs(est_v - true_v) < 0.05, f"CMOD5.n mismatch: {true_v} vs {est_v}"


def test_rain_and_optical_filters() -> None:
    # OPeNDAP ASCII parser test
    sample_ascii = """Dataset {
    Grid {
      Array:
        Float32 precipitation[time = 1][lon = 2][lat = 2];
    } Grid;
} 3B-HHR-E;
---------------------------------------------
Grid.precipitation[0][0], 0.0, 4.25
Grid.precipitation[0][1], -9999.9, 1.80
"""
    vals = _parse_opendap_ascii_values(sample_ascii)
    assert max(vals) == 4.25

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        # Synthetic OLCI GeoTIFF (CHL_NN in log10(mg/m3), CHL_OC4ME, FLAGS)
        olci_tif = tmp_dir / "olci.tif"
        tf = Affine(0.003, 0.0, 56.3, 0.0, -0.003, 26.6)
        chl_nn = np.full((20, 20), np.log10(6.5), dtype=np.float32)  # 6.5 mg/m3 bloom
        flags = np.zeros((20, 20), dtype=np.uint32)
        flags[:5, :5] = 1 << 3  # CLOUD bit masked out
        with rasterio.open(olci_tif, "w", driver="GTiff", height=20, width=20, count=3, dtype="float32", crs="EPSG:4326", transform=tf) as dst:
            dst.write(chl_nn, 1)
            dst.write(chl_nn, 2)
            dst.write(flags.astype(np.float32), 3)
            dst.set_band_description(1, "CHL_NN")
            dst.set_band_description(2, "CHL_OC4ME")
            dst.set_band_description(3, "FLAGS")

        slick_poly = {"type": "Polygon", "coordinates": [[[56.32, 26.55], [56.35, 26.55], [56.35, 26.58], [56.32, 26.58], [56.32, 26.55]]]}
        status, chl_mg, clear_frac, bloom = analyze_olci_geotiff(olci_tif, slick_poly, bloom_threshold_mg_m3=3.0)
        assert status == "ok" and bloom is True
        assert abs(chl_mg - 6.5) < 0.2
        assert 0.5 < clear_frac <= 1.0

        # Synthetic S2 L2A GeoTIFF (SCL=6 water, B02, B08 glint anomaly inside slick)
        s2_tif = tmp_dir / "s2.tif"
        scl = np.full((60, 60), 6, dtype=np.float32)
        b02 = np.full((60, 60), 300.0, dtype=np.float32)
        b08 = np.full((60, 60), 150.0, dtype=np.float32)
        b08[15:46, 15:46] = 450.0  # optical sun-glint contrast over slick
        tf_s2 = Affine(0.001, 0.0, 56.305, 0.0, -0.001, 26.595)
        with rasterio.open(s2_tif, "w", driver="GTiff", height=60, width=60, count=3, dtype="float32", crs="EPSG:4326", transform=tf_s2) as dst:
            dst.write(scl, 1)
            dst.write(b02, 2)
            dst.write(b08, 3)
            dst.set_band_description(1, "SCL")
            dst.set_band_description(2, "B02")
            dst.set_band_description(3, "B08")

        s2_status, _, s2_contrast = analyze_s2_geotiff(s2_tif, slick_poly)
        assert s2_status == "confirmed_sheen"
        assert s2_contrast is not None and s2_contrast > 0.02


def test_confidence_scoring_rules() -> None:
    poly = {"type": "Polygon", "coordinates": [[[56.40, 26.50], [56.41, 26.50], [56.41, 26.53], [56.40, 26.53], [56.40, 26.50]]]}
    base_slick = OilSpillCandidate(
        detection_id="test_1",
        lon=56.405,
        lat=26.515,
        area_km2=1.2,
        perimeter_km=6.5,
        major_axis_km=3.0,
        minor_axis_km=0.4,
        major_axis_deg_180=10.0,
        elongation=7.5,
        compactness=0.35,
        filament_score=0.85,
        mean_vv_db=-23.5,
        min_vv_db=-25.0,
        bg_vv_db=-14.0,
        bg_1km_vv_db=-13.8,
        contrast_db=9.5,
        edge_sharpness_db_per_100m=3.8,
        bright_rim_excess_db=0.1,
        incidence_angle_deg=38.0,
        mean_vh_db=-28.0,
        confidence_score=0.0,
        confidence="low",
        low_wind_caveat=False,
        caveat_note="",
        geometry_wgs84=poly,
    )

    # Case A: favorable wind + vessel trail + shipping lane -> high confidence
    ship = ShipDetection("ship_1", 56.406, 26.535, 190.0, 35.0, 10.0, 12, 1.5, -4.5, 18.0, "VV+VH")
    infra = [ContextFeature("shipping_lane", "Hormuz TSS", 56.41, 26.52)]
    ctx = assess_slick_context(base_slick, [ship], infra)
    assert ctx.vessel_trail_aligned is True
    assert ctx.in_shipping_lane is True

    scored_high = score_slick_confidence(
        base_slick,
        wind=WindAssessment("s1_ocn_owi", 6.2, low_wind_risk=False),
        rain=RainAssessment("ok", "GPM_3IMERGHHE", 0.0, False, 0.1, False, "dry"),
        optical=OpticalAssessment("ok", 0.6, 0.9, False, "confirmed_sheen", 0.9, 0.02, 0.0, "clean"),
        context=ctx,
        cfg=LookalikeConfig(),
    )
    assert scored_high.confidence == "high"
    assert scored_high.score_breakdown["context_delta"] > 0.2
    assert scored_high.score_breakdown["wind_delta"] > 0.0

    # Case B: low wind + GPM rain + OLCI bloom -> penalized to low confidence
    scored_low = score_slick_confidence(
        base_slick,
        wind=WindAssessment("cmod5n_sar", 2.1, low_wind_risk=True),
        rain=RainAssessment("ok", "GPM_3IMERGHHE", 5.2, True, 1.8, True, "convective rain"),
        optical=OpticalAssessment("ok", 6.0, 0.8, True, "clear_no_sheen", 0.9, 0.002, 0.0, "bloom"),
        context=None,
        cfg=LookalikeConfig(),
    )
    assert scored_low.confidence == "low"
    assert scored_low.score_breakdown["wind_delta"] < -0.2
    assert scored_low.score_breakdown["rain_delta"] < -0.3
    assert scored_low.score_breakdown["optical_delta"] < -0.2


def test_end_to_end_synthetic() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        tif_path = tmp_dir / "hormuz_synth_20261120.tif"
        _make_synthetic_hormuz_tiff(tif_path)

        out_dir = tmp_dir / "output"
        cfg = PipelineConfig(
            zone_id="hormuz",
            ais_provider="none",
            output_dir=out_dir,
            enable_alerts=False,
            enable_publish_remote=False,
        )
        acq = datetime(2026, 11, 20, 14, 24, tzinfo=timezone.utc)
        summary = run_local_tiff(tif_path, cfg=cfg, acq_time_utc=acq, tiff_units="auto")

        assert summary["spill_count"] >= 2, f"Expected >= 2 slicks (filament + rain cell), got {summary}"
        assert summary["ship_count"] == 3, f"Expected 3 ships, got {summary['ship_count']}"

        run_dir = out_dir / f"local_{tif_path.stem}"
        fc = json.loads((run_dir / "detections.geojson").read_text())
        spills = [f for f in fc["features"] if f["properties"]["feature_type"] == "oil_spill_candidate"]
        ships = [f for f in fc["features"] if f["properties"]["feature_type"] == "vessel_detection"]
        assert len(spills) >= 2
        assert len(ships) == 3

        # Top ranked candidate should be the vessel-aligned elongated filament; rain cell ranked lower
        top = spills[0]["properties"]
        assert "score_breakdown" in top
        assert "lookalike_factors" in top
        assert top["lookalike_factors"]["context"]["vessel_trail_aligned"] is True
        assert top["confidence"] in {"high", "medium"}
        assert any(s["properties"]["lookalike_factors"]["rain"]["sar_rain_heuristic"] for s in spills)

        # AIS matching check
        ship_objs = [
            ShipDetection(
                detection_id=f"s{i}",
                lon=f["properties"]["lon"],
                lat=f["properties"]["lat"],
                estimated_length_m=f["properties"]["estimated_length_m"],
                estimated_width_m=f["properties"]["estimated_width_m"],
                heading_deg=f["properties"]["heading_deg_180"],
                pixel_count=f["properties"]["pixel_count"],
                peak_vv_db=f["properties"]["peak_vv_db"],
                peak_vh_db=f["properties"]["peak_vh_db"],
                snr_db=f["properties"]["snr_db"],
                trigger_band=f["properties"]["trigger_band"],
            )
            for i, f in enumerate(ships)
        ]
        ais_pos = [
            AISPosition(mmsi="422000001", lon=ship_objs[0].lon + 0.001, lat=ship_objs[0].lat, timestamp_utc=acq, ship_name="MT HORMUZ TEST"),
            AISPosition(mmsi="422000002", lon=ship_objs[1].lon, lat=ship_objs[1].lat - 0.001, timestamp_utc=acq, ship_name="MV GULF TEST"),
        ]
        ais_rep = _match_positions(ship_objs, ais_pos, acq, match_radius_m=1800.0, provider_label="test", timely_threshold_min=30.0)
        assert ais_rep.matched_count == 2
        assert ais_rep.dark_candidate_count == 1

        rep = generate_factual_report(
            date_str="2026-11-20",
            lat=ships[0]["properties"]["lat"],
            lon=ships[0]["properties"]["lon"],
            radius_km=20.0,
            claim_text="Reported sheen observed in shipping lane",
            output_dir=out_dir,
            query_catalog=False,
            query_gfw=False,
        )
        assert len(rep["local_runs"]) == 1


def test_pass_grouping() -> None:
    _, aoi_geom, _ = load_zone_geometry("hormuz")
    s1 = CatalogScene(
        product_id="p1",
        name="S1D_1",
        acq_start=datetime(2026, 11, 21, 2, 5, 50, tzinfo=timezone.utc),
        acq_end=datetime(2026, 11, 21, 2, 6, 15, tzinfo=timezone.utc),
        platform="S1D",
        relative_orbit=93,
        orbit_direction="DESCENDING",
        polarizations=["VV", "VH"],
        geometry=box(55.5, 25.5, 57.5, 27.5),
    )
    s2 = CatalogScene(
        product_id="p2",
        name="S1D_2",
        acq_start=datetime(2026, 11, 21, 2, 6, 15, tzinfo=timezone.utc),
        acq_end=datetime(2026, 11, 21, 2, 6, 40, tzinfo=timezone.utc),
        platform="S1D",
        relative_orbit=93,
        orbit_direction="DESCENDING",
        polarizations=["VV", "VH"],
        geometry=box(55.5, 24.5, 57.5, 25.6),
    )
    passes = group_scenes_into_passes([s1, s2], aoi_geom, min_overlap_km2=100.0)
    assert len(passes) == 1
    assert passes[0].pass_id == "20261121_S1D_R093_DES"
    assert len(passes[0].scenes) == 2


def test_cdse_sar_backscatter_omits_incidence_band() -> None:
    assert CDSE_SAR_BACKSCATTER_KWARGS["coefficient"] == "sigma0-ellipsoid"
    assert CDSE_SAR_BACKSCATTER_KWARGS["ellipsoid_incidence_angle"] is False
    assert CDSE_SAR_BACKSCATTER_KWARGS["noise_removal"] is True


def test_failed_job_report_empty_logs_includes_id_and_hint() -> None:
    class DummyJob:
        job_id = "j-26112313472843e79f808aaa8ec9cce0"

        def describe(self):
            return {"status": "error", "costs": 9, "usage": {"cpu": {"value": 5400}}}

        def logs(self, level=None):
            return []

    report = format_failed_job_report(DummyJob(), "tile_01")
    assert "j-26112313472843e79f808aaa8ec9cce0" in report
    assert "job.logs() returned no entries" in report
    assert "Hint:" in report
    assert "costs=9" in report


def test_estimate_iw_incidence_grid_desc_asc_and_fallback() -> None:
    # 3-pixel-wide geographic grid whose column centers sit on west, mid, east.
    width, height = 3, 2
    west, east = 55.0, 57.0
    dx = (east - west) / (width - 1)
    transform = Affine(dx, 0.0, west - 0.5 * dx, 0.0, -0.1, 27.0)
    crs = CRS.from_epsg(4326)

    desc = estimate_iw_incidence_grid(
        width, height, transform, crs, "DESCENDING", west, east
    )
    assert desc.shape == (height, width)
    # Pixel 0 is western (far, ~46°); pixel 2 is eastern (near, ~29°)
    assert abs(float(desc[0, 0]) - IW_INC_FAR_DEG) < 0.2
    assert abs(float(desc[0, 2]) - IW_INC_NEAR_DEG) < 0.2
    assert float(desc[0, 0]) > float(desc[0, 1]) > float(desc[0, 2])

    asc = estimate_iw_incidence_grid(
        width, height, transform, crs, "ASCENDING", west, east
    )
    assert abs(float(asc[0, 0]) - IW_INC_NEAR_DEG) < 0.2
    assert abs(float(asc[0, 2]) - IW_INC_FAR_DEG) < 0.2

    mid = estimate_iw_incidence_grid(width, height, transform, crs, "DESCENDING", None, None)
    assert abs(float(mid[0, 0]) - IW_INC_MID_DEG) < 1e-3
    assert abs(float(mid[0, 2]) - IW_INC_MID_DEG) < 1e-3


def test_pass_swath_lon_range() -> None:
    _, aoi_geom, _ = load_zone_geometry("hormuz")
    s1 = CatalogScene(
        product_id="p1",
        name="S1D_1",
        acq_start=datetime(2026, 11, 21, 2, 5, 50, tzinfo=timezone.utc),
        acq_end=datetime(2026, 11, 21, 2, 6, 15, tzinfo=timezone.utc),
        platform="S1D",
        relative_orbit=93,
        orbit_direction="DESCENDING",
        polarizations=["VV", "VH"],
        geometry=box(54.8, 25.5, 57.6, 27.5),
    )
    passes = group_scenes_into_passes([s1], aoi_geom, min_overlap_km2=100.0)
    assert len(passes) == 1
    swath = passes[0].swath_lon_range
    assert swath is not None
    assert abs(swath[0] - 54.8) < 1e-6
    assert abs(swath[1] - 57.6) < 1e-6



def test_imerg_fetch_is_cached() -> None:
    """A second slick in the same half-hour must not issue another HTTP request."""
    from unittest.mock import patch

    _IMERG_CACHE.clear()
    t = datetime(2026, 11, 21, 2, 6, tzinfo=timezone.utc)
    bbox1 = (56.4, 26.5, 56.5, 26.6)
    bbox2 = (56.6, 26.2, 56.7, 26.3)
    with patch("maritime_monitor.rain._earthdata_session", return_value=None):
        a = fetch_gpm_imerg_precip(bbox1, t)
        b = fetch_gpm_imerg_precip(bbox2, t)
    assert a == ("skipped", None, None)
    assert b == a
    # One cache entry covers the padded, snapped grid for this half-hour
    assert len(_IMERG_CACHE) == 1
    _IMERG_CACHE.clear()




if __name__ == "__main__":
    test_cmod5n_roundtrip()
    test_rain_and_optical_filters()
    test_confidence_scoring_rules()
    test_pass_grouping()
    test_cdse_sar_backscatter_omits_incidence_band()
    test_failed_job_report_empty_logs_includes_id_and_hint()
    test_estimate_iw_incidence_grid_desc_asc_and_fallback()
    test_pass_swath_lon_range()
    test_imerg_fetch_is_cached()
    test_end_to_end_synthetic()
    print("All synthetic & unit tests passed.")
