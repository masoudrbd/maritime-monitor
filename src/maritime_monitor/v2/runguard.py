"""Keep scheduled and manual runs from overlapping.

Scheduled (hourly) runs and manual catch-up runs use different concurrency groups, because in one
group a queued hourly run would replace a pending manual catch-up run (GitHub keeps only one pending
run per group). Instead of the group, these guards keep them apart:

  scheduled-check  an hourly run exits as a no-op while a manual run is queued or running
  manual-wait      a manual production run waits (up to --timeout-min) for a running scheduled run

A run started by workflow_dispatch with window=hourly (an external trigger) is an hourly run: its run
name is "MEM v2 hourly (dispatch)" and it counts as scheduled here, not as manual.

Both read the run list with `gh run list` (needs GH_TOKEN and actions: read). If the list cannot be
read, the guard lets the run go ahead: the pipeline must never freeze because of a guard.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

ACTIVE = {"in_progress", "queued", "waiting", "pending", "requested"}
MAX_AGE_H = 8.0   # a run older than this is stuck, not active (jobs time out after 5.5 h)
HOURLY_TITLE = "MEM v2 hourly (dispatch)"   # hourly run started through workflow_dispatch window=hourly
REHEARSAL_TITLE = "MEM v2 rehearsal"   # run-name of rehearsals (pipeline_v2.yml); they never block real runs
CATCHUP_TITLE = "MEM v2 catch-up"     # scheduled catch-up cron, or dispatch with window=catchup=


def effective_event(r: dict) -> str | None:
    """'schedule' for the hourly cron and for an hourly run started by dispatch; the raw event otherwise.

    A catch-up run (cron or dispatch) counts as workflow_dispatch so it shares the manual
    concurrency group and so an hourly run steps aside while it is queued or running.
    """
    title = str(r.get("displayTitle") or "").lower()
    if CATCHUP_TITLE.lower() in title:
        return "workflow_dispatch"
    if HOURLY_TITLE.lower() in title:
        return "schedule"
    return r.get("event")


def active_runs(runs: list[dict], event: str, now: datetime, exclude_id: int | None = None,
                statuses=ACTIVE, max_age_h: float = MAX_AGE_H) -> list[dict]:
    out = []
    for r in runs:
        if effective_event(r) != event or r.get("status") not in statuses:
            continue
        if exclude_id is not None and int(r.get("databaseId", 0)) == int(exclude_id):
            continue
        if REHEARSAL_TITLE.lower() in str(r.get("displayTitle") or "").lower():
            continue  # preview-only rehearsal: separate group, separate deploy lock, no state push
        created = r.get("createdAt")
        if created:
            t = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if now - t > timedelta(hours=max_age_h):
                continue
        out.append(r)
    return out


def list_runs(workflow: str, repo: str | None = None, limit: int = 50) -> list[dict] | None:
    cmd = ["gh", "run", "list", "--workflow", workflow, "--limit", str(limit),
           "--json", "databaseId,event,status,createdAt,displayTitle"]
    if repo:
        cmd += ["--repo", repo]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            print(f"guard: could not list runs ({r.stderr.strip()[:120]}); not blocking")
            return None
        return json.loads(r.stdout)
    except Exception as e:  # noqa: BLE001
        print(f"guard: could not list runs ({type(e).__name__}); not blocking")
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="maritime_monitor.v2.runguard")
    ap.add_argument("mode", choices=["scheduled-check", "manual-wait"])
    ap.add_argument("--workflow", default="pipeline_v2.yml")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    ap.add_argument("--run-id", type=int, default=int(os.environ.get("GITHUB_RUN_ID") or 0) or None)
    ap.add_argument("--timeout-min", type=float, default=90.0)
    ap.add_argument("--poll-s", type=float, default=60.0)
    a = ap.parse_args(argv)
    out = os.environ.get("GITHUB_OUTPUT")

    def emit(k, v):
        print(f"{k}={v}")
        if out:
            with open(out, "a") as fh:
                fh.write(f"{k}={v}\n")

    now = datetime.now(timezone.utc)
    if a.mode == "scheduled-check":
        runs = list_runs(a.workflow, a.repo)
        manual = active_runs(runs or [], "workflow_dispatch", now, a.run_id)
        if manual:
            print(f"guard: manual run {manual[0]['databaseId']} is {manual[0]['status']}; this scheduled run does nothing")
            emit("skip", "1")
        else:
            emit("skip", "0")
        return 0
    deadline = time.time() + 60 * a.timeout_min
    waited = False
    while True:
        runs = list_runs(a.workflow, a.repo)
        sched = active_runs(runs or [], "schedule", datetime.now(timezone.utc), a.run_id, statuses={"in_progress"})
        if not sched:
            emit("waited", "1" if waited else "0")
            return 0
        if time.time() >= deadline:
            print("guard: scheduled run still running after the wait; continuing (state and index merges are safe)")
            emit("waited", "timeout")
            return 0
        waited = True
        print(f"guard: waiting for scheduled run {sched[0]['databaseId']} to finish")
        time.sleep(a.poll_s)


if __name__ == "__main__":
    sys.exit(main())
