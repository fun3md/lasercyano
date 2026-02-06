# Laser Raster Scan Power Delivery Calculator

## Overview
This Jupyter calculation predicts the laser power delivered to a medium during rasterized scanning, accounting for beam propagation, PWM control, scan speed, and defocus effects.

## Physics Models

### 1. Gaussian Beam Propagation
The laser spot size varies with z-offset according to:

\[ w(z) = w_0 \sqrt{1 + \left(\frac{z}{z_R}\right)^2} \]

where:
- \( w_0 \) = beam waist radius at focus (mm)
- \( z \) = z-offset from focal plane (mm)
- \( z_R = \frac{\pi w_0^2}{\lambda} \) = Rayleigh range (mm)
- \( \lambda \) = wavelength (mm)

### 2. PWM Duty Cycle Mapping
Image intensity (0-255) maps to PWM duty cycle:

\[ \text{duty}(x,y) = \frac{\text{PWM}_{\min} + I(x,y) \times (\text{PWM}_{\max} - \text{PWM}_{\min})}{255} \]

### 3. Time-Averaged Power
The effective power at each pixel:

\[ P_{\text{avg}}(x,y) = P_{\text{max}} \times \text{duty}(x,y) \]

### 4. Peak Irradiance
For a Gaussian beam profile:

\[ I_{\text{peak}}(x,y) = \frac{2 P_{\text{avg}}(x,y)}{\pi w(z)^2} \]

### 5. Fluence (Energy Density)
Energy delivered per unit area:

\[ \Phi(x,y) = \frac{P_{\text{avg}}(x,y) \times t_{\text{dwell}}}{A_{\text{spot}}} \]

where:
- \( t_{\text{dwell}} = \frac{\Delta x}{v_{\text{scan}}} \) = pixel dwell time
- \( \Delta x \) = pixel spacing (mm)
- \( v_{\text{scan}} \) = feedrate (mm/s)

### 6. Line Energy
Energy per unit scan length:

\[ E_{\text{line}}(x,y) = \frac{P_{\text{avg}}(x,y)}{v_{\text{scan}}} \]

## Input Parameters

| Parameter | Description | Example Unit |
|-----------|-------------|--------------|
| `image` | Grayscale pattern (0-255) | PIL Image or numpy array |
| `requested_power_W` | Maximum laser output | 40 W |
| `pwm_freq_Hz` | PWM frequency | 20000 Hz |
| `pwm_step_min` | Minimum PWM value | 0 |
| `pwm_step_max` | Maximum PWM value | 255 |
| `feedrate_mm_min` | Scan speed | 3000 mm/min |
| `z_offset_mm` | Distance from focus | 2.0 mm |
| `wavelength_nm` | Laser wavelength | 10600 nm (CO₂) |
| `spot_size_0mm` | Beam radius at focus | 0.1 mm |

## Output Results

The calculator provides spatial maps of:

1. **PWM Duty Cycle** - Control signal percentage (0-1)
2. **Average Power** - Time-averaged power at each pixel (W)
3. **Peak Irradiance** - Maximum intensity (W/mm²)
4. **Fluence** - Energy density (J/mm²)
5. **Line Energy** - Energy per scan length (J/mm)

## Key Assumptions

1. **Gaussian Beam**: Assumes TEM₀₀ mode with Gaussian intensity profile
2. **Steady State**: Thermal effects and material response not modeled
3. **Linear PWM**: Assumes linear relationship between duty cycle and power
4. **Constant Feedrate**: No acceleration/deceleration effects
5. **No Overlap**: Pixels treated independently (valid when pixel spacing > spot size)

## Usage Example

```python
from laser_raster_calculator import LaserRasterCalculator
from PIL import Image

# Load your image
img = Image.open('pattern.png').convert('L')

# Initialize calculator
calc = LaserRasterCalculator(
    image=img,
    requested_power_W=40.0,
    pwm_freq_Hz=20000,
    pwm_step_min=0,
    pwm_step_max=255,
    feedrate_mm_min=3000,
    z_offset_mm=2.0,
    wavelength_nm=10600,
    spot_size_0mm=0.1
)

# Generate report
report = calc.generate_report(pixel_spacing_mm=0.1)

# Visualize
calc.plot_results(report)
```

## Advanced Considerations

### Spot Overlap
When pixel spacing \( \Delta x < w(z) \), spots overlap. The effective fluence becomes:

\[ \Phi_{\text{eff}} = \sum_{i} \Phi_i \times \text{overlap}_i \]

### Pulse Effects
At high PWM frequencies and slow feedrates, multiple pulses hit each location. Number of pulses per pixel:

\[ N_{\text{pulses}} = f_{\text{PWM}} \times t_{\text{dwell}} \]

### Defocus Factor
Power density reduction due to defocus:

\[ \text{Defocus Factor} = \left(\frac{w_0}{w(z)}\right)^2 = \frac{1}{1 + (z/z_R)^2} \]

## Validation

To validate predictions:
1. Measure burn patterns at known power/speed combinations
2. Compare calculated fluence to material ablation threshold
3. Verify spot size measurements using beam profiler or burn paper
4. Check PWM linearity with power meter

## References

- Gaussian beam propagation: ISO 11146
- Laser-material interaction: Ready, J. F. "Industrial Applications of Lasers"
- PWM control: Typical laser controller specifications
