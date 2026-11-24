"""Combined multi-factor oil slick confidence scoring with transparent score breakdown."""

from __future__ import annotations

from typing import Any

from .config import LookalikeConfig
from .context import SlickContext
from .detectors.oil_spill import OilSpillCandidate
from .optical import OpticalAssessment
from .rain import RainAssessment
from .wind import WindAssessment


def apply_low_wind_policy(
    slick: OilSpillCandidate,
    local_wind: WindAssessment | None = None,
    scene_wind: WindAssessment | None = None,
    threshold_ms: float = 3.0,
) -> OilSpillCandidate:
    """Mark a slick `low_wind_unreliable` if scene or local wind is below threshold.

    Candidates stay in the data products; they must not be included in alerts.
    Local wind is recorded whenever a per-slick assessment is available.
    """
    local_ms = None
    if local_wind is not None and local_wind.wind_speed_ms is not None:
        local_ms = float(local_wind.wind_speed_ms)
    elif slick.local_wind_ms is not None:
        local_ms = float(slick.local_wind_ms)
    scene_ms = None
    if scene_wind is not None and scene_wind.wind_speed_ms is not None:
        scene_ms = float(scene_wind.wind_speed_ms)
    if local_ms is not None:
        slick.local_wind_ms = local_ms
    values = [v for v in (local_ms, scene_ms) if v is not None]
    unreliable = any(v < threshold_ms for v in values)
    slick.low_wind_unreliable = bool(unreliable)
    if unreliable:
        slick.low_wind_caveat = True
        used = local_ms if local_ms is not None else scene_ms
        note = (
            f"low_wind_unreliable: observed wind {used:.1f} m/s is below {threshold_ms:.1f} m/s "
            "(calm-sea look-alikes are common); retained in data only and not alerted"
        )
        if slick.caveat_note and "low_wind_unreliable" not in slick.caveat_note:
            slick.caveat_note = note + "; " + slick.caveat_note
        elif not slick.caveat_note:
            slick.caveat_note = note
    return slick


def score_slick_confidence(
    slick: OilSpillCandidate,
    wind: WindAssessment | None = None,
    rain: RainAssessment | None = None,
    optical: OpticalAssessment | None = None,
    context: SlickContext | None = None,
    cfg: LookalikeConfig | None = None,
    scene_wind: WindAssessment | None = None,
) -> OilSpillCandidate:
    """Compute itemized confidence_score [0..1] combining SAR + wind + rain + optical + context."""
    cfg = cfg or LookalikeConfig()

    # 1. SAR radiometric & morphometric baseline [0..0.75]
    contrast_pts = min(0.24, max(0.0, (slick.contrast_db - 3.0) / 6.0) * 0.24)
    vv_pts = min(0.16, max(0.0, (-slick.mean_vv_db - 19.0) / 6.0) * 0.16)
    edge_pts = min(0.12, max(0.0, slick.edge_sharpness_db_per_100m / 4.0) * 0.12)
    filament_pts = 0.16 * slick.filament_score
    area_pts = 0.07 if slick.area_km2 >= 0.4 else 0.03
    sar_base = contrast_pts + vv_pts + edge_pts + filament_pts + area_pts

    # 2. Wind adjustment
    wind_delta = 0.0
    if wind is not None and wind.wind_speed_ms is not None:
        ws = wind.wind_speed_ms
        if ws < cfg.low_wind_threshold_ms:
            wind_delta = -0.30
        elif ws > cfg.high_wind_threshold_ms:
            wind_delta = -0.12
        else:
            wind_delta = +0.06
    elif wind is not None and wind.low_wind_risk:
        wind_delta = -0.25

    # 3. Rain cell adjustment
    rain_delta = 0.0
    if rain is not None:
        if rain.imerg_status == "ok" and rain.precip_mm_hr is not None and rain.precip_mm_hr >= cfg.imerg_rain_threshold_mm_hr:
            rain_delta -= 0.25
        if rain.sar_rain_heuristic:
            rain_delta -= 0.18

    # 4. Chlorophyll / Optical adjustment
    optical_delta = 0.0
    if optical is not None:
        if optical.olci_status == "ok" and optical.bloom_risk:
            optical_delta -= 0.20
        if optical.s2_status == "confirmed_sheen":
            optical_delta += 0.14
        elif optical.s2_status == "clear_no_sheen":
            optical_delta -= 0.05

    # 5. Maritime context boosts
    context_delta = 0.0
    if context is not None:
        if context.vessel_trail_aligned:
            context_delta += 0.22
        elif context.nearest_ship_km is not None and context.nearest_ship_km <= cfg.ship_proximity_km:
            context_delta += 0.12
        if context.nearest_platform_km is not None and context.nearest_platform_km <= cfg.platform_proximity_km:
            context_delta += 0.10
        if context.in_shipping_lane:
            context_delta += 0.06
        context_delta = min(0.32, context_delta)

    total = max(0.0, min(1.0, sar_base + wind_delta + rain_delta + optical_delta + context_delta))
    label = "high" if total >= 0.68 else ("medium" if total >= 0.42 else "low")

    breakdown: dict[str, Any] = {
        "sar_baseline": round(sar_base, 3),
        "sar_components": {
            "contrast_db": round(contrast_pts, 3),
            "dark_vv": round(vv_pts, 3),
            "edge_sharpness": round(edge_pts, 3),
            "filament_shape": round(filament_pts, 3),
            "area": round(area_pts, 3),
        },
        "wind_delta": round(wind_delta, 3),
        "rain_delta": round(rain_delta, 3),
        "optical_delta": round(optical_delta, 3),
        "context_delta": round(context_delta, 3),
        "final_score": round(total, 3),
        "confidence": label,
    }

    enrichment: dict[str, Any] = {}
    caveats: list[str] = []
    if wind is not None:
        enrichment["wind"] = wind.to_dict()
        if wind.low_wind_risk:
            caveats.append("low wind (<3 m/s) increases calm-sea look-alike likelihood")
        elif wind.high_wind_risk:
            caveats.append("high wind (>10.5 m/s) can disperse oil and elevate sea clutter")
    if rain is not None:
        enrichment["rain"] = rain.to_dict()
        if rain.rain_cell_suspect:
            caveats.append("rain-cell indicators present (" + rain.note + ")")
    if optical is not None:
        enrichment["optical"] = optical.to_dict()
        if optical.bloom_risk:
            caveats.append(f"elevated OLCI chlorophyll ({optical.olci_chl_mg_m3:.1f} mg/m³) suggests possible biogenic film")
    if context is not None:
        enrichment["context"] = context.to_dict()

    slick.confidence_score = float(total)
    slick.confidence = label
    slick.low_wind_caveat = bool(wind.low_wind_risk) if wind is not None else slick.low_wind_caveat
    slick.score_breakdown = breakdown
    slick.enrichment = enrichment
    if caveats:
        slick.caveat_note = "; ".join(caveats)
    elif context is not None and context.vessel_trail_aligned:
        slick.caveat_note = f"Elongated slick aligned with detected vessel ({context.nearest_ship_id}); physical sampling required for legal confirmation."
    else:
        slick.caveat_note = "Multi-factor SAR assessment; biogenic films or local wind anomalies cannot be fully excluded without in-situ verification."

    if context is not None:
        slick.nearest_ship_km = context.nearest_ship_km
    apply_low_wind_policy(
        slick,
        local_wind=wind,
        scene_wind=scene_wind,
        threshold_ms=cfg.low_wind_threshold_ms,
    )
    return slick
