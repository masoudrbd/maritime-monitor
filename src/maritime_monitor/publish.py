"""Write local GeoJSON/JSON artifacts and optionally publish to WordPress (REST API or SFTP)."""

from __future__ import annotations

import json
import os
import posixpath
from pathlib import Path
from typing import Any

import requests

from .config import env_flag


def write_outputs(
    out_dir: Path,
    pass_id: str,
    summary: dict[str, Any],
    geojson_fc: dict[str, Any],
) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = out_dir / "summary.json"
    geojson_path = out_dir / "detections.geojson"

    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
        f.write("\n")

    with open(geojson_path, "w", encoding="utf-8") as f:
        json.dump(geojson_fc, f, indent=2)
        f.write("\n")

    # Update top-level output/index.json manifest
    root_out = out_dir.parent
    index_path = root_out / "index.json"
    index_data: dict[str, Any] = {"runs": []}
    if index_path.exists():
        try:
            index_data = json.loads(index_path.read_text(encoding="utf-8"))
        except Exception:
            index_data = {"runs": []}

    runs = [r for r in (index_data.get("runs") or []) if r.get("pass_id") != pass_id]
    runs.append(
        {
            "pass_id": pass_id,
            "acq_utc": summary.get("acq_utc"),
            "acq_rome": summary.get("acq_rome"),
            "zone_id": summary.get("zone_id"),
            "spill_count": summary.get("spill_count"),
            "high_conf_spills": summary.get("high_conf_spills"),
            "ship_count": summary.get("ship_count"),
            "dark_vessel_candidates": summary.get("dark_vessel_candidates"),
            "dir": out_dir.name,
        }
    )
    runs.sort(key=lambda r: str(r.get("acq_utc") or ""), reverse=True)
    index_data["runs"] = runs[:100]
    index_path.write_text(json.dumps(index_data, indent=2) + "\n", encoding="utf-8")

    return {"summary": summary_path, "geojson": geojson_path, "index": index_path}


def publish_wordpress_rest(
    summary: dict[str, Any],
    files_to_upload: list[Path],
) -> dict[str, Any]:
    """Upload quicklook PNG / GeoJSON via WordPress REST API (Application Password)."""
    wp_url = (os.getenv("WP_URL") or "").strip().rstrip("/")
    wp_user = (os.getenv("WP_USER") or "").strip()
    wp_pass = (os.getenv("WP_APP_PASSWORD") or "").strip()
    if not (wp_url and wp_user and wp_pass):
        return {"target": "wordpress_rest", "status": "skipped", "reason": "WP_URL/WP_USER/WP_APP_PASSWORD not set"}

    auth = (wp_user, wp_pass)
    uploaded: dict[str, str] = {}

    for path in files_to_upload:
        if not path.exists():
            continue
        ctype = "image/png" if path.suffix.lower() == ".png" else "application/json"
        headers = {
            "Content-Disposition": f'attachment; filename="{path.name}"',
            "Content-Type": ctype,
        }
        resp = requests.post(
            f"{wp_url}/wp-json/wp/v2/media",
            headers=headers,
            data=path.read_bytes(),
            auth=auth,
            timeout=45,
        )
        if resp.status_code in {200, 201}:
            uploaded[path.name] = resp.json().get("source_url", "")
        else:
            return {
                "target": "wordpress_rest",
                "status": "error",
                "http_status": resp.status_code,
                "detail": resp.text[:300],
            }

    post_url = None
    if env_flag("WP_CREATE_POST", default=False):
        png_url = next((u for k, u in uploaded.items() if k.endswith(".png")), "")
        content_html = (
            f"<p><strong>Automated Copernicus Sentinel-1 SAR maritime environmental &amp; vessel summary</strong></p>"
            f"<ul>"
            f"<li>Area: {summary.get('aoi_name')}</li>"
            f"<li>Pass ID: {summary.get('pass_id')}</li>"
            f"<li>Acquisition: {summary.get('acq_rome')} ({summary.get('acq_utc')})</li>"
            f"<li>Surface slick candidates: {summary.get('spill_count')} (high confidence: {summary.get('high_conf_spills')})</li>"
            f"<li>Radar vessel detections: {summary.get('ship_count')} (dark candidates: {summary.get('dark_vessel_candidates')})</li>"
            f"</ul>"
        )
        if png_url:
            content_html += f'<p><img src="{png_url}" alt="Sentinel-1 quicklook" /></p>'
        post_resp = requests.post(
            f"{wp_url}/wp-json/wp/v2/posts",
            auth=auth,
            json={
                "title": f"Maritime SAR Bulletin — {summary.get('pass_id')}",
                "status": "draft",
                "content": content_html,
            },
            timeout=30,
        )
        if post_resp.status_code in {200, 201}:
            post_url = post_resp.json().get("link")

    return {"target": "wordpress_rest", "status": "uploaded", "urls": uploaded, "post_url": post_url}


def publish_sftp(
    pass_id: str,
    files_to_upload: list[Path],
) -> dict[str, Any]:
    """Upload artifacts over SFTP (e.g., IONOS /public/wp-content/uploads/maritime-monitor)."""
    host = (os.getenv("SFTP_HOST") or "").strip()
    user = (os.getenv("SFTP_USER") or "").strip()
    password = (os.getenv("SFTP_PASS") or "").strip()
    port = int((os.getenv("SFTP_PORT") or "22").strip())
    remote_base = (os.getenv("SFTP_REMOTE_DIR") or "/public/wp-content/uploads/maritime-monitor").rstrip("/")
    public_base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")

    if not (host and user and password):
        return {"target": "sftp", "status": "skipped", "reason": "SFTP_HOST/USER/PASS not set"}

    import paramiko

    transport = paramiko.Transport((host, port))
    transport.connect(username=user, password=password)
    sftp = paramiko.SFTPClient.from_transport(transport)
    try:
        remote_dir = posixpath.join(remote_base, pass_id)
        # Recursively ensure directories exist
        cur = ""
        for part in remote_dir.split("/"):
            if not part:
                cur = "/"
                continue
            cur = posixpath.join(cur, part)
            try:
                sftp.stat(cur)
            except FileNotFoundError:
                sftp.mkdir(cur)

        urls: dict[str, str] = {}
        for path in files_to_upload:
            if not path.exists():
                continue
            rpath = posixpath.join(remote_dir, path.name)
            sftp.put(str(path), rpath)
            if public_base:
                urls[path.name] = f"{public_base}/{pass_id}/{path.name}"
            else:
                urls[path.name] = rpath
        return {"target": "sftp", "status": "uploaded", "urls": urls}
    finally:
        sftp.close()
        transport.close()


def publish_remote(
    pass_id: str,
    summary: dict[str, Any],
    files_to_upload: list[Path],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for fn in (
        lambda: publish_wordpress_rest(summary, files_to_upload),
        lambda: publish_sftp(pass_id, files_to_upload),
    ):
        try:
            results.append(fn())
        except Exception as exc:
            results.append({"status": "error", "error": f"{type(exc).__name__}: {exc}"})
    return results
