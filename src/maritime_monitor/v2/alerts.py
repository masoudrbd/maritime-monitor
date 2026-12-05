"""Alerts for newly published passes: mobile push (ntfy) and an email digest to subscribers.

A pass is announced only when at least one slick candidate is large enough for a subscriber tier
(All >= 25 km2, Medium >= 50, Large >= 75; gated on the largest candidate's area). New passes are the set
difference of the published index.json before vs after a deploy. Radar-only (ERA5-pending) passes use the
same area bars, are labelled preliminary, and are never announced again after the ERA5 re-run (same pass_id).

Channels
  ntfy   one notification per pass per qualifying tier, on public topics {NTFY_TOPIC}-{tier}.
  email  one digest per qualifying tier through a provider adapter. Brevo (default): one contact list per tier,
         one campaign per tier per run; a contact on several tier lists gets only the lowest-bar digest.
         Buttondown (alternative): tag-filtered, or one Medium digest to the whole list without the tagging add-on.
         On when alerts.email.enabled is true (repo variable MM_EMAIL_ALERTS=1/0 overrides it)
         and the provider key exists (BREVO_API_KEY). A provider HTTP 403 is logged and does not fail the run.
         At least 20 hours between email runs.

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
DEFAULT_TIERS = (
    {"id": "all", "label": "All", "min_area_km2": 25, "tag": "mem-all"},
    {"id": "medium", "label": "Medium and large", "min_area_km2": 50, "tag": "mem-medium"},
    {"id": "large", "label": "Large", "min_area_km2": 75, "tag": "mem-large"},
)
TIER_ORDER = ("all", "medium", "large")  # lowest bar first


# ----------------------------------------------------------------------------- index / areas / tiers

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


def tiers_cfg(cfg: dict) -> list[dict]:
    rows = list(cfg.get("tiers") or DEFAULT_TIERS)
    return sorted(rows, key=lambda t: (float(t["min_area_km2"]), TIER_ORDER.index(t["id"]) if t["id"] in TIER_ORDER else 99))


def tier_by_id(cfg: dict, tid: str) -> dict:
    for t in tiers_cfg(cfg):
        if t["id"] == tid:
            return t
    raise KeyError(tid)


def area_bar(tier: dict, preliminary: bool, cfg: dict) -> float:
    factor = float(cfg.get("preliminary_area_factor", 1.0) or 1.0) if preliminary else 1.0
    return float(tier["min_area_km2"]) * factor


def load_areas(entry: dict, data_dir: Path | None = None, site_url: str | None = None, http=None) -> list[float]:
    """Candidate areas (km²) for a pass: precomputed list, a local geojson, or the published file."""
    if entry.get("areas_km2") is not None:
        return [float(x) for x in entry["areas_km2"]]
    pid = entry["pass_id"]
    rel = (entry.get("files") or {}).get("slicks") or f"{pid}/slicks_attributed.geojson"
    candidates = []
    if data_dir:
        candidates.append(Path(data_dir) / rel)
        candidates.append(Path(data_dir) / pid / "slicks_attributed.geojson")
    for path in candidates:
        if path.is_file():
            return _areas_from_geojson(json.loads(path.read_text()))
    if site_url:
        import requests

        http = http or requests
        url = site_url.rstrip("/") + "/data/" + rel
        r = http.get(url, timeout=30)
        r.raise_for_status()
        return _areas_from_geojson(json.loads(r.text))
    return []


def _areas_from_geojson(gj: dict) -> list[float]:
    out = []
    for f in gj.get("features") or []:
        v = (f.get("properties") or {}).get("area_km2")
        if v is not None:
            out.append(float(v))
    return out


def qualifying_tiers(largest: float, total: float, preliminary: bool, cfg: dict) -> list[str]:
    min_total = float(cfg.get("min_total_area_km2") or 0)
    if min_total and total < min_total:
        return []
    return [t["id"] for t in tiers_cfg(cfg) if largest >= area_bar(t, preliminary, cfg)]


def n_at_least(areas: list[float], km2: float) -> int:
    return sum(1 for a in areas if a >= km2)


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


def to_alert(entry: dict, areas: list[float], cfg: dict) -> dict:
    prelim = is_preliminary(entry)
    largest = max(areas) if areas else 0.0
    total = sum(areas)
    q = qualifying_tiers(largest, total, prelim, cfg)
    return {
        "pass_id": entry["pass_id"],
        "date_utc": entry["date_utc"],
        "platform": entry.get("platform"),
        "orbit": entry.get("relative_orbit"),
        "direction": entry.get("orbit_direction"),
        "candidates": int((entry.get("counts") or {}).get("slicks", len(areas))),
        "largest_km2": round(largest, 1),
        "total_km2": round(total, 1),
        "preliminary": prelim,
        "tiers": q,
        "n_by_tier": {t["id"]: n_at_least(areas, area_bar(t, prelim, cfg)) for t in tiers_cfg(cfg)},
    }


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _fmt_km2(v: float) -> str:
    return f"{v:.0f}" if float(v).is_integer() or abs(v - round(v)) < 0.05 else f"{v:.1f}"


def deep_link(site_url: str, pass_id: str) -> str:
    """The viewer opens the pass named in the URL hash (#<pass_id>)."""
    return site_url.rstrip("/") + "/#" + pass_id


def ntfy_topic(base: str, tier_id: str) -> str:
    return f"{base.rstrip('-')}-{tier_id}"


def short_title(a: dict, tier: dict) -> str:
    day, _, _ = _fmt_dt(a["date_utc"])
    n = a["n_by_tier"][tier["id"]]
    prefix = "Preliminary: " if a["preliminary"] else ""
    return f"{prefix}New Sentinel-1 pass {day}: {_plural(n, 'oil-slick candidate')} ≥ {_fmt_km2(tier['min_area_km2'])} km²"


def ntfy_message(a: dict, site_url: str, tier: dict) -> dict:
    day, utc, rome = _fmt_dt(a["date_utc"])
    n = a["n_by_tier"][tier["id"]]
    bar = _fmt_km2(tier["min_area_km2"])
    lines = [
        f"{track_label(a)}, {day} {utc} ({rome}).",
        f"{_plural(n, 'oil-slick candidate')} of at least {bar} km² "
        f"(largest {_fmt_km2(a['largest_km2'])} km²; observations, not confirmed).",
    ]
    if a["preliminary"]:
        lines.append("Preliminary: the wind model (ERA5) is not available yet. The result is re-checked later and may change.")
    return {"title": short_title(a, tier), "message": "\n".join(lines), "click": deep_link(site_url, a["pass_id"]),
            "tier": tier["id"]}


TEST_NTFY_PREFIX = "TEST – "
TEST_EMAIL_PREFIX = "[TEST] "


def prefix_test_title(title: str) -> str:
    return title if str(title).startswith(TEST_NTFY_PREFIX) else TEST_NTFY_PREFIX + str(title)


def prefix_test_subject(subject: str) -> str:
    return subject if str(subject).startswith(TEST_EMAIL_PREFIX) else TEST_EMAIL_PREFIX + str(subject)


def transactional_payload(to: str, subject: str, text: str, html: str,
                          sender_email: str, sender_name: str) -> dict:
    """One Brevo transactional message. No list and no campaign fields, by construction."""
    addr = (to or "").strip()
    if not addr or any(c in addr for c in " ,;"):
        raise ValueError("rehearsal email needs exactly one address")
    body = {
        "sender": {"name": sender_name, "email": sender_email},
        "to": [{"email": addr}],
        "subject": prefix_test_subject(subject),
        "textContent": text,
        "htmlContent": html,
    }
    if "listIds" in body or "emailCampaigns" in json.dumps(body):
        raise RuntimeError("rehearsal email must not target a list or a campaign")
    return body


def email_message(alerts: list[dict], site_url: str, tier: dict) -> tuple[str, str]:
    """One digest for one tier (Markdown). Lists only candidates at or above that tier's bar."""
    bar = _fmt_km2(tier["min_area_km2"])
    if len(alerts) == 1:
        subject = short_title(alerts[0], tier)
    else:
        day = _fmt_dt(alerts[-1]["date_utc"])[0]
        subject = f"{PRODUCT}: {len(alerts)} new Sentinel-1 passes with candidates ≥ {bar} km², latest {day}"
    parts = [
        f"New Sentinel-1 radar passes were added to the {PRODUCT} map, each with at least one "
        f"oil-slick candidate of {bar} km² or more.\n"
    ]
    for a in alerts:
        day, utc, rome = _fmt_dt(a["date_utc"])
        tag = " **(preliminary)**" if a["preliminary"] else ""
        n = a["n_by_tier"][tier["id"]]
        parts.append(
            f"- **{day}**, {track_label(a)}, {utc} ({rome}): "
            f"{_plural(n, 'candidate')} ≥ {bar} km² (largest {_fmt_km2(a['largest_km2'])} km²){tag}. "
            f"[Open this pass]({deep_link(site_url, a['pass_id'])})"
        )
    if any(a["preliminary"] for a in alerts):
        parts.append("\nPreliminary means the wind model (ERA5) is not available yet. The pass is re-checked "
                     "automatically a few days later and the numbers may change; you will not get a second email for it.")
    parts.append(f"\n{DISCLAIMER} Candidates are automatic detections and can include natural look-alikes.")
    parts.append(f"\n[Open the map]({site_url})")
    return subject, "\n".join(parts)



def md_to_html(md: str) -> str:
    """Tiny Markdown subset used by email_message: paragraphs, "- " lists, **bold**, [text](url)."""
    import html as _h
    import re

    def inline(t: str) -> str:
        t = _h.escape(t, quote=False)
        t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
        return re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", r'<a href="\2">\1</a>', t)

    out, items = [], []
    for line in md.splitlines() + [""]:
        if line.startswith("- "):
            items.append(f"<li>{inline(line[2:])}</li>")
            continue
        if items:
            out.append("<ul>" + "".join(items) + "</ul>")
            items = []
        if line.strip():
            out.append(f"<p>{inline(line.strip())}</p>")
    return "\n".join(out)


def email_html(alerts: list[dict], site_url: str, tier: dict) -> str:
    """HTML campaign body for Brevo (Brevo requires an unsubscribe link: {{ unsubscribe }})."""
    _, body = email_message(alerts, site_url, tier)
    return ("<html><body style=\"font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#222\">"
            + md_to_html(body)
            + '<p style="font-size:12px;color:#666">You receive this because you subscribed to the '
              f"{PRODUCT} alerts. <a href=\"{{{{ unsubscribe }}}}\">Unsubscribe</a></p></body></html>")


# ----------------------------------------------------------------------------- sent-log

def load_log(path: Path = SENT_LOG) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"version": 2, "passes": {}, "email_last_sent_utc": None}


def save_log(log: dict, path: Path = SENT_LOG) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    log["version"] = 2
    log["updated_utc"] = utc_now_iso()
    log["passes"] = dict(sorted(log["passes"].items()))
    path.write_text(json.dumps(log, indent=1) + "\n")


def _chan_map(rec: dict, channel: str) -> dict:
    """Normalise legacy (v1: timestamp or None) and v2 ({tier: ts}) channel fields."""
    raw = rec.get(channel)
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    # v1: a single timestamp meant "sent on every channel"
    return {tid: raw for tid in TIER_ORDER} if raw not in ("expired",) else {}


def register(log: dict, entries: list[dict], cfg: dict, areas_of: dict[str, list[float]]) -> list[str]:
    """Add the new passes to the log. Returns pass_ids skipped (below the lowest area bar)."""
    skipped = []
    for e in entries:
        pid = e["pass_id"]
        if pid in log["passes"]:
            continue  # already announced / skipped once; never again
        a = to_alert(e, areas_of.get(pid, []), cfg)
        rec = {**a, "registered_utc": utc_now_iso(), "ntfy": {}, "email": {}, "skipped": None}
        if not a["tiers"]:
            rec["skipped"] = "below_min_area"
            skipped.append(pid)
        log["passes"][pid] = rec
    return skipped


def pending(log: dict, channel: str, tier_id: str, max_age_hours: float, now: datetime) -> list[dict]:
    """Registered, unskipped passes this channel has not yet sent for `tier_id`."""
    out = []
    for rec in log["passes"].values():
        if rec.get("skipped") or tier_id not in (rec.get("tiers") or []):
            continue
        sent = _chan_map(rec, channel)
        rec[channel] = sent  # upgrade in place
        if sent.get(tier_id):
            continue
        age = now - parse_utc(rec["registered_utc"])
        if age > timedelta(hours=max_age_hours):
            sent[tier_id] = "expired"
            continue
        out.append(rec)
    return sorted(out, key=lambda r: r["date_utc"])


# ----------------------------------------------------------------------------- channels

def send_ntfy(msgs: list[dict], http=None, env=None, cfg: dict | None = None) -> list[bool]:
    """Publish with ntfy's JSON API (UTF-8 safe). Each message must include 'topic'. Topic values are never printed."""
    import requests

    http = http or requests
    env = os.environ if env is None else env
    cfg = cfg or {}
    default_topic = env.get("NTFY_TOPIC", "").strip()
    server = (env.get("NTFY_SERVER") or cfg.get("server") or "https://ntfy.sh").rstrip("/")
    token = env.get("NTFY_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    ok = []
    for m in msgs:
        body = {
            "topic": m.get("topic") or default_topic,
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
            print(f"alerts: ntfy {m.get('tier') or ''} -> HTTP {r.status_code}".strip())
        except Exception as e:  # noqa: BLE001
            good = False
            print(f"alerts: ntfy failed: {type(e).__name__}")
        ok.append(good)
    return ok


class EmailProvider:
    """Adapter interface. prepare() resolves provider-side audiences once per run; send_tier() sends one digest."""
    name = "base"
    whole_list_fallback = False  # True: if prepare() fails, send one default-tier digest to the whole list

    def available(self, env) -> bool:
        raise NotImplementedError

    def prepare(self, tiers: list[dict], cfg: dict, http=None, env=None) -> dict | None:
        """Per-run context (e.g. tag/list ids per tier) or None if per-tier sending is not possible."""
        return None

    def send_tier(self, tier: dict, subject: str, body_md: str, html: str, cfg: dict, ctx: dict | None,
                  exclude: list[str], http=None, env=None) -> bool:
        raise NotImplementedError


class Brevo(EmailProvider):
    """Brevo (free: 300 sends/day, 100k contacts, "Sent with Brevo" footer). One contact list per tier
    ("MEM all" / "MEM medium" / "MEM large"); one campaign per tier per run:
      POST /v3/emailCampaigns  (recipients.listIds = this tier's list, exclusionListIds = lower tiers that also
                                send this run, so a contact on several lists gets one email)
      POST /v3/emailCampaigns/{id}/sendNow  (204)
    List ids come from config (alerts.email.brevo.list_ids) or are found/auto-created by name in a folder.
    Sender must be a verified Brevo sender (BREVO_SENDER_EMAIL / alerts.email.brevo.sender_email).
    Sign-up and double opt-in are handled by a Brevo hosted form (multi-list block), no backend needed.
    """
    name = "brevo"
    base = "https://api.brevo.com/v3"

    def available(self, env) -> bool:
        return bool(env.get("BREVO_API_KEY", "").strip())

    def _h(self, env) -> dict:
        return {"api-key": env["BREVO_API_KEY"].strip(), "accept": "application/json", "content-type": "application/json"}

    def _get_all(self, path: str, key: str, http, env) -> list[dict] | None:
        out, offset = [], 0
        while True:
            try:
                r = http.get(f"{self.base}{path}", params={"limit": 50, "offset": offset}, headers=self._h(env), timeout=30)
            except Exception as e:  # noqa: BLE001
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status == 403:
                    print(f"alerts: brevo GET {path} -> HTTP 403; email skipped, continuing")
                else:
                    print(f"alerts: brevo GET {path} failed: {type(e).__name__}")
                return None
            if r.status_code == 403:
                print(f"alerts: brevo GET {path} -> HTTP 403; email skipped, continuing")
                return None
            if not (200 <= r.status_code < 300):
                print(f"alerts: brevo GET {path} -> HTTP {r.status_code}")
                return None
            rows = (r.json() or {}).get(key) or []
            out.extend(rows)
            if len(rows) < 50:
                return out
            offset += 50

    def _create(self, path: str, body: dict, http, env) -> int | None:
        try:
            r = http.post(f"{self.base}{path}", json=body, headers=self._h(env), timeout=30)
        except Exception as e:  # noqa: BLE001
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status == 403:
                print(f"alerts: brevo POST {path} -> HTTP 403; email skipped, continuing")
            else:
                print(f"alerts: brevo POST {path} failed: {type(e).__name__}")
            return None
        if r.status_code == 403:
            print(f"alerts: brevo POST {path} -> HTTP 403; email skipped, continuing")
            return None
        if not (200 <= r.status_code < 300):
            code = ""
            try:
                code = " " + str((r.json() or {}).get("code", ""))[:60]
            except Exception:  # noqa: BLE001
                pass
            print(f"alerts: brevo POST {path} -> HTTP {r.status_code}{code}")
            return None
        try:
            return int((r.json() or {}).get("id"))
        except Exception:  # noqa: BLE001
            return None

    def ensure_lists(self, tiers: list[dict], bcfg: dict, http, env, create: bool = True) -> dict[str, int] | None:
        """tier id -> list id. Config ids win; then match by list name; then create (in the named folder)."""
        want = {t["id"]: (bcfg.get("list_ids") or {}).get(t["id"]) for t in tiers}
        names = {t["id"]: t.get("brevo_list") or f"MEM {t['id']}" for t in tiers}
        missing = [tid for tid, v in want.items() if not v]
        if missing:
            lists = self._get_all("/contacts/lists", "lists", http, env)
            if lists is None:
                return None
            by_name = {str(x.get("name")).strip().lower(): int(x["id"]) for x in lists if x.get("id") is not None}
            for tid in missing:
                hit = by_name.get(names[tid].lower())
                if hit:
                    want[tid] = hit
            missing = [tid for tid, v in want.items() if not v]
        if missing:
            if not create:
                print("alerts: brevo lists missing: " + ", ".join(names[t] for t in missing))
                return None
            fname = bcfg.get("folder_name") or PRODUCT
            folders = self._get_all("/contacts/folders", "folders", http, env)
            if folders is None:
                return None
            fid = next((int(f["id"]) for f in folders if str(f.get("name")).strip().lower() == fname.lower()), None)
            if fid is None:
                fid = self._create("/contacts/folders", {"name": fname}, http, env)
                if fid is None:
                    return None
            for tid in missing:
                lid = self._create("/contacts/lists", {"name": names[tid], "folderId": fid}, http, env)
                if lid is None:
                    return None
                want[tid] = lid
                print(f"alerts: brevo list created: {names[tid]}")
        return {tid: int(v) for tid, v in want.items()}

    def prepare(self, tiers, cfg, http=None, env=None):
        import requests

        http = http or requests
        env = os.environ if env is None else env
        bcfg = (cfg.get("email") or {}).get("brevo") or {}
        sender = (env.get("BREVO_SENDER_EMAIL") or bcfg.get("sender_email") or "").strip()
        if not sender:
            print("alerts: brevo sender address not set (BREVO_SENDER_EMAIL); skipping email")
            return None
        lists = self.ensure_lists(tiers, bcfg, http, env)
        if not lists:
            return None
        return {"lists": lists, "sender": sender, "sender_name": bcfg.get("sender_name") or PRODUCT}

    def send_tier(self, tier, subject, body_md, html, cfg, ctx, exclude, http=None, env=None) -> bool:
        import requests

        http = http or requests
        env = os.environ if env is None else env
        lists = ctx["lists"]
        body = {
            "name": f"MEM {tier['id']} {utc_now_iso()}",
            "subject": subject,
            "sender": {"name": ctx["sender_name"], "email": ctx["sender"]},
            "htmlContent": html,
            "recipients": {"listIds": [lists[tier["id"]]]},
        }
        excl = [lists[t] for t in exclude if t in lists]
        if excl:
            body["recipients"]["exclusionListIds"] = excl
        cid = self._create("/emailCampaigns", body, http, env)
        if cid is None:
            return False
        try:
            r = http.post(f"{self.base}/emailCampaigns/{cid}/sendNow", headers=self._h(env), timeout=30)
        except Exception as e:  # noqa: BLE001
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status == 403:
                print("alerts: brevo sendNow -> HTTP 403; email skipped, continuing")
            else:
                print(f"alerts: brevo sendNow failed: {type(e).__name__}")
            r = None
        good = r is not None and 200 <= r.status_code < 300
        if r is not None:
            extra = "; email skipped, continuing" if r.status_code == 403 else ""
            print(f"alerts: brevo sendNow [{tier['id']}] -> HTTP {r.status_code}{extra}")
        if not good:  # do not leave a draft behind; the next run retries
            try:
                http.delete(f"{self.base}/emailCampaigns/{cid}", headers=self._h(env), timeout=30)
            except Exception:  # noqa: BLE001
                pass
        return good

    def send_transactional(self, payload: dict, http=None, env=None) -> bool:
        """POST /smtp/email to one address. Refuses a payload that names a list or a campaign."""
        import requests

        http = http or requests
        env = os.environ if env is None else env
        if "listIds" in payload or len(payload.get("to") or []) != 1:
            print("alerts: rehearsal email refused (not a single recipient)")
            return False
        try:
            r = http.post(f"{self.base}/smtp/email", json=payload, headers=self._h(env), timeout=30)
        except Exception as e:  # noqa: BLE001
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status == 403:
                print("alerts: brevo transactional -> HTTP 403; email skipped, continuing")
            else:
                print(f"alerts: brevo transactional failed: {type(e).__name__}")
            return False
        extra = "; email skipped, continuing" if r.status_code == 403 else ""
        print(f"alerts: brevo transactional -> HTTP {r.status_code}{extra}")
        return 200 <= r.status_code < 300


class Buttondown(EmailProvider):
    """Alternative provider (not the default). https://docs.buttondown.com/api-emails-create
    POST /v1/emails (API version 2026-04-01). Tag-filtered sends need the paid Tagging add-on; without it
    one default-tier digest goes to the whole list (whole_list_fallback)."""
    name = "buttondown"
    whole_list_fallback = True
    url = "https://api.buttondown.com/v1/emails"
    tags_url = "https://api.buttondown.com/v1/tags"

    def available(self, env) -> bool:
        return bool(env.get("BUTTONDOWN_API_KEY", "").strip())

    def _headers(self, env, sending: bool = False) -> dict:
        h = {
            "Authorization": f"Token {env['BUTTONDOWN_API_KEY'].strip()}",
            "X-API-Version": "2026-04-01",
            "Content-Type": "application/json",
        }
        if sending:
            h["X-Buttondown-Live-Dangerously"] = "true"
        return h

    def tag_map(self, http=None, env=None) -> dict[str, str] | None:
        import requests

        http = http or requests
        env = os.environ if env is None else env
        try:
            r = http.get(self.tags_url, headers=self._headers(env), timeout=20)
        except Exception as e:  # noqa: BLE001
            print(f"alerts: buttondown tags failed: {type(e).__name__}")
            return None
        if r.status_code in (401, 402, 403, 404):
            print(f"alerts: buttondown tags unavailable (HTTP {r.status_code}); using the free-plan fallback")
            return None
        if not (200 <= r.status_code < 300):
            print(f"alerts: buttondown tags -> HTTP {r.status_code}")
            return None
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            return None
        rows = data.get("results", data if isinstance(data, list) else [])
        out = {}
        for t in rows or []:
            name = t.get("name") or t.get("slug")
            tid = t.get("id")
            if name and tid:
                out[str(name)] = str(tid)
        return out

    def prepare(self, tiers, cfg, http=None, env=None):
        tags = self.tag_map(http=http, env=env)
        return {"tags": tags} if tags else None

    def post_email(self, subject, body_md, status="about_to_send", http=None, env=None, filters: dict | None = None) -> bool:
        import requests

        http = http or requests
        env = os.environ if env is None else env
        payload = {"subject": subject, "body": "<!-- buttondown-editor-mode: plaintext -->" + body_md, "status": status}
        if filters:
            payload["filters"] = filters
        try:
            r = http.post(self.url, json=payload, headers=self._headers(env, sending=(status == "about_to_send")), timeout=30)
        except Exception as e:  # noqa: BLE001
            print(f"alerts: buttondown failed: {type(e).__name__}")
            return False
        good = 200 <= r.status_code < 300
        detail = ""
        if not good:
            try:
                detail = " " + str(r.json().get("code", ""))[:60]
            except Exception:  # noqa: BLE001
                pass
        print(f"alerts: buttondown -> HTTP {r.status_code}{detail}")
        return good

    def send_digest(self, subject, body_md, status="about_to_send", http=None, env=None, tag_id=None) -> bool:
        flt = None
        if tag_id:
            flt = {"predicate": "and", "groups": [],
                   "filters": [{"operator": "contains", "field": "subscriber.tags", "value": tag_id}]}
        return self.post_email(subject, body_md, status, http=http, env=env, filters=flt)

    def send_tier(self, tier, subject, body_md, html, cfg, ctx, exclude, http=None, env=None) -> bool:
        status = (cfg.get("email") or {}).get("status", "about_to_send")
        if not ctx:  # whole-list fallback
            return self.post_email(subject, body_md, status, http=http, env=env)
        tags = ctx["tags"]
        want = tags.get(tier.get("tag") or f"mem-{tier['id']}")
        flt = {"predicate": "and", "groups": [],
               "filters": [{"operator": "contains", "field": "subscriber.tags", "value": want}]}
        for t in exclude:
            tid = tags.get(next((x.get("tag") for x in tiers_cfg(cfg) if x["id"] == t), None) or f"mem-{t}")
            if tid:
                flt["filters"].append({"operator": "not_contains", "field": "subscriber.tags", "value": tid})
        return self.post_email(subject, body_md, status, http=http, env=env, filters=flt)


PROVIDERS = {"brevo": Brevo, "buttondown": Buttondown}


# ----------------------------------------------------------------------------- orchestration

def _deliver_email(log, cfg, e_cfg, all_tiers, max_age, now, site, rep, *, dry_run, env, http) -> None:
    """One digest per tier (lowest bar first). A contact on several tiers gets only the lowest.

    Unexpected errors propagate. run_alerts catches them so a provider failure, including a
    Brevo HTTP 403 while the account is under review, is logged and does not fail the job.
    """
    prov = PROVIDERS.get(e_cfg.get("provider", "brevo"))()
    if not prov.available(env):
        rep["notes"].append(f"email: {prov.name} key not set; skipped")
        return
    default_tid = e_cfg.get("default_tier", "medium")
    last = log.get("email_last_sent_utc")
    gap = timedelta(hours=float(e_cfg.get("min_hours_between", 20)))
    pending_by_tier = {t["id"]: pending(log, "email", t["id"], max_age, now) for t in all_tiers}
    n_wait = sum(len(v) for v in pending_by_tier.values())
    if n_wait == 0:
        return
    if last and now - parse_utc(last) < gap:
        rep["notes"].append(f"email: last digest {last}; {n_wait} pass-tier(s) wait for the next digest")
        return
    if dry_run:  # no network in a dry run: pretend per-tier audiences exist where the provider supports them
        ctx = None if prov.whole_list_fallback else {
            "lists": {t["id"]: 0 for t in all_tiers}, "sender": "dry-run", "sender_name": PRODUCT}
    else:
        ctx = prov.prepare(all_tiers, cfg, http=http, env=env)
    if ctx is None and not prov.whole_list_fallback:
        rep["notes"].append(f"email: {prov.name} audiences unavailable; skipped (retried next run)")
        plan = []
    elif ctx is None:
        rep["notes"].append(
            f"email: per-tier audiences unavailable on {prov.name}; sending one digest at the "
            f"'{default_tid}' tier to the whole list")
        plan = [tier_by_id(cfg, default_tid)]
    else:
        rep["per_tier_audience"] = True
        plan = list(all_tiers)  # lowest bar first
    sent_any = False
    ids_pending = [t["id"] for t in all_tiers if pending_by_tier[t["id"]]]
    for t in plan:
        todo = pending_by_tier.get(t["id"]) or []
        if not todo:
            continue
        exclude = [x for x in ids_pending if x != t["id"] and
                   float(tier_by_id(cfg, x)["min_area_km2"]) < float(t["min_area_km2"])] if ctx else []
        subject, body = email_message(todo, site, t)
        item = {"tier": t["id"], "subject": subject, "body": body, "passes": [r["pass_id"] for r in todo],
                "exclude_tiers": exclude}
        rep["email"].append(item)
        if not dry_run:
            html = email_html(todo, site, t)
            if prov.send_tier(t, subject, body, html, cfg, ctx, exclude, http=http, env=env):
                ts = utc_now_iso()
                for r in todo:
                    r.setdefault("email", {})[t["id"]] = ts
                sent_any = True
    if sent_any:
        log["email_last_sent_utc"] = utc_now_iso()


def alerts_enabled(cfg: dict, env=None) -> bool:
    env = os.environ if env is None else env
    v = env.get("MM_ALERTS", "").strip()
    if v in ("0", "1"):
        return v == "1"
    return bool(cfg.get("enabled"))


def email_enabled(cfg: dict, env=None) -> bool:
    """Email channel switch. MM_EMAIL_ALERTS=1/0 overrides alerts.email.enabled without a commit."""
    env = os.environ if env is None else env
    v = env.get("MM_EMAIL_ALERTS", "").strip()
    if v in ("0", "1"):
        return v == "1"
    return bool((cfg.get("email") or {}).get("enabled", True))


def run_alerts(before: dict, after: dict, cfg: dict, log: dict, *, dry_run: bool = False, env=None, http=None,
               now: datetime | None = None, site_url: str | None = None, data_dir: Path | None = None) -> dict:
    """Register new passes, then send what each channel still owes. Mutates `log`. Returns a report."""
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    site = (site_url or env.get("MM_SITE_URL") or cfg.get("site_url") or DEFAULT_SITE).rstrip("/") + "/"
    rep = {"new": [], "skipped": [], "ntfy": [], "email": [], "notes": [], "per_tier_audience": False}
    entries = new_passes(before, after)
    rep["new"] = [e["pass_id"] for e in entries]
    if not alerts_enabled(cfg, env):
        rep["notes"].append("alerts disabled (config alerts.enabled=false / MM_ALERTS); nothing registered or sent")
        return rep

    areas_of: dict[str, list[float]] = {}
    for e in entries:
        try:
            areas_of[e["pass_id"]] = load_areas(e, data_dir=data_dir, site_url=site, http=http)
        except Exception as exc:  # noqa: BLE001
            print(f"alerts: could not read areas for {e['pass_id']}: {type(exc).__name__}")
            areas_of[e["pass_id"]] = []
    rep["skipped"] = register(log, entries, cfg, areas_of)
    max_age = float(cfg.get("max_age_hours", 72))
    all_tiers = tiers_cfg(cfg)

    # ---- ntfy (one topic per tier)
    n_cfg = cfg.get("ntfy", {})
    if n_cfg.get("enabled", True):
        base = env.get("NTFY_TOPIC", "").strip()
        if not base:
            rep["notes"].append("ntfy: NTFY_TOPIC not set; skipped")
        else:
            cap = int(n_cfg.get("max_per_run", 5))
            for t in all_tiers:
                todo = pending(log, "ntfy", t["id"], max_age, now)
                batch, rest = todo[:cap], todo[cap:]
                msgs = [dict(ntfy_message(a, site, t), topic=ntfy_topic(base, t["id"])) for a in batch]
                if rest:
                    msgs.append({
                        "topic": ntfy_topic(base, t["id"]), "tier": t["id"],
                        "title": f"{len(rest)} more new Sentinel-1 passes",
                        "message": f"Open the map for the passes added to the {PRODUCT}. {DISCLAIMER}",
                        "click": site,
                    })
                rep["ntfy"].extend(msgs)
                if not dry_run and msgs:
                    ok = send_ntfy(msgs, http=http, env=env, cfg=n_cfg)
                    done = ok[: len(batch)] + ([ok[-1]] * len(rest) if rest else [])
                    for rec, good in zip(batch + rest, done):
                        if good:
                            rec.setdefault("ntfy", {})[t["id"]] = utc_now_iso()

    # ---- email: one digest per tier (lowest bar first); a contact on several tiers gets only the lowest.
    # A Brevo 403 (account under review) or any other email error is logged and does not fail the job.
    e_cfg = cfg.get("email", {})
    if not email_enabled(cfg, env):
        rep["notes"].append("email: disabled in config / MM_EMAIL_ALERTS; skipped")
    else:
        try:
            _deliver_email(log, cfg, e_cfg, all_tiers, max_age, now, site, rep,
                           dry_run=dry_run, env=env, http=http)
        except Exception as exc:  # noqa: BLE001
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 403:
                print("alerts: email HTTP 403; skipped, continuing")
            else:
                print(f"alerts: email failed ({type(exc).__name__}); skipped, continuing")
            rep["notes"].append("email: skipped after an error; job continues")
    return rep


def seed_log(log: dict, index: dict) -> int:
    """Mark every pass already published as handled so only passes added later can alert."""
    n = 0
    for p in index.get("passes", []):
        pid = p["pass_id"]
        if pid in log["passes"]:
            continue
        log["passes"][pid] = {"pass_id": pid, "date_utc": p.get("date_utc"), "tiers": [], "ntfy": {}, "email": {},
                              "skipped": "baseline", "registered_utc": utc_now_iso()}
        n += 1
    return n


def rehearse_notices(entries: list[dict], cfg: dict, areas_of: dict[str, list[float]], site_url: str,
                      topic_base: str) -> tuple[list[dict], list[dict], tuple[str, str] | None]:
    """ntfy messages (TEST title, normal tier topics), skipped passes, and one [TEST] email or None.

    Does not build a list payload and does not call the campaign API.
    """
    msgs, skipped = [], []
    qualified = []
    for e in entries:
        a = to_alert(e, areas_of.get(e["pass_id"], []), cfg)
        if not a["tiers"]:
            skipped.append({"pass_id": e["pass_id"], "result": "SKIPPED", "detail": "below the area threshold"})
            continue
        qualified.append(a)
        for tid in a["tiers"]:
            m = ntfy_message(a, site_url, tier_by_id(cfg, tid))
            m["title"] = prefix_test_title(m["title"])
            if not m["title"].startswith(TEST_NTFY_PREFIX):
                raise RuntimeError("rehearsal ntfy title must start with TEST –")
            m["topic"] = ntfy_topic(topic_base, tid) if topic_base else ""
            msgs.append(m)
    email = None
    if qualified:
        subject, body = email_message(qualified, site_url, tier_by_id(cfg, "all"))
        email = (prefix_test_subject(subject), body)
        if not email[0].startswith(TEST_EMAIL_PREFIX):
            raise RuntimeError("rehearsal email subject must start with [TEST]")
    return msgs, skipped, email


def run_rehearsal_alerts(entries: list[dict], cfg: dict, *, test_email: str = "", site_url: str,
                         data_dir: Path | None = None, env=None, http=None) -> dict:
    """Send marked test notices for the passes just written. Does not touch alerts_sent.json."""
    env = os.environ if env is None else env
    areas: dict[str, list[float]] = {}
    for e in entries:
        try:
            areas[e["pass_id"]] = load_areas(e, data_dir=data_dir)
        except Exception as exc:  # noqa: BLE001
            print(f"alerts: could not read areas for {e.get('pass_id')}: {type(exc).__name__}")
            areas[e["pass_id"]] = []
    topic = env.get("NTFY_TOPIC", "").strip()
    msgs, skipped, email = rehearse_notices(entries, cfg, areas, site_url, topic)
    rep: dict = {"result": "PASS", "ntfy": [], "email": {"result": "SKIPPED", "detail": "no test_email"},
                 "skipped": skipped, "site_url": site_url}
    if not topic:
        rep["ntfy_result"] = "SKIPPED"
        rep["ntfy_detail"] = "no rehearsal topic (repo variable MM_REHEARSAL_NTFY_TOPIC unset); nothing posted"
    elif not msgs:
        rep["ntfy_result"] = "SKIPPED"
        rep["ntfy_detail"] = "no pass qualified"
    else:
        ok = send_ntfy(msgs, http=http, env=env, cfg=cfg.get("ntfy") or {})
        rep["ntfy"] = [{"tier": m.get("tier"), "title": m["title"], "ok": good} for m, good in zip(msgs, ok)]
        rep["ntfy_result"] = "PASS" if any(ok) else "FAIL"
        rep["ntfy_detail"] = f"{sum(ok)}/{len(ok)} posted to the rehearsal topic"
    addr = (test_email or "").strip()
    if not addr:
        return rep
    if email is None:
        rep["email"] = {"result": "SKIPPED", "detail": "no pass qualified"}
        return rep
    bcfg = (cfg.get("email") or {}).get("brevo") or {}
    sender = (env.get("BREVO_SENDER_EMAIL") or bcfg.get("sender_email") or "").strip()
    if not sender or not env.get("BREVO_API_KEY", "").strip():
        rep["email"] = {"result": "SKIPPED", "detail": "BREVO_API_KEY or sender not set"}
        return rep
    try:
        payload = transactional_payload(addr, email[0], email[1], md_to_html(email[1]), sender,
                                        bcfg.get("sender_name") or PRODUCT)
    except ValueError as e:
        rep["email"] = {"result": "FAIL", "detail": str(e)}
        return rep
    good = Brevo().send_transactional(payload, http=http, env=env)
    rep["email"] = {"result": "PASS" if good else "FAIL", "detail": "single transactional send, not a list"}
    return rep


def _entries_from_data(data_dir: Path) -> list[dict]:
    out = []
    if not data_dir.is_dir():
        return out
    for p in sorted(data_dir.glob("*/index_entry.json")):
        out.append(json.loads(p.read_text()))
    return out


# ----------------------------------------------------------------------------- CLI

def _load(path: str) -> dict:
    return json.loads(Path(path).read_text())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="maritime_monitor.v2.alerts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("fetch-index", help="save the published data/index.json")
    p.add_argument("--out", required=True)
    p.add_argument("--site-url")
    p = sub.add_parser("seed", help="mark all passes in an index file as already handled (baseline)")
    p.add_argument("--index", required=True)
    p.add_argument("--log", default=str(SENT_LOG))
    p = sub.add_parser("brevo-setup", help="find or create the three Brevo lists and print their ids (needs BREVO_API_KEY)")
    p.add_argument("--dry-run", action="store_true", help="only look up existing lists; create nothing")
    p = sub.add_parser("rehearse", help="TEST ntfy on the rehearsal topic (NTFY_TOPIC as set by the workflow) and one [TEST] email; no list, no campaign")
    p.add_argument("--data-dir", required=True)
    p.add_argument("--test-email", default="")
    p.add_argument("--report", default="")
    p.add_argument("--site-url", default="")
    p = sub.add_parser("run", help="alert for passes new in --after vs --before")
    p.add_argument("--before", required=True)
    p.add_argument("--after", help="index file; default = fetch the published index")
    p.add_argument("--data-dir", help="folder of pass directories (slicks_attributed.geojson) for area stats")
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

    if a.cmd == "seed":
        log = load_log(Path(a.log))
        n = seed_log(log, _load(a.index))
        save_log(log, Path(a.log))
        print(f"alerts: seeded {n} pass(es); log now holds {len(log['passes'])}")
        return 0

    if a.cmd == "rehearse":
        cfg_alerts = cfg
        site = a.site_url or pipeline_cfg()["deploy"].get("preview_site_url") or DEFAULT_SITE
        rep = run_rehearsal_alerts(_entries_from_data(Path(a.data_dir)), cfg_alerts, test_email=a.test_email,
                                   site_url=site, data_dir=Path(a.data_dir))
        print(f"alerts: rehearsal ntfy {rep.get('ntfy_result')} ({rep.get('ntfy_detail')})")
        print(f"alerts: rehearsal email {rep['email']['result']} ({rep['email']['detail']})")
        if a.report:
            dest = Path(a.report)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(rep, indent=1) + "\n")
        return 0

    if a.cmd == "brevo-setup":
        import requests

        prov = Brevo()
        if not prov.available(os.environ):
            print("alerts: BREVO_API_KEY not set")
            return 1
        bcfg = (cfg.get("email") or {}).get("brevo") or {}
        lists = prov.ensure_lists(tiers_cfg(cfg), bcfg, requests, os.environ, create=not a.dry_run)
        if not lists:
            return 1
        for tid, lid in lists.items():
            print(f"brevo list {tier_by_id(cfg, tid).get('brevo_list')}: id {lid}")
        return 0

    before = _load(a.before)
    after = _load(a.after) if a.after else fetch_index(site)
    log = load_log(Path(a.log))
    env = dict(os.environ)
    if a.dry_run and a.force_enabled:
        env.setdefault("MM_ALERTS", "1")
        env.setdefault("MM_EMAIL_ALERTS", "1")
        env.setdefault("NTFY_TOPIC", "dry-run-topic")
        env.setdefault("BREVO_API_KEY", "dry-run")
        env.setdefault("BUTTONDOWN_API_KEY", "dry-run")
    data_dir = Path(a.data_dir) if a.data_dir else (Path(os.environ["MM_SITE_DIR"]) / "data" if os.environ.get("MM_SITE_DIR") else None)
    rep = run_alerts(before, after, cfg, log, dry_run=a.dry_run, env=env, data_dir=data_dir)
    print(f"alerts: {len(rep['new'])} new pass(es): {', '.join(rep['new']) or '-'}")
    for pid in rep["skipped"]:
        print(f"alerts: skipped {pid} (below the area threshold)")
    for n in rep["notes"]:
        print(f"alerts: {n}")
    if a.dry_run:
        for m in rep["ntfy"]:
            print(f"--- ntfy would send [{m.get('tier')}] topic={m.get('topic')}\n"
                  f"title: {m['title']}\nclick: {m['click']}\n{m['message']}")
        for e in rep["email"]:
            print(f"--- email would send [{e['tier']}] (excluding lists of: {', '.join(e['exclude_tiers']) or '-'})\n"
                  f"{e['subject']}\n{e['body']}")
    else:
        save_log(log, Path(a.log))
    return 0


if __name__ == "__main__":
    sys.exit(main())
