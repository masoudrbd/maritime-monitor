"""Alerts: area tiers, new-pass detection, messages, dedupe, ntfy and Buttondown (HTTP mocked)."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from maritime_monitor.v2 import alerts
from maritime_monitor.v2.settings import pipeline_cfg

SITE = "https://example.test/maritime-monitor/"
CFG = {
    "enabled": True,
    "tiers": [
        {"id": "all", "label": "All substantial", "min_area_km2": 20, "tag": "mem-all"},
        {"id": "medium", "label": "Medium and large", "min_area_km2": 50, "tag": "mem-medium"},
        {"id": "large", "label": "Large", "min_area_km2": 100, "tag": "mem-large"},
    ],
    "min_total_area_km2": 0,
    "preliminary_area_factor": 1.0,
    "max_age_hours": 72,
    "ntfy": {"enabled": True, "server": "https://ntfy.sh", "priority": 3, "tags": ["satellite"], "max_per_run": 5},
    "email": {"enabled": True, "provider": "buttondown", "default_tier": "medium",
              "max_per_run": 3, "min_hours_between": 20, "status": "about_to_send"},
}
ENV = {"NTFY_TOPIC": "topic-x", "BUTTONDOWN_API_KEY": "key-x", "BUTTONDOWN_TAGS": "0"}
NOW = datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)

# A 60 km² candidate qualifies for All and Medium, not Large.
MED_AREAS = [2.0, 8.0, 60.0]
# 120 km² qualifies for all three tiers.
LARGE_AREAS = [3.0, 55.0, 120.0]


def entry(pid, t, n=3, model="ERA5", orbit=166, direction="DESCENDING", plat="S1C", areas=None):
    areas = list(areas if areas is not None else MED_AREAS)
    return {"pass_id": pid, "date_utc": t, "platform": plat, "relative_orbit": orbit, "orbit_direction": direction,
            "counts": {"slicks": n if n is not None else len(areas), "slicks_with_source": 1, "ships": 10},
            "model_src": model, "areas_km2": areas,
            "files": {"slicks": f"{pid}/slicks_attributed.geojson"}}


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
    def __init__(self, code=200, body=None, by_url=None):
        self.calls, self.code, self.body, self.by_url = [], code, body, by_url or {}

    def _resp(self, url):
        if url in self.by_url:
            c, b = self.by_url[url]
            return Resp(c, b)
        return Resp(self.code, self.body)

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(("POST", url, json, headers))
        return self._resp(url)

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw, None))
        return self._resp(url)


OLD = entry("20261202_S1C_R166_DES", "2026-12-02T02:14:43Z", areas=[5.0, 13.0])
NEW = entry("20261205_S1C_R166_DES", "2026-12-05T02:14:40Z", areas=MED_AREAS)


def run(before, after, log=None, cfg=CFG, env=ENV, http=None, dry=False, now=NOW):
    log = log if log is not None else alerts.load_log(path=Path("/nonexistent"))
    rep = alerts.run_alerts(before, after, cfg, log, dry_run=dry, env=env, http=http or FakeHttp(), now=now, site_url=SITE)
    return rep, log


def ntfy_posts(http):
    return [c for c in http.calls if c[0] == "POST" and c[1] == "https://ntfy.sh"]


def email_posts(http):
    return [c for c in http.calls if c[0] == "POST" and c[1] == alerts.Buttondown.url]


def test_new_passes_is_set_difference_and_reprocess_is_not_new():
    before = index(OLD)
    after = index(OLD, NEW)
    assert [p["pass_id"] for p in alerts.new_passes(before, after)] == [NEW["pass_id"]]
    assert alerts.new_passes(index(OLD), index(dict(OLD, model_src="ERA5"))) == []


def test_qualifying_tiers_from_largest():
    cfg = CFG
    assert alerts.qualifying_tiers(19, 40, False, cfg) == []
    assert alerts.qualifying_tiers(20, 40, False, cfg) == ["all"]
    assert alerts.qualifying_tiers(50, 80, False, cfg) == ["all", "medium"]
    assert alerts.qualifying_tiers(100, 150, False, cfg) == ["all", "medium", "large"]
    # same bar for preliminary (factor 1.0)
    assert alerts.qualifying_tiers(60, 80, True, cfg) == ["all", "medium"]


def test_message_lists_only_big_candidates_and_largest():
    a = alerts.to_alert(NEW, MED_AREAS, CFG)
    med = alerts.tier_by_id(CFG, "medium")
    m = alerts.ntfy_message(a, SITE, med)
    assert m["title"] == "New Sentinel-1 pass 5 Dec 2026: 1 oil-slick candidate ≥ 50 km²"
    assert "02:14 UTC" in m["message"] and "03:14 Rome time" in m["message"]
    assert "Sentinel-1C track R166 descending" in m["message"]
    assert "1 oil-slick candidate of at least 50 km² (largest 60 km²" in m["message"]
    assert "observations, not confirmed" in m["message"]
    assert m["click"] == SITE + "#20261205_S1C_R166_DES"
    # the two smaller slicks are not counted
    assert a["n_by_tier"] == {"all": 1, "medium": 1, "large": 0}


def test_summer_time_rome_offset():
    _, _, rome = alerts._fmt_dt("2026-07-05T14:15:00Z")
    assert rome == "16:15 Rome time"


def test_wording_is_neutral():
    a = alerts.to_alert(dict(NEW, model_src="radar_only_ERA5_pending"), MED_AREAS, CFG)
    t = alerts.tier_by_id(CFG, "medium")
    text = json.dumps([alerts.ntfy_message(a, SITE, t), alerts.email_message([a], SITE, t)]).lower()
    for bad in ("dark", "military", "war", "attack", "spill confirmed"):
        assert bad not in text


def test_below_all_tiers_skipped_and_never_alerted_later():
    small = entry("20261205_S1C_R166_DES", "2026-12-05T02:14:40Z", areas=[1.2, 8.0])  # max 8 < 20
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, small), http=http)
    assert rep["skipped"] == [small["pass_id"]] and ntfy_posts(http) == [] and email_posts(http) == []
    # later ERA5 reprocess with a large slick: same id, already in `before` → not new
    bigger = dict(small, model_src="ERA5", areas_km2=[80.0])
    http2 = FakeHttp()
    rep2, _ = run(index(OLD, small), index(OLD, bigger), log=log, http=http2)
    assert rep2["new"] == [] and [c for c in http2.calls if c[0]=="POST"] == []


def test_medium_event_posts_all_and_medium_topics_and_fallback_email():
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW), http=http)
    topics = [c[2]["topic"] for c in ntfy_posts(http)]
    assert topics == ["topic-x-all", "topic-x-medium"]
    # free-plan fallback: one digest at the medium tier, no tag filter
    assert len(email_posts(http)) == 1
    body = email_posts(http)[0][2]
    assert body["status"] == "about_to_send" and "filters" not in body
    assert "≥ 50 km²" in body["subject"] or "≥ 50 km" in body["subject"]
    rec = log["passes"][NEW["pass_id"]]
    assert rec["ntfy"]["all"] and rec["ntfy"]["medium"] and "large" not in rec["ntfy"]
    assert rec["email"]["medium"] and log["email_last_sent_utc"]
    # rerun: nothing more
    http2 = FakeHttp()
    run(index(OLD), index(OLD, NEW), log=log, http=http2)
    assert [c for c in http2.calls if c[0]=="POST"] == []


def test_large_event_posts_three_topics():
    big = entry("20261205_S1C_R057_ASC", "2026-12-05T14:15:00Z", orbit=57, direction="ASCENDING", areas=LARGE_AREAS)
    http = FakeHttp()
    run(index(OLD), index(OLD, big), http=http)
    topics = [c[2]["topic"] for c in ntfy_posts(http)]
    assert topics == ["topic-x-all", "topic-x-medium", "topic-x-large"]
    # fallback email is medium-tier, includes this pass (120 >= 50)
    assert len(email_posts(http)) == 1
    assert "120 km²" in email_posts(http)[0][2]["body"]


def test_tag_filtered_sends_one_email_per_qualifying_tier():
    env = dict(ENV, BUTTONDOWN_TAGS="1",
               BUTTONDOWN_TAG_MAP=json.dumps({"mem-all": "id-all", "mem-medium": "id-medium", "mem-large": "id-large"}))
    http = FakeHttp()
    # dry_run False, tag_map short-circuited by BUTTONDOWN_TAGS=1 only in dry_run; for live we stub GET /v1/tags
    http.by_url[alerts.Buttondown.tags_url] = (200, {"results": [
        {"id": "id-all", "name": "mem-all"},
        {"id": "id-medium", "name": "mem-medium"},
        {"id": "id-large", "name": "mem-large"},
    ]})
    rep, log = run(index(OLD), index(OLD, NEW), env=env, http=http)  # 60 km² → all+medium
    posts = email_posts(http)
    assert len(posts) == 2
    filters = [p[2]["filters"]["filters"][0]["value"] for p in posts]
    # large first, then medium, then all — large has no pending, so medium then all
    assert filters == ["id-medium", "id-all"]
    rec = log["passes"][NEW["pass_id"]]
    assert rec["email"]["medium"] and rec["email"]["all"] and "large" not in rec["email"]
    assert rep["tag_filter"] is True


def test_preliminary_labelled_same_bar_not_realerted_on_era5_rerun():
    prelim = dict(NEW, model_src="radar_only_ERA5_pending")
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, prelim), http=http)
    titles = [c[2]["title"] for c in ntfy_posts(http)]
    assert all(t.startswith("Preliminary: ") for t in titles)
    assert any("ERA5" in c[2]["message"] for c in ntfy_posts(http))
    assert "(preliminary)" in rep["email"][0]["body"]
    http2 = FakeHttp()
    # ERA5 re-run can change the area; same pass_id → still no second alert
    rerun = dict(prelim, model_src="ERA5", areas_km2=[200.0])
    rep2, _ = run(index(OLD, prelim), index(OLD, rerun), log=log, http=http2, now=NOW + timedelta(days=4))
    assert rep2["new"] == [] and [c for c in http2.calls if c[0]=="POST"] == []


def test_disabled_registers_and_sends_nothing():
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW), cfg=dict(CFG, enabled=False), http=http)
    assert http.calls == [] and log["passes"] == {}
    rep, log = run(index(OLD), index(OLD, NEW), cfg=dict(CFG, enabled=False), env=dict(ENV, MM_ALERTS="1"), http=http)
    assert ntfy_posts(http)
    http3 = FakeHttp()
    run(index(OLD), index(OLD, NEW), env=dict(ENV, MM_ALERTS="0"), http=http3)
    assert http3.calls == []


def test_channels_gated_by_secrets():
    http = FakeHttp()
    run(index(OLD), index(OLD, NEW), env={"NTFY_TOPIC": "t", "BUTTONDOWN_TAGS": "0"}, http=http)
    assert [c[1] for c in http.calls if c[0] == "POST"] == ["https://ntfy.sh", "https://ntfy.sh"]
    http = FakeHttp()
    run(index(OLD), index(OLD, NEW), env={"BUTTONDOWN_API_KEY": "k", "BUTTONDOWN_TAGS": "0"}, http=http)
    assert [c[1] for c in http.calls if c[0] == "POST"] == [alerts.Buttondown.url]


def test_failed_send_is_retried_next_run():
    http = FakeHttp(code=500)
    rep, log = run(index(OLD), index(OLD, NEW), http=http)
    rec = log["passes"][NEW["pass_id"]]
    assert rec["ntfy"] == {} and rec["email"] == {}
    http2 = FakeHttp()
    run(index(OLD, NEW), index(OLD, NEW), log=log, http=http2, now=NOW + timedelta(hours=6))
    assert ntfy_posts(http2) and email_posts(http2)
    assert log["passes"][NEW["pass_id"]]["ntfy"]["all"]


def test_pending_expires_after_max_age():
    log = run(index(OLD), index(OLD, NEW), http=FakeHttp(code=500))[1]
    http2 = FakeHttp()
    run(index(OLD, NEW), index(OLD, NEW), log=log, http=http2, now=NOW + timedelta(hours=100))
    assert [c for c in http2.calls if c[0]=="POST"] == []
    rec = log["passes"][NEW["pass_id"]]
    assert rec["ntfy"]["all"] == "expired"


def test_email_rate_limit_defers_into_next_digest():
    log = alerts.load_log(path=Path("/nonexistent"))
    log["email_last_sent_utc"] = (NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW), log=log, http=http)
    assert email_posts(http) == [] and ntfy_posts(http)
    assert log["passes"][NEW["pass_id"]]["email"] == {}
    http2 = FakeHttp()
    run(index(OLD, NEW), index(OLD, NEW), log=log, http=http2, now=NOW + timedelta(hours=21))
    assert [c[1] for c in http2.calls if c[0] == "POST"] == [alerts.Buttondown.url]


def test_ntfy_overflow_summarised_per_tier():
    many = [entry(f"2026120{i}_S1C_R166_DES", f"2026-12-0{i}T02:00:00Z", areas=[25.0]) for i in range(3, 10)]
    # 7 passes, all qualify only for "all" (25 km²); cap 5 + 1 summary
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, *many), http=http, env={"NTFY_TOPIC": "t", "BUTTONDOWN_TAGS": "0"})
    posts = ntfy_posts(http)
    assert len(posts) == 6 and "2 more" in posts[-1][2]["title"]
    assert all(r["ntfy"].get("all") for r in log["passes"].values() if not r.get("skipped"))


def test_dry_run_sends_nothing():
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, NEW), http=http, dry=True)
    assert http.calls == [] and rep["ntfy"] and rep["email"]
    assert log["passes"][NEW["pass_id"]]["ntfy"] == {}


def test_buttondown_draft_mode_has_no_send_confirmation_header():
    http = FakeHttp()
    alerts.Buttondown().send_digest("s", "b", status="draft", http=http, env=ENV)
    assert "X-Buttondown-Live-Dangerously" not in http.calls[0][3]


def test_buttondown_error_prints_code_only_no_key(capsys):
    http = FakeHttp(code=400, body={"code": "email_not_confirmed", "detail": "x"})
    assert alerts.Buttondown().send_digest("s", "b", http=http, env=ENV) is False
    out = capsys.readouterr().out
    assert "email_not_confirmed" in out and "key-x" not in out


def test_brevo_is_unavailable_stub():
    assert alerts.Brevo().available(ENV) is False


def test_tag_map_none_on_payment_required():
    http = FakeHttp(code=402, body={"code": "feature_unavailable"})
    http.by_url[alerts.Buttondown.tags_url] = (402, {"code": "feature_unavailable"})
    # default FakeHttp.post/get use code 402 for all URLs
    assert alerts.Buttondown().tag_map(http=http, env=ENV) is None


def test_fetch_index_retries_then_fails():
    class H:
        n = 0

        def get(self, url, **kw):
            H.n += 1
            return Resp(200, {"passes": [OLD]}) if H.n == 3 else Resp(503)

    assert alerts.fetch_index(SITE, retries=3, wait_s=0, http=H())["passes"][0]["pass_id"] == OLD["pass_id"]
    H.n = -10
    with pytest.raises(RuntimeError):
        alerts.fetch_index(SITE, retries=2, wait_s=0, http=H())


def test_load_areas_from_geojson(tmp_path):
    pid = "20261205_S1C_R166_DES"
    d = tmp_path / pid
    d.mkdir()
    gj = {"features": [{"properties": {"area_km2": 21.5}}, {"properties": {"area_km2": 8}}]}
    (d / "slicks_attributed.geojson").write_text(json.dumps(gj))
    e = {"pass_id": pid, "files": {"slicks": f"{pid}/slicks_attributed.geojson"}}
    assert alerts.load_areas(e, data_dir=tmp_path) == [21.5, 8.0]


def test_config_tiers_default_and_off():
    c = pipeline_cfg()["alerts"]
    assert c["enabled"] is False
    assert [t["min_area_km2"] for t in c["tiers"]] == [20, 50, 100]
    assert c["email"]["default_tier"] == "medium"
    assert c["preliminary_area_factor"] == 1.0
