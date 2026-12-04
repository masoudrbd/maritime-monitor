"""ERA5 queue-timeout retries on the next run; a not-yet-released 400 waits 6 days."""
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

from maritime_monitor.v2 import index_build, state, wind_era5 as WE
from maritime_monitor.v2.settings import parse_utc, pipeline_cfg

PID = "20261126_S1D_R166_DES"
T_MID = datetime(2026, 11, 26, 2, 14, 49, tzinfo=timezone.utc)
NOTE_QUEUED = "ERA5 download was still queued after the wait limit; slicks use the radar-only wind gate and will be retried on the next scheduled run."
NOTE_UNRELEASED = "ERA5 not yet released for this pass; slicks use the radar-only wind gate and are re-processed when ERA5 arrives."


def test_wait_minutes_covers_a_long_cds_queue():
    era = pipeline_cfg()["era5"]
    assert era["wait_minutes"] == 90
    assert era["retry_after_days"] == 6
    assert pipeline_cfg()["limits"]["job_budget_minutes"] == 300


def test_mark_queue_timeout_retries_soon_and_not_released_waits_six_days():
    st = {"version": 1, "passes": {}}
    queued = state.mark(st, PID, "era5_pending", t_mid_utc="2026-11-26T02:14:49", era5_reason=WE.REASON_QUEUE_TIMEOUT)
    held = state.mark(st, "20261130_S1D_R057_ASC", "era5_pending", t_mid_utc="2026-11-30T14:16:15",
                      era5_reason=WE.REASON_NOT_RELEASED)
    other = state.mark(st, "20261202_S1C_R166_DES", "era5_pending", t_mid_utc="2026-12-02T02:14:43",
                       era5_reason=WE.REASON_UNAVAILABLE)
    plain = state.mark({"passes": {}}, PID, "era5_pending", t_mid_utc="2026-11-26T02:14:49")

    assert queued["era5_reason"] == "queue_timeout"
    assert queued["retry_after_utc"] != "2026-12-02T02:14:49Z"
    assert abs((datetime.now(timezone.utc) - parse_utc(queued["retry_after_utc"])).total_seconds()) < 5
    assert held["retry_after_utc"] == "2026-12-06T14:16:15Z"
    assert other["retry_after_utc"] == "2026-12-08T02:14:43Z"
    assert plain["retry_after_utc"] == "2026-12-02T02:14:49Z" and "era5_reason" not in plain

    now = datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc)
    found = [
        {"pass_id": PID, "t_mid_utc": "2026-11-26T02:14:49Z"},
        {"pass_id": "20261130_S1D_R057_ASC", "t_mid_utc": "2026-11-30T14:16:15Z"},
        {"pass_id": "20261202_S1C_R166_DES", "t_mid_utc": "2026-12-02T02:14:43Z"},
    ]
    assert [d["pass_id"] for d in state.todo(st, found, now=now)] == [PID]

    published = state.mark(st, PID, "published", t_mid_utc="2026-11-26T02:14:49", model_src="ERA5")
    assert "retry_after_utc" not in published and "era5_reason" not in published
    assert held["retry_after_utc"] == "2026-12-06T14:16:15Z"


def _pass_dir(tmp_path: Path) -> Path:
    d = tmp_path / "pass"
    d.mkdir()
    (d / "slicks_attributed.geojson").write_text(json.dumps({"features": [
        {"properties": {"likely_source": {"level": "high"}}}, {"properties": {}},
    ]}))
    (d / "vessels_v3b.geojson").write_text(json.dumps({"features": [{}, {}, {}]}))
    return d


def test_wind_note_queue_timeout_vs_not_released(tmp_path):
    d = _pass_dir(tmp_path)
    tmid = "2026-11-26T02:14:49Z"
    queued = index_build.build_entry(PID, tmid, d, "radar_only_ERA5_pending", era5_reason="queue_timeout")
    pending = index_build.build_entry(PID, tmid, d, "radar_only_ERA5_pending", era5_reason="not_released")
    other = index_build.build_entry(PID, tmid, d, "radar_only_ERA5_pending", era5_reason="unavailable")
    bare = index_build.build_entry(PID, tmid, d, "radar_only_ERA5_pending")
    era = index_build.build_entry(PID, tmid, d, "ERA5")
    assert queued["wind_note"] == NOTE_QUEUED == index_build.WIND_NOTE_QUEUE_TIMEOUT
    assert pending["wind_note"] == other["wind_note"] == bare["wind_note"] == NOTE_UNRELEASED
    assert "wind_note" not in era
    assert queued["wind_available"] is False and era["wind_available"] is True


class _HTTPError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def test_cds_failure_reason_400_is_not_released_other_errors_are_not():
    assert WE.cds_failure_reason(_HTTPError("400 Client Error: Bad Request")) == WE.REASON_NOT_RELEASED
    assert WE.cds_failure_reason(_HTTPError("invalid request", status_code=400)) == WE.REASON_NOT_RELEASED
    assert WE.cds_failure_reason(RuntimeError("None of the data you have requested is available yet")) == WE.REASON_NOT_RELEASED
    assert WE.cds_failure_reason(RuntimeError("dataset not available yet for this date")) == WE.REASON_NOT_RELEASED
    assert WE.cds_failure_reason(RuntimeError("500 Server Error")) == WE.REASON_UNAVAILABLE
    assert WE.cds_failure_reason(TimeoutError("The read operation timed out")) == WE.REASON_UNAVAILABLE
    chained = RuntimeError("giving up")
    chained.__cause__ = _HTTPError("Bad Request", status_code=400)
    assert WE.cds_failure_reason(chained) == WE.REASON_NOT_RELEASED


class _Result:
    def __init__(self, status, body=b"nc"):
        self.status = status
        self.body = body

    def download(self, path):
        Path(path).write_bytes(self.body)


def _client(monkeypatch, result_or_exc):
    class Client:
        def __init__(self, **kwargs):
            pass

        def submit(self, dataset, req):
            if isinstance(result_or_exc, BaseException):
                raise result_or_exc
            return result_or_exc

    mod = types.ModuleType("ecmwf")
    sub = types.ModuleType("ecmwf.datastores")
    sub.Client = Client
    monkeypatch.setitem(sys.modules, "ecmwf", mod)
    monkeypatch.setitem(sys.modules, "ecmwf.datastores", sub)
    monkeypatch.setattr(WE, "_cds_credentials", lambda: ("https://cds.example.invalid/api", "dummy-cds-key"))
    monkeypatch.setattr(WE.time, "sleep", lambda _s: None)


def test_fetch_era5_queue_timeout_not_released_and_cached_file(tmp_path, monkeypatch):
    _client(monkeypatch, _Result("accepted"))
    clock = {"t": 0.0}

    def tick():
        clock["t"] += 120.0
        return clock["t"]

    monkeypatch.setattr(WE.time, "time", tick)
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert files == [] and reason == WE.REASON_QUEUE_TIMEOUT

    _client(monkeypatch, _HTTPError('400 Client Error: None of the data you have requested is available yet', status_code=400))
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert files == [] and reason == WE.REASON_NOT_RELEASED

    _client(monkeypatch, _Result("failed"))
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=90)
    assert files == [] and reason == WE.REASON_UNAVAILABLE

    cached = tmp_path / f"{PID}_era5_0.nc"
    cached.write_bytes(b"already")
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert files == [cached] and reason is None

    monkeypatch.setattr(WE, "_cds_credentials", lambda: None)
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path)
    assert files == [] and reason == WE.REASON_UNAVAILABLE


def test_fetch_era5_successful_download(tmp_path, monkeypatch):
    _client(monkeypatch, _Result("successful", b"netcdf-bytes"))
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert reason is None and len(files) == 1 and files[0].read_bytes() == b"netcdf-bytes"
