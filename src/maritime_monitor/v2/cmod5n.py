"""CMOD5.n (copied verbatim from maritime_monitor/wind.py; Hersbach 2010)."""
from __future__ import annotations
import numpy as np
# CMOD5.n 28 coefficients (Hersbach 2010 / Verhoef et al. 2008)
_CMOD5N_C = (
    0.0,
    -0.6878, -0.7957, 0.3380, -0.1728, 0.0000, 0.0040, 0.1103, 0.0159,
    6.7329, 2.7713, -2.2885, 0.4971, -0.7250, 0.0450,
    0.0066, 0.3222, 0.0120, 22.7000, 2.0813, 3.0000, 8.3659,
    -3.3428, 1.3236, 6.2437, 2.3893, 0.3249, 4.1590, 1.6930,
)


def cmod5n_forward(v: np.ndarray | float, phi_deg: np.ndarray | float, theta_deg: np.ndarray | float) -> np.ndarray:
    """Exact CMOD5.n forward GMF returning linear VV NRCS sigma0."""
    c = _CMOD5N_C
    v_arr = np.asarray(v, dtype=np.float64)
    phi_arr = np.asarray(phi_deg, dtype=np.float64)
    theta_arr = np.asarray(theta_deg, dtype=np.float64)

    dtor = 57.29577951
    x = (theta_arr - 40.0) / 25.0
    xx = x * x

    fi = phi_arr / dtor
    csfi = np.cos(fi)
    cs2fi = 2.0 * csfi * csfi - 1.0

    a0 = c[1] + c[2] * x + c[3] * xx + c[4] * x * xx
    a1 = c[5] + c[6] * x
    a2 = c[7] + c[8] * x
    gam = c[9] + c[10] * x + c[11] * xx
    s0 = c[12] + c[13] * x

    s = a2 * v_arr
    s_safe = np.maximum(s, s0)
    a3 = 1.0 / (1.0 + np.exp(-s_safe))
    below = s < s0
    if np.any(below):
        ratio = np.clip(s / np.maximum(s0, 1e-6), 1e-9, 1.0)
        a3 = np.where(below, a3 * np.power(ratio, s0 * (1.0 - a3)), a3)

    b0 = np.power(a3, gam) * np.power(10.0, a0 + a1 * v_arr)

    b1 = c[15] * v_arr * (0.5 + x - np.tanh(4.0 * (x + c[16] + c[17] * v_arr)))
    b1 = (c[14] * (1.0 + x) - b1) / (np.exp(0.34 * (v_arr - c[18])) + 1.0)

    y0 = c[19]
    pn = c[20]
    a_coef = y0 - (y0 - 1.0) / pn
    b_coef = 1.0 / (pn * (y0 - 1.0) ** 2)

    v0 = c[21] + c[22] * x + c[23] * xx
    d1 = c[24] + c[25] * x + c[26] * xx
    d2 = c[27] + c[28] * x
    v2 = v_arr / v0 + 1.0
    v2 = np.where(v2 < y0, a_coef + b_coef * np.power(v2 - 1.0, pn), v2)
    b2 = (-d1 + d2 * v2) * np.exp(-v2)

    return b0 * np.power(np.maximum(1.0 + b1 * csfi + b2 * cs2fi, 1e-6), 1.6)


def cmod5n_inverse(
    sigma0_lin: np.ndarray | float,
    phi_deg: np.ndarray | float,
    theta_deg: np.ndarray | float,
    iterations: int = 16,
) -> np.ndarray:
    """Invert CMOD5.n via vectorized bisection over [0.1, 40.0] m/s."""
    obs = np.asarray(sigma0_lin, dtype=np.float64)
    lo = np.full_like(obs, 0.1, dtype=np.float64)
    hi = np.full_like(obs, 40.0, dtype=np.float64)
    for _ in range(iterations):
        mid = 0.5 * (lo + hi)
        pred = cmod5n_forward(mid, phi_deg, theta_deg)
        lo = np.where(pred < obs, mid, lo)
        hi = np.where(pred >= obs, mid, hi)
    return 0.5 * (lo + hi)


