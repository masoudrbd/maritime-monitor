"""Notification dispatchers: ntfy.sh (primary), Telegram Bot (optional), SMTP email (optional)."""

from __future__ import annotations

import os
import smtplib
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import requests


def send_ntfy(
    title: str,
    message: str,
    image_path: Path | None = None,
    click_url: str | None = None,
    priority: str = "default",
    tags: str = "satellite,ocean",
) -> dict[str, Any]:
    topic = (os.getenv("NTFY_TOPIC") or "").strip()
    if not topic:
        return {"channel": "ntfy", "status": "skipped", "reason": "NTFY_TOPIC not set"}

    server = (os.getenv("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    token = (os.getenv("NTFY_TOKEN") or "").strip()

    headers: dict[str, str] = {
        "Title": title,
        "Priority": priority,
        "Tags": tags,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if click_url:
        headers["Click"] = click_url

    # ntfy supports PUT/POST binary image attachment with X-Message header or Filename
    if image_path and image_path.exists():
        url = f"{server}/{topic}"
        headers["Filename"] = image_path.name
        # Put short summary in X-Message; if multiline, send text first then image or put compact summary
        headers["X-Message"] = message.replace("\n", " | ")[:900]
        with open(image_path, "rb") as f:
            resp = requests.put(url, data=f.read(), headers=headers, timeout=30)
        resp.raise_for_status()
        return {"channel": "ntfy", "status": "sent_with_image", "http_status": resp.status_code}

    url = f"{server}/{topic}"
    resp = requests.post(url, data=message.encode("utf-8"), headers=headers, timeout=20)
    resp.raise_for_status()
    return {"channel": "ntfy", "status": "sent", "http_status": resp.status_code}


def send_telegram(
    message: str,
    image_path: Path | None = None,
) -> dict[str, Any]:
    bot_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not (bot_token and chat_id):
        return {"channel": "telegram", "status": "skipped", "reason": "TELEGRAM_BOT_TOKEN/CHAT_ID not set"}

    base = f"https://api.telegram.org/bot{bot_token}"
    if image_path and image_path.exists():
        with open(image_path, "rb") as f:
            resp = requests.post(
                f"{base}/sendPhoto",
                data={"chat_id": chat_id, "caption": message[:1024]},
                files={"photo": (image_path.name, f, "image/png")},
                timeout=30,
            )
        resp.raise_for_status()
        return {"channel": "telegram", "status": "sent_with_image", "http_status": resp.status_code}

    resp = requests.post(
        f"{base}/sendMessage",
        json={"chat_id": chat_id, "text": message[:4096]},
        timeout=20,
    )
    resp.raise_for_status()
    return {"channel": "telegram", "status": "sent", "http_status": resp.status_code}


def send_email_smtp(
    subject: str,
    body: str,
    image_path: Path | None = None,
) -> dict[str, Any]:
    host = (os.getenv("SMTP_HOST") or "").strip()
    user = (os.getenv("SMTP_USER") or "").strip()
    password = (os.getenv("SMTP_PASS") or "").strip()
    to_addr = (os.getenv("ALERT_EMAIL_TO") or "").strip()
    from_addr = (os.getenv("ALERT_EMAIL_FROM") or user).strip()
    port = int((os.getenv("SMTP_PORT") or "587").strip())

    if not (host and user and password and to_addr):
        return {"channel": "smtp", "status": "skipped", "reason": "SMTP credentials/recipient not set"}

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(body)

    if image_path and image_path.exists():
        msg.add_attachment(
            image_path.read_bytes(),
            maintype="image",
            subtype="png",
            filename=image_path.name,
        )

    with smtplib.SMTP(host, port, timeout=30) as server:
        server.starttls()
        server.login(user, password)
        server.send_message(msg)

    return {"channel": "smtp", "status": "sent"}


def dispatch_alerts(
    title: str,
    message: str,
    image_path: Path | None = None,
    click_url: str | None = None,
    high_priority: bool = False,
) -> list[dict[str, Any]]:
    """Send notifications across configured channels without letting one channel break others."""
    results: list[dict[str, Any]] = []
    priority = "high" if high_priority else "default"
    tags = "warning,ocean,satellite" if high_priority else "satellite,ocean"

    for fn in (
        lambda: send_ntfy(title, message, image_path=image_path, click_url=click_url, priority=priority, tags=tags),
        lambda: send_telegram(f"{title}\n\n{message}", image_path=image_path),
        lambda: send_email_smtp(title, message, image_path=image_path),
    ):
        try:
            results.append(fn())
        except Exception as exc:
            results.append({"status": "error", "error": f"{type(exc).__name__}: {exc}"})
    return results
