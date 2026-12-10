# CuePlayback

**cueplayback.net** — cross-platform (Windows & macOS) live-event media and video cue playback.
Phase 1: core cue engine and dual-screen output.

Built with Python 3.11+, PySide6 (Qt 6) and libmpv (via `python-mpv`), with hardware decoding (`hwdec=auto-safe`).

## Features (Phase 1)

- **Operator console**: dark #121212 UI with large elapsed/remaining timecode, a progress bar, and readouts for the cue on air and the next standby cue.
- **Transport**: GO (Enter since Phase 2; it was Space), STOP (Esc; press twice to cut), PAUSE/RESUME (P), PREVIOUS / NEXT CUE (PgUp / PgDn), and the red **PANIC / FADE TO BLACK** (F12 or Shift+Esc; press twice to cut). Transport shortcuts work from either window. A 250 ms guard stops key auto-repeat from firing two GOs.
- **Cue list**: drag media files in from Explorer or Finder (MP4, MOV, ProRes, HAP, MKV, PNG/JPG stills, WAV/MP3/AIFF/FLAC…), drag rows to reorder, and add Blackout and Pause cues. Columns: `# · Name · Type · Duration · In/Out Trim · Transition · Follow Action`. Standby is marked ▶ in yellow, live cues are green, and missing media is shown as ⚠ in red.
- **Cue inspector**: name, trim in/out, still/blackout/pause hold time, transition (Cut / Fade / Crossfade), fade-in and fade-out (0–10 s), volume, opacity, and follow action (Stop / Auto-Continue / Loop).
- **Playback engine**: two libmpv decks (A/B) render into off-screen OpenGL framebuffers and are blended in the output window. This gives real crossfades, fades through black, frame-accurate trims, seamless file loops, and clean black between non-looping cues. Auto-Continue pre-rolls the next cue so a crossfade finishes exactly at the out point.
- **Output routing**: send the borderless fullscreen PGM output to any connected display, or use the windowed test mode. If the output display is unplugged, output falls back to windowed mode.
- **Confidence preview**: the operator window shows a live 10 fps preview of the PGM output.
- **Show files**: File → New / Open / Save / Save As. Shows are `.cueplay` files (JSON). Media paths are stored both absolute and relative, so a show folder can be moved.
- **Single instance**: launching CuePlayback a second time forwards its files to the running copy.
- **Missing libmpv**: if libmpv isn't installed, a banner explains where to put it. The app never crashes for this reason.

## Features (Phase 2)

- **Keyboard transport** (replaces the Phase 1 keys): **Space** = play/pause the cue on air, or play the selected cue when nothing is on air · **Enter** = GO standby · **Esc** = STOP · **PgUp/PgDn** = prev/next · **F12 / Shift+Esc** = PANIC. One app-wide key filter handles these keys, so Space never "clicks" a focused button. Keys are ignored while typing in a text or number field, except PANIC, which always works.
- **Scrub bar**: click or drag the progress bar to seek. Dragging uses fast keyframe seeks (20 per second at most), and releasing does a frame-accurate seek. ELAPSED and REMAINING follow your drag. When nothing is on air, scrubbing the selected cue sets where it will start, and Space plays it from there.
- **Speed**: 10–400 % per cue (libmpv `speed`), with pitch correction on by default. Durations and timecodes are shown at the playback speed.
- **Loop play count**: plays ∞ times or exactly N times, then Stop, Auto-Continue or Goto.
- **Goto cue**: jump to any playable cue when this cue ends.
- **In/Out transitions** set independently, each with its own duration: Cut, Crossfade / Dissolve, Fade Through Black, Wipe ← / →, Dip to White.
- **Separators**: section-header rows such as `——— ACT 1 ———` that playback skips. Cue numbers count playable cues only.
- **Thumbnails**: 160×90 images, generated in the background by FFmpeg (1 thread, low priority) and cached in the user data folder. They load only for rows on screen. Right-click a cue → *Set Custom Thumbnail…* to use your own image.
- **Media Info tab**: codec, resolution and fps, pixel format, colour space and transfer, audio layout and sample rate, and bitrate. While a cue is on air it also shows live decode status (GPU hwdec or CPU), output fps, dropped frames and CuePlayback's CPU %. It refreshes twice a second, and only while the tab is visible.
- **Test card** (Output menu, *Test Card* button, or Ctrl+T): SMPTE bars with PLUGE, an alignment grid, centre circle and crosshair, edge markers, a moving sync bar, and a custom label with the output resolution.
- **Laptop efficiency**: the engine timer runs at 60 Hz only while something plays or animates, 5 Hz when paused, and stops when idle. The status readouts update at 30 Hz. The confidence preview stops reading back from the GPU when nothing is on air.
- **Drag & drop from Explorer/Finder**: drop files on a row to insert them there, or on empty space to append. Dropping anywhere else on the console (toolbar, preview, inspector) also appends. CuePlayback always reports a *copy*, never a *move*, so Shift-dragging can't make Explorer delete your media. Note: Windows blocks drag & drop into apps running **as Administrator**. CuePlayback shows a warning in that case; restart it normally or use ＋ Media.
- `.cueplay` **format v2** saves all of the above. Phase 1 (v1) files still open.

## Features (Phase 3)

- **Up to 8 playback groups (layers).** Each group has its own A/B transitions, so a cue only replaces what is on air *in its own group*: a PIP, a lower third or an audio bed keeps running while the background changes. Groups have custom names and colours. Pick a cue's group in the inspector; the cue list shows it as a coloured **Grp** pill.
- **Three group modes** (Outputs → *Configure Outputs…*, Ctrl+Shift+O):
  - **Composite**: every group is layered on one output, with Z-order, per-group opacity, blend mode (Normal, Additive, Multiply), position/scale (fractions of the output) and source crop.
  - **Canvas / Mosaic**: groups sit at X/Y/W/H pixels on one large canvas (e.g. 3840×1080), which is sliced across outputs. *Auto-split* divides it evenly; slices can also be set by hand for LED pixel maps. A group that straddles a seam is split exactly across both outputs. Video keeps its aspect ratio inside its area.
  - **Multi-Out**: each group plays full-frame on its own output (e.g. G1 → Main LED Wall, G2 → Stage Confidence, G3 → Side IMAG).
- **Per-cue output override**: a cue either inherits its group's output or targets a specific output directly.
- **Multiple outputs** (up to 8), each with a friendly name (e.g. *Center LED*, *DSM Left*), its own display or a floating windowed preview, and its own test card. The confidence monitor can preview any output; its display selector assigns the previewed output.
- **Instance name**: shown in every window title and saved in the show, with a stable id (e.g. `foh-rig`) reserved for remote control. There is no network API yet; the id is only stored for now.
- **Group strip** above the cue list (when a show has 2+ groups): one tile per group with the cue on air, its remaining time and a **■** stop button (Out transition; press again to cut), plus a filter to show one group's cues. PLAY/PAUSE, STOP and PANIC still act on every group.
- **Linked GO**: tick *Fire with next cue* (shown as ⛓ in Follow) and GO fires the chain together. Every linked file is loaded paused and all of them start in the same engine tick once each has decoded its first frame (up to 2 s wait).
- **Multi-track audio**: ffprobe lists every embedded audio stream (e.g. *1. Stereo Mix · stereo · eng*, *2. Click · mono*). The inspector's *Audio Tracks* table enables tracks per cue and sets per-track gain (0–200 %) and mute. One audible track uses libmpv's `aid`; several are mixed by an audio-only `lavfi-complex` graph (video is untouched). Changes apply live. *Audio Device* sends a cue (or, in the group settings, a whole group) to a specific system audio output.
- **Laptop efficiency (lazy allocation)**: CuePlayback still starts with the same 2 libmpv players as Phase 2. Players are created only when another group goes on air, with one warm spare for an instant next GO. A group hands its players back the moment it stops, and spare players are released 3 s later. A 1-layer show never uses more than Phase 2 did. Each deck is rendered once per new frame into a shared GPU texture, and every output just samples it.
- `.cueplay` files stay **format v2**. The Phase 3 data (groups, modes, outputs, canvas, overrides, audio tracks) is additive (`"format_revision": 3`), so Phase 2 files open as a 1-group show and Phase 2 builds can still open Phase 3 files.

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
  core/playback_engine.py per-group A/B decks, lazy player pool, linked GO, audio routing (no GL code)
  core/routing.py         Composite / Canvas / Multi-Out placement and draw lists (pure Python)
  core/show_serializer.py .cueplay JSON save/load (atomic writes, relative paths)
  ui/main_window.py       operator console, inspector, transport, preview, output routing
  ui/render_hub.py        shared GL context: renders each libmpv deck once into a texture
  ui/output_window.py     output windows + compositor (opacity / blend / canvas slicing shader)
  ui/output_manager.py    Configure Outputs dialog (instance, mode, outputs, groups, canvas)
  ui/group_strip.py       per-group status / stop tiles and cue filter
  ui/cue_table.py         cue list model/view with drag & drop, separators, thumbnails
  ui/scrub_bar.py         interactive progress / scrub bar
  ui/thumbnails.py        background thumbnail generation + cache
  ui/media_info_panel.py  live codec / decoder / CPU info
  ui/test_card.py         broadcast test card renderer + settings dialog
  ui/styles.py            dark AV stylesheet
  utils/paths.py          PyInstaller-safe resources, libmpv/ffprobe discovery
  utils/media_probe.py    ffprobe metadata extraction
```

## Known notes

- Running under `python -X dev` on Python 3.14 crashes at interpreter exit. This comes from PySide6 + 3.14's debug allocator: an empty PySide6 app does the same. Normal runs exit cleanly.
- Windowed output windows can't be closed, only minimised, because outputs must keep rendering. Use Outputs → Bring Output Windows to Front to get them back.
- The scrub bar and the ELAPSED / REMAINING readouts follow the most recently fired group that is still on air.
- A saved display assignment is applied only if that display is connected and more than one display is present; otherwise the output opens windowed.
