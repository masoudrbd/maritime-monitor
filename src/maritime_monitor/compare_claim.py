"""Neutral maritime observation & report-comparison helper.

Given a date, coordinates, search radius, and an optional maritime report/claim text,
this tool inspects available local detections, the CDSE Sentinel-1 catalog, and
(if configured and >= 5 days old) Global Fishing Watch SAR vessel presence, then
produces a strictly factual, non-editorial observation summary.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from shapely.geometry import Point, box

from .ais import haversine_m, query_gfw_sar_presence
from .catalog import group_scenes_into_passes, search_scenes
from .config import OUTPUT_DIR, USER_TZ


def _aoi_around_point(lon: float, lat: float, radius_km: float) -> tuple[float, float, float, float]:
    dlat = radius_km / 111.32
    dlon = radius_km / max(1e-3, 111.32 * math.cos(math.radians(lat)))
    return (lon - dlon, lat - dlat, lon + dlon, lat + dlat)


def scan_local_outputs(
    output_dir: Path,
    lon: float,
    lat: float,
    radius_km: float,
    target_date: datetime,
    window_days: int = 3,
) -> list[dict[str, Any]]:
    """Collect saved detection summaries and nearby features within radius_km and window_days."""
    matches: list[dict[str, Any]] = []
    if not output_dir.exists():
        return matches

    for summary_file in sorted(output_dir.glob("*/summary.json")):
        try:
            summary = json.loads(summary_file.read_text(encoding="utf-8"))
            acq_str = summary.get("acq_utc")
            if not acq_str:
                continue
            acq_dt = datetime.fromisoformat(acq_str.replace("Z", "+00:00"))
            if abs((acq_dt - target_date).total_seconds()) > window_days * 86400:
                continue
        except Exception:
            continue

        gj_file = summary_file.parent / "detections.geojson"
        nearby_spills: list[dict[str, Any]] = []
        nearby_ships: list[dict[str, Any]] = []
        if gj_file.exists():
            try:
                fc = json.loads(gj_file.read_text(encoding="utf-8"))
                for feat in fc.get("features") or []:
                    props = feat.get("properties") or {}
                    flon = props.get("lon")
                    flat = props.get("lat")
                    if flon is None or flat is None:
                        continue
                    dist_km = haversine_m(lon, lat, float(flon), float(flat)) / 1000.0
                    if dist_km <= radius_km:
                        item = {**props, "distance_km": round(dist_km, 2)}
                        if props.get("feature_type") == "oil_spill_candidate":
                            nearby_spills.append(item)
                        elif props.get("feature_type") == "vessel_detection":
                            nearby_ships.append(item)
            except Exception:
                pass

        matches.append(
            {
                "pass_id": summary.get("pass_id"),
                "acq_utc": summary.get("acq_utc"),
                "acq_rome": summary.get("acq_rome"),
                "resolution_m": summary.get("resolution_m"),
                "nearby_spills": nearby_spills,
                "nearby_ships": nearby_ships,
                "wind_summary": summary.get("wind_summary"),
                "ais": summary.get("ais"),
                "summary_path": str(summary_file),
            }
        )
    return matches


def generate_factual_report(
    date_str: str,
    lat: float,
    lon: float,
    radius_km: float = 25.0,
    claim_text: str = "",
    output_dir: Path = OUTPUT_DIR,
    window_days: int = 3,
    query_catalog: bool = True,
    query_gfw: bool = True,
) -> dict[str, Any]:
    target_dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(hours=12)
    bbox = _aoi_around_point(lon, lat, radius_km)
    aoi_geom = box(*bbox)

    local_runs = scan_local_outputs(
        output_dir=output_dir,
        lon=lon,
        lat=lat,
        radius_km=radius_km,
        target_date=target_dt,
        window_days=window_days,
    )

    catalog_passes: list[dict[str, Any]] = []
    if query_catalog:
        t0 = target_dt - timedelta(days=window_days)
        t1 = target_dt + timedelta(days=window_days)
        try:
            scenes = search_scenes(bbox, t0, t1)
            passes = group_scenes_into_passes(scenes, aoi_geom, min_overlap_km2=10.0)
            for p in passes:
                pt = Point(lon, lat)
                covers_point = any(s.geometry.contains(pt) for s in p.scenes)
                catalog_passes.append(
                    {
                        "pass_id": p.pass_id,
                        "platform": p.platform,
                        "relative_orbit": p.relative_orbit,
                        "orbit_direction": p.orbit_direction,
                        "acq_utc": p.acq_utc_str,
                        "acq_rome": p.acq_rome_str,
                        "covers_exact_point": covers_point,
                        "suggested_command": (
                            f"python run.py --once --date {p.acq_mid.strftime('%Y-%m-%d')} "
                            f"--bbox {bbox[0]:.4f},{bbox[1]:.4f},{bbox[2]:.4f},{bbox[3]:.4f}"
                        ),
                    }
                )
        except Exception as exc:
            catalog_passes.append({"error": f"{type(exc).__name__}: {exc}"})

    gfw_summary: dict[str, Any] | None = None
    gfw_token = (os.getenv("GFW_API_TOKEN") or "").strip()
    age_days = (datetime.now(timezone.utc) - target_dt).total_seconds() / 86400.0
    if query_gfw and gfw_token and age_days >= 5.0:
        try:
            m_cells, u_cells = query_gfw_sar_presence(gfw_token, aoi_geom, target_dt)
            gfw_summary = {
                "matched_sar_cells": len(m_cells),
                "unmatched_sar_cells": len(u_cells),
            }
        except Exception as exc:
            gfw_summary = {"error": f"{type(exc).__name__}: {exc}"}

    # Build strictly neutral factual text
    lines: list[str] = [
        f"Maritime Environmental & Traffic Observation Summary",
        f"Reference Location: {lat:.4f}°N, {lon:.4f}°E (radius {radius_km:.1f} km) | Reference Date: {date_str}",
    ]
    if claim_text.strip():
        lines.append(f"Reported Incident Context: {claim_text.strip()}")

    if local_runs:
        for r in local_runs:
            sp = r["nearby_spills"]
            sh = r["nearby_ships"]
            high_sp = [s for s in sp if s.get("confidence") == "high"]
            unmatched_sh = [v for v in sh if v.get("ais_status") == "ais_unmatched_vessel"]
            if sp:
                max_area = max(float(s.get("area_km2", 0.0)) for s in sp)
                lines.append(
                    f"- Processed pass {r['pass_id']} ({r['acq_rome']} / {r['acq_utc']}): "
                    f"{len(sp)} possible surface slick(s) observed within {radius_km:.1f} km "
                    f"(largest {max_area:.2f} km², high-confidence={len(high_sp)}) at {r['resolution_m']} m spacing."
                )
            else:
                lines.append(
                    f"- Processed pass {r['pass_id']} ({r['acq_rome']} / {r['acq_utc']}): "
                    f"no surface slick candidates observed above {r['resolution_m']} m / 0.15 km² threshold within {radius_km:.1f} km."
                )
            lines.append(
                f"  Vessel-like radar targets observed: {len(sh)} "
                f"(no AIS broadcast observed where AIS was timely: {len(unmatched_sh)})."
            )
    else:
        lines.append(
            "- No locally processed SAR output exists yet for this date/radius. "
            "Use one of the catalog passes below to process backscatter via openEO."
        )

    if catalog_passes:
        lines.append("Available Sentinel-1 IW GRD passes in window:")
        for cp in catalog_passes:
            if "error" in cp:
                lines.append(f"  - Catalog query error: {cp['error']}")
            else:
                cov = "covers target point" if cp["covers_exact_point"] else "partial/nearby"
                lines.append(f"  - {cp['pass_id']}: {cp['acq_rome']} ({cp['acq_utc']}) [{cov}]")

    if gfw_summary is not None:
        lines.append(f"Global Fishing Watch SAR presence cross-check: {json.dumps(gfw_summary)}")

    lines.append(
        "Technical caveats: Sentinel-1 IW GRD (~20 m effective resolution) detects surface roughness damping and "
        "metallic superstructures; low-wind calm zones (< 3 m/s) and biogenic films can mimic oil slicks, and "
        "small wooden/fiberglass craft may fall below detection threshold."
    )

    return {
        "location": {"lat": lat, "lon": lon, "radius_km": radius_km},
        "date": date_str,
        "local_runs": local_runs,
        "catalog_passes": catalog_passes,
        "gfw_summary": gfw_summary,
        "neutral_summary_text": "\n".join(lines),
    }


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    p = argparse.ArgumentParser(description="Neutral SAR maritime observation helper for incident reports")
    p.add_argument("--date", required=True, help="Target date YYYY-MM-DD")
    p.add_argument("--lat", required=True, type=float, help="Target latitude (decimal degrees)")
    p.add_argument("--lon", required=True, type=float, help="Target longitude (decimal degrees)")
    p.add_argument("--radius-km", type=float, default=25.0, help="Search radius in km (default 25)")
    p.add_argument("--window-days", type=int, default=3, help="Days before/after target date (default 3)")
    p.add_argument("--claim", type=str, default="", help="Optional reported event description")
    p.add_argument("--out-dir", type=Path, default=OUTPUT_DIR)
    p.add_argument("--no-catalog", action="store_true", help="Skip live CDSE catalog query")
    p.add_argument("--json", action="store_true", help="Print full JSON report instead of plain summary")
    args = p.parse_args(argv)

    rep = generate_factual_report(
        date_str=args.date,
        lat=args.lat,
        lon=args.lon,
        radius_km=args.radius_km,
        claim_text=args.claim,
        output_dir=args.out_dir,
        window_days=args.window_days,
        query_catalog=not args.no_catalog,
    )
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print(rep["neutral_summary_text"])
        if not rep["local_runs"] and rep["catalog_passes"]:
            first = next((c for c in rep["catalog_passes"] if "suggested_command" in c), None)
            if first:
                print("\nTo analyze the nearest pass locally:")
                print("  " + first["suggested_command"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
