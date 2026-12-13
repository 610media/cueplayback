#!/bin/bash
# Check a finished CuePlayback DMG the way a user will get it, independently of the
# checks build_release.py ran on dist/CuePlayback.app before making it:
#
#   1. the DMG matches its SHA256SUMS file;
#   2. every Mach-O file in the app inside the DMG is exactly ARCH (lipo -archs) and has
#      no rpath outside the app or macOS;
#   3. the app, launched from the mounted DMG as ARCH (arch -ARCH, so an x86_64 build
#      runs under Rosetta 2 on Apple Silicon) with an empty environment, loads libmpv
#      from inside the app and no library from Homebrew, MacPorts or LIB_PREFIX (the
#      Homebrew or conda-forge prefix the libraries were built from).
#
# usage: scripts/verify_mac_dmg.sh ARCH DMG SHA256SUMS LIB_PREFIX
set -euo pipefail

ARCH="$1" DMG="$2" SUMS="$3" LIB_PREFIX="${4%/}"
case "$ARCH" in arm64|x86_64) ;; *) echo "::error::unknown architecture $ARCH"; exit 2 ;; esac

fail() { echo "::error::$ARCH: $*"; exit 1; }

echo "== $DMG"
( cd "$(dirname "$SUMS")" && shasum -a 256 -c "$(basename "$SUMS")" ) || fail "checksum mismatch"

WORK="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/verify-$ARCH.XXXXXX")"
MNT="$WORK/mnt"
mkdir "$MNT"
hdiutil attach -nobrowse -readonly -noautoopen -mountpoint "$MNT" "$DMG" >/dev/null
trap 'hdiutil detach -force "$MNT" >/dev/null 2>&1 || true' EXIT
APP="$MNT/CuePlayback.app"
[ -x "$APP/Contents/MacOS/CuePlayback" ] || fail "no CuePlayback.app in the DMG"

# Every Mach-O, by content (dylibs, .so modules, frameworks, executables, ffmpeg...).
count=0
bad=0
rpath_bad=0
while IFS= read -r -d '' f; do
  if file -b "$f" | grep -q "Mach-O"; then
    count=$((count + 1))
    # rpaths may only point inside the app (@loader_path / @executable_path) or at macOS.
    while read -r rp; do
      case "$rp" in @loader_path*|@executable_path*|/usr/lib/*|/System/*) ;;
        *) echo "  rpath outside the app ($rp): ${f#"$MNT"/}"; rpath_bad=$((rpath_bad + 1)) ;;
      esac
    done < <(otool -l "$f" 2>/dev/null | awk '/cmd LC_RPATH/{r=1} r&&/ path /{print $2; r=0}')
    archs="$(lipo -archs "$f" 2>/dev/null || echo "?")"
    if [ "$archs" != "$ARCH" ]; then
      echo "  not $ARCH ($archs): ${f#"$MNT"/}"
      bad=$((bad + 1))
    fi
  fi
done < <(find "$APP" -type f -print0)
[ "$count" -gt 0 ] || fail "no Mach-O files found in the app"
[ "$rpath_bad" -eq 0 ] || fail "$rpath_bad rpaths point outside the app"
[ "$bad" -eq 0 ] || fail "$bad of $count Mach-O files are not exactly $ARCH"
echo "all $count Mach-O files are $ARCH"
file "$APP/Contents/MacOS/CuePlayback"
file "$(find "$APP/Contents/Frameworks/assets/bin" -name 'libmpv*.dylib' -type f | head -1)"

# Launch it from the read-only mount, as that CPU, with nothing on its library path.
REPORT="$WORK/smoke.txt"
DYLD_LOG="$WORK/dyld.txt"
status=0
(cd "$WORK" && env -i HOME="$HOME" PATH=/usr/bin:/bin QT_QPA_PLATFORM=offscreen DYLD_PRINT_LIBRARIES=1 \
  CUEPLAYBACK_SMOKE_REPORT="$REPORT" \
  arch "-$ARCH" "$APP/Contents/MacOS/CuePlayback" --smoke-test 2> "$DYLD_LOG") || status=$?
cat "$REPORT" 2>/dev/null || true
[ "$status" -eq 0 ] || { tail -40 "$DYLD_LOG"; fail "the app exited with $status"; }
grep -q "libmpv available: True (.*CuePlayback.app/Contents/Frameworks/" "$REPORT" \
  || fail "libmpv did not load from inside the app"
if [ -s "$DYLD_LOG" ]; then
  grep -q "CuePlayback.app/Contents/Frameworks/assets/bin/libmpv" "$DYLD_LOG" \
    || fail "dyld did not load the app's own libmpv"
  if grep -E "(/opt/homebrew|/usr/local|/opt/local)/" "$DYLD_LOG" || grep -F "$LIB_PREFIX/" "$DYLD_LOG"; then
    fail "the app loaded libraries from outside the bundle"
  fi
  echo "dyld loaded $(grep -c . "$DYLD_LOG") images; libmpv and every other library from the app or macOS"
else
  echo "::warning::$ARCH: dyld printed no image list; relying on the smoke-test report"
fi
echo "$ARCH DMG verified"
