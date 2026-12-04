"""Alerts for newly published passes: mobile push (ntfy) and an email digest to subscribers.

Flow (see .github/workflows/pipeline_v2.yml, job "alerts", runs after a successful production deploy):
  1. before the deploy:  alerts fetch-index --out index_before.json   (the published data/index.json)
  2. after the deploy:   alerts run --before index_before.json        (fetches the published index again)
  3. NEW passes = pass_ids present after but not before. A re-processed pass (e.g. the ERA5 re-run of a
     radar-only pass) has the same pass_id, so it is never "new" and never alerts a second time.
  4. New passes with fewer than min_candidates slick candidates are skipped (logged, never alerted).
  5. Every channel works from the sent-log (state/v2/alerts_sent.json, committed back by the workflow), so a
     pass is announced at most once per channel, a failed send is retried on the next run, and an email that
     was deferred (rate limit) goes into the next digest.

Channels
  ntfy   one notification per pass (max ntfy.max_per_run, then one summary), public topic from secret NTFY_TOPIC.
  email  ONE digest email per run (email.max_per_run, default 1) through a provider adapter. Buttondown is
         implemented (secret BUTTONDOWN_API_KEY); Brevo is a stub. Off until the key exists.

Wording is observation-only: "oil-slick candidates (observations, not confirmed)".
Secrets are read from the environment and are never printed or logged.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .settings import PRODUCT, ROME, STATE_DIR, parse_utc, pipeline_cfg, utc_now_iso

SENT_LOG = STATE_DIR / "alerts_sent.json"
DEFAULT_SITE = "https://masoudbanafsheh.com/wp-content/maritime-monitor/"
DISCLAIMER = "Observations from satellite radar, not confirmed."


# ----------------------------------------------------------------------------- index / new passes

def fetch_index(site_url: str, retries: int = 3, wait_s: float = 10.0, http=None) -> dict:
    """Published data/index.json (cache-busted: the host's edge cache may hold an older copy)."""
    import requests

    http = http or requests
    url = site_url.rstrip("/") + "/data/index.json"
    last = None
    for i in range(retries):
        try:
            r = http.get(url, params={"t": int(time.time())}, headers={"Cache-Control": "no-cache"}, timeout=30)
            r.raise_for_status()
            idx = json.loads(r.text)
            if isinstance(idx.get("passes"), list):
                return idx
            last = ValueError("index has no passes list")
        except Exception as e:  # noqa: BLE001
            last = e
        if i + 1 < retries:
            time.sleep(wait_s)
    raise RuntimeError(f"could not read the published index: {type(last).__name__}: {last}")


def new_passes(before: dict, after: dict) -> list[dict]:
    """Entries in `after` whose pass_id is not in `before`, oldest first."""
    seen = {p["pass_id"] for p in before.get("passes", [])}
    out = [p for p in after.get("passes", []) if p["pass_id"] not in seen]
    return sorted(out, key=lambda p: p.get("date_utc", ""))


def is_preliminary(entry: dict) -> bool:
    ms = str(entry.get("model_src") or "")
    return ms.startswith("radar_only") or "pending" in ms


def _fmt_dt(date_utc: str) -> tuple[str, str, str]:
    """('5 Dec 2026', '02:14 UTC', '03:14 Rome time')"""
    t = parse_utc(date_utc)
    r = t.astimezone(ROME)
    return f"{t.day} {t.strftime('%b %Y')}", t.strftime("%H:%M UTC"), r.strftime("%H:%M") + " Rome time"


def track_label(a: dict) -> str:
    d = str(a.get("direction") or "").lower()
    d = {"asc": "ascending", "des": "descending"}.get(d[:3], d)
    plat = a.get("platform") or "Sentinel-1"
    plat = "Sentinel-1" + (plat[-1] if plat.startswith("S1") and len(plat) == 3 else "")
    return f"{plat} track R{int(a['orbit']):03d} {d}".strip()


def to_alert(entry: dict) -> dict:
    """The small record kept in the sent-log (everything a message needs)."""
    return {
        "pass_id": entry["pass_id"],
        "date_utc": entry["date_utc"],
        "platform": entry.get("platform"),
        "orbit": entry.get("relative_orbit"),
        "direction": entry.get("orbit_direction"),
        "candidates": int((entry.get("counts") or {}).get("slicks", 0)),
        "preliminary": is_preliminary(entry),
    }


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def deep_link(site_url: str, pass_id: str) -> str:
    """The viewer opens the pass named in the URL hash (#<pass_id>)."""
    return site_url.rstrip("/") + "/#" + pass_id


def short_title(a: dict) -> str:
    day, _, _ = _fmt_dt(a["date_utc"])
    n = a["candidates"]
    prefix = "Preliminary: " if a["preliminary"] else ""
    return f"{prefix}New Sentinel-1 pass {day}: {_plural(n, 'oil-slick candidate')}"


def ntfy_message(a: dict, site_url: str) -> dict:
    day, utc, rome = _fmt_dt(a["date_utc"])
    lines = [
        f"{track_label(a)}, {day} {utc} ({rome}).",
        f"{_plural(a['candidates'], 'oil-slick candidate')} (observations, not confirmed).",
    ]
    if a["preliminary"]:
        lines.append("Preliminary: the wind model (ERA5) is not available yet. The result is re-checked later and may change.")
    return {"title": short_title(a), "message": "\n".join(lines), "click": deep_link(site_url, a["pass_id"])}


def email_message(alerts: list[dict], site_url: str) -> tuple[str, str]:
    """One digest for all new passes of this run (Markdown)."""
    if len(alerts) == 1:
        subject = short_title(alerts[0])
    else:
        day = _fmt_dt(alerts[-1]["date_utc"])[0]
        subject = f"{PRODUCT}: {len(alerts)} new Sentinel-1 passes, latest {day}"
    parts = [f"New Sentinel-1 radar passes were added to the {PRODUCT} map.\n"]
    for a in alerts:
        day, utc, rome = _fmt_dt(a["date_utc"])
        tag = " **(preliminary)**" if a["preliminary"] else ""
        parts.append(
            f"- **{day}**, {track_label(a)}, {utc} ({rome}): "
            f"{_plural(a['candidates'], 'oil-slick candidate')}{tag}. "
            f"[Open this pass]({deep_link(site_url, a['pass_id'])})"
        )
    if any(a["preliminary"] for a in alerts):
        parts.append("\nPreliminary means the wind model (ERA5) is not available yet. The pass is re-checked "
                     "automatically a few days later and the numbers may change; you will not get a second email for it.")
    parts.append(f"\n{DISCLAIMER} Candidates are automatic detections and can include natural look-alikes.")
    parts.append(f"\n[Open the map]({site_url})")
    return subject, "\n".join(parts)


# ----------------------------------------------------------------------------- sent-log

def load_log(path: Path = SENT_LOG) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"version": 1, "passes": {}, "email_last_sent_utc": None}


def save_log(log: dict, path: Path = SENT_LOG) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    log["updated_utc"] = utc_now_iso()
    log["passes"] = dict(sorted(log["passes"].items()))
    path.write_text(json.dumps(log, indent=1) + "\n")


def register(log: dict, entries: list[dict], cfg: dict) -> list[str]:
    """Add the new passes to the log. Returns pass_ids skipped (too few candidates)."""
    skipped = []
    for e in entries:
        pid = e["pass_id"]
        if pid in log["passes"]:
            continue  # already announced / skipped once; never again
        a = to_alert(e)
        floor = int(cfg.get("min_candidates_preliminary" if a["preliminary"] else "min_candidates", 1))
        rec = {**a, "registered_utc": utc_now_iso(), "ntfy": None, "email": None, "skipped": None}
        if a["candidates"] < max(floor, 1):
            rec["skipped"] = "below_min_candidates"
            skipped.append(pid)
        log["passes"][pid] = rec
    return skipped


def pending(log: dict, channel: str, max_age_hours: float, now: datetime) -> list[dict]:
    """Registered passes this channel has not sent yet (newest registrations expire after max_age_hours)."""
    out = []
    for rec in log["passes"].values():
        if rec.get("skipped") or rec.get(channel):
            continue
        age = now - parse_utc(rec["registered_utc"])
        if age > timedelta(hours=max_age_hours):
            rec[channel] = "expired"
            continue
        out.append(rec)
    return sorted(out, key=lambda r: r["date_utc"])


# ----------------------------------------------------------------------------- channels

def send_ntfy(msgs: list[dict], http=None, env=None, cfg: dict | None = None) -> list[bool]:
    """Publish with ntfy's JSON API (UTF-8 safe). Topic from NTFY_TOPIC; never printed."""
    import requests

    http = http or requests
    env = os.environ if env is None else env
    cfg = cfg or {}
    topic = env.get("NTFY_TOPIC", "").strip()
    server = (env.get("NTFY_SERVER") or cfg.get("server") or "https://ntfy.sh").rstrip("/")
    token = env.get("NTFY_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    ok = []
    for m in msgs:
        body = {
            "topic": topic,
            "title": m["title"],
            "message": m["message"],
            "click": m["click"],
            "tags": list(cfg.get("tags", ["satellite", "ocean"])),
            "priority": int(cfg.get("priority", 3)),
            "actions": [{"action": "view", "label": "Open map", "url": m["click"]}],
        }
        try:
            r = http.post(server, json=body, headers=headers, timeout=20)
            good = 200 <= r.status_code < 300
            print(f"alerts: ntfy -> HTTP {r.status_code}")
        except Exception as e:  # noqa: BLE001
            good = False
            print(f"alerts: ntfy failed: {type(e).__name__}")
        ok.append(good)
    return ok


class EmailProvider:
    name = "base"

    def available(self, env) -> bool:
        raise NotImplementedError

    def send_digest(self, subject: str, body_md: str, status: str, http=None, env=None) -> bool:
        raise NotImplementedError


class Buttondown(EmailProvider):
    """https://docs.buttondown.com/api-emails-create  POST /v1/emails (API version 2026-04-01).

    status "about_to_send" queues it to all confirmed subscribers; "draft" only creates a draft to review
    in the Buttondown dashboard. X-Buttondown-Live-Dangerously is the one-time send confirmation per key.
    """
    name = "buttondown"
    url = "https://api.buttondown.com/v1/emails"

    def available(self, env) -> bool:
        return bool(env.get("BUTTONDOWN_API_KEY", "").strip())

    def send_digest(self, subject, body_md, status="about_to_send", http=None, env=None) -> bool:
        import requests

        http = http or requests
        env = os.environ if env is None else env
        headers = {
            "Authorization": f"Token {env['BUTTONDOWN_API_KEY'].strip()}",
            "X-API-Version": "2026-04-01",
            "Content-Type": "application/json",
        }
        if status == "about_to_send":
            headers["X-Buttondown-Live-Dangerously"] = "true"
        body = "<!-- buttondown-editor-mode: plaintext -->" + body_md
        try:
            r = http.post(self.url, json={"subject": subject, "body": body, "status": status}, headers=headers, timeout=30)
        except Exception as e:  # noqa: BLE001
            print(f"alerts: buttondown failed: {type(e).__name__}")
            return False
        good = 200 <= r.status_code < 300
        detail = ""
        if not good:  # error codes only (e.g. email_not_confirmed, sending_requires_confirmation); no body echo
            try:
                detail = " " + str(r.json().get("code", ""))[:60]
            except Exception:  # noqa: BLE001
                pass
        print(f"alerts: buttondown -> HTTP {r.status_code}{detail}")
        return good


class Brevo(EmailProvider):
    """Alternative, not implemented. Free: 300 sends/day, 100k contacts, 'Sent with Brevo' footer.
    Flow: POST /v3/emailCampaigns (name, sender, subject, htmlContent, recipients.listIds) then
    POST /v3/emailCampaigns/{id}/sendNow (204). Header `api-key: $BREVO_API_KEY`. Signup form: Brevo hosted form."""
    name = "brevo"

    def available(self, env) -> bool:
        return False

    def send_digest(self, *a, **k) -> bool:
        raise NotImplementedError("Brevo adapter is a stub")


PROVIDERS = {"buttondown": Buttondown, "brevo": Brevo}


# ----------------------------------------------------------------------------- orchestration

def alerts_enabled(cfg: dict, env=None) -> bool:
    env = os.environ if env is None else env
    v = env.get("MM_ALERTS", "").strip()
    if v in ("0", "1"):
        return v == "1"
    return bool(cfg.get("enabled"))


def run_alerts(before: dict, after: dict, cfg: dict, log: dict, *, dry_run: bool = False, env=None, http=None,
               now: datetime | None = None, site_url: str | None = None) -> dict:
    """Register new passes, then send what each channel still owes. Mutates `log`. Returns a report."""
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    site = (site_url or env.get("MM_SITE_URL") or cfg.get("site_url") or DEFAULT_SITE).rstrip("/") + "/"
    rep = {"new": [], "skipped": [], "ntfy": [], "email": None, "notes": []}  # ntfy: list of messages
    entries = new_passes(before, after)
    rep["new"] = [e["pass_id"] for e in entries]
    if not alerts_enabled(cfg, env):
        # nothing is registered while off, so switching alerts on later does not announce old passes
        rep["notes"].append("alerts disabled (config alerts.enabled=false / MM_ALERTS); nothing registered or sent")
        return rep
    rep["skipped"] = register(log, entries, cfg)
    max_age = float(cfg.get("max_age_hours", 72))

    # ---- ntfy
    n_cfg = cfg.get("ntfy", {})
    if n_cfg.get("enabled", True):
        if not env.get("NTFY_TOPIC", "").strip():
            rep["notes"].append("ntfy: NTFY_TOPIC not set; skipped")
        else:
            todo = pending(log, "ntfy", max_age, now)
            cap = int(n_cfg.get("max_per_run", 5))
            batch, rest = todo[:cap], todo[cap:]
            msgs = [ntfy_message(a, site) for a in batch]
            if rest:  # keep the push feed short: one summary for the overflow
                msgs.append({"title": f"{len(rest)} more new Sentinel-1 passes",
                             "message": f"Open the map for the passes added to the {PRODUCT}. {DISCLAIMER}", "click": site})
            rep["ntfy"] = msgs
            if not dry_run and msgs:
                ok = send_ntfy(msgs, http=http, env=env, cfg=n_cfg)
                done = ok[: len(batch)] + ([ok[-1]] * len(rest) if rest else [])
                for rec, good in zip(batch + rest, done):
                    if good:
                        rec["ntfy"] = utc_now_iso()

    # ---- email digest (one per run)
    e_cfg = cfg.get("email", {})
    if e_cfg.get("enabled", True):
        prov = PROVIDERS.get(e_cfg.get("provider", "buttondown"))()
        if not prov.available(env):
            rep["notes"].append(f"email: {prov.name} key not set; skipped")
        else:
            todo = pending(log, "email", max_age, now)
            last = log.get("email_last_sent_utc")
            gap = timedelta(hours=float(e_cfg.get("min_hours_between", 20)))
            if not todo:
                pass
            elif last and now - parse_utc(last) < gap:
                rep["notes"].append(f"email: last digest {last}; {len(todo)} pass(es) wait for the next digest")
            else:
                subject, body = email_message(todo, site)
                rep["email"] = {"subject": subject, "body": body, "passes": [r["pass_id"] for r in todo]}
                if not dry_run:
                    if prov.send_digest(subject, body, e_cfg.get("status", "about_to_send"), http=http, env=env):
                        ts = utc_now_iso()
                        for r in todo:
                            r["email"] = ts
                        log["email_last_sent_utc"] = ts
    return rep


# ----------------------------------------------------------------------------- CLI

def _load(path: str) -> dict:
    return json.loads(Path(path).read_text())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="maritime_monitor.v2.alerts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("fetch-index", help="save the published data/index.json")
    p.add_argument("--out", required=True); p.add_argument("--site-url")
    p = sub.add_parser("run", help="alert for passes new in --after vs --before")
    p.add_argument("--before", required=True)
    p.add_argument("--after", help="index file; default = fetch the published index")
    p.add_argument("--log", default=str(SENT_LOG))
    p.add_argument("--dry-run", action="store_true", help="print what would go out; send nothing, write no log")
    p.add_argument("--force-enabled", action="store_true", help="(dry run) ignore the enabled switch and missing secrets")
    a = ap.parse_args(argv)
    cfg = pipeline_cfg().get("alerts", {})
    site = os.environ.get("MM_SITE_URL") or cfg.get("site_url") or DEFAULT_SITE

    if a.cmd == "fetch-index":
        idx = fetch_index(a.site_url or site)
        Path(a.out).write_text(json.dumps(idx, separators=(",", ":")))
        print(f"alerts: saved index with {len(idx['passes'])} passes")
        return 0

    before = _load(a.before)
    after = _load(a.after) if a.after else fetch_index(site)
    log = load_log(Path(a.log))
    env = dict(os.environ)
    if a.dry_run and a.force_enabled:
        env.update({"MM_ALERTS": "1", "NTFY_TOPIC": env.get("NTFY_TOPIC") or "dry-run-topic",
                    "BUTTONDOWN_API_KEY": env.get("BUTTONDOWN_API_KEY") or "dry-run"})
    rep = run_alerts(before, after, cfg, log, dry_run=a.dry_run, env=env)
    print(f"alerts: {len(rep['new'])} new pass(es): {', '.join(rep['new']) or '-'}")
    for pid in rep["skipped"]:
        print(f"alerts: skipped {pid} (below min candidates)")
    for n in rep["notes"]:
        print(f"alerts: {n}")
    if a.dry_run:
        for m in rep["ntfy"]:
            print(f"--- ntfy would send\ntitle: {m['title']}\nclick: {m['click']}\n{m['message']}")
        if rep["email"]:
            print(f"email would send: {rep['email']['subject']}\n{rep['email']['body']}")
    else:
        save_log(log, Path(a.log))
    return 0


if __name__ == "__main__":
    sys.exit(main())
