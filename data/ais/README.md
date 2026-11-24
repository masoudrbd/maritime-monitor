# Recorded AIS windows

Pass-timed AIS recordings live here as `data/ais/<pass_id>/positions.jsonl.gz`,
`static.jsonl.gz`, and `manifest.json`.

They are produced by `scripts/ais_collector.py --record-next-pass` (or the
`ais_record.yml` GitHub Action) for a window of 30 minutes before pass start
through 30 minutes after pass end, over the AOI plus a 0.3° buffer.

The monitor pipeline reads these files when processing the matching Sentinel-1
pass so CFAR vessel detections can be compared with broadcasts observed at
acquisition time (AISStream.io has no historical replay).
