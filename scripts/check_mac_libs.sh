#!/bin/bash
# The libraries (and, for x86_64, the Python) a macOS build will bundle must be real
# files of exactly ARCH before PyInstaller runs.
# usage: scripts/check_mac_libs.sh ARCH LIBMPV FFMPEG_BIN_DIR [PYTHON]
set -euo pipefail
ARCH="$1" MPV_LIB="$2" FFMPEG_BIN="$3" PYTHON="${4:-}"
test -f "$MPV_LIB" || { echo "::error::$ARCH: no libmpv at $MPV_LIB"; exit 1; }
test -x "$FFMPEG_BIN/ffmpeg" && test -x "$FFMPEG_BIN/ffprobe" \
  || { echo "::error::$ARCH: no ffmpeg / ffprobe in $FFMPEG_BIN"; exit 1; }
for f in "$MPV_LIB" "$FFMPEG_BIN/ffmpeg" "$FFMPEG_BIN/ffprobe" ${PYTHON:+"$PYTHON"}; do
  real="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$f")"
  file "$real"
  archs="$(lipo -archs "$real")"
  [ "$archs" = "$ARCH" ] || { echo "::error::$f is $archs, not $ARCH"; exit 1; }
done
echo "libraries are $ARCH"

# Load libmpv for real, as ARCH (an x86_64 Python runs under Rosetta 2): a library that
# links but cannot load (e.g. symbols left for dyld to find that nothing provides, as in
# conda-forge's osx-64 mpv builds) must fail here, not in the app's smoke test.
LOADER="${PYTHON:-python3}"
arch "-$ARCH" "$LOADER" -I - "$MPV_LIB" <<'PY' || { echo "::error::$ARCH: $MPV_LIB cannot be loaded"; exit 1; }
import ctypes, sys
lib = ctypes.CDLL(sys.argv[1])
lib.mpv_client_api_version.restype = ctypes.c_ulong
lib.mpv_create.restype = ctypes.c_void_p
lib.mpv_initialize.argtypes = lib.mpv_terminate_destroy.argtypes = [ctypes.c_void_p]
handle = lib.mpv_create()
assert handle, "mpv_create failed"
status = lib.mpv_initialize(handle)
lib.mpv_terminate_destroy(handle)
assert status == 0, f"mpv_initialize returned {status}"
api = lib.mpv_client_api_version()
print(f"libmpv loads and initialises (client API {api >> 16}.{api & 0xffff})")
PY
