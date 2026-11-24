"""SAR anomaly detectors (oil slicks and CFAR vessels)."""

from .oil_spill import OilSpillCandidate, detect_oil_spills
from .ship_cfar import ShipDetection, detect_ships_cfar

__all__ = [
    "OilSpillCandidate",
    "ShipDetection",
    "detect_oil_spills",
    "detect_ships_cfar",
]
