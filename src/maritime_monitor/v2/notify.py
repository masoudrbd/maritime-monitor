"""Notification hook (stub, disabled by default).

Sends a short, observation-only message per new pass to an ntfy topic when
pipeline.json notify.enabled is true AND NTFY_TOPIC is set (GitHub secret).
Email to site subscribers is a later step (provider not chosen yet).
The topic name is a secret: it is never printed.
"""
from __future__ import annotations

import os

from .settings import PRODUCT, pipeline_cfg


def message_for(entry: dict, site_url: str | None = None) -> tuple[str, str]:
    c = entry.get("counts", {})
    title = f"{PRODUCT}: new radar pass {entry.get('date_rome_short') or entry['pass_id']}"
    lines = [
        f"{c.get('slicks', 0)} possible oil slick observation(s), {c.get('slicks_with_source', 0)} with a nearby possible source.",
        f"{c.get('ships', 0)} radar vessel detections (AIS not yet checked).",
    ]
    if entry.get("model_src") != "ERA5":
        lines.append("Wind model pending; this pass will be re-checked.")
    lines.append("Observations from satellite radar only; not a confirmed spill.")
    if site_url:
        lines.append(site_url)
    return title, "\n".join(lines)


def notify(entries: list[dict], dry_run: bool = False) -> int:
    cfg = pipeline_cfg().get("notify", {})
    topic = os.environ.get("NTFY_TOPIC", "")
    if not cfg.get("enabled") or os.environ.get("MM_NOTIFY") == "0":
        print("notify: disabled in config/v2/pipeline.json")
        return 0
    if not topic:
        print("notify: NTFY_TOPIC not set; skipping")
        return 0
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    token = os.environ.get("NTFY_TOKEN", "")
    site = os.environ.get("MM_SITE_URL") or None
    sent = 0
    for e in entries:
        if e.get("counts", {}).get("slicks", 0) < int(cfg.get("min_slicks", 1)):
            continue
        title, body = message_for(e, site)
        if dry_run:
            print(f"notify (dry run): {title}")
            continue
        import requests

        h = {"Title": title, "Tags": "satellite"}
        if token:
            h["Authorization"] = f"Bearer {token}"
        r = requests.post(f"{server}/{topic}", data=body.encode("utf-8"), headers=h, timeout=20)
        print(f"notify: pass {e['pass_id']} -> HTTP {r.status_code}")
        sent += r.ok
    return sent
