"""ERA5 10 m wind for one pass, the wind layers at the 400 m grid, and the slick assessability gates.

Method (unchanged from slicks_v2/wind/code/era5_gates_run.py, the run behind the 40 published passes):
  * ERA5 u10/v10 linear in time between the two bracketing hours and bilinear in space (0.25 deg),
    sampled at the 400 m grid; ERA5 mean/min speed over the previous 3/6/12 h.
  * CMOD5.n radar wind with the ERA5 direction on the robust 400 m background.
  * Gates (all include the 400 m background >= NESZ + 3 dB):
      A  radar-only CMOD5.n proxy (45 deg) in [3, 12] m/s
      C  hybrid = A, plus rescue of radar-calm (< 3 m/s) cells where ERA5 now is in [3, 12] and the 6 h mean >= 3
Fallback: ERA5 has a few days of latency. When the hours around the pass are not released yet the pass is
processed with model_src = 'radar_only_ERA5_pending'. Gate C then equals gate A (no rescue), wind direction and
the low-model-wind flag are unknown, and the state file schedules a re-run once ERA5 is out (retry_after_days).
A request still queued when wait_minutes elapses uses the same radar-only fallback, but is due again on the
next scheduled run instead of waiting another retry_after_days.

The CDS key comes from CDSAPI_KEY (GitHub secret) or ~/.cdsapirc. It is never printed.

CDS queue rules (learned 5 Dec 2026): a CDS account may hold only a few queued requests (about 2-3, it drifts
with load) and ERA5 waits in the queue for hours. A further request is admitted and then *rejected* 20-45 s
later with "Maximum number queued requests for this dataset has been reached". That is not a bad request.
So this module (a) reuses a queued / running / finished job of the same account for the same request instead
of submitting a duplicate, (b) reports a full queue as REASON_QUEUE_FULL, and (c) stops submitting for the
rest of the process once the queue is full, so one run sends one rejected request instead of one per pass.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import time
from pathlib import Path

import numpy as np
from lxml import etree
from pyproj import Transformer
from scipy import ndimage
from scipy.interpolate import RegularGridInterpolator

from . import slick_core as C
from .cmod5n import cmod5n_inverse
from .settings import paths as _paths, pipeline_cfg

to_ll = Transformer.from_crs(32640, 4326, always_xy=True).transform
FALLBACK_SRC = "radar_only_ERA5_pending"
VARS = ["10m_u_component_of_wind", "10m_v_component_of_wind", "instantaneous_10m_wind_gust"]
# fetch_era5 reasons when no files come back. queue_timeout retries on the next scheduled run;
# not_released and unavailable keep the retry_after_days delay.
REASON_QUEUE_TIMEOUT = "queue_timeout"
REASON_NOT_RELEASED = "not_released"
REASON_UNAVAILABLE = "unavailable"
REASON_QUEUE_FULL = "queue_full"  # CDS rejected the request: this account already holds the maximum of queued requests
_NOT_RELEASED_TEXT = re.compile(r"\b400\b|not available yet|none of the data", re.IGNORECASE)
_QUEUE_FULL_TEXT = re.compile(r"maximum number (?:of )?queued requests|queued requests for this dataset", re.IGNORECASE)
# Per-process memory: set once CDS says the queue is full, so the remaining passes do not submit (and get
# rejected) again. _REQ_CACHE maps a CDS job id to its normalised request (a job's request never changes).
_RUN: dict = {"queue_full": False}
_REQ_CACHE: dict[str, str] = {}


def reset_run_state() -> None:
    """Forget the queue-full flag (start of a process run, and in tests)."""
    _RUN["queue_full"] = False
    _REQ_CACHE.clear()


def _norm_request(req: dict) -> str:
    """Canonical form of a CDS request: value lists compared as sorted strings, the area as numbers."""
    out = {}
    for k, v in (req or {}).items():
        if k == "area":
            out[k] = [float(x) for x in v]
        elif isinstance(v, (list, tuple)):
            out[k] = sorted(str(x) for x in v)
        else:
            out[k] = str(v)
    return json.dumps(out, sort_keys=True)


def _job_error_message(remote) -> str:
    """The CDS reason a job failed or was rejected (empty when it cannot be read). Never contains the key."""
    try:
        getattr(remote, "results_ready")  # raises with the server's message when the job failed / was rejected
    except AttributeError:
        return ""
    except Exception as e:  # noqa: BLE001
        return " ".join(str(e).split())[:300]
    return ""


def _existing_job(client, req: dict):
    """A job of this account for exactly this request that is finished, running or queued; else None.

    Reusing it costs no queue slot. A finished job is the best match, then running, then queued.
    Any error (old client without the job list, network) means no match: the caller submits as before.
    """
    try:
        want = _norm_request(req)
        jobs = client.get_jobs(limit=100, sortby="-created", status=["successful", "running", "accepted"]).json.get("jobs", [])
        best = None
        rank = {"successful": 0, "running": 1, "accepted": 2}
        for j in jobs:
            jid = j["jobID"]
            if jid not in _REQ_CACHE:
                _REQ_CACHE[jid] = _norm_request(client.get_remote(jid).request)
            if _REQ_CACHE[jid] == want and (best is None or rank.get(j.get("status"), 9) < rank.get(best.get("status"), 9)):
                best = j
        return client.get_remote(best["jobID"]) if best else None
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ CDS download
def _cds_credentials() -> tuple[str, str] | None:
    url = os.environ.get("CDSAPI_URL", "").strip() or "https://cds.climate.copernicus.eu/api"
    key = os.environ.get("CDSAPI_KEY", "").strip()
    if not key:
        rc = Path(os.path.expanduser("~/.cdsapirc"))
        if rc.exists():
            for line in rc.read_text().splitlines():
                if line.startswith("key:"):
                    key = line.split(":", 1)[1].strip()
                elif line.startswith("url:"):
                    url = line.split(":", 1)[1].strip()
    return (url, key) if key else None


def era5_request(t_mid: dt.datetime, area_nswe: list[float], history_h: int = 12) -> dict:
    """Hourly request covering [t_mid - history - 1 h, t_mid + 1 h] (UTC days)."""
    t0 = t_mid - dt.timedelta(hours=history_h + 1)
    t1 = t_mid + dt.timedelta(hours=1)
    days = sorted({(t0 + dt.timedelta(hours=h)).date() for h in range(int((t1 - t0).total_seconds() // 3600) + 1)})
    if len({(d.year, d.month) for d in days}) > 1:
        # a request must stay inside one month; history crosses a month boundary -> two requests
        raise ValueError("month boundary")
    return {"product_type": ["reanalysis"], "variable": VARS, "year": [str(days[0].year)], "month": [f"{days[0].month:02d}"],
            "day": [f"{d.day:02d}" for d in days], "time": [f"{h:02d}:00" for h in range(24)],
            "area": list(area_nswe), "data_format": "netcdf", "download_format": "unarchived"}


def _requests_for(t_mid: dt.datetime, area: list[float], history_h: int) -> list[dict]:
    try:
        return [era5_request(t_mid, area, history_h)]
    except ValueError:
        t0 = t_mid - dt.timedelta(hours=history_h + 1)
        t1 = t_mid + dt.timedelta(hours=1)
        out = []
        for d in sorted({t0.date(), t1.date()}):
            out.append({"product_type": ["reanalysis"], "variable": VARS, "year": [str(d.year)], "month": [f"{d.month:02d}"],
                        "day": [f"{d.day:02d}"], "time": [f"{h:02d}:00" for h in range(24)], "area": list(area),
                        "data_format": "netcdf", "download_format": "unarchived"})
        return out


def cds_failure_reason(exc: BaseException) -> str:
    """Classify a CDS exception. HTTP 400 / not-yet-released text is not_released; anything else is unavailable."""
    if _QUEUE_FULL_TEXT.search(str(exc)):
        return REASON_QUEUE_FULL
    seen: set[int] = set()
    parts: list[str] = []
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen and len(seen) < 8:
        seen.add(id(cur))
        parts.append(f"{type(cur).__name__}: {cur}")
        resp = getattr(cur, "response", None)
        code = getattr(resp, "status_code", None)
        if code is None:
            code = getattr(cur, "status_code", None)
        if code == 400 and not _QUEUE_FULL_TEXT.search(str(cur)):
            return REASON_NOT_RELEASED
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__
    if _QUEUE_FULL_TEXT.search(" ".join(parts)):
        return REASON_QUEUE_FULL
    if _NOT_RELEASED_TEXT.search(" ".join(parts)):
        return REASON_NOT_RELEASED
    return REASON_UNAVAILABLE


def _wait_and_download(r, out: Path, t0: float, wait_s: float, i: int, adopted: bool = False) -> tuple[bool, str | None]:
    """Poll one CDS job. Returns (True, None) when the file is written, (False, reason) when the pass must use the
    fallback, and (False, None) only for an adopted finished job whose download failed (caller submits afresh)."""
    while True:
        st = r.status
        if st == "successful":
            try:
                r.download(str(out))
            except Exception as e:  # noqa: BLE001
                if adopted:
                    print(f"ERA5 request {i}: the earlier CDS result could not be downloaded ({type(e).__name__}); submitting again", flush=True)
                    return False, None
                raise
            return True, None
        if st not in ("accepted", "running"):
            msg = _job_error_message(r)
            if _QUEUE_FULL_TEXT.search(msg):
                _RUN["queue_full"] = True
                print(f"ERA5 request {i} rejected by CDS: {msg}", flush=True)
                return False, REASON_QUEUE_FULL
            print(f"ERA5 request {i} ended with status {st}" + (f": {msg}" if msg else "") + "; using the fallback", flush=True)
            return False, REASON_UNAVAILABLE
        if time.time() - t0 > wait_s:
            print(f"ERA5 request {i} still queued after {wait_s/60:.0f} min; using the fallback "
                  "(the CDS job stays queued and is reused by the next run)", flush=True)
            return False, REASON_QUEUE_TIMEOUT
        time.sleep(20)


def fetch_era5(pid: str, t_mid: dt.datetime, out_dir: Path | None = None, wait_minutes: float | None = None) -> tuple[list[Path], str | None]:
    """Download ERA5 for one pass.

    Returns (files, reason). reason is None when the NetCDF files were obtained. Otherwise:
      queue_timeout  still queued after wait_minutes (retry on the next scheduled run)
      not_released   HTTP 400, "not available yet", or "none of the data" (retry after retry_after_days)
      queue_full     CDS rejected the request because the account already holds the maximum of queued requests
      unavailable    no key, a failed job, or any other error (same 6-day retry)
    """
    cfg = pipeline_cfg()["era5"]
    out_dir = out_dir or _paths().era5
    out_dir.mkdir(parents=True, exist_ok=True)
    creds = _cds_credentials()
    if creds is None:
        print("ERA5: no CDS key configured (CDSAPI_KEY); using the radar-only fallback", flush=True)
        return [], REASON_UNAVAILABLE
    url, key = creds
    if wait_minutes is None and os.environ.get("MM_ERA5_WAIT_MINUTES", "").strip():
        wait_minutes = float(os.environ["MM_ERA5_WAIT_MINUTES"])  # catch-up runs use a shorter wait
    wait_s = 60.0 * (cfg["wait_minutes"] if wait_minutes is None else wait_minutes)
    files = []
    for i, req in enumerate(_requests_for(t_mid, cfg["area_nswe"], cfg["history_hours"])):
        out = out_dir / f"{pid}_era5_{i}.nc"
        if out.exists() and out.stat().st_size > 0:
            files.append(out); continue
        try:
            from ecmwf.datastores import Client  # CDS client used by cdsapi >= 0.7.5
        except ImportError:  # pragma: no cover
            Client = None
        t0 = time.time()
        try:
            if Client is not None:
                # bounded retries so a CDS outage cannot eat the 6 h job budget
                # (CDS has its own client; it does not use the CDSE HTTP helper)
                c = Client(url=url, key=key, progress=False, maximum_tries=4, retry_after=30, sleep_max=30, timeout=60)
                r = _existing_job(c, req)
                if r is not None:
                    print(f"ERA5 request {i}: reusing the CDS job {str(getattr(r, 'request_id', ''))[:8]} ({r.status}) "
                          "of this account for the same request", flush=True)
                    _ok, reason = _wait_and_download(r, out, t0, wait_s, i, adopted=True)
                    if reason is not None:
                        return [], reason
                if not (out.exists() and out.stat().st_size > 0):  # nothing to reuse (or its result had expired)
                    if _RUN["queue_full"]:
                        print(f"ERA5 request {i}: the CDS queue was full earlier in this run; not submitting again", flush=True)
                        return [], REASON_QUEUE_FULL
                    r = c.submit(cfg["dataset"], req)
                    _ok, reason = _wait_and_download(r, out, t0, wait_s, i)
                    if reason is not None:
                        return [], reason
            else:
                import cdsapi
                cdsapi.Client(url=url, key=key, quiet=True, progress=False, retry_max=4, sleep_max=30, timeout=60).retrieve(cfg["dataset"], req, str(out))
        except Exception as e:  # not yet released, quota, network ...
            reason = cds_failure_reason(e)
            if reason == REASON_QUEUE_FULL:
                _RUN["queue_full"] = True
            print(f"ERA5 request {i} failed ({type(e).__name__}: {str(e)[:160]}); using the fallback", flush=True)
            return [], reason
        print(f"ERA5 request {i}: {out.stat().st_size/1e6:.2f} MB in {time.time()-t0:.0f} s", flush=True)
        files.append(out)
    return files, None


# ------------------------------------------------------------------ NetCDF -> arrays (as era5_to_npz.py)
def load_era5(files: list[Path]) -> dict | None:
    if not files:
        return None
    import netCDF4
    T, U, V, G = [], [], [], []
    lat = lon = o = None
    for f in sorted(files):
        d = netCDF4.Dataset(f)
        tv = d.variables.get("valid_time") or d.variables["time"]
        t = netCDF4.date2num(netCDF4.num2date(tv[:], tv.units), "hours since 1970-01-01 00:00:00")
        lat = d["latitude"][:]; lon = d["longitude"][:]; o = np.argsort(lat)
        T.append(np.asarray(t, float)); U.append(d["u10"][:][:, o]); V.append(d["v10"][:][:, o])
        G.append(d["i10fg"][:][:, o] if "i10fg" in d.variables else np.ma.masked_all_like(d["u10"][:][:, o]))
        d.close()
    t = np.concatenate(T); s = np.argsort(t); t, ui = np.unique(t[s], return_index=True)
    cat = lambda L: np.ma.filled(np.ma.concatenate(L), np.nan)[s][ui].astype(np.float32)
    E = dict(lat=np.asarray(lat[o], float), lon=np.asarray(lon, float), time_h=t, u10=cat(U), v10=cat(V), i10fg=cat(G))
    # drop hours that are not released yet (all-NaN fields)
    ok = np.isfinite(E["u10"]).reshape(len(t), -1).any(1) & np.isfinite(E["v10"]).reshape(len(t), -1).any(1)
    for k in ("time_h", "u10", "v10", "i10fg"):
        E[k] = E[k][ok]
    return E


def era5_at(E: dict, field: str, th: float, X, Y):
    """Bilinear in space, linear in time at hour th (float). Same as wind_grids.era5_at."""
    etime = E["time_h"]; fld = E[field]
    i = np.searchsorted(etime, th) - 1; i = int(np.clip(i, 0, len(etime) - 2)); t = float(np.clip(th - etime[i], 0, 1))
    if abs(etime[i + 1] - etime[i] - 1) > 1e-6 and t > 0:
        raise ValueError("ERA5 hours not contiguous around pass time")
    f = (1 - t) * fld[i] + t * fld[i + 1]
    return RegularGridInterpolator((E["elat"] if "elat" in E else E["lat"], E["lon"]), f, bounds_error=False,
                                   fill_value=None)((Y, X)).astype(np.float32)


def era5_covers(E: dict | None, th: float, history_h: int = 12) -> bool:
    if E is None or len(E["time_h"]) < 2:
        return False
    have = set(np.round(E["time_h"]).astype(int).tolist())
    return all(h in have for h in range(int(np.floor(th)) - history_h, int(np.ceil(th)) + 1))


def heading(pid: str) -> float:
    hs = [float(etree.parse(f).findtext(".//platformHeading"))
          for f in glob.glob(str(_paths().meta_dir(pid) / "*__schema-product-vv.xml"))]
    return float(np.degrees(np.angle(np.mean(np.exp(1j * np.radians(hs))))))


# ------------------------------------------------------------------ layers + gates (as era5_gates_run.py)
def wind_layers(pid: str, tm: dt.datetime, aux: dict, P: dict, E: dict | None):
    T400 = aux["T400"]; h4, w4 = aux["valid400"].shape
    xc = T400.c + (np.arange(w4) + 0.5) * T400.a; yc = T400.f + (np.arange(h4) + 0.5) * T400.e
    X, Y = np.meshgrid(xc, yc); LON, LAT = to_ll(X, Y)
    th = tm.timestamp() / 3600.0
    o: dict = {}
    if era5_covers(E, th):
        et = E["time_h"]
        u = era5_at(E, "u10", th, LON, LAT); v = era5_at(E, "v10", th, LON, LAT); src = "ERA5"
        hrs = [h for h in et if th - 12 - 1e-6 < h <= th]
        sp = {h: np.hypot(era5_at(E, "u10", h, LON, LAT), era5_at(E, "v10", h, LON, LAT)) for h in hrs}
        now = np.hypot(u, v).astype(np.float32)
        for n in (3, 6, 12):
            st = np.stack([sp[h] for h in hrs if h > th - n] + [now])
            o[f"era5_mean{n}h"] = st.mean(0).astype(np.float32); o[f"era5_min{n}h"] = st.min(0).astype(np.float32)
    else:
        src = FALLBACK_SRC
        u = np.full((h4, w4), np.nan, np.float32); v = u.copy(); now = u.copy()
        for n in (3, 6, 12):
            o[f"era5_mean{n}h"] = u.copy(); o[f"era5_min{n}h"] = u.copy()
    o["era5_u"], o["era5_v"], o["era5_speed"] = u, v, now
    o["era5_dir"] = (np.degrees(np.arctan2(-u, -v)) % 360).astype(np.float32)
    o["ocn_speed"] = np.full((h4, w4), np.nan, np.float32)
    hd = heading(pid); look = (hd + 90.0) % 360
    o["phi_rel_deg"] = ((o["era5_dir"] - look + 180) % 360 - 180).astype(np.float32)
    bgw = np.where(aux["valid400"], aux["I400"], np.nan); bgw = C.fill_nearest(bgw)
    bgw = ndimage.percentile_filter(np.nan_to_num(bgw, nan=1e-6), P["wind_bg_percentile"], size=P["wind_bg_window_cells"])
    if src == "ERA5":
        o["cmod_era5dir"] = cmod5n_inverse(np.maximum(bgw, 1e-7), o["phi_rel_deg"], aux["inc400"]).astype(np.float32)
    else:
        o["cmod_era5dir"] = np.full((h4, w4), np.nan, np.float32)
    o["proxy45"] = aux["wind400"]; o["margin"] = aux["margin400"]; o["inc"] = aux["inc400"]; o["nesz"] = aux["nesz400"]
    return o, src, hd


def make_gates(o: dict, valid, nesz_ok) -> dict:
    lo, hi = 3.0, 12.0; era = o["era5_speed"]; rad = o["proxy45"]; base = valid & nesz_ok
    with np.errstate(invalid="ignore"):
        era_in = (era >= lo) & (era <= hi)
        def hist(n):
            m = o[f"era5_mean{n}h"]; return ~np.isfinite(m) | (m >= lo)
        radar_ok = (rad >= lo) & (rad <= hi)
    g = {"A": base & radar_ok}
    g["B"] = base & era_in & hist(6); g["B_now"] = base & era_in
    g["C"] = g["A"] | (base & (rad < lo) & era_in & hist(6)); g["C3"] = g["A"] | (base & (rad < lo) & era_in & hist(3))
    return g


def cmod_chunked(sig, phi, inc, rows=512):
    out = np.full(sig.shape, np.nan, np.float32)
    for r0 in range(0, sig.shape[0], rows):
        s = sig[r0:r0 + rows]; ok = np.isfinite(s) & (s > 0) & np.isfinite(phi[r0:r0 + rows])
        if ok.any():
            oo = out[r0:r0 + rows]; oo[ok] = cmod5n_inverse(s[ok], phi[r0:r0 + rows][ok], inc[r0:r0 + rows][ok])
    return out
