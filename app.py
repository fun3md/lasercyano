import gradio as gr
import numpy as np
import cv2
from pathlib import Path
import matplotlib.pyplot as plt
from PIL import Image
import io
import pandas as pd
import lasercyano_defaults as defaults
from print_simulation import apply_print_simulation_alt, apply_print_simulation_from_array
from dotgain_cal import generate_calchart_target, refine_calibration_curve
from dither_image import dither_image
from laser_settings import (
    get_spot_size,
    get_optimal_interval,
    get_dpi,
    get_power_scaling,
    check_pwm_overlap,
)


# ======================
# GRADIO APP LAYOUT
# ======================


def dot_gain_interface():
    """Create Gradio interface for dot gain calibration."""
    with gr.Tab("Dot Gain Calibration"):
        with gr.Row():
            image_input = gr.File(label="Input Image", type="filepath")
            kernel_input = gr.TextArea(
                label="Kernel File", type="text", value=defaults.kernel_file
            )
            # Default LUT - use the calibrated data from cal_data directory
            lut_input = gr.TextArea(
                label="LUT CSV", type="text", value=defaults.lut_file
            )

            with gr.Column():
                source_dpi = gr.Slider(
                    600, 1200, value=defaults.kernel_source_dpi, label="Source DPI"
                )
                target_dpi = gr.Slider(
                    150, 600, value=defaults.target_image_dpi, label="Target DPI"
                )
                target_gamma = gr.Slider(
                    1.0, 3.0, value=defaults.pre_gamma, label="Target Gamma"
                )
                strength = gr.Slider(
                    0.0, 1.0, value=defaults.pre_adj_strength, label="Strength"
                )

                process_btn = gr.Button("Process Image")
                output_image = gr.Image(label="Simulated Output")

                process_btn.click(
                    fn=lambda img_path,
                    kernel_path,
                    lut_path,
                    source_dpi,
                    target_dpi,
                    target_gamma,
                    strength: dither_image(
                        img_path,
                        kernel_path,
                        lut_path,
                        source_dpi,
                        target_dpi,
                        target_gamma,
                        strength,
                    ),
                    inputs=[
                        image_input,
                        kernel_input,
                        lut_input,
                        source_dpi,
                        target_dpi,
                        target_gamma,
                        strength,
                    ],
                    outputs=output_image,
                )

                # Additional Analyze Grid button
                analyze_btn = gr.Button("Analyze Grid")
                analyze_output = gr.Image(label="Analysis Output")

                analyze_btn.click(
                    fn=lambda img_path: refine_calibration_curve(img_path)[1],
                    inputs=image_input,
                    outputs=analyze_output,
                )

                # Additional Generate Target button
                target_btn = gr.Button("Generate Calibration Target")
                target_output = gr.Image(label="Target Output")

                target_btn.click(
                    fn=lambda: generate_calchart_target(),
                    inputs=None,
                    outputs=target_output,
                )
        return gr.Tab("Dot Gain Calibration")


DITHER_OUT_PATH = Path("scratch") / "out_dithered.png"
SIM_MODE_LABELS = {
    "cyanotype": "Cyanotype colour (physical model)",
    "grayscale": "Grayscale (physical model)",
    "tone-curve": "Tone curve only (fast, approximate)",
}


def _warm_up_exposure_model():
    """Fit the cyanotype exposure model in the background (takes a few seconds)."""
    try:
        import cyano_physics as cp

        model = cp.get_exposure_model(
            defaults.lut_file, defaults.calibration_blue_noise,
            defaults.calibration_power_levels, defaults.calibration_dpi,
        )
        print(f"Cyanotype exposure model: {model.describe()}")
    except Exception as exc:  # the simulate button will surface the error
        print(f"Exposure model warm-up failed: {exc}")


def parse_power_levels(text):
    """Parse '0.0,0.5,1.0' into a sorted float array in [0, 1]."""
    try:
        levels = np.array([float(v) for v in str(text).replace(";", ",").split(",") if v.strip()])
    except ValueError as exc:
        raise gr.Error(f"Power levels must be comma-separated numbers: {exc}")
    if levels.size < 2:
        raise gr.Error("Enter at least two power levels, e.g. 0,1")
    if levels.min() < 0 or levels.max() > 1:
        raise gr.Error("Power levels must be between 0 and 1.")
    return np.sort(levels)


def _run_dither(img_path, kernel_path, lut_path, source_dpi, target_dpi, percentile,
                pre_adj_strength, pre_gamma, blue_noise_path, target_longest_edge, power_levels_text):
    if not img_path:
        raise gr.Error("Upload an input image first.")
    try:
        output_image = dither_image(
            img_path, kernel_path, lut_path, source_dpi, target_dpi, percentile,
            pre_adj_strength, pre_gamma, blue_noise_path, target_longest_edge,
            power_levels=parse_power_levels(power_levels_text),
        )
    except (FileNotFoundError, ValueError) as exc:
        raise gr.Error(str(exc))
    DITHER_OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    output_image.save(DITHER_OUT_PATH, dpi=(target_dpi, target_dpi))
    return output_image


def dither_process(*args):
    """Dither button: bitmap preview + downloadable file."""
    output_image = _run_dither(*args)
    return output_image, str(DITHER_OUT_PATH)


def print_simulation_interface():
    """Create Gradio interface for image dither with print simulation."""
    with gr.Tab("Image Dither & Print Simulation"):
        with gr.Row():
            with gr.Column():
                source_dpi = gr.Slider(
                    600, 2400, value=defaults.kernel_source_dpi,
                    label="Kernel DPI (scan resolution of the dot-gain kernel)",
                )
                target_dpi = gr.Slider(
                    150, 600, value=defaults.target_image_dpi, label="Target DPI"
                )
                target_longest_edge = gr.Slider(
                    50,
                    500,
                    value=defaults.TARGET_LONGEST_EDGE_MM,
                    label="Target Longest Edge (mm)",
                )
                percentile = gr.Slider(
                    1, 100, value=defaults.percentile,
                    label="White Clamp Percentile (100 = no clamp)",
                )
                pre_adj_strength = gr.Slider(
                    0.0,
                    1.5,
                    value=defaults.pre_adj_strength,
                    label="Dot-Gain Compensation Strength",
                )
                pre_gamma = gr.Slider(
                    0.1, 3.0, value=defaults.pre_gamma,
                    label="Pre-Gamma (>1 brightens midtones)",
                )
                power_levels_input = gr.Textbox(
                    lines=1,
                    placeholder="Comma-separated output levels, e.g. 0,1 or 0,0.5,1",
                    value=",".join(f"{v:g}" for v in defaults.power_levels),
                    label="Output Levels (0 = full burn, 1 = paper white)",
                )
            with gr.Column():
                output_image = gr.Image(label="Dithered Print / Simulation")
                download_btn = gr.DownloadButton(label="Download Dithered Image")
            with gr.Column():
                process_dit_btn = gr.Button("Dither Image")

                process_sim_btn = gr.Button("Simulate Image")
                sim_mode = gr.Dropdown(
                    choices=[(label, key) for key, label in SIM_MODE_LABELS.items()],
                    value="cyanotype",
                    label="Simulation",
                )

                image_input = gr.File(label="Input Image", type="filepath")
                kernel_input = gr.Textbox(
                    label="Kernel File", type="text", value=defaults.kernel_file
                )
                lut_input = gr.Textbox(
                    label="LUT CSV", type="text", value=defaults.lut_file
                )
                blue_noise_input = gr.Textbox(
                    label="Blue Noise Kernel",
                    type="text",
                    value=defaults.BLUE_NOISE_PATH,
                )
                inputs = [
                    image_input,
                    kernel_input,
                    lut_input,
                    source_dpi,
                    target_dpi,
                    percentile,
                    pre_adj_strength,
                    pre_gamma,
                    blue_noise_input,
                    target_longest_edge,
                    power_levels_input,
                ]
                process_sim_btn.click(
                    fn=print_simulation_process,
                    inputs=inputs + [sim_mode],
                    outputs=[output_image, download_btn],
                )
                process_dit_btn.click(
                    fn=dither_process,
                    inputs=inputs,
                    outputs=[output_image, download_btn],
                )
    return gr.Tab("Image Dither & Print Simulation")


def print_simulation_process(
    img_path,
    kernel_path,
    lut_path,
    source_dpi,
    target_dpi,
    percentile,
    pre_adj_strength,
    pre_gamma,
    blue_noise_path,
    target_longest_edge,
    power_levels_text=",".join(f"{v:g}" for v in defaults.power_levels),
    sim_mode="cyanotype",
):
    """Simulate button: dither, save the bitmap, return the simulated print."""
    output_image = _run_dither(
        img_path, kernel_path, lut_path, source_dpi, target_dpi, percentile,
        pre_adj_strength, pre_gamma, blue_noise_path, target_longest_edge, power_levels_text,
    )
    sim = apply_print_simulation_from_array(
        np.asarray(output_image), kernel_path, lut_path, target_dpi=target_dpi,
        base_dpi=source_dpi, mode=sim_mode,
    )
    return sim, str(DITHER_OUT_PATH)


def laser_settings_interface():
    """Create Gradio interface for laser settings helper."""
    with gr.Tab("Laser Settings Helper"):
        with gr.Row():
            with gr.Column():
                z_input = gr.Slider(
                    -5, 5, value=defaults.target_z, label="Defocus Distance (z_mm)"
                )
                feedrate_input = gr.Slider(
                    10, 8000, value=defaults.feedrate, label="Feedrate (mm/min)"
                )
                pwm_freq_input = gr.Slider(
                    1, 10000, value=defaults.pwm_freq, label="PWM Frequency (Hz)"
                )
                overlap_input = gr.Slider(
                    0.1, 0.9, value=defaults.overlap_target, label="Overlap Target"
                )

        with gr.Column():
            base_spot_0mm = gr.Slider(
                0.05, 0.5, value=defaults.base_spot_0mm, label="Base Spot at 0mm"
            )
            base_spot_2mm = gr.Slider(
                0.05, 0.5, value=defaults.base_spot_2mm, label="Base Spot at -2mm"
            )
            max_scale = gr.Slider(
                0, 4000, value=defaults.max_scale, label="Max Scale (1000 or 255)"
            )
            ref_z = gr.Slider(-5, 5, value=defaults.ref_z, label="Reference Z (mm)")
            ref_power_min = gr.Slider(
                1, 100, value=defaults.ref_power_min, label="Ref Power Min"
            )
            ref_power_max = gr.Slider(
                20, 4000, value=defaults.ref_power_max, label="Ref Power Max"
            )

            process_btn = gr.Button("Calculate Settings")
            output_text = gr.Textbox(label="Calculated Settings")

            process_btn.click(
                fn=lambda z,
                feedrate,
                pwm_freq,
                overlap_target,
                base_spot_0mm,
                base_spot_2mm,
                max_scale,
                ref_z,
                ref_power_min,
                ref_power_max: _calculate_laser_settings(
                    z,
                    feedrate,
                    pwm_freq,
                    overlap_target,
                    base_spot_0mm,
                    base_spot_2mm,
                    max_scale,
                    ref_z,
                    ref_power_min,
                    ref_power_max,
                ),
                inputs=[
                    z_input,
                    feedrate_input,
                    pwm_freq_input,
                    overlap_input,
                    base_spot_0mm,
                    base_spot_2mm,
                    max_scale,
                    ref_z,
                    ref_power_min,
                    ref_power_max,
                ],
                outputs=output_text,
            )
        return gr.Tab("Laser Settings Helper")


def _calculate_laser_settings(
    z,
    feedrate,
    pwm_freq,
    overlap_target,
    base_spot_0mm,
    base_spot_2mm,
    max_scale,
    ref_z,
    ref_power_min,
    ref_power_max,
):
    """Internal function to calculate laser settings."""
    spot_size = get_spot_size(z, base_spot_0mm, base_spot_2mm)
    interval_mm = get_optimal_interval(spot_size, overlap_target)
    dpi = get_dpi(interval_mm)
    power_scaling_min, power_scaling_max = get_power_scaling(
        z, ref_z, ref_power_min, ref_power_max, max_scale, overlap_target,
        base_spot_0mm, base_spot_2mm,
    )

    # Validate PWM overlap
    overlaps = check_pwm_overlap(feedrate, pwm_freq, spot_size)

    quality_status = "PERFECT" if overlaps > 3 else "WARNING: DOTS VISIBLE"

    # Prepare output similar to notebook printout
    rule = "-" * 35 + "\n"
    output = (
        "--- OPTIMIZED SETTINGS CALCULATOR ---\n"
        f"Target Z-Offset:     {z} mm\n"
        f"Target Feedrate:     {feedrate} mm/min\n"
        f"Target PWM Freq:     {pwm_freq} Hz\n"
        + rule
        + f"1. Calculated Spot:  {spot_size:.3f} mm\n"
        f"2. Line Interval:    {interval_mm:.3f} mm\n"
        f"3. Recommended DPI:  {int(dpi)} DPI\n"
        + rule
        + f"4. Min Power (S):    {int(power_scaling_min)}  (Start of burn)\n"
        f"5. Max Power (S):    {int(power_scaling_max)}  (Solid Black)\n"
        + rule
        + f"6. PWM Stability:    {overlaps:.1f} pulses per dot\n"
        f"   Status:           {quality_status}"
    )

    return output


# ======================
# CALIBRATION SWEEP G-CODE
# ======================

# start, stop, steps, spacing, explicit values
_AXIS_DEFAULTS = {
    "power": (10, 400, 10, "log", ""),
    "speed": (1000, 8000, 6, "log", ""),
    "frequency": (1000, 10000, 4, "log", "1000,2500,5000,10000"),
    "none": (0, 0, 1, "log", ""),
}
SWEEP_PRESETS = {  # name -> (column axis, row axis)
    "Power sweep": ("power", "none"),
    "Speed sweep": ("speed", "none"),
    "Power x Speed": ("power", "speed"),
    "Power x PWM frequency": ("power", "frequency"),
    "Speed x PWM frequency": ("speed", "frequency"),
}


def _parse_values(text, what):
    text = str(text or "").strip()
    if not text:
        return ()
    try:
        return tuple(float(v) for v in text.replace(";", ",").split(",") if v.strip())
    except ValueError as exc:
        raise gr.Error(f"{what} values must be comma-separated numbers: {exc}")


def _axis_updates(kind):
    start, stop, steps, spacing, explicit = _AXIS_DEFAULTS[kind]
    visible = kind != "none"
    return [gr.update(value=start, visible=visible), gr.update(value=stop, visible=visible),
            gr.update(value=steps, visible=visible), gr.update(value=spacing, visible=visible),
            gr.update(value=explicit, visible=visible)]


def _apply_preset(name):
    col_kind, row_kind = SWEEP_PRESETS[name]
    return ([gr.update(value=col_kind)] + _axis_updates(col_kind)
            + [gr.update(value=row_kind)] + _axis_updates(row_kind))


def calibration_sweep_process(
    laser_w, s_max, pwm_freq, pwm_cmd, laser_mode, accel, z_mm,
    col_kind, col_start, col_stop, col_steps, col_spacing, col_values,
    row_kind, row_start, row_stop, row_steps, row_spacing, row_values,
    base_power, base_feed, wrap_columns,
    patch_mm, gap_mm, dpi, origin_x, origin_y, fiducial,
):
    import calibration_gcode as cg

    if "{freq}" not in str(pwm_cmd):
        raise gr.Error("The PWM frequency command must contain {freq}, e.g. $33={freq}")
    machine = cg.Machine(
        s_max=int(s_max), laser_w=float(laser_w), pwm_freq=float(pwm_freq),
        pwm_freq_cmd=str(pwm_cmd).strip(), accel=float(accel), laser_mode=laser_mode,
        z_mm=float(z_mm),
    )
    layout = cg.Layout(
        patch_mm=float(patch_mm), gap_mm=float(gap_mm), dpi=float(dpi),
        origin_x=float(origin_x), origin_y=float(origin_y),
        wrap_columns=int(wrap_columns), fiducial=bool(fiducial),
    )
    x_axis = cg.SweepAxis(col_kind, col_start, col_stop, int(col_steps), col_spacing,
                          _parse_values(col_values, "Column"))
    y_axis = cg.SweepAxis(row_kind, row_start, row_stop, int(row_steps), row_spacing,
                          _parse_values(row_values, "Row"))
    try:
        result = cg.generate_sweep(x_axis, y_axis, base_power, base_feed, machine, layout)
    except ValueError as exc:
        raise gr.Error(str(exc))
    paths = cg.write_outputs(result, machine, layout)
    image = cg.render_layout(result, machine)
    return image, result.summary, paths


def calibration_sweep_interface():
    """Tab: power / speed / PWM-frequency sweep patches as G-code + layout image."""
    with gr.Tab("Calibration Sweep G-code"):
        gr.Markdown(
            "Solid raster patches with power (S), feed or PWM frequency swept along the "
            "columns and rows. The download includes the G-code, a labelled layout image and "
            "a CSV legend with the nominal fluence per patch. Requires GRBL laser mode "
            "(`$32=1`). Frequency sweeps write one file per frequency, because GRBL only "
            "accepts `$` settings while idle."
        )
        with gr.Row():
            with gr.Column():
                gr.Markdown("**Machine**")
                laser_w = gr.Number(value=defaults.laser_power_w, label="Laser power (W)")
                s_max = gr.Number(value=defaults.grbl_s_max, precision=0, label="S max ($30)")
                pwm_freq = gr.Number(value=defaults.grbl_pwm_freq, precision=0,
                                     label="Current PWM frequency (Hz)")
                pwm_cmd = gr.Textbox(value=defaults.grbl_pwm_freq_cmd,
                                     label="PWM frequency command (grblHAL: $33={freq})")
                laser_mode = gr.Dropdown(["M3", "M4"], value="M3",
                                         label="Laser mode (M3 constant, M4 dynamic)")
                accel = gr.Number(value=defaults.grbl_accel,
                                  label="Acceleration $120 (mm/s², sizes the overscan)")
                z_mm = gr.Number(value=defaults.target_z,
                                 label="Focus Z offset (mm, for notes and spot size)")
            with gr.Column():
                gr.Markdown("**Sweep**")
                preset = gr.Dropdown(list(SWEEP_PRESETS), value="Power sweep", label="Preset")
                c = _AXIS_DEFAULTS["power"]
                col_kind = gr.Dropdown(["power", "speed"], value="power", label="Columns sweep")
                with gr.Row():
                    col_start = gr.Number(value=c[0], label="from")
                    col_stop = gr.Number(value=c[1], label="to")
                    col_steps = gr.Number(value=c[2], precision=0, label="steps")
                    col_spacing = gr.Dropdown(["log", "linear"], value=c[3], label="spacing")
                col_values = gr.Textbox(value=c[4], label="Column values (optional list, overrides range)")
                r = _AXIS_DEFAULTS["none"]
                row_kind = gr.Dropdown(["none", "power", "speed", "frequency"], value="none",
                                       label="Rows sweep")
                with gr.Row():
                    row_start = gr.Number(value=r[0], label="from", visible=False)
                    row_stop = gr.Number(value=r[1], label="to", visible=False)
                    row_steps = gr.Number(value=r[2], precision=0, label="steps", visible=False)
                    row_spacing = gr.Dropdown(["log", "linear"], value=r[3], label="spacing",
                                              visible=False)
                row_values = gr.Textbox(value=r[4], visible=False,
                                        label="Row values (optional list, overrides range)")
                with gr.Row():
                    base_power = gr.Number(value=defaults.ref_power_max, precision=0,
                                           label="Fixed power S (when not swept)")
                    base_feed = gr.Number(value=defaults.feedrate, precision=0,
                                          label="Fixed feed mm/min (when not swept)")
                wrap_columns = gr.Number(value=10, precision=0,
                                         label="Patches per row (1D sweeps)")
            with gr.Column():
                gr.Markdown("**Layout**")
                patch_mm = gr.Number(value=defaults.sweep_patch_mm, label="Patch size (mm)")
                gap_mm = gr.Number(value=defaults.sweep_gap_mm, label="Gap (mm)")
                dpi = gr.Number(value=defaults.target_image_dpi,
                                label="Raster DPI (line interval = 25.4 / DPI)")
                with gr.Row():
                    origin_x = gr.Number(value=0, label="Origin X (mm)")
                    origin_y = gr.Number(value=0, label="Origin Y (mm)")
                fiducial = gr.Checkbox(value=True, label="Orientation mark above the top-left patch")
                generate_btn = gr.Button("Generate Calibration G-code", variant="primary")
                summary = gr.Textbox(label="Summary", lines=10)
                files = gr.File(label="Downloads", file_count="multiple")
        layout_image = gr.Image(label="Calibration layout (seen from above, Y up)")

        col_axis = [col_start, col_stop, col_steps, col_spacing, col_values]
        row_axis = [row_start, row_stop, row_steps, row_spacing, row_values]
        preset.change(_apply_preset, inputs=preset,
                      outputs=[col_kind] + col_axis + [row_kind] + row_axis)
        col_kind.input(_axis_updates, inputs=col_kind, outputs=col_axis)
        row_kind.input(_axis_updates, inputs=row_kind, outputs=row_axis)
        generate_btn.click(
            calibration_sweep_process,
            inputs=[laser_w, s_max, pwm_freq, pwm_cmd, laser_mode, accel, z_mm,
                    col_kind] + col_axis + [row_kind] + row_axis
                   + [base_power, base_feed, wrap_columns,
                      patch_mm, gap_mm, dpi, origin_x, origin_y, fiducial],
            outputs=[layout_image, summary, files],
        )


# ======================
# MAIN APP LAYOUT
# ======================


def create_gradio_app():
    """Create and return the Gradio app."""
    with gr.Blocks() as demo:
        gr.Markdown("# UV Laser Cyano Print Dither & Simulation App")
        gr.Markdown(
            "Interactive tool for dot gain calibration, dither generation, print simulation and laser settings"
        )

        # Create tabs for each process
        tab1 = print_simulation_interface()
        tab2 = dot_gain_interface()
        tab3 = laser_settings_interface()
        calibration_sweep_interface()

        # Combine all tabs
        with gr.Tab("All Tools"):
            with gr.Row():
                gr.Markdown(
                    "Use the individual tabs to access specific tools for print simulation, dot gain calibration, and laser settings optimization."
                )
                gr.Markdown(
                    "This combined tab is a placeholder to guide users to the individual tools."
                )
                gr.Markdown(
                    "Please select the desired tool from the tabs above to get started."
                )

    return demo


if __name__ == "__main__":
    import threading

    threading.Thread(target=_warm_up_exposure_model, daemon=True).start()
    app = create_gradio_app()
    app.launch(server_name="0.0.0.0", server_port=7860)
