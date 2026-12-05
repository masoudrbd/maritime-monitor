"""Rehearsal of the scheduled pipeline.

A rehearsal runs the same discovery, retry selection, processing, wind and index
steps, then writes the map only to the preview folder and sends notices that are
marked as tests. It does not push state to main. Scheduled runs do not set
MM_REHEARSAL, so they never take these branches.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

FOCUS_PASS = "20261126_S1D_R166_DES"
OPENEO_SKIP = "SKIPPED (would use openEO credits)"
PRODUCTION_GROUP = "maritime-monitor-v2"            # manual production / catch-up runs
SCHEDULED_GROUP = "maritime-monitor-v2-scheduled"   # the hourly cron (see runguard.py)
REHEARSAL_GROUP = "maritime-monitor-v2-rehearsal"


def is_rehearsal(event_name: str, rehearsal: bool) -> bool:
    """True only for a manual run with the rehearsal input on. A cron never qualifies."""
    return event_name == "workflow_dispatch" and bool(rehearsal)


def concurrency_group(event_name: str, rehearsal: bool, window: str = "", schedule: str = "") -> str:
    if is_rehearsal(event_name, rehearsal):
        return REHEARSAL_GROUP
    hourly = (event_name == "schedule" and schedule != "47 2,8,14,20 * * *") or (
        event_name == "workflow_dispatch" and not rehearsal and window == "hourly")
    return SCHEDULED_GROUP if hourly else PRODUCTION_GROUP


TEST_KEYS = ("forget", "fail", "stac429")


def parse_rehearsal_options(text: str | None) -> dict:
    """All keys of the rehearsal window field.

    ``since=21``  look-back days;  ``now=2026-12-06T02:15:00Z``  pretend clock.
    Test-only keys (honoured only when MM_REHEARSAL=1, i.e. a rehearsal):
      ``forget=PID[,PID]``  treat these passes as absent from the state (so they look new),
      ``fail=PID[,PID]``    force a failure of these passes (exercises the retry bookkeeping),
      ``stac429=N``         the first N STAC requests get a synthetic HTTP 429 (exercises the retries).
      ``dispatchprobe=1``   the check job dispatches ONE no-op rehearsal with GITHUB_TOKEN (proves a workflow can
                            start another; the child has no probe key, so it cannot recurse).
    """
    from .settings import parse_pass_id, parse_utc

    raw = (text or "").strip()
    out: dict = {"since": None, "now": "", "forget": [], "fail": [], "stac429": 0, "dispatchprobe": False}
    if not raw:
        return out
    seen: set[str] = set()
    for part in raw.split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"rehearsal_clock entry {part!r} must look like since=21 or now=2026-12-06T02:15:00Z")
        key, value = (x.strip() for x in part.split("=", 1))
        if key in seen:
            raise ValueError(f"rehearsal_clock repeats {key}")
        seen.add(key)
        if key == "since":
            if not value.isdigit() or int(value) < 1:
                raise ValueError("rehearsal_clock since must be a positive number of days")
            out["since"] = int(value)
        elif key == "now":
            parse_utc(value)
            out["now"] = value
        elif key in ("forget", "fail"):
            ids = [v.strip() for v in value.split(",") if v.strip()]
            if not ids:
                raise ValueError(f"rehearsal_clock {key} needs at least one pass id")
            for pid in ids:
                parse_pass_id(pid)  # raises on a malformed id
            out[key] = ids
        elif key == "dispatchprobe":
            if value != "1":
                raise ValueError("rehearsal_clock dispatchprobe must be 1")
            out["dispatchprobe"] = True
        elif key == "stac429":
            if not value.isdigit() or not 0 < int(value) <= 20:
                raise ValueError("rehearsal_clock stac429 must be 1..20")
            out["stac429"] = int(value)
        else:
            raise ValueError(f"rehearsal_clock unknown key {key!r} (use since, now, forget, fail, stac429, dispatchprobe)")
    return out


def parse_rehearsal_clock(text: str | None) -> tuple[int | None, str]:
    """Split the form field into (since_days, simulate_now). Test-only keys are accepted and ignored here.

    Empty means "caller default" for the window and the real clock for the time.
    """
    o = parse_rehearsal_options(text)
    return o["since"], o["now"]


def rehearsal_test_options(env=None) -> dict:
    """Test-only options, or an empty dict outside a rehearsal (a cron or production run never gets them)."""
    import os

    env = os.environ if env is None else env
    if env.get("MM_REHEARSAL") != "1":
        return {}
    o = parse_rehearsal_options(env.get("MM_REHEARSAL_OPTS", ""))
    return {k: o[k] for k in TEST_KEYS if o[k]}


def choose_backend(requested: str, *, rehearsal: bool, use_openeo: bool) -> tuple[str, str | None]:
    """Scheduled runs keep the requested backend. A rehearsal uses openEO only when asked."""
    if not rehearsal:
        return requested, None
    if use_openeo:
        return "openeo", None
    if requested == "openeo":
        return "cdse_cog", OPENEO_SKIP
    return "cdse_cog", None


def process_report(path: str, *, selected: list[str], done: list[dict], state: dict, focus: str) -> None:
    rec = (state.get("passes") or {}).get(focus) or {}
    processed = {d["pass_id"]: d for d in done}
    hit = processed.get(focus)
    body = {
        "result": "PASS" if done else ("FAIL" if selected else "SKIPPED"),
        "detail": f"{len(done)} processed of {len(selected)} selected",
        "selected": selected,
        "processed": [
            {"pass_id": d.get("pass_id"), "model_src": d.get("model_src"), "era5_reason": d.get("era5_reason"),
             "t_mid_utc": d.get("t_mid_utc")}
            for d in done
        ],
        "focus": {
            "pass_id": focus,
            "in_selection": focus in selected,
            "processed": focus in processed,
            "model_src": (hit or rec).get("model_src"),
            "era5_reason": (hit or {}).get("era5_reason") or rec.get("era5_reason"),
            "status": rec.get("status"),
            "retry_after_utc": rec.get("retry_after_utc"),
        },
    }
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(body, indent=1) + "\n")


def index_diff(live: dict | None, entries: list[dict]) -> list[str]:
    by = {p.get("pass_id"): p for p in (live or {}).get("passes") or []}
    lines = []
    for e in entries:
        pid = e.get("pass_id")
        old = by.get(pid)
        new = e.get("model_src")
        if old is None:
            lines.append(f"{pid}: not on the live index; this run has {new}")
        else:
            lines.append(f"{pid}: live {old.get('model_src')} -> this run {new}")
    return lines


def _cell(step: str, result: str, detail: str) -> str:
    detail = (detail or "").replace("|", "/").replace("\n", " ")
    return f"| {step} | {result} | {detail} |"


def render_summary(process: dict | None, deploy: dict | None, alerts: dict | None,
                   live: dict | None, live_error: str | None = None) -> str:
    """One markdown table for the Actions job summary."""
    rows = ["# Rehearsal", "", "Preview folder only. Nothing was pushed to main, and the live map was not written.",
            "", "| Step | Result | Detail |", "| --- | --- | --- |"]
    if process is None:
        rows.append(_cell("processing", "SKIPPED", "no process report"))
    else:
        rows.append(_cell("selection", str(process.get("result") or "FAIL"), str(process.get("detail") or "")))
        rows.append(_cell("processing", str(process.get("result") or "FAIL"), str(process.get("detail") or "")))
        for p in process.get("processed") or []:
            wind = p.get("model_src") or "unknown"
            reason = p.get("era5_reason")
            extra = f", CDS/ERA5: {reason}" if reason else ""
            rows.append(_cell(f"wind {p.get('pass_id')}", "PASS", f"{wind}{extra}"))
        focus = process.get("focus") or {}
        if focus and not focus.get("processed"):
            if focus.get("in_selection"):
                detail = "selected but not processed this run (max passes)"
            else:
                detail = f"not selected (state {focus.get('status')}, retry {focus.get('retry_after_utc')})"
            rows.append(_cell(f"wind {focus.get('pass_id')}", "SKIPPED", detail))
    if deploy is None:
        rows.append(_cell("deploy", "SKIPPED", "no deploy report"))
        rows.append(_cell("validation", "SKIPPED", "deploy did not run"))
    else:
        rows.append(_cell("deploy", str(deploy.get("result") or "FAIL"),
                          str(deploy.get("detail") or deploy.get("remote") or "")))
        valid = "PASS" if deploy.get("result") == "PASS" else str(deploy.get("result") or "FAIL")
        rows.append(_cell("validation", valid, "index check inside the preview deploy"))
    if alerts is None:
        rows.append(_cell("ntfy", "SKIPPED", "no alerts report"))
        rows.append(_cell("email", "SKIPPED", "no alerts report"))
    else:
        rows.append(_cell("ntfy", str(alerts.get("ntfy_result") or "SKIPPED"), str(alerts.get("ntfy_detail") or "")))
        email = alerts.get("email") or {}
        rows.append(_cell("email", str(email.get("result") or "SKIPPED"), str(email.get("detail") or "")))
        for m in alerts.get("ntfy") or []:
            rows.append(_cell(f"ntfy {m.get('tier')}", "PASS" if m.get("ok") else "FAIL", str(m.get("title") or "")))
    rows.append(_cell("state commit", "SKIPPED", "rehearsal does not push state/ to main"))
    rows.append("")
    rows.append("## Diff against the live index")
    if live_error:
        rows.append(f"Live index was not read: {live_error}")
    else:
        entries = (process or {}).get("processed") or []
        diff = index_diff(live, entries)
        rows.append("\n".join(diff) if diff else "No processed passes to compare.")
    rows.append("")
    return "\n".join(rows) + "\n"


def _load(path: str | None) -> dict | None:
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    return json.loads(p.read_text())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="maritime_monitor.v2.rehearsal")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("summary")
    p.add_argument("--process", default="")
    p.add_argument("--deploy", default="")
    p.add_argument("--alerts", default="")
    p.add_argument("--fetch-live", action="store_true")
    p.add_argument("--out", default="")
    a = ap.parse_args(argv)
    live, err = None, None
    if a.fetch_live:
        try:
            from .alerts import fetch_index
            from .settings import pipeline_cfg

            live = fetch_index(pipeline_cfg()["alerts"]["site_url"])
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
    text = render_summary(_load(a.process), _load(a.deploy), _load(a.alerts), live, err)
    if a.out:
        Path(a.out).write_text(text)
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
