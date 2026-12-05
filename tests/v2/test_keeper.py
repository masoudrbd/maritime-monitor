"""GitHub-native keeper: decisions, chain, mutual revival, rehearsal safety."""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from maritime_monitor.v2 import keeper

REPO = Path(__file__).resolve().parents[2]
KWF = (REPO / ".github/workflows/keeper.yml").read_text()
PWF = (REPO / ".github/workflows/pipeline_v2.yml").read_text()
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)


def _iso(mins_ago):
    return (NOW - timedelta(minutes=mins_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(i, event, status, mins_ago, title="Maritime Environmental Monitor v2 pipeline", conclusion=""):
    return {"databaseId": i, "event": event, "status": status, "conclusion": conclusion,
            "createdAt": _iso(mins_ago), "displayTitle": title}


HOURLY = "MEM v2 hourly (dispatch)"
REH = "MEM v2 rehearsal"


# ------------------------------------------------------------------ decide()
def test_dispatches_when_no_hourly_run_in_70_minutes():
    runs = [run(1, "schedule", "completed", 84, conclusion="success")]
    go, why = keeper.decide(runs, NOW)
    assert go and "84 min ago" in why
    assert keeper.decide([], NOW)[0] is True  # nothing ever ran


def test_no_dispatch_when_the_cron_or_a_keeper_dispatch_ran_recently():
    assert not keeper.decide([run(1, "schedule", "completed", 40)], NOW)[0]
    assert not keeper.decide([run(2, "workflow_dispatch", "queued", 10, HOURLY)], NOW)[0]
    # a run that is still in progress counts as started
    assert not keeper.decide([run(3, "schedule", "in_progress", 65)], NOW)[0]
    assert keeper.decide([run(3, "schedule", "completed", 71)], NOW)[0]


def test_rehearsals_never_count_and_never_block():
    runs = [run(1, "workflow_dispatch", "in_progress", 5, REH), run(2, "schedule", "completed", 200)]
    go, _ = keeper.decide(runs, NOW)
    assert go  # a fresh rehearsal does not count as an hourly run, nor hold the keeper back


def test_no_dispatch_while_a_real_manual_run_is_active():
    runs = [run(1, "workflow_dispatch", "in_progress", 30)]  # e.g. the production catch-up
    go, why = keeper.decide(runs, NOW)
    assert not go and "manual run 1" in why
    # a finished manual run does not block
    assert keeper.decide([run(1, "workflow_dispatch", "completed", 30)], NOW)[0]
    # an old stuck run (older than 8 h) does not block
    assert keeper.decide([run(1, "workflow_dispatch", "in_progress", 9 * 60)], NOW)[0]


def test_kill_switch():
    go, why = keeper.decide([], NOW, killed=True)
    assert not go and "MM_KEEPER=off" in why


def test_an_hourly_dispatch_is_not_mistaken_for_a_manual_run():
    runs = [run(1, "workflow_dispatch", "in_progress", 5, HOURLY)]
    assert not keeper.decide(runs, NOW)[0]
    assert keeper.last_hourly_start(runs) is not None
    assert keeper.is_hourly_path(runs[0]) and not keeper.is_hourly_path(run(2, "workflow_dispatch", "queued", 1))


# ------------------------------------------------------------------ keeper liveness / revival
def test_keeper_alive_only_for_queued_or_running_runs():
    assert keeper.keeper_alive([run(1, "workflow_dispatch", "in_progress", 5)])
    assert keeper.keeper_alive([run(1, "workflow_dispatch", "queued", 1)])
    assert keeper.keeper_alive([run(1, "workflow_dispatch", "pending", 1)])
    assert not keeper.keeper_alive([run(1, "workflow_dispatch", "completed", 5, conclusion="success")])
    assert not keeper.keeper_alive([])
    assert not keeper.keeper_alive([run(7, "schedule", "in_progress", 5)], exclude_id=7)


class FakeGh:
    def __init__(self, runs, state="active"):
        self.runs, self.state, self.calls = runs, state, []

    def __call__(self, args, timeout=60):
        self.calls.append(args)
        out = ""
        if args[:2] == ["run", "list"]:
            import json
            out = json.dumps(self.runs.get(args[args.index("--workflow") + 1], []))
        elif args[0] == "api":
            out = self.state + "\n"
        return type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})()

    def dispatched(self):
        return [c for c in self.calls if c[:2] == ["workflow", "run"]]


def test_pipeline_revives_a_dead_keeper_but_not_a_live_one(monkeypatch):
    monkeypatch.delenv("MM_KEEPER", raising=False)
    dead = FakeGh({"keeper.yml": [run(1, "workflow_dispatch", "completed", 90, conclusion="success")]})
    monkeypatch.setattr(keeper, "_gh", dead)
    assert keeper.ensure_keeper("o/r", "main") is True
    d = dead.dispatched()
    assert len(d) == 1 and d[0][2] == "keeper.yml" and "chain=true" in d[0]
    live = FakeGh({"keeper.yml": [run(1, "workflow_dispatch", "in_progress", 10)]})
    monkeypatch.setattr(keeper, "_gh", live)
    assert keeper.ensure_keeper("o/r", "main") is False and not live.dispatched()


def test_keeper_restarts_a_stalled_pipeline_with_the_hourly_inputs(monkeypatch):
    monkeypatch.delenv("MM_KEEPER", raising=False)
    gh = FakeGh({"pipeline_v2.yml": [run(1, "schedule", "completed", 130)]})
    monkeypatch.setattr(keeper, "_gh", gh)
    res = keeper.tick("o/r", "main", now=NOW)
    assert res["dispatched"]
    (d,) = gh.dispatched()
    assert d[:3] == ["workflow", "run", "pipeline_v2.yml"] and "rehearsal=false" in d and "window=hourly" in d
    assert "rehearsal=true" not in d


def test_dry_run_dispatches_nothing_and_a_fresh_cron_run_means_no_dispatch(monkeypatch, capsys):
    monkeypatch.delenv("MM_KEEPER", raising=False)
    gh = FakeGh({"pipeline_v2.yml": [run(1, "schedule", "completed", 130)]})
    monkeypatch.setattr(keeper, "_gh", gh)
    keeper.tick("o/r", "main", dry_run=True, now=NOW)
    assert not gh.dispatched() and "DRY RUN would dispatch pipeline_v2.yml" in capsys.readouterr().out
    gh2 = FakeGh({"pipeline_v2.yml": [run(1, "schedule", "completed", 20)]})
    monkeypatch.setattr(keeper, "_gh", gh2)
    monkeypatch.setattr(keeper, "known_catchup_backlog", lambda now=None: False)
    assert keeper.tick("o/r", "main", now=NOW)["dispatched"] is False and not gh2.dispatched()


def test_unreadable_run_list_never_dispatches(monkeypatch):
    monkeypatch.setattr(keeper, "list_runs", lambda *a, **k: None)
    monkeypatch.setattr(keeper, "ensure_enabled", lambda *a, **k: "active")
    assert keeper.tick("o/r", "main")["dispatched"] is False


def test_a_workflow_disabled_for_inactivity_is_re_enabled_but_a_manual_disable_is_respected(monkeypatch):
    gh = FakeGh({}, state="disabled_inactivity")
    monkeypatch.setattr(keeper, "_gh", gh)
    keeper.ensure_enabled("keeper.yml", "o/r")
    assert ["workflow", "enable", "keeper.yml", "--repo", "o/r"] in gh.calls
    gh = FakeGh({}, state="disabled_manually")
    monkeypatch.setattr(keeper, "_gh", gh)
    keeper.ensure_enabled("keeper.yml", "o/r")
    assert not any(c[:2] == ["workflow", "enable"] for c in gh.calls)


def test_kill_switch_stops_dispatch_chain_and_revival(monkeypatch):
    monkeypatch.setenv("MM_KEEPER", "off")
    gh = FakeGh({"keeper.yml": [], "pipeline_v2.yml": []})
    monkeypatch.setattr(keeper, "_gh", gh)
    assert keeper.tick("o/r", "main", now=NOW)["dispatched"] is False
    assert keeper.ensure_keeper("o/r", "main") is False
    assert keeper.main(["chain", "--repo", "o/r"]) == 0
    assert not gh.dispatched()


def test_loop_ticks_several_times_within_a_cycle(monkeypatch):
    ticks = []
    monkeypatch.setattr(keeper, "tick", lambda *a, **k: ticks.append(1) or {})
    clock = {"t": 1000.0}
    monkeypatch.setattr(keeper.time, "time", lambda: clock["t"])

    def sleeper(s):
        clock["t"] += s

    keeper.loop("o/r", "main", cycle_min=55, interval_min=15, sleeper=sleeper)
    assert len(ticks) == 4  # t=0,15,30,45; the job then sleeps to 55 min and ends


# ------------------------------------------------------------------ workflow wiring
def _job(wf, name):
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][\w-]*:\n|\Z)", wf, re.S | re.M)
    assert m, name
    return m.group(1)


def test_keeper_workflow_is_a_single_instance_chain_with_its_own_schedules():
    assert 'cron: "41 * * * *"' in KWF and 'cron: "11 */2 * * *"' in KWF
    assert "workflow_dispatch:" in KWF
    assert "group: maritime-monitor-keeper" in KWF and "cancel-in-progress: false" in KWF
    job = _job(KWF, "keep")
    assert "actions: write" in job and "contents: write" not in job
    assert "timeout-minutes: 80" in job  # one ~55 min cycle, far below the 6 h limit
    assert "keeper loop" in job and "keeper chain" in job
    assert "if: always() && env.CHAIN == 'true' && env.DRY_RUN != 'true'" in job
    assert "MM_KEEPER: ${{ vars.MM_KEEPER }}" in job
    assert "MM_CATCHUP: ${{ vars.MM_CATCHUP }}" in job


def test_keeper_dry_run_neither_dispatches_nor_chains():
    assert "--dry-run" in KWF and "DRY_RUN != 'true'" in KWF
    # schedule events have no inputs: defaults must be 'chain on, dry run off'
    assert "github.event_name != 'workflow_dispatch' && 'true'" in KWF
    assert "github.event_name == 'workflow_dispatch' && inputs.dry_run && 'true' || 'false'" in KWF


def test_pipeline_check_job_revives_the_keeper_only_on_the_hourly_path():
    check = _job(PWF, "check")
    assert "keeper ensure-keeper" in check and "actions: write" in check
    i = check.index("Keep the keeper alive")
    seg = check[i:i + 900]
    assert "(github.event_name == 'schedule' && github.event.schedule == '17 * * * *') || (github.event_name == 'workflow_dispatch' && !inputs.rehearsal && inputs.window == 'hourly')" in seg
    assert "continue-on-error: true" in seg  # a keeper problem never fails the pipeline
    # not in process/deploy/alerts, and no rehearsal path
    for j in ("process", "deploy", "alerts"):
        assert "keeper" not in _job(PWF, j)
    # keeper.yml itself never passes rehearsal=true
    assert "rehearsal=true" not in KWF and "rehearsal=true" not in (REPO / "src/maritime_monitor/v2/keeper.py").read_text()


def test_keeper_module_is_stdlib_only_so_the_keeper_job_needs_no_pip():
    src = (REPO / "src/maritime_monitor/v2/keeper.py").read_text()
    for bad in ("import requests", "import yaml", "from shapely", "import numpy"):
        assert bad not in src
    assert "pip install" not in KWF


def test_rehearsal_only_shows_a_keeper_plan_and_probes_dispatch_with_a_non_recursive_child():
    check = _job(PWF, "check")
    plan = check[check.index("Keeper plan (rehearsal, logs only)"):]
    plan = plan[:plan.index("      - name: Dispatch probe")]
    assert "inputs.rehearsal" in plan and "--dry-run" in plan and "keeper tick" in plan
    probe = check[check.index("Dispatch probe"):]
    probe = probe[:probe.index("      - if: steps.guard")]
    assert "contains(inputs.window, 'dispatchprobe=1')" in probe and "inputs.rehearsal" in probe
    # the child is a rehearsal whose window carries no probe key
    assert "-f rehearsal=true" in probe and "dispatchprobe" not in probe.split("window=")[1].split("--")[0]
    from maritime_monitor.v2 import rehearsal
    assert rehearsal.parse_rehearsal_options("dispatchprobe=1")["dispatchprobe"] is True
    assert rehearsal.parse_rehearsal_clock("since=1;now=2026-12-01T12:00:00Z;dispatchprobe=1") == (1, "2026-12-01T12:00:00Z")
    import pytest
    with pytest.raises(ValueError):
        rehearsal.parse_rehearsal_options("dispatchprobe=2")


# ------------------------------------------------------------------ scheduled catch-up
CATCHUP = "MEM v2 catch-up"
SLOT = datetime(2026, 12, 5, 8, 47, tzinfo=timezone.utc)  # most recent slot at NOW 10:00Z


def test_catchup_cron_is_not_an_hourly_path():
    r = run(1, "schedule", "in_progress", 5, CATCHUP)
    assert keeper.is_catchup_path(r) and not keeper.is_hourly_path(r)
    assert keeper.is_hourly_path(run(2, "schedule", "completed", 5))
    assert not keeper.is_catchup_path(run(3, "workflow_dispatch", "queued", 1, HOURLY))
    assert keeper.is_catchup_path(run(4, "workflow_dispatch", "queued", 1, CATCHUP))


def test_decide_catchup_waits_for_the_cron_then_dispatches_when_the_slot_is_overdue():
    empty = []
    at_slot = SLOT
    just_after = SLOT + timedelta(minutes=10)
    overdue = SLOT + timedelta(minutes=41)  # 09:28Z
    # no dispatch during the grace window (the pipeline cron should fire)
    go, why = keeper.decide_catchup(empty, just_after, backlog=True)
    assert not go and "waiting for the scheduled catch-up cron" in why
    go, why = keeper.decide_catchup(empty, overdue, backlog=True)
    assert go and "overdue" in why and "never" in why
    # a cron (or dispatch) that already started this slot is enough
    started = [run(1, "schedule", "completed", int((NOW - SLOT).total_seconds() / 60), CATCHUP, conclusion="success")]
    # run() dates from NOW, so mins_ago ~73 for an 08:47 start at NOW=10:00; use createdAt of the slot
    started[0]["createdAt"] = SLOT.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert not keeper.decide_catchup(started, overdue, backlog=True)[0]


def test_decide_catchup_skips_empty_backlog_kill_switches_and_an_active_manual_run():
    overdue = SLOT + timedelta(minutes=41)
    go, why = keeper.decide_catchup([], overdue, backlog=False)
    assert not go and "backlog is empty" in why
    go, why = keeper.decide_catchup([], overdue, catchup_killed=True, backlog=True)
    assert not go and "MM_CATCHUP=off" in why
    go, why = keeper.decide_catchup([], overdue, killed=True, backlog=True)
    assert not go and "MM_KEEPER=off" in why
    active = [run(9, "workflow_dispatch", "in_progress", 10, CATCHUP)]
    go, why = keeper.decide_catchup(active, overdue, backlog=True)
    assert not go and "manual/catch-up run 9" in why
    # a running hourly run does not block the catch-up (runguard makes catch-up wait in the pipeline)
    hourly = [run(3, "schedule", "in_progress", 5)]
    go, _ = keeper.decide_catchup(hourly, overdue, backlog=True)
    assert go


def test_keeper_dispatches_catchup_with_production_inputs_when_the_slot_was_dropped(monkeypatch):
    monkeypatch.delenv("MM_KEEPER", raising=False)
    monkeypatch.delenv("MM_CATCHUP", raising=False)
    monkeypatch.setattr(keeper, "known_catchup_backlog", lambda now=None: True)
    # hourly cron ran recently, so this tick is only about catch-up
    gh = FakeGh({"pipeline_v2.yml": [run(1, "schedule", "completed", 20, conclusion="success")]})
    monkeypatch.setattr(keeper, "_gh", gh)
    overdue = SLOT + timedelta(minutes=50)
    res = keeper.tick("o/r", "main", now=overdue)
    assert res["catchup_dispatched"] and not res["dispatched"]
    (d,) = gh.dispatched()
    joined = " ".join(d)
    assert d[:3] == ["workflow", "run", "pipeline_v2.yml"]
    assert "rehearsal=false" in joined and "window=catchup=200" in joined
    assert "max_passes=15" in joined and "alerts=false" in joined
    assert "rehearsal=true" not in joined


def test_keeper_does_not_dispatch_catchup_when_backlog_is_empty(monkeypatch):
    monkeypatch.delenv("MM_KEEPER", raising=False)
    monkeypatch.delenv("MM_CATCHUP", raising=False)
    monkeypatch.setattr(keeper, "known_catchup_backlog", lambda now=None: False)
    gh = FakeGh({"pipeline_v2.yml": [run(1, "schedule", "completed", 20, conclusion="success")]})
    monkeypatch.setattr(keeper, "_gh", gh)
    overdue = SLOT + timedelta(minutes=50)
    res = keeper.tick("o/r", "main", now=overdue)
    assert not res["catchup_dispatched"] and "backlog is empty" in res["catchup_reason"]
    assert not gh.dispatched()


def test_when_hourly_and_catchup_are_both_due_hourly_goes_first(monkeypatch):
    monkeypatch.delenv("MM_KEEPER", raising=False)
    monkeypatch.delenv("MM_CATCHUP", raising=False)
    monkeypatch.setattr(keeper, "known_catchup_backlog", lambda now=None: True)
    gh = FakeGh({"pipeline_v2.yml": [run(1, "schedule", "completed", 130, conclusion="success")]})
    monkeypatch.setattr(keeper, "_gh", gh)
    overdue = SLOT + timedelta(minutes=50)
    res = keeper.tick("o/r", "main", now=overdue)
    assert res["dispatched"] and not res["catchup_dispatched"]
    (d,) = gh.dispatched()
    assert "window=hourly" in " ".join(d) and "catchup=" not in " ".join(d)
    assert "next tick" in res["catchup_reason"]


def test_catchup_kill_switch_does_not_stop_hourly_dispatch(monkeypatch):
    monkeypatch.delenv("MM_KEEPER", raising=False)
    monkeypatch.setenv("MM_CATCHUP", "off")
    monkeypatch.setattr(keeper, "known_catchup_backlog", lambda now=None: True)
    gh = FakeGh({"pipeline_v2.yml": [run(1, "schedule", "completed", 130, conclusion="success")]})
    monkeypatch.setattr(keeper, "_gh", gh)
    res = keeper.tick("o/r", "main", now=NOW)
    assert res["dispatched"] and not res["catchup_dispatched"]
    assert "MM_CATCHUP=off" in res["catchup_reason"]
    (d,) = gh.dispatched()
    assert "window=hourly" in " ".join(d)


def test_most_recent_catchup_slot_wraps_midnight():
    t = datetime(2026, 12, 6, 1, 0, tzinfo=timezone.utc)  # after 20:47, before 02:47
    assert keeper.most_recent_catchup_slot(t) == datetime(2026, 12, 5, 20, 47, tzinfo=timezone.utc)
    assert keeper.most_recent_catchup_slot(SLOT) == SLOT


def test_workflow_schedules_catchup_on_the_manual_group_with_no_alerts():
    assert f'cron: "{keeper.CATCHUP_CRON}"' in PWF
    # catch-up cron / dispatch share the manual group, not the hourly one
    assert "github.event.schedule == '17 * * * *'" in PWF
    assert "startsWith(inputs.window, 'catchup=')" in PWF
    assert "MEM v2 catch-up" in PWF
    assert "days=200" in PWF
    assert "skip_catchup" in PWF and "MM_CATCHUP" in PWF
    # 15 passes on the catch-up cron; alerts stay off when catchup_days is set
    assert "github.event.schedule == '47 2,8,14,20 * * *' && '15'" in PWF
    alerts = _job(PWF, "alerts")
    assert "needs.check.outputs.catchup_days == ''" in alerts
    # keeper never dispatches a rehearsal or an email-on catch-up
    src = (REPO / "src/maritime_monitor/v2/keeper.py").read_text()
    assert 'CATCHUP_FIELDS' in src and '"alerts": "false"' in src
    assert "rehearsal=true" not in KWF
