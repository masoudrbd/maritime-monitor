"""ERA5-pending passes stay retryable until max_retry_days, after the catalogue lookback."""
from datetime import datetime, timedelta, timezone

import pytest
import requests

from maritime_monitor.v2 import state
from maritime_monitor.v2.settings import paths

PID = "20261126_S1D_R166_DES"
T_MID = datetime(2026, 11, 26, 2, 14, 49, tzinfo=timezone.utc)
T_MID_S = "2026-11-26T02:14:49"
RETRY_AFTER = "2026-12-02T02:14:49Z"
# t_mid + discovery lookback (10 days) is 02:14:49Z on 6 Dec, which is 03:14 Europe/Rome (CET).
LOOKBACK_END = T_MID + timedelta(days=10)
# The state-file deadline is the existing max_retry_days (21), not the 10-day search window.
DEADLINE = T_MID + timedelta(days=21)


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _st(**rows: dict) -> dict:
    return {"version": 1, "passes": rows}


def _pending(t_mid: str = T_MID_S, retry_after: str = RETRY_AFTER, status: str = "era5_pending") -> dict:
    return {"status": status, "t_mid_utc": t_mid, "retry_after_utc": retry_after,
            "model_src": "radar_only_ERA5_pending", "attempts": 2}


def _ids(st: dict, found: list[dict], now: datetime) -> list[str]:
    return [d["pass_id"] for d in state.todo(st, found, now=now)]


def test_pending_pass_survives_the_catalogue_lookback():
    """Empty catalogue: the 10-day search no longer returns 26 Nov, the state file still does."""
    st = _st(**{PID: _pending()})
    just_after_rome = LOOKBACK_END + timedelta(seconds=11)  # 03:15 Europe/Rome on 6 Dec
    run5 = datetime(2026, 12, 4, 19, 4, 58, tzinfo=timezone.utc)
    for now in (run5, just_after_rome, DEADLINE):
        found = state.todo(st, [], now=now)
        assert [d["pass_id"] for d in found] == [PID]
        d = found[0]
        assert d["date_rome"] == "2026-11-26"
        assert d["orbit"] == 166
        assert d["direction"] == "DESCENDING"
        assert d["platform"] == "S1D"
        assert d["t_mid_utc"] == T_MID_S
        assert d["slices"] == []


def test_not_due_yet_and_past_the_21_day_deadline_are_left_out():
    st = _st(**{PID: _pending()})
    before_retry = datetime(2026, 12, 2, 2, 14, 48, tzinfo=timezone.utc)
    assert _ids(st, [], before_retry) == []
    assert _ids(st, [], DEADLINE) == [PID]
    assert _ids(st, [], DEADLINE + timedelta(seconds=1)) == []


def test_other_pending_pass_keeps_its_own_retry_date():
    """30 Nov is still inside a 10-day search on 6 Dec, but it is not due until 14:16Z."""
    nov30 = "20261130_S1D_R057_ASC"
    st = _st(**{
        PID: _pending(),
        nov30: _pending("2026-11-30T14:16:15", "2026-12-06T14:16:15Z"),
    })
    morning = datetime(2026, 12, 6, 2, 15, tzinfo=timezone.utc)
    assert _ids(st, [], morning) == [PID]
    afternoon = datetime(2026, 12, 6, 14, 16, 15, tzinfo=timezone.utc)
    assert _ids(st, [], afternoon) == [PID, nov30]


def test_published_and_waiting_failed_passes_are_not_added_from_state():
    now = LOOKBACK_END + timedelta(days=1)
    st = _st(**{
        PID: {"status": "published", "t_mid_utc": T_MID_S, "model_src": "ERA5", "attempts": 1},
        # failed, but its backoff has not run out yet
        "20261120_S1C_R166_DES": {"status": "failed", "t_mid_utc": "2026-11-20T02:14:44", "attempts": 1,
                                  "fail_count": 1, "next_retry_utc": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")},
        # gave up: never added again
        "20261118_S1D_R057_ASC": {"status": "failed_skipped", "t_mid_utc": "2026-11-18T14:16:15", "attempts": 5,
                                  "fail_count": 5},
    })
    assert _ids(st, [], now) == []


def test_catalogue_hit_is_not_duplicated_and_keeps_its_slices():
    st = _st(**{PID: _pending()})
    cat = {"pass_id": PID, "t_mid_utc": T_MID_S + "Z", "slices": ["S1D_IW_GRDH_1SDV_example"]}
    found = state.todo(st, [cat], now=datetime(2026, 12, 6, 2, 15, tzinfo=timezone.utc))
    assert found == [cat]


def test_new_pass_stays_ahead_of_an_old_pending_rerun():
    st = _st(**{PID: _pending()})
    new = {"pass_id": "20261206_S1D_R057_ASC", "t_mid_utc": "2026-12-06T14:16:15Z"}
    now = datetime(2026, 12, 6, 16, 0, tzinfo=timezone.utc)
    assert _ids(st, [new], now) == ["20261206_S1D_R057_ASC", PID]


def test_due_reruns_are_oldest_first_whether_or_not_the_catalogue_returned_them():
    dec2 = "20261202_S1C_R166_DES"
    st = _st(**{
        dec2: _pending("2026-12-02T02:14:43", "2026-12-08T02:14:43Z"),
        PID: _pending(),
    })
    # Only the newer pass is still in the 10-day page. Both are due on 10 Dec.
    cat = {"pass_id": dec2, "t_mid_utc": "2026-12-02T02:14:43Z", "slices": ["kept"]}
    now = datetime(2026, 12, 10, 4, 30, tzinfo=timezone.utc)
    found = state.todo(st, [cat], now=now)
    assert [d["pass_id"] for d in found] == [PID, dec2]
    assert found[1] is cat


def test_sigma0_reuses_a_local_product_and_does_not_call_out(tmp_path, monkeypatch):
    """An ERA5 re-run must not range-read or open a credit-spending job when the cube is already on disk."""
    monkeypatch.setenv("MM_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("MM_SITE_DIR", str(tmp_path / "site"))

    def _no_network(*_a, **_k):
        raise AssertionError("sigma0 re-run contacted the network even though the local product exists")

    monkeypatch.setattr(requests, "post", _no_network)
    monkeypatch.setattr(requests, "get", _no_network)
    from maritime_monitor.v2.run import sigma0

    P = paths().ensure()
    tif = P.sigma0_tif(PID)
    tif.write_bytes(b"already-read")
    (P.logs / f"step2a_report_{PID}.json").write_text("{}")
    d = state.pass_from_state(PID, _pending())
    assert sigma0(d, "cdse_cog") == tif
    assert sigma0(d, "openeo") == tif
    assert tif.read_bytes() == b"already-read"


def test_pass_from_state_matches_the_free_cog_reader_arguments():
    d = state.pass_from_state(PID, _pending())
    assert d["date_rome"] == "2026-11-26"
    assert d["direction"] in ("ASCENDING", "DESCENDING")
    assert isinstance(d["orbit"], int)


@pytest.mark.parametrize("now", [
    datetime(2026, 12, 4, 13, 56, 11, tzinfo=timezone.utc),
    datetime(2026, 12, 4, 16, 0, 1, tzinfo=timezone.utc),
    datetime(2026, 12, 4, 19, 4, 58, tzinfo=timezone.utc),
    LOOKBACK_END + timedelta(minutes=1),
    datetime(2026, 12, 10, 4, 30, tzinfo=timezone.utc),
])
def test_due_pending_pass_is_selected_at_several_frozen_times(now):
    """26 Nov's retry_after is 2 Dec, so every clock here is after it and before the 21-day deadline."""
    assert _utc(now) < DEADLINE
    assert _ids(_st(**{PID: _pending()}), [], now) == [PID]
