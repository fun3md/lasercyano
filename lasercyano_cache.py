"""
lasercyano_cache.py
-------------------
Module-level disk caches for the hot data files used by the dither and
simulation pipeline.

Each cache is keyed by (absolute_path, file_mtime, file_size). When the
file changes on disk the cache entry is invalidated automatically.

We currently cache:
  * Dot-gain convolution kernel (.npy)
  * Measured tone response (digital value -> printed brightness), fitted
    from the calibration scan CSV. Both the dither pre-compensation and
    the print simulation are derived from this one curve.
  * Blue-noise threshold textures

Caches are protected by a module-level threading.Lock so the Gradio app
is safe to call into from the worker thread.
"""
from __future__ import annotations

import os
import threading
from typing import Dict, Tuple

import cv2
import numpy as np
import pandas as pd


# ---------------------------------------------------------------------------
# Cache plumbing
# ---------------------------------------------------------------------------

_LOCK = threading.Lock()
_KERNEL_CACHE: Dict[Tuple[str, int, int], np.ndarray] = {}
_TONE_CACHE: Dict[Tuple[str, int, int], np.ndarray] = {}
_NOISE_CACHE: Dict[Tuple[str, int, int], np.ndarray] = {}


def _key(path: str) -> Tuple[str, int, int]:
    """Build a (path, mtime, size) cache key, refreshing stat info."""
    st = os.stat(path)
    return (os.path.abspath(path), int(st.st_mtime_ns), int(st.st_size))


def _cached(cache: dict, key, build):
    with _LOCK:
        hit = cache.get(key)
    if hit is not None:
        return hit
    value = build()
    with _LOCK:
        cache[key] = value
    return value


# ---------------------------------------------------------------------------
# Kernel (.npy) cache
# ---------------------------------------------------------------------------

def get_kernel(kernel_path: str) -> np.ndarray:
    """Load a dot-gain kernel from .npy as float32, cached by file mtime."""
    return _cached(
        _KERNEL_CACHE,
        _key(kernel_path),
        lambda: np.load(kernel_path).astype(np.float32, copy=False),
    )


def get_kernel_at_dpi(kernel_path: str, target_dpi: float, base_dpi: float = 1200) -> np.ndarray:
    """Return the kernel resized for `target_dpi` (INTER_AREA downscale).

    The returned kernel is renormalized so its sum is 1 (preserves ink).
    """
    base = get_kernel(kernel_path)
    scale = float(target_dpi) / float(base_dpi)
    target_size = int(round(base.shape[0] * scale))
    if target_size % 2 == 0:
        target_size += 1
    target_size = max(1, target_size)
    if target_size == base.shape[0]:
        k = base.copy()
    else:
        interp = cv2.INTER_AREA if target_size < base.shape[0] else cv2.INTER_CUBIC
        k = cv2.resize(base, (target_size, target_size), interpolation=interp)
    k = np.maximum(k, 0)
    k = k / (k.sum() + 1e-8)
    return k.astype(np.float32)


def get_psf_filter(kernel_path: str, target_dpi: float, base_dpi: float = 1200) -> np.ndarray:
    """Kernel at `target_dpi`, flipped for use with cv2.filter2D.

    The stored kernel is the measured image of a single printed dot (a
    point-spread function). cv2.filter2D computes correlation, so the
    kernel has to be rotated by 180 degrees to apply it as a true
    convolution. The measured kernel is ~25% asymmetric, so this matters.
    """
    return np.ascontiguousarray(cv2.flip(get_kernel_at_dpi(kernel_path, target_dpi, base_dpi), -1))


# ---------------------------------------------------------------------------
# Tone response: digital value -> printed brightness
# ---------------------------------------------------------------------------

def _isotonic_increasing(y: np.ndarray, w: np.ndarray) -> np.ndarray:
    """Weighted least-squares non-decreasing fit (pool adjacent violators)."""
    vals, wts, sizes = [], [], []
    for yi, wi in zip(y.tolist(), w.tolist()):
        vals.append(yi)
        wts.append(wi)
        sizes.append(1)
        while len(vals) > 1 and vals[-2] > vals[-1]:
            wsum = wts[-2] + wts[-1]
            v = (vals[-2] * wts[-2] + vals[-1] * wts[-1]) / wsum
            n = sizes[-2] + sizes[-1]
            vals[-2:], wts[-2:], sizes[-2:] = [v], [wsum], [n]
    return np.repeat(np.asarray(vals), sizes)


def _read_scan_csv(lut_csv_path: str) -> Tuple[np.ndarray, np.ndarray]:
    """Return (digital 0-255, measured brightness) samples from a LUT CSV."""
    df = pd.read_csv(lut_csv_path)
    if "Distance_(pixels)" in df.columns and "Gray_Value" in df.columns:
        df = df.sort_values("Distance_(pixels)")
        d = df["Distance_(pixels)"].to_numpy(np.float64)
        x = (d - d.min()) / max(np.ptp(d), 1e-12) * 255.0
        y = df["Gray_Value"].to_numpy(np.float64)
    elif "Input" in df.columns and "Output" in df.columns:
        df = df.sort_values("Input")
        x = df["Input"].to_numpy(np.float64)
        y = df["Output"].to_numpy(np.float64)
    else:
        raise ValueError(
            "Unsupported LUT format. Expected columns 'Distance_(pixels)'/'Gray_Value' "
            f"or 'Input'/'Output'. Got: {list(df.columns)}"
        )
    return x, y


def _build_tone_curve(lut_csv_path: str) -> np.ndarray:
    """Fit the printed-brightness response for digital values 0..255.

    The calibration CSV is a raw scan profile across a dithered 0->255
    gradient: ~1800 noisy samples, about half of which step the "wrong"
    way. Inverting that directly (np.interp needs monotonic x) gives a
    jumpy pre-compensation table. Here we:
      1. bin samples to the 256 digital levels (mean per level),
      2. lightly smooth (Gaussian, sigma = 2 levels),
      3. enforce a monotonic response with isotonic regression,
      4. normalize to [0, 1] (0 = darkest print, 1 = paper white).

    Orientation follows the original code: higher digital value = lighter
    print. If the scan runs the other way the curve is flipped.
    """
    x, y = _read_scan_csv(lut_csv_path)
    bins = np.clip(np.rint(x), 0, 255).astype(np.int64)
    counts = np.bincount(bins, minlength=256).astype(np.float64)
    sums = np.bincount(bins, weights=y, minlength=256)
    filled = counts > 0
    levels = np.arange(256, dtype=np.float64)
    means = np.interp(levels, levels[filled], sums[filled] / counts[filled])
    weights = np.maximum(counts, 1.0)

    # Light smoothing; reflect at the ends so the endpoints are not pulled in.
    sigma = 2.0
    r = int(3 * sigma)
    g = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    g /= g.sum()
    means = np.convolve(np.pad(means, r, mode="reflect"), g, mode="valid")

    if np.polyfit(levels, means, 1)[0] < 0:
        means = means.max() + means.min() - means  # flip so brightness rises with digital

    fit = _isotonic_increasing(means, weights)
    lo, hi = fit[0], fit[-1]
    if hi - lo <= 1e-9:
        raise ValueError(f"LUT {lut_csv_path} has no usable tonal range.")
    return (fit - lo) / (hi - lo)


def get_tone_curve(lut_csv_path: str) -> np.ndarray:
    """Cached 256-entry float64 response: digital value -> brightness [0, 1]."""
    return _cached(_TONE_CACHE, _key(lut_csv_path), lambda: _build_tone_curve(lut_csv_path))


def inverse_tone(lut_csv_path: str, brightness: np.ndarray) -> np.ndarray:
    """Digital value in [0, 1] that prints at the requested brightness [0, 1]."""
    f = get_tone_curve(lut_csv_path)
    # Tiny ramp breaks ties from the isotonic fit so np.interp sees
    # strictly increasing x.
    f_strict = f + np.arange(256) * 1e-9
    out = np.interp(brightness, f_strict, np.arange(256) / 255.0)
    # Where the response saturates (flat ends), pick the extreme digital
    # value: paper white gets no dots at all, and black gets full burn.
    b = np.asarray(brightness)
    out = np.where(b >= 1.0, 1.0, out)
    return np.where(b <= 0.0, 0.0, out)


# ---------------------------------------------------------------------------
# Blue-noise threshold textures
# ---------------------------------------------------------------------------

def get_blue_noise_u8(blue_noise_path: str) -> np.ndarray:
    """Blue-noise texture as a 2D uint8 array (exact threshold values)."""
    from PIL import Image  # local import to keep this module light

    return _cached(
        _NOISE_CACHE,
        _key(blue_noise_path),
        lambda: np.ascontiguousarray(np.asarray(Image.open(blue_noise_path).convert("L"), dtype=np.uint8)),
    )


def get_blue_noise(blue_noise_path: str) -> np.ndarray:
    """Blue-noise texture as a 2D float32 array in [0, 1]."""
    return get_blue_noise_u8(blue_noise_path).astype(np.float32) / 255.0
