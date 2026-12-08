# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

LaserCyano ("Algorithmic Indigo") turns digital images into blue-noise-dithered laser power maps for UV laser engravers exposing cyanotype paper. It includes calibration tooling and a Gradio UI. Docs are in `docs/` (`project_overview.md`, `dither_image_pipeline_summary.md`, `lasercyano_howto_gradio.md`).

## Commands

- Install: `pip install -r requirements.txt`
- Run the app: `python app.py` (serves on http://localhost:7860, bound to 0.0.0.0)
- There is no test suite, linter config or build step. `scratch/bench.py` and `scratch/compare.py` are ad-hoc benchmark and regression scripts. They compare the optimized pipeline against the `*_unopt.py` copies in `scratch/` and pixel-diff the outputs.
- Run everything from the repo root. Default paths such as `cal_data/...`, `bluenoise/...` and `scratch/...` are relative to the working directory.

## Architecture

Flat module layout at the repo root, with no package.

- `lasercyano_defaults.py` is the single source of truth for default paths and parameters. It holds the image path, LUT, kernel and blue-noise paths, `power_levels`, DPI, runout, calchart settings and laser-settings baselines. Other modules read it directly (`lasercyano_defaults.power_levels`, for example), so `dither_image` takes some settings from function arguments and others from this module. Note that `input_img_path` is an absolute Windows path on the author's machine.
- `lasercyano_cache.py` holds thread-safe caches keyed by `(abspath, mtime, size)`, so editing a file on disk invalidates its entry. Load data files through it rather than reading them directly. Its central piece is `get_tone_curve`, the measured response (digital value → printed brightness). It is fitted from the noisy scan CSV by binning, light smoothing and isotonic regression. Both the dither pre-compensation (`inverse_tone`) and the simulation derive from this one curve, so they stay consistent. `get_psf_filter` returns the dot kernel at a given DPI, flipped, because `cv2.filter2D` correlates and the kernel is a measured, asymmetric PSF.
- `dither_image.py` is the main pipeline, run on one grayscale channel at print resolution. It loads the image (16-bit capable, Unicode-safe) and resizes it to the physical size. A fused 4096-entry table then applies the white-point percentile, pre-gamma and inverse tone curve in one step. Next comes an unsharp mask with the PSF at the target DPI (dot-gain compensation, `pre_adj_strength`), then a blue-noise threshold between `power_levels` done with `cv2.LUT`, `compare` and `add`, and finally the white runout border. `source_dpi` is the kernel's scan DPI, not the photo's.
- `cyano_physics.py` is the physical print model. It treats laser dose as additive (burned pixels convolved with a Gaussian PSF on a 2× supersampled grid) and photochemistry as non-additive: an S-shaped H&D curve gives the pigment fraction φ, and Beer–Lambert gives per-channel reflectance `paper·10^(−A_c·φ)`, averaged in linear light. PSF σ, d50 and γ are fitted to the calibration scan (`get_exposure_model`, cached, about 8 s; `app.py` warms it up at startup). The pigment hue and paper colour come from `lasercyano_defaults` (`paper_rgb`, `cyano_dmax_rgb`), and the depth comes from the scan. The fit assumes the scan's gray values are sRGB-encoded and that the calibration gradient was printed under `calibration_dpi`, `calibration_power_levels` and `calibration_blue_noise`.
- `print_simulation.py` dispatches between modes: `cyanotype` (physical model, colour, the default), `grayscale` (physical model, neutral) and `tone-curve` (fast empirical model: PSF blur of coverage, then the measured curve).
- `dotgain_cal.py` generates the calibration targets (patch grid and calchart) and processes scans (`process_scan_v7`, `analyze_geometric_grid_v2`, `refine_calibration_curve`, `extract_printing_kernel`). `calculate_hd_curve.py` is a standalone script that computes an H&D curve from a CSV.
- `calibration_gcode.py` generates calibration sweeps for the 10 W GRBL laser ($30=4000). It writes solid serpentine raster patches with power, feed or PWM frequency swept on columns/rows, with laser-off overscan sized from the acceleration so M3 exposure is uniform. It also writes a labelled layout PNG and a CSV legend (`pwm`, nominal fluence, `density` to fill in). Frequency sweeps produce one file per frequency, each starting with `$33=…` (grblHAL), because GRBL rejects `$` settings unless idle. Output goes to `scratch/calibration/`.
- `laser_settings.py` covers spot size vs. defocus, line interval, DPI, power scaling and PWM overlap. It is hardware-specific (TTS-55 Pro).
- `app.py` is the Gradio UI with tabs for print simulation (which runs `dither_image` followed by simulation, via `print_simulation_process`), dot-gain calibration and laser settings. It writes intermediates and outputs to `scratch/`.

## Gotchas

- The LUT CSV must have the columns `Distance_(pixels), Gray_Value`. `cal_data/uv_laser_response.csv` has the wrong format. Use `cal_data/imagej_cal_scan_dithered.csv`.
- `power_levels` (default `[0,0,0,1.0]`, which is equivalent to binary `[0,1]`) are output-gray levels: 0 = full burn, 1 = paper white. The app's "Output Levels" box overrides the default. The tone curve is only valid for the levels used when the calibration scan was made.
- Dither invariants: gray 255 must produce zero burned pixels, and gray 0 full burn. Paper white gets no stray dots.
- The `scratch/*_unopt.py` and `scratch/compare.py` pixel-equality checks predate the tone/simulation rework and no longer match by design.
- `old/` holds legacy notebooks and G-code, and `scratch/` holds working outputs and experiments. Neither is part of the app.
- `.agents.md` has style guidance (snake_case, type hints, no wildcard imports). It describes a `lasercyano/` package layout that doesn't exist yet, so don't treat that layout as real.
