# Recorded AIS windows

Pass-timed AIS recordings live here as `data/ais/<pass_id>/positions.jsonl.gz`,
`static.jsonl.gz`, and `manifest.json`.

They are produced by `scripts/ais_collector.py --record-next-pass` (or the
`ais_record.yml` GitHub Action) for a window of 30 minutes before pass start
through 30 minutes after pass end, over the AOI plus a 0.3° buffer.

The v2 AIS matcher (`src/maritime_monitor/v2/ais_match.py`) can read these files
when matching is enabled, so radar vessels can be compared with broadcasts
observed at acquisition time (AISStream.io has no historical replay). Matching
is off by default (`config/v2/pipeline.json`, `ais.enabled` is false). The
archived v1 monitor is not the live pipeline.
