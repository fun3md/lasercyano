"""
dither_image.py
---------------
Image -> blue-noise-dithered laser bitmap.

Pipeline (single grayscale channel, all at the final print resolution):
  1. Load as grayscale (8- or 16-bit, Unicode-safe path handling).
  2. Resize to the physical print size (longest edge in mm at target DPI).
  3. One fused 4096-entry table maps each pixel through
       white-point clamp (percentile) -> pre-gamma -> inverse tone response,
     giving the digital value that prints at the wanted brightness.
  4. Dot-gain pre-compensation: unsharp mask with the measured dot PSF
     scaled to the target DPI (the same kernel the simulation uses).
  5. Blue-noise threshold dither between `power_levels`.
  6. White runout border.

Output convention: 255 = paper white (laser off), 0 = full burn.
"""
from __future__ import annotations

import os
from typing import Optional, Sequence

import cv2
import numpy as np
from PIL import Image

import lasercyano_cache as lcache
import lasercyano_defaults

_TONE_STEPS = 4096  # resolution of the fused tone table (12 bit)
_RAW_EXTENSIONS = {".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".raf",
                   ".orf", ".rw2", ".pef", ".dng", ".srw", ".3fr", ".iiq", ".x3f"}


# ---------------------------------------------------------------------------
# Loading / geometry
# ---------------------------------------------------------------------------

def load_gray_float(image_path: str) -> np.ndarray:
    """Load an image as float32 grayscale in [0, 1].

    Keeps 16-bit precision when the file has it and falls back to
    imdecode for paths cv2.imread cannot open (non-ASCII on Windows).
    """
    flags = cv2.IMREAD_GRAYSCALE | cv2.IMREAD_ANYDEPTH
    image_path = os.fspath(image_path) if image_path else ""
    ext = os.path.splitext(image_path)[1].lower()
    if ext in _RAW_EXTENSIONS:
        raise ValueError(
            f"Camera RAW files ({ext}) can't be read. Export the photo as 16-bit TIFF or PNG "
            "(or JPEG) from your RAW converter first."
        )
    img = None
    if image_path.isascii():
        img = cv2.imread(image_path, flags)
    if img is None and image_path and os.path.exists(image_path):
        img = cv2.imdecode(np.fromfile(image_path, dtype=np.uint8), flags)
    if img is None:
        raise FileNotFoundError(f"Image not found or unreadable: {image_path}")
    if img.dtype == np.uint8:
        return img.astype(np.float32) * (1.0 / 255.0)
    if img.dtype == np.uint16:
        return img.astype(np.float32) * (1.0 / 65535.0)
    return np.clip(img.astype(np.float32), 0.0, 1.0)


def physical_size_px(shape_hw, longest_edge_mm: float, dpi: float):
    """(width, height) in pixels so the longest edge is `longest_edge_mm` at `dpi`."""
    h, w = shape_hw[:2]
    target = (float(longest_edge_mm) / 25.4) * float(dpi)
    scale = target / max(h, w)
    return max(1, int(round(w * scale))), max(1, int(round(h * scale)))


def resize_to_physical_dim(img, longest_edge_mm, dpi):
    """Resize a numpy array or PIL image so its longest edge is
    `longest_edge_mm` at `dpi`. Uses area averaging when shrinking and
    bicubic/Lanczos when enlarging."""
    if hasattr(img, "shape"):
        new_w, new_h = physical_size_px(img.shape, longest_edge_mm, dpi)
        shrinking = new_w * new_h < img.shape[0] * img.shape[1]
        interp = cv2.INTER_AREA if shrinking else cv2.INTER_CUBIC
        return cv2.resize(img, (new_w, new_h), interpolation=interp)
    w, h = img.size
    new_w, new_h = physical_size_px((h, w), longest_edge_mm, dpi)
    return img.resize((new_w, new_h), resample=Image.LANCZOS)


def tile_noise(noise_texture: np.ndarray, target_shape) -> np.ndarray:
    """Tile the noise texture to cover `target_shape` (H, W)."""
    th, tw = target_shape
    nh, nw = noise_texture.shape
    reps = ((th + nh - 1) // nh, (tw + nw - 1) // nw)
    return np.ascontiguousarray(np.tile(noise_texture, reps)[:th, :tw])


# ---------------------------------------------------------------------------
# Tone
# ---------------------------------------------------------------------------

def _percentile_from_hist(q: np.ndarray, percentile: float, n_bins: int) -> float:
    """Percentile of a quantized image (values 0..n_bins-1) as a fraction in [0, 1]."""
    hist = cv2.calcHist([q], [0], None, [n_bins], [0, n_bins]).ravel()
    cumsum = np.cumsum(hist, dtype=np.float64)
    idx = int(np.searchsorted(cumsum, cumsum[-1] * float(percentile) / 100.0))
    return min(idx, n_bins - 1) / (n_bins - 1)


def build_tone_table(lut_path: str, white_point: float, gamma: float,
                     n_steps: int = _TONE_STEPS) -> np.ndarray:
    """Fused table: input brightness index (0..n_steps-1) -> digital value in [0, 1].

    brightness -> clamp to white point -> ^(1/gamma) -> inverse measured response.
    gamma > 1 brightens the midtones (as before).
    """
    gamma = max(float(gamma), 0.05)
    x = np.arange(n_steps, dtype=np.float64) / (n_steps - 1)
    if white_point > 0:
        x = np.clip(x / white_point, 0.0, 1.0)
    target = np.power(x, 1.0 / gamma)
    return lcache.inverse_tone(lut_path, target).astype(np.float32)


# ---------------------------------------------------------------------------
# Dither
# ---------------------------------------------------------------------------

def build_dither_luts(power_levels: Sequence[float]):
    """Per-gray-level tables for multi-level blue-noise dithering.

    Returns three uint8 LUTs of length 256 (lower level, upper - lower,
    threshold). A pixel with gray g outputs
        lower[g] + (upper[g] - lower[g]) if threshold[g] > noise else lower[g]
    with noise uniform in 0..255, so the upper level is chosen with
    probability threshold[g] / 256. Endpoints are exact: g = 0 is always
    the lowest level and g = 255 always the highest (no stray dots in
    paper white).

    Levels are in output-gray space (1.0 -> 255 = paper white,
    0.0 -> 0 = full burn).
    """
    pl = np.sort(np.asarray(power_levels, dtype=np.float64).ravel())
    if pl.size < 2:
        raise ValueError("power_levels needs at least 2 entries")
    pl = np.clip(pl, 0.0, 1.0)
    q = np.clip(np.rint(pl * 255.0), 0, 255).astype(np.int64)

    t = np.arange(256, dtype=np.float64) / 255.0
    idx = np.clip(np.searchsorted(pl, t, side="right") - 1, 0, pl.size - 2)
    lo, hi = pl[idx], pl[idx + 1]
    span = np.where(hi > lo, hi - lo, 1.0)
    frac = np.clip((t - lo) / span, 0.0, 1.0)
    thresh = np.rint(frac * 256.0).astype(np.int64)

    lower = q[idx].copy()
    diff = q[idx + 1] - q[idx]
    full = thresh >= 256  # always the upper level
    lower[full] = q[idx + 1][full]
    diff[full] = 0
    thresh[full] = 0

    as_u8 = lambda a: np.ascontiguousarray(a.astype(np.uint8))
    return as_u8(lower), as_u8(diff), as_u8(thresh)


def blue_noise_dither(gray_u8: np.ndarray, noise_u8: np.ndarray, power_levels) -> np.ndarray:
    """Threshold `gray_u8` against tiled blue noise. Returns uint8 output gray."""
    lower_lut, diff_lut, thresh_lut = build_dither_luts(power_levels)
    noise = tile_noise(noise_u8, gray_u8.shape)
    mask = cv2.compare(cv2.LUT(gray_u8, thresh_lut), noise, cv2.CMP_GT)  # 0 / 255
    step = cv2.bitwise_and(cv2.LUT(gray_u8, diff_lut), mask)
    return cv2.add(cv2.LUT(gray_u8, lower_lut), step)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def prepare_digital(INPUT_IMAGE_PATH, kernel_path, lut_path, source_dpi, target_dpi,
                    percentile, pre_adj_strength, pre_gamma, target_longest_edge) -> np.ndarray:
    """Steps 1-4: the continuous-tone uint8 image fed to the dither."""
    gray = load_gray_float(INPUT_IMAGE_PATH)
    new_w, new_h = physical_size_px(gray.shape, target_longest_edge, target_dpi)
    interp = cv2.INTER_AREA if new_w * new_h < gray.size else cv2.INTER_CUBIC
    gray = cv2.resize(gray, (new_w, new_h), interpolation=interp)

    # Quantize once to 12 bits; that index drives both the white-point
    # histogram and the fused tone table.
    np.multiply(gray, _TONE_STEPS - 1, out=gray)
    gray += 0.5
    np.clip(gray, 0, _TONE_STEPS - 1, out=gray)
    q = gray.astype(np.uint16)
    white_point = _percentile_from_hist(q, percentile, _TONE_STEPS) if percentile < 100 else 1.0
    table = build_tone_table(lut_path, white_point, pre_gamma)
    digital = table[q]  # float32 in [0, 1]

    strength = float(pre_adj_strength)
    if strength > 0:
        psf = lcache.get_psf_filter(kernel_path, target_dpi, source_dpi)
        blurred = cv2.filter2D(digital, cv2.CV_32F, psf, borderType=cv2.BORDER_REFLECT)
        # digital + (digital - blurred) * strength, scaled to 0-255 and
        # saturated to uint8 in one pass.
        return cv2.addWeighted(digital, (1.0 + strength) * 255.0, blurred, -strength * 255.0,
                               0.0, dtype=cv2.CV_8U)
    return cv2.convertScaleAbs(digital, alpha=255.0)


def dither_image(INPUT_IMAGE_PATH, kernel_path, lut_path, source_dpi, target_dpi,
                 percentile, pre_adj_strength, pre_gamma, blue_noise_path, target_longest_edge,
                 power_levels: Optional[Sequence[float]] = None):
    """Return the dithered laser bitmap as a PIL 'L' image.

    `source_dpi` is the scan resolution of the dot-gain kernel (1200 for
    the bundled kernel). `power_levels` defaults to
    `lasercyano_defaults.power_levels`.
    """
    if power_levels is None:
        power_levels = lasercyano_defaults.power_levels

    print(f"Loading image: {INPUT_IMAGE_PATH}")
    digital = prepare_digital(INPUT_IMAGE_PATH, kernel_path, lut_path, source_dpi, target_dpi,
                              percentile, pre_adj_strength, pre_gamma, target_longest_edge)
    print(f"Image Size: {digital.shape}")

    noise = lcache.get_blue_noise_u8(blue_noise_path)
    out = blue_noise_dither(digital, noise, power_levels)

    runout_px = int(round((lasercyano_defaults.runout_mm / 25.4) * float(target_dpi)))
    if runout_px > 0:
        out = cv2.copyMakeBorder(out, runout_px, runout_px, runout_px, runout_px,
                                 cv2.BORDER_CONSTANT, value=255)
    return Image.fromarray(out)
