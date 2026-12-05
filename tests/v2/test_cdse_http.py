"""CDSE HTTP retries (429/5xx, connection errors, Retry-After) and scheduled discovery soft-skip."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from maritime_monitor.v2 import discovery, http as cdse_http, notices, run, state

REPO = Path(__file__).resolve().parents[2]
WF = (REPO / ".github/workflows/pipeline_v2.yml").read_text()
T0 = datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)
STAC = "https://stac.dataspace.copernicus.eu/v1/search"


class FakeResp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._body = body if body is not None else {"features": [], "links": []}
        self.content = b"" if not isinstance(body, (bytes, bytearray)) else body
        self.closed = False

    def json(self):
        return self._body

    def close(self):
        self.closed = True

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} for url: {STAC}")


class FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected {method} {url}")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class Sleeper:
    def __init__(self):
        self.slept = []

    def __call__(self, s):
        self.slept.append(s)


# ------------------------------------------------------------------ parse / backoff / request
def test_parse_retry_after_seconds_and_http_date():
    assert cdse_http.parse_retry_after("12") == 12.0
    assert cdse_http.parse_retry_after(" 0 ") == 0.0
    assert cdse_http.parse_retry_after(None) is None
    assert cdse_http.parse_retry_after("nope") is None
    # HTTP-date 30 s in the future
    when = T0 + timedelta(seconds=30)
    header = when.strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert cdse_http.parse_retry_after(header, now=T0) == pytest.approx(30.0)


def test_backoff_is_exponential_with_optional_jitter():
    assert [cdse_http.backoff_seconds(i, jitter=False) for i in range(6)] == [2, 4, 8, 16, 32, 60]
    # cap
    assert cdse_http.backoff_seconds(10, jitter=False) == 60
    # Retry-After wins over the exponential schedule
    assert cdse_http.backoff_seconds(0, retry_after=17, jitter=False) == 17
    rng = __import__("random").Random(0)
    j = cdse_http.backoff_seconds(1, jitter=True, rng=rng)  # base 4, plus 0–1.0
    assert 4 <= j <= 4 + max(0.5, 1.0)


def test_request_retries_429_then_succeeds():
    http = FakeHttp([FakeResp(429, headers={"Retry-After": "3"}), FakeResp(200, {"ok": 1})])
    slept = Sleeper()
    r = cdse_http.request("POST", STAC, http=http, json={"q": 1}, sleeper=slept,
                          rng=__import__("random").Random(0))
    assert r.status_code == 200 and r.json() == {"ok": 1}
    assert [c[0] for c in http.calls] == ["POST", "POST"]
    assert slept.slept and slept.slept[0] >= 3  # honored Retry-After=3, plus jitter


def test_request_retries_connection_error_then_succeeds():
    http = FakeHttp([requests.ConnectionError("reset"), FakeResp(200, {"ok": 1})])
    r = cdse_http.request("GET", STAC, http=http, sleeper=Sleeper(), rng=__import__("random").Random(1),
                          max_wait=60)
    assert r.status_code == 200
    assert len(http.calls) == 2


def test_request_retries_503_and_exhausts_budget():
    http = FakeHttp([FakeResp(503) for _ in range(20)])
    slept = Sleeper()
    with pytest.raises(cdse_http.RetryError, match="HTTP 503"):
        cdse_http.request("POST", STAC, http=http, sleeper=slept, rng=__import__("random").Random(0),
                          max_wait=10, timeout=5)
    assert slept.slept and sum(slept.slept) == pytest.approx(10, abs=0.01)
    assert len(http.calls) >= 2


# ------------------------------------------------------------------ STAC search: one range, polite pages
def test_search_is_one_bbox_date_range_and_retries_then_pauses_between_pages(monkeypatch):
    page1 = {
        "features": [{"id": "a", "links": []}],
        "links": [{"rel": "next", "href": "https://stac.dataspace.copernicus.eu/v1/search?page=2", "method": "GET"}],
    }
    page2 = {"features": [{"id": "b"}], "links": []}
    http = FakeHttp([
        FakeResp(429, headers={"Retry-After": "2"}),
        FakeResp(200, page1),
        FakeResp(200, page2),
    ])
    slept = Sleeper()

    real_request = cdse_http.request

    def _req(method, url, **kw):
        return real_request(method, url, http=http, sleeper=slept, rng=__import__("random").Random(0), **kw)

    monkeypatch.setattr(discovery.cdse_http, "request_json", lambda method, url, **kw: _req(method, url, **kw).json())

    start = datetime(2026, 5, 1, tzinfo=timezone.utc)
    end = datetime(2026, 11, 20, tzinfo=timezone.utc)
    # search() will also budget.take(PAGE_PAUSE) using time.sleep by default unless we patch WaitBudget.take
    # WaitBudget.take uses time.sleep unless we inject sleeper. search() creates its own WaitBudget
    # and calls budget.take(PAGE_PAUSE) which uses time.sleep. Patch time.sleep on cdse_http or WaitBudget.
    monkeypatch.setattr(cdse_http.time, "sleep", slept)

    feats = discovery.search(start, end)
    assert [f["id"] for f in feats] == ["a", "b"]
    # one POST for the whole date range, not one per day, then one GET for the next page
    methods = [(m, u) for m, u, _ in http.calls]
    posts = [u for m, u, _ in http.calls if m == "POST"]
    assert len(posts) == 2  # 429 then 200 of the same search
    assert all(u == STAC or "stac.dataspace" in u for u in posts)
    # payload has one datetime range covering the full window
    payload = http.calls[0][2]["json"]
    assert payload["datetime"].startswith("2026-05-01T") and payload["datetime"].endswith("2026-11-20T00:00:00Z")
    assert "/" in payload["datetime"]
    assert http.calls[-1][0] == "GET"
    # Retry-After wait plus a page pause
    assert any(s >= 2 for s in slept.slept)
    assert any(s == pytest.approx(cdse_http.PAGE_PAUSE) or s == cdse_http.PAGE_PAUSE for s in slept.slept)


# ------------------------------------------------------------------ cmd_discover soft skip vs manual fail
def test_cmd_discover_skip_on_retry_error_writes_empty_todo(tmp_path, monkeypatch):
    monkeypatch.setattr(run.discovery, "discover", lambda **k: (_ for _ in ()).throw(cdse_http.RetryError("HTTP 429")))
    monkeypatch.setattr(run.state, "load", lambda: {"version": 1, "passes": {}})
    out = tmp_path / "todo.json"
    gh = tmp_path / "gh.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh))
    rc = run.cmd_discover(type("A", (), {"now": None, "since_days": None, "lookback_days": 10,
                                          "catchup": False, "out": str(out), "on_error": "skip"})())
    assert rc == 0
    assert json.loads(out.read_text()) == []
    assert "discovery_skipped=1" in gh.read_text()


def test_cmd_discover_default_still_fails_after_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(run.discovery, "discover", lambda **k: (_ for _ in ()).throw(cdse_http.RetryError("HTTP 429")))
    monkeypatch.setattr(run.state, "load", lambda: {"version": 1, "passes": {}})
    out = tmp_path / "todo.json"
    rc = run.cmd_discover(type("A", (), {"now": None, "since_days": None, "lookback_days": 10,
                                          "catchup": False, "out": str(out), "on_error": "fail"})())
    assert rc == 1
    assert not out.exists()


def test_cmd_discover_success_flags_clear_outage_when_one_is_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(run.discovery, "discover", lambda **k: [])
    monkeypatch.setattr(run.state, "load", lambda: {"version": 1, "passes": {}})
    monkeypatch.setattr(run.state, "todo", lambda *a, **k: [])
    log = tmp_path / "notify_log.json"
    log.write_text(json.dumps({"version": 1, "failure_alerts": {},
                               "discovery_outage": {"started_utc": "2026-12-05T01:00:00Z",
                                                    "last_utc": "2026-12-05T07:00:00Z", "fail_count": 6}}))
    monkeypatch.setattr(notices, "NOTIFY_LOG", log)
    # cmd_discover imports notices.load_log which uses the default path. Patch load_log instead.
    monkeypatch.setattr(notices, "load_log", lambda path=None: json.loads(log.read_text()))
    gh = tmp_path / "gh.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh))
    out = tmp_path / "todo.json"
    rc = run.cmd_discover(type("A", (), {"now": None, "since_days": None, "lookback_days": 10,
                                          "catchup": False, "out": str(out), "on_error": "fail"})())
    assert rc == 0
    assert "clear_outage=1" in gh.read_text()


# ------------------------------------------------------------------ discovery outage alerts: wait 6 h, then dedupe
def test_discovery_outage_alerts_only_after_six_hours_in_a_row(tmp_path):
    log = tmp_path / "notify_log.json"
    class H:
        def __init__(self):
            self.calls = []
        def post(self, url, json=None, headers=None, timeout=None):
            self.calls.append((url, json))
            return type("R", (), {"status_code": 200})()
    http = H()
    kw = dict(log_path=log, run_url="https://run/1", env={"NTFY_TOPIC": "t"}, http=http)

    r0 = notices.record_discovery_failure(now=T0, **kw)
    assert not r0["sent"] and r0["reason"] == "waiting" and r0["changed"]
    r1 = notices.record_discovery_failure(now=T0 + timedelta(hours=1), **kw)
    assert not r1["sent"] and r1["fail_count"] == 2
    for h in (2, 3, 4):
        assert not notices.record_discovery_failure(now=T0 + timedelta(hours=h), **kw)["sent"]
    r5 = notices.record_discovery_failure(now=T0 + timedelta(hours=5, minutes=59), **kw)
    assert not r5["sent"]
    r6 = notices.record_discovery_failure(now=T0 + timedelta(hours=6), **kw)
    assert r6["sent"] and r6["reason"] == "sent" and len(http.calls) == 1
    assert http.calls[0][1]["title"] == "MEM pipeline failed"
    # next hour is deduped
    r7 = notices.record_discovery_failure(now=T0 + timedelta(hours=7), **kw)
    assert not r7["sent"] and r7["reason"] == "deduped" and len(http.calls) == 1
    # a long gap starts a new outage (not "in a row") and does not alert immediately
    r_new = notices.record_discovery_failure(now=T0 + timedelta(hours=12), **kw)
    assert not r_new["sent"] and r_new["reason"] == "waiting" and r_new["fail_count"] == 1


def test_discovery_outage_failed_send_is_retried_and_success_clears(tmp_path):
    log = tmp_path / "n.json"

    class H:
        def __init__(self, code):
            self.code, self.calls = code, []
        def post(self, url, json=None, headers=None, timeout=None):
            self.calls.append(json)
            return type("R", (), {"status_code": self.code})()

    bad = H(500)
    r = notices.record_discovery_failure(log, now=T0 + timedelta(hours=6),
                                         run_url="u", env={"NTFY_TOPIC": "t"}, http=bad,
                                         # start already 6 h ago: seed the log
                                         )
    # first call also creates the outage at T0+6, so elapsed is 0. Seed first.
    if log.exists():
        log.unlink()
    notices.record_discovery_failure(log, now=T0, run_url="u", env={"NTFY_TOPIC": "t"}, http=H(200))
    for h in range(1, 6):
        notices.record_discovery_failure(log, now=T0 + timedelta(hours=h),
                                         run_url="u", env={"NTFY_TOPIC": "t"}, http=H(200))
    r = notices.record_discovery_failure(log, now=T0 + timedelta(hours=6),
                                         run_url="u", env={"NTFY_TOPIC": "t"}, http=bad)
    assert not r["sent"] and r["reason"] == "send_failed" and r["changed"]
    # no alert stamp, so the next hour sends
    good = H(200)
    r2 = notices.record_discovery_failure(log, now=T0 + timedelta(hours=7),
                                          run_url="u", env={"NTFY_TOPIC": "t"}, http=good)
    assert r2["sent"] and len(good.calls) == 1
    # success clears
    c = notices.clear_discovery_outage(log)
    assert c["changed"] and "discovery_outage" not in json.loads(log.read_text())
    assert notices.clear_discovery_outage(log)["changed"] is False


def test_merge_keeps_the_earliest_discovery_outage_start():
    a = {"failure_alerts": {"discovery": "2026-12-05T14:00:00Z"},
         "discovery_outage": {"started_utc": "2026-12-05T08:00:00Z", "last_utc": "2026-12-05T10:00:00Z", "fail_count": 3}}
    b = {"failure_alerts": {"deploy": "2026-12-05T09:00:00Z"},
         "discovery_outage": {"started_utc": "2026-12-05T09:00:00Z", "last_utc": "2026-12-05T11:00:00Z", "fail_count": 2}}
    m = state.merge_notify_logs(a, b)
    assert m["discovery_outage"] == {"started_utc": "2026-12-05T08:00:00Z",
                                     "last_utc": "2026-12-05T11:00:00Z", "fail_count": 3}
    assert m["failure_alerts"]["discovery"] == "2026-12-05T14:00:00Z"
    assert m["failure_alerts"]["deploy"] == "2026-12-05T09:00:00Z"


# ------------------------------------------------------------------ workflow wiring
def test_scheduled_discover_uses_on_error_skip_and_manual_does_not():
    assert "--on-error skip" in WF
    # only when the event is schedule, not for catch-up / manual
    assert 'if [ "$HOURLY" = 1 ]; then args+=(--on-error skip); fi' in WF  # cron and hourly-by-dispatch only
    assert "discovery-outage --action" in WF
    assert "needs.check.outputs.discovery_skipped" in WF
    # check job stays read-only (the notice job commits the log)
    import re
    m = re.search(r"^  check:\n(.*?)(?=^  [a-z][\w-]*:\n)", WF, re.S | re.M)
    assert "contents: write" not in m.group(1)
    m = re.search(r"^  discovery-notice:\n(.*?)(?=^  [a-z][\w-]*:\n)", WF, re.S | re.M)
    assert m and "contents: write" in m.group(1)
    assert "continue-on-error: true" in m.group(1)
    # notify-failure still ignores rehearsals and still does not run on a clean skip
    assert "if: failure() && !(github.event_name == 'workflow_dispatch' && inputs.rehearsal)" in WF
