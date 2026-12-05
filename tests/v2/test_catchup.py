"""Catch-up mode, data-only deploys and the failure notice."""
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from maritime_monitor.v2 import catchup, deploy_sftp, state

REPO = Path(__file__).resolve().parents[2]
WF = (REPO / ".github/workflows/pipeline_v2.yml").read_text()


def _job(name: str) -> str:
    """Text of one job in pipeline_v2.yml (from its key to the next top-level job key)."""
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][\w-]*:\n|\Z)", WF, re.S | re.M)
    assert m, name
    return m.group(1)


# ------------------------------------------------------------------ window parsing
def test_parse_catchup():
    assert catchup.parse_catchup("") is None
    assert catchup.parse_catchup("   ") is None
    assert catchup.parse_catchup("catchup=200") == 200
    assert catchup.parse_catchup(" catchup = 30 ") == 30
    for bad in ("since=21", "catchup", "catchup=0", "catchup=abc", "catchup=401", "200"):
        with pytest.raises(ValueError):
            catchup.parse_catchup(bad)


def test_parse_cli_prints_days_or_fails(capsys):
    assert catchup.main(["parse", "catchup=12"]) == 0
    assert capsys.readouterr().out.strip() == "12"
    assert catchup.main(["parse", ""]) == 0
    assert capsys.readouterr().out.strip() == ""
    assert catchup.main(["parse", "since=3"]) == 2


# ------------------------------------------------------------------ selection
def _pending(t_mid, retry_after):
    return {"status": "era5_pending", "t_mid_utc": t_mid, "retry_after_utc": retry_after,
            "model_src": "radar_only_ERA5_pending", "attempts": 1}


def test_catchup_reruns_radar_only_passes_of_any_age():
    now = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
    old = "20260801_S1C_R057_ASC"
    st = {"version": 1, "passes": {
        old: _pending("2026-08-01T14:15:55", "2026-08-07T14:15:55Z"),
        "20261202_S1C_R166_DES": _pending("2026-12-02T02:14:43", "2026-12-08T02:14:43Z"),  # not due yet
        "20261120_S1C_R166_DES": {"status": "published", "t_mid_utc": "2026-11-20T02:14:44"},
    }}
    found = [{"pass_id": "20260723_S1C_R166_DES", "t_mid_utc": "2026-07-23T02:14:44"},
             {"pass_id": "20261120_S1C_R166_DES", "t_mid_utc": "2026-11-20T02:14:44"}]
    normal = [d["pass_id"] for d in state.todo(st, found, now=now)]
    assert normal == ["20260723_S1C_R166_DES"]  # stale pending pass left out by scheduled runs
    full = [d["pass_id"] for d in state.todo(st, found, now=now, catchup=True)]
    assert full == ["20260723_S1C_R166_DES", old]


def test_catchup_report_counts_what_is_left(tmp_path):
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    st = {"passes": {
        "P1": {"status": "published"},
        "P2": {"status": "era5_pending", "retry_after_utc": "2026-12-04T23:00:00Z"},  # queue timeout: due now
        "P3": {"status": "failed", "attempts": 1, "fail_count": 1},
        "P4": {"status": "failed_skipped", "attempts": 5, "fail_count": 5},
    }}
    rep = catchup.write_report(tmp_path / "c.json", todo=["P1", "P2", "P3", "P4", "P5", "P6"],
                               done=[{"pass_id": "P1", "model_src": "ERA5"},
                                     {"pass_id": "P2", "model_src": "radar_only_ERA5_pending"}],
                               failed=["P3", "P4"], lookback_days=200, state=st, now=now)
    assert rep["left"] == ["P5", "P6", "P3", "P2"]
    assert rep["n_left"] == 4 and rep["failed_gave_up"] == ["P4"]
    assert json.loads((tmp_path / "c.json").read_text())["n_left"] == 4
    text = catchup.render_summary(rep)
    assert "Passes left: 4" in text and "Run the workflow again" in text
    done = catchup.write_report(tmp_path / "d.json", todo=["P1"], done=[{"pass_id": "P1", "model_src": "ERA5"}],
                                failed=[], lookback_days=200, state=st, now=now)
    assert done["n_left"] == 0 and "Passes left: 0" in catchup.render_summary(done)


# ------------------------------------------------------------------ data-only deploys
def _site(tmp_path, pid="20261202_S1C_R166_DES"):
    d = tmp_path / "site" / "data" / pid
    d.mkdir(parents=True)
    (d / "slicks_attributed.geojson").write_text("{}")
    (d / "index_entry.json").write_text(json.dumps(
        {"pass_id": pid, "date_utc": "2026-12-02T02:14:44Z", "files": {"slicks": f"{pid}/slicks_attributed.geojson"}}))
    return tmp_path / "site", pid


def test_plan_without_viewer_is_data_only(tmp_path):
    site, pid = _site(tmp_path)
    rels = [rel for _, rel in deploy_sftp.plan(site, [pid], with_viewer=False)]
    assert rels and all(r.startswith(f"data/{pid}/") for r in rels)


def test_viewer_upload_needs_the_explicit_opt_in(tmp_path, monkeypatch):
    site, pid = _site(tmp_path)
    monkeypatch.delenv("MM_DEPLOY_VIEWER", raising=False)

    def boom(*_a, **_k):
        raise AssertionError("connected without the viewer opt-in")

    monkeypatch.setattr(deploy_sftp, "connect", boom)
    with pytest.raises(deploy_sftp.DeployError, match="MM_DEPLOY_VIEWER"):
        deploy_sftp.deploy(site, [pid], "test", dry_run=False, with_viewer=True)
    with pytest.raises(deploy_sftp.DeployError, match="MM_DEPLOY_VIEWER"):
        deploy_sftp.deploy(site, [pid], rehearsal=True, dry_run=False, with_viewer=True)


def test_preview_folder_is_configurable_and_can_be_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_PREVIEW_REMOTE", "/preview-x/maritime-monitor/")
    assert deploy_sftp.rehearsal_destination() == ("test", "/preview-x/maritime-monitor")
    monkeypatch.setenv("MM_PREVIEW_REMOTE", "/maritime-monitor")
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.rehearsal_destination()
    monkeypatch.setenv("MM_PREVIEW_REMOTE", "skip")
    site, pid = _site(tmp_path)

    def boom(*_a, **_k):
        raise AssertionError("connected although the rehearsal upload is skipped")

    monkeypatch.setattr(deploy_sftp, "connect", boom)
    report = tmp_path / "deploy.json"
    rc = deploy_sftp.main(["--rehearsal", "--apply", "--site-dir", str(site), "--report", str(report)])
    assert rc == 0
    assert json.loads(report.read_text())["result"] == "SKIPPED"


def test_missing_preview_folder_becomes_a_data_only_folder(tmp_path, monkeypatch, capsys):
    from test_index_deploy import _FakeSftp

    monkeypatch.delenv("MM_PREVIEW_REMOTE", raising=False)
    monkeypatch.delenv("MM_DEPLOY_VIEWER", raising=False)
    site, pid = _site(tmp_path)
    fake = _FakeSftp({})  # preview folder deleted on the server
    monkeypatch.setattr(deploy_sftp, "connect", lambda: (type("T", (), {"close": lambda s: None})(), fake))
    rep = deploy_sftp.deploy(site, [pid], rehearsal=True, dry_run=False, backup_dir=tmp_path / "bk")
    assert rep["remote"] == "/preview-mem2/maritime-monitor" and rep["remote_folder_existed"] is False
    assert rep["viewer"] == "untouched"
    assert "data-only folder" in capsys.readouterr().out
    written = sorted(fake.files)
    assert written and all(k.startswith("/preview-mem2/maritime-monitor/data/") for k in written)


# ------------------------------------------------------------------ workflow wiring
def test_workflow_deploys_data_only_unless_opted_in():
    deploy = _job("deploy")
    assert "--with-viewer" not in deploy.replace('viewer=(--with-viewer)', "")
    assert "vars.MM_DEPLOY_VIEWER == '1'" in deploy
    assert "MM_PREVIEW_REMOTE: ${{ vars.MM_PREVIEW_REMOTE }}" in deploy


def test_workflow_catchup_wiring():
    check, process, alerts = _job("check"), _job("process"), _job("alerts")
    assert "maritime_monitor.v2.catchup parse" in check
    assert "--lookback-days \"$CATCHUP_DAYS\" --catchup" in check
    assert "--catchup --catchup-report" in process
    assert "needs.check.outputs.catchup_days == ''" in alerts  # catch-up never alerts (no push, no email)
    assert "MM_ERA5_WAIT_MINUTES" in process
    assert "timeout-minutes: 330" in process
    assert 'cron: "47 2,8,14,20 * * *"' in WF
    assert "days=200" in check and "skip_catchup" in check and "MM_CATCHUP" in check
    assert "MEM v2 catch-up" in WF
    # the catch-up cron is not in the hourly concurrency group
    assert "github.event.schedule == '17 * * * *'" in WF
    assert "github.event.schedule == '47 2,8,14,20 * * *' && '15'" in process
    assert "needs.check.outputs.n_todo != '0'" in WF  # empty backlog skips process/deploy


def test_state_is_committed_after_a_successful_live_upload():
    process, deploy = _job("process"), _job("deploy")
    assert "DEFER" in process and "contents: write" in deploy
    assert deploy.index("Deploy over SFTP") < deploy.index("Commit pass state (after the live upload)")
    assert WF.count("maritime_monitor.v2.state commit-push --kind passes") == 2
    assert "git pull --rebase" not in process and "git pull --rebase" not in deploy


def test_failure_notice_goes_to_ntfy_for_production_runs_only():
    job = _job("notify-failure")
    assert "failure() && !(github.event_name == 'workflow_dispatch' && inputs.rehearsal)" in job
    assert "needs: [check, process, deploy, alerts]" in job
    assert "maritime_monitor.v2.notices failure-alert" in job  # deduped, state-tracked (see test_hourly.py)
    assert "secrets.NTFY_TOPIC" in job and "RUN_URL" in job
