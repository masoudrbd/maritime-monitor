"""Persistent state management (last_seen.json) for headless cron runs."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_SEEN_IDS = 1000


def current_month_key(dt: datetime | None = None) -> str:
    now = dt or datetime.now(timezone.utc)
    return now.strftime("%Y-%m")


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "schema_version": 1,
            "last_checked_utc": None,
            "processed_passes": {},
            "seen_product_ids": [],
            "monthly_credit_estimate": {},
        }
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("schema_version", 1)
    data.setdefault("processed_passes", {})
    data.setdefault("seen_product_ids", [])
    data.setdefault("monthly_credit_estimate", {})
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep seen_product_ids bounded so git commits stay small
    if len(state.get("seen_product_ids", [])) > MAX_SEEN_IDS:
        state["seen_product_ids"] = state["seen_product_ids"][-MAX_SEEN_IDS:]
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")
    tmp.replace(path)


def get_month_credits_used(state: dict[str, Any], dt: datetime | None = None) -> float:
    key = current_month_key(dt)
    return float((state.get("monthly_credit_estimate") or {}).get(key, 0.0))


def add_month_credits(state: dict[str, Any], credits: float, dt: datetime | None = None) -> None:
    key = current_month_key(dt)
    buckets = state.setdefault("monthly_credit_estimate", {})
    buckets[key] = round(float(buckets.get(key, 0.0)) + float(credits), 2)


def mark_pass_processed(
    state: dict[str, Any],
    pass_id: str,
    summary_meta: dict[str, Any],
    product_ids: list[str],
    credits_est: float = 0.0,
) -> None:
    state.setdefault("processed_passes", {})[pass_id] = {
        "processed_at_utc": datetime.now(timezone.utc).isoformat(),
        **summary_meta,
    }
    seen = state.setdefault("seen_product_ids", [])
    seen_set = set(seen)
    for pid in product_ids:
        if pid not in seen_set:
            seen.append(pid)
            seen_set.add(pid)
    if credits_est > 0:
        add_month_credits(state, credits_est)
