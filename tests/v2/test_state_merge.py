"""Semantic merge of concurrent state/v2/passes.json (and alert log) updates."""
import json
import subprocess
from pathlib import Path

from maritime_monitor.v2 import state

PID = "20261126_S1D_R166_DES"


def _rec(**kw):
    base = {"status": "era5_pending", "model_src": "radar_only_ERA5_pending",
            "t_mid_utc": "2026-11-26T02:14:49", "attempts": 2,
            "updated_utc": "2026-12-04T14:36:52Z", "processed_utc": "2026-12-04T14:36:52Z"}
    base.update(kw)
    return base


def _st(*pairs):
    return {"version": 1, "passes": {k: v for k, v in pairs}}


def test_union_never_drops_a_pass():
    ours = _st(("A", _rec(status="published", model_src="ERA5")),
               ("B", _rec(status="failed", attempts=1)))
    theirs = _st(("C", _rec(status="published", model_src="ERA5")),
                 ("B", _rec(status="era5_pending")))
    merged = state.merge_pass_states(ours, theirs)
    assert set(merged["passes"]) == {"A", "B", "C"}
    assert merged["passes"]["B"]["status"] == "era5_pending"  # pending beats failed
    # inputs not mutated
    assert "C" not in ours["passes"] and "A" not in theirs["passes"]


def test_published_era5_beats_pending_radar_only_either_way():
    done = _rec(status="published", model_src="ERA5", attempts=3,
                updated_utc="2026-12-05T03:23:52Z", processed_utc="2026-12-05T03:23:52Z")
    pending = _rec(status="era5_pending", model_src="radar_only_ERA5_pending", attempts=2,
                   updated_utc="2026-12-04T14:36:52Z")
    # This is the 5 Dec scheduled-run conflict: catch-up had 15 new passes + stale 26 Nov;
    # the scheduled run had 43 passes and 26 Nov as published.
    ours = _st((PID, done), ("OLD", _rec(status="published", model_src="ERA5")))
    theirs = _st((PID, pending), ("NEW1", _rec(status="era5_pending")),
                 ("NEW2", _rec(status="published", model_src="ERA5")))
    merged = state.merge_pass_states(ours, theirs)
    assert set(merged["passes"]) == {PID, "OLD", "NEW1", "NEW2"}
    assert merged["passes"][PID]["status"] == "published"
    assert merged["passes"][PID]["model_src"] == "ERA5"
    assert merged["passes"][PID]["attempts"] == 3
    # the other way around (ours is the catch-up file)
    merged2 = state.merge_pass_states(theirs, ours)
    assert merged2["passes"][PID]["status"] == "published"
    assert set(merged2["passes"]) == set(merged["passes"])


def test_era5_model_beats_radar_only_when_status_matches():
    a = _rec(status="published", model_src="radar_only_ERA5_pending", updated_utc="2026-12-05T03:00:00Z")
    b = _rec(status="published", model_src="ERA5", updated_utc="2026-12-05T02:00:00Z")
    assert state.prefer_record(a, b)["model_src"] == "ERA5"
    assert state.prefer_record(b, a)["model_src"] == "ERA5"


def test_later_stamp_wins_when_status_and_model_tie():
    a = _rec(status="published", model_src="ERA5", updated_utc="2026-12-05T01:00:00Z", counts={"slicks": 1})
    b = _rec(status="published", model_src="ERA5", updated_utc="2026-12-05T02:00:00Z", counts={"slicks": 9})
    assert state.prefer_record(a, b)["counts"]["slicks"] == 9


def test_skipped_does_not_beat_published_or_pending():
    skipped = _rec(status="skipped")
    assert state.prefer_record(skipped, _rec(status="published", model_src="ERA5"))["status"] == "published"
    assert state.prefer_record(skipped, _rec(status="era5_pending"))["status"] == "era5_pending"
    assert state.prefer_record(skipped, _rec(status="failed"))["status"] == "failed"


def test_cli_merge_writes_the_union(tmp_path):
    ours = tmp_path / "ours.json"
    theirs = tmp_path / "theirs.json"
    out = tmp_path / "out.json"
    state.save(_st((PID, _rec(status="published", model_src="ERA5"))), ours)
    state.save(_st(("X", _rec(status="era5_pending"))), theirs)
    assert state.main(["merge", "--ours", str(ours), "--theirs", str(theirs), "--out", str(out)]) == 0
    merged = json.loads(out.read_text())
    assert set(merged["passes"]) == {PID, "X"}
    assert merged["passes"][PID]["status"] == "published"


def test_alert_log_union_keeps_sent_times():
    ours = {"version": 1, "email_last_sent_utc": "2026-12-05T01:00:00Z",
            "passes": {"A": {"pass_id": "A", "ntfy": {"all": "2026-12-05T01:00:00Z"}, "email": {}, "skipped": None}}}
    theirs = {"version": 1, "email_last_sent_utc": "2026-12-04T01:00:00Z",
              "passes": {"B": {"pass_id": "B", "ntfy": {}, "email": {}, "skipped": "baseline"},
                         "A": {"pass_id": "A", "ntfy": {"all": "expired", "medium": "2026-12-05T00:00:00Z"},
                               "email": {"all": "2026-12-05T00:30:00Z"}, "skipped": None}}}
    m = state.merge_alert_logs(ours, theirs)
    assert set(m["passes"]) == {"A", "B"}
    assert m["email_last_sent_utc"] == "2026-12-05T01:00:00Z"
    assert m["passes"]["A"]["ntfy"]["all"] == "2026-12-05T01:00:00Z"  # real time beats expired
    assert m["passes"]["A"]["ntfy"]["medium"] == "2026-12-05T00:00:00Z"
    assert m["passes"]["A"]["email"]["all"] == "2026-12-05T00:30:00Z"
    assert m["passes"]["B"]["skipped"] == "baseline"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_commit_push_merges_a_concurrent_update(tmp_path):
    """Two clones of the same branch; the later push must keep both sides' passes."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "main")
    _git(origin, "config", "user.name", "test")
    _git(origin, "config", "user.email", "t@example.com")
    (origin / "state" / "v2").mkdir(parents=True)
    start = _st(("OLD", _rec(status="published", model_src="ERA5")))
    (origin / "state" / "v2" / "passes.json").write_text(json.dumps(start, indent=1) + "\n")
    _git(origin, "add", "state/v2/passes.json")
    _git(origin, "commit", "-m", "start")
    # Bare origin so both clones can push
    bare = tmp_path / "bare.git"
    _git(tmp_path, "clone", "--bare", str(origin), str(bare))

    def clone(name):
        dest = tmp_path / name
        _git(tmp_path, "clone", str(bare), str(dest))
        _git(dest, "config", "user.name", "test")
        _git(dest, "config", "user.email", "t@example.com")
        return dest

    a, b = clone("a"), clone("b")
    # Clone A: 26 Nov done (scheduled run). Clone B: catch-up added NEW, 26 Nov still pending.
    pa = a / "state" / "v2" / "passes.json"
    pb = b / "state" / "v2" / "passes.json"
    state.save(_st(("OLD", _rec(status="published", model_src="ERA5")),
                   (PID, _rec(status="published", model_src="ERA5", attempts=3,
                              updated_utc="2026-12-05T03:23:52Z"))), pa)
    state.save(_st(("OLD", _rec(status="published", model_src="ERA5")),
                   (PID, _rec(status="era5_pending", attempts=2)),
                   ("NEW", _rec(status="era5_pending"))), pb)
    # B pushes first (catch-up).
    assert state.commit_and_push(pb, "state from catch-up", retries=3, backoff_s=0.1) == 0
    # A then tries to push: rebase would conflict; semantic merge must succeed.
    rc = state.commit_and_push(pa, "state from scheduled", retries=3, backoff_s=0.1)
    assert rc == 0
    _git(a, "fetch")
    final = json.loads(subprocess.run(
        ["git", "show", "origin/main:state/v2/passes.json"], cwd=a, check=True,
        capture_output=True, text=True).stdout)
    assert set(final["passes"]) == {"OLD", PID, "NEW"}
    assert final["passes"][PID]["status"] == "published"
    assert final["passes"][PID]["model_src"] == "ERA5"
    assert final["passes"]["NEW"]["status"] == "era5_pending"


def test_commit_push_noop_when_file_unchanged(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "user.email", "t@example.com")
    f = repo / "state" / "v2" / "passes.json"
    f.parent.mkdir(parents=True)
    state.save(_st(("A", _rec(status="published", model_src="ERA5"))), f)
    _git(repo, "add", "state/v2/passes.json")
    _git(repo, "commit", "-m", "start")
    assert state.commit_and_push(f, "noop") == 0
    log = _git(repo, "log", "--oneline").stdout.strip().splitlines()
    assert len(log) == 1
