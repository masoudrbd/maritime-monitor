"""Processed-pass state (state/v2/passes.json, committed back to the repo by the workflow).

status:
  published      on the site with ERA5 wind (final)
  era5_pending   on the site with the radar-only wind gate; re-run after retry_after_utc
                 (t_mid + retry_after_days, or now when era5_reason is queue_timeout).
                 Stays eligible until max_retry_days after t_mid, including after the
                 pass has left the catalogue lookback.
  failed         last attempt failed; retried on the next run (up to max_attempts)
  skipped        not processable (e.g. no sea-contributing slice); never retried
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .settings import STATE_DIR, parse_pass_id, parse_utc, pipeline_cfg, utc_now_iso

STATE_FILE = STATE_DIR / "passes.json"
MAX_ATTEMPTS = 3


def load(path: Path = STATE_FILE) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"version": 1, "passes": {}}


def save(state: dict, path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state["updated_utc"] = utc_now_iso()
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
        else:
            days = int(pipeline_cfg()["era5"]["retry_after_days"])
            rec["retry_after_utc"] = (parse_utc(kw.get("t_mid_utc") or rec["t_mid_utc"]) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        rec.pop("retry_after_utc", None)
        rec.pop("era5_reason", None)
    return rec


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
        elif rec["status"] == "failed" and rec.get("attempts", 0) < MAX_ATTEMPTS:
            retry.append(d)
    for pid, rec in passes.items():
        if pid in seen or rec.get("status") != "era5_pending" or not rec.get("t_mid_utc"):
            continue
        if _pending_ready(rec, rec["t_mid_utc"], now, max_retry, catchup):
            rerun.append(pass_from_state(pid, rec))
    new.sort(key=lambda d: d["t_mid_utc"], reverse=True)
    rerun.sort(key=lambda d: d.get("t_mid_utc") or "")
    return new + rerun + retry


def seed_from_pass_times(pass_times: list[dict]) -> dict:
    st = {"version": 1, "passes": {}}
    for p in pass_times:
        st["passes"][p["pass_id"]] = {
            "status": "published", "model_src": "ERA5", "t_mid_utc": p["t_mid_utc"],
            "attempts": 1, "source": "published before the GitHub Actions pipeline",
        }
    return st
