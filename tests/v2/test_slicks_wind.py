import numpy as np

from maritime_monitor.v2 import wind_era5 as WE
from maritime_monitor.v2.slicks import is_c_candidate, low_model_wind


def test_low_model_wind_rule():
    assert low_model_wind({"wind_ms": 2.0, "wind_mean6h_ms": 4.0, "radar_wind_ms": 5.0}) is True
    assert low_model_wind({"wind_ms": 4.0, "wind_mean6h_ms": 2.5, "radar_wind_ms": 5.0}) is True
    assert low_model_wind({"wind_ms": 4.0, "wind_mean6h_ms": 4.0, "radar_wind_ms": 5.0}) is False
    assert low_model_wind({"wind_ms": 2.0, "wind_mean6h_ms": 2.0, "radar_wind_ms": 13.0}) is False
    assert low_model_wind({"wind_ms": None, "radar_wind_ms": 5.0}) is None


def test_official_c_rule():
    ok = dict(area_km2=1.2, contrast_db=4.5, nesz_margin_db=0.5, assess_frac_g={"C": 0.6})
    row = dict(ok)
    assert is_c_candidate(row)
    for k, bad in [("area_km2", 0.9), ("contrast_db", 3.9), ("nesz_margin_db", -0.1), ("assess_frac_g", {"C": 0.4})]:
        r = dict(ok); r[k] = bad
        assert not is_c_candidate(r), k


def test_gate_c_rescue_and_fallback():
    # gate C = gate A, plus rescue where radar wind < 3 but ERA5 now 3-12 and 6 h mean >= 3
    o = {"proxy45": np.array([[5.0, 2.0, 2.0, 2.0]]), "era5_speed": np.array([[5.0, 5.0, 2.0, np.nan]]),
         "era5_mean3h": np.array([[5.0, 5.0, 5.0, np.nan]]), "era5_mean6h": np.array([[5.0, 5.0, 5.0, np.nan]]),
         "era5_mean12h": np.array([[5.0, 5.0, 5.0, np.nan]]), "era5_min6h": np.array([[5.0, 5.0, 5.0, np.nan]]),
         "era5_min3h": np.array([[5.0, 5.0, 5.0, np.nan]]), "era5_min12h": np.array([[5.0, 5.0, 5.0, np.nan]]),
         "cmod_era5dir": np.array([[5.0, 2.0, 2.0, 2.0]])}
    valid = np.ones((1, 4), bool); nesz = np.ones((1, 4), bool)
    g = WE.make_gates(o, valid, nesz)
    assert g["A"].tolist() == [[True, False, False, False]]
    assert g["C"].tolist() == [[True, True, False, False]]


def test_era5_covers_needs_full_history():
    E = {"time_h": np.arange(100, 113, dtype=float)}
    assert WE.era5_covers(E, 112.25) is False  # needs hour 113
    E = {"time_h": np.arange(100, 114, dtype=float)}
    assert WE.era5_covers(E, 112.25) is True
    assert WE.era5_covers(None, 112.25) is False
