# Troubleshooting and validation

## FilmCraft says it cannot open the `.fcproj` when double-clicked

Symptom: `The document “converted.fcproj” could not be opened. FilmCraft cannot open files in the “FilmCraft Project” format.` This can happen for a structurally valid schema v19 project due to macOS document-opening/LaunchServices behaviour, not a corrupt project.

Open it by:

1. Launch FilmCraft first (`open -a /Applications/FilmCraft.app`), then **File → Open…** (`Cmd+O`) and pick the `.fcproj`;
2. or from Terminal:
   ```bash
   /Applications/FilmCraft.app/Contents/MacOS/FilmCraft /path/to/converted.fcproj
   ```

Confirm the file is valid without the GUI: the converter already reopens the saved project via the control server and requires `missingMedia: 0`, `migrated: false`, `schemaVersion: 19`. A valid file starts with `{"format":"filmcraft.project","schema_version":19,"generator":"FilmCraft 0.21.1",...}` and parses as JSON.

## Converter says FilmCraft control server did not become ready

- Ensure `/Applications/FilmCraft.app` exists; pass `--filmcraft-app /path/to/FilmCraft.app` if installed elsewhere.
- Check whether FilmCraft is already running normally. The converter launches its own isolated instance with `--empty --control <port> --no-recover`; no need to close the GUI, but the app must be executable.
- Use `--keep-data` and inspect the temporary `fc_convert_*` directory logs.

## Leftover headless FilmCraft processes

Normal runs stop their own server by matching the `FilmCraft` process command containing the exact `--control <port>` argument (macOS `pgrep` is not reliable with `\s` patterns). If a run was killed externally, find and terminate leftovers:

```bash
ps -axo pid=,args= | grep '[F]ilmCraft.*--control'
```

Do not kill a user's normal GUI FilmCraft session.

## Output file already exists

The converter refuses to overwrite by default. Use `--force` only when replacing the generated `.fcproj` is intended. Original `.mlt` and media files are never written to.

## Unsupported filter errors

Default mode fails with `Unsupported active filter(s): ...` so nothing is silently dropped. Options:

- If the filter is disabled in Shotcut, it should be skipped automatically; verify `disable="1"` in the MLT and that your Shotcut version uses the filter IDs listed in `SKILL.md`.
- Use `--allow-unsupported` to skip unknown active filters with warnings. Review the affected clips in FilmCraft afterwards.

## Media not found or missing dimensions

- Media paths are resolved relative to the `.mlt` directory if not absolute. The converter fails if any referenced file is missing.
- Chains must include `meta.media.width` and `meta.media.height` (or `meta.media.0.codec.width/height`). Shotcut-generated `.mlt` files normally include these.

## Validate a converted project manually

Inspect JSON structure with Python (no extra packages needed):

```python
import json, sys
d = json.load(open(sys.argv[1]))
assert d["format"] == "filmcraft.project"
assert d["schema_version"] == 19
proj = d["project"]
print(proj["name"], len(proj.get("luts", [])), len(proj["saved_media_paths"]))
```

Check that no media was copied next to the output, that `project.luts` contains the embedded cube text, and that `saved_media_paths` points at original files.

Compare rendered frames if required: export a FilmCraft frame with control command `file.exportFrame` (`target: "program"`, `time: frame * 254016000000 / fps`) and render the same frame from Shotcut with `melt <project.mlt> -consumer avformat:<out.png> vcodec=png an=1 in=<frame> out=<frame>`. Compare pixel arrays (PIL/numpy needed only for this optional check) and inspect the bounding boxes for scaling/crop issues.

## Timing notes

- FilmCraft uses `254016000000` ticks per second; per-frame ticks are rounded from `TICKS_PER_SECOND * fps_den / fps_num`.
- MLT clock strings are converted with `round(seconds * fps)`.
- Playlist entry duration is `out_frame - in_frame + 1`.
- Project duration comes from the Shotcut tractor `out` point (`out + 1` frames) when present, otherwise the longest track.
