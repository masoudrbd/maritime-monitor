from datetime import datetime, timedelta, timezone

from maritime_monitor.v2 import ais_match as A

T = datetime(2026, 11, 20, 2, 14, 44, tzinfo=timezone.utc)


def _vessel(lon, lat, i):
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]}, "properties": {"id": f"v{i}"}}


def _track(mmsi, lon0, lat0, dlon_per_min, minutes, sog=None, cog=None):
    return [A.Fix(mmsi, lon0 + dlon_per_min * m, lat0, T + timedelta(minutes=m), sog, cog) for m in minutes]


def test_interpolation_linear_between_fixes():
    tr = _track("1", 56.0, 26.0, 0.001, [-2, 3])
    fx, off, interp = A.interpolate(tr, T, 10)
    assert interp and abs(fx.lon - 56.0) < 1e-9 and abs(off - 2.0) < 1e-9


def test_dead_reckoning_and_gap_gate():
    # one fix 5 min before, 12 kn due east -> ~1852 m east at T
    tr = [A.Fix("2", 56.0, 26.0, T - timedelta(minutes=5), 12.0, 90.0)]
    fx, off, _ = A.interpolate(tr, T, 10)
    d = A.haversine_m(56.0, 26.0, fx.lon, fx.lat)
    assert abs(d - 1852.0) < 5 and fx.lon > 56.0 and abs(off - 5) < 1e-9
    assert A.interpolate([A.Fix("3", 56, 26, T - timedelta(minutes=20))], T, 10) is None


def test_match_one_to_one_with_distance_gate():
    fc = {"features": [_vessel(56.0, 26.0, 1), _vessel(56.0005, 26.0, 2), _vessel(57.0, 26.5, 3)]}
    fixes = _track("A", 56.0001, 26.0, 0.0, [-1, 1]) + _track("B", 56.3, 26.0, 0.0, [-1, 1])
    fixes += [A.Fix(f"F{i}", 55.0, 25.0, T) for i in range(30)]  # coverage elsewhere
    rep = A.match(fc, fixes, T, dist_gate_m=1000, max_gap_min=10, min_positions=20)
    p = [f["properties"] for f in fc["features"]]
    assert p[0]["ais_status"] == "ais_matched" and p[0]["ais"]["mmsi"] == "A"
    assert p[1]["ais_status"] == "no_ais_broadcast_observed"  # A already used (one-to-one)
    assert p[2]["ais_status_label"] == "not broadcasting AIS in the received data"
    assert rep["matched"] == 1 and rep["unmatched"] == 2


def test_sparse_coverage_is_unverified():
    fc = {"features": [_vessel(56.0, 26.0, 1)]}
    A.match(fc, _track("A", 56.0, 26.0, 0.0, [0]), T, 1000, 10, 20)
    assert fc["features"][0]["properties"]["ais_status"] == "unverified"


def test_off_by_default(tmp_path):
    import json
    p = tmp_path / "v.geojson"
    p.write_text(json.dumps({"type": "FeatureCollection", "features": [_vessel(56, 26, 1)]}))
    rep = A.annotate_pass(p, "2026-11-20T02:14:44", (53.85, 24.09, 58.49, 27.78))
    props = json.loads(p.read_text())["features"][0]["properties"]
    assert rep["status"] == "off" and props["ais"] == {} and props["ais_status_label"] == "AIS not yet checked"


def test_stub_providers_need_key(monkeypatch):
    monkeypatch.delenv("AIS_API_KEY", raising=False)
    import pytest
    with pytest.raises(RuntimeError):
        A.VesselFinderStub().positions(T, (0, 0, 1, 1), 30)
    monkeypatch.setenv("AIS_API_KEY", "x")
    with pytest.raises(NotImplementedError):
        A.MarineTrafficStub().positions(T, (0, 0, 1, 1), 30)


def test_recorded_adapter_reads_window(tmp_path):
    import gzip, json
    d = tmp_path / "20261120_S1C_R166_DES"; d.mkdir()
    (d / "manifest.json").write_text(json.dumps({"window_start_utc": "2026-11-20T01:40:00Z", "window_end_utc": "2026-11-20T02:50:00Z"}))
    rows = [{"mmsi": "9", "lon": 56.0, "lat": 26.0, "timestamp_utc": "2026-11-20T02:14:00Z"},
            {"mmsi": "9", "lon": 60.0, "lat": 26.0, "timestamp_utc": "2026-11-20T02:14:00Z"}]  # outside bbox
    with gzip.open(d / "positions.jsonl.gz", "wt") as f:
        f.write("\n".join(json.dumps(r) for r in rows))
    fx = A.RecordedAISStream(tmp_path).positions(T, (53.85, 24.09, 58.49, 27.78), 30)
    assert len(fx) == 1 and fx[0].mmsi == "9"
