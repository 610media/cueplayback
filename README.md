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
- **Instance name**: shown in every window title and saved in the show, with a stable id (e.g. `foh-rig`) that the Phase 4 REST API uses.
- **Group strip** above the cue list (when a show has 2+ groups): one tile per group with the cue on air, its remaining time and a **■** stop button (Out transition; press again to cut), plus a filter to show one group's cues. PLAY/PAUSE, STOP and PANIC still act on every group.
- **Linked GO**: tick *Fire with next cue* (shown as ⛓ in Follow) and GO fires the chain together. Every linked file is loaded paused and all of them start in the same engine tick once each has decoded its first frame (up to 2 s wait).
- **Multi-track audio**: ffprobe lists every embedded audio stream (e.g. *1. Stereo Mix · stereo · eng*, *2. Click · mono*). The inspector's *Audio Tracks* table enables tracks per cue and sets per-track gain (0–200 %) and mute. One audible track uses libmpv's `aid`; several are mixed by an audio-only `lavfi-complex` graph (video is untouched). Changes apply live. *Audio Device* sends a cue (or, in the group settings, a whole group) to a specific system audio output.
- **Laptop efficiency (lazy allocation)**: CuePlayback still starts with the same 2 libmpv players as Phase 2. Players are created only when another group goes on air, with one warm spare for an instant next GO. A group hands its players back the moment it stops, and spare players are released 3 s later. A 1-layer show never uses more than Phase 2 did. Each deck is rendered once per new frame into a shared GPU texture, and every output just samples it.
- `.cueplay` files stay **format v2**. The Phase 3 data (groups, modes, outputs, canvas, overrides, audio tracks) is additive (`"format_revision": 3`), so Phase 2 files open as a 1-group show and Phase 2 builds can still open Phase 3 files.

## Features (Phase 4)

Everything in this phase is **off until you turn it on**. While off it creates no socket, timer, thread or audio player.

- **Web confidence views** (Show Control → *Web Server*, Ctrl+Shift+W, or the **🌐 Web** button). A small HTTP + WebSocket server runs inside the app on the Qt event loop (no extra threads). Phones, tablets and stage monitors on the network open:
  - `http://<this-laptop>:8770/countdown`: a large stage timer showing the cue on air, remaining time (amber under 30 s, red under 10 s), elapsed / total, a progress bar and the next cue.
  - `http://<this-laptop>:8770/playlist`: the live, read-only cue sheet, with the live cue highlighted and standby outlined.
  - Both pages are dark, responsive and self-contained (no internet needed), and they reconnect on their own. State is pushed at most 10 times a second and only while a browser is connected; the countdown ticks smoothly in between. The status bar shows the port and how many viewers are connected.
- **REST API** for Companion / Stream Deck and show controllers. Read: `GET /api/status`, `GET /api/cues`. Commands (POST only): `/api/go`, `/api/stop`, `/api/pause` (toggles), `/api/panic`, `/api/cue/{number}/go`, `/api/group/{id}/stop`. Every path also works scoped to the instance id, e.g. `POST /api/foh-rig/go`, so several rigs can share one controller. Example: `curl -X POST http://192.168.1.20:8770/api/foh-rig/go`.
  - Safety: commands need POST; a browser page from another site can't trigger them (Origin / Host checks, which also block DNS rebinding); remote control can be switched off (views stay up); an optional API key (`X-API-Key` header or `?key=`); and the server can listen on this computer only.
- **Spoken / tone audio countdown** (Show Control → *Audio Countdown*). Announces "one minute, thirty seconds, ten, five, four, three, two, one" for the cue on air, or plays pips, on a **separate cue / comms audio device** through its own small libmpv player, never through the PGM decks. Voice clips are rendered once with the Windows speech engine (tones elsewhere). Seeks never trigger a burst of announcements, paused cues stay silent, and infinite loops are skipped. The announce points are editable.
- **Portable bundles** (File → *Export Portable Bundle…*). Copies the show plus every media file, thumbnail and subtitle file into one folder (`<Name>/<Name>.cueplay` + `Media/`). A file used by several cues is copied once, and clashing names get ` (2)`. Bundle shows store `Media/...` relative paths only, so a copied bundle never reaches back to the original media. Copying runs in the background with progress and Cancel (partial files are removed); missing files are listed before you start.
- **Keyboard shortcut profiles** (Show Control → *Keyboard Shortcuts…*): *Default CuePlayback* (the Phase 2 keys), *Spacebar GO (Broadcast)* (a common broadcast layout: Space = GO, ↑/↓ = previous / next, P = play/pause; a profile saved under its earlier name is switched to this one automatically), plus your own profiles (Duplicate, then edit: two keys per command, with conflict warnings). The active profile is remembered. Menu hints and the transport hint line follow it.
- **Subtitles per cue** (inspector → *Subtitles*): show embedded subtitle tracks (listed by ffprobe with language / title) or load an external `.srt` / `.ass` / `.ssa` / `.vtt` file. Rendered by libmpv (`sub-files` / `sid`) into the output, and toggling applies live. Subtitle files are stored with relative paths and included in bundles.
- **Blackmagic DeckLink playout hook** (Show Control → *DeckLink Playout*): set per output (device, video mode from 720p to 2160p, 10-bit v210 / 8-bit YUV / BGRA, genlock to reference, synchronous start). When enabled, the output's composited frame is scaled to the mode's raster on the GPU and handed to a DeckLink sink. The card is driven by an optional bridge module, `cueplayback_decklink`, built against Blackmagic's Desktop Video SDK (the SDK's licence keeps it out of this repo; the interface is documented in `core/decklink.py`). Without the bridge or a card, the panel says so and outputs simply stay on screen. 10-bit falls back to 8-bit on cards without it, and genlock is ignored without a reference input.
- **Show file**: still format v2 / revision 3. The new fields (subtitles, per-output DeckLink settings, `portable`) are optional, so Phase 3 builds still open these files.

## Features (Phase 5: console redesign)

A dark, three-column live console (base `#14161A`, panels `#1C1F24`, cards `#252930`, 1px `#2F353F` borders). The columns split about 28 / 48 / 24 and keep that split as the window resizes until you drag a divider.

- **Left: transport and cue cards.** A compact transport strip with a big **GO**, Play/Pause, Stop, Prev / Next, **⟲ LOOP** and **→ AUTO** toggles (for the selected cue, or the standby cue), a quick **Jump #** box (type a cue number, press Enter, and it goes on standby), the standby line, an amber-red **PANIC**, and ＋Media / ＋Separator / ＋Black / ＋Pause / Remove / 🌐 Web. Below it are the group strip and the cue list. Each cue is now a dense two-row **cue card**:
  - Row 1: a status bar on the left edge (green live, amber paused, blue loading, yellow standby, otherwise the cue's colour tag), the number badge, the group pill (`→` means an output override) and the bold name, with the type on the right.
  - Row 2: the thumbnail, then `IN` (trim in) and `TRT` (running time after trim and speed), then badges: LOOP, AUTO → / GOTO n / LINK, the transition (e.g. `XF|FTB`), ♪ / ♪2 / MUTE and CC.
  - Clicking LOOP, the audio badge or CC toggles it on the spot (live cues follow on the next engine tick). Drag-and-drop import, reordering, the right-click menu and separator banners work as before.
- **Centre: readouts, hero preview and waveform timeline.**
  - Large **ELAPSED** / **REMAINING** readouts in broadcast `HH:MM:SS:FF` at the media's frame rate (25 when unknown). They scale to the column width, and REMAINING turns amber under 30 s and red under 10 s. Between them sit the preview-output and display selectors, Test Card, Show and Outputs….
  - A cue name and state chip, then the **hero program monitor** on a dark checkerboard matte, with a `resolution · fps · HW/SW decode · dropped` badge while a cue is on air. The preview is still read back only while something is on air or changing; the readback is capped at 1280×720 pixels, so high-DPI laptops don't pay for native-resolution grabs.
  - The **timeline scrubber**: a time ruler, the cue's audio waveform (played part tinted), shaded trim regions with In / Out brackets, and a playhead that follows the mouse. The 50 ms seek coalescing and the frame-accurate release seek are unchanged. Stills, silent clips and files without audio show a plain level bar.
- **Waveforms** are about 400 peak buckets per file. ffmpeg decodes them on one lowest-priority background thread (single-threaded, below-normal process priority, no window), and they are cached in `%APPDATA%/CuePlayback/waveforms` (one 400-byte file per media file, keyed by path, size and modification time). They are only computed for the cue shown in the scrubber, never in bulk, so loading a 50-cue folder decodes nothing. A cue that is still loading never starts a decode.
- **Right: inspector in collapsible sections**: Media Info (collapsed by default, and only polled while open), General & Color Tag (new per-cue **colour tag**, saved in the show), Timing / Speed / Loop & Goto, Transitions, Audio & Multi-Track Routing, Subtitles / Closed Captions, and Geometry / Output Routing. The thumbnail box is gone; the card shows it. Sections with nothing to edit for the selected cue hide, and the open / closed state is remembered.
- Live decoder polling (Media Info, the fps badge) pauses while a deck is loading or the operator is scrubbing. Those reads are synchronous mpv calls, and skipping them keeps GO-to-first-frame time and scrubbing as fast as before.
- **Transport Play/Pause** is a drawn vector symbol whose colours show the state: playing lights the triangle green (bars grey), paused lights the bars amber (triangle grey), and stopped shows both in white. The standby line reads `NEXT: 4. Name` (cut off with … and shown in full in the tooltip), `NEXT: End of List` or `STANDBY: Ready`.
- **App icon**: the `qpb` artwork, kept in `cueplayback-icon.ai` in the project root (the single source; save it with *Create PDF Compatible File* on). It's used for the app, main and output windows and the taskbar, and as an inline favicon on the web pages. `python tools/make_icons.py` renders the artwork through QtPdf (no extra tools needed) at 4096 px, trims and centres it on a transparent square, and writes `assets/icons/`: PNGs from 16 to 1024, a 7-size `.ico` for Windows, an 11-entry `.icns` with @2x sizes for macOS, and `cueplayback.svg`. `--check` reports any file that is out of date with the artwork. The SVG and the favicon embed the rendered PNG rather than vector paths; to get true vectors, export an SVG from Illustrator.
- **Show file**: still format v2 / revision 3. `color_tag` is optional, so older builds open these files.

## Packaging & releases (Phase 6)

CuePlayback ships as standalone apps: users need no Python, mpv or FFmpeg.

| Platform | Download | Contents |
|---|---|---|
| Windows x64 | `CuePlayback-Windows-x64.zip` | `CuePlayback\CuePlayback.exe` plus its `_internal` folder (fast start; recommended) |
| Windows x64 | `CuePlayback.exe` | the same app as one self-extracting file (slower start: it unpacks to `%TEMP%` on every launch) |
| macOS, Apple Silicon (M1, M2, M3, M4 and later) | `CuePlayback-macOS-arm64.dmg` | native arm64 `CuePlayback.app`; drag it to Applications |
| macOS, Intel (x86_64) | `CuePlayback-macOS-x86_64.dmg` | native x86_64 `CuePlayback.app`; drag it to Applications |

Each DMG has a `SHA256SUMS-macOS-<arch>.txt` next to it. The two apps are not interchangeable: an Intel Mac reports "not supported on this Mac" for the arm64 DMG. On an Apple Silicon Mac the x86_64 app would run under Rosetta 2, but the arm64 one is the one to use.

Both bundle libmpv, ffmpeg and ffprobe in `assets/bin` inside the app, the `qpb` icons, and every Qt plugin they use. The macOS app registers `.cueplay` files (bundle id `net.cueplayback.app`), so double-clicking a show opens it. User caches (`thumbnails/`, `waveforms/`, `countdown/`) and the log file (`logs/cueplayback.log`; packaged builds have no console) live in `%APPDATA%\CuePlayback` on Windows and `~/Library/Application Support/CuePlayback` on macOS.

**Build locally** (`pip install -r requirements.txt` adds PyInstaller):

```powershell
.\.venv\Scripts\python.exe scripts\build_release.py --ffmpeg-dir C:\path\to\ffmpeg\bin
```

This writes `dist\CuePlayback\`, `dist\CuePlayback-Windows-x64.zip` and `dist\CuePlayback.exe` (`--no-onefile` skips the single file). Use `--no-ffmpeg` to leave out thumbnails, waveforms and media info. On macOS, run `brew install mpv` and then `python3 scripts/build_release.py` to get `dist/CuePlayback.app`, `dist/CuePlayback-macOS-<arch>.dmg` and `dist/SHA256SUMS-macOS-<arch>.txt`, where `<arch>` is this Mac's CPU (`arm64` or `x86_64`; `--arch` states it explicitly). The build uses the Homebrew that matches the target (`/opt/homebrew` for arm64, `/usr/local` for x86_64) and must run on a Python of that architecture, so build the Intel app on an Intel Mac, or under Rosetta with an x86_64 Python and Intel Homebrew. It fails if any library in the app isn't exactly the target architecture (`lipo -archs`). Every build is launched once with `--smoke-test`, from an empty folder with a bare `PATH`, and fails unless libmpv loads from inside the bundle. On macOS the build also fails if any library in the app still points at Homebrew.

**Release from GitHub**: `.github/workflows/build-release.yml` runs on `v*` tags and on demand (*Run workflow*):
- `build-windows` downloads the newest shinchiro libmpv and BtbN's LGPL *shared* FFmpeg (`scripts/fetch_windows_deps.py`), runs the tests, then builds and smoke-tests both Windows downloads.
- `build-macos` runs twice, natively: `arm64` on `macos-latest` and `x86_64` on `macos-15-intel`. Each leg checks that the runner, its Python and Homebrew's libmpv are that architecture, installs mpv, runs the tests, builds, checks and smoke-tests the app and DMG, then launches the app again with `DYLD_PRINT_LIBRARIES` and fails if anything loads from `/opt/homebrew` or `/usr/local`.
- On a tag, `release` publishes the GitHub Release as soon as `build-windows` passes: the zip, the exe, `SHA256SUMS-Windows.txt` and `CuePlayback-Windows-x64-deps.txt` (the exact libmpv / FFmpeg builds bundled). It doesn't wait for macOS.
- `release-macos` then adds `CuePlayback-macOS-<arch>.dmg`, `SHA256SUMS-macOS-<arch>.txt` and `CuePlayback-macOS-<arch>-deps.txt` to the same release, once for each architecture whose build passed. One architecture failing doesn't hold back the other, or Windows. Use *Re-run failed jobs* later to rebuild the missing one and attach its DMG.

The tag must match `__version__` (`src/cueplayback/__init__.py` and `pyproject.toml`), or the build stops. Pin the native builds for a reproducible release with `MPV_WINBUILD_TAG` / `FFMPEG_BRANCH` in the workflow.

Not done yet: code signing. The Windows exe is unsigned (SmartScreen warns on first launch). The macOS app is ad-hoc signed and not notarized, so first launch needs right-click → *Open*, or *System Settings → Privacy & Security → Open Anyway*. Signing and notarization need a code-signing certificate and an Apple Developer ID. Windows `.cueplay` file association needs an installer (the zip registers nothing).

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
- `--smoke-test` builds the UI, prints engine, ffmpeg and icon status, and quits; it exits 1 if libmpv didn't load. `CUEPLAYBACK_SMOKE_REPORT=<file>` also writes the report to a file (a packaged exe has no console).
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
  core/show_serializer.py .cueplay JSON save/load (atomic writes, relative paths), portable bundles
  core/web_server.py      HTTP + WebSocket server and REST API (Qt event loop, off by default)
  core/web_assets.py      self-contained /countdown and /playlist pages
  core/show_state.py      JSON state / cue-sheet snapshots for the web views and API
  core/audio_countdown.py spoken / tone countdown on a separate audio device
  core/shortcut_profiles.py keyboard shortcut profiles (QSettings)
  core/decklink.py        DeckLink backend hook, video modes, pixel formats, graceful fallback
  ui/main_window.py       three-column operator console, inspector sections, transport, preview stage
  ui/render_hub.py        shared GL context: renders each libmpv deck once into a texture
  ui/output_window.py     output windows + compositor (opacity / blend / canvas slicing shader)
  ui/output_manager.py    Configure Outputs dialog (instance, mode, outputs, groups, canvas)
  ui/show_control.py      Show Control settings, Keyboard Shortcuts dialog, bundle export worker
  ui/group_strip.py       per-group status / stop tiles and cue filter
  ui/cue_table.py         cue list model/view drawn as cue cards (card_data bindings), drag & drop, separators
  ui/scrub_bar.py         timeline ruler + audio waveform scrubber (coalesced seeks)
  ui/waveforms.py         background waveform peaks manager (one low-priority worker)
  ui/collapsible.py       collapsible inspector sections
  ui/thumbnails.py        background thumbnail generation + cache
  ui/media_info_panel.py  live codec / decoder / CPU info
  ui/test_card.py         broadcast test card renderer + settings dialog
  ui/styles.py            dark AV stylesheet
  utils/paths.py          PyInstaller-safe resources, libmpv/ffprobe discovery
  utils/media_probe.py    ffprobe metadata extraction
  utils/app_icon.py       app icon: renders cueplayback-icon.ai (QtPdf), favicon, ICO / ICNS writers
  utils/waveform.py       ffmpeg waveform peaks: streaming envelope, 400 buckets, disk cache
```

```
cueplayback.spec                    PyInstaller spec (Windows exe / macOS app, Info.plist, icons)
cueplayback-icon.ai                 app icon artwork (source of assets/icons/)
scripts/build_release.py            release build: bundle, smoke test, zip / DMG
scripts/fetch_windows_deps.py       CI: download libmpv + LGPL FFmpeg for Windows
tools/make_icons.py                 regenerate assets/icons/ from the artwork
.github/workflows/build-release.yml tag-triggered Windows + macOS builds and GitHub Release
```

## Known notes

- Running under `python -X dev` on Python 3.14 crashes at interpreter exit. This comes from PySide6 + 3.14's debug allocator: an empty PySide6 app does the same. Normal runs exit cleanly.
- Windowed output windows can't be closed, only minimised, because outputs must keep rendering. Use Outputs → Bring Output Windows to Front to get them back.
- Waveforms need ffmpeg on PATH (like video thumbnails); without it the scrubber shows a level bar. Trim In / Out are shown on the timeline; edit them in the inspector (the brackets aren't draggable).
- The scrub bar and the ELAPSED / REMAINING readouts follow the most recently fired group that is still on air.
- A saved display assignment is applied only if that display is connected and more than one display is present; otherwise the output opens windowed.
- DeckLink output needs the `cueplayback_decklink` bridge and a card. Neither is in this repository, so SDI playout itself has not been tested on hardware; the hook, settings and fallback are covered by tests. While DeckLink is enabled on an output, that output reads one frame back from the GPU per rendered frame (only then).
- The web server speaks plain HTTP on the local network. Use the API key, or "This computer only", on networks you don't control.
- Spoken announcements need the Windows speech engine; elsewhere the countdown uses tones.
