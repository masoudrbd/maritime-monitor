"""Alerts for newly published passes: mobile push (ntfy) and an email digest to subscribers.

A pass is announced only when at least one slick candidate is large enough for a subscriber tier
(All / Medium / Large, gated on the largest candidate's area in km²). New passes are the set
difference of published index.json before vs after a deploy. Radar-only (ERA5-pending) passes
use the same area bars, are labelled preliminary, and are never announced again after the ERA5
re-run (same pass_id).

Channels
  ntfy   one notification per pass per qualifying tier, on public topics {NTFY_TOPIC}-{tier}.
  email  one digest per qualifying tier, sent only to subscribers tagged for that tier when
         Buttondown tagging is available. Otherwise one digest at email.default_tier (medium)
         goes to the whole list. At most one email per subscriber per run, and a 20-hour gap
         between any email sends.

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
    {"id": "all", "label": "All substantial", "min_area_km2": 20, "tag": "mem-all"},
    {"id": "medium", "label": "Medium and large", "min_area_km2": 50, "tag": "mem-medium"},
    {"id": "large", "label": "Large", "min_area_km2": 100, "tag": "mem-large"},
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
    name = "base"

    def available(self, env) -> bool:
        raise NotImplementedError

    def tag_map(self, http=None, env=None) -> dict[str, str] | None:
        """name -> tag id, or None if tagging cannot be used (paid add-on missing, error, etc.)."""
        return None

    def send_digest(self, subject: str, body_md: str, status: str, http=None, env=None,
                    tag_id: str | None = None) -> bool:
        raise NotImplementedError


class Buttondown(EmailProvider):
    """https://docs.buttondown.com/api-emails-create  POST /v1/emails (API version 2026-04-01).

    status "about_to_send" queues it to subscribers (or a tag-filtered subset); "draft" only creates
    a draft. X-Buttondown-Live-Dangerously is the one-time send confirmation per key.
    Tag-filtered sends need the Tagging & segmentation add-on (not on the free plan).
    """
    name = "buttondown"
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
        return out  # empty dict = tagging reachable but no tags yet → still a fallback

    def send_digest(self, subject, body_md, status="about_to_send", http=None, env=None,
                    tag_id: str | None = None) -> bool:
        import requests

        http = http or requests
        env = os.environ if env is None else env
        headers = self._headers(env, sending=(status == "about_to_send"))
        payload = {
            "subject": subject,
            "body": "<!-- buttondown-editor-mode: plaintext -->" + body_md,
            "status": status,
        }
        if tag_id:
            payload["filters"] = {
                "predicate": "and",
                "groups": [],
                "filters": [{"operator": "contains", "field": "subscriber.tags", "value": tag_id}],
            }
        try:
            r = http.post(self.url, json=payload, headers=headers, timeout=30)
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
               now: datetime | None = None, site_url: str | None = None, data_dir: Path | None = None) -> dict:
    """Register new passes, then send what each channel still owes. Mutates `log`. Returns a report."""
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    site = (site_url or env.get("MM_SITE_URL") or cfg.get("site_url") or DEFAULT_SITE).rstrip("/") + "/"
    rep = {"new": [], "skipped": [], "ntfy": [], "email": [], "notes": [], "tag_filter": False}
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

    # ---- email digest (one per tier when tags work; otherwise one default-tier digest to the list)
    e_cfg = cfg.get("email", {})
    if e_cfg.get("enabled", True):
        prov = PROVIDERS.get(e_cfg.get("provider", "buttondown"))()
        if not prov.available(env):
            rep["notes"].append(f"email: {prov.name} key not set; skipped")
        else:
            default_tid = e_cfg.get("default_tier", "medium")
            last = log.get("email_last_sent_utc")
            gap = timedelta(hours=float(e_cfg.get("min_hours_between", 20)))
            pending_by_tier = {t["id"]: pending(log, "email", t["id"], max_age, now) for t in all_tiers}
            n_wait = sum(len(v) for v in pending_by_tier.values())
            if n_wait == 0:
                pass
            elif last and now - parse_utc(last) < gap:
                rep["notes"].append(f"email: last digest {last}; {n_wait} pass-tier(s) wait for the next digest")
            else:
                tags = None if dry_run and env.get("BUTTONDOWN_TAGS") == "0" else prov.tag_map(http=http, env=env)
                if dry_run and env.get("BUTTONDOWN_TAGS") == "1":
                    raw = env.get("BUTTONDOWN_TAG_MAP")
                    tags = json.loads(raw) if raw else {"mem-all": "id-all", "mem-medium": "id-medium", "mem-large": "id-large"}
                use_tags = bool(tags)  # None or {} → fallback
                rep["tag_filter"] = use_tags
                if not use_tags:
                    rep["notes"].append(
                        "email: tag-filtered sends unavailable (Buttondown tagging is a paid add-on on new accounts); "
                        f"sending one digest at the '{default_tid}' tier to the whole list"
                    )
                    plan = [tier_by_id(cfg, default_tid)]
                else:
                    plan = list(reversed(all_tiers))  # large first, then medium, then all
                sent_any = False
                for t in plan:
                    todo = pending_by_tier.get(t["id"]) or []
                    if not todo:
                        continue
                    tag_name = t.get("tag") or f"mem-{t['id']}"
                    tag_id = (tags or {}).get(tag_name) if use_tags else None
                    if use_tags and not tag_id:
                        rep["notes"].append(f"email: no Buttondown tag '{tag_name}'; skipped the {t['id']} digest")
                        continue
                    subject, body = email_message(todo, site, t)
                    item = {"tier": t["id"], "subject": subject, "body": body, "passes": [r["pass_id"] for r in todo]}
                    rep["email"].append(item)
                    if not dry_run:
                        if prov.send_digest(subject, body, e_cfg.get("status", "about_to_send"),
                                            http=http, env=env, tag_id=tag_id):
                            ts = utc_now_iso()
                            for r in todo:
                                r.setdefault("email", {})[t["id"]] = ts
                            sent_any = True
                if sent_any:
                    log["email_last_sent_utc"] = utc_now_iso()
    return rep


# ----------------------------------------------------------------------------- CLI

def _load(path: str) -> dict:
    return json.loads(Path(path).read_text())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="maritime_monitor.v2.alerts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("fetch-index", help="save the published data/index.json")
    p.add_argument("--out", required=True)
    p.add_argument("--site-url")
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

    before = _load(a.before)
    after = _load(a.after) if a.after else fetch_index(site)
    log = load_log(Path(a.log))
    env = dict(os.environ)
    if a.dry_run and a.force_enabled:
        env.setdefault("MM_ALERTS", "1")
        env.setdefault("NTFY_TOPIC", env.get("NTFY_TOPIC") or "dry-run-topic")
        env.setdefault("BUTTONDOWN_API_KEY", env.get("BUTTONDOWN_API_KEY") or "dry-run")
        env.setdefault("BUTTONDOWN_TAGS", env.get("BUTTONDOWN_TAGS") or "0")
    data_dir = Path(a.data_dir) if a.data_dir else (Path(os.environ["MM_SITE_DIR"]) / "data" if os.environ.get("MM_SITE_DIR") else None)
    rep = run_alerts(before, after, cfg, log, dry_run=a.dry_run, env=env,
                     data_dir=data_dir)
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
            print(f"--- email would send [{e['tier']}]\n{e['subject']}\n{e['body']}")
    else:
        save_log(log, Path(a.log))
    return 0


if __name__ == "__main__":
    sys.exit(main())
