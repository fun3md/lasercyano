import numpy as np
import os

# Dither Image Defaults
input_img_path = "E:\projects\cyanosources\select\IMG_9022.jpg"  # The "clean" image
# Set stable power levels for UV laser on Cyanotype with valid response data in LUT
power_levels = np.array([0, 0, 0, 1.0], dtype=np.float32)
# power_levels = np.array([0,0, 0, 0, 1.0], dtype=np.float32)
target_image_dpi = 390  # Set this to the DPI of your input_img_path
TARGET_LONGEST_EDGE_MM = 270  # Set the desired length of the longest side in mm

# IMPORTANT: Use calibrated LUT with correct column format (Distance_(pixels), Gray_Value)
# NOT uv_laser_response.csv which has wrong columns!
runout_mm = 2.0

percentile = 93
pre_adj_strength = 0.5
pre_gamma = 1.0
# Use calibrated LUT - this file has the correct column format (Distance_(pixels), Gray_Value)
# NOT uv_laser_response.csv which has wrong columns!
lut_file = "cal_data/imagej_cal_scan_dithered.csv"


BLUE_NOISE_PATH = os.path.join(".", "bluenoise", "128_128", "LDR_LLL1_0.png")
kernel_file = "cal_data/avg_deconvolution_kernel_1200dpi.npy"
kernel_source_dpi = 1200

# --- Print simulation (cyanotype physics, see cyano_physics.py) ---
# Conditions the calibration gradient in `lut_file` was printed with. The
# exposure model (dose spread, H&D curve) is fitted against that scan, so
# these must describe the calibration print, not the current job.
calibration_dpi = 390
calibration_power_levels = power_levels
calibration_blue_noise = BLUE_NOISE_PATH
# Colours (sRGB 0-255) for rendering: bare paper and a fully exposed,
# washed and oxidized cyanotype. Only the hue of the blue is used; its
# depth comes from the calibration scan.
paper_rgb = (245, 242, 232)
cyano_dmax_rgb = (22, 52, 96)

# --- Dither ---
# Adjust these paths as needed
INPUT_IMAGE_PATH = "scratch/corrected_pre_dither.png"
post_img_path = "scratch/post_dither.png"


# --- CalChart CONFIGURATION ---
DPI = 318
MAX_STEPS = 80  # Your hardware max power steps
PATCH_SIZE_MM = 10
GAP_MM = 2
COLUMNS = 9
# 81 steps total (0 to 80), perfect for a 9x9 grid

# ==========================================
# Laser Setting Helper Default Parameters
# ==========================================
target_z = -1.0  # Desired Focus Depth (mm) e.g., -1.0, -2.0
feedrate = 3500  # Speed (mm/min)
pwm_freq = 2500  # PWM Frequency (Hz), current controller setting
overlap_target = 0.50  # Desired Overlap (20% is standard for smooth floors)

# Machine Baseline (TTS-55 Pro Data based on our conversation)
base_spot_0mm = 0.08  # Spot size at perfect focus
base_spot_2mm = 0.18  # Spot size at -2mm defocus
max_scale = 4000  # S-Value Scale (1000 or 255)

# Known "Good" calibration point (from our findings at -2mm)
ref_z = -2.0
ref_power_min = 20
ref_power_max = 90

# ==========================================
# Calibration sweep G-code (10 W GRBL UV laser)
# ==========================================
laser_power_w = 10.0  # Optical output at S = grbl_s_max
grbl_s_max = 4000  # $30 (S range 0..grbl_s_max, $31 = 0)
grbl_pwm_freq = pwm_freq  # Current PWM frequency (Hz)
# Command that sets the PWM frequency (grblHAL: $33). Only used by
# frequency sweeps; {freq} is replaced by the value in Hz.
grbl_pwm_freq_cmd = "$33={freq}"
grbl_accel = 1000  # $120/$121 acceleration (mm/s^2), sizes the overscan
travel_feed = 6000  # Assumed G0 rate (mm/min), only for the time estimate
sweep_patch_mm = 8.0
sweep_gap_mm = 2.0
