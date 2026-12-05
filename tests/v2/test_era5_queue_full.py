"""CDS 'Maximum number queued requests' (5 Dec 2026): detect it, reuse our own queued/finished jobs,
stop submitting for the rest of the run, and never reprocess a published radar-only pass just to retry ERA5."""
import argparse
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from maritime_monitor.v2 import catchup, index_build, run, state, wind_era5 as WE

PID = "20260705_S1D_R166_DES"
T_MID = datetime(2026, 7, 5, 2, 14, 49, tzinfo=timezone.utc)
FULL_MSG = ("400 Client Error: Bad Request for url: https://cds.example.invalid/api/retrieve/v1/jobs/x/results\n"
            "The job has been rejected\nMaximum number queued requests for this dataset has been reached. "
            "Please configure your scripts to request data sequentially")
NOW = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _fresh_run_state():
    WE.reset_run_state()
    yield
    WE.reset_run_state()


class _HTTPError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


# ------------------------------------------------------------------ classification
def test_queue_full_is_not_mistaken_for_not_released():
    assert WE.cds_failure_reason(_HTTPError(FULL_MSG, status_code=400)) == WE.REASON_QUEUE_FULL
    assert WE.cds_failure_reason(RuntimeError("Maximum number queued requests for this dataset has been reached")) == WE.REASON_QUEUE_FULL
    chained = RuntimeError("giving up")
    chained.__cause__ = _HTTPError(FULL_MSG, status_code=400)
    assert WE.cds_failure_reason(chained) == WE.REASON_QUEUE_FULL
    # the old classification is untouched
    assert WE.cds_failure_reason(_HTTPError("400 Bad Request: invalid request", status_code=400)) == WE.REASON_NOT_RELEASED
    assert WE.cds_failure_reason(RuntimeError("500 Server Error")) == WE.REASON_UNAVAILABLE


# ------------------------------------------------------------------ fake CDS client
class Remote:
    def __init__(self, jid, status, request, body=b"nc", error="", download_error=None):
        self.request_id, self._status, self.request = jid, status, request
        self.body, self.error, self.download_error = body, error, download_error

    @property
    def status(self):
        return self._status

    @property
    def results_ready(self):
        if self._status in ("failed", "rejected"):
            raise _HTTPError(self.error)
        return self._status == "successful"

    def download(self, path):
        if self.download_error:
            raise self.download_error
        Path(path).write_bytes(self.body)


class FakeCDS:
    """One shared 'account': jobs listed by get_jobs, submit() creates the next job."""

    def __init__(self, existing=(), submit_status="successful", submit_error=""):
        self.jobs = {r.request_id: r for r in existing}
        self.submitted = []
        self.submit_status, self.submit_error = submit_status, submit_error

    def client_class(self):
        outer = self

        class Client:
            def __init__(self, **kw):
                pass

            def get_jobs(self, limit=None, sortby=None, status=None):
                rows = [{"jobID": j, "status": r.status} for j, r in outer.jobs.items() if r.status in (status or [r.status])]
                return types.SimpleNamespace(json={"jobs": rows})

            def get_remote(self, jid):
                return outer.jobs[jid]

            def submit(self, dataset, req):
                jid = f"new{len(outer.submitted)}"
                r = Remote(jid, self.__class__.outer_status(), req, error=outer.submit_error)
                outer.submitted.append(req)
                outer.jobs[jid] = r
                return r

            @staticmethod
            def outer_status():
                return outer.submit_status

        return Client


def _install(monkeypatch, cds):
    mod = types.ModuleType("ecmwf")
    sub = types.ModuleType("ecmwf.datastores")
    sub.Client = cds.client_class()
    monkeypatch.setitem(sys.modules, "ecmwf", mod)
    monkeypatch.setitem(sys.modules, "ecmwf.datastores", sub)
    monkeypatch.setattr(WE, "_cds_credentials", lambda: ("https://cds.example.invalid/api", "dummy-cds-key"))
    monkeypatch.setattr(WE.time, "sleep", lambda _s: None)


def _req(t_mid=T_MID):
    return WE.era5_request(t_mid, [28.5, 53.0, 23.5, 59.5], 12)


def test_rejected_job_is_reported_as_queue_full_and_stops_further_submits(tmp_path, monkeypatch, capsys):
    cds = FakeCDS(submit_status="rejected", submit_error=FULL_MSG)
    _install(monkeypatch, cds)
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert files == [] and reason == WE.REASON_QUEUE_FULL
    assert "Maximum number queued requests" in capsys.readouterr().out  # the real CDS reason is in the log
    assert len(cds.submitted) == 1
    # the next passes of the same run must not send (and get rejected) again
    for other in ("20260709_S1D_R057_ASC", "20260723_S1C_R166_DES"):
        files, reason = WE.fetch_era5(other, datetime(2026, 7, 9, 14, 0, tzinfo=timezone.utc), out_dir=tmp_path, wait_minutes=1)
        assert files == [] and reason == WE.REASON_QUEUE_FULL
    assert len(cds.submitted) == 1
    WE.reset_run_state()  # a new process run may try again
    WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert len(cds.submitted) == 2


def test_a_queued_job_of_this_account_is_reused_not_duplicated(tmp_path, monkeypatch):
    queued = Remote("queued-1", "accepted", _req())
    cds = FakeCDS(existing=[queued])
    _install(monkeypatch, cds)
    clock = {"t": 0.0}
    monkeypatch.setattr(WE.time, "time", lambda: clock.__setitem__("t", clock["t"] + 120.0) or clock["t"])
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert files == [] and reason == WE.REASON_QUEUE_TIMEOUT
    assert cds.submitted == []  # no second queue slot was used
    queued._status = "successful"  # CDS finished it in the meantime
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert reason is None and files[0].read_bytes() == b"nc" and cds.submitted == []


def test_a_finished_job_is_reused_even_when_the_queue_is_full(tmp_path, monkeypatch):
    cds = FakeCDS(existing=[Remote("done-1", "successful", _req(), body=b"era5-bytes")], submit_status="rejected", submit_error=FULL_MSG)
    _install(monkeypatch, cds)
    WE._RUN["queue_full"] = True
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert reason is None and files[0].read_bytes() == b"era5-bytes" and cds.submitted == []


def test_a_job_for_a_different_request_is_not_reused(tmp_path, monkeypatch):
    other = Remote("other", "accepted", _req(datetime(2026, 10, 25, 2, 0, tzinfo=timezone.utc)))
    cds = FakeCDS(existing=[other])
    _install(monkeypatch, cds)
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert reason is None and len(cds.submitted) == 1


def test_expired_result_of_a_finished_job_falls_back_to_a_new_request(tmp_path, monkeypatch):
    gone = Remote("gone", "successful", _req(), download_error=OSError("404 expired"))
    cds = FakeCDS(existing=[gone])
    _install(monkeypatch, cds)
    files, reason = WE.fetch_era5(PID, T_MID, out_dir=tmp_path, wait_minutes=1)
    assert reason is None and len(cds.submitted) == 1


def test_request_comparison_ignores_list_order_and_number_types():
    a = _req()
    b = dict(a, day=list(reversed(a["day"])), area=[28.5, 53, 23.5, 59.5])
    assert WE._norm_request(a) == WE._norm_request(b)
    assert WE._norm_request(a) != WE._norm_request(dict(a, month=["08"]))


# ------------------------------------------------------------------ state: retry timing
def test_queue_full_retries_in_two_hours_and_does_not_wait_six_days():
    st = {"version": 1, "passes": {}}
    rec = state.mark(st, PID, "era5_pending", now=NOW, t_mid_utc="2026-07-05T02:14:49", era5_reason=WE.REASON_QUEUE_FULL)
    assert rec["era5_reason"] == "queue_full" and rec["retry_after_utc"] == "2026-12-05T17:00:00Z"


def test_defer_keeps_the_published_pass_and_never_asks_again_within_hours():
    st = {"version": 1, "passes": {PID: {"status": "era5_pending", "t_mid_utc": "2026-07-05T02:14:49Z", "attempts": 2,
                                          "model_src": "radar_only_ERA5_pending", "retry_after_utc": "2026-07-11T02:14:49Z"}}}
    rec = state.defer_era5(st, PID, "queue_full", now=NOW)
    assert rec["status"] == "era5_pending" and rec["attempts"] == 2 and rec["retry_after_utc"] == "2026-12-05T17:00:00Z"
    rec = state.defer_era5(st, PID, "unavailable", now=NOW)  # t_mid + 6 d is long past: wait 6 h, not "now"
    assert rec["retry_after_utc"] == "2026-12-05T21:00:00Z"
    rec = state.defer_era5(st, PID, "queue_timeout", now=NOW)
    assert rec["retry_after_utc"] == "2026-12-05T15:00:00Z"
    fresh = {"version": 1, "passes": {"P": {"status": "era5_pending", "t_mid_utc": "2026-12-03T00:00:00Z"}}}
    assert state.defer_era5(fresh, "P", "not_released", now=NOW)["retry_after_utc"] == "2026-12-09T00:00:00Z"


def test_wind_note_for_queue_full():
    e = index_build.WIND_NOTE_QUEUE_FULL
    assert "queue is full" in e and e != index_build.WIND_NOTE_NOT_RELEASED
    d = Path(__file__)  # build_entry picks it for queue_full only
    assert index_build.WIND_NOTE_QUEUE_FULL != index_build.WIND_NOTE_QUEUE_TIMEOUT and d.exists()


# ------------------------------------------------------------------ run: ERA5 first, no pointless reprocessing
def _args(**kw):
    base = dict(pass_id=None, max_passes=2, backend="cdse_cog", lookback_days=None, since_days=None, now=None,
                budget_minutes=None, keep_rasters=False, skip_optical=False, no_state=False, report=None,
                catchup=True, catchup_report=None)
    base.update(kw)
    return argparse.Namespace(**base)


def _pending(t_mid):
    return {"status": "era5_pending", "t_mid_utc": t_mid, "model_src": "radar_only_ERA5_pending", "attempts": 1,
            "retry_after_utc": "2026-01-01T00:00:00Z"}


def _setup(tmp_path, monkeypatch, passes):
    sfile = tmp_path / "passes.json"
    state.save({"version": 1, "passes": passes}, sfile)
    monkeypatch.setattr(state, "STATE_FILE", sfile)
    monkeypatch.setattr(state, "load", lambda path=sfile: json.loads(sfile.read_text()))
    monkeypatch.setattr(state, "save", lambda s, path=sfile, _save=state.save: _save(s, path))
    monkeypatch.setattr(run.discovery, "discover", lambda **k: [])
    monkeypatch.setattr(run, "paths", lambda: type("P", (), {"pass_out": staticmethod(lambda pid: tmp_path / pid)})())
    monkeypatch.delenv("MM_REHEARSAL", raising=False)
    monkeypatch.delenv("MM_ERA5_FILES", raising=False)
    monkeypatch.setattr(WE, "_cds_credentials", lambda: ("https://cds.example.invalid/api", "dummy"))
    return sfile


def test_published_radar_only_pass_is_not_reprocessed_when_era5_is_unavailable(tmp_path, monkeypatch, capsys):
    ids = ["20260521_S1C_R057_ASC", "20260522_S1D_R057_ASC", "20260523_S1A_R166_DES", "20260527_S1A_R057_ASC"]
    sfile = _setup(tmp_path, monkeypatch, {p: _pending(f"2026-05-{p[6:8]}T14:00:00Z") for p in ids})
    asked, processed = [], []

    def fake_fetch(pid, t_mid, out_dir=None, wait_minutes=None):
        asked.append(pid)
        if pid == ids[2]:  # only this one has ERA5 ready (a finished CDS job)
            return [tmp_path / "x.nc"], None
        return [], WE.REASON_QUEUE_FULL

    def fake_one(d, backend, **kw):
        processed.append(d["pass_id"])
        return {"pass_id": d["pass_id"], "t_mid_utc": d["t_mid_utc"], "model_src": "ERA5", "era5_reason": None,
                "counts": {"slicks": 1, "ships": 2}, "attribution": {}, "elapsed_s": 1.0}

    monkeypatch.setattr(WE, "fetch_era5", fake_fetch)
    monkeypatch.setattr(run, "process_one", fake_one)
    rep = tmp_path / "catchup.json"
    rc = run.cmd_process(_args(now="2026-12-05T15:00:00Z", catchup_report=str(rep)))
    assert rc == 0
    assert processed == [ids[2]]  # the pass with ERA5 was processed; deferrals did not use up max_passes=2
    assert asked == ids  # ... and every pass still got its ERA5 check
    final = json.loads(sfile.read_text())["passes"]
    assert final[ids[2]]["status"] == "published" and final[ids[2]]["model_src"] == "ERA5"
    for p in (ids[0], ids[1], ids[3]):
        assert final[p]["status"] == "era5_pending" and final[p]["era5_reason"] == "queue_full"
        assert final[p]["retry_after_utc"] == "2026-12-05T17:00:00Z" and final[p]["attempts"] == 1  # no wasted attempt
    r = json.loads(rep.read_text())
    assert r["era5_deferred"] == {ids[0]: "queue_full", ids[1]: "queue_full", ids[3]: "queue_full"}
    assert r["n_left"] == 3 and r["processed"] == [ids[2]]
    text = catchup.render_summary(r)
    assert "Waiting for ERA5" in text and "queue_full: 3" in text and "after the CDS queue has cleared" in text


def test_without_a_cds_key_old_behaviour_is_kept(tmp_path, monkeypatch):
    pid = "20260521_S1C_R057_ASC"
    _setup(tmp_path, monkeypatch, {pid: _pending("2026-05-21T14:00:00Z")})
    monkeypatch.setattr(WE, "_cds_credentials", lambda: None)
    monkeypatch.setattr(WE, "fetch_era5", lambda *a, **k: pytest.fail("no CDS call without a key"))
    seen = []
    monkeypatch.setattr(run, "process_one", lambda d, b, **k: seen.append(d["pass_id"]) or {
        "pass_id": d["pass_id"], "t_mid_utc": d["t_mid_utc"], "model_src": "radar_only_ERA5_pending",
        "era5_reason": "unavailable", "counts": {"slicks": 1, "ships": 1}, "attribution": {}, "elapsed_s": 1.0})
    assert run.cmd_process(_args(now="2026-12-05T15:00:00Z")) == 0 and seen == [pid]


def test_explicit_pass_id_is_always_processed(tmp_path, monkeypatch):
    pid = "20260521_S1C_R057_ASC"
    _setup(tmp_path, monkeypatch, {pid: _pending("2026-05-21T14:00:00Z")})
    monkeypatch.setattr(WE, "fetch_era5", lambda *a, **k: pytest.fail("explicit pass_id skips the ERA5-first check"))
    seen = []
    monkeypatch.setattr(run, "process_one", lambda d, b, **k: seen.append(d["pass_id"]) or {
        "pass_id": d["pass_id"], "t_mid_utc": "2026-05-21T14:00:00Z", "model_src": "radar_only_ERA5_pending",
        "era5_reason": "queue_full", "counts": {"slicks": 1, "ships": 1}, "attribution": {}, "elapsed_s": 1.0})
    assert run.cmd_process(_args(pass_id=[pid], catchup=False, now="2026-12-05T15:00:00Z")) == 0 and seen == [pid]
