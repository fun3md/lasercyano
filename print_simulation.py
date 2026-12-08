"""
print_simulation.py
-------------------
Predict how a dithered laser bitmap prints.

The default ("cyanotype") mode uses the physical model in cyano_physics.py:
additive UV dose, S-shaped photochemical response, Beer-Lambert pigment
absorption and Prussian-blue colour, averaged in linear light.

The fast "tone-curve" mode below is the empirical model:
  1. Dot coverage: the bitmap in [0, 1] (0 = full burn, 1 = paper).
  2. Spatial spread: convolve with the measured dot PSF scaled to the
     print DPI. This gives the local coverage the paper "sees".
  3. Tone: map local coverage through the measured response from the
     calibration scan (digital value -> printed brightness). That scan was
     taken from a dithered gradient, so it already contains the dot gain
     and the chemistry's nonlinearity.

On a flat patch this reproduces the calibration curve exactly, so a
correctly pre-compensated dither simulates back to the original image
tones. The old model applied the LUT to the binary bitmap (which only
touches its 0/255 endpoints) and then blurred, so it showed dot coverage
rather than printed tone.

Public entry points:
  * apply_print_simulation_from_array(img_array, kernel_path, lut_csv_path, target_dpi, base_dpi)
  * apply_print_simulation_alt(image_path, kernel_path, lut_csv_path, source_dpi, target_dpi)
  * generate_paper_texture(shape, scale, intensity)
"""
import cv2
import numpy as np
from PIL import Image

import lasercyano_cache as lcache


def generate_paper_texture(shape, scale=0.5, intensity=0.05):
    """Procedurally generates a watercolor paper texture (Aquarell)."""
    noise = np.random.normal(128, 20, (shape[0], shape[1])).astype(np.uint8)
    pulp = cv2.GaussianBlur(noise, (5, 5), 0)
    pulp = cv2.resize(pulp, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    pulp = pulp[: shape[0], : shape[1]]

    kernel_x = np.array([[-1, 0, 1], [-2, 0, 2], [-1, 0, 1]])
    kernel_y = np.array([[-1, -2, -1], [0, 0, 0], [1, 2, 1]])
    edge_x = cv2.filter2D(pulp, -1, kernel_x)
    edge_y = cv2.filter2D(pulp, -1, kernel_y)

    texture = (edge_x + edge_y).astype(np.float32) * intensity
    return texture


def simulate_print_gray(
    img: np.ndarray,
    kernel_path: str,
    lut_csv_path: str,
    target_dpi: float = 300,
    base_dpi: float = 1200,
) -> np.ndarray:
    """Simulated print brightness as a 2D uint8 array (255 = paper white)."""
    if img is None:
        raise FileNotFoundError("Input image is None.")
    if img.ndim != 2 or img.dtype != np.uint8:
        raise ValueError(f"Expected 2D uint8 image, got shape={img.shape} dtype={img.dtype}")

    psf = lcache.get_psf_filter(kernel_path, target_dpi, base_dpi)
    # Local coverage on the 0-255 scale (the PSF sums to 1), rounded and
    # saturated back to uint8. 8 bits is plenty for a preview.
    local = cv2.filter2D(img.astype(np.float32), cv2.CV_32F, psf, borderType=cv2.BORDER_REFLECT)
    local_u8 = cv2.convertScaleAbs(local)

    tone = lcache.get_tone_curve(lut_csv_path)
    table = np.ascontiguousarray(np.rint(tone * 255.0).astype(np.uint8))
    return cv2.LUT(local_u8, table)


SIM_MODES = ("cyanotype", "grayscale", "tone-curve")
_NEUTRAL = ((255, 255, 255), (64, 64, 64))  # only the (neutral) hue matters


def apply_print_simulation_from_array(
    img: np.ndarray,
    kernel_path: str,
    lut_csv_path: str,
    target_dpi: float = 300,
    base_dpi: float = 1200,
    mode: str = "cyanotype",
) -> Image.Image:
    """Simulate the print of an in-memory 2D uint8 bitmap. Returns an RGB PIL image.

    mode:
      "cyanotype"  - physical model (additive dose -> H&D -> Beer-Lambert),
                     rendered in Prussian blue on paper
      "grayscale"  - same physical model, neutral pigment (scan luminance)
      "tone-curve" - fast empirical model: PSF blur of coverage + measured curve
    """
    if mode == "tone-curve":
        gray = simulate_print_gray(img, kernel_path, lut_csv_path, target_dpi, base_dpi)
        return Image.fromarray(cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB))
    if mode not in SIM_MODES:
        raise ValueError(f"Unknown simulation mode {mode!r}; expected one of {SIM_MODES}")

    import cyano_physics as cp
    import lasercyano_defaults as d

    if img is None or img.ndim != 2 or img.dtype != np.uint8:
        raise ValueError("Expected a 2D uint8 bitmap.")
    model = cp.get_exposure_model(
        lut_csv_path, d.calibration_blue_noise, d.calibration_power_levels, d.calibration_dpi
    )
    paper, dmax = (d.paper_rgb, d.cyano_dmax_rgb) if mode == "cyanotype" else _NEUTRAL
    return Image.fromarray(cp.simulate_print_rgb(img, model, target_dpi, paper, dmax))


def apply_print_simulation_alt(
    image_path, kernel_path, lut_csv_path, source_dpi=1200, target_dpi=300, mode="cyanotype"
):
    """Read the bitmap from disk, then call `apply_print_simulation_from_array`."""
    img_in = cv2.imread(image_path, cv2.IMREAD_GRAYSCALE)
    if img_in is None:
        raise FileNotFoundError("Input image not found.")
    return apply_print_simulation_from_array(
        img_in, kernel_path, lut_csv_path, target_dpi=target_dpi, base_dpi=source_dpi, mode=mode
    )
