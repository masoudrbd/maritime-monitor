"""Processed-pass state (state/v2/passes.json, committed back to the repo by the workflow).

status:
  published      on the site with ERA5 wind (final)
  era5_pending   on the site with the radar-only wind gate; re-run after retry_after_utc
                 (t_mid + retry_after_days, or now when era5_reason is queue_timeout).
                 Stays eligible until max_retry_days after t_mid, including after the
                 pass has left the catalogue lookback.
  failed         last attempt failed; fail_count, last_error and next_retry_utc are recorded and the
                 pass is retried by the first hourly run after next_retry_utc (backoff below)
  failed_skipped gave up after MAX_FAILURES failed attempts (about a day); one ntfy notice was sent
                 and the pipeline never waits on it again. A manual run with pass_id retries it.
  skipped        not processable (e.g. no sea-contributing slice); never retried

A failed redo of a pass that is already on the site (era5_pending) keeps status era5_pending (the
radar-only version stays live) and uses the same fail_count / next_retry_utc / failed_skipped rules.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .settings import STATE_DIR, parse_pass_id, parse_utc, pipeline_cfg, utc_now_iso

STATE_FILE = STATE_DIR / "passes.json"
MAX_FAILURES = 5                      # failed attempts before a pass is skipped
BACKOFF_HOURS = (2, 4, 8, 8)          # wait after failure 1, 2, 3, 4 (about 22 h in total, then skipped)
MAX_ATTEMPTS = MAX_FAILURES           # name kept for older callers


def load(path: Path = STATE_FILE) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"version": 1, "passes": {}}


def save(state: dict, path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state["updated_utc"] = utc_now_iso()
    if "passes" in state:
        state["passes"] = dict(sorted(state["passes"].items()))
    path.write_text(json.dumps(state, indent=1, sort_keys=False) + "\n")


def _utc_stamp(now: datetime | None) -> str:
    """ISO-8601 UTC to the second. `now` lets tests freeze the stamp; production omits it."""
    if now is None:
        return utc_now_iso()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mark(state: dict, pid: str, status: str, *, now: datetime | None = None, **kw) -> dict:
    rec = state["passes"].setdefault(pid, {"attempts": 0})
    era5_reason = kw.pop("era5_reason", None)
    rec.update(kw)
    rec["status"] = status
    stamp = _utc_stamp(now)
    rec["updated_utc"] = stamp
    if status == "era5_pending":
        if era5_reason:
            rec["era5_reason"] = era5_reason
        else:
            rec.pop("era5_reason", None)
        # A queue timeout means ERA5 may already be out; the next scheduled run should try again.
        # A not-yet-released 400 (and any other failure) waits t_mid + retry_after_days.
        if era5_reason == "queue_timeout":
            rec["retry_after_utc"] = stamp
        elif era5_reason == "queue_full":
            rec["retry_after_utc"] = _era5_later(stamp, now)
        else:
            days = int(pipeline_cfg()["era5"]["retry_after_days"])
            rec["retry_after_utc"] = (parse_utc(kw.get("t_mid_utc") or rec["t_mid_utc"]) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        rec.pop("retry_after_utc", None)
        rec.pop("era5_reason", None)
    if status in ("published", "era5_pending"):  # a success clears any failure bookkeeping
        for k in ("fail_count", "last_error", "next_retry_utc", "skip_notified_utc", "failed_utc"):
            rec.pop(k, None)
    return rec


def _era5_later(stamp: str, now: datetime | None) -> str:
    """now + queue_full_retry_hours: CDS rejected the request because our queue is full; try again a bit later."""
    hours = float(pipeline_cfg()["era5"].get("queue_full_retry_hours", 2))
    return (parse_utc(stamp) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def defer_era5(state: dict, pid: str, reason: str, *, now: datetime | None = None) -> dict:
    """ERA5 could not be fetched for a pass that is already on the site (radar-only): leave it as it is.

    The pass is NOT reprocessed (that costs about 10 minutes of runner time and republishes the same
    radar-only result). Only the reason and the next try change. queue_timeout: next run. queue_full:
    queue_full_retry_hours later. Anything else: t_mid + retry_after_days, but never earlier than 6 hours
    from now, so an old pass whose 6 days are long over is not asked for again every hour.
    """
    rec = state["passes"][pid]
    stamp = _utc_stamp(now)
    rec["era5_reason"] = reason
    rec["updated_utc"] = stamp
    if reason == "queue_timeout":
        rec["retry_after_utc"] = stamp
    elif reason == "queue_full":
        rec["retry_after_utc"] = _era5_later(stamp, now)
    else:
        days = int(pipeline_cfg()["era5"]["retry_after_days"])
        due = parse_utc(rec["t_mid_utc"]) + timedelta(days=days)
        rec["retry_after_utc"] = max(due, parse_utc(stamp) + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return rec


def backoff_hours(fail_count: int) -> float:
    """Wait before the next try after `fail_count` failures (1-based). Last entry repeats."""
    i = max(int(fail_count), 1) - 1
    return float(BACKOFF_HOURS[min(i, len(BACKOFF_HOURS) - 1)])


def short_error(err: BaseException | str, limit: int = 200) -> str:
    """One line, no newlines, capped. Exceptions never carry secrets here, but keep it short anyway."""
    text = f"{type(err).__name__}: {err}" if isinstance(err, BaseException) else str(err)
    return " ".join(text.split())[:limit]


def mark_failure(state: dict, pid: str, error: BaseException | str, *, now: datetime | None = None,
                 t_mid_utc: str | None = None) -> dict:
    """Record one failed attempt for a pass: attempts, fail_count, last_error, next_retry_utc.

    After MAX_FAILURES failures the pass becomes failed_skipped (never retried automatically).
    A pass already on the site (era5_pending) keeps that status so the radar-only version stays
    live and its ERA5 redo is simply retried later (retry_after_utc moves to next_retry_utc).
    """
    rec = state["passes"].setdefault(pid, {"attempts": 0})
    stamp = _utc_stamp(now)
    t_now = parse_utc(stamp)
    rec["attempts"] = int(rec.get("attempts", 0)) + 1
    rec["fail_count"] = int(rec.get("fail_count", 0)) + 1
    rec["last_error"] = short_error(error)
    rec["failed_utc"] = stamp
    rec["updated_utc"] = stamp
    if t_mid_utc and not rec.get("t_mid_utc"):
        rec["t_mid_utc"] = t_mid_utc
    if rec["fail_count"] >= MAX_FAILURES:
        rec["status"] = "failed_skipped"
        rec.pop("next_retry_utc", None)
        rec.pop("retry_after_utc", None)
        return rec
    nxt = (t_now + timedelta(hours=backoff_hours(rec["fail_count"]))).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec["next_retry_utc"] = nxt
    if rec.get("status") == "era5_pending":
        rec["retry_after_utc"] = nxt
    else:
        rec["status"] = "failed"
    return rec


def failed_ready(rec: dict, now: datetime) -> bool:
    """A failed pass is due once next_retry_utc has passed (records without one are due now)."""
    if rec.get("status") != "failed" or int(rec.get("fail_count", 0)) >= MAX_FAILURES:
        return False
    nxt = rec.get("next_retry_utc")
    return not nxt or parse_utc(nxt) <= now


def pass_from_state(pid: str, rec: dict) -> dict:
    """Pass description for an ERA5 re-run the catalogue lookback no longer returns.

    Carries the Rome date, orbit and direction the free CDSE COG reader needs.
    sigma0() reuses a local GeoTIFF when the work dir still has it. Otherwise it
    range-reads that one pass (one Rome day, one orbit). That path does not use openEO.
    """
    info = parse_pass_id(pid)
    d = {"pass_id": pid, "date_rome": info["date_rome"], "orbit": info["orbit"],
         "direction": info["direction"], "platform": info["platform"], "slices": []}
    if rec.get("t_mid_utc"):
        d["t_mid_utc"] = rec["t_mid_utc"]
    return d


def _pending_ready(rec: dict, t_mid: str, now: datetime, max_retry_days: int, ignore_age: bool = False) -> bool:
    due = parse_utc(rec.get("retry_after_utc") or t_mid) <= now
    if ignore_age:
        return due
    stale = parse_utc(t_mid) < now - timedelta(days=max_retry_days)
    return due and not stale


def todo(state: dict, discovered: list[dict], now: datetime | None = None, catchup: bool = False) -> list[dict]:
    """Passes to process now: new ones first (newest first), then due ERA5 re-runs, then failed retries.

    Due ERA5 re-runs are taken from the state file as well as from the catalogue page, so a
    pending pass stays in the list until max_retry_days after t_mid. Re-runs are ordered by
    acquisition time, oldest first.

    catchup=True (manual production catch-up) drops the max_retry_days limit, so a radar-only
    pass of any age is re-run once its retry time has passed (ERA5 is out for old dates).
    """
    now = now or datetime.now(timezone.utc)
    max_retry = int(pipeline_cfg()["era5"]["max_retry_days"])
    new, rerun, retry = [], [], []
    seen: set[str] = set()
    passes = state.get("passes") or {}
    for d in discovered:
        pid = d["pass_id"]
        seen.add(pid)
        rec = passes.get(pid)
        if rec is None:
            new.append(d)
        elif rec["status"] == "era5_pending" and _pending_ready(rec, d["t_mid_utc"], now, max_retry, catchup):
            rerun.append(d)
        elif failed_ready(rec, now):
            retry.append(d)
    for pid, rec in passes.items():
        if pid in seen or not rec.get("t_mid_utc"):
            continue
        if rec.get("status") == "era5_pending" and _pending_ready(rec, rec["t_mid_utc"], now, max_retry, catchup):
            rerun.append(pass_from_state(pid, rec))
        elif failed_ready(rec, now):
            retry.append(pass_from_state(pid, rec))
    new.sort(key=lambda d: d["t_mid_utc"], reverse=True)
    rerun.sort(key=lambda d: d.get("t_mid_utc") or "")
    retry.sort(key=lambda d: d.get("t_mid_utc") or "")
    # Failed passes go last, so one bad pass never holds up new passes or ERA5 redos.
    return new + rerun + retry


def seed_from_pass_times(pass_times: list[dict]) -> dict:
    st = {"version": 1, "passes": {}}
    for p in pass_times:
        st["passes"][p["pass_id"]] = {
            "status": "published", "model_src": "ERA5", "t_mid_utc": p["t_mid_utc"],
            "attempts": 1, "source": "published before the GitHub Actions pipeline",
        }
    return st



# --------------------------------------------------------------------------- concurrent updates
# When two runs finish close together, a git rebase of state/v2/passes.json conflicts (the same
# keys change). We merge the records instead: every pass id is kept, and the more advanced
# record wins (published / ERA5 beats radar-only / pending).

STATUS_RANK = {"skipped": 0, "failed": 1, "era5_pending": 2, "failed_skipped": 2.5, "published": 3}


def _model_rank(rec: dict) -> int:
    src = str(rec.get("model_src") or "")
    if src == "ERA5" or src.startswith("ECMWF"):
        return 2
    if src.startswith("radar_only"):
        return 0
    return 1


def _stamp(rec: dict) -> str:
    return rec.get("updated_utc") or rec.get("processed_utc") or ""


def prefer_record(a: dict, b: dict) -> dict:
    """The more advanced of two records for the same pass. Does not mutate a or b."""
    ra, rb = STATUS_RANK.get(a.get("status"), -1), STATUS_RANK.get(b.get("status"), -1)
    if ra != rb:
        return dict(a if ra > rb else b)
    ma, mb = _model_rank(a), _model_rank(b)
    if ma != mb:
        return dict(a if ma > mb else b)
    return dict(a if _stamp(a) >= _stamp(b) else b)


def merge_pass_states(ours: dict, theirs: dict) -> dict:
    """Union of the two state files, per pass id. Never drops a pass.

    `ours` is this run's state, `theirs` is what is already on the branch (origin/main).
    """
    out = {"version": max(int(ours.get("version") or 1), int(theirs.get("version") or 1)), "passes": {}}
    ids = set(ours.get("passes") or {}) | set(theirs.get("passes") or {})
    o, t = ours.get("passes") or {}, theirs.get("passes") or {}
    for pid in ids:
        if pid in o and pid in t:
            win = prefer_record(o[pid], t[pid])
            if win.get("status") == "failed_skipped" and not win.get("skip_notified_utc"):
                # never lose "the skip notice was already sent" (it must go out only once)
                for other in (o[pid], t[pid]):
                    if other.get("status") == "failed_skipped" and other.get("skip_notified_utc"):
                        win["skip_notified_utc"] = other["skip_notified_utc"]
            out["passes"][pid] = win
        else:
            out["passes"][pid] = dict((o if pid in o else t)[pid])
    return out


def merge_alert_logs(ours: dict, theirs: dict) -> dict:
    """Union of alert-log files. A sent timestamp is kept; a pass is never dropped."""
    out = {"version": max(int(ours.get("version") or 1), int(theirs.get("version") or 1)), "passes": {}}
    for key in ("email_last_sent_utc",):
        vals = [x.get(key) for x in (ours, theirs) if x.get(key)]
        if vals:
            out[key] = max(vals)
    o, t = ours.get("passes") or {}, theirs.get("passes") or {}
    for pid in set(o) | set(t):
        if pid not in o:
            out["passes"][pid] = dict(t[pid]); continue
        if pid not in t:
            out["passes"][pid] = dict(o[pid]); continue
        a, b = dict(o[pid]), dict(t[pid])
        rec = dict(b)
        rec.update(a)
        for chan in ("ntfy", "email"):
            ca, cb = dict(a.get(chan) or {}), dict(b.get(chan) or {})
            rec[chan] = {**cb, **ca}
            for k in set(ca) | set(cb):
                va, vb = ca.get(k), cb.get(k)
                # Keep a real send time over "expired" or empty; if both are times, keep the earlier.
                def _better(x, y):
                    if not x:
                        return y
                    if not y:
                        return x
                    if x == "expired":
                        return y if y and y != "expired" else x
                    if y == "expired":
                        return x
                    return x if x <= y else y
                rec[chan][k] = _better(va, vb)
        if a.get("skipped") and not b.get("skipped"):
            rec["skipped"] = a["skipped"]
        elif b.get("skipped") and not a.get("skipped"):
            rec["skipped"] = b["skipped"]
        out["passes"][pid] = rec
    return out


def merge_notify_logs(ours: dict, theirs: dict) -> dict:
    """Union of the failure-alert logs: per signature keep the latest send time.

    An in-progress discovery outage is kept (earliest start, latest last_utc, max fail_count)
    so a concurrent commit cannot drop the 6-hour clock.
    """
    out = {"version": 1, "failure_alerts": {}}
    for sig in set(ours.get("failure_alerts") or {}) | set(theirs.get("failure_alerts") or {}):
        vals = [x["failure_alerts"][sig] for x in (ours, theirs) if sig in (x.get("failure_alerts") or {})]
        out["failure_alerts"][sig] = max(vals)
    outs = [x.get("discovery_outage") for x in (ours, theirs) if x.get("discovery_outage")]
    if outs:
        started = min(o["started_utc"] for o in outs if o.get("started_utc"))
        last = max(o["last_utc"] for o in outs if o.get("last_utc"))
        count = max(int(o.get("fail_count") or 0) for o in outs)
        out["discovery_outage"] = {"started_utc": started, "last_utc": last, "fail_count": count}
    return out


def commit_and_push(path: Path, message: str, *, merge=None, retries: int = 6,
                    backoff_s: float = 5.0, upstream: str = "origin/main") -> int:
    """Commit `path` and push, semantically merging concurrent updates to the same file.

    On a rejected push or a rebase conflict, fetches `upstream`, merges this run's file with
    the one on the branch (never dropping entries), commits the result and pushes again.
    """
    import subprocess
    import time as _time

    merge = merge or merge_pass_states
    path = Path(path)

    def sh(*args, check=True, cwd=None):
        return subprocess.run(args, check=check, capture_output=True, text=True, cwd=cwd)

    if not path.exists():
        print(f"{path} is missing; nothing to commit")
        return 0
    path = path.resolve()
    probe = sh("git", "rev-parse", "--show-toplevel", cwd=str(path.parent), check=False)
    if probe.returncode != 0:
        print(probe.stderr, flush=True)
        return probe.returncode
    root = Path(probe.stdout.strip())

    def git(*args, check=True):
        return sh(*args, check=check, cwd=str(root))

    ours_blob = path.read_bytes()
    rel = path.relative_to(root).as_posix()
    status = git("git", "status", "--porcelain", "--", rel, check=False)
    if status.returncode != 0:
        print(status.stderr, flush=True)
        return status.returncode
    if not status.stdout.strip():
        print("state unchanged")
        return 0

    if git("git", "add", "--", rel, check=False).returncode != 0:
        return 1
    c = git("git", "commit", "-m", message, check=False)
    if c.returncode != 0:
        print(c.stdout or c.stderr, flush=True)
        return c.returncode

    remote, _, branch = upstream.partition("/")
    if not branch:
        remote, branch = "origin", "main"
    for attempt in range(1, retries + 1):
        pull = git("git", "pull", "--rebase", remote, branch, check=False)
        if pull.returncode == 0:
            push = git("git", "push", check=False)
            if push.returncode == 0:
                print(f"pushed {rel}")
                return 0
            print(f"push rejected (attempt {attempt}/{retries})", flush=True)
            if push.stderr:
                print(push.stderr, flush=True)
        else:
            print(f"rebase did not apply (attempt {attempt}/{retries})", flush=True)
            if pull.stdout:
                print(pull.stdout, flush=True)
            if pull.stderr:
                print(pull.stderr, flush=True)
        git("git", "rebase", "--abort", check=False)
        fetch = git("git", "fetch", remote, check=False)
        if fetch.returncode != 0:
            print(fetch.stderr, flush=True)
            _time.sleep(backoff_s * attempt)
            continue
        show = git("git", "show", f"{upstream}:{rel}", check=False)
        theirs = json.loads(show.stdout) if show.returncode == 0 and show.stdout.strip() else {"version": 1, "passes": {}}
        merged = merge(json.loads(ours_blob.decode()), theirs)
        reset = git("git", "reset", "--hard", upstream, check=False)
        if reset.returncode != 0:
            print(reset.stderr, flush=True)
            _time.sleep(backoff_s * attempt)
            continue
        save(merged, path)
        st2 = git("git", "status", "--porcelain", "--", rel, check=False)
        if st2.stdout.strip():
            if git("git", "add", "--", rel, check=False).returncode != 0:
                _time.sleep(backoff_s * attempt)
                continue
            cm = git("git", "commit", "-m", message, check=False)
            if cm.returncode != 0:
                print(cm.stdout or cm.stderr, flush=True)
                _time.sleep(backoff_s * attempt)
                continue
        push = git("git", "push", check=False)
        if push.returncode == 0:
            print(f"pushed {rel} after a semantic merge")
            return 0
        print(f"push still rejected after merge (attempt {attempt}/{retries})", flush=True)
        if push.stderr:
            print(push.stderr, flush=True)
        _time.sleep(backoff_s * attempt)
    print(f"::error::could not push {rel} after {retries} attempts")
    return 1


def main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="maritime_monitor.v2.state")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("merge", help="merge two passes.json files (ours + theirs) and write the union")
    p.add_argument("--ours", required=True)
    p.add_argument("--theirs", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("commit-push", help="commit a state file and push, merging concurrent updates")
    p.add_argument("--path", default=str(STATE_FILE))
    p.add_argument("--message", required=True)
    p.add_argument("--retries", type=int, default=6)
    p.add_argument("--backoff", type=float, default=5.0)
    p.add_argument("--kind", choices=["passes", "alerts", "notify"], default="passes")
    a = ap.parse_args(argv)
    if a.cmd == "merge":
        merged = merge_pass_states(load(Path(a.ours)), load(Path(a.theirs)))
        save(merged, Path(a.out))
        print(f"merged {len(merged['passes'])} passes")
        return 0
    merge = {"passes": merge_pass_states, "alerts": merge_alert_logs, "notify": merge_notify_logs}[a.kind]
    return commit_and_push(Path(a.path), a.message, merge=merge, retries=a.retries, backoff_s=a.backoff)


if __name__ == "__main__":
    raise SystemExit(main())
