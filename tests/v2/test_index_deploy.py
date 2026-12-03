import pytest

from maritime_monitor.v2 import deploy_sftp, index_build, notify


def _entry(pid, t):
    return {"pass_id": pid, "date_utc": t, "counts": {"slicks": 2, "slicks_with_source": 1, "ships": 10}, "model_src": "ERA5"}


def test_merge_index_inserts_replaces_and_sorts():
    old = {"product": "Maritime Environmental Monitor", "default_pass": "A",
           "passes": [_entry("B", "2026-11-20T02:14:44Z"), _entry("A", "2026-11-18T14:00:00Z")]}
    new = index_build.merge_index(old, [_entry("C", "2026-11-24T14:00:00Z"), dict(_entry("B", "2026-11-20T02:14:44Z"), model_src="X")])
    assert [p["pass_id"] for p in new["passes"]] == ["A", "B", "C"]
    assert new["passes"][1]["model_src"] == "X"
    assert new["default_pass"] == "A"  # existing choice kept
    assert len(old["passes"]) == 2  # input not mutated


def test_render_index_html_cache_tag():
    html = ('<head><link href="css/app.css?v=r2aa" rel="stylesheet"><script>window.MEM_CACHE = "r2a";</script>'
            '<script src="js/app.js?v=r2aa"></script><script src="vendor/ol.js"></script></head>')
    out = index_build.render_index_html(html, "p2612031200")
    assert 'window.MEM_CACHE = "p2612031200"' in out
    assert 'css/app.css?v=p2612031200' in out and 'js/app.js?v=p2612031200' in out
    assert 'vendor/ol.js"' in out and "r2a" not in out
    no_tag = index_build.render_index_html('<head><script src="js/x.js"></script></head>', "t1")
    assert 'window.MEM_CACHE = "t1"' in no_tag and 'js/x.js?v=t1' in no_tag


def test_deploy_defaults_to_test_and_guards_production(monkeypatch):
    monkeypatch.delenv("MM_ALLOW_PRODUCTION", raising=False)
    assert deploy_sftp.resolve_remote("test") == "/maritime-monitor-test"
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.resolve_remote("production")
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.resolve_remote("test", "/maritime-monitor")
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.resolve_remote("test", "/")
    monkeypatch.setenv("MM_ALLOW_PRODUCTION", "1")
    assert deploy_sftp.resolve_remote("production") == "/maritime-monitor"
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.resolve_remote("production", "/elsewhere")


def test_deploy_needs_secrets(monkeypatch):
    for k in ("SFTP_HOST", "SFTP_USER", "SFTP_PASS"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.connect()


def test_notify_disabled_by_default(monkeypatch, capsys):
    monkeypatch.setenv("NTFY_TOPIC", "x")
    assert notify.notify([_entry("A", "2026-11-20T02:14:44Z")]) == 0
    title, body = notify.message_for(dict(_entry("A", "x"), date_rome_short="20 Nov 2026, 03:14 CET"))
    assert "Maritime Environmental Monitor" in title and "not a confirmed spill" in body
