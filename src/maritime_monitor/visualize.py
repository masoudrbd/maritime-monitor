"""Cartographic quicklooks and georeferenced radar overlays for the Maritime Environmental Monitor."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np
from matplotlib.lines import Line2D
from matplotlib.patches import FancyArrowPatch, Polygon as MplPolygon, Rectangle
from matplotlib.patheffects import withStroke
from pyproj import CRS, Transformer
from shapely.geometry import box, shape
from shapely.geometry.base import BaseGeometry

from .ais import AISMatchReport
from .config import PRODUCT_NAME, USER_TZ
from .detectors.oil_spill import OilSpillCandidate
from .detectors.ship_cfar import ShipDetection
from .wind import WindAssessment

# Cartographic palette (print-friendly, not neon)
OCEAN_FALLBACK = "#d5dee6"
LAND_FILL = "#e4d9c8"
LAND_EDGE = "#8a7d6b"
SAR_LAND = "#cbbfae"
HIGH_FILL = "#c0392b"
HIGH_EDGE = "#8b1e14"
MED_FILL = "#d68910"
MED_EDGE = "#8a5a08"
SHIP_MATCHED = "#1a7a6d"
SHIP_NO_AIS = "#6c3483"
SHIP_UNVERIFIED = "#1f4e79"
SHIP_OTHER = "#4a5568"
BANNER_BG = "#f4d35e"
BANNER_FG = "#3b2f0b"
INK = "#1b1f24"
MUTED = "#4a5568"
PAPER = "#f4f1ea"
GRID = "#9aa7b2"


def _to_wgs_extent(transform, crs, width: int, height: int) -> tuple[float, float, float, float]:
    crs_obj = CRS.from_user_input(crs)
    to_wgs = Transformer.from_crs(crs_obj, CRS.from_epsg(4326), always_xy=True)
    x0, y0 = transform.c, transform.f
    x1 = transform.c + width * transform.a
    y1 = transform.f + height * transform.e
    lon_a, lat_a = to_wgs.transform(x0, y0)
    lon_b, lat_b = to_wgs.transform(x1, y1)
    west, east = (lon_a, lon_b) if lon_a <= lon_b else (lon_b, lon_a)
    south, north = (lat_a, lat_b) if lat_a <= lat_b else (lat_b, lat_a)
    return west, south, east, north


def _sar_grey_rgb(vv_db: np.ndarray, ocean_mask: np.ndarray | None, max_dim_px: int) -> tuple[np.ndarray, np.ndarray | None, int]:
    h, w = vv_db.shape
    step = max(1, int(math.ceil(max(h, w) / max_dim_px)))
    vv = vv_db[::step, ::step]
    mask = ocean_mask[::step, ::step] if ocean_mask is not None else None
    finite = np.isfinite(vv)
    if mask is not None:
        sample = finite & mask
    else:
        sample = finite
    if sample.any():
        lo, hi = np.percentile(vv[sample], [5, 95])
        if not np.isfinite(lo) or not np.isfinite(hi) or hi - lo < 1.0:
            lo, hi = -26.0, -5.0
    else:
        lo, hi = -26.0, -5.0
    norm = np.clip((vv - lo) / (hi - lo), 0.0, 1.0)
    norm = np.where(np.isfinite(norm), norm, 0.35)
    rgb = np.stack([norm, norm, norm], axis=-1)
    if mask is not None:
        land = ~mask
        rgb[land] = np.array([0.80, 0.75, 0.68])
    return rgb, mask, step


def _poly_rings(geom: dict | BaseGeometry) -> list[np.ndarray]:
    if isinstance(geom, BaseGeometry):
        g = geom
    else:
        try:
            g = shape(geom)
        except Exception:
            return []
    rings: list[np.ndarray] = []
    if g.geom_type == "Polygon":
        rings.append(np.asarray(g.exterior.coords))
    elif g.geom_type == "MultiPolygon":
        for part in g.geoms:
            rings.append(np.asarray(part.exterior.coords))
    return rings


def _ais_bucket(status: str | None) -> str:
    s = (status or "").lower()
    if s.startswith("matched") or s == "ais_matched":
        return "matched"
    if s in {"no_ais_broadcast_observed", "dark_vessel_candidate"} or "dark" in s:
        return "no_ais"
    if s == "ais_only":
        return "ais_only"
    return "unverified"


def _ship_style(bucket: str) -> dict:
    if bucket == "matched":
        return dict(s=22, marker="o", facecolors=SHIP_MATCHED, edgecolors="white", linewidths=0.5, zorder=6)
    if bucket == "no_ais":
        return dict(s=26, marker="s", facecolors=SHIP_NO_AIS, edgecolors="white", linewidths=0.5, zorder=7)
    if bucket == "ais_only":
        return dict(s=18, marker="o", facecolors="none", edgecolors=SHIP_OTHER, linewidths=0.9, zorder=5)
    return dict(s=16, marker="^", facecolors=SHIP_UNVERIFIED, edgecolors="white", linewidths=0.4, zorder=5)


def _scale_bar(ax, west: float, south: float, east: float, north: float, length_km: float | None = None) -> None:
    width_km = (east - west) * 111.32 * math.cos(math.radians(0.5 * (south + north)))
    if length_km is None:
        for cand in (100, 50, 25, 20, 10, 5):
            if cand < 0.28 * width_km:
                length_km = float(cand)
                break
        else:
            length_km = max(2.0, width_km * 0.2)
    lat0 = south + 0.045 * (north - south)
    lon0 = west + 0.05 * (east - west)
    dlon = length_km / (111.32 * max(0.2, math.cos(math.radians(lat0))))
    tick = 0.006 * (north - south)
    ax.plot([lon0, lon0 + dlon], [lat0, lat0], color=INK, lw=2.0, solid_capstyle="butt", zorder=13)
    ax.plot([lon0, lon0], [lat0 - tick, lat0 + tick], color=INK, lw=1.4, zorder=13)
    ax.plot([lon0 + dlon, lon0 + dlon], [lat0 - tick, lat0 + tick], color=INK, lw=1.4, zorder=13)
    ax.text(
        lon0 + 0.5 * dlon,
        lat0 + 1.6 * tick,
        f"{length_km:g} km",
        ha="center",
        va="bottom",
        fontsize=7,
        color=INK,
        zorder=13,
        path_effects=[withStroke(linewidth=2.4, foreground="white")],
    )


def _north_arrow(ax, west: float, south: float, east: float, north: float) -> None:
    x = east - 0.07 * (east - west)
    y = north - 0.14 * (north - south)
    dy = 0.07 * (north - south)
    ax.annotate(
        "",
        xy=(x, y + dy),
        xytext=(x, y),
        arrowprops=dict(arrowstyle="-|>", color=INK, lw=1.2),
        zorder=13,
    )
    ax.text(x, y + dy + 0.01 * (north - south), "N", ha="center", va="bottom", fontsize=8, fontweight="bold", color=INK, zorder=13)


def _format_clock(acq_utc: datetime | None) -> str:
    if acq_utc is None:
        return ""
    if acq_utc.tzinfo is None:
        acq_utc = acq_utc.replace(tzinfo=timezone.utc)
    rome = acq_utc.astimezone(USER_TZ)
    utc = acq_utc.astimezone(timezone.utc)
    return f"{rome.strftime('%-d %b %Y  %H:%M %Z')}  |  {utc.strftime('%H:%M UTC')}"


def _draw_land(ax, land_geom: BaseGeometry | None, zorder: int = 3) -> None:
    if land_geom is None or land_geom.is_empty:
        return
    geoms = list(land_geom.geoms) if land_geom.geom_type == "MultiPolygon" else [land_geom]
    for g in geoms:
        if g.is_empty or g.geom_type not in {"Polygon", "MultiPolygon"}:
            continue
        for part in g.geoms if g.geom_type == "MultiPolygon" else [g]:
            try:
                xs, ys = part.exterior.xy
            except Exception:
                continue
            ax.fill(xs, ys, facecolor=LAND_FILL, edgecolor=LAND_EDGE, linewidth=0.4, zorder=zorder)


def render_radar_overlay(
    out_png: Path,
    bounds_wgs84: tuple[float, float, float, float],
    vv_db: np.ndarray | None = None,
    ocean_mask: np.ndarray | None = None,
    transform=None,
    crs=None,
    land_geom: BaseGeometry | None = None,
    max_dim_px: int = 2048,
) -> tuple[Path, dict[str, float]]:
    """Write a north-up EPSG:4326 PNG suitable for a Leaflet image overlay. No labels."""
    west, south, east, north = bounds_wgs84
    if vv_db is not None and transform is not None and crs is not None:
        west, south, east, north = _to_wgs_extent(transform, crs, vv_db.shape[1], vv_db.shape[0])
        rgb, _, _ = _sar_grey_rgb(vv_db, ocean_mask, max_dim_px)
        has_sar = True
    else:
        rgb = None
        has_sar = False

    aspect = max(0.3, (north - south) / max(1e-6, (east - west)))
    width_in = 8.0
    fig = plt.figure(figsize=(width_in, width_in * aspect), dpi=max(120, int(max_dim_px / width_in)))
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(west, east)
    ax.set_ylim(south, north)
    ax.set_aspect("equal", adjustable="box")
    ax.axis("off")
    ax.set_facecolor(OCEAN_FALLBACK)
    if has_sar and rgb is not None:
        ax.imshow(rgb, extent=(west, east, south, north), origin="upper", aspect="equal", zorder=1, interpolation="bilinear")
    _draw_land(ax, land_geom, zorder=2 if not has_sar else 3)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=fig.dpi, facecolor=OCEAN_FALLBACK, pad_inches=0)
    plt.close(fig)
    bounds = {"west": round(west, 6), "south": round(south, 6), "east": round(east, 6), "north": round(north, 6), "crs": "EPSG:4326"}
    return out_png, bounds


def render_quicklook(
    out_png: Path,
    spills: Iterable[OilSpillCandidate] | Iterable[dict],
    ships: Iterable[ShipDetection] | Iterable[dict],
    *,
    acq_utc: datetime | None = None,
    pass_id: str = "",
    aoi_name: str = "",
    vv_db: np.ndarray | None = None,
    ocean_mask: np.ndarray | None = None,
    transform=None,
    crs=None,
    bounds_wgs84: tuple[float, float, float, float] | None = None,
    land_geom: BaseGeometry | None = None,
    wind: WindAssessment | None = None,
    ais_report: AISMatchReport | None = None,
    title: str | None = None,
    subtitle: str | None = None,
    max_dim_px: int = 2000,
    # unused legacy kwargs accepted so older call sites don't break
    **_legacy,
) -> Path:
    """Render a cartographic quicklook: grey SAR (or a land/ocean fallback), IDs, side table, scale, grid."""
    spill_rows = [_as_slick(s) for s in spills]
    ship_rows = [_as_ship(s) for s in ships]

    # Only high + medium on the map (still listed after coastal filtering by the caller)
    visible = [s for s in spill_rows if s["confidence"] in {"high", "medium"}]
    visible.sort(key=lambda s: (0 if s["confidence"] == "high" else 1, -s["area_km2"]))
    # Same geometry as the side table: rows from y=0.915 step 0.024, stop above 0.36
    n_table = 0
    y_probe = 0.915
    while y_probe - 0.024 >= 0.36 and n_table < len(visible):
        n_table += 1
        y_probe -= 0.024
    for i, s in enumerate(visible, start=1):
        s["map_id"] = i
        s["label"] = i <= n_table

    if vv_db is not None and transform is not None and crs is not None:
        west, south, east, north = _to_wgs_extent(transform, crs, vv_db.shape[1], vv_db.shape[0])
        rgb, _, _ = _sar_grey_rgb(vv_db, ocean_mask, max_dim_px)
        has_sar = True
    else:
        rgb = None
        has_sar = False
        if bounds_wgs84 is not None:
            west, south, east, north = bounds_wgs84
        else:
            west, south, east, north = _bounds_from_features(spill_rows, ship_rows, land_geom)

    # pad slightly
    pad_x = 0.02 * (east - west or 1)
    pad_y = 0.02 * (north - south or 1)
    west, east = west - pad_x, east + pad_x
    south, north = south - pad_y, north + pad_y

    scene_ws = None
    if wind is not None:
        scene_ws = wind.wind_speed_ms
    low_wind = bool(wind.low_wind_risk) if wind is not None else any(s.get("low_wind_unreliable") for s in spill_rows)
    if scene_ws is not None and scene_ws < 3.0:
        low_wind = True

    fig = plt.figure(figsize=(13.4, 8.6), dpi=150)
    fig.patch.set_facecolor(PAPER)
    # Map takes the left ~72%; table on the right
    ax = fig.add_axes([0.055, 0.10, 0.62, 0.78])
    ax_tab = fig.add_axes([0.70, 0.10, 0.28, 0.78])
    ax_tab.axis("off")
    ax.set_facecolor(OCEAN_FALLBACK)

    if has_sar and rgb is not None:
        ax.imshow(rgb, extent=(west, east, south, north), origin="upper", aspect="equal", zorder=1, interpolation="bilinear")
    _draw_land(ax, land_geom, zorder=2 if not has_sar else 4)

    # Slicks
    for s in visible:
        col_f = HIGH_FILL if s["confidence"] == "high" else MED_FILL
        col_e = HIGH_EDGE if s["confidence"] == "high" else MED_EDGE
        for ring in _poly_rings(s["geometry"]):
            if len(ring) < 3:
                continue
            ax.add_patch(
                MplPolygon(
                    ring,
                    closed=True,
                    facecolor=col_f,
                    edgecolor=col_e,
                    alpha=0.38,
                    linewidth=0.7,
                    zorder=5,
                )
            )
        if s.get("label"):
            ax.text(
                s["lon"],
                s["lat"],
                str(s["map_id"]),
                fontsize=6.5,
                fontweight="bold",
                color=INK,
                ha="center",
                va="center",
                zorder=8,
                path_effects=[withStroke(linewidth=2.2, foreground="white")],
            )

    # Ships
    buckets = {"matched": 0, "no_ais": 0, "unverified": 0, "ais_only": 0}
    for sh in ship_rows:
        b = _ais_bucket(sh.get("ais_status"))
        buckets[b] = buckets.get(b, 0) + 1
        ax.scatter(sh["lon"], sh["lat"], **_ship_style(b))

    ax.set_xlim(west, east)
    ax.set_ylim(south, north)
    ax.set_aspect("equal", adjustable="box")
    ax.grid(True, which="major", color=GRID, linestyle="--", linewidth=0.45, alpha=0.7, zorder=2)
    ax.xaxis.set_major_locator(mticker.MaxNLocator(6))
    ax.yaxis.set_major_locator(mticker.MaxNLocator(6))
    ax.xaxis.set_major_formatter(mticker.FormatStrFormatter("%.2f°"))
    ax.yaxis.set_major_formatter(mticker.FormatStrFormatter("%.2f°"))
    ax.tick_params(colors=MUTED, labelsize=7.5, length=3)
    ax.set_xlabel("Longitude", color=MUTED, fontsize=8)
    ax.set_ylabel("Latitude", color=MUTED, fontsize=8)
    for spn in ax.spines.values():
        spn.set_edgecolor("#b0a999")
        spn.set_linewidth(0.6)

    _scale_bar(ax, west, south, east, north)
    _north_arrow(ax, west, south, east, north)

    n_high = sum(1 for s in visible if s["confidence"] == "high")
    n_med = sum(1 for s in visible if s["confidence"] == "medium")

    clock = _format_clock(acq_utc)
    if title is None:
        title = PRODUCT_NAME
        if pass_id:
            title = f"{PRODUCT_NAME}  ·  {pass_id}"
    if subtitle is None:
        bits = [b for b in (clock, aoi_name) if b]
        subtitle = "   ·   ".join(bits)

    fig.text(0.055, 0.965, title, fontsize=13, fontweight="bold", color=INK, ha="left", va="top")
    fig.text(0.055, 0.935, subtitle, fontsize=8.5, color=MUTED, ha="left", va="top")

    if low_wind:
        ws_txt = f"{scene_ws:.1f} m/s" if scene_ws is not None else "below 3 m/s"
        banner = (
            f"LOW WIND ({ws_txt}) — slick candidates are not alerted. "
            "Calm seas often produce dark look-alikes; values are kept in the data only."
        )
        fig.patches.append(
            Rectangle(
                (0.055, 0.888),
                0.62,
                0.032,
                transform=fig.transFigure,
                facecolor=BANNER_BG,
                edgecolor="#c9a227",
                linewidth=0.6,
                zorder=20,
            )
        )
        fig.text(0.36, 0.904, banner, fontsize=7.2, color=BANNER_FG, ha="center", va="center", fontweight="bold", zorder=21)

    # Side table
    ax_tab.set_xlim(0, 1)
    ax_tab.set_ylim(0, 1)
    ax_tab.text(0.0, 0.98, "Slick catalogue", fontsize=9, fontweight="bold", color=INK, va="top")
    ax_tab.text(0.0, 0.945, "ID   km²    conf    wind    ship", fontsize=6.4, color=MUTED, family="monospace", va="top")
    ax_tab.plot([0, 1], [0.932, 0.932], color="#c8c0b2", lw=0.5, transform=ax_tab.transAxes, clip_on=False)

    y = 0.915
    dy = 0.024
    table_floor = 0.36  # leave room for the legend
    shown: list[dict] = []
    for s in visible:
        if y - dy < table_floor:
            break
        wind_s = "—" if s.get("local_wind_ms") is None else f"{s['local_wind_ms']:.1f}"
        ship_s = "—" if s.get("nearest_ship_km") is None else f"{s['nearest_ship_km']:.1f}"
        conf = "H" if s["confidence"] == "high" else "M"
        line = f"{s['map_id']:>2}  {s['area_km2']:6.2f}  {conf:^4}  {wind_s:>5}  {ship_s:>5}"
        color = HIGH_EDGE if s["confidence"] == "high" else MED_EDGE
        ax_tab.text(0.0, y, line, fontsize=6.3, family="monospace", color=color, va="top")
        shown.append(s)
        s["label"] = True
        y -= dy
    for s in visible:
        if s not in shown:
            s["label"] = False
    leftover = len(visible) - len(shown)
    if leftover:
        ax_tab.text(
            0.0,
            y,
            f"… {leftover} more medium/high slicks in detections_web.geojson",
            fontsize=6.2,
            color=MUTED,
            va="top",
        )

    # Symbol legend (fixed at the bottom of the side panel, off the map)
    y = 0.30
    ax_tab.plot([0, 1], [y + 0.025, y + 0.025], color="#c8c0b2", lw=0.5, transform=ax_tab.transAxes, clip_on=False)
    ax_tab.text(0.0, y, "Legend", fontsize=8, fontweight="bold", color=INK, va="top")
    y -= 0.035
    items = [
        (HIGH_EDGE, f"High-confidence slick ({n_high})", "slick"),
        (MED_EDGE, f"Medium-confidence slick ({n_med})", "slick"),
        (SHIP_MATCHED, f"AIS-matched vessel ({buckets['matched']})", "o"),
        (SHIP_NO_AIS, f"No AIS broadcast observed ({buckets['no_ais']})", "s"),
        (SHIP_UNVERIFIED, f"Unverified vessel ({buckets['unverified']})", "^"),
    ]
    for color, label, kind in items:
        if kind == "slick":
            ax_tab.add_patch(Rectangle((0.0, y - 0.018), 0.06, 0.016, facecolor=color, edgecolor=color, alpha=0.7, transform=ax_tab.transAxes, clip_on=False))
        else:
            ax_tab.scatter(0.03, y - 0.008, marker=kind, s=28, c=color, edgecolors="white", linewidths=0.4, transform=ax_tab.transAxes, clip_on=False, zorder=5)
        ax_tab.text(0.09, y - 0.01, label, fontsize=6.3, color=INK, va="center")
        y -= 0.032

    footnote = [
        "Backdrop: Sentinel-1 IW GRD σ⁰ VV (dB stretch)" if has_sar else "Backdrop: land/ocean fallback (SAR raster not available for this render)",
        "Land: GSHHG full-resolution coastline + OSM tidal flats / mud, 1 km coastal buffer",
        "Low-confidence slicks are omitted from the map; all candidates remain in detections.geojson.",
    ]
    if wind is not None and wind.note:
        footnote.append(f"Wind: {wind.note}")
    fig.text(0.055, 0.035, "\n".join(footnote), fontsize=6.2, color=MUTED, va="center", ha="left")

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=150, facecolor=fig.get_facecolor())
    plt.close(fig)
    return out_png


def _as_slick(obj) -> dict:
    if isinstance(obj, OilSpillCandidate):
        return {
            "detection_id": obj.detection_id,
            "lon": obj.lon,
            "lat": obj.lat,
            "area_km2": obj.area_km2,
            "confidence": obj.confidence,
            "local_wind_ms": obj.local_wind_ms,
            "nearest_ship_km": obj.nearest_ship_km,
            "low_wind_unreliable": obj.low_wind_unreliable,
            "geometry": obj.geometry_wgs84,
        }
    props = obj.get("properties") or obj
    geom = obj.get("geometry") or props.get("geometry")
    # enrichment fallbacks
    wind_ms = props.get("local_wind_ms")
    if wind_ms is None:
        wind_ms = ((props.get("lookalike_factors") or {}).get("wind") or {}).get("wind_speed_ms")
    ship_km = props.get("nearest_ship_km")
    if ship_km is None:
        ship_km = ((props.get("lookalike_factors") or {}).get("context") or {}).get("nearest_ship_km")
    return {
        "detection_id": props.get("detection_id") or props.get("id") or "",
        "lon": float(props.get("lon") or 0.0),
        "lat": float(props.get("lat") or 0.0),
        "area_km2": float(props.get("area_km2") or 0.0),
        "confidence": props.get("confidence") or "low",
        "local_wind_ms": float(wind_ms) if wind_ms is not None else None,
        "nearest_ship_km": float(ship_km) if ship_km is not None else None,
        "low_wind_unreliable": bool(props.get("low_wind_unreliable")),
        "geometry": geom,
    }


def _as_ship(obj) -> dict:
    if isinstance(obj, ShipDetection):
        return {"lon": obj.lon, "lat": obj.lat, "ais_status": obj.ais_status, "detection_id": obj.detection_id}
    props = obj.get("properties") or obj
    geom = obj.get("geometry") or {}
    coords = geom.get("coordinates") if isinstance(geom, dict) else None
    lon = props.get("lon")
    lat = props.get("lat")
    if lon is None and coords:
        lon, lat = coords[0], coords[1]
    return {
        "lon": float(lon or 0.0),
        "lat": float(lat or 0.0),
        "ais_status": props.get("ais_status") or "",
        "detection_id": props.get("detection_id") or props.get("id") or "",
    }


def _bounds_from_features(spills, ships, land_geom) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []
    for s in spills + ships:
        if s.get("lon") and s.get("lat"):
            xs.append(float(s["lon"]))
            ys.append(float(s["lat"]))
        geom = s.get("geometry")
        if geom:
            try:
                b = shape(geom).bounds
                xs.extend([b[0], b[2]])
                ys.extend([b[1], b[3]])
            except Exception:
                pass
    if land_geom is not None and not land_geom.is_empty and xs:
        # do not expand to the whole gulf land file; clip land to padded data bounds later
        pass
    if not xs:
        return 55.1, 25.75, 57.15, 27.05
    return min(xs), min(ys), max(xs), max(ys)
