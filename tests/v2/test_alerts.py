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
        {"id": "all", "label": "All", "min_area_km2": 25, "tag": "mem-all", "brevo_list": "MEM all"},
        {"id": "medium", "label": "Medium and large", "min_area_km2": 50, "tag": "mem-medium", "brevo_list": "MEM medium"},
        {"id": "large", "label": "Large", "min_area_km2": 75, "tag": "mem-large", "brevo_list": "MEM large"},
    ],
    "min_total_area_km2": 0,
    "preliminary_area_factor": 1.0,
    "max_age_hours": 72,
    "ntfy": {"enabled": True, "server": "https://ntfy.sh", "priority": 3, "tags": ["satellite"], "max_per_run": 5},
    "email": {"enabled": True, "provider": "buttondown", "default_tier": "medium",
              "max_per_run": 3, "min_hours_between": 20, "status": "about_to_send"},
}
ENV = {"NTFY_TOPIC": "topic-x", "BUTTONDOWN_API_KEY": "key-x"}
CFG_BREVO = dict(CFG, email={"enabled": True, "provider": "brevo", "default_tier": "medium", "min_hours_between": 20,
                             "status": "about_to_send",
                             "brevo": {"folder_name": "MEM folder", "list_ids": {}, "sender_name": "MEM", "sender_email": ""}})
ENV_BREVO = {"NTFY_TOPIC": "topic-x", "BREVO_API_KEY": "brevo-key-x", "BREVO_SENDER_EMAIL": "sender@example.test"}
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

    def delete(self, url, **kw):
        self.calls.append(("DELETE", url, kw, None))
        return Resp(204)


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
    assert alerts.qualifying_tiers(24.9, 40, False, cfg) == []
    assert alerts.qualifying_tiers(25, 40, False, cfg) == ["all"]
    assert alerts.qualifying_tiers(50, 80, False, cfg) == ["all", "medium"]
    assert alerts.qualifying_tiers(75, 150, False, cfg) == ["all", "medium", "large"]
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
    small = entry("20261205_S1C_R166_DES", "2026-12-05T02:14:40Z", areas=[1.2, 8.0])  # max 8 < 25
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
    env = dict(ENV)
    http = FakeHttp()
    http.by_url[alerts.Buttondown.tags_url] = (200, {"results": [
        {"id": "id-all", "name": "mem-all"},
        {"id": "id-medium", "name": "mem-medium"},
        {"id": "id-large", "name": "mem-large"},
    ]})
    rep, log = run(index(OLD), index(OLD, NEW), env=env, http=http)  # 60 km² → all+medium
    posts = email_posts(http)
    assert len(posts) == 2
    filters = [p[2]["filters"]["filters"][0]["value"] for p in posts]
    # lowest bar first; medium excludes subscribers who also hold the all tag (they get the all digest)
    assert filters == ["id-all", "id-medium"]
    med = posts[1][2]["filters"]["filters"]
    assert {"operator": "not_contains", "field": "subscriber.tags", "value": "id-all"} in med
    rec = log["passes"][NEW["pass_id"]]
    assert rec["email"]["medium"] and rec["email"]["all"] and "large" not in rec["email"]
    assert rep["per_tier_audience"] is True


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
    run(index(OLD), index(OLD, NEW), env={"NTFY_TOPIC": "t"}, http=http)
    assert [c[1] for c in http.calls if c[0] == "POST"] == ["https://ntfy.sh", "https://ntfy.sh"]
    http = FakeHttp()
    run(index(OLD), index(OLD, NEW), env={"BUTTONDOWN_API_KEY": "k"}, http=http)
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
    many = [entry(f"2026120{i}_S1C_R166_DES", f"2026-12-0{i}T02:00:00Z", areas=[30.0]) for i in range(3, 10)]
    # 7 passes, all qualify only for "all" (30 km²); cap 5 + 1 summary
    http = FakeHttp()
    rep, log = run(index(OLD), index(OLD, *many), http=http, env={"NTFY_TOPIC": "t"})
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


def test_config_tiers_ntfy_and_email_on():
    c = pipeline_cfg()["alerts"]
    assert c["enabled"] is True
    assert c["ntfy"]["enabled"] is True
    assert c["email"]["enabled"] is True
    assert [t["min_area_km2"] for t in c["tiers"]] == [25, 50, 75]
    assert [t["min_area_km2"] for t in alerts.DEFAULT_TIERS] == [25, 50, 75]
    assert [t["id"] for t in alerts.tiers_cfg({})] == ["all", "medium", "large"]
    assert c["email"]["provider"] == "brevo" and c["email"]["default_tier"] == "medium"
    assert c["preliminary_area_factor"] == 1.0
    assert c["email"]["brevo"]["list_ids"] == {"all": 4, "medium": 5, "large": 6}
    assert c["email"]["brevo"]["sender_email"] == "alerts@masoudbanafsheh.com"


def test_email_disabled_in_config_skips_brevo():
    c = json.loads(json.dumps(pipeline_cfg()["alerts"]))
    c["email"]["enabled"] = False
    http = BrevoFake()
    rep, log = run(index(OLD), index(OLD, NEW), cfg=c, env=ENV_BREVO, http=http)
    assert ntfy_posts(http)
    assert http.posts("/emailCampaigns") == []
    assert any("disabled" in n for n in rep["notes"])
    assert log["passes"][NEW["pass_id"]]["ntfy"]["all"]
    assert log["passes"][NEW["pass_id"]]["email"] == {}


def test_mm_email_alerts_repo_variable_overrides_config():
    c = json.loads(json.dumps(pipeline_cfg()["alerts"]))
    assert c["email"]["enabled"] is True
    http = BrevoFake()
    rep, log = run(index(OLD), index(OLD, NEW), cfg=c, env={**ENV_BREVO, "MM_EMAIL_ALERTS": "0"}, http=http)
    assert ntfy_posts(http)
    assert http.posts("/emailCampaigns") == []
    assert any("disabled" in n for n in rep["notes"])
    assert log["passes"][NEW["pass_id"]]["email"] == {}

    c["email"]["enabled"] = False
    http = BrevoFake(lists=[{"id": 4, "name": "MEM all"}, {"id": 5, "name": "MEM medium"}, {"id": 6, "name": "MEM large"}])
    rep, log = run(index(OLD), index(OLD, NEW), cfg=c, env={**ENV_BREVO, "MM_EMAIL_ALERTS": "1"}, http=http)
    assert http.posts("/emailCampaigns")
    assert log["passes"][NEW["pass_id"]]["email"]


# ----------------------------------------------------------------------------- Brevo adapter

class BrevoFake:
    """Records calls; answers the few Brevo endpoints the adapter uses."""

    def __init__(self, lists=None, folders=None, send_code=204):
        self.calls = []
        self.lists = list(lists or [])
        self.folders = list(folders or [])
        self.send_code = send_code
        self.next_id = 100

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        if url.endswith("/contacts/lists"):
            return Resp(200, {"count": len(self.lists), "lists": self.lists})
        if url.endswith("/contacts/folders"):
            return Resp(200, {"count": len(self.folders), "folders": self.folders})
        return Resp(404)

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(("POST", url, json, headers))
        if url.endswith("/sendNow"):
            return Resp(self.send_code)
        self.next_id += 1
        if url.endswith("/contacts/folders"):
            self.folders.append({"id": self.next_id, "name": json["name"]})
        if url.endswith("/contacts/lists"):
            self.lists.append({"id": self.next_id, "name": json["name"], "folderId": json["folderId"]})
        return Resp(201, {"id": self.next_id})

    def delete(self, url, **kw):
        self.calls.append(("DELETE", url, kw))
        return Resp(204)

    def posts(self, suffix):
        return [c for c in self.calls if c[0] == "POST" and c[1].endswith(suffix)]


def run_brevo(before, after, http, env=ENV_BREVO, log=None, now=NOW):
    log = log if log is not None else alerts.load_log(path=Path("/nonexistent"))
    rep = alerts.run_alerts(before, after, CFG_BREVO, log, env=env, http=http, now=now, site_url=SITE)
    return rep, log


def test_brevo_creates_lists_by_name_then_one_campaign_per_tier_with_exclusions():
    http = BrevoFake()
    big = entry("20261205_S1C_R057_ASC", "2026-12-05T14:15:00Z", orbit=57, direction="ASCENDING", areas=LARGE_AREAS)
    rep, log = run_brevo(index(OLD), index(OLD, big), http)
    # folder + three lists created by name
    assert [c[2]["name"] for c in http.posts("/contacts/lists")] == ["MEM all", "MEM medium", "MEM large"]
    assert http.posts("/contacts/folders")[0][2]["name"] == "MEM folder"
    camps = http.posts("/emailCampaigns")
    assert len(camps) == 3 and len(http.posts("/sendNow")) == 3
    ids = {c["name"]: c["id"] for c in http.lists}
    bodies = [c[2] for c in camps]
    # lowest bar first; higher tiers exclude the lower tiers' lists
    assert bodies[0]["recipients"] == {"listIds": [ids["MEM all"]]}
    assert bodies[1]["recipients"] == {"listIds": [ids["MEM medium"]], "exclusionListIds": [ids["MEM all"]]}
    assert set(bodies[2]["recipients"]["exclusionListIds"]) == {ids["MEM all"], ids["MEM medium"]}
    assert bodies[0]["sender"] == {"name": "MEM", "email": "sender@example.test"}
    assert "{{ unsubscribe }}" in bodies[0]["htmlContent"] and "<ul>" in bodies[0]["htmlContent"]
    assert camps[0][3]["api-key"] == "brevo-key-x"
    rec = log["passes"][big["pass_id"]]
    assert set(rec["email"]) == {"all", "medium", "large"} and log["email_last_sent_utc"]


def test_brevo_reuses_existing_lists_and_config_ids():
    http = BrevoFake(lists=[{"id": 7, "name": "mem ALL"}, {"id": 8, "name": "MEM medium"}, {"id": 9, "name": "MEM large"}])
    rep, log = run_brevo(index(OLD), index(OLD, NEW), http)  # 60 km² → all + medium
    assert http.posts("/contacts/lists") == [] and http.posts("/contacts/folders") == []
    camps = http.posts("/emailCampaigns")
    assert [c[2]["recipients"]["listIds"] for c in camps] == [[7], [8]]
    assert camps[1][2]["recipients"]["exclusionListIds"] == [7]
    cfg = json.loads(json.dumps(CFG_BREVO))
    cfg["email"]["brevo"]["list_ids"] = {"all": 1, "medium": 2, "large": 3}
    http2 = BrevoFake()
    alerts.run_alerts(index(OLD), index(OLD, NEW), cfg, alerts.load_log(path=Path("/nonexistent")), env=ENV_BREVO,
                      http=http2, now=NOW, site_url=SITE)
    assert [c for c in http2.calls if c[0] == "GET"] == []
    assert [c[2]["recipients"]["listIds"] for c in http2.posts("/emailCampaigns")] == [[1], [2]]


def test_brevo_off_without_key_and_without_sender():
    http = BrevoFake()
    rep, _ = run_brevo(index(OLD), index(OLD, NEW), http, env={"NTFY_TOPIC": "t"})
    assert http.posts("/emailCampaigns") == [] and any("brevo key not set" in n for n in rep["notes"])
    http = BrevoFake()
    rep, log = run_brevo(index(OLD), index(OLD, NEW), http, env={"BREVO_API_KEY": "k"})
    assert http.posts("/emailCampaigns") == [] and log["passes"][NEW["pass_id"]]["email"] == {}


def test_brevo_send_failure_deletes_draft_and_retries_next_run():
    http = BrevoFake(lists=[{"id": 7, "name": "MEM all"}, {"id": 8, "name": "MEM medium"}, {"id": 9, "name": "MEM large"}],
                     send_code=402)
    rep, log = run_brevo(index(OLD), index(OLD, NEW), http)
    assert any(c[0] == "DELETE" for c in http.calls)
    assert log["passes"][NEW["pass_id"]]["email"] == {} and not log.get("email_last_sent_utc")
    http2 = BrevoFake(lists=http.lists)
    run_brevo(index(OLD, NEW), index(OLD, NEW), http2, log=log, now=NOW + timedelta(hours=2))
    assert len(http2.posts("/sendNow")) == 2


def _brevo_cfg_with_lists():
    cfg = json.loads(json.dumps(CFG_BREVO))
    cfg["email"]["enabled"] = True
    cfg["email"]["brevo"]["list_ids"] = {"all": 4, "medium": 5, "large": 6}
    return cfg


class _NtfyOkBrevo403(BrevoFake):
    """ntfy accepts the push; every Brevo call is the account-under-review 403."""

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        return Resp(403, {"code": "permission_denied", "message": "account under review"})

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(("POST", url, json, headers))
        if "ntfy.sh" in url:
            return Resp(200, {})
        return Resp(403, {"code": "permission_denied", "message": "account under review"})


def test_brevo_403_is_logged_and_ntfy_still_sends(capsys):
    http = _NtfyOkBrevo403()
    log = alerts.load_log(path=Path("/nonexistent"))
    rep = alerts.run_alerts(index(OLD), index(OLD, NEW), _brevo_cfg_with_lists(), log,
                            env=ENV_BREVO, http=http, now=NOW, site_url=SITE)
    assert ntfy_posts(http)
    rec = log["passes"][NEW["pass_id"]]
    assert rec["ntfy"]["all"] and rec["email"] == {}
    assert not log.get("email_last_sent_utc")
    out = capsys.readouterr().out
    assert "HTTP 403" in out and "continuing" in out
    assert "brevo-key-x" not in out
    assert "permission_denied" not in out


def test_brevo_403_exception_does_not_fail_the_run(capsys):
    class Http(BrevoFake):
        def post(self, url, json=None, headers=None, timeout=None):
            self.calls.append(("POST", url, json, headers))
            if "ntfy.sh" in url:
                return Resp(200, {})
            err = RuntimeError("account under review")
            err.response = Resp(403, {"code": "permission_denied"})
            raise err

    http = Http()
    log = alerts.load_log(path=Path("/nonexistent"))
    rep = alerts.run_alerts(index(OLD), index(OLD, NEW), _brevo_cfg_with_lists(), log,
                            env=ENV_BREVO, http=http, now=NOW, site_url=SITE)
    assert ntfy_posts(http)
    rec = log["passes"][NEW["pass_id"]]
    assert rec["ntfy"]["all"] and rec["email"] == {}
    out = capsys.readouterr().out
    assert "HTTP 403" in out and "continuing" in out
    assert "account under review" not in out and "brevo-key-x" not in out


def test_email_error_after_ntfy_is_logged_and_run_continues(capsys, monkeypatch):
    def boom(*_a, **_k):
        err = RuntimeError("template failed")
        err.response = Resp(403, {"code": "permission_denied"})
        raise err

    monkeypatch.setattr(alerts, "email_message", boom)
    http = FakeHttp()
    log = alerts.load_log(path=Path("/nonexistent"))
    rep = alerts.run_alerts(index(OLD), index(OLD, NEW), _brevo_cfg_with_lists(), log,
                            env=ENV_BREVO, http=http, now=NOW, site_url=SITE)
    assert ntfy_posts(http)
    rec = log["passes"][NEW["pass_id"]]
    assert rec["ntfy"]["all"] and rec["email"] == {}
    out = capsys.readouterr().out
    assert "HTTP 403" in out and "continuing" in out
    assert "template failed" not in out and "brevo-key-x" not in out
    assert any("job continues" in n for n in rep["notes"])


def test_brevo_email_gap_defers():
    log = alerts.load_log(path=Path("/nonexistent"))
    log["email_last_sent_utc"] = (NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    http = BrevoFake()
    rep, log = run_brevo(index(OLD), index(OLD, NEW), http, log=log)
    assert http.calls == [] or all(c[0] != "POST" or "emailCampaigns" not in c[1] for c in http.calls)
    assert log["passes"][NEW["pass_id"]]["email"] == {}


def test_md_to_html_subset_and_escape():
    html = alerts.md_to_html("Hello **bold** <b>x</b>\n\n- [Open](https://e.test/#a)\n- two")
    assert "<strong>bold</strong>" in html and "&lt;b&gt;" in html
    assert '<li><a href="https://e.test/#a">Open</a></li>' in html and html.count("<li>") == 2


def test_seeded_baseline_passes_are_not_a_backlog():
    """Seeded alert-log entries are baseline, so enabling alerts sends nothing for them.

    Catch-up may add passes to state/v2/passes.json without writing the alert log (it never
    alerts). Those extra passes are not a backlog: alerts only announce passes that are new
    in the published index.
    """
    from maritime_monitor.v2.settings import STATE_DIR

    log = alerts.load_log()
    state = json.loads((STATE_DIR / "passes.json").read_text())
    assert set(log["passes"]) <= set(state["passes"])
    assert log["passes"] and all(r.get("skipped") == "baseline" for r in log["passes"].values())
    http = FakeHttp()
    published = index(*({"pass_id": pid, "date_utc": rec.get("date_utc") or rec.get("t_mid_utc") or "2026-06-01T00:00:00Z",
                         "areas_km2": [120.0]} for pid, rec in log["passes"].items()))
    rep, _ = run(index(), published, log=log, http=http)
    assert rep["new"]
    assert [c for c in http.calls if c[0] == "POST"] == []


def test_seed_marks_all_passes_so_only_new_ones_alert():
    log = alerts.load_log(path=Path("/nonexistent"))
    n = alerts.seed_log(log, index(OLD, NEW))
    assert n == 2 and all(r["skipped"] == "baseline" for r in log["passes"].values())
    http = FakeHttp()
    # even if the index "before" snapshot were stale/empty, seeded passes never alert
    rep, _ = run(index(), index(OLD, NEW), log=log, http=http)
    assert [c for c in http.calls if c[0] == "POST"] == []
    newer = entry("20261206_S1C_R057_ASC", "2026-12-06T14:15:00Z", areas=[90.0])
    rep, _ = run(index(OLD, NEW), index(OLD, NEW, newer), log=log, http=http)
    assert ntfy_posts(http) and len(ntfy_posts(http)) == 3  # all, medium, large
