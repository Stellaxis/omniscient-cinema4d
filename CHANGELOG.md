# 1.1.1

### Fix
- Automatically correct the repeated first frame and missing last frame on affected 23.976 fps movies in Cinema 4D for macOS. Reimport the original movie with your .omni file.
- Keep baked cameras and video backgrounds aligned at 23.976, 29.97 and 59.94 fps, including shots without separate camera FPS metadata.

# 1.1.0 - (2025.11.07)

### Performance
- Optimize Omniscient tag execution and importer UI refresh to reduce redraw churn

### Fix
- Scope importer axis and scale prefs correctly
- Fix camera tag BaseDraw gating and visibility writes

# 1.0.1 - (2024.05.10)

### Fix
- Support Python 3.9

# 1.0.0 - (2024.04.14)

### Features
- Import omniscient file (.omni)
- Load camera (.abc)
- Load video (.mov)
- Load single geometry (.obj)
