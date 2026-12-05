"""Retrying HTTP for CDSE (STAC search, token, COG and asset downloads).

Retries 429 / 500 / 502 / 503 / 504 and connection or timeout errors, with exponential
backoff and jitter. Honors Retry-After (delta-seconds or HTTP-date). A wait budget caps
how long one call will sit in retries (10 minutes for catalogue discovery).

ERA5 / CDS does not go through this helper: it uses the CDS client, which already retries.
"""
from __future__ import annotations

import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_EXCEPTIONS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
)
DEFAULT_MAX_WAIT = 180.0          # token, asset, range: a few minutes then fail the pass
DISCOVERY_MAX_WAIT = 600.0        # catalogue search: up to ~10 minutes
PAGE_PAUSE = 0.5                  # polite gap between STAC pages
BACKOFF_BASE = 2.0
BACKOFF_CAP = 60.0


class RetryError(RuntimeError):
    """Retries or the wait budget ran out. Transient; safe to try again later."""


# Rehearsal-only fault injection (set from the rehearsal window "stac429=N"; never set in production).
_INJECT = {"n": 0, "match": "", "status": 429, "retry_after": "2"}


def inject_failures(n: int, *, match: str = "stac", status: int = 429, retry_after: str = "2") -> None:
    """Make the next `n` requests whose URL contains `match` return a synthetic `status` response."""
    _INJECT.update(n=max(0, int(n)), match=match, status=int(status), retry_after=str(retry_after))


class _Injected:
    def __init__(self, status: int, retry_after: str) -> None:
        self.status_code = status
        self.headers = {"Retry-After": retry_after}
        self.content = b""

    def close(self) -> None:
        pass

    def raise_for_status(self) -> None:
        raise requests.HTTPError(f"{self.status_code} (injected)")

    def json(self):
        return {}


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Seconds to wait from a Retry-After header, or None if it is missing or unusable."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return max(0.0, float(s))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(s)
    except (TypeError, ValueError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(0.0, (when - now).total_seconds())


def backoff_seconds(attempt: int, *, retry_after: float | None = None, base: float = BACKOFF_BASE,
                    cap: float = BACKOFF_CAP, jitter: bool = True, rng: random.Random | None = None) -> float:
    """Wait for attempt `attempt` (0 after the first failure). Honor Retry-After when present."""
    if retry_after is not None:
        wait = max(0.0, retry_after)
    else:
        wait = min(cap, base * (2 ** attempt))
    if jitter:
        # full-ish jitter: add 0–25% (or 0.5 s, whichever is larger) so concurrent runs do not lock-step
        spread = max(0.5, 0.25 * wait)
        wait += (rng or random).uniform(0.0, spread)
    return wait


class WaitBudget:
    """Shared remaining wait for a sequence of requests (one STAC search plus its pages)."""

    def __init__(self, max_seconds: float = DEFAULT_MAX_WAIT) -> None:
        self.max_seconds = float(max_seconds)
        self.slept = 0.0

    def remaining(self) -> float:
        return max(0.0, self.max_seconds - self.slept)

    def take(self, seconds: float, sleeper=None) -> bool:
        """Sleep up to the remaining budget. False means no time is left (nothing is slept)."""
        sleeper = time.sleep if sleeper is None else sleeper
        left = self.remaining()
        if left <= 0 or seconds < 0:
            return False
        w = min(float(seconds), left)
        if w > 0:
            sleeper(w)
            self.slept += w
        return True


def request(method: str, url: str, *, session: requests.Session | None = None, http=None,
            budget: WaitBudget | None = None, max_wait: float | None = None, timeout: float = 60,
            retry_on_401: bool = False, headers=None, headers_fn=None, sleeper=None,
            rng: random.Random | None = None, **kwargs) -> requests.Response:
    """One HTTP call with retries. Raises RetryError when the budget (or a 401 loop) is exhausted."""
    client = http or session or requests
    budget = budget or WaitBudget(DEFAULT_MAX_WAIT if max_wait is None else max_wait)
    sleeper = sleeper or time.sleep
    attempt = 0
    last: Exception | None = None
    # A 401 refresh is cheap and should not run forever even if the budget is large.
    unauthorized = 0
    while True:
        hdrs = headers_fn(attempt) if headers_fn is not None else headers
        try:
            if _INJECT["n"] > 0 and _INJECT["match"] in url:
                _INJECT["n"] -= 1
                print(f"rehearsal: injected HTTP {_INJECT['status']} for {method} {url}", flush=True)
                r = _Injected(_INJECT["status"], _INJECT["retry_after"])
            else:
                r = client.request(method, url, headers=hdrs, timeout=timeout, **kwargs)
        except RETRY_EXCEPTIONS as e:
            last = e
            wait = backoff_seconds(attempt, rng=rng)
            print(f"http: {method} {url} {type(e).__name__}; retry in {wait:.1f}s "
                  f"(waited {budget.slept:.0f}/{budget.max_seconds:.0f}s)", flush=True)
            if not budget.take(wait, sleeper=sleeper):
                raise RetryError(f"{method} {url} failed after {budget.slept:.0f}s of retries: {e}") from e
            attempt += 1
            continue
        if r.status_code == 401 and retry_on_401 and unauthorized < 4:
            unauthorized += 1
            try:
                r.close()
            except Exception:  # noqa: BLE001
                pass
            attempt += 1
            continue
        if r.status_code in RETRY_STATUSES:
            ra = parse_retry_after(r.headers.get("Retry-After"))
            wait = backoff_seconds(attempt, retry_after=ra, rng=rng)
            code = r.status_code
            try:
                r.close()
            except Exception:  # noqa: BLE001
                pass
            print(f"http: {method} {url} HTTP {code}"
                  f"{'' if ra is None else f' Retry-After={ra:.0f}s'}; retry in {wait:.1f}s "
                  f"(waited {budget.slept:.0f}/{budget.max_seconds:.0f}s)", flush=True)
            last = requests.HTTPError(f"{code} for url: {url}")
            if not budget.take(wait, sleeper=sleeper):
                raise RetryError(f"{method} {url} HTTP {code} after {budget.slept:.0f}s of retries") from last
            attempt += 1
            continue
        r.raise_for_status()
        return r


def request_json(method: str, url: str, **kwargs) -> dict:
    return request(method, url, **kwargs).json()
