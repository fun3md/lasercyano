"""
cyano_physics.py
----------------
Physical model of a laser-exposed cyanotype, fitted to the calibration scan.

    1. Dose is additive. Every burned pixel deposits UV energy with a
       Gaussian footprint (beam + lateral scatter in the paper), and
       overlapping footprints sum (reciprocity):
           dose = burn (*) PSF
       Dose units: 1.0 = a solid area burned at full power at the
       calibration DPI.
    2. Photochemistry is not additive. The fraction of sensitizer that
       ends up as Prussian blue after washing follows an S-shaped
       characteristic (H&D) curve, with a toe because weakly exposed
       areas wash out and a shoulder at saturation:
           phi = dose^g / (dose^g + d50^g)
    3. Pigment absorbs by Beer-Lambert, so the optical density is
       proportional to the amount of pigment:
           R_c = paper_c * 10^(-A_c * phi)        (per colour channel)
    4. The eye and the scanner average reflectance in linear light, so
       sub-pixel detail is averaged after step 3, not before.

The free parameters (PSF sigma, d50, gamma) are fitted so that dithered
flat patches reproduce the measured scan, which is the calibration
gradient. The pigment's luminance density comes from the scan's
paper-to-Dmax range, and the colour from a reference Prussian-blue
hue (see lasercyano_defaults.cyano_dmax_rgb / paper_rgb).

The simulation runs on a supersampled grid because printed dots are
only ~3 pixels wide at 390 dpi; evaluating the nonlinear response only
at pixel centres misses where neighbouring dots merge.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Dict, Sequence, Tuple

import cv2
import numpy as np
from scipy.optimize import least_squares

import lasercyano_cache as lcache
import dither_image as di

SUPERSAMPLE = 2  # sub-pixels per pixel along each axis, used for fitting and simulation


# ---------------------------------------------------------------------------
# Colour helpers
# ---------------------------------------------------------------------------

_REC709 = np.array([0.2126, 0.7152, 0.0722])


def srgb_to_linear(v):
    v = np.asarray(v, dtype=np.float64)
    return np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)


def linear_to_srgb(v):
    v = np.clip(np.asarray(v, dtype=np.float64), 0.0, 1.0)
    return np.where(v <= 0.0031308, v * 12.92, 1.055 * np.power(v, 1 / 2.4) - 0.055)


def pigment_absorbance(paper_rgb, dmax_rgb, luminance_density: float) -> np.ndarray:
    """Per-channel optical density of fully converted pigment.

    The hue (ratio of densities between R, G and B) comes from the
    reference paper/Dmax colours. The overall strength is scaled so the
    luminance density matches the measured one.
    """
    paper = srgb_to_linear(np.asarray(paper_rgb) / 255.0)
    dmax = srgb_to_linear(np.asarray(dmax_rgb) / 255.0)
    shape = np.log10(paper / np.maximum(dmax, 1e-6))
    shape = shape / shape.max()
    y_paper = paper @ _REC709
    target = y_paper * 10 ** (-luminance_density)
    lo, hi = 0.0, 20.0  # bisection on the scale: luminance falls monotonically with it
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if (paper * 10 ** (-mid * shape)) @ _REC709 > target:
            lo = mid
        else:
            hi = mid
    return shape * 0.5 * (lo + hi)


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ExposureModel:
    sigma_px: float      # PSF sigma in calibration pixels
    d50: float           # dose giving half conversion (1.0 = solid full burn)
    gamma: float         # H&D contrast
    a_pigment: float     # luminance density of fully converted pigment
    cal_dpi: float
    rms: float           # fit error vs. scan, in sRGB gray levels

    @property
    def sigma_mm(self) -> float:
        return self.sigma_px * 25.4 / self.cal_dpi

    def phi(self, dose):
        dose = np.maximum(np.asarray(dose, dtype=np.float64), 1e-12)
        return 1.0 / (1.0 + (self.d50 / dose) ** self.gamma)

    def describe(self) -> str:
        return (f"PSF sigma {self.sigma_mm:.3f} mm, d50 {self.d50:.3f}, gamma {self.gamma:.2f}, "
                f"pigment density {self.a_pigment:.2f}, fit RMS {self.rms:.1f} gray levels")


def _fine_gaussian(shape, sigma_fine):
    """Periodic, real-space-sampled Gaussian (sum 1) on a grid of `shape`."""
    h, w = shape
    yy = np.minimum(np.arange(h), h - np.arange(h))[:, None].astype(np.float64)
    xx = np.minimum(np.arange(w), w - np.arange(w))[None, :].astype(np.float64)
    g = np.exp(-(yy ** 2 + xx ** 2) / (2.0 * sigma_fine ** 2))
    return g / g.sum()


def _measured_tone(lut_csv_path: str, levels: np.ndarray):
    """Linear reflectance relative to paper at each digital level, plus density range."""
    x, y = lcache._read_scan_csv(lut_csv_path)
    gray = np.array([y[np.abs(x - v) <= 2.0].mean() for v in levels])
    rel = srgb_to_linear(gray / 255.0)
    rel = rel / rel[-1]
    return rel, float(np.log10(1.0 / rel[0]))


def fit_exposure_model(lut_csv_path: str, blue_noise_path: str, power_levels: Sequence[float],
                       cal_dpi: float, s: int = SUPERSAMPLE) -> ExposureModel:
    """Fit PSF sigma, d50 and gamma to the calibration gradient scan.

    Assumes the scan gray values are sRGB-encoded, that the calibration
    gradient was dithered with the same noise and power levels, and that
    it was printed at `cal_dpi`.
    """
    levels = np.arange(0, 256, 16, dtype=np.float64)
    levels[-1] = 255.0
    meas_rel, a_total = _measured_tone(lut_csv_path, levels)
    meas_enc = linear_to_srgb(meas_rel) * 255.0

    noise = lcache.get_blue_noise_u8(blue_noise_path)
    burns = []
    for v in levels:
        out = di.blue_noise_dither(np.full(noise.shape, int(v), np.uint8), noise, power_levels)
        burn = 1.0 - out.astype(np.float64) / 255.0
        burns.append(np.kron(burn, np.ones((s, s))))  # exact pixel boxes on the fine grid
    spectra = np.fft.rfft2(np.array(burns))
    fine_shape = burns[0].shape

    def tone(params):
        sigma_px, log_d50, gamma = params
        g = np.fft.rfft2(_fine_gaussian(fine_shape, sigma_px * s))
        dose = np.maximum(np.fft.irfft2(spectra * g, s=fine_shape), 1e-12)
        d50 = 10.0 ** log_d50
        phi = 1.0 / (1.0 + (d50 / dose) ** gamma)
        phi_full = 1.0 / (1.0 + d50 ** gamma)
        a = a_total / phi_full  # full burn reproduces the measured Dmax
        return (10.0 ** (-a * phi)).mean(axis=(1, 2)), a

    def resid(params):
        return linear_to_srgb(tone(params)[0]) * 255.0 - meas_enc

    lb, ub = [0.3, -3.0, 0.5], [6.0, 0.3, 12.0]
    # Coarse grid, then refine the best few.
    grid = [(sg, ld, gm) for sg in (0.5, 0.9, 1.5, 2.5) for ld in (-2.0, -1.0, -0.4) for gm in (1.5, 4.0)]
    scored = sorted(grid, key=lambda p: float(np.sum(resid(p) ** 2)))
    best = None
    for x0 in scored[:2]:
        r = least_squares(resid, x0, bounds=(lb, ub), x_scale=[0.5, 0.5, 1.0], max_nfev=40)
        if best is None or r.cost < best.cost:
            best = r
    sigma_px, log_d50, gamma = best.x
    _, a = tone(best.x)
    return ExposureModel(
        sigma_px=float(sigma_px), d50=float(10.0 ** log_d50), gamma=float(gamma),
        a_pigment=float(a), cal_dpi=float(cal_dpi),
        rms=float(np.sqrt(np.mean(best.fun ** 2))),
    )


_MODEL_CACHE: Dict[Tuple, ExposureModel] = {}
_MODEL_LOCK = threading.Lock()


def get_exposure_model(lut_csv_path: str, blue_noise_path: str, power_levels: Sequence[float],
                       cal_dpi: float) -> ExposureModel:
    """Cached `fit_exposure_model` (the fit takes a few seconds)."""
    key = (lcache._key(lut_csv_path), lcache._key(blue_noise_path),
           tuple(np.round(np.sort(np.asarray(power_levels, dtype=float)), 4)), float(cal_dpi))
    with _MODEL_LOCK:
        hit = _MODEL_CACHE.get(key)
    if hit is not None:
        return hit
    model = fit_exposure_model(lut_csv_path, blue_noise_path, power_levels, cal_dpi)
    with _MODEL_LOCK:
        _MODEL_CACHE[key] = model
    return model


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------

def simulate_print_rgb(bitmap: np.ndarray, model: ExposureModel, target_dpi: float,
                       paper_rgb, dmax_rgb, s: int = SUPERSAMPLE) -> np.ndarray:
    """Simulated print of a dithered bitmap as an sRGB uint8 (H, W, 3) array.

    `bitmap`: 2D uint8, 255 = paper (laser off), 0 = full burn. Values in
    between are partial power and give a proportionally smaller dose.
    """
    if bitmap.ndim != 2 or bitmap.dtype != np.uint8:
        raise ValueError(f"Expected 2D uint8 bitmap, got shape={bitmap.shape} dtype={bitmap.dtype}")
    h, w = bitmap.shape

    # The same laser speed and power at a finer DPI packs more pixels
    # (lines) into each mm, so a solid area gets proportionally more dose.
    dose_scale = float(target_dpi) / model.cal_dpi
    sigma_fine = model.sigma_px * (float(target_dpi) / model.cal_dpi) * s

    # Additive dose on the supersampled grid, 0-255 scale (255 = solid
    # full burn). 8-bit dose steps change the conversion by ~1% at the
    # fitted contrast, well below what is visible after averaging.
    burn = cv2.resize(255 - bitmap, (w * s, h * s), interpolation=cv2.INTER_NEAREST)
    dose_u8 = cv2.GaussianBlur(burn, (0, 0), sigma_fine, borderType=cv2.BORDER_REFLECT)

    # dose -> pigment fraction -> per-channel linear reflectance (16 bit).
    phi_table = model.phi(np.arange(256) / 255.0 * dose_scale)
    paper = srgb_to_linear(np.asarray(paper_rgb, dtype=np.float64) / 255.0)
    absorb = pigment_absorbance(paper_rgb, dmax_rgb, model.a_pigment)
    refl = paper[None, :] * 10.0 ** (-absorb[None, :] * phi_table[:, None])  # (256, 3)
    lut = np.rint(refl * 65535.0).astype(np.uint16).reshape(1, 256, 3)

    # OpenCV channel order is irrelevant here; we build and read RGB.
    lin = cv2.LUT(cv2.merge([dose_u8, dose_u8, dose_u8]), lut)
    lin = cv2.resize(lin, (w, h), interpolation=cv2.INTER_AREA)  # average in linear light
    return _ENCODE_12BIT[lin >> 4]


_ENCODE_12BIT = np.rint(linear_to_srgb(np.arange(4096) / 4095.0) * 255.0).astype(np.uint8)
