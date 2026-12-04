"""Alerts: new-pass detection, messages, dedupe, preliminary handling, ntfy and Buttondown (HTTP mocked)."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from maritime_monitor.v2 import alerts

SITE = "https://example.test/maritime-monitor/"
CFG = {
    "enabled": True, "min_candidates": 1, "min_candidates_preliminary": 1, "max_age_hours": 72,
    "ntfy": {"enabled": True, "server": "https://ntfy.sh", "priority": 3, "tags": ["satellite"], "max_per_run": 5},
    "email": {"enabled": True, "provider": "buttondown", "max_per_run": 1, "min_hours_between": 20, "status": "about_to_send"},
}
ENV = {"NTFY_TOPIC": "topic-x", "BUTTONDOWN_API_KEY": "key-x"}
NOW = datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)


def entry(pid, t, n=3, model="ERA5", orbit=166, direction="DESCENDING", plat="S1C"):
    return {"pass_id": pid, "date_utc": t, "platform": plat, "relative_orbit": orbit, "orbit_direction": direction,
            "counts": {"slicks": n, "slicks_with_source": 1, "ships": 10}, "model_src": model}


def index(*entries):
    return {"passes": list(entries)}


class Resp:
    def __init__(self, code=200, body=None):
        self.status_code, self._b = code, body or {}
        self.text = json.dumps(self._b)

    def json(self):
        return self._b

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FakeHttp:
    def __init__(self, code=200, body=None):
        self.calls, self.code, self.body = [], code, body

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append((url, json, headers))
        return Resp(self.code, self.body)

    def get(self, url, **kw):
        self.calls.append((url, kw))
        return Resp(200, index())


OLD = entry("20261202_S1C_R166_DES", "2026-12-02T02:14:43Z")
NEW = entry("20261205_S1C_R166_DES", "2026-12-05T02:14:40Z", n=3)


def run(before, after, log=None, cfg=CFG, env=ENV, http=None, dry=False, now=NOW):
    log = log if log is not None else alerts.load_log(path=__import__("pathlib").Path("/nonexistent"))
    rep = alerts.run_alerts(before, after, cfg, log, dry_run=dry, env=env, http=http or FakeHttp(), now=now, site_url=SITE)
    return rep, log


def test_new_passes_is_set_difference_and_reprocess_is_not_new():
    before = index(OLD)
    after = index(OLD, NEW)
    assert [p["pass_id"] for p in alerts.new_passes(before, after)] == [NEW["pass_id"]]
    # ERA5 re-run: same pass_id, changed content -> not new
    assert alerts.new_passes(index(OLD), index(dict(OLD, model_src="ERA5"))) == []


def test_message_wording_dates_track_and_link():
    a = alerts.to_alert(NEW)
    m = alerts.ntfy_message(a, SITE)
    assert m["title"] == "New Sentinel-1 pass 5 Dec 2026: 3 oil-slick candidates"
    assert "02:14 UTC" in m["message"] and "03:14 Rome time" in m["message"]
    assert "Sentinel-1C track R166 descending" in m["message"]
    assert "observations, not confirmed" in m["message"]
    assert m["click"] == SITE + "#20261205_S1C_R166_DES"
    one = alerts.ntfy_message(alerts.to_alert(entry("p", "2026-12-05T02:14:40Z", n=1)), SITE)
    assert "1 oil-slick candidate " in one["message"] or "1 oil-slick candidate (" in one["message"]


def test_summer_time_rome_offset():
    _, _, rome = alerts._fmt_dt("2026-07-05T14:15:00Z")
    assert rome == "16:15 Rome time"


def test_wording_is_neutral():
    a = alerts.to_alert(dict(NEW, model_src="radar_only_ERA5_pending"))
    text = json.dumps([alerts.ntfy_message(a, SITE), alerts.email_message([a], SITE)]).lower()
    for bad in ("dark", "military", "war", "attack", "spill confirmed"):
        assert bad not in text


def test_zero_candidates_skipped_and_never_alerted_later():
    zero = entry("20261205_S1C_R166_DES", "2026-12-05T02:14:40Z", n=0)
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, zero), http=http)
    assert rep["skipped"] == [zero["pass_id"]] and http.calls == []
    # later run with candidates (e.g. ERA5 reprocess): pass is in `before` now -> not new, not alerted
    rep2, log = run(index(OLD, zero), index(OLD, dict(zero, counts={"slicks": 9})), log=log, http=http)
    assert rep2["new"] == [] and http.calls == []


def test_sends_ntfy_and_one_email_digest_and_marks_log():
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW), http=http)
    urls = [c[0] for c in http.calls]
    assert urls == ["https://ntfy.sh", alerts.Buttondown.url]
    ntfy_body = http.calls[0][1]
    assert ntfy_body["topic"] == "topic-x" and ntfy_body["click"].endswith("#" + NEW["pass_id"])
    bd_headers, bd_body = http.calls[1][2], http.calls[1][1]
    assert bd_headers["Authorization"] == "Token key-x" and bd_body["status"] == "about_to_send"
    assert bd_body["body"].startswith("<!-- buttondown-editor-mode: plaintext -->")
    rec = log["passes"][NEW["pass_id"]]
    assert rec["ntfy"] and rec["email"] and log["email_last_sent_utc"]
    # same index again (re-run of the job): nothing more is sent
    http2 = FakeHttp()
    run(index(OLD), index(OLD, NEW), log=log, http=http2)
    assert http2.calls == []


def test_two_new_passes_one_email_two_pushes():
    p2 = entry("20261205_S1C_R057_ASC", "2026-12-05T14:15:00Z", n=2, orbit=57, direction="ASCENDING")
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW, p2), http=http)
    assert sum(1 for c in http.calls if c[0] == "https://ntfy.sh") == 2
    assert sum(1 for c in http.calls if c[0] == alerts.Buttondown.url) == 1
    assert "2 new Sentinel-1 passes" in rep["email"]["subject"]


def test_preliminary_labelled_and_not_realerted_on_era5_rerun():
    prelim = dict(NEW, model_src="radar_only_ERA5_pending")
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, prelim), http=http)
    assert http.calls[0][1]["title"].startswith("Preliminary: ")
    assert "ERA5" in http.calls[0][1]["message"]
    assert "(preliminary)" in rep["email"]["body"]
    # days later ERA5 re-run replaces the entry: same id -> nothing
    http2 = FakeHttp()
    rep2, _ = run(index(OLD, prelim), index(OLD, dict(prelim, model_src="ERA5", counts={"slicks": 5})), log=log, http=http2,
                  now=NOW + timedelta(days=4))
    assert rep2["new"] == [] and http2.calls == []


def test_disabled_registers_and_sends_nothing(monkeypatch):
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW), cfg=dict(CFG, enabled=False), http=http)
    assert http.calls == [] and log["passes"] == {}
    # repo variable override
    rep, log = run(index(OLD), index(OLD, NEW), cfg=dict(CFG, enabled=False), env=dict(ENV, MM_ALERTS="1"), http=http)
    assert http.calls
    http3 = FakeHttp()
    run(index(OLD), index(OLD, NEW), env=dict(ENV, MM_ALERTS="0"), http=http3)
    assert http3.calls == []


def test_channels_gated_by_secrets():
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW), env={"NTFY_TOPIC": "t"}, http=http)  # no Buttondown key
    assert [c[0] for c in http.calls] == ["https://ntfy.sh"] and log["passes"][NEW["pass_id"]]["email"] is None
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW), env={"BUTTONDOWN_API_KEY": "k"}, http=http)  # no topic
    assert [c[0] for c in http.calls] == [alerts.Buttondown.url]


def test_failed_send_is_retried_next_run():
    http = FakeHttp(code=500)
    rep, log = run(index(OLD), index(OLD, NEW), http=http)
    rec = log["passes"][NEW["pass_id"]]
    assert rec["ntfy"] is None and rec["email"] is None
    http2 = FakeHttp()
    run(index(OLD, NEW), index(OLD, NEW), log=log, http=http2, now=NOW + timedelta(hours=6))
    assert len(http2.calls) == 2 and log["passes"][NEW["pass_id"]]["ntfy"]


def test_pending_expires_after_max_age():
    http = FakeHttp(code=500)
    rep, log = run(index(OLD), index(OLD, NEW), http=http)
    http2 = FakeHttp()
    run(index(OLD, NEW), index(OLD, NEW), log=log, http=http2, now=NOW + timedelta(hours=100))
    assert http2.calls == [] and log["passes"][NEW["pass_id"]]["ntfy"] == "expired"


def test_email_rate_limit_defers_into_next_digest():
    log = alerts.load_log(path=__import__("pathlib").Path("/nonexistent"))
    log["email_last_sent_utc"] = (NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW), log=log, http=http)
    assert [c[0] for c in http.calls] == ["https://ntfy.sh"]
    assert log["passes"][NEW["pass_id"]]["email"] is None
    http2 = FakeHttp()
    run(index(OLD, NEW), index(OLD, NEW), log=log, http=http2, now=NOW + timedelta(hours=21))
    assert [c[0] for c in http2.calls] == [alerts.Buttondown.url]


def test_ntfy_overflow_summarised():
    many = [entry(f"2026120{i}_S1C_R166_DES", f"2026-12-0{i}T02:00:00Z") for i in range(3, 10)]
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, *many), http=http, env={"NTFY_TOPIC": "t"})
    assert len(http.calls) == 6 and "2 more" in http.calls[-1][1]["title"]
    assert all(r["ntfy"] for r in log["passes"].values())


def test_dry_run_sends_nothing():
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW), http=http, dry=True)
    assert http.calls == [] and rep["ntfy"] and rep["email"]
    assert log["passes"][NEW["pass_id"]]["ntfy"] is None


def test_buttondown_draft_mode_has_no_send_confirmation_header():
    http = FakeHttp()
    alerts.Buttondown().send_digest("s", "b", status="draft", http=http, env=ENV)
    assert "X-Buttondown-Live-Dangerously" not in http.calls[0][2]


def test_buttondown_error_prints_code_only_no_key(capsys):
    http = FakeHttp(code=400, body={"code": "email_not_confirmed", "detail": "x"})
    assert alerts.Buttondown().send_digest("s", "b", http=http, env=ENV) is False
    out = capsys.readouterr().out
    assert "email_not_confirmed" in out and "key-x" not in out


def test_brevo_is_unavailable_stub():
    assert alerts.Brevo().available(ENV) is False


def test_fetch_index_retries_then_fails(monkeypatch):
    class H:
        n = 0

        def get(self, url, **kw):
            H.n += 1
            return Resp(200, {"passes": [OLD]}) if H.n == 3 else Resp(503)

    assert alerts.fetch_index(SITE, retries=3, wait_s=0, http=H())["passes"][0]["pass_id"] == OLD["pass_id"]
    H.n = -10
    with pytest.raises(RuntimeError):
        alerts.fetch_index(SITE, retries=2, wait_s=0, http=H())


def test_config_alerts_block_is_valid_and_off_by_default():
    from maritime_monitor.v2.settings import pipeline_cfg
    c = pipeline_cfg()["alerts"]
    assert c["enabled"] is False and c["email"]["max_per_run"] == 1
