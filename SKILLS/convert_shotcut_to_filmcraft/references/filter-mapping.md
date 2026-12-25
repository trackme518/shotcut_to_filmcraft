# Filter mapping reference

This converter was derived and validated against a 3840x2160 30 fps Shotcut project with 5 video and 5 audio tracks, 38 clips and embedded custom LUT.

## LUT (`avfilter.lut3d`, `lut3d`)

- Shotcut stores the cube path in `av.file` (or `file` / `resource`).
- Paths are resolved relative to the `.mlt` directory when not absolute.
- Each unique cube is imported once with FilmCraft `lut.import` and applied to every matching clip with `effects.apply lumetri` followed by `lumetri.setInputLut`.
- FilmCraft embeds the cube text in `project.luts` on save, so the project does not depend on the LUT file remaining at its original path.

## Default scaling

Shotcut contains media inside the project frame preserving aspect. FilmCraft's default media scaling only shrinks oversized media, so the converter explicitly sets motion position/scale for every clip:

- compute source display width: `src_w * (src_par / seq_par)`;
- `fit = min(seq_w / src_disp_w, seq_h / src_disp_h)`;
- set `motion.position = [seq_w/2, seq_h/2]` and `motion.scale = fit * 100`.

Example: 1920x1200 in 3840x2160 → fit = 1.8 → scale 180%, centered, pillarboxed 192 px each side. 3840x2160 → 100%.

## Affine (Size, Position & Rotate)

`transition.rect` is `x y width height opacity` (or percentage notation). FilmCraft has no single affine effect; the converter maps the static result to intrinsic `motion`:

1. Convert percentages to sequence pixels when `%` is present.
2. Fit the source into the rect preserving aspect: `fit = min(rw / src_disp_w, rh / src_disp_h)`.
3. Align the fitted rectangle within the rect using `transition.halign` (`left`, `center`, `right`) and `transition.valign` (`top`, `middle`, `bottom`).
4. `motion.position = fitted center`, `motion.scale = fit * 100`.
5. If rect opacity is below 100%, map it to intrinsic `opacity.opacity` in percent.

Example from the validated project: rect `-13.76 -129.5 3870.72 2419 1` on a 1920x1200 source in 3840x2160 gives fit = `min(3870.72/1920, 2419/1200) = 2.015833…` → scale ≈ `201.583%`, position `[1921.6, 1080]`, which renders within ~1/255 of Shotcut.

`transition.distort=1`, rotation and skew are not supported.

## Contrast (`lift_gamma_gain`)

FilmCraft `levels` operates in display-encoded values:

```
out = out_black + clamp((v - in_black) / (in_white - in_black), 0, 1)^(100/gamma_param) * (out_white - out_black)
```

Shotcut `lift_gamma_gain` with zero lift computes `(gain * v)^(1/gamma_shotcut)`:

- `exponent = 1 / gamma_shotcut`
- `levels.gamma = 100 / exponent` (for gamma=0.5 → exponent 2 → `gamma=50`)
- gain ≥ 1: `in_white = 255 / gain`, `out_white = 255` (gain=1.5 → `in_white=170`)
- gain < 1: `in_white = 255`, `out_white = 255 * gain^exponent`

`in_black=0` and `out_black=0`. Per-channel values that differ, or non-zero lift, raise a conversion error.

Validated example: Shotcut lift=0, gamma=0.5, gain=1.5 equals FilmCraft `levels` with `in_white=170`, `gamma=50`, defaults otherwise (`clip((1.5x)^2, 0, 1)`).

## Brightness as opacity

Shotcut's `brightness` filter with default level 1 acts as opacity when alpha is varied:

- `alpha=1.08` → FilmCraft opacity 100% (FilmCraft accepts 0..100; overexposure is clamped).
- `alpha=0` → opacity 0%.

Alpha is clamped to 0..100. `level != 1` is unsupported unless `--allow-unsupported` (then skipped with a warning).

## Blend modes (`qtblend_mode`, `qtblend`)

FilmCraft renderer uses the intrinsic `opacity` effect (`blend` parameter) for track compositing:

| MLT mode | FilmCraft blend |
|---:|---|
| 0 | Normal |
| 12 | Linear Dodge (Add) |
| 13 | Multiply |
| 14 | Screen |
| 15 | Overlay |
| 16 | Darken |
| 17 | Lighten |
| 18 | Color Dodge |
| 19 | Color Burn |
| 20 | Hard Light |
| 21 | Soft Light |
| 22 | Difference |
| 23 | Exclusion |

Only the first `opacity` effect is read by FilmCraft's renderer. Never add a second opacity effect; set both opacity and blend on the intrinsic effect.

## Hidden tracks

- Shotcut playlist4 (V5 video track) `hide="video"` maps to FilmCraft `timeline.setTrack {"track":"V5","enabled":false}` while keeping linked A5 audio enabled.
- `hide="audio"` maps to muting the corresponding audio track.
- Video edits and filters on a hidden track remain in the project, matching Shotcut.

## Disabled filters

Shotcut filters with `disable="1"` (or true/yes) are inactive and intentionally omitted. In the validated project these were: one LUT filter on V3, V5 affine/brightness filters, and V5 brightness filters. Re-enabling them in the original `.mlt` would make them active and the converter would include them.

## Render verification

Reference frames were rendered from Shotcut with `melt` at the same frame numbers and compared to FilmCraft `file.exportFrame` PNGs. Mean absolute error per channel was about 0.02–1.05 out of 255 across LUT, affine, contrast, opacity and Screen test frames, with layout and timing matching exactly. Differences come from colour conversion/GPU precision and are visually negligible.
