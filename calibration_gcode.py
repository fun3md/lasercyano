"""
calibration_gcode.py
--------------------
Calibration sweeps for a GRBL laser: a grid of solid raster patches whose
power (S), feed or PWM frequency vary along the columns and/or rows, plus
a labelled layout image and a CSV legend for reading the scan back.

Physics recorded per patch (nominal, assumes linear PWM -> optical power):
    fluence [J/cm^2] = P_max * S/S_max / (v * line_interval) * 100
    pulses per spot  = f_pwm * spot / v

Motion:
  * Lines run along X, serpentine, spaced by 25.4/dpi mm.
  * Every line has an overscan (laser at S0) sized from the feed and the
    acceleration, so the exposed part of the line is at constant speed.
    That keeps M3 (constant power) exposure uniform.
  * Requires laser mode ($32=1): G0 moves never fire the laser.

PWM frequency cannot be changed mid-job: GRBL only accepts `$` settings
while idle, so a frequency sweep is written as one file per frequency,
each starting with the frequency setting command (grblHAL: $33=...).
"""
from __future__ import annotations

import csv
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

import lasercyano_defaults as d
from laser_settings import get_spot_size

AXIS_KINDS = ("power", "speed", "frequency", "none")
AXIS_UNITS = {"power": "S", "speed": "mm/min", "frequency": "Hz"}


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass
class SweepAxis:
    kind: str = "none"  # power | speed | frequency | none
    start: float = 0.0
    stop: float = 0.0
    steps: int = 1
    spacing: str = "log"  # log | linear
    explicit: Sequence[float] = ()  # if given, used instead of start/stop/steps

    def values(self) -> List[float]:
        if self.kind == "none":
            return []
        if len(self.explicit):
            return [float(v) for v in self.explicit]
        n = int(self.steps)
        if n < 1:
            raise ValueError(f"{self.kind} sweep needs at least 1 step")
        if n == 1:
            return [float(self.start)]
        if self.spacing == "log":
            if self.start <= 0 or self.stop <= 0:
                raise ValueError(f"Log spacing needs {self.kind} start and stop > 0")
            return list(np.geomspace(self.start, self.stop, n))
        return list(np.linspace(self.start, self.stop, n))


@dataclass
class Machine:
    s_max: int = d.grbl_s_max
    laser_w: float = d.laser_power_w
    pwm_freq: float = d.grbl_pwm_freq
    pwm_freq_cmd: str = d.grbl_pwm_freq_cmd
    accel: float = d.grbl_accel  # mm/s^2
    travel_feed: float = d.travel_feed  # mm/min, time estimate only
    laser_mode: str = "M3"  # M3 constant, M4 dynamic
    z_mm: float = d.target_z  # focus offset, for spot size / notes


@dataclass
class Layout:
    patch_mm: float = d.sweep_patch_mm
    gap_mm: float = d.sweep_gap_mm
    dpi: float = d.target_image_dpi
    origin_x: float = 0.0
    origin_y: float = 0.0
    wrap_columns: int = 10  # 1D sweeps wrap after this many patches
    fiducial: bool = True  # small solid square marking the top-left corner

    @property
    def interval(self) -> float:
        return 25.4 / float(self.dpi)


@dataclass
class Patch:
    index: int
    row: int
    col: int
    x: float  # lower-left corner (mm)
    y: float
    size: float
    power: int  # S value
    feed: int  # mm/min
    freq: int  # Hz
    fluence: float = 0.0  # J/cm^2 (nominal)
    pulses_per_spot: float = 0.0
    is_fiducial: bool = False
    file: str = ""


@dataclass
class SweepResult:
    gcode: Dict[str, str]  # file name -> text
    patches: List[Patch]
    summary: str
    bounds: Tuple[float, float, float, float]  # x0, y0, x1, y1 of all motion
    minutes: float
    x_label: str = ""
    y_label: str = ""
    notes: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

def _overscan(feed_mm_min: float, accel: float) -> float:
    """Distance to reach `feed` from rest, with margin (mm)."""
    v = feed_mm_min / 60.0
    return float(np.clip(1.25 * v * v / (2.0 * max(accel, 1.0)) + 0.5, 1.0, 30.0))


def _fluence(power: float, feed: float, interval: float, m: Machine) -> float:
    watts = m.laser_w * power / m.s_max
    v = feed / 60.0
    return 100.0 * watts / (v * interval)  # J/mm^2 -> J/cm^2


def build_patches(x_axis: SweepAxis, y_axis: SweepAxis, base_power: float, base_feed: float,
                  machine: Machine, layout: Layout) -> Tuple[List[Patch], str, str]:
    """Place the patches. Returns (patches, x_label, y_label)."""
    if x_axis.kind not in ("power", "speed"):
        raise ValueError("The column axis must be power or speed.")
    if y_axis.kind not in AXIS_KINDS:
        raise ValueError(f"Unknown row axis {y_axis.kind!r}")
    if y_axis.kind == x_axis.kind:
        raise ValueError("Rows and columns must sweep different parameters.")

    xs = x_axis.values()
    ys = y_axis.values()
    if y_axis.kind == "none":
        cols = max(1, min(int(layout.wrap_columns), len(xs)))
        cells = [(i // cols, i % cols, xs[i], None) for i in range(len(xs))]
    else:
        cols = len(xs)
        cells = [(r, c, xs[c], ys[r]) for r in range(len(ys)) for c in range(cols)]
    n_rows = max(r for r, *_ in cells) + 1
    if len(cells) > 400:
        raise ValueError(f"{len(cells)} patches is too many (max 400).")

    pitch = layout.patch_mm + layout.gap_mm
    grid_h = n_rows * pitch - layout.gap_mm
    # Row 0 is at the top (max Y), so the layout image reads like the print.
    top = layout.origin_y + grid_h
    spot = get_spot_size(machine.z_mm)

    def params(xv, yv):
        p = {"power": base_power, "speed": base_feed, "frequency": machine.pwm_freq}
        p[x_axis.kind] = xv
        if yv is not None:
            p[y_axis.kind] = yv
        return int(round(p["power"])), int(round(p["speed"])), int(round(p["frequency"]))

    patches: List[Patch] = []
    for i, (r, c, xv, yv) in enumerate(cells):
        s, f, hz = params(xv, yv)
        if not 0 <= s <= machine.s_max:
            raise ValueError(f"Power S{s} is outside 0..{machine.s_max}.")
        if f <= 0:
            raise ValueError("Feed must be > 0.")
        if hz <= 0:
            raise ValueError("PWM frequency must be > 0.")
        patches.append(Patch(
            index=i + 1, row=r, col=c,
            x=layout.origin_x + c * pitch,
            y=top - r * pitch - layout.patch_mm,
            size=layout.patch_mm, power=s, feed=f, freq=hz,
            fluence=_fluence(s, f, layout.interval, machine),
            pulses_per_spot=hz * spot / (f / 60.0),
        ))

    if layout.fiducial:
        # Small solid square above the top-left patch, burnt with the
        # strongest patch settings of the first row, to orient the scan.
        first = [p for p in patches if p.row == 0]
        ref = max(first, key=lambda p: p.fluence)
        size = min(3.0, layout.patch_mm)
        patches.insert(0, Patch(
            index=0, row=-1, col=0, x=layout.origin_x, y=top + layout.gap_mm,
            size=size, power=ref.power, feed=ref.feed, freq=ref.freq,
            fluence=ref.fluence, pulses_per_spot=ref.pulses_per_spot, is_fiducial=True,
        ))

    # Shift right so the overscan of column 0 starts at origin_x.
    shift = max(_overscan(p.feed, machine.accel) for p in patches)
    for p in patches:
        p.x += shift

    unit = lambda a: f"{a.kind} ({AXIS_UNITS[a.kind]})"
    x_label = unit(x_axis)
    y_label = unit(y_axis) if y_axis.kind != "none" else ""
    return patches, x_label, y_label


# ---------------------------------------------------------------------------
# G-code
# ---------------------------------------------------------------------------

def _fmt(v: float) -> str:
    return f"{v:.3f}".rstrip("0").rstrip(".")


class _Writer:
    """Collects G-code and tracks position for the time/bounds estimate."""

    def __init__(self, machine: Machine):
        self.m = machine
        self.lines: List[str] = []
        self.x = self.y = 0.0
        self.minutes = 0.0
        self.bounds = [math.inf, math.inf, -math.inf, -math.inf]

    def _move(self, x, y, feed):
        dist = math.hypot(x - self.x, y - self.y)
        self.minutes += dist / feed
        self.x, self.y = x, y
        b = self.bounds
        b[0], b[1], b[2], b[3] = min(b[0], x), min(b[1], y), max(b[2], x), max(b[3], y)

    def g0(self, x, y):
        self.lines.append(f"G0 X{_fmt(x)} Y{_fmt(y)}")
        self._move(x, y, self.m.travel_feed)

    def g1(self, x=None, y=None, s=0, feed=None):
        x = self.x if x is None else x
        y = self.y if y is None else y
        words = ["G1"]
        if x != self.x:
            words.append(f"X{_fmt(x)}")
        if y != self.y:
            words.append(f"Y{_fmt(y)}")
        words.append(f"S{s}")
        if feed is not None:
            words.append(f"F{feed}")
        self.lines.append(" ".join(words))
        self._move(x, y, feed or self._feed)

    _feed = 1000.0

    def raster(self, p: Patch, interval: float):
        """Serpentine fill of one patch, with laser-off overscan on each line."""
        n_lines = max(1, int(round(p.size / interval)))
        os_ = _overscan(p.feed, self.m.accel)
        x0, x1 = p.x, p.x + p.size
        top = p.y + p.size
        label = "fiducial" if p.is_fiducial else f"patch {p.index} (row {p.row}, col {p.col})"
        self.lines.append(
            f"; --- {label}: S{p.power} F{p.feed} {p.freq}Hz, "
            f"{p.fluence:.2f} J/cm2, {n_lines} lines ---"
        )
        y = top - 0.5 * interval
        self.g0(x0 - os_, y)
        self._feed = p.feed
        self.g1(x0, y, 0, p.feed)
        forward = True
        for i in range(n_lines):
            a, b = (x0, x1) if forward else (x1, x0)
            run_out = b + os_ if forward else b - os_
            if i > 0:
                self.g1(a, y, 0)  # back from the overscan to the patch edge
            self.g1(b, y, p.power)
            self.g1(run_out, y, 0)
            if i + 1 < n_lines:
                y -= interval
                self.g1(run_out, y, 0)
            forward = not forward


def _header(name: str, machine: Machine, layout: Layout, freq: int, set_freq: bool,
            notes: Sequence[str]) -> List[str]:
    lines = [
        f"; LaserCyano calibration sweep: {name}",
        f"; Laser {machine.laser_w:g} W, S range 0..{machine.s_max}, PWM {freq} Hz, "
        f"mode {machine.laser_mode}, focus Z {machine.z_mm:+g} mm",
        f"; Raster {layout.dpi:g} dpi (line interval {layout.interval:.4f} mm), "
        f"patch {layout.patch_mm:g} mm, gap {layout.gap_mm:g} mm",
        "; Requires laser mode ($32=1) and $30=" + str(machine.s_max),
    ]
    lines += [f"; {n}" for n in notes]
    if set_freq:
        cmd = machine.pwm_freq_cmd.format(freq=freq)
        lines += [
            "; Sets the PWM frequency for this file. Send while the machine is idle.",
            cmd,
        ]
    lines += ["G21 G90 G17", "M5 S0", f"{machine.laser_mode} S0"]
    return lines


def _footer() -> List[str]:
    return ["M5 S0", "G0 X0 Y0", "M2"]


def generate_sweep(x_axis: SweepAxis, y_axis: SweepAxis, base_power: float, base_feed: float,
                   machine: Optional[Machine] = None, layout: Optional[Layout] = None,
                   name: str = "cal_sweep") -> SweepResult:
    machine = machine or Machine()
    layout = layout or Layout()
    if machine.laser_mode not in ("M3", "M4"):
        raise ValueError("Laser mode must be M3 or M4.")
    patches, x_label, y_label = build_patches(x_axis, y_axis, base_power, base_feed,
                                              machine, layout)

    split_by_freq = y_axis.kind == "frequency"
    groups: Dict[int, List[Patch]] = {}
    for p in patches:
        key = p.freq if split_by_freq else 0
        groups.setdefault(key, []).append(p)  # the fiducial uses row 0's frequency

    notes = []
    if split_by_freq:
        notes.append("Frequency sweep: run the files one after another, then restore "
                     f"{machine.pwm_freq_cmd.format(freq=int(machine.pwm_freq))}.")

    gcode: Dict[str, str] = {}
    total_minutes = 0.0
    bounds = [math.inf, math.inf, -math.inf, -math.inf]
    for key, group in groups.items():
        fname = f"{name}_{key}Hz.gcode" if split_by_freq else f"{name}.gcode"
        w = _Writer(machine)
        w.lines += _header(name, machine, layout, group[0].freq if split_by_freq
                           else int(machine.pwm_freq), split_by_freq, notes)
        for p in group:
            p.file = fname
            w.raster(p, layout.interval)
        w.lines += _footer()
        w._move(0.0, 0.0, machine.travel_feed)
        gcode[fname] = "\n".join(w.lines) + "\n"
        total_minutes += w.minutes
        for i in range(2):
            bounds[i] = min(bounds[i], w.bounds[i])
            bounds[i + 2] = max(bounds[i + 2], w.bounds[i + 2])

    if split_by_freq:
        gcode[f"{name}_restore_pwm.gcode"] = (
            f"; Restore the normal PWM frequency\n"
            f"{machine.pwm_freq_cmd.format(freq=int(machine.pwm_freq))}\n"
        )

    real = [p for p in patches if not p.is_fiducial]
    flu = [p.fluence for p in real if p.fluence > 0]
    summary = "\n".join([
        f"{len(real)} patches ({x_label}" + (f" x {y_label}" if y_label else "") + ")"
        + (" + orientation mark" if layout.fiducial else ""),
        f"Power S {min(p.power for p in real)}..{max(p.power for p in real)} of {machine.s_max}"
        f"  ({100 * min(p.power for p in real) / machine.s_max:.2f}..."
        f"{100 * max(p.power for p in real) / machine.s_max:.2f} %)",
        f"Feed {min(p.feed for p in real)}..{max(p.feed for p in real)} mm/min, "
        f"PWM {min(p.freq for p in real)}..{max(p.freq for p in real)} Hz",
        (f"Nominal fluence {min(flu):.3g}..{max(flu):.3g} J/cm2 "
         f"({math.log10(max(flu) / min(flu)):.2f} log10 range)" if flu else "No exposed patches"),
        f"Pulses per spot {min(p.pulses_per_spot for p in real):.1f}..."
        f"{max(p.pulses_per_spot for p in real):.1f} (spot {get_spot_size(machine.z_mm):.3f} mm "
        f"at Z {machine.z_mm:+g}; below ~3 the PWM pulses show as dots)",
        f"Raster {layout.dpi:g} dpi = {layout.interval:.4f} mm lines, "
        f"overscan {min(_overscan(p.feed, machine.accel) for p in patches):.1f}..."
        f"{max(_overscan(p.feed, machine.accel) for p in patches):.1f} mm",
        f"Motion area X {bounds[0]:.1f}..{bounds[2]:.1f}, Y {bounds[1]:.1f}..{bounds[3]:.1f} mm",
        f"Estimated time {total_minutes:.1f} min (no acceleration), {len(gcode)} file(s)",
    ] + notes)
    return SweepResult(gcode=gcode, patches=patches, summary=summary,
                       bounds=tuple(bounds), minutes=total_minutes,
                       x_label=x_label, y_label=y_label, notes=notes)


# ---------------------------------------------------------------------------
# Calibration image + legend
# ---------------------------------------------------------------------------

def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def render_layout(result: SweepResult, machine: Machine, px_per_mm: float = 12.0) -> Image.Image:
    """Labelled layout image of the sweep, as seen from above (Y up).

    Patch shade is the relative nominal fluence on a log scale (a cue for
    reading the grid, not a print prediction)."""
    pats = result.patches
    margin = 14.0  # mm, room for axis labels
    x0 = min(p.x for p in pats) - margin
    x1 = max(p.x + p.size for p in pats) + 4.0
    y0 = min(p.y for p in pats) - 4.0
    y1 = max(p.y + p.size for p in pats) + margin
    W = int(round((x1 - x0) * px_per_mm))
    H = int(round((y1 - y0) * px_per_mm))
    img = Image.new("RGB", (W, H), tuple(d.paper_rgb))
    draw = ImageDraw.Draw(img)
    to_px = lambda x, y: ((x - x0) * px_per_mm, (y1 - y) * px_per_mm)

    flu = np.array([p.fluence for p in pats if p.fluence > 0])
    lo, hi = (np.log10(flu.min()), np.log10(flu.max())) if flu.size else (0.0, 1.0)
    paper = np.array(d.paper_rgb, float)
    blue = np.array(d.cyano_dmax_rgb, float)
    small = _font(max(9, int(px_per_mm * 1.3)))
    big = _font(max(11, int(px_per_mm * 1.8)))

    def x_val(p):
        return f"S{p.power}" if result.x_label.startswith("power") else f"F{p.feed}"

    for p in pats:
        t = 0.0 if p.fluence <= 0 else (1.0 if hi == lo else (np.log10(p.fluence) - lo) / (hi - lo))
        col = tuple(int(v) for v in paper + (blue - paper) * (0.12 + 0.88 * t))
        a = to_px(p.x, p.y + p.size)
        b = to_px(p.x + p.size, p.y)
        draw.rectangle([a, b], fill=col, outline=(90, 90, 90))
        if p.is_fiducial:
            draw.text((b[0] + 4, a[1]), "top-left", fill=(60, 60, 60), font=small)
            continue
        ink = (255, 255, 255) if t > 0.45 else (20, 30, 60)
        lines = [f"#{p.index}", f"S{p.power}", f"F{p.feed}"]
        if result.y_label.startswith("frequency"):
            lines.append(f"{p.freq}Hz")
        lines.append(f"{p.fluence:.2g}J")
        draw.multiline_text((a[0] + 3, a[1] + 2), "\n".join(lines), fill=ink, font=small,
                            spacing=1)

    # Axis headings
    real = [p for p in pats if not p.is_fiducial]
    if result.y_label:
        head_y = max(p.y + p.size for p in pats)  # above the orientation mark
        for p in [p for p in real if p.row == 0]:
            cx, cy = to_px(p.x + p.size / 2, head_y)
            draw.text((cx, cy - 4), x_val(p), fill=(30, 30, 30), font=big, anchor="md")
        for p in [p for p in real if p.col == 0]:
            v = {"power": f"S{p.power}", "speed": f"F{p.feed}",
                 "frequency": f"{p.freq}Hz"}[result.y_label.split()[0]]
            cx, cy = to_px(p.x, p.y + p.size / 2)
            draw.text((cx - 6, cy), v, fill=(30, 30, 30), font=big, anchor="rm")
    title = f"columns: {result.x_label}" + (f"   rows: {result.y_label}" if result.y_label else "")
    title += (f"   |   {machine.laser_w:g} W, S max {machine.s_max}, Z {machine.z_mm:+g} mm"
              "   |   J = nominal fluence J/cm2")
    draw.text((6, 4), title, fill=(30, 30, 30), font=big)
    return img


def write_outputs(result: SweepResult, machine: Machine, layout: Layout,
                  out_dir: os.PathLike = Path("scratch") / "calibration",
                  name: str = "cal_sweep") -> List[str]:
    """Write G-code, layout PNG and CSV legend. Returns the file paths."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob(f"{name}*"):
        old.unlink()

    paths = []
    for fname, text in result.gcode.items():
        path = out_dir / fname
        path.write_text(text, encoding="ascii", newline="\n")
        paths.append(str(path))

    png = out_dir / f"{name}_layout.png"
    px_mm = 12.0
    render_layout(result, machine, px_mm).save(png, dpi=(px_mm * 25.4, px_mm * 25.4))
    paths.append(str(png))

    # Legend for reading the scan; `pwm` + `density` match calculate_hd_curve.py.
    legend = out_dir / f"{name}_legend.csv"
    with legend.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["patch", "row", "col", "x_mm", "y_mm", "size_mm", "pwm", "power_pct",
                    "feed_mm_min", "pwm_hz", "fluence_j_cm2", "pulses_per_spot", "dpi",
                    "z_mm", "gcode_file", "density"])
        for p in result.patches:
            if p.is_fiducial:
                continue
            w.writerow([p.index, p.row, p.col, f"{p.x:.3f}", f"{p.y:.3f}", f"{p.size:g}",
                        p.power, f"{100 * p.power / machine.s_max:.3f}", p.feed, p.freq,
                        f"{p.fluence:.4f}", f"{p.pulses_per_spot:.2f}", f"{layout.dpi:g}",
                        f"{machine.z_mm:g}", p.file, ""])
    paths.append(str(legend))
    return paths
