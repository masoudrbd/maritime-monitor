#!/usr/bin/env python3
"""Upload the static web app and/or pass data to the public host over SFTP.

Credentials come from the environment and are never printed:

  SFTP_HOST, SFTP_USER, SFTP_PASS, SFTP_PORT (default 22),
  SFTP_REMOTE_DIR  e.g. /public/wp-content/uploads/maritime-monitor
  PUBLIC_BASE_URL  optional, used only in the success message

Typical layout on the server (remote dir):

  index.html, css/, js/, vendor/, data/index.json, data/zones.geojson,
  data/<pass_id>/detections.geojson, radar.png|jpg, summary.json

Examples:

  python web/deploy/upload_site.py --static --data
  python web/deploy/upload_site.py --data --data-root output
  python web/deploy/upload_site.py --static   # UI only, after a front-end change

Requires paramiko (already used by the pipeline's publish.py).
"""

from __future__ import annotations

import argparse
import os
import posixpath
import sys
from pathlib import Path

WEB_ROOT_DEFAULT = Path(__file__).resolve().parents[1]
REPO_ROOT = WEB_ROOT_DEFAULT.parent


def env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def must_env(name: str) -> str:
    value = env(name)
    if not value:
        raise SystemExit(f"Missing required environment variable {name}.")
    return value


def connect():
    host = must_env("SFTP_HOST")
    user = must_env("SFTP_USER")
    password = must_env("SFTP_PASS")
    port = int(env("SFTP_PORT", "22") or "22")
    import paramiko

    transport = paramiko.Transport((host, port))
    try:
        transport.connect(username=user, password=password)
    except Exception as exc:
        transport.close()
        raise SystemExit(f"SFTP connection failed ({type(exc).__name__}). Check SFTP_HOST/USER/PASS/PORT.") from None
    sftp = paramiko.SFTPClient.from_transport(transport)
    return transport, sftp, host, user


def mkdir_p(sftp, remote: str) -> None:
    cur = ""
    for part in remote.split("/"):
        if not part:
            cur = "/" if remote.startswith("/") else cur
            continue
        cur = posixpath.join(cur, part) if cur not in ("", "/") else (posixpath.join("/", part) if remote.startswith("/") else part)
        try:
            sftp.stat(cur)
        except FileNotFoundError:
            sftp.mkdir(cur)


def put_file(sftp, local: Path, remote: str) -> None:
    mkdir_p(sftp, posixpath.dirname(remote))
    sftp.put(str(local), remote)


def upload_static(sftp, remote_base: str, web_root: Path) -> int:
    skip_dirs = {".git", "__pycache__", "deploy"}
    skip_suffix = {".py", ".pyc"}
    # Keep data/ for a separate --data pass; still upload zones + site-config if present
    count = 0
    for path in web_root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(web_root)
        parts = rel.parts
        if parts[0] in skip_dirs:
            continue
        if path.suffix in skip_suffix:
            continue
        if parts[0] == "data":
            # Static pass ships only public config helpers, not the catalogue
            # or bulky per-pass rasters (those go with --data).
            if rel.name not in {"zones.geojson", "site-config.json"}:
                continue
        remote = posixpath.join(remote_base, *parts)
        put_file(sftp, path, remote)
        count += 1
        print(f"  sent {rel}")
    return count


PASS_FILES = (
    "detections.geojson",
    "summary.json",
    "radar.png",
    "radar.jpg",
    "ais_tracks.geojson",
    "quicklook.png",
)


def upload_data(sftp, remote_base: str, data_root: Path, web_data: Path) -> int:
    """Prefer web/data if it has index.json, otherwise data_root (pipeline output/)."""
    source = web_data if (web_data / "index.json").exists() else data_root
    if not (source / "index.json").exists():
        raise SystemExit(f"No index.json under {source}")

    count = 0
    remote_data = posixpath.join(remote_base, "data")
    put_file(sftp, source / "index.json", posixpath.join(remote_data, "index.json"))
    print("  sent data/index.json")
    count += 1

    zones = source / "zones.geojson"
    if not zones.exists() and (web_data / "zones.geojson").exists():
        zones = web_data / "zones.geojson"
    if zones.exists():
        put_file(sftp, zones, posixpath.join(remote_data, "zones.geojson"))
        print("  sent data/zones.geojson")
        count += 1

    site_cfg = web_data / "site-config.json"
    if site_cfg.exists():
        put_file(sftp, site_cfg, posixpath.join(remote_data, "site-config.json"))
        print("  sent data/site-config.json")
        count += 1

    index = __import__("json").loads((source / "index.json").read_text(encoding="utf-8"))
    for run in index.get("runs") or []:
        dirname = run.get("dir") or run.get("pass_id")
        if not dirname:
            continue
        local_dir = source / dirname
        if not local_dir.is_dir():
            # pipeline output may use the same folder names
            alt = data_root / dirname
            if alt.is_dir():
                local_dir = alt
        if not local_dir.is_dir():
            print(f"  skip missing pass folder {dirname}")
            continue
        named = {
            run.get("detections") or "detections.geojson",
            run.get("summary") or "summary.json",
            run.get("radar_png") or run.get("radar") or "radar.png",
            run.get("ais_tracks") or "ais_tracks.geojson",
        }
        for name in sorted(set(PASS_FILES) | named):
            f = local_dir / name
            if f.exists() and f.is_file():
                remote = posixpath.join(remote_data, dirname, name)
                put_file(sftp, f, remote)
                print(f"  sent data/{dirname}/{name}")
                count += 1
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description="SFTP upload for the public monitor UI and data.")
    parser.add_argument("--static", action="store_true", help="Upload the web app (html/css/js/vendor).")
    parser.add_argument("--data", action="store_true", help="Upload data/index.json and per-pass files.")
    parser.add_argument("--web-root", type=Path, default=WEB_ROOT_DEFAULT)
    parser.add_argument("--data-root", type=Path, default=REPO_ROOT / "output",
                        help="Fallback pipeline output directory if web/data has no index.")
    args = parser.parse_args()
    if not args.static and not args.data:
        parser.error("Specify --static and/or --data")

    remote_base = env("SFTP_REMOTE_DIR", "/public/wp-content/uploads/maritime-monitor").rstrip("/")
    public_base = env("PUBLIC_BASE_URL").rstrip("/")

    transport = None
    try:
        transport, sftp, host, user = connect()
        print(f"Connected to SFTP host as {user}. Remote dir is set from SFTP_REMOTE_DIR.")
        mkdir_p(sftp, remote_base)
        total = 0
        if args.static:
            print("Uploading static app…")
            total += upload_static(sftp, remote_base, args.web_root.resolve())
        if args.data:
            print("Uploading observation data…")
            total += upload_data(
                sftp,
                remote_base,
                args.data_root.resolve(),
                (args.web_root.resolve() / "data"),
            )
        print(f"Done. {total} file(s) uploaded.")
        if public_base:
            print(f"Public app URL (if the remote dir maps to PUBLIC_BASE_URL): {public_base}/index.html")
        else:
            print("Set PUBLIC_BASE_URL if you want the public link printed after upload.")
        # host is mentioned without combining it into a guess that might leak a typo; fine to show host name
        print(f"(Host used: {host})")
    finally:
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main() or 0)
