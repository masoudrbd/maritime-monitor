"""Production catch-up: process every missing pass in a look-back window, a few passes per run.

A scheduled run (cron 47 2,8,14,20 * * *, i.e. every 6 h) or a dispatch with rehearsal
unchecked and the form field ``window`` set to ``catchup=<days>`` (200 on the schedule)
discovers all R057 ASC / R166 DES passes of the last <days> days that are not in
state/v2/passes.json, plus radar-only passes whose ERA5 re-run is due (any age), and processes
up to ``max_passes`` of them (15 on the schedule). Each finished pass is merged into the live
data/index.json (the merge never drops a pass) and committed to the state file after the
deploy succeeded. Catch-up passes are never announced by push or email. The schedule continues
until the job summary says 0 passes left; a manual re-run with the same inputs is also fine.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

MAX_CATCHUP_DAYS = 400


def parse_catchup(text: str | None) -> int | None:
    """``catchup=200`` -> 200. Empty -> None (normal run). Anything else is an error on a real run."""
    raw = (text or "").strip()
    if not raw:
        return None
    key, sep, value = (p.strip() for p in raw.partition("="))
    if key.lower() != "catchup" or not sep:
        raise ValueError(f"window {raw!r}: on a real (non-rehearsal) run use catchup=<days>, e.g. catchup=200; "
                         "since=/now= are for rehearsals only")
    if not value.isdigit() or not 1 <= int(value) <= MAX_CATCHUP_DAYS:
        raise ValueError(f"window {raw!r}: catchup days must be a whole number from 1 to {MAX_CATCHUP_DAYS}")
    return int(value)


def write_report(path: str | Path, *, todo: list[str], done: list[dict], failed: list[str],
                 lookback_days: int | None, state: dict | None = None, now: datetime | None = None,
                 deferred: dict[str, str] | None = None) -> dict:
    """What this catch-up run did and how many passes the next catch-up run would still pick up.

    Left = selected but not reached this run, plus failed passes with attempts to spare, plus passes
    published radar-only whose ERA5 re-run is already due (CDS queue timeout on an old date).

    deferred maps pass_id -> reason for passes already on the site radar-only whose ERA5 could not be
    fetched this run (CDS queue full / queued / not available). They were not reprocessed and are still
    "left" (they are in `selected` and not in `processed`).
    """
    from .settings import parse_utc
    now = now or datetime.now(timezone.utc)
    passes = (state or {}).get("passes") or {}
    done_ids = [d["pass_id"] for d in done]
    not_reached = [p for p in todo if p not in done_ids and p not in failed]
    retry_failed = [p for p in failed if passes.get(p, {}).get("status") != "failed_skipped"]
    radar_only = [d["pass_id"] for d in done if d.get("model_src") != "ERA5"]
    rerun_due = [p for p in radar_only
                 if passes.get(p, {}).get("retry_after_utc") and parse_utc(passes[p]["retry_after_utc"]) <= now]
    rep = {
        "lookback_days": lookback_days,
        "selected": todo,
        "processed": done_ids,
        "processed_radar_only": radar_only,
        "failed": failed,
        "failed_gave_up": [p for p in failed if p not in retry_failed],
        "era5_deferred": dict(deferred or {}),
        "left": not_reached + retry_failed + rerun_due,
        "n_left": len(not_reached) + len(retry_failed) + len(rerun_due),
    }
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(rep, indent=1) + "\n")
    return rep


def render_summary(rep: dict) -> str:
    lines = ["## Catch-up", "",
             f"Window: last {rep.get('lookback_days')} days. Passes found to do at the start: {len(rep.get('selected', []))}.",
             "", f"Processed this run: {len(rep.get('processed', []))}"]
    for pid in rep.get("processed", []):
        tag = " (radar-only wind; ERA5 re-run queued)" if pid in rep.get("processed_radar_only", []) else ""
        lines.append(f"- {pid}{tag}")
    if rep.get("failed"):
        lines += ["", f"Failed this run (retried automatically after a backoff of 2-8 h, up to 5 tries): {', '.join(rep['failed'])}"]
    if rep.get("failed_gave_up"):
        lines += ["", f"Skipped after 5 failed tries (not retried automatically; retry by hand with pass_id): {', '.join(rep['failed_gave_up'])}"]
    n_left = rep.get("n_left", 0)
    deferred = rep.get("era5_deferred") or {}
    if deferred:
        by: dict[str, int] = {}
        for r in deferred.values():
            by[r] = by.get(r, 0) + 1
        lines += ["", f"Waiting for ERA5 (not reprocessed, still shown radar-only): {len(deferred)} ("
                      + ", ".join(f"{k}: {v}" for k, v in sorted(by.items())) + "). "
                      "queue_full means the Copernicus (CDS) account queue is full; queued jobs finish in hours "
                      "and the next run reuses them."]
    lines += ["", f"**Passes left: {n_left}.** " + ("Done. No need to run the catch-up again." if n_left == 0 else
                                                     "The next scheduled catch-up (every 6 h) will continue, or Run the workflow again with the same inputs"
                                                     + (" after the CDS queue has cleared (a few hours)." if deferred else "."))]
    lines.append("")
    lines.append("Catch-up passes are not announced (no push, no email).")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="maritime_monitor.v2.catchup")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("parse", help="print the catch-up days for a window string ('' when not a catch-up)")
    p.add_argument("window", nargs="?", default="")
    p = sub.add_parser("summary", help="markdown summary of a catch-up report")
    p.add_argument("report")
    a = ap.parse_args(argv)
    if a.cmd == "parse":
        try:
            days = parse_catchup(a.window)
        except ValueError as e:
            print(f"::error::{e}", file=sys.stderr)
            return 2
        print("" if days is None else days)
        return 0
    path = Path(a.report)
    if not path.exists():
        print("## Catch-up\n\nNo catch-up report (the process step did not finish).\n")
        return 0
    print(render_summary(json.loads(path.read_text())), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
