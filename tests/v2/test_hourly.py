"""Hourly pipeline: backoff, skip after N failures, per-pass isolation, deduped alerts, run guards."""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from maritime_monitor.v2 import notices, run, runguard, state

REPO = Path(__file__).resolve().parents[2]
WF = (REPO / ".github/workflows/pipeline_v2.yml").read_text()
T0 = datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)
PID = "20261203_S1C_R057_ASC"


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _st(**rows):
    return {"version": 1, "passes": rows}


# ------------------------------------------------------------------ backoff and skipping
def test_backoff_schedule_2_4_8_8():
    assert [state.backoff_hours(n) for n in (1, 2, 3, 4, 5, 9)] == [2, 4, 8, 8, 8, 8]


def test_failures_back_off_then_skip_after_five_tries():
    st = _st()
    now = T0
    waits = []
    for n in range(1, 6):
        rec = state.mark_failure(st, PID, RuntimeError(f"boom {n}\nline two"), now=now, t_mid_utc="2026-12-03T14:16:00")
        assert rec["fail_count"] == n and rec["attempts"] == n
        assert rec["last_error"] == f"RuntimeError: boom {n} line two"  # one line
        if n < 5:
            assert rec["status"] == "failed"
            waits.append(round((state.parse_utc(rec["next_retry_utc"]) - now).total_seconds() / 3600))
            now = state.parse_utc(rec["next_retry_utc"])
    assert waits == [2, 4, 8, 8]
    assert rec["status"] == "failed_skipped" and "next_retry_utc" not in rec
    assert (now - T0) == timedelta(hours=22)  # about a day from the first failure to giving up


def test_last_error_is_short():
    rec = state.mark_failure(_st(), PID, RuntimeError("x" * 1000), now=T0)
    assert len(rec["last_error"]) <= 200


def test_failed_pass_is_due_only_after_its_retry_time():
    st = _st()
    state.mark_failure(st, PID, "boom", now=T0, t_mid_utc="2026-12-03T14:16:00")
    found = []  # not in the catalogue lookback any more: still retried from the state file
    assert state.todo(st, found, now=T0 + timedelta(hours=1, minutes=59)) == []
    due = state.todo(st, found, now=T0 + timedelta(hours=2))
    assert [d["pass_id"] for d in due] == [PID]
    assert due[0]["t_mid_utc"] == "2026-12-03T14:16:00"


def test_failed_pass_from_the_catalogue_follows_the_same_clock():
    st = _st()
    state.mark_failure(st, PID, "boom", now=T0, t_mid_utc="2026-12-03T14:16:00")
    cat = {"pass_id": PID, "t_mid_utc": "2026-12-03T14:16:00", "slices": ["x"]}
    assert state.todo(st, [cat], now=T0 + timedelta(hours=1)) == []
    assert state.todo(st, [cat], now=T0 + timedelta(hours=3)) == [cat]


def test_skipped_pass_never_blocks_or_returns():
    st = _st()
    for _ in range(5):
        state.mark_failure(st, PID, "boom", now=T0, t_mid_utc="2026-12-03T14:16:00")
    far = T0 + timedelta(days=3)
    cat = {"pass_id": PID, "t_mid_utc": "2026-12-03T14:16:00"}
    assert state.todo(st, [cat], now=far) == []
    assert state.todo(st, [], now=far, catchup=True) == []


def test_failed_retry_goes_after_new_passes_and_era5_redos():
    OLDFAIL, REDO = "20261201_S1C_R166_DES", "20261128_S1D_R166_DES"
    st = _st(**{OLDFAIL: {"status": "failed", "t_mid_utc": "2026-12-01T02:00:00", "fail_count": 1, "attempts": 1,
                      "next_retry_utc": "2026-12-05T00:00:00Z"},
             REDO: {"status": "era5_pending", "t_mid_utc": "2026-11-28T02:00:00", "retry_after_utc": "2026-12-04T02:00:00Z",
                    "attempts": 1}})
    new = {"pass_id": "20261205_S1D_R166_DES", "t_mid_utc": "2026-12-05T02:00:00"}
    ids = [d["pass_id"] for d in state.todo(st, [new], now=T0)]
    assert ids == [new["pass_id"], REDO, OLDFAIL]


def test_nothing_due_means_nothing_to_do():
    """The hourly no-op case: all passes done, nothing pending or due."""
    st = _st(A={"status": "published", "t_mid_utc": "2026-12-03T14:16:00", "model_src": "ERA5"},
             B={"status": "era5_pending", "t_mid_utc": "2026-12-04T02:14:00", "retry_after_utc": "2026-12-10T02:14:00Z"},
             C={"status": "failed", "t_mid_utc": "2026-12-04T14:00:00", "fail_count": 2,
                "next_retry_utc": _iso(T0 + timedelta(hours=3))},
             D={"status": "failed_skipped", "t_mid_utc": "2026-12-01T02:00:00", "fail_count": 5})
    found = [{"pass_id": "A", "t_mid_utc": "2026-12-03T14:16:00"}, {"pass_id": "B", "t_mid_utc": "2026-12-04T02:14:00"}]
    assert state.todo(st, found, now=T0) == []


def test_failed_redo_of_a_live_pass_keeps_it_pending_then_skips():
    P = "20261126_S1D_R166_DES"
    st = _st(**{P: {"status": "era5_pending", "model_src": "radar_only_ERA5_pending", "t_mid_utc": "2026-11-26T02:14:49",
                "retry_after_utc": "2026-12-02T02:14:49Z", "attempts": 1}})
    rec = state.mark_failure(st, P, "cds down", now=T0)
    assert rec["status"] == "era5_pending"  # the radar-only version stays on the site
    assert rec["retry_after_utc"] == rec["next_retry_utc"] == _iso(T0 + timedelta(hours=2))
    assert state.todo(st, [], now=T0 + timedelta(hours=1)) == []
    assert [d["pass_id"] for d in state.todo(st, [], now=T0 + timedelta(hours=2))] == [P]
    for _ in range(4):
        rec = state.mark_failure(st, P, "cds down", now=T0)
    assert rec["status"] == "failed_skipped"


def test_success_clears_failure_bookkeeping():
    st = _st()
    state.mark_failure(st, PID, "boom", now=T0)
    rec = state.mark(st, PID, "published", now=T0, t_mid_utc="2026-12-03T14:16:00", model_src="ERA5")
    for k in ("fail_count", "last_error", "next_retry_utc", "failed_utc", "skip_notified_utc"):
        assert k not in rec


def test_merge_keeps_the_skipped_state_and_the_notice_stamp():
    skipped = {"status": "failed_skipped", "fail_count": 5, "updated_utc": "2026-12-05T09:00:00Z"}
    older = {"status": "failed", "fail_count": 4, "updated_utc": "2026-12-05T08:00:00Z"}
    m = state.merge_pass_states(_st(P=older), _st(P=skipped))
    assert m["passes"]["P"]["status"] == "failed_skipped"
    sent = dict(skipped, skip_notified_utc="2026-12-05T09:01:00Z", updated_utc="2026-12-05T08:30:00Z")
    m = state.merge_pass_states(_st(P=skipped), _st(P=sent))
    assert m["passes"]["P"]["skip_notified_utc"] == "2026-12-05T09:01:00Z"
    done = {"status": "published", "model_src": "ERA5", "updated_utc": "2026-12-05T10:00:00Z"}
    assert state.merge_pass_states(_st(P=skipped), _st(P=done))["passes"]["P"]["status"] == "published"


# ------------------------------------------------------------------ notices
class _Http:
    def __init__(self, code=200):
        self.code, self.calls = code, []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append((url, json))
        return type("R", (), {"status_code": self.code})()


def test_skip_notice_goes_out_once_to_the_base_topic():
    st = _st()
    for _ in range(5):
        state.mark_failure(st, PID, RuntimeError("sigma0 read failed"), now=T0)
    http = _Http()
    env = {"NTFY_TOPIC": "base-topic"}
    assert notices.notify_skipped(st, [PID], env=env, http=http, now=T0) == [PID]
    assert notices.notify_skipped(st, [PID], env=env, http=http, now=T0) == []  # stamped: no second notice
    assert len(http.calls) == 1
    url, body = http.calls[0]
    assert body["topic"] == "base-topic"  # base topic, not -all/-medium/-large
    assert PID in body["message"] and "5 tries" in body["message"] and "sigma0 read failed" in body["message"]
    assert st["passes"][PID]["skip_notified_utc"]


def test_skip_notice_failure_is_not_fatal_and_is_retried_later():
    st = _st()
    for _ in range(5):
        state.mark_failure(st, PID, "boom", now=T0)
    assert notices.notify_skipped(st, [PID], env={"NTFY_TOPIC": "t"}, http=_Http(500), now=T0) == []
    assert not st["passes"][PID].get("skip_notified_utc")
    assert notices.notify_skipped(st, [PID], env={}, http=_Http(), now=T0) == []  # no topic: nothing sent, no crash


NEEDS_DEPLOY = {"check": {"result": "success"}, "process": {"result": "success"}, "deploy": {"result": "failure"},
                "alerts": {"result": "skipped"}}


def test_failure_signature_names_the_failed_jobs():
    assert notices.failure_signature(NEEDS_DEPLOY) == "deploy"
    assert notices.failure_signature({"check": {"result": "failure"}, "process": {"result": "failure"}}) == "check+process"
    assert notices.failure_signature({}) == ""


def test_failure_alert_is_sent_once_per_six_hours_per_identical_failure(tmp_path):
    log = tmp_path / "notify_log.json"
    http, env = _Http(), {"NTFY_TOPIC": "t"}
    kw = dict(env=env, http=http)
    r1 = notices.run_failure_alert(NEEDS_DEPLOY, "https://run/1", "schedule", log, now=T0, **kw)
    assert r1["sent"] and r1["changed"] and len(http.calls) == 1
    assert http.calls[0][1]["title"] == "MEM pipeline failed" and "https://run/1" in http.calls[0][1]["message"]
    r2 = notices.run_failure_alert(NEEDS_DEPLOY, "https://run/2", "schedule", log, now=T0 + timedelta(hours=1), **kw)
    assert not r2["sent"] and r2["reason"] == "deduped" and not r2["changed"]
    r3 = notices.run_failure_alert(NEEDS_DEPLOY, "https://run/3", "schedule", log, now=T0 + timedelta(hours=5, minutes=59), **kw)
    assert not r3["sent"]
    other = dict(NEEDS_DEPLOY, deploy={"result": "success"}, check={"result": "failure"})
    r4 = notices.run_failure_alert(other, "https://run/4", "schedule", log, now=T0 + timedelta(hours=2), **kw)
    assert r4["sent"]  # a different failure is a different alert
    r5 = notices.run_failure_alert(NEEDS_DEPLOY, "https://run/5", "schedule", log, now=T0 + timedelta(hours=6), **kw)
    assert r5["sent"] and len(http.calls) == 3
    assert set(json.loads(log.read_text())["failure_alerts"]) == {"deploy", "check"}


def test_failed_send_is_not_recorded_so_the_next_run_tries_again(tmp_path):
    log = tmp_path / "n.json"
    r = notices.run_failure_alert(NEEDS_DEPLOY, "u", "schedule", log, now=T0, env={"NTFY_TOPIC": "t"}, http=_Http(500))
    assert not r["sent"] and not log.exists()


def test_notify_logs_merge_keeps_the_latest_time_per_signature():
    a = {"failure_alerts": {"deploy": "2026-12-05T08:00:00Z"}}
    b = {"failure_alerts": {"deploy": "2026-12-05T09:00:00Z", "check": "2026-12-05T07:00:00Z"}}
    assert state.merge_notify_logs(a, b)["failure_alerts"] == {"deploy": "2026-12-05T09:00:00Z", "check": "2026-12-05T07:00:00Z"}


# ------------------------------------------------------------------ run guards
def _run(i, event, status, age_h=0.5):
    return {"databaseId": i, "event": event, "status": status, "createdAt": _iso(T0 - timedelta(hours=age_h))}


def test_hourly_run_steps_aside_for_an_active_manual_run():
    runs = [_run(1, "workflow_dispatch", "in_progress"), _run(2, "schedule", "in_progress")]
    assert [r["databaseId"] for r in runguard.active_runs(runs, "workflow_dispatch", T0)] == [1]
    runs = [_run(3, "workflow_dispatch", "queued")]
    assert runguard.active_runs(runs, "workflow_dispatch", T0)  # a queued (pending) catch-up counts too
    done = [_run(4, "workflow_dispatch", "completed")]
    assert not runguard.active_runs(done, "workflow_dispatch", T0)


def test_a_stuck_old_run_does_not_freeze_the_pipeline():
    assert not runguard.active_runs([_run(5, "workflow_dispatch", "queued", age_h=9)], "workflow_dispatch", T0)


def test_a_run_ignores_itself():
    assert not runguard.active_runs([_run(6, "schedule", "in_progress")], "schedule", T0, exclude_id=6)


def test_guard_lets_the_run_go_when_the_run_list_is_unreadable(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(runguard, "list_runs", lambda *a, **k: None)
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert runguard.main(["scheduled-check"]) == 0
    assert "skip=0" in out.read_text()


def test_guard_skips_scheduled_run_while_manual_run_is_active(monkeypatch, tmp_path):
    monkeypatch.setattr(runguard, "list_runs", lambda *a, **k: [
        {"databaseId": 7, "event": "workflow_dispatch", "status": "in_progress",
         "createdAt": _iso(datetime.now(timezone.utc) - timedelta(minutes=20))}])
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert runguard.main(["scheduled-check"]) == 0
    assert "skip=1" in out.read_text()


# ------------------------------------------------------------------ one failing pass does not stop the rest
def _args(tmp_path, **kw):
    import argparse

    base = dict(pass_id=None, max_passes=5, backend="cdse_cog", lookback_days=None, since_days=None, now=None,
                budget_minutes=None, keep_rasters=False, skip_optical=False, no_state=False, report=None,
                catchup=False, catchup_report=None)
    base.update(kw)
    return argparse.Namespace(**base)


def test_one_failing_pass_does_not_stop_the_others(tmp_path, monkeypatch, capsys):
    sfile = tmp_path / "passes.json"
    st = _st(BAD={"status": "failed", "t_mid_utc": "2026-12-03T14:00:00", "attempts": 4, "fail_count": 4,
                  "next_retry_utc": "2026-12-05T00:00:00Z"})
    state.save(st, sfile)
    monkeypatch.setattr(state, "STATE_FILE", sfile)
    monkeypatch.setattr(state, "load", lambda path=sfile: json.loads(sfile.read_text()))
    monkeypatch.setattr(state, "save", lambda s, path=sfile, _save=state.save: _save(s, path))
    found = [{"pass_id": "GOOD1", "t_mid_utc": "2026-12-05T02:00:00"}, {"pass_id": "BROKEN", "t_mid_utc": "2026-12-05T01:00:00"},
             {"pass_id": "GOOD2", "t_mid_utc": "2026-12-04T14:00:00"}, {"pass_id": "BAD", "t_mid_utc": "2026-12-03T14:00:00"}]
    monkeypatch.setattr(run.discovery, "discover", lambda **k: found)
    monkeypatch.setattr(run, "paths", lambda: type("P", (), {"pass_out": staticmethod(lambda pid: tmp_path / pid)})())

    def fake_process_one(d, backend, **kw):
        if d["pass_id"] in ("BROKEN", "BAD"):
            raise RuntimeError("sigma0 read failed")
        return {"pass_id": d["pass_id"], "t_mid_utc": d["t_mid_utc"], "model_src": "ERA5", "era5_reason": None,
                "counts": {"slicks": 1, "ships": 2}, "attribution": {}, "elapsed_s": 1.0}

    monkeypatch.setattr(run, "process_one", fake_process_one)
    sent = []
    monkeypatch.setattr(notices, "publish", lambda title, msg, **k: sent.append((title, msg)) or True)
    monkeypatch.setenv("NTFY_TOPIC", "t")
    monkeypatch.delenv("MM_REHEARSAL", raising=False)
    now = datetime.now(timezone.utc)
    rc = run.cmd_process(_args(tmp_path, now=_iso(now)))
    assert rc == 0  # per-pass failures are not a pipeline failure: the deploy of the good passes goes ahead
    final = json.loads(sfile.read_text())["passes"]
    assert final["GOOD1"]["status"] == final["GOOD2"]["status"] == "published"
    assert final["BROKEN"]["status"] == "failed" and final["BROKEN"]["fail_count"] == 1
    assert final["BROKEN"]["next_retry_utc"] > _iso(now) and "sigma0 read failed" in final["BROKEN"]["last_error"]
    # BAD was on its 5th try: skipped, exactly one notice, stamped
    assert final["BAD"]["status"] == "failed_skipped" and final["BAD"]["skip_notified_utc"]
    assert len(sent) == 1 and "BAD" in sent[0][1]
    # next run: nothing due, no second notice
    rc = run.cmd_process(_args(tmp_path, now=_iso(now + timedelta(minutes=5))))
    assert rc == 0 and len(sent) == 1


# ------------------------------------------------------------------ workflow wiring
def _job(name: str) -> str:
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][\w-]*:\n|\Z)", WF, re.S | re.M)
    assert m, name
    return m.group(1)


def test_hourly_no_op_does_not_process_deploy_or_commit():
    process, deploy = _job("process"), _job("deploy")
    assert "needs.check.outputs.n_todo != '0'" in process
    assert "needs.process.outputs.has_passes == 'true'" in deploy
    assert "n_todo: ${{ steps.d.outputs.n_todo || '0' }}" in _job("check")  # skipped check = nothing to do
    assert "contents: write" not in _job("check")
    check = _job("check")
    for step in ("Run mode (catch-up?)", "Discover passes to process"):
        seg = check[check.index(step):]
        assert "steps.guard.outputs.skip != '1'" in seg.split("- name:")[0] or "if: steps.guard.outputs.skip != '1'" in seg[:200]


def test_catchup_run_counts_as_manual_for_the_guard():
    """A catch-up cron has event=schedule but must not look like the hourly path."""
    from maritime_monitor.v2.runguard import CATCHUP_TITLE, effective_event, active_runs
    r = _run(8, "schedule", "in_progress")
    r["displayTitle"] = CATCHUP_TITLE
    assert effective_event(r) == "workflow_dispatch"
    assert active_runs([r], "workflow_dispatch", T0)
    assert not active_runs([r], "schedule", T0)


def test_check_job_stays_cheap_light_installs_only_after_the_guard():
    check = _job("check")
    assert check.index("runguard") < check.index("pip install")
    assert "pip install -q requests shapely" in check and "requirements-v2" not in check


def test_scheduled_and_manual_runs_use_separate_groups_and_never_cancel():
    assert "cancel-in-progress: false" in WF and "cancel-in-progress: true" not in WF
    assert "maritime-monitor-v2-scheduled" in WF
    assert "runguard scheduled-check" in WF and "runguard manual-wait" in WF
    assert "actions: write" in _job("check")
    assert "maritime-monitor-v2-deploy" in _job("deploy")  # one upload at a time


def test_queued_runs_re_read_the_state_from_the_default_branch():
    for name in ("check", "process", "alerts"):
        job = _job(name)
        assert "Use the latest state from the default branch" in job
        assert "git checkout FETCH_HEAD -- state/v2/passes.json" in job


def test_notify_failure_is_deduped_and_state_tracked():
    job = _job("notify-failure")
    assert "notices failure-alert" in job and "toJSON(needs)" in job
    assert "commit-push --kind notify" in job and "state/v2/notify_log.json" in job


def test_process_step_gets_ntfy_for_the_skip_notice():
    process = _job("process")
    assert "NTFY_TOPIC: ${{ secrets.NTFY_TOPIC }}" in process
