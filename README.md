# CuePlayback

**cueplayback.net** — cross-platform (Windows & macOS) live-event media and video cue playback.
Phase 1: core cue engine and dual-screen output.

Built with Python 3.11+, PySide6 (Qt 6) and libmpv (via `python-mpv`), with hardware decoding (`hwdec=auto-safe`).

## Features (Phase 1)

- **Operator console**: dark #121212 UI with large elapsed/remaining timecode, a progress bar, and readouts for the cue on air and the next standby cue.
- **Transport**: GO (Space), STOP (Esc; press twice to cut), PAUSE/RESUME (P), PREVIOUS / NEXT CUE (PgUp / PgDn), and the red **PANIC / FADE TO BLACK** (F12 or Shift+Esc; press twice to cut). Transport shortcuts work from either window. A 250 ms guard stops key auto-repeat from firing two GOs.
- **Cue list**: drag media files in from Explorer or Finder (MP4, MOV, ProRes, HAP, MKV, PNG/JPG stills, WAV/MP3/AIFF/FLAC…), drag rows to reorder, and add Blackout and Pause cues. Columns: `# · Name · Type · Duration · In/Out Trim · Transition · Follow Action`. Standby is marked ▶ in yellow, live cues are green, and missing media is shown as ⚠ in red.
- **Cue inspector**: name, trim in/out, still/blackout/pause hold time, transition (Cut / Fade / Crossfade), fade-in and fade-out (0–10 s), volume, opacity, and follow action (Stop / Auto-Continue / Loop).
- **Playback engine**: two libmpv decks (A/B) render into off-screen OpenGL framebuffers and are blended in the output window. This gives real crossfades, fades through black, frame-accurate trims, seamless file loops, and clean black between non-looping cues. Auto-Continue pre-rolls the next cue so a crossfade finishes exactly at the out point.
- **Output routing**: send the borderless fullscreen PGM output to any connected display, or use the windowed test mode. If the output display is unplugged, output falls back to windowed mode.
- **Confidence preview**: the operator window shows a live 10 fps preview of the PGM output.
- **Show files**: File → New / Open / Save / Save As. Shows are `.cueplay` files (JSON). Media paths are stored both absolute and relative, so a show folder can be moved.
- **Single instance**: launching CuePlayback a second time forwards its files to the running copy.
- **Missing libmpv**: if libmpv isn't installed, a banner explains where to put it. The app never crashes for this reason.

## Setup

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

(macOS: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`)

### Native libmpv (required for playback)

`python-mpv` is only a binding. You also need the native library in `assets/bin/`. That folder is git-ignored.

| OS | File | Where to get it |
|---|---|---|
| Windows | `assets/bin/libmpv-2.dll` | 64-bit "mpv-dev-x86_64-*.7z" from the shinchiro **mpv-winbuild-cmake** GitHub releases |
| macOS | `assets/bin/libmpv.dylib` (+ deps) | `brew install mpv`. It is then found automatically in `/opt/homebrew/lib` or `/usr/local/lib` |

CuePlayback looks for libmpv in this order:

1. `assets/bin/`
2. The PyInstaller bundle (`_MEIPASS`, `_MEIPASS/assets/bin`, the executable's folder, or `Contents/Frameworks`)
3. Homebrew (macOS)
4. `PATH`

### ffprobe (recommended)

ffprobe reads duration, resolution and codecs when you add media. Install FFmpeg so `ffprobe` is on `PATH`, or copy `ffprobe(.exe)` into `assets/bin/`. Without it, CuePlayback learns a cue's duration the first time the cue plays.

## Run

```powershell
.\.venv\Scripts\python.exe src\cueplayback\main.py            # optionally: path\to\show.cueplay
.\.venv\Scripts\python.exe src\cueplayback\main.py --smoke-test
```

Or install it in editable mode (`pip install -e .[dev]`) and run `cueplayback` or `python -m cueplayback`.

Flags:
- `--smoke-test` builds the UI, prints engine status and quits.
- `--no-single-instance` allows a second copy to run.
- Set `CUEPLAYBACK_DEBUG=1` for verbose logs.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest
```

## Cue behaviour

| Type | GO does | Hold / duration | Follow action at end |
|---|---|---|---|
| Video / Audio | Loads the file at Trim In, then transitions in | Trim In → Trim Out (or the end of the file) | Stop: fades out with fade-out, then goes black · Auto-Continue: fires the next cue · Loop: loops the trimmed range |
| Still | Transitions the image in | `Hold` seconds (0 = until the next GO) | Same as above |
| Blackout | Fades everything on air to black over its fade-in | `Hold` | Auto-Continue after the hold |
| Pause | Freezes the frame on air (PAUSE/RESUME continues it) | `Hold` | Auto-Continue after the hold |

## Project layout

```
src/cueplayback/
  main.py                 entry point, single-instance guard, GL format
  core/cue_model.py       Cue, Trim, Transition, FollowAction, CueState machine, CueList playhead, Show
  core/playback_engine.py A/B libmpv decks, fades, follow actions, PANIC (no GL code)
  core/show_serializer.py .cueplay JSON save/load (atomic writes, relative paths)
  ui/main_window.py       operator console, inspector, transport, preview, output routing
  ui/output_window.py     PGM window + QOpenGLWidget compositor (mpv render API)
  ui/cue_table.py         cue list model/view with drag & drop
  ui/styles.py            dark AV stylesheet
  utils/paths.py          PyInstaller-safe resources, libmpv/ffprobe discovery
  utils/media_probe.py    ffprobe metadata extraction
```

## Known notes

- Running under `python -X dev` on Python 3.14 crashes at interpreter exit. This comes from PySide6 + 3.14's debug allocator: an empty PySide6 app does the same. Normal runs exit cleanly.
- The windowed PGM test window can't be closed, only minimised, because the output must keep rendering. Use Output → Bring Output Window to Front to get it back.
