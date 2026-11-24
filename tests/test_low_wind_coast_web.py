"""Tests for low-wind policy, coastal buffering, OLCI default, and web export (0 credits)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from shapely.geometry import box, mapping

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from maritime_monitor.confidence import apply_low_wind_policy, score_slick_confidence  # noqa: E402
from maritime_monitor.config import LookalikeConfig, PipelineConfig, PRODUCT_NAME  # noqa: E402
from maritime_monitor.detectors.oil_spill import OilSpillCandidate  # noqa: E402
from maritime_monitor.land_mask import filter_coastal_slicks  # noqa: E402
from maritime_monitor.pipeline import _format_alert_message  # noqa: E402
from maritime_monitor.web_export import slim_feature, write_detections_web  # noqa: E402
from maritime_monitor.wind import WindAssessment  # noqa: E402


def _slick(lon: float, lat: float, area: float = 2.0, conf: str = "high", geom=None) -> OilSpillCandidate:
    if geom is None:
        geom = mapping(box(lon - 0.01, lat - 0.01, lon + 0.01, lat + 0.01))
    return OilSpillCandidate(
        detection_id="t1",
        lon=lon,
        lat=lat,
        area_km2=area,
        perimeter_km=6.0,
        major_axis_km=2.0,
        minor_axis_km=0.4,
        major_axis_deg_180=10.0,
        elongation=5.0,
        compactness=0.3,
        filament_score=0.7,
        mean_vv_db=-23.0,
        min_vv_db=-25.0,
        bg_vv_db=-14.0,
        bg_1km_vv_db=-14.0,
        contrast_db=8.0,
        edge_sharpness_db_per_100m=3.0,
        bright_rim_excess_db=0.1,
        incidence_angle_deg=38.0,
        mean_vh_db=-28.0,
        confidence_score=0.8,
        confidence=conf,
        low_wind_caveat=False,
        caveat_note="",
        geometry_wgs84=geom,
    )


def test_olci_disabled_by_default() -> None:
    assert LookalikeConfig().enable_olci_chl is False
    assert PipelineConfig().lookalike.enable_olci_chl is False
    assert PipelineConfig().coastal_buffer_m == 1000.0
    assert "GulfWatch" not in PRODUCT_NAME
    assert "Maritime Environmental Monitor" in PRODUCT_NAME


def test_low_wind_marks_unreliable_and_skips_alerts() -> None:
    slick = _slick(56.4, 26.5)
    # Favorable local morphology score, but scene wind is 1.8 m/s
    scored = score_slick_confidence(
        slick,
        wind=WindAssessment("cmod5n_sar_1km", 2.4, low_wind_risk=True),
        scene_wind=WindAssessment("cmod5n_sar", 1.8, low_wind_risk=True),
        cfg=LookalikeConfig(),
    )
    assert scored.local_wind_ms == 2.4
    assert scored.low_wind_unreliable is True
    assert scored.low_wind_caveat is True
    # Confidence may be downgraded by the wind penalty, but the flag is independent
    assert "low_wind_unreliable" in (scored.caveat_note or "")

    # Scene 1.8 m/s even if a stale local value is higher
    other = _slick(56.4, 26.5)
    apply_low_wind_policy(
        other,
        local_wind=WindAssessment("cmod5n", 5.0, low_wind_risk=False),
        scene_wind=WindAssessment("scene", 1.8, low_wind_risk=True),
    )
    assert other.low_wind_unreliable is True
    assert other.local_wind_ms == 5.0

    # Favorable wind stays alertable
    ok = _slick(56.4, 26.5)
    apply_low_wind_policy(
        ok,
        local_wind=WindAssessment("cmod5n", 6.0, low_wind_risk=False),
        scene_wind=WindAssessment("scene", 6.2, low_wind_risk=False),
    )
    assert ok.low_wind_unreliable is False

    summary = {
        "pass_id": "TEST",
        "aoi_name": "Test",
        "zone_id": "hormuz",
        "acq_rome": "2026-11-23 15:24 CET",
        "acq_utc": "2026-11-23T14:24:40Z",
        "platform": "S1D",
        "relative_orbit": 130,
        "orbit_direction": "ASCENDING",
        "spill_count": 3,
        "high_conf_spills": 2,
        "med_conf_spills": 1,
        "high_conf_spills_alertable": 0,
        "med_conf_spills_alertable": 0,
        "low_wind_unreliable_count": 3,
        "ship_count": 10,
        "ais_matched": 0,
        "dark_vessel_candidates": 0,
        "ais_only_count": 0,
        "wind_summary": "1.8 m/s",
        "ais": {"note": "none"},
    }
    title, msg, high = _format_alert_message(summary, {})
    assert high is False
    assert "Maritime Environmental Monitor" in title
    assert "GulfWatch" not in title
    assert "not alerted" in msg


def test_coastal_buffer_drops_shore_slicks() -> None:
    land = box(55.4, 26.7, 56.4, 27.0)  # stand-in for Qeshm
    # Slick hugging the south coast of the island
    hugging = _slick(55.8, 26.69, geom=mapping(box(55.6, 26.68, 56.0, 26.78)))
    offshore = _slick(56.4, 26.40, geom=mapping(box(56.38, 26.38, 56.42, 26.42)))
    kept, dropped = filter_coastal_slicks([hugging, offshore], land, buffer_m=1000.0)
    ids_kept = {s.lon for s in kept}
    ids_dropped = {s.lon for s in dropped}
    assert hugging.lon in ids_dropped
    assert offshore.lon in ids_kept
    assert len(dropped) == 1
    assert len(kept) == 1


def test_web_slim_geojson_only_high_med_and_ships(tmp_path: Path | None = None) -> None:
    from tempfile import TemporaryDirectory

    features = [
        {
            "type": "Feature",
            "geometry": mapping(box(56.0, 26.0, 56.05, 26.04)),
            "properties": {
                "feature_type": "oil_spill_candidate",
                "detection_id": "s_high",
                "confidence": "high",
                "area_km2": 12.5,
                "local_wind_ms": 1.8,
                "low_wind_unreliable": True,
                "nearest_ship_km": 2.2,
            },
        },
        {
            "type": "Feature",
            "geometry": mapping(box(56.2, 26.2, 56.21, 26.21)),
            "properties": {
                "feature_type": "oil_spill_candidate",
                "detection_id": "s_low",
                "confidence": "low",
                "area_km2": 0.2,
            },
        },
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [56.1, 26.1]},
            "properties": {
                "feature_type": "vessel_detection",
                "detection_id": "ship_1",
                "ais_status": "ais_matched",
                "matched_mmsi": "422000001",
            },
        },
    ]
    # low slick omitted
    assert slim_feature(features[1]) is None
    slim = slim_feature(features[0])
    assert slim is not None
    assert set(slim["properties"]) >= {"id", "type", "confidence", "area_km2", "wind", "ais_status", "mmsi"}
    assert slim["properties"]["type"] == "slick"
    assert slim["properties"]["id"] == "s_high"
    assert slim["properties"]["wind"] == 1.8
    ship = slim_feature(features[2])
    assert ship["properties"]["type"] == "ship"
    assert ship["properties"]["mmsi"] == "422000001"
    assert ship["properties"]["ais_status"] == "ais_matched"

    with TemporaryDirectory() as tmp:
        path = write_detections_web(Path(tmp) / "detections_web.geojson", features)
        fc = json.loads(path.read_text())
        types = [f["properties"]["type"] for f in fc["features"]]
        assert types == ["slick", "ship"]
        assert fc["features"][0]["properties"]["confidence"] == "high"


if __name__ == "__main__":
    test_olci_disabled_by_default()
    test_low_wind_marks_unreliable_and_skips_alerts()
    test_coastal_buffer_drops_shore_slicks()
    test_web_slim_geojson_only_high_med_and_ships()
    print("Low-wind, coastal, and web-export tests passed.")
