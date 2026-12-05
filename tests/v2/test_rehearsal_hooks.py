"""Rehearsal isolation and test-only hooks (forget / fail / stac429)."""
import json
import re
from pathlib import Path

import pytest

from maritime_monitor.v2 import http as cdse_http, rehearsal, run

REPO = Path(__file__).resolve().parents[2]
WF = (REPO / ".github/workflows/pipeline_v2.yml").read_text()
P1, P2 = "20261202_S1C_R166_DES", "20261130_S1D_R057_ASC"


def test_window_accepts_test_keys_and_old_parser_ignores_them():
    s = f"since=10;now=2026-12-02T06:00:00Z;forget={P1},{P2};fail={P2};stac429=2"
    o = rehearsal.parse_rehearsal_options(s)
    assert o == {"since": 10, "now": "2026-12-02T06:00:00Z", "forget": [P1, P2], "fail": [P2], "stac429": 2, "dispatchprobe": False}
    assert rehearsal.parse_rehearsal_clock(s) == (10, "2026-12-02T06:00:00Z")
    for bad in ("forget=", "fail=nope", "stac429=0", "stac429=99", "foo=1"):
        with pytest.raises(ValueError):
            rehearsal.parse_rehearsal_options(bad)


def test_test_keys_are_ignored_outside_a_rehearsal():
    env = {"MM_REHEARSAL_OPTS": f"forget={P1};fail={P1};stac429=3"}
    assert rehearsal.rehearsal_test_options(dict(env, MM_REHEARSAL="0")) == {}
    assert rehearsal.rehearsal_test_options(env) == {}
    got = rehearsal.rehearsal_test_options(dict(env, MM_REHEARSAL="1"))
    assert got == {"forget": [P1], "fail": [P1], "stac429": 3}
    # a production catch-up window is never read as test keys
    assert rehearsal.rehearsal_test_options({"MM_REHEARSAL": "0", "MM_REHEARSAL_OPTS": "catchup=200"}) == {}


def test_forget_and_stac429_apply_only_in_a_rehearsal(monkeypatch):
    st = {"version": 1, "passes": {P1: {"status": "published"}, P2: {"status": "published"}}}
    monkeypatch.setenv("MM_REHEARSAL", "0")
    monkeypatch.setenv("MM_REHEARSAL_OPTS", f"forget={P1};stac429=2")
    run._apply_test_options(st)
    assert P1 in st["passes"] and cdse_http._INJECT["n"] == 0
    monkeypatch.setenv("MM_REHEARSAL", "1")
    run._apply_test_options(st)
    assert P1 not in st["passes"] and P2 in st["passes"]
    assert cdse_http._INJECT["n"] == 2
    cdse_http.inject_failures(0)


def test_injected_429s_go_through_the_real_retry_path():
    class Ok:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            pass

        def json(self):
            return {"features": []}

    class Http:
        calls = 0

        def request(self, *a, **k):
            Http.calls += 1
            return Ok()

    slept = []
    cdse_http.inject_failures(2, match="stac")
    r = cdse_http.request("POST", "https://stac.dataspace.copernicus.eu/v1/search", http=Http(),
                          sleeper=slept.append, max_wait=60)
    assert r.json() == {"features": []} and Http.calls == 1 and len(slept) == 2 and min(slept) >= 2
    assert cdse_http._INJECT["n"] == 0


def test_forced_failure_records_retry_and_the_other_pass_still_finishes(tmp_path, monkeypatch):
    st = {"version": 1, "passes": {}}
    saved = {}
    monkeypatch.setenv("MM_REHEARSAL", "1")
    monkeypatch.setenv("MM_REHEARSAL_OPTS", f"fail={P2}")
    monkeypatch.setattr(run.state, "load", lambda: st)
    monkeypatch.setattr(run.state, "save", lambda s: saved.update(json.loads(json.dumps(s))))
    todo = [{"pass_id": P1, "t_mid_utc": "2026-12-02T02:14:43"}, {"pass_id": P2, "t_mid_utc": "2026-11-30T14:16:15"}]
    monkeypatch.setattr(run.state, "todo", lambda *a, **k: list(todo))
    monkeypatch.setattr(run.discovery, "discover", lambda **k: [])
    calls = []

    def fake_one(d, backend, **kw):
        calls.append(d["pass_id"])
        return {"pass_id": d["pass_id"], "t_mid_utc": d["t_mid_utc"], "model_src": "radar_only_ERA5_pending",
                "era5_reason": "not_released", "counts": {}, "elapsed_s": 1.0}

    monkeypatch.setattr(run, "process_one", fake_one)
    monkeypatch.setattr(run, "paths", lambda: type("P", (), {"pass_out": lambda self, p: tmp_path / p})())
    rc = run.main(["process", "--max-passes", "2", "--backend", "cdse_cog"])
    assert rc == 0
    assert calls == [P1]  # the forced pass never reached processing; the other one did
    assert st["passes"][P1]["status"] == "era5_pending"
    rec = st["passes"][P2]
    assert rec["status"] == "failed" and rec["fail_count"] == 1 and rec["next_retry_utc"]
    assert "forced failure" in rec["last_error"]


def _job(name):
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][\w-]*:\n|\Z)", WF, re.S | re.M)
    assert m, name
    return m.group(1)


def test_rehearsal_never_posts_to_the_real_ntfy_topics():
    alerts = _job("alerts")
    assert 'export NTFY_TOPIC="${MM_REHEARSAL_NTFY_TOPIC:-}"' in alerts
    assert alerts.index('export NTFY_TOPIC="${MM_REHEARSAL_NTFY_TOPIC:-}"') < alerts.index("alerts rehearse")
    assert "unset NTFY_TOPIC NTFY_TOKEN" in _job("process")
    assert "inputs.rehearsal)" in _job("notify-failure") or "inputs.rehearsal" in _job("notify-failure")
    assert "github.event_name == 'schedule'" in _job("discovery-notice")


def test_rehearsal_options_reach_the_check_and_process_steps():
    assert _job("check").count("MM_REHEARSAL_OPTS: ${{ inputs.window }}") == 1
    assert _job("process").count("MM_REHEARSAL_OPTS: ${{ inputs.window }}") == 1
    assert "MM_REHEARSAL: ${{ github.event_name == 'workflow_dispatch' && inputs.rehearsal && '1' || '0' }}" in _job("check")


def test_rehearsal_runs_do_not_make_the_hourly_run_step_aside():
    from datetime import datetime, timezone
    from maritime_monitor.v2 import runguard

    now = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)
    runs = [{"databaseId": 1, "event": "workflow_dispatch", "status": "in_progress", "createdAt": "2026-12-05T08:50:00Z",
             "displayTitle": "MEM v2 rehearsal"},
            {"databaseId": 2, "event": "workflow_dispatch", "status": "queued", "createdAt": "2026-12-05T08:55:00Z",
             "displayTitle": "Maritime Environmental Monitor v2 pipeline"}]
    assert [r["databaseId"] for r in runguard.active_runs(runs, "workflow_dispatch", now)] == [2]
    assert "run-name: ${{ github.event_name == 'workflow_dispatch' && inputs.rehearsal && 'MEM v2 rehearsal'" in WF


# ------------------------------------------------------------------ hourly through workflow_dispatch (external trigger)
def test_hourly_dispatch_counts_as_scheduled_for_the_guard():
    from datetime import datetime, timezone
    from maritime_monitor.v2 import runguard

    now = datetime(2026, 12, 5, 9, 30, tzinfo=timezone.utc)
    hourly = {"databaseId": 7, "event": "workflow_dispatch", "status": "in_progress",
              "createdAt": "2026-12-05T09:20:00Z", "displayTitle": "MEM v2 hourly (dispatch)"}
    manual = {"databaseId": 8, "event": "workflow_dispatch", "status": "in_progress",
              "createdAt": "2026-12-05T09:21:00Z", "displayTitle": "Maritime Environmental Monitor v2 pipeline"}
    assert [r["databaseId"] for r in runguard.active_runs([hourly, manual], "workflow_dispatch", now)] == [8]  # not a manual run
    assert [r["databaseId"] for r in runguard.active_runs([hourly, manual], "schedule", now)] == [7]          # a manual catch-up waits for it


def test_workflow_hourly_dispatch_wiring():
    assert "window == 'hourly'" in WF
    assert "run-name:" in WF and "MEM v2 hourly (dispatch)" in WF
    # same group as the cron, scheduled guard, skip-on-discovery-error, 2 passes, no catch-up parsing
    assert "((github.event_name == 'schedule' && github.event.schedule == '17 * * * *') || (github.event_name == 'workflow_dispatch' && !inputs.rehearsal && inputs.window == 'hourly')) && 'maritime-monitor-v2-scheduled'" in WF
    check = _job("check")
    assert 'if [ "$HOURLY" = 1 ]; then\n            python -m maritime_monitor.v2.runguard scheduled-check' in check
    assert 'if [ "$HOURLY" = 1 ]; then args+=(--on-error skip); fi' in check
    assert '[ "$HOURLY" != 1 ]; then\n            days=$(' in check
    assert "inputs.window == 'hourly'" in _job("discovery-notice")
    assert "&& '2' || (github.event_name == 'schedule' && github.event.schedule == '47 2,8,14,20 * * *' && '15') || inputs.max_passes || '2'" in _job("process")
