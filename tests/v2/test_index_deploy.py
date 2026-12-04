import pytest

from maritime_monitor.v2 import deploy_sftp, index_build, notify


def _entry(pid, t):
    return {"pass_id": pid, "date_utc": t, "counts": {"slicks": 2, "slicks_with_source": 1, "ships": 10}, "model_src": "ERA5",
            "files": {"slicks": f"{pid}/slicks_attributed.geojson"}}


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


class _FakeSftp:
    """In-memory stand-in for paramiko's SFTPClient (only what deploy() uses)."""

    def __init__(self, files):
        self.files = dict(files)
        self.puts = []

    def stat(self, p):
        import stat as st
        if p in self.files or any(k.startswith(p + "/") for k in self.files):
            class A: st_mode = st.S_IFREG if p in self.files else st.S_IFDIR
            return A
        raise FileNotFoundError(p)

    def getfo(self, p, buf):
        if p not in self.files:
            raise FileNotFoundError(p)
        buf.write(self.files[p])

    def mkdir(self, p):
        pass

    def listdir(self, p):
        return sorted({k[len(p) + 1:].split("/")[0] for k in self.files if k.startswith(p + "/")})

    def get(self, rp, lp):
        open(lp, "wb").write(self.files[rp])

    def put(self, lp, rp):
        self.files[rp] = open(lp, "rb").read(); self.puts.append(rp)

    def putfo(self, fo, rp):
        self.files[rp] = fo.read(); self.puts.append(rp)

    def posix_rename(self, a, b):
        self.files[b] = self.files.pop(a); self.puts.append(b)

    def close(self):
        pass


def test_data_only_deploy_keeps_old_passes_and_viewer(tmp_path, monkeypatch):
    import json
    monkeypatch.delenv("MM_ALLOW_PRODUCTION", raising=False)
    site = tmp_path / "site"; pid = "20261202_S1C_R166_DES"
    d = site / "data" / pid; d.mkdir(parents=True)
    (d / "slicks_attributed.geojson").write_text("{}")
    (d / "index_entry.json").write_text(json.dumps(_entry(pid, "2026-12-02T02:14:44Z")))
    old = {"product": "Maritime Environmental Monitor", "default_pass": "A",
           "passes": [_entry("A", "2026-11-18T14:00:00Z"), _entry("B", "2026-11-20T02:14:44Z")]}
    remote = "/maritime-monitor-test"
    fake = _FakeSftp({f"{remote}/data/index.json": json.dumps(old).encode(),
                      f"{remote}/index.html": b"LIVE-HTML", f"{remote}/js/app.js": b"LIVE-JS",
                      f"{remote}/data/A/x.json": b"1", f"{remote}/data/B/x.json": b"2"})
    monkeypatch.setattr(deploy_sftp, "connect", lambda: (type("T", (), {"close": lambda s: None})(), fake))
    rep = deploy_sftp.deploy(site, [pid], "test", dry_run=False, backup_dir=tmp_path / "bk")
    assert rep["passes_before"] == 2 and rep["passes_after"] == 3 and rep["viewer"] == "untouched"
    idx = json.loads(fake.files[f"{remote}/data/index.json"])
    assert [p["pass_id"] for p in idx["passes"]] == ["A", "B", pid] and idx["default_pass"] == "A"
    assert fake.files[f"{remote}/index.html"] == b"LIVE-HTML" and fake.files[f"{remote}/js/app.js"] == b"LIVE-JS"
    assert f"{remote}/data/{pid}/slicks_attributed.geojson" in fake.files
    assert f"{remote}/data/{pid}/index_entry.json" not in fake.files
    assert fake.puts[-1] == f"{remote}/data/index.json"  # index.json uploaded last
    assert fake.files[f"{remote}/data/A/x.json"] == b"1"  # nothing deleted
    assert (tmp_path / "bk" / "index.json").exists()


def test_check_index_refuses_drops_and_missing_production_index(monkeypatch):
    import pytest
    one = {"passes": [_entry("A", "2026-11-18T14:00:00Z")]}
    two = {"passes": [_entry("A", "2026-11-18T14:00:00Z"), _entry("B", "2026-11-20T02:14:44Z")]}
    deploy_sftp.check_index("test", two, two)
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.check_index("test", two, one)
    with pytest.raises(deploy_sftp.DeployError):
        deploy_sftp.check_index("production", None, two)
    with pytest.raises(deploy_sftp.DeployError):  # below min_passes_production (41)
        deploy_sftp.check_index("production", two, two)
