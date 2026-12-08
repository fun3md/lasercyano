#!/usr/bin/env python3
"""
calculate_hd_curve.py

Script to compute the Hurter-Driffield (HD) curve (D-LogE curve) for
laser-exposed cyanotype paper.

Expected input: a CSV file with two columns:
    pwm        : PWM duty cycle value (0-4095 or 0-255)
    density    : Measured optical density (raw scanner counts or calibrated OD)

The CSV should include a row with zero exposure (e.g., pwm=0) that represents
the base+fog density. The script will:
    1. Load the data.
    2. Subtract the base fog density from all measurements.
    3. Compute the relative exposure (log10 of PWM or absolute fluence).
    4. Plot the net density vs. log10(exposure).
    5. Save the plot as 'hd_curve.png' and also output basic statistics.

Usage:
    python calculate_hd_curve.py path/to/hd_calibration_data.csv
"""

import sys
import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
import pathlib

def compute_hd_curve(csv_path: pathlib.Path):
    # ------------------------------------------------------------------
    # 1. Load data
    # ------------------------------------------------------------------
    df = pd.read_csv(csv_path)
    # Expect columns: pwm, density (case-insensitive)
    df.columns = [c.strip().lower() for c in df.columns]
    if 'pwm' not in df.columns or 'density' not in df.columns:
        raise ValueError("CSV must contain 'pwm' and 'density' columns.")
    
    # ------------------------------------------------------------------
    # 2. Compute net density (subtract zero-exposure level)
    # ------------------------------------------------------------------
    # Assume the zero-exposure row has pwm == 0 (or the minimum pwm)
    zero_row = df[df['pwm'] == 0]
    if zero_row.empty:
        # fallback: use the row with minimum pwm
        zero_row = df.loc[df['pwm'].idxmin()]
        print("Warning: No exact zero PWM row found; using row with minimum PWM as baseline.")
    base_density = zero_row['density']
    df['net_density'] = df['density'] - base_density
    
    # ------------------------------------------------------------------
    # 3. Compute exposure (log10 of relative PWM)
    # ------------------------------------------------------------------
    # Avoid log(0); replace zero PWM with a small epsilon
    epsilon = 1e-3
    df['log_exposure'] = np.log10(df['pwm'].replace(0, epsilon))
    
    # ------------------------------------------------------------------
    # 4. Plot
    # ------------------------------------------------------------------
    plt.figure(figsize=(8, 6))
    plt.plot(df['log_exposure'], df['net_density'], 'o-', label='Measured')
    plt.xlabel('log10 (Relative Exposure)')
    plt.ylabel('Net Optical Density')
    plt.title('HD Curve (D‑LogE) for Cyanotype Paper')
    plt.grid(True, which='both', ls='--', lw=0.5)
    plt.legend()
    
    # Save figure
    output_plot = csv_path.parent / 'hd_curve.png'
    plt.tight_layout()
    plt.savefig(output_plot, dpi=300)
    plt.close()
    print(f"HD curve plot saved to {output_plot}")
    
    # ------------------------------------------------------------------
    # 5. Print summary statistics
    # ------------------------------------------------------------------
    # Speed point: exposure (log) at which net density = 1.0
    speed_point = df.loc[(df['net_density'] >= 1.0)].iloc[0]['log_exposure']
    print(f"Speed point (log10 exposure for D=1.0): {speed_point:.3f}")
    
    # Linear region slope (gamma) - fit on middle 20% of data
    mid_start = int(0.4 * len(df))
    mid_end = int(0.6 * len(df))
    slope, _ = np.polyfit(df['log_exposure'].iloc[mid_start:mid_end],
                          df['net_density'].iloc[mid_start:mid_end], 1)
    print(f"Estimated gamma (linear region slope): {slope:.3f}")
    
    # Dmax: maximum net density observed
    dmax = df['net_density'].max()
    print(f"Maximum measured net density (Dmax): {dmax:.3f}")

if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python calculate_hd_curve.py <path_to_csv>")
        sys.exit(1)
    csv_file = pathlib.Path(sys.argv[1])
    if not csv_file.is_file():
        print(f"Error: File {csv_file} does not exist.")
        sys.exit(1)
    compute_hd_curve(csv_file)