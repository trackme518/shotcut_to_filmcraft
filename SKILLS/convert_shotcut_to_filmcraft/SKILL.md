---
name: convert_shotcut_to_filmcraft
description: Convert Shotcut/MLT projects (.mlt) into FilmCraft projects (.fcproj) using FilmCraft's local control server, preserving exact timeline timing, track layout, linked audio, hidden tracks, LUTs, position/zoom/scale, opacity, contrast/levels and Screen blends. Use whenever the user asks to migrate, convert or batch-convert a Shotcut .mlt project to FilmCraft, validate a Shotcut-to-FilmCraft conversion, map Shotcut filters to FilmCraft effects, or troubleshoot a converted .fcproj that FilmCraft refuses to open.
---

# Convert Shotcut/MLT to FilmCraft

`scripts/convert_shotcut_to_filmcraft.py` is a self-contained converter. It reads a Shotcut/MLT `.mlt` project (never modifying it), drives an isolated headless FilmCraft instance over its local control server, and saves a valid FilmCraft schema v19 `.fcproj`. Media is referenced from its original path, never copied. LUT `.cube` data is embedded into the `.fcproj` so the LUT travels with the project.

## Quick start

```bash
python3 scripts/convert_shotcut_to_filmcraft.py /path/to/horizontal.mlt
```

Default output: `<script directory>/<input stem>.fcproj` (for example `scripts/horizontal.fcproj`). Use `--out-dir <dir>` or `--output <file.fcproj>` to choose another destination. The input and all media are only read.

Useful flags:

| Flag | Purpose |
|---|---|
| `--out-dir DIR` | Directory for `<stem>.fcproj` (default: script directory) |
| `--output FILE` | Exact output path; overrides `--out-dir` |
| `--force` | Overwrite an existing output file |
| `--filmcraft-app PATH` | Alternative `FilmCraft.app` (default `/Applications/FilmCraft.app`) |
| `--allow-unsupported` | Warn and skip unknown active filters instead of failing |
| `--verbose` | Progress on stderr (tracks, clips, LUTs) |
| `--quiet` | Suppress human summary |
| `--keep-data` | Keep temporary FilmCraft data directory for debugging |

Exit codes: `0` success, `1` conversion or validation error, `2` bad input/output arguments.

## Requirements

- macOS with FilmCraft installed (default `/Applications/FilmCraft.app`). Tested with FilmCraft 0.21.1.
- Python 3.9+ using only the standard library. No virtual environment or `pip install` is required.

If the script is later extended with third-party packages, create an isolated environment inside the skill and freeze it:

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip
# python3 -m pip install <packages>
pip freeze > requirements.freeze.txt
deactivate
```

For this version, `requirements.txt` is intentionally comment-only: there are no dependencies. Do not add a `.venv` to the skill; rebuild it from the instructions above when needed.

## Workflow for an agent

1. Confirm the input `.mlt` exists. Do not edit or rewrite it; compare its hash before and after conversion when verification matters.
2. Run the converter with `--verbose` so clip placement and LUT imports are visible:
   ```bash
   python3 scripts/convert_shotcut_to_filmcraft.py /path/to/edit.mlt --verbose
   ```
3. Check the summary: project name matches the output filename stem, clip count, LUT count, and reopen result `missingMedia=0`, `schemaVersion=19`.
4. Optionally inspect the saved `.fcproj` as JSON to confirm `format: "filmcraft.project"`, `schema_version: 19`, tracks, clip timing and embedded `project.luts`.
5. Tell the user how to open it in FilmCraft (see below). Double-clicking a converted `.fcproj` from Finder may produce macOS's misleading "FilmCraft cannot open files in the FilmCraft Project format" error even for valid files. Launch FilmCraft first, then use **File → Open…** (`Cmd+O`), or run:
   ```bash
   /Applications/FilmCraft.app/Contents/MacOS/FilmCraft /path/to/converted.fcproj
   ```

## How the converter works

1. Parses the MLT `<profile>` (resolution, frame rate, pixel aspect), chains/producers (source media metadata and filters), playlists, and the Shotcut timeline tractor (track order, hide flags, timeline out point).
2. Converts MLT clock times and frame positions to project frames, then to FilmCraft ticks (`254016000000` ticks per second, rounded per project fps).
3. Starts an isolated headless FilmCraft control server on a free localhost port with a random token and temporary data directory. It never touches the user's FilmCraft preferences, workspace or project data.
4. Creates the project, a sequence with the same resolution/fps, 48000 Hz stereo audio, and matching video/audio track counts. Video tracks are created first (`V1..Vn`), linked audio tracks follow (`A1..An`); standalone Shotcut audio tracks become extra audio tracks.
5. Imports every distinct media file once by absolute path (no copying). Media items inherit original files' native properties.
6. Imports each distinct LUT `.cube` once and caches its library reference for all LUT filters.
7. Places every playlist entry at its exact frame position, source in point and duration on the matching `Vn`/`An` tracks, linked.
8. Applies active filters only (filters with Shotcut `disable="1"` are skipped), then disables video for Shotcut `hide="video"` tracks and mutes audio for `hide="audio"` tracks.
9. Saves the `.fcproj`, reopens it headlessly, and fails if `missingMedia` is non-zero. The temporary server is terminated and its data directory removed (unless `--keep-data`).

The project name in FilmCraft follows the saved filename stem. The sequence is named `Sequence 01`.

## Filter mapping

Only active filters whose range overlaps the playlist entry are applied. See `references/filter-mapping.md` for derivations and formulas.

| Shotcut / MLT filter | FilmCraft mapping | Details |
|---|---|---|
| `avfilter.lut3d`, `lut3d` | `lumetri` effect + embedded input LUT | Cube file imported once, embedded in `project.luts`; applied per clip |
| `affine` (Size, Position & Rotate) | intrinsic `motion` position + scale | Rect contain-fit preserving aspect and alignment; opacity < 100% maps to clip opacity; `distort=1` rejected |
| Default scaling (no affine) | intrinsic `motion` position + scale | Contain fit to sequence so smaller sources match Shotcut (e.g. 1920x1200 in 3840x2160 → 180%, centered) |
| `lift_gamma_gain` (Contrast) | `levels` | Uniform channels, zero lift: `exponent = 1/gamma`; gain ≥ 1 → `in_white=255/gain`, else `out_white=255*gain^exponent`; `gamma_param=100/exponent` |
| `brightness` (Opacity) | intrinsic `opacity.opacity` | `alpha*100` clamped to 0..100; whole filters only, `level != 1` rejected unless `--allow-unsupported` |
| `qtblend_mode`, `qtblend` | intrinsic `opacity.blend` | Mode table: 0 Normal, 12 Linear Dodge (Add), 13 Multiply, 14 Screen, 15 Overlay, 16 Darken, 17 Lighten, 18 Color Dodge, 19 Color Burn, 20 Hard Light, 21 Soft Light, 22 Difference, 23 Exclusion |

The converter modifies intrinsic `motion` and `opacity` effects directly and never creates duplicate opacity effects, because FilmCraft's renderer uses only the first `opacity` effect.

## Validation

A successful run prints `Reopen: missingMedia=0, schema=19`. To test render equivalence on a known project, compare exported FilmCraft frames with Shotcut/melt reference frames at the same frame numbers; allow small differences from GPU colour/LUT/blend precision. For command examples and expected project structure, read `references/troubleshooting.md`.

## Limitations and edge cases

- **Unsupported active filters**: the converter fails by default so silent visual changes are avoided. `--allow-unsupported` skips them with warnings. Tractor/output-level active filters are likewise rejected.
- **Filter timing**: partial filter in/out ranges are applied to the whole clip if they overlap the clip's source range.
- **Lift/gamma/gain**: only uniform channels and zero lift are supported; per-channel or non-zero lift raises an error.
- **Affine**: rotation, skew and `distort=1` are not translated. Position/scale/opacity only.
- **Source metadata**: chains must include `meta.media.width` and `meta.media.height` (or codec width/height) and the media file must exist at its resolved path.
- **Audio**: audio is placed and linked with source trims and track layout, but Shotcut audio filters are not remapped.
- **Frame rate**: timeline positions use the MLT project frame rate (`round(seconds*fps)`); native media frame-rate differences are handled by FilmCraft's media pool.
- **Output exists**: the script refuses to overwrite unless `--force` is passed. Originals are never deleted or modified.

## Included files

- `scripts/convert_shotcut_to_filmcraft.py` — the complete converter (stdlib only).
- `references/filter-mapping.md` — exact mapping math and verified mappings.
- `references/troubleshooting.md` — opening errors, validation and debugging.
- `evals/evals.json` — realistic trigger/test prompts with expectations.
- `requirements.txt` — dependency note (no packages needed).
