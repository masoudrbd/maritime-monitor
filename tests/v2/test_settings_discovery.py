from datetime import datetime, timezone

from maritime_monitor.v2 import discovery
from maritime_monitor.v2.settings import make_pass_id, parse_pass_id, rome_labels


def test_pass_id_roundtrip_and_rome_date():
    t = datetime(2026, 11, 20, 2, 14, 10, tzinfo=timezone.utc)
    pid = make_pass_id(t, "s1c", 166, "DESCENDING")
    assert pid == "20261120_S1C_R166_DES"
    info = parse_pass_id(pid)
    assert info["orbit"] == 166 and info["direction"] == "DESCENDING" and info["orbit_code"] == "R166_DES"
    # 23:30 UTC on 30 Nov is already 1 Dec in Rome
    assert make_pass_id(datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc), "S1D", 57, "ASCENDING").startswith("20261201_")


def test_rome_labels_match_published_format():
    long, short = rome_labels(datetime(2026, 11, 20, 2, 14, 44, tzinfo=timezone.utc))
    assert long == "2026-11-20 03:14 CET"
    assert short == "20 Nov 2026, 03:14 CET"


def test_pass_times_match_published_pass_times():
    ids = ["S1C_IW_GRDH_1SDV_20261120T021410_20261120T021439_010414_014D04_E71C_COG",
           "S1C_IW_GRDH_1SDV_20261120T021439_20261120T021504_010414_014D04_EC75_COG",
           "S1C_IW_GRDH_1SDV_20261120T021504_20261120T021518_010414_014D04_8E95_COG"]
    t = discovery.pass_times(ids)
    assert t == {"t_start_utc": "2026-11-20T02:14:10", "t_end_utc": "2026-11-20T02:15:18", "t_mid_utc": "2026-11-20T02:14:44"}


def test_group_passes_keeps_only_grid_orbits():
    def feat(pid, orbit, state):
        return {"id": pid, "geometry": {"type": "Polygon", "coordinates": [[[55, 25], [56, 25], [56, 26], [55, 26], [55, 25]]]},
                "properties": {"sar:instrument_mode": "IW", "sat:relative_orbit": orbit, "sat:orbit_state": state,
                               "start_datetime": "2026-11-20T02:14:10Z"}}
    fs = [feat("S1C_IW_GRDH_1SDV_20261120T021410_20261120T021439_010414_014D04_E71C_COG", 166, "descending"),
          feat("S1C_IW_GRDH_1SDV_20261120T021439_20261120T021504_010414_014D04_EC75_COG", 166, "descending"),
          feat("S1C_IW_GRDH_1SDV_20261120T021410_20261120T021439_010414_014D04_AAAA_COG", 130, "descending")]
    g = discovery.group_passes(fs)
    assert [p["pass_id"] for p in g] == ["20261120_S1C_R166_DES"]
    assert len(g[0]["slices"]) == 2
