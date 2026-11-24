"""Unit tests for pass-timed AIS interpolation and CFAR matching (0 credits)."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from shapely.geometry import box

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from maritime_monitor.ais import (  # noqa: E402
    AISPosition,
    _match_positions,
    destination_point,
    haversine_m,
    interpolate_track,
    interpolate_positions,
    size_compatible,
)
from maritime_monitor.detectors.ship_cfar import ShipDetection  # noqa: E402
from maritime_monitor.pass_predictor import (  # noqa: E402
    group_segments_into_passes,
    infer_orbit_direction,
    parse_kml_segments,
)

UTC = timezone.utc
T0 = datetime(2026, 11, 23, 2, 6, 0, tzinfo=UTC)


def _ship(i: int, lon: float, lat: float, length_m: float = 80.0) -> ShipDetection:
    return ShipDetection(
        detection_id=f"ship_{i:02d}",
        lon=lon,
        lat=lat,
        estimated_length_m=length_m,
        estimated_width_m=16.0,
        heading_deg=90.0,
        pixel_count=8,
        peak_vv_db=-2.0,
        peak_vh_db=-12.0,
        snr_db=12.0,
        trigger_band="VV+VH",
    )


def test_infer_orbit_direction() -> None:
    # Footprint with long sides running south (descending)
    desc = [
        (56.0, 27.2),
        (57.0, 27.1),
        (56.9, 25.6),
        (55.9, 25.7),
        (56.0, 27.2),
    ]
    assert infer_orbit_direction(desc) == "DESCENDING"
    asc = [
        (56.0, 25.6),
        (57.0, 25.7),
        (56.9, 27.2),
        (55.9, 27.1),
        (56.0, 25.6),
    ]
    assert infer_orbit_direction(asc) == "ASCENDING"


def test_parse_kml_and_group_hormuz_fixture() -> None:
    kml = """<?xml version="1.0" encoding="iso-8859-1"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>
    <Placemark>
      <name>skip-ew</name>
      <ExtendedData>
        <Data name="SatelliteId"><value>S1D</value></Data>
        <Data name="Mode"><value>EW</value></Data>
        <Data name="OrbitRelative"><value>1</value></Data>
        <Data name="ObservationTimeStart"><value>2026-11-24T02:00:00</value></Data>
        <Data name="ObservationTimeStop"><value>2026-11-24T02:01:00</value></Data>
      </ExtendedData>
      <LinearRing><coordinates>56.0,26.0,0 57.0,26.0,0 57.0,27.0,0 56.0,27.0,0 56.0,26.0,0</coordinates></LinearRing>
    </Placemark>
    <Placemark>
      <name>iw-a</name>
      <ExtendedData>
        <Data name="SatelliteId"><value>S1D</value></Data>
        <Data name="Mode"><value>IW</value></Data>
        <Data name="Polarisation"><value>DV</value></Data>
        <Data name="OrbitRelative"><value>93</value></Data>
        <Data name="ObservationTimeStart"><value>2026-11-24T02:05:50</value></Data>
        <Data name="ObservationTimeStop"><value>2026-11-24T02:06:20</value></Data>
      </ExtendedData>
      <LinearRing>
        <coordinates>55.8,27.2,0 57.3,27.1,0 57.2,25.6,0 55.7,25.7,0 55.8,27.2,0</coordinates>
      </LinearRing>
    </Placemark>
    <Placemark>
      <name>iw-b</name>
      <ExtendedData>
        <Data name="SatelliteId"><value>S1D</value></Data>
        <Data name="Mode"><value>IW</value></Data>
        <Data name="Polarisation"><value>DV</value></Data>
        <Data name="OrbitRelative"><value>93</value></Data>
        <Data name="ObservationTimeStart"><value>2026-11-24T02:06:20</value></Data>
        <Data name="ObservationTimeStop"><value>2026-11-24T02:06:50</value></Data>
      </ExtendedData>
      <LinearRing>
        <coordinates>55.8,26.4,0 57.3,26.3,0 57.2,24.9,0 55.7,25.0,0 55.8,26.4,0</coordinates>
      </LinearRing>
    </Placemark>
  </Document>
</kml>
"""
    segs = parse_kml_segments(kml.encode("iso-8859-1"), iw_only=True)
    assert len(segs) == 2
    assert all(s.mode == "IW" and s.platform == "S1D" and s.relative_orbit == 93 for s in segs)
    aoi = box(55.10, 25.75, 57.15, 27.05)
    passes = group_segments_into_passes(segs, aoi, min_overlap_km2=50.0)
    assert len(passes) == 1
    p = passes[0]
    assert p.pass_id == "20261124_S1D_R093_DES"
    assert p.slices == 2
    assert p.orbit_direction == "DESCENDING"
    assert p.overlap_km2 > 50.0


def test_linear_interpolation() -> None:
    a = AISPosition("111", 56.00, 26.00, T0, sog_kn=10.0, cog_deg=90.0)
    b = AISPosition("111", 56.10, 26.10, T0 + timedelta(minutes=8), sog_kn=10.0, cog_deg=90.0)
    mid = interpolate_track([a, b], T0 + timedelta(minutes=4), max_gap_min=10.0)
    assert mid is not None
    assert mid.interpolated is True
    assert abs(mid.lon - 56.05) < 1e-6
    assert abs(mid.lat - 26.05) < 1e-6


def test_dead_reckon_sog_cog() -> None:
    # 12 kn due east for 5 minutes = 1.0 nautical mile = 1852 m
    origin = AISPosition("222", 56.00, 26.00, T0, sog_kn=12.0, cog_deg=90.0, ship_name="TEST EAST")
    est = interpolate_track([origin], T0 + timedelta(minutes=5), max_gap_min=10.0)
    assert est is not None
    dist = haversine_m(56.00, 26.00, est.lon, est.lat)
    assert abs(dist - 1852.0) < 30.0  # spherical approx tolerance
    assert est.lon > 56.00
    assert abs(est.lat - 26.00) < 0.002
    # Same destination helper, sanity
    lon2, lat2 = destination_point(56.00, 26.00, 1852.0, 90.0)
    assert haversine_m(56.00, 26.00, lon2, lat2) > 1800


def test_interpolation_gap_too_large() -> None:
    origin = AISPosition("333", 56.00, 26.00, T0, sog_kn=12.0, cog_deg=90.0)
    assert interpolate_track([origin], T0 + timedelta(minutes=15), max_gap_min=10.0) is None
    out = interpolate_positions([origin], T0 + timedelta(minutes=15), max_gap_min=10.0)
    assert out == []


def test_match_radius_size_and_ais_only() -> None:
    # 500 m is about 0.0045 deg latitude
    ships = [
        _ship(1, 56.00, 26.00, length_m=90.0),   # should match AIS A (~300 m away)
        _ship(2, 56.10, 26.10, length_m=80.0),   # 800+ m from any AIS → no broadcast observed
        _ship(3, 56.20, 26.20, length_m=70.0),   # near AIS C but length 400 m vs 70 m → reject, unmatched
    ]
    ais = [
        AISPosition("A", 56.002, 26.002, T0, ship_name="NEAR A", length_m=100.0),
        AISPosition("C", 56.201, 26.201, T0, ship_name="TOO BIG", length_m=400.0),
        AISPosition("D", 56.50, 26.50, T0, ship_name="AIS ONLY", length_m=120.0),
    ]
    # confirm distances
    assert haversine_m(ships[0].lon, ships[0].lat, ais[0].lon, ais[0].lat) < 500
    assert not size_compatible(70.0, 400.0)
    assert size_compatible(90.0, 100.0)

    rep = _match_positions(
        ships,
        ais,
        T0,
        match_radius_m=500.0,
        provider_label="test",
        timely_threshold_min=10.0,
        apply_size_check=True,
    )
    assert ships[0].ais_status == "ais_matched"
    assert ships[0].matched_mmsi == "A"
    assert ships[1].ais_status == "no_ais_broadcast_observed"
    assert ships[2].ais_status == "no_ais_broadcast_observed"
    assert rep.matched_count == 1
    assert rep.dark_candidate_count == 2
    assert rep.ais_only_count == 2  # C rejected by size, D never near a ship
    mmsi_only = {p.mmsi for p in rep.ais_only}
    assert mmsi_only == {"C", "D"}


if __name__ == "__main__":
    test_infer_orbit_direction()
    test_parse_kml_and_group_hormuz_fixture()
    test_linear_interpolation()
    test_dead_reckon_sog_cog()
    test_interpolation_gap_too_large()
    test_match_radius_size_and_ais_only()
    print("AIS interpolation & matching tests passed.")
