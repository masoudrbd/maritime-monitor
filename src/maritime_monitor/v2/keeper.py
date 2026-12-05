"""GitHub-native keeper for the hourly pipeline (no bot, no person, no outside service).

GitHub's cron timer is best-effort and drops slots. Events created with GITHUB_TOKEN do not start
runs, EXCEPT workflow_dispatch and repository_dispatch, so a workflow that holds `actions: write`
can start others. This module is what both sides run:

  tick             one check. If no hourly-path production run of pipeline_v2.yml was created in the last
                   70 minutes (cron run, or a dispatch with window=hourly), dispatch one. Never while a
                   real manual run (e.g. the catch-up) is queued or running (it would only step aside).
  loop             ticks every few minutes for about one cycle (55 min), then returns (keeper.yml chains).
  ensure-keeper    called by the pipeline's check job: if no keeper run is queued or running, dispatch keeper.yml.
  ensure-enabled   re-enable a workflow GitHub disabled for 60 days of inactivity (state disabled_inactivity).

Rehearsals are never touched: they are excluded from every count and never dispatched.
Kill switch: repository variable MM_KEEPER=off (the keeper then only logs).
Stdlib only; talks to GitHub through the `gh` CLI (GH_TOKEN). Secrets are never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from .runguard import ACTIVE, HOURLY_TITLE, REHEARSAL_TITLE, active_runs

PIPELINE = "pipeline_v2.yml"
KEEPER = "keeper.yml"
STALE_MIN = 70.0        # no hourly-path run created for this long -> dispatch one
CYCLE_MIN = 55.0        # one keeper job; keeper.yml then dispatches the next cycle
INTERVAL_MIN = 15.0     # ticks inside a cycle
FIELDS = "databaseId,event,status,conclusion,createdAt,displayTitle"


def _utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def is_rehearsal(r: dict) -> bool:
    return REHEARSAL_TITLE.lower() in str(r.get("displayTitle") or "").lower()


def is_hourly_path(r: dict) -> bool:
    """A production hourly-path run: the cron, or a dispatch named 'MEM v2 hourly (dispatch)'."""
    if is_rehearsal(r):
        return False
    if r.get("event") == "schedule":
        return True
    return HOURLY_TITLE.lower() in str(r.get("displayTitle") or "").lower()


def last_hourly_start(runs: list[dict]) -> datetime | None:
    ts = [_utc(r["createdAt"]) for r in runs if is_hourly_path(r) and r.get("createdAt")]
    return max(ts) if ts else None


def decide(runs: list[dict], now: datetime, stale_min: float = STALE_MIN, killed: bool = False) -> tuple[bool, str]:
    """(dispatch?, reason) from the pipeline run list. Pure; no I/O."""
    if killed:
        return False, "kill switch MM_KEEPER=off"
    manual = [r for r in active_runs(runs, "workflow_dispatch", now)
              if not is_hourly_path(r)]
    if manual:
        return False, f"manual run {manual[0]['databaseId']} is {manual[0]['status']}; an hourly run would only step aside"
    last = last_hourly_start(runs)
    if last is not None and now - last < timedelta(minutes=stale_min):
        age = (now - last).total_seconds() / 60
        return False, f"hourly-path run started {age:.0f} min ago (< {stale_min:.0f})"
    since = "never" if last is None else f"{(now - last).total_seconds() / 60:.0f} min ago"
    return True, f"no hourly-path run in the last {stale_min:.0f} min (last: {since})"


def keeper_alive(runs: list[dict], exclude_id: int | None = None) -> bool:
    """True when another keeper run is queued or running (the chain is alive)."""
    for r in runs:
        if r.get("status") not in ACTIVE:
            continue
        if exclude_id is not None and int(r.get("databaseId", 0)) == int(exclude_id):
            continue
        return True
    return False


# ----------------------------------------------------------------------------- gh helpers
def _gh(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)


def _repo_args(repo: str | None) -> list[str]:
    return ["--repo", repo] if repo else []


def list_runs(workflow: str, repo: str | None = None, limit: int = 50) -> list[dict] | None:
    try:
        r = _gh(["run", "list", "--workflow", workflow, "--limit", str(limit), "--json", FIELDS, *_repo_args(repo)])
        if r.returncode != 0:
            print(f"keeper: could not list {workflow} runs: {r.stderr.strip()[:160]}")
            return None
        return json.loads(r.stdout)
    except Exception as e:  # noqa: BLE001
        print(f"keeper: could not list {workflow} runs ({type(e).__name__})")
        return None


def workflow_state(workflow: str, repo: str | None) -> str | None:
    try:
        r = _gh(["api", f"repos/{repo}/actions/workflows/{workflow}", "--jq", ".state"]) if repo else None
        return r.stdout.strip() if r is not None and r.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None


def ensure_enabled(workflow: str, repo: str | None, dry_run: bool = False) -> str:
    """Re-enable a workflow GitHub disabled for inactivity. A workflow someone disabled by hand stays off."""
    st = workflow_state(workflow, repo)
    if st == "disabled_inactivity":
        print(f"keeper: {workflow} was disabled for inactivity; re-enabling{' (dry run: not done)' if dry_run else ''}")
        if not dry_run:
            r = _gh(["workflow", "enable", workflow, *_repo_args(repo)])
            if r.returncode != 0:
                print(f"keeper: enable {workflow} failed: {r.stderr.strip()[:160]}")
    elif st and st != "active":
        print(f"keeper: {workflow} state is {st}; leaving it alone")
    return st or "unknown"


def dispatch(workflow: str, ref: str, repo: str | None, fields: dict[str, str], dry_run: bool) -> bool:
    shown = " ".join(f"-f {k}={v}" for k, v in fields.items())
    if dry_run:
        print(f"keeper: DRY RUN would dispatch {workflow} --ref {ref} {shown}")
        return True
    args = ["workflow", "run", workflow, "--ref", ref, *_repo_args(repo)]
    for k, v in fields.items():
        args += ["-f", f"{k}={v}"]
    r = _gh(args)
    if r.returncode != 0:
        print(f"keeper: dispatch of {workflow} failed: {r.stderr.strip()[:200]}")
        return False
    print(f"keeper: dispatched {workflow} --ref {ref} {shown}")
    return True


def _killed() -> bool:
    return os.environ.get("MM_KEEPER", "").strip().lower() in ("off", "0", "false", "disabled")


def _summary(line: str) -> None:
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a") as fh:
            fh.write(line + "\n")


def tick(repo: str | None, ref: str, dry_run: bool = False, now: datetime | None = None,
         stale_min: float = STALE_MIN) -> dict:
    now = now or datetime.now(timezone.utc)
    ensure_enabled(PIPELINE, repo, dry_run)
    runs = list_runs(PIPELINE, repo)
    if runs is None:
        print("keeper: run list unreadable; doing nothing this tick")
        return {"dispatched": False, "reason": "run list unreadable"}
    go, reason = decide(runs, now, stale_min, killed=_killed())
    print(f"keeper: {now:%H:%M:%S}Z {'DISPATCH' if go else 'ok'}: {reason}")
    done = False
    if go:
        done = dispatch(PIPELINE, ref, repo, {"rehearsal": "false", "window": "hourly"}, dry_run)
    _summary(f"- {now:%H:%M}Z {'dispatched hourly run' if done and go else 'no dispatch'}: {reason}")
    return {"dispatched": bool(go and done), "reason": reason}


def loop(repo: str | None, ref: str, cycle_min: float, interval_min: float, dry_run: bool = False,
         sleeper=time.sleep) -> int:
    end = time.time() + 60 * cycle_min
    n = 0
    while True:
        tick(repo, ref, dry_run)
        n += 1
        left = end - time.time()
        if left <= 0:
            break
        sleeper(min(60 * interval_min, max(left, 0)))
        if time.time() >= end:
            break
    print(f"keeper: cycle done after {n} tick(s)")
    return 0


def ensure_keeper(repo: str | None, ref: str, dry_run: bool = False) -> bool:
    """Called from the pipeline's check job. Dispatch keeper.yml if no keeper run is queued or running."""
    if _killed():
        print("keeper: kill switch MM_KEEPER=off; not reviving the keeper")
        return False
    ensure_enabled(KEEPER, repo, dry_run)
    runs = list_runs(KEEPER, repo, limit=20)
    if runs is None:
        return False
    if keeper_alive(runs):
        print("keeper: a keeper run is active; nothing to revive")
        return False
    print("keeper: no keeper run is queued or running; reviving it")
    return dispatch(KEEPER, ref, repo, {"chain": "true"}, dry_run)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="maritime_monitor.v2.keeper")
    ap.add_argument("cmd", choices=["tick", "loop", "ensure-keeper", "ensure-enabled", "chain"])
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    ap.add_argument("--ref", default=os.environ.get("KEEPER_REF") or "main")
    ap.add_argument("--dry-run", action="store_true", help="log what would be dispatched; dispatch nothing")
    ap.add_argument("--cycle-minutes", type=float, default=CYCLE_MIN)
    ap.add_argument("--interval-minutes", type=float, default=INTERVAL_MIN)
    a = ap.parse_args(argv)
    if a.cmd == "tick":
        tick(a.repo, a.ref, a.dry_run)
    elif a.cmd == "loop":
        return loop(a.repo, a.ref, a.cycle_minutes, a.interval_minutes, a.dry_run)
    elif a.cmd == "ensure-keeper":
        ensure_keeper(a.repo, a.ref, a.dry_run)
    elif a.cmd == "ensure-enabled":
        ensure_enabled(PIPELINE, a.repo, a.dry_run)
        ensure_enabled(KEEPER, a.repo, a.dry_run)
    elif a.cmd == "chain":
        if _killed():
            print("keeper: kill switch MM_KEEPER=off; chain ends here")
            return 0
        ensure_enabled(KEEPER, a.repo, a.dry_run)
        ok = dispatch(KEEPER, a.ref, a.repo, {"chain": "true"}, a.dry_run)
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
