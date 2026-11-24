#!/usr/bin/env python3
"""Record AISStream.io traffic for predicted Sentinel-1 pass windows.

Because AISStream.io has no historical replay and Sentinel-1 GRD products
arrive hours after acquisition, run this collector (or the ais_record.yml
GitHub Action) so the monitor can match CFAR detections against broadcasts
observed at pass time.

Examples:
  python scripts/ais_collector.py --record-next-pass --zone hormuz
  python scripts/ais_collector.py --zone hormuz --duration 180
  python scripts/ais_collector.py --record-pass 20261127_S1D_R093_DES --zone hormuz
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from maritime_monitor.ais_recorder import (  # noqa: E402
    DEFAULT_AIS_DIR,
    DEFAULT_MAX_WAIT_HOURS,
    record_duration,
    record_next_pass,
    record_pass,
)
from maritime_monitor.pass_predictor import next_pass_after, predict_passes  # noqa: E402


def main() -> int:
    load_dotenv()
    p = argparse.ArgumentParser(
        description="Record AISStream.io positions around predicted Sentinel-1 passes",
    )
    p.add_argument("--zone", default="hormuz", help="AOI zone id (default hormuz)")
    p.add_argument(
        "--duration",
        type=int,
        default=0,
        help="Live capture for this many seconds (0 = not used). For smoke tests.",
    )
    p.add_argument(
        "--record-next-pass",
        action="store_true",
        help="If the next pass window starts within --max-wait-hours, sleep and record; else exit.",
    )
    p.add_argument(
        "--record-pass",
        type=str,
        default=None,
        help="Record the AIS window for this pass_id (looked up from the predictor).",
    )
    p.add_argument(
        "--max-wait-hours",
        type=float,
        default=DEFAULT_MAX_WAIT_HOURS,
        help="With --record-next-pass, exit if the window is farther than this (default 5 h).",
    )
    p.add_argument("--days", type=int, default=14, help="Forecast horizon when looking up the next pass")
    p.add_argument("--out-dir", type=Path, default=None, help="Override output directory")
    p.add_argument("--list-passes", action="store_true", help="Print predicted passes and exit")
    args = p.parse_args()

    key = (os.getenv("AISSTREAM_API_KEY") or "").strip()

    if args.list_passes:
        result = predict_passes(zone_id=args.zone, days=args.days)
        result.pop("_passes", None)
        print(json.dumps(result, indent=2))
        return 0

    if args.record_next_pass:
        if not key:
            print("Error: AISSTREAM_API_KEY is not set.", file=sys.stderr)
            return 1
        result = record_next_pass(
            zone_id=args.zone,
            max_wait_hours=args.max_wait_hours,
            ais_root=args.out_dir or DEFAULT_AIS_DIR,
            api_key=key,
            days=args.days,
        )
        print(json.dumps({k: v for k, v in result.items() if k != "manifest" or True}, indent=2, default=str))
        return 0 if result.get("status") in {"recorded", "too_far", "no_pass", "missed"} else 1

    if args.record_pass:
        if not key:
            print("Error: AISSTREAM_API_KEY is not set.", file=sys.stderr)
            return 1
        result = predict_passes(zone_id=args.zone, days=max(args.days, 21))
        found = next((p for p in result.get("_passes") or [] if p.pass_id == args.record_pass), None)
        if found is None:
            # Try a slightly wider search from a few days ago in case the pass just happened
            print(f"Error: pass_id {args.record_pass} was not in the {args.days}-day forecast.", file=sys.stderr)
            return 1
        manifest = record_pass(
            found,
            zone_id=args.zone,
            api_key=key,
            ais_root=args.out_dir or DEFAULT_AIS_DIR,
            sleep_until_start=True,
        )
        print(json.dumps(manifest, indent=2))
        return 0

    if args.duration > 0:
        if not key:
            print("Error: AISSTREAM_API_KEY is not set.", file=sys.stderr)
            return 1
        manifest = record_duration(
            zone_id=args.zone,
            duration_sec=args.duration,
            api_key=key,
            out_dir=args.out_dir,
        )
        print(json.dumps(manifest, indent=2))
        return 0

    print("Error: specify --record-next-pass, --record-pass ID, --duration SEC, or --list-passes.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
