"""Guards: a rehearsal cannot write the live map or email a Brevo list."""
from pathlib import Path

import pytest

from maritime_monitor.v2 import alerts, deploy_sftp, rehearsal

REPO = Path(__file__).resolve().parents[2]
WF = (REPO / ".github/workflows/pipeline_v2.yml").read_text()
FOCUS = "20261126_S1D_R166_DES"


def _dispatch_inputs(text: str) -> dict[str, str]:
    """input name -> raw default text. No PyYAML: CI does not install it."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "workflow_dispatch:")
    found: dict[str, str] = {}
    current = None
    in_inputs = False
    for line in lines[start + 1:]:
        if line.startswith("permissions:") or (line and not line.startswith((" ", "#"))):
            break
        if line.strip() == "inputs:":
            in_inputs = True
            continue
        if not in_inputs:
            continue
        if line.startswith("      ") and not line.startswith("        ") and line.rstrip().endswith(":"):
            current = line.strip()[:-1]
            found[current] = ""
        elif current and "default:" in line:
            found[current] = line.split("default:", 1)[1].strip().strip("'\"")
    return found


def test_dispatch_form_has_at_most_ten_inputs_and_rehearsal_defaults_on():
    inputs = _dispatch_inputs(WF)
    assert len(inputs) <= 10
    assert list(inputs) == [
        "pass_id", "max_passes", "backend", "deploy_target", "dry_run", "rehearsal",
        "window", "test_email", "use_openeo", "alerts",
    ]
    assert inputs["rehearsal"] == "true"
    assert "since_days" not in inputs and "simulate_now" not in inputs
    assert "inputs.since_days" not in WF and "inputs.simulate_now" not in WF


def test_rehearsal_clock_string_sets_the_window_and_the_pretend_time():
    assert rehearsal.parse_rehearsal_clock("") == (None, "")
    assert rehearsal.parse_rehearsal_clock("  ") == (None, "")
    assert rehearsal.parse_rehearsal_clock("since=12") == (12, "")
    assert rehearsal.parse_rehearsal_clock("now=2026-12-06T02:15:00Z") == (None, "2026-12-06T02:15:00Z")
    assert rehearsal.parse_rehearsal_clock("since=21;now=2026-12-06T02:15:00Z") == (21, "2026-12-06T02:15:00Z")
    assert rehearsal.parse_rehearsal_clock("now=2026-12-06T02:15:00Z;since=21") == (21, "2026-12-06T02:15:00Z")
    with pytest.raises(ValueError):
        rehearsal.parse_rehearsal_clock("days=21")
    with pytest.raises(ValueError):
        rehearsal.parse_rehearsal_clock("since=0")
    with pytest.raises(ValueError):
        rehearsal.parse_rehearsal_clock("now=not-a-date")


def test_hourly_cron_and_separate_concurrency_groups():
    assert WF.count("- cron:") == 2 and 'cron: "17 * * * *"' in WF and 'cron: "47 2,8,14,20 * * *"' in WF
    assert rehearsal.concurrency_group("schedule", True) == "maritime-monitor-v2-scheduled"
    assert rehearsal.concurrency_group("schedule", False) == "maritime-monitor-v2-scheduled"
    assert rehearsal.concurrency_group("schedule", False, schedule="47 2,8,14,20 * * *") == "maritime-monitor-v2"
    assert rehearsal.concurrency_group("workflow_dispatch", False) == "maritime-monitor-v2"
    assert rehearsal.concurrency_group("workflow_dispatch", False, window="hourly") == "maritime-monitor-v2-scheduled"
    assert rehearsal.concurrency_group("workflow_dispatch", False, window="catchup=200") == "maritime-monitor-v2"
    assert rehearsal.concurrency_group("workflow_dispatch", True) == "maritime-monitor-v2-rehearsal"
    assert "maritime-monitor-v2-rehearsal" in WF
    assert "inputs.rehearsal != true" in WF
    assert "SKIPPED commit (rehearsal does not push state)" in WF
    assert "SKIPPED (would use openEO credits)" in WF
    assert "--rehearsal" in WF
    assert "--rehearsal --apply --with-viewer" not in WF  # rehearsals deploy data only


def test_rehearsal_destination_is_the_preview_folder_not_the_live_map(monkeypatch):
    monkeypatch.setenv("MM_ALLOW_PRODUCTION", "1")
    target, remote = deploy_sftp.rehearsal_destination()
    assert target == "test"
    assert remote == "/preview-mem2/maritime-monitor"
    assert remote != deploy_sftp.live_remote()
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.assert_rehearsal_remote("/maritime-monitor")
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.assert_rehearsal_remote("/maritime-monitor/extra")


def test_rehearsal_deploy_does_not_connect_when_the_preview_path_is_the_live_path(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("rehearsal opened an SFTP connection")

    monkeypatch.setattr(deploy_sftp, "connect", boom)
    monkeypatch.setattr(deploy_sftp, "preview_remote", lambda: "/maritime-monitor")
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.rehearsal_destination()


def test_openeo_stays_off_unless_the_rehearsal_asks_for_it():
    assert rehearsal.choose_backend("openeo", rehearsal=False, use_openeo=False) == ("openeo", None)
    backend, note = rehearsal.choose_backend("openeo", rehearsal=True, use_openeo=False)
    assert backend == "cdse_cog" and note == rehearsal.OPENEO_SKIP
    assert rehearsal.choose_backend("cdse_cog", rehearsal=True, use_openeo=True) == ("openeo", None)


def test_rehearsal_email_is_one_address_and_not_a_list_or_campaign():
    payload = alerts.transactional_payload(
        "person@example.com", "New Sentinel-1 pass", "body", "<p>body</p>",
        "alerts@example.com", "Maritime Environmental Monitor")
    assert payload["subject"].startswith("[TEST] ")
    assert payload["to"] == [{"email": "person@example.com"}]
    assert "listIds" not in payload
    blob = str(payload)
    assert "emailCampaigns" not in blob
    with pytest.raises(ValueError):
        alerts.transactional_payload("a@x.com, b@y.com", "s", "t", "h", "s@x.com", "n")


def test_rehearsal_notices_use_the_test_prefix_and_do_not_build_a_campaign():
    cfg = {
        "tiers": [
            {"id": "all", "label": "All", "min_area_km2": 25},
            {"id": "medium", "label": "Medium", "min_area_km2": 50},
            {"id": "large", "label": "Large", "min_area_km2": 75},
        ]
    }
    entry = {
        "pass_id": FOCUS, "date_utc": "2026-11-26T02:14:49Z", "platform": "S1D",
        "relative_orbit": 166, "orbit_direction": "DESCENDING", "counts": {"slicks": 1},
        "model_src": "radar_only_ERA5_pending", "areas_km2": [40],
    }
    msgs, skipped, email = alerts.rehearse_notices([entry], cfg, {FOCUS: [40.0]},
                                                   "https://example.test/preview/", "topic-base")
    assert skipped == []
    assert msgs and all(m["title"].startswith("TEST – ") for m in msgs)
    assert all(m["topic"].startswith("topic-base-") for m in msgs)
    assert email and email[0].startswith("[TEST] ")
    assert "listIds" not in str(email)


def test_rehearsal_send_posts_transactional_email_only(monkeypatch):
    calls = []

    class HTTP:
        def post(self, url, json=None, headers=None, timeout=None):
            calls.append((url, json))

            class R:
                status_code = 201

            return R()

    cfg = {
        "tiers": [
            {"id": "all", "label": "All", "min_area_km2": 25},
            {"id": "medium", "label": "Medium", "min_area_km2": 50},
            {"id": "large", "label": "Large", "min_area_km2": 75},
        ],
        "email": {"brevo": {"sender_email": "alerts@example.com", "sender_name": "MEM"}},
        "ntfy": {},
    }
    entry = {
        "pass_id": FOCUS, "date_utc": "2026-11-26T02:14:49Z", "platform": "S1D",
        "relative_orbit": 166, "orbit_direction": "DESCENDING", "counts": {"slicks": 1},
        "model_src": "radar_only_ERA5_pending",
    }
    env = {"NTFY_TOPIC": "mem-topic", "NTFY_SERVER": "https://ntfy.example", "BREVO_API_KEY": "not-a-real-key",
           "BREVO_SENDER_EMAIL": "alerts@example.com"}
    entry["areas_km2"] = [40]
    rep = alerts.run_rehearsal_alerts([entry], cfg, test_email="person@example.com",
                                      site_url="https://example.test/preview/", data_dir=None, env=env, http=HTTP())
    urls = [c[0] for c in calls]
    assert urls
    assert all("emailCampaigns" not in u for u in urls)
    assert any(u.endswith("/smtp/email") for u in urls)
    bodies = [c[1] for c in calls if str(c[0]).endswith("/smtp/email")]
    assert len(bodies) == 1
    assert bodies[0]["to"] == [{"email": "person@example.com"}]
    assert "listIds" not in bodies[0]
    assert bodies[0]["subject"].startswith("[TEST] ")
    assert rep["email"]["result"] == "PASS"
    assert all(m["title"].startswith("TEST – ") for m in alerts.rehearse_notices(
        [entry], cfg, {FOCUS: [40.0]}, "https://example.test/preview/", "mem-topic")[0])


def test_summary_lists_the_focus_pass_and_skips_the_state_push():
    text = rehearsal.render_summary(
        {"result": "PASS", "detail": "1 processed of 1 selected",
         "processed": [{"pass_id": FOCUS, "model_src": "radar_only_ERA5_pending", "era5_reason": "not_released"}],
         "focus": {"pass_id": FOCUS, "processed": True, "in_selection": True,
                   "model_src": "radar_only_ERA5_pending", "era5_reason": "not_released"}},
        {"result": "PASS", "detail": "/preview-mem2/maritime-monitor", "remote": "/preview-mem2/maritime-monitor"},
        {"ntfy_result": "PASS", "ntfy_detail": "1/1 posted", "email": {"result": "SKIPPED", "detail": "no test_email"},
         "ntfy": [{"tier": "all", "title": "TEST – New Sentinel-1 pass", "ok": True}]},
        {"passes": [{"pass_id": FOCUS, "model_src": "radar_only_ERA5_pending"}]},
    )
    assert "| state commit | SKIPPED |" in text
    assert FOCUS in text
    assert "not_released" in text
    assert "/preview-mem2/maritime-monitor" in text
    assert "live radar_only_ERA5_pending -> this run radar_only_ERA5_pending" in text
