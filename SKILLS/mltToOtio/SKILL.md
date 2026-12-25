---
name: mlt-to-otio
description: Convert Shotcut .mlt projects to OpenTimelineIO .otio timelines, including relative media paths, preserved track/clip/filter/transition/marker metadata, and verification. Use whenever the user asks to translate, export, convert, or inspect a Shotcut .mlt project as .otio/OpenTimelineIO, even if they only mention Shotcut or timeline interchange.
---

# mltToOtio

Use this skill to convert any Shotcut/MLT project (`*.mlt`) into an
OpenTimelineIO file (`*.otio`) and verify that the conversion matches the
source. The converter is read-only for the input `.mlt`.

## Files in this skill

- `scripts/mltToOtio.py` — converter CLI
- `scripts/verify_conversion.py` — property/path verifier
- `scripts/ensure_venv.py` — creates/reuses the local venv (stdlib only)
- `requirements.txt` — pinned dependencies captured with `pip freeze`

## Step 1 — Ensure the local venv (first run and reuse)

All Python packages must stay inside this skill folder, never installed
system-wide. The venv lives at `build/venv` inside this skill directory and is
not published; the agent builds it on first run and reuses it afterwards.

From the skill directory, run the bootstrap with any system Python (`python3`
on POSIX, `py -3` or `python` on Windows):

```bash
python3 scripts/ensure_venv.py
```

Windows PowerShell/CMD:

```powershell
py -3 scripts\ensure_venv.py
```

What it does:
1. Looks for `build/venv` (`build/venv/bin/python` on POSIX,
   `build\venv\Scripts\python.exe` on Windows).
2. If the interpreter and pinned imports are already usable, it reuses it.
3. Otherwise creates `build/venv`, installs `requirements.txt` into it with
   that venv's pip, and prints the venv Python path on stdout.

Use the printed interpreter path for the next steps (capture it, or use the
platform path directly):

- POSIX: `build/venv/bin/python`
- Windows: `build\venv\Scripts\python.exe`

Manual fallback if the helper cannot be used:

```bash
# POSIX
python3 -m venv build/venv
build/venv/bin/python -m pip install --upgrade pip
build/venv/bin/python -m pip install -r requirements.txt
build/venv/bin/python -m pip freeze
```

```powershell
# Windows
py -3 -m venv build\venv
build\venv\Scripts\python.exe -m pip install --upgrade pip
build\venv\Scripts\python.exe -m pip install -r requirements.txt
build\venv\Scripts\python.exe -m pip freeze
```

To refresh the pinned dependency list after an intentional upgrade, run
`<venv-python> -m pip freeze > requirements.txt` (or update the pins), then
rerun the helper; it repairs the venv when pinned versions do not match.
Never run global `pip install`.

## Step 2 — Convert the `.mlt` file

Pass the input `.mlt` and an explicit output file or folder. Use `<venv-python>`
as discovered in Step 1 and quote paths with spaces.

```bash
<venv-python> scripts/mltToOtio.py path/to/project.mlt -o path/to/export
# or a specific file
<venv-python> scripts/mltToOtio.py path/to/project.mlt -o path/to/export/project.otio
```

- With no `-o`, the `.otio` is written next to the script
  (`scripts/<project>.otio`).
- `--same-dir` writes it next to the input `.mlt`.
- Source media `target_url` values in the `.otio` are always rewritten
  relative to the directory containing the generated `.otio`.
- The original `.mlt` is never modified.

## Step 3 — Verify all properties

Always run the verifier after conversion:

```bash
<venv-python> scripts/verify_conversion.py path/to/project.mlt path/to/export/project.otio
```

Expect `PASS: all MLT properties matched in OTIO`. The verifier checks the
profile/fps, timeline duration, track order/kind/names, blanks and clip
in/out frame ranges, every producer attribute/property, filters (as OTIO
effects), transitions, markers, bin entries, and that every relative media
path resolves to an existing original file. If checks fail, report the
failing lines instead of claiming success.

## Conversion mapping notes

- Shotcut timeline tracks become OTIO `Track`s in tractor order; the
  generated black `background` track is omitted.
- A track with `hide="video"` (audio-only) becomes an OTIO Audio track.
- Gaps represent MLT `blank`s; trailing implicit blanks are padded with a Gap
  so every track matches the tractor duration.
- Filters are preserved as OTIO `Effect`s with full MLT metadata; disabled
  filters keep `enabled=false`.
- Transitions, tractor/producer/filter properties, profile, and markers are
  preserved in `metadata["mlt"]` on the timeline, tracks, clips, and media
  references.
