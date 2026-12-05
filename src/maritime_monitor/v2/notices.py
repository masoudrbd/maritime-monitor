"""Operator notices (ntfy to the base NTFY_TOPIC, not the subscriber tier topics).

  * one notice when a pass is skipped after MAX_FAILURES failed tries
  * "MEM pipeline failed" for a pipeline-level failure, at most once per window (default 6 h) per
    identical failure, tracked in state/v2/notify_log.json so hourly runs never spam

Secrets come from the environment and are never printed. A failing notice never fails the run.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .settings import STATE_DIR, parse_utc, utc_now_iso

NOTIFY_LOG = STATE_DIR / "notify_log.json"
DEDUPE_HOURS = 6.0
FAIL_TITLE = "MEM pipeline failed"
DISCOVERY_SIG = "discovery"
# If two recorded discovery failures are farther apart than this, they are a new outage
# (recovery, or several missed hourly slots), not "in a row".
DISCOVERY_GAP_HOURS = 3.5


def publish(title: str, message: str, *, click: str | None = None, priority: int = 4,
            tags: tuple[str, ...] = ("warning",), env=None, http=None) -> bool:
    """POST one message to the base topic. Returns True on HTTP 2xx. Never raises."""
    env = os.environ if env is None else env
    topic = env.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("notice: NTFY_TOPIC is not set; no operator notice sent")
        return False
    server = (env.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    token = env.get("NTFY_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    body = {"topic": topic, "title": title, "message": message, "priority": priority, "tags": list(tags)}
    if click:
        body["click"] = click
    try:
        if http is None:
            import requests as http  # noqa: PLC0415
        r = http.post(server, json=body, headers=headers, timeout=20)
        ok = 200 <= r.status_code < 300
        print(f"notice: ntfy HTTP {r.status_code}")
        return ok
    except Exception as e:  # noqa: BLE001
        print(f"notice: ntfy failed: {type(e).__name__}")
        return False


# ----------------------------------------------------------------------------- skipped passes
def skip_message(pid: str, rec: dict) -> tuple[str, str]:
    n = int(rec.get("fail_count") or 0)
    reason = rec.get("last_error") or "unknown error"
    return (f"MEM: pass {pid} skipped",
            f"MEM: pass {pid} skipped after {n} tries: {reason}. The pipeline keeps running without it; "
            f"retry by hand with the pass_id input.")


def notify_skipped(state: dict, pids: list[str], *, env=None, http=None, now: datetime | None = None) -> list[str]:
    """Send ONE notice per newly skipped pass and stamp skip_notified_utc. Returns the pass ids notified."""
    sent = []
    for pid in pids:
        rec = (state.get("passes") or {}).get(pid) or {}
        if rec.get("status") != "failed_skipped" or rec.get("skip_notified_utc"):
            continue
        title, msg = skip_message(pid, rec)
        if publish(title, msg, env=env, http=http):
            rec["skip_notified_utc"] = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
            sent.append(pid)
    return sent


# ----------------------------------------------------------------------------- pipeline failures
def failure_signature(needs: dict) -> str:
    """Names of the failed jobs, e.g. 'deploy' or 'check+process'. Empty when none is marked failed."""
    bad = sorted(k for k, v in (needs or {}).items() if (v or {}).get("result") == "failure")
    return "+".join(bad)


def load_log(path: Path = NOTIFY_LOG) -> dict:
    if path.exists():
        try:
            d = json.loads(path.read_text())
            d.setdefault("failure_alerts", {})
            return d
        except json.JSONDecodeError:
            pass
    return {"version": 1, "failure_alerts": {}}


def should_alert(log: dict, signature: str, now: datetime, window_h: float = DEDUPE_HOURS) -> bool:
    last = (log.get("failure_alerts") or {}).get(signature)
    if not last:
        return True
    return now - parse_utc(last) >= timedelta(hours=window_h)


def record_alert(log: dict, signature: str, now: datetime) -> None:
    log.setdefault("failure_alerts", {})[signature] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    # keep the file small: drop signatures not seen for 7 days
    cutoff = now - timedelta(days=7)
    log["failure_alerts"] = {k: v for k, v in log["failure_alerts"].items() if parse_utc(v) >= cutoff}


def run_failure_alert(needs: dict, run_url: str, event: str, log_path: Path = NOTIFY_LOG, *,
                      env=None, http=None, now: datetime | None = None, window_h: float = DEDUPE_HOURS) -> dict:
    """Decide, send and record. Returns {'signature', 'sent', 'reason', 'changed'} (changed = log needs committing)."""
    now = now or datetime.now(timezone.utc)
    sig = failure_signature(needs) or "unknown"
    log = load_log(log_path)
    if not should_alert(log, sig, now, window_h):
        print(f"notice: same failure ({sig}) already alerted within {window_h:g} h; not sending again")
        return {"signature": sig, "sent": False, "reason": "deduped", "changed": False}
    msg = f"A {event} run of the Maritime Environmental Monitor pipeline failed ({sig}). Run: {run_url}"
    ok = publish(FAIL_TITLE, msg, click=run_url, env=env, http=http)
    if not ok:
        return {"signature": sig, "sent": False, "reason": "send_failed", "changed": False}
    record_alert(log, sig, now)
    log["updated_utc"] = utc_now_iso()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(json.dumps(log, indent=1) + "\n")
    return {"signature": sig, "sent": True, "reason": "sent", "changed": True}



def record_discovery_failure(log_path: Path = NOTIFY_LOG, *, now: datetime | None = None,
                             run_url: str = "", event: str = "schedule", env=None, http=None,
                             window_h: float = DEDUPE_HOURS, gap_h: float = DISCOVERY_GAP_HOURS) -> dict:
    """Record a scheduled discovery failure. Alert only after `window_h` hours in a row.

    The log is always updated (so the next hour can see the start time). An ntfy message is
    sent at most once per window per this signature, and only once the outage has lasted
    `window_h` hours. A failed send is not recorded as an alert, so the next hour tries again.
    """
    now = now or datetime.now(timezone.utc)
    iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    log = load_log(log_path)
    outage = dict(log.get("discovery_outage") or {})
    last = parse_utc(outage["last_utc"]) if outage.get("last_utc") else None
    if not outage.get("started_utc") or last is None or now - last >= timedelta(hours=gap_h):
        outage = {"started_utc": iso, "last_utc": iso, "fail_count": 1}
    else:
        outage["last_utc"] = iso
        outage["fail_count"] = int(outage.get("fail_count") or 0) + 1
    log["discovery_outage"] = outage
    started = parse_utc(outage["started_utc"])
    elapsed = now - started
    sent = False
    reason = "waiting"
    if elapsed >= timedelta(hours=window_h):
        if not should_alert(log, DISCOVERY_SIG, now, window_h):
            reason = "deduped"
        else:
            msg = (f"Scheduled discovery has failed for {elapsed.total_seconds()/3600:.1f} h in a row "
                   f"({outage['fail_count']} tries). The pipeline will keep retrying each hour. Run: {run_url}")
            ok = publish(FAIL_TITLE, msg, click=run_url or None, env=env, http=http)
            if not ok:
                # Persist the outage so the clock keeps running, but do not stamp the alert time.
                log["updated_utc"] = utc_now_iso()
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(json.dumps(log, indent=1) + "\n")
                return {"signature": DISCOVERY_SIG, "sent": False, "reason": "send_failed", "changed": True,
                        "fail_count": outage["fail_count"]}
            record_alert(log, DISCOVERY_SIG, now)
            sent = True
            reason = "sent"
    log["updated_utc"] = utc_now_iso()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(json.dumps(log, indent=1) + "\n")
    return {"signature": DISCOVERY_SIG, "sent": sent, "reason": reason, "changed": True,
            "fail_count": outage["fail_count"]}


def clear_discovery_outage(log_path: Path = NOTIFY_LOG, *, now: datetime | None = None) -> dict:
    """Drop a recorded discovery outage after a successful search. Does not send a notice."""
    log = load_log(log_path)
    if not log.get("discovery_outage"):
        return {"changed": False, "reason": "none"}
    log.pop("discovery_outage", None)
    log["updated_utc"] = utc_now_iso()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(json.dumps(log, indent=1) + "\n")
    return {"changed": True, "reason": "cleared"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="maritime_monitor.v2.notices")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("failure-alert", help="deduped 'MEM pipeline failed' notice; writes the notify log")
    p.add_argument("--needs-json", default=os.environ.get("NEEDS_JSON", "{}"))
    p.add_argument("--run-url", required=True)
    p.add_argument("--event", default="scheduled")
    p.add_argument("--log", default=str(NOTIFY_LOG))
    p.add_argument("--window-hours", type=float, default=DEDUPE_HOURS)
    p = sub.add_parser("discovery-outage", help="record or clear a scheduled discovery outage; maybe alert")
    p.add_argument("--action", choices=["record", "clear"], required=True)
    p.add_argument("--run-url", default="")
    p.add_argument("--event", default="schedule")
    p.add_argument("--log", default=str(NOTIFY_LOG))
    p.add_argument("--window-hours", type=float, default=DEDUPE_HOURS)
    a = ap.parse_args(argv)
    if a.cmd == "discovery-outage":
        if a.action == "clear":
            res = clear_discovery_outage(Path(a.log))
        else:
            res = record_discovery_failure(Path(a.log), run_url=a.run_url, event=a.event,
                                           window_h=a.window_hours)
    else:
        try:
            needs = json.loads(a.needs_json or "{}")
        except json.JSONDecodeError:
            needs = {}
        res = run_failure_alert(needs, a.run_url, a.event, Path(a.log), window_h=a.window_hours)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as fh:
            fh.write(f"changed={'1' if res['changed'] else '0'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
