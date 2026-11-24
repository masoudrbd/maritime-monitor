"""Generate quicklook PNG maps for Sentinel-1 backscatter, slick candidates, and vessel detections."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.lines import Line2D
from matplotlib.patches import Polygon as MplPolygon
from pyproj import CRS, Transformer

from .ais import AISMatchReport
from .detectors.oil_spill import OilSpillCandidate
from .detectors.ship_cfar import ShipDetection
from .wind import WindAssessment


def render_quicklook(
    out_png: Path,
    vv_db: np.ndarray,
    ocean_mask: np.ndarray,
    transform,
    crs: CRS | str,
    spills: Iterable[OilSpillCandidate],
    ships: Iterable[ShipDetection],
    title: str,
    subtitle: str,
    wind: WindAssessment | None = None,
    ais_report: AISMatchReport | None = None,
    max_dim_px: int = 1600,
) -> Path:
    """Render an annotated quicklook PNG with WGS84 coordinates."""
    spills_list = list(spills)
    ships_list = list(ships)

    h, w = vv_db.shape
    step = max(1, int(max(h, w) // max_dim_px))
    vv_vis = vv_db[::step, ::step]
    ocean_vis = ocean_mask[::step, ::step]

    # Build RGB background: ocean VV in cool grayscale (-26..-4 dB), land muted warm gray
    norm = np.clip((vv_vis - (-26.0)) / 22.0, 0.0, 1.0)
    norm = np.where(np.isfinite(norm), norm, 0.0)
    rgb = np.stack([norm * 0.85, norm * 0.92, np.clip(norm * 1.05, 0.0, 1.0)], axis=-1)
    # Tint buffered land mask charcoal-olive so coastline is immediately legible
    rgb[~ocean_vis] = np.array([0.23, 0.24, 0.21], dtype=np.float32)

    crs_obj = CRS.from_user_input(crs)
    to_wgs = Transformer.from_crs(crs_obj, CRS.from_epsg(4326), always_xy=True)
    x0, y0 = transform.c, transform.f
    x1 = transform.c + w * transform.a
    y1 = transform.f + h * transform.e
    lon_min, lat_max = to_wgs.transform(x0, y0)
    lon_max, lat_min = to_wgs.transform(x1, y1)

    fig, ax = plt.subplots(figsize=(11, 8.5), dpi=150)
    fig.patch.set_facecolor("#0f1419")
    ax.set_facecolor("#0f1419")

    ax.imshow(
        rgb,
        extent=(lon_min, lon_max, lat_min, lat_max),
        origin="upper",
        aspect="auto",
    )

    conf_colors = {
        "high": "#ff3b5c",
        "medium": "#ff9f1c",
        "low": "#ffd166",
    }

    for sp in spills_list:
        col = conf_colors.get(sp.confidence, "#ffd166")
        geom = sp.geometry_wgs84
        polys = []
        if geom["type"] == "Polygon":
            polys = [geom["coordinates"]]
        elif geom["type"] == "MultiPolygon":
            polys = geom["coordinates"]
        for rings in polys:
            if not rings:
                continue
            outer = np.asarray(rings[0])
            patch = MplPolygon(
                outer,
                closed=True,
                edgecolor=col,
                facecolor=col,
                alpha=0.28,
                linewidth=1.8,
            )
            ax.add_patch(patch)
            ax.plot(outer[:, 0], outer[:, 1], color=col, linewidth=1.4)
        ax.text(
            sp.lon,
            sp.lat,
            f"{sp.area_km2:.2f} km² ({sp.confidence})",
            color=col,
            fontsize=8,
            fontweight="bold",
            ha="center",
            va="bottom",
            bbox=dict(boxstyle="round,pad=0.2", fc="#0f1419", ec=col, alpha=0.75, lw=0.8),
        )

    for sh in ships_list:
        if sh.ais_status.startswith("matched"):
            ax.scatter(sh.lon, sh.lat, s=36, marker="o", facecolors="none", edgecolors="#2ec4b6", linewidths=1.3, zorder=5)
        elif sh.ais_status == "dark_vessel_candidate":
            ax.scatter(sh.lon, sh.lat, s=55, marker="D", facecolors="#ff2a54", edgecolors="#ffffff", linewidths=0.8, zorder=6)
        else:
            ax.scatter(sh.lon, sh.lat, s=34, marker="^", facecolors="#7bdff2", edgecolors="#0f1419", linewidths=0.6, zorder=5)

    legend_handles = [
        Line2D([0], [0], color="#ff3b5c", lw=2.2, label=f"High-conf slick ({sum(1 for s in spills_list if s.confidence == 'high')})"),
        Line2D([0], [0], color="#ff9f1c", lw=2.2, label=f"Med-conf slick ({sum(1 for s in spills_list if s.confidence == 'medium')})"),
        Line2D([0], [0], marker="o", color="w", markerfacecolor="none", markeredgecolor="#2ec4b6", markersize=7, lw=0, label=f"AIS-matched vessel ({sum(1 for s in ships_list if s.ais_status.startswith('matched'))})"),
        Line2D([0], [0], marker="D", color="w", markerfacecolor="#ff2a54", markeredgecolor="#ffffff", markersize=7, lw=0, label=f"Dark vessel candidate ({sum(1 for s in ships_list if s.ais_status == 'dark_vessel_candidate')})"),
        Line2D([0], [0], marker="^", color="w", markerfacecolor="#7bdff2", markeredgecolor="#0f1419", markersize=7, lw=0, label=f"Unverified vessel ({sum(1 for s in ships_list if s.ais_status.startswith('unverified'))})"),
    ]
    leg = ax.legend(
        handles=legend_handles,
        loc="upper right",
        facecolor="#161d24",
        edgecolor="#334155",
        labelcolor="#e2e8f0",
        fontsize=8,
        framealpha=0.9,
    )
    leg.set_zorder(10)

    ax.set_title(title, color="#f8fafc", fontsize=12, fontweight="bold", loc="left", pad=16)
    ax.text(0.0, 1.01, subtitle, transform=ax.transAxes, color="#cbd5e1", fontsize=8.5, ha="left", va="bottom")
    ax.set_xlabel("Longitude (°E)", color="#cbd5e1", fontsize=9)
    ax.set_ylabel("Latitude (°N)", color="#cbd5e1", fontsize=9)
    ax.tick_params(colors="#94a3b8", labelsize=8)
    for spn in ax.spines.values():
        spn.set_edgecolor("#334155")

    footer_parts = ["Copernicus Sentinel-1 IW GRD (sigma0 VV/VH) | Land mask: Natural Earth 10m"]
    if wind is not None:
        footer_parts.append(f"Wind note: {wind.note}")
    if ais_report is not None:
        footer_parts.append(f"AIS ({ais_report.provider}): {ais_report.note}")
    fig.text(0.01, 0.01, "\n".join(footer_parts), color="#94a3b8", fontsize=7.2, va="bottom")

    plt.tight_layout(rect=(0.0, 0.05, 1.0, 0.98))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=150, facecolor=fig.get_facecolor())
    plt.close(fig)
    return out_png
