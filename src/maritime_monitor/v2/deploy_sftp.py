"""Incremental SFTP deploy of new passes to the Maritime Environmental Monitor site.

Order (so visitors never see a half-written pass):
  1. read remote data/index.json and index.html; back up those and any pass folder about to be replaced
  2. upload pass folders  data/<pass_id>/...
  3. upload data/index.json (merged)          <- the viewer only lists passes from here
  4. upload index.html (new cache tag) last -- ONLY with with_viewer=True (--with-viewer) AND the explicit
     opt-in MM_DEPLOY_VIEWER=1. A data-only deploy (the default, and what the workflow does for scheduled,
     manual, catch-up and rehearsal runs) never touches index.html, app.js, config.js, js/, css or vendor.

Rehearsal folder: config deploy.preview_remote, or env MM_PREVIEW_REMOTE (repo variable). MM_PREVIEW_REMOTE=skip
skips the rehearsal upload with a log line. A missing preview folder is created as a data-only folder
(data/<pass>/ and data/index.json, no viewer files).

Safety:
  * default target is the test folder (/maritime-monitor-test); production needs target="production"
    AND MM_ALLOW_PRODUCTION=1 (set by the workflow only for the manual production input)
  * never uploads .htaccess / .env / .sftp.env, never deletes remote files
  * refuses when the pass count would drop or the production index is missing (check_index)
  * host, port, user and password come from the environment (GitHub secrets); nothing secret is printed
  * optional SFTP_HOST_KEY ("ssh-ed25519 AAAA...") pins the server key; SFTP_CONNECT_IP overrides DNS
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import posixpath
import stat
import sys
from pathlib import Path

from .index_build import merge_index, release_tag, render_index_html
from .settings import VIEWER_DIR, paths, pipeline_cfg

SKIP_NAMES = {".htaccess", ".sftp.env", ".env", ".DS_Store", "index_entry.json"}
SKIP_PREVIEW = {"skip", "none", "off", "-"}
VIEWER_OPT_IN = "MM_DEPLOY_VIEWER"
FORBIDDEN_REMOTES = {"", "/", ".", "~"}


class DeployError(RuntimeError):
    pass


def resolve_remote(target: str, remote: str | None = None) -> str:
    cfg = pipeline_cfg()["deploy"]
    if target not in ("test", "production"):
        raise DeployError(f"unknown deploy target {target!r} (use test or production)")
    want = remote or (cfg["production_remote"] if target == "production" else cfg["default_remote"])
    want = "/" + want.strip().strip("/")
    if want.strip("/") in FORBIDDEN_REMOTES or want in FORBIDDEN_REMOTES:
        raise DeployError("refusing to deploy to the site root")
    if want == "/" + cfg["production_remote"].strip("/"):
        if target != "production" or os.environ.get("MM_ALLOW_PRODUCTION") != "1":
            raise DeployError("production folder needs target=production and MM_ALLOW_PRODUCTION=1")
    elif target == "production":
        raise DeployError("target=production but remote is not the production folder")
    return want


def live_remote() -> str:
    return "/" + pipeline_cfg()["deploy"]["production_remote"].strip().strip("/")


def preview_remote() -> str:
    """SFTP folder for a rehearsal. Public URL is wp-content/preview-mem2/maritime-monitor/.

    Env MM_PREVIEW_REMOTE overrides the config. Returns "" when it says skip/none/off."""
    raw = os.environ.get("MM_PREVIEW_REMOTE", "").strip() or pipeline_cfg()["deploy"].get("preview_remote") \
        or "/preview-mem2/maritime-monitor"
    if str(raw).strip().lower() in SKIP_PREVIEW:
        return ""
    return "/" + str(raw).strip().strip("/")


def viewer_allowed() -> bool:
    """Viewer files (index.html, js, css, vendor) go up only with the explicit opt-in MM_DEPLOY_VIEWER=1."""
    return os.environ.get(VIEWER_OPT_IN, "").strip() == "1"


class DeploySkipped(RuntimeError):
    pass


def assert_rehearsal_remote(remote: str) -> str:
    """A rehearsal may upload only to the preview folder, never to the live map."""
    want = "/" + str(remote).strip().strip("/")
    if want.strip("/") in FORBIDDEN_REMOTES:
        raise DeployError("rehearsal refuses the site root")
    live = live_remote()
    if want == live or want.startswith(live + "/"):
        raise DeployError(f"rehearsal refuses the live path {live}")
    preview = preview_remote()
    if want != preview:
        raise DeployError(f"rehearsal deploys only to {preview}")
    return want


def rehearsal_destination() -> tuple[str, str]:
    """(target, remote) for a rehearsal deploy. Target is never production."""
    pr = preview_remote()
    if not pr:
        raise DeploySkipped("rehearsal upload skipped (MM_PREVIEW_REMOTE says skip); nothing written to the site")
    remote = assert_rehearsal_remote(pr)
    resolved = resolve_remote("test", remote)
    if resolved == live_remote() or resolved.startswith(live_remote() + "/"):
        raise DeployError(f"rehearsal refuses the live path {live_remote()}")
    return "test", resolved


def _need(name: str) -> str:
    v = os.environ.get(name, "")
    if not v:
        raise DeployError(f"{name} is not set")
    return v


def connect():
    import paramiko

    host = _need("SFTP_HOST")
    port = int(os.environ.get("SFTP_PORT") or 22)
    user = _need("SFTP_USER")
    pw = _need("SFTP_PASS")
    addr = os.environ.get("SFTP_CONNECT_IP") or host
    t = paramiko.Transport((addr, port))
    t.start_client(timeout=30)
    pin = os.environ.get("SFTP_HOST_KEY", "").strip()
    key = t.get_remote_server_key()
    if pin:
        parts = pin.split()
        if len(parts) < 2 or parts[0] != key.get_name() or base64.b64decode(parts[1]) != key.asbytes():
            t.close()
            raise DeployError("SFTP server host key does not match SFTP_HOST_KEY")
    else:
        print(f"note: host key not pinned (server key type {key.get_name()}); set SFTP_HOST_KEY to pin it")
    t.auth_password(user, pw)
    if not t.is_authenticated():
        t.close()
        raise DeployError("SFTP authentication failed")
    return t, paramiko.SFTPClient.from_transport(t)


def _exists(sftp, p: str) -> bool:
    try:
        sftp.stat(p)
        return True
    except FileNotFoundError:
        return False


def _mkdir_p(sftp, remote: str) -> None:
    cur = ""
    for part in remote.strip("/").split("/"):
        cur = f"{cur}/{part}"
        if not _exists(sftp, cur):
            sftp.mkdir(cur)


def _get_text(sftp, p: str) -> str | None:
    try:
        buf = io.BytesIO()
        sftp.getfo(p, buf)
        return buf.getvalue().decode("utf-8")
    except FileNotFoundError:
        return None


def _backup_tree(sftp, remote: str, dest: Path) -> int:
    n = 0
    try:
        names = sftp.listdir(remote)
    except FileNotFoundError:
        return 0
    for name in names:
        rp = posixpath.join(remote, name)
        if stat.S_ISDIR(sftp.stat(rp).st_mode):
            n += _backup_tree(sftp, rp, dest / name)
        else:
            dest.mkdir(parents=True, exist_ok=True)
            sftp.get(rp, str(dest / name))
            n += 1
    return n


def _put_atomic(sftp, local: Path | None, remote: str, data: bytes | None = None) -> None:
    tmp = remote + ".uploading"
    if data is not None:
        sftp.putfo(io.BytesIO(data), tmp)
    else:
        sftp.put(str(local), tmp)
    sftp.posix_rename(tmp, remote)


def check_index(target: str, old_index: dict | None, new_index: dict) -> None:
    """Refuse a deploy that would make the site worse: a missing/unreadable remote index on production,
    fewer passes than before, or fewer than deploy.min_passes_production on production."""
    before = len((old_index or {}).get("passes", []))
    after = len(new_index.get("passes", []))
    if target == "production":
        if old_index is None:
            raise DeployError("production data/index.json missing or unreadable; refusing to write a new one")
        floor = int(pipeline_cfg().get("deploy", {}).get("min_passes_production", 1))
        if after < floor:
            raise DeployError(f"new index has {after} passes < min_passes_production {floor}")
    if after < before:
        raise DeployError(f"pass count would drop from {before} to {after}")
    for p in new_index.get("passes", []):
        if not p.get("pass_id") or not (p.get("files") or {}).get("slicks"):
            raise DeployError(f"index entry without pass_id/files: {str(p)[:80]}")


def plan(site_dir: Path, pass_ids: list[str], with_viewer: bool) -> list[tuple[Path, str]]:
    """(local file, path relative to the remote root) in upload order, index files excluded."""
    out: list[tuple[Path, str]] = []
    if with_viewer:
        for p in sorted(VIEWER_DIR.rglob("*")):
            rel = p.relative_to(VIEWER_DIR).as_posix()
            if (p.is_file() and p.name not in SKIP_NAMES and rel not in ("index.html", "data/index.json")
                    and not rel.startswith("data/2")):
                out.append((p, rel))
    for pid in pass_ids:
        d = site_dir / "data" / pid
        if not d.is_dir():
            raise DeployError(f"missing pass folder {d}")
        for p in sorted(d.rglob("*")):
            if p.is_file() and p.name not in SKIP_NAMES:
                out.append((p, f"data/{pid}/{p.relative_to(d).as_posix()}"))
    return out


def deploy(site_dir: Path, pass_ids: list[str], target: str = "test", remote: str | None = None,
           dry_run: bool = True, with_viewer: bool = False, tag: str | None = None,
           backup_dir: Path | None = None, default_pass: str | None = None,
           rehearsal: bool = False) -> dict:
    if with_viewer and not viewer_allowed():
        raise DeployError(f"viewer upload refused: --with-viewer also needs {VIEWER_OPT_IN}=1 "
                          "(the live viewer is maintained by hand; deploys are data only)")
    if rehearsal:
        target, remote = rehearsal_destination()
    else:
        remote = resolve_remote(target, remote)
    entries = [json.loads((site_dir / "data" / pid / "index_entry.json").read_text()) for pid in pass_ids]
    files = plan(site_dir, pass_ids, with_viewer)
    if not with_viewer:
        stray = [rel for _, rel in files if not rel.startswith("data/")]
        if stray:
            raise DeployError(f"data-only deploy would write outside data/: {stray[:3]}")
    tag = tag or release_tag()
    html_tpl = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    report = {"target": target, "remote": remote, "dry_run": dry_run, "tag": tag,
              "passes": pass_ids, "n_files": len(files) + 1 + int(with_viewer), "viewer": "updated" if with_viewer else "untouched",
              "bytes": sum(p.stat().st_size for p, _ in files)}
    t, sftp = connect()
    try:
        report["remote_folder_existed"] = _exists(sftp, remote)
        if not report["remote_folder_existed"]:
            print(f"note: {remote} does not exist on the server; it will be created as a data-only folder "
                  f"(data/ only, no viewer files)" + (" -- plan only, nothing created" if dry_run else ""))
        old_index_txt = _get_text(sftp, f"{remote}/data/index.json")
        old_index = json.loads(old_index_txt) if old_index_txt else None
        new_index = merge_index(old_index, entries, default_pass)
        report["passes_before"] = len((old_index or {}).get("passes", []))
        report["passes_after"] = len(new_index["passes"])
        replaced = [pid for pid in pass_ids if _exists(sftp, f"{remote}/data/{pid}")]
        report["replaced_passes"] = replaced
        check_index(target, old_index, new_index)
        if dry_run:
            print(json.dumps(report, indent=1))
            return report
        bdir = backup_dir or (paths().work / "deploy_backup" / tag)
        bdir.mkdir(parents=True, exist_ok=True)
        if old_index_txt:
            (bdir / "index.json").write_text(old_index_txt)
        old_html = _get_text(sftp, f"{remote}/index.html") if with_viewer else None
        if old_html:
            (bdir / "index.html").write_text(old_html)
        for pid in replaced:
            _backup_tree(sftp, f"{remote}/data/{pid}", bdir / "data" / pid)
        report["backup_dir"] = str(bdir)
        made: set[str] = set()
        for i, (lp, rel) in enumerate(files, 1):
            rd = posixpath.dirname(f"{remote}/{rel}")
            if rd not in made:
                _mkdir_p(sftp, rd)
                made.add(rd)
            _put_atomic(sftp, lp, f"{remote}/{rel}")
            if i % 25 == 0:
                print(f"  uploaded {i}/{len(files)}")
        _mkdir_p(sftp, f"{remote}/data")
        _put_atomic(sftp, None, f"{remote}/data/index.json",
                    json.dumps(new_index, ensure_ascii=False, separators=(",", ":")).encode())
        if with_viewer:
            _put_atomic(sftp, None, f"{remote}/index.html", render_index_html(html_tpl, tag).encode())
        print(f"deployed {len(pass_ids)} pass(es), {len(files) + 1 + int(with_viewer)} files to {target} ({remote}), "
              f"viewer {'updated, tag ' + tag if with_viewer else 'untouched (data only)'}")
        return report
    finally:
        sftp.close()
        t.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--site-dir", type=Path, default=None)
    ap.add_argument("--pass-id", action="append", default=[])
    ap.add_argument("--target", choices=["test", "production"], default="test")
    ap.add_argument("--remote", default=None, help="override remote folder (still guarded)")
    ap.add_argument("--apply", action="store_true", help="really upload (default is a dry run)")
    ap.add_argument("--with-viewer", action="store_true",
                    help="also upload viewer assets (index.html, css/js/vendor); needs MM_DEPLOY_VIEWER=1 as well")
    ap.add_argument("--tag", default=None)
    ap.add_argument("--rehearsal", action="store_true",
                    help="upload only to the preview folder; refuse the live path")
    ap.add_argument("--report", default=None, help="write the deploy report JSON here")
    a = ap.parse_args(argv)
    site = a.site_dir or paths().site
    pids = a.pass_id or sorted(p.name for p in (site / "data").iterdir() if (p / "index_entry.json").exists())
    if not pids:
        print("nothing to deploy")
        _write_report(a.report, {"result": "SKIPPED", "detail": "nothing to deploy"})
        return 0
    try:
        report = deploy(site, pids, a.target, a.remote, dry_run=not a.apply, with_viewer=a.with_viewer,
                        tag=a.tag, rehearsal=a.rehearsal)
        if not a.apply:
            report["result"] = "SKIPPED"
            report["detail"] = ("rehearsal plan only; pass --apply to write the preview map"
                                if a.rehearsal else "dry run, nothing uploaded")
        else:
            report["result"] = "PASS"
            report["detail"] = str(report.get("remote") or "")
        _write_report(a.report, report)
    except DeploySkipped as e:
        print(str(e))
        _write_report(a.report, {"result": "SKIPPED", "detail": str(e)})
        return 0
    except DeployError as e:
        print(f"deploy refused: {e}", file=sys.stderr)
        _write_report(a.report, {"result": "FAIL", "detail": str(e)})
        return 2
    return 0


def _write_report(path: str | None, report: dict) -> None:
    if not path:
        return
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, indent=1, default=str) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
