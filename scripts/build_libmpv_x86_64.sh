#!/bin/bash
# Build an x86_64 (Intel) libmpv on macOS, on an Apple Silicon or Intel Mac, from mpv's
# source against prebuilt osx-64 conda-forge libraries (ffmpeg, libplacebo, libass, ...).
#
# Why not conda-forge's own mpv package: its osx-64 libmpv cannot be loaded. It is built
# without Cocoa, so mpv leaves out osdep/utils-mac.c while its CoreAudio code still calls
# cfstr_from_cstr / cfstr_get_cstr, and it does not link Foundation or libiconv; with
# `-undefined dynamic_lookup` those symbols are left for dyld, which finds them nowhere.
#
# This build has Cocoa + Swift on (mpv's Cocoa sources need the Swift-generated header;
# its Swift sources need Vulkan's MetalLayer), like Homebrew's formula, which also keeps
# VideoToolbox zero-copy decoding through OpenGL (gl-cocoa / videotoolbox-gl). Details:
#   * Two conda environments: TOOLS (Python, meson, ninja, pkg-config) and DEPS (only
#     the libraries). Python pulls in ncurses, whose headers break Swift's Darwin module
#     when they are on the include path, so the libraries' include folder must not have them.
#   * Swift's link flags put -L/usr/lib first, so `-liconv` would bind macOS's iconv
#     (no _libiconv): conda's libiconv is linked by its full path.
#   * libmpv is installed into DEPS/lib next to its libraries, with rpaths @loader_path and
#     DEPS/lib: cueplayback.spec copies libmpv into build/libmpv-stage before PyInstaller
#     follows its @rpath dependencies, so @loader_path alone would not find libraries only
#     libmpv uses (libarchive). PyInstaller replaces every rpath of the binaries it bundles
#     with its own, so neither reaches the app (verify_mac_dmg.sh checks). Xcode's Swift
#     toolchain rpath is removed; Swift's runtime comes from macOS (/usr/lib/swift).
#   * Everything runs as x86_64 (`arch -x86_64`, Rosetta 2 on Apple Silicon).
#
# usage: scripts/build_libmpv_x86_64.sh VERSION SHA256 TOOLS_PREFIX DEPS_PREFIX WORK_DIR
#   VERSION / SHA256: mpv release tag without the "v" and the SHA-256 of
#   https://github.com/mpv-player/mpv/archive/refs/tags/vVERSION.tar.gz
# Result: DEPS_PREFIX/lib/libmpv.dylib (-> libmpv.2.dylib), loadable and x86_64.
set -euo pipefail

VERSION="$1" SHA256="$2" TOOLS="$3" DEPS="$4" WORK="$5"
for d in "$TOOLS/bin" "$DEPS/lib"; do [ -d "$d" ] || { echo "::error::missing $d"; exit 2; }; done
if ls "$DEPS/include" | grep -qiE "curses|unctrl"; then
  echo "::error::$DEPS has ncurses headers: they break the Swift build; keep Python in $TOOLS"; exit 2
fi
mkdir -p "$WORK"

TARBALL="$WORK/mpv-$VERSION.tar.gz"
curl -fsSL --retry 3 "https://github.com/mpv-player/mpv/archive/refs/tags/v$VERSION.tar.gz" -o "$TARBALL"
echo "$SHA256  $TARBALL" | shasum -a 256 -c -
rm -rf "$WORK/mpv-$VERSION" "$WORK/build"
tar -xzf "$TARBALL" -C "$WORK"
SRC="$WORK/mpv-$VERSION"

LINK="-arch x86_64 $DEPS/lib/libiconv.2.dylib -Wl,-rpath,@loader_path -Wl,-rpath,$DEPS/lib"
x86() {
  arch -x86_64 /usr/bin/env PATH="$TOOLS/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
    PKG_CONFIG_PATH="$DEPS/lib/pkgconfig" PKG_CONFIG_LIBDIR="$DEPS/lib/pkgconfig:$DEPS/share/pkgconfig" \
    MACOSX_DEPLOYMENT_TARGET=11.0 CC=/usr/bin/clang OBJC=/usr/bin/clang "$@"
}

echo "::group::meson setup (mpv $VERSION, x86_64)"
(cd "$SRC" && x86 meson setup "$WORK/build" --prefix "$DEPS" --buildtype release -Ddefault_library=shared \
  -Dlibmpv=true -Dcplayer=false \
  -Dcocoa=enabled -Dswift-build=enabled -Dswift-flags="-target x86_64-apple-macosx11.0" \
  -Dgl=enabled -Dgl-cocoa=enabled -Dplain-gl=enabled -Dvideotoolbox-gl=enabled -Dvulkan=enabled \
  -Dcoreaudio=enabled -Davfoundation=enabled -Diconv=enabled -Dlcms2=enabled -Dlibarchive=enabled \
  -Djpeg=enabled -Dzlib=enabled \
  -Dmacos-touchbar=disabled -Dlua=disabled -Djavascript=disabled -Dmanpage-build=disabled \
  -Dc_args="-arch x86_64" -Dobjc_args="-arch x86_64" -Dc_link_args="$LINK" -Dobjc_link_args="$LINK")
echo "::endgroup::"
echo "::group::ninja install"
x86 ninja -C "$WORK/build" install
echo "::endgroup::"

LIB="$DEPS/lib/libmpv.2.dylib"
otool -l "$LIB" | awk '/cmd LC_RPATH/{r=1} r&&/ path /{print $2; r=0}' | while read -r rpath; do
  case "$rpath" in @loader_path|/usr/lib/swift|"$DEPS/lib") ;; *) install_name_tool -delete_rpath "$rpath" "$LIB" ;; esac
done
codesign --force --sign - "$LIB"

rpaths="$(otool -l "$LIB" | awk '/cmd LC_RPATH/{r=1} r&&/ path /{print $2; r=0}' | sort | tr '\n' ' ')"
echo "rpaths: $rpaths"
expected="$(printf '%s\n' "$DEPS/lib" /usr/lib/swift @loader_path | sort | tr '\n' ' ')"
[ "$rpaths" = "$expected" ] || { echo "::error::unexpected rpaths: $rpaths (expected $expected)"; exit 1; }
lookups="$(nm -m "$LIB" | grep "dynamically looked up" || true)"
[ -z "$lookups" ] || { echo "$lookups"; echo "::error::libmpv leaves symbols for dyld to find"; exit 1; }
outside="$(otool -L "$LIB" | awk 'NR>1{print $1}' | grep -vE '^(@rpath/|/System/|/usr/lib/)' || true)"
[ -z "$outside" ] || { echo "$outside"; echo "::error::libmpv links libraries by absolute path"; exit 1; }
test "$(lipo -archs "$LIB")" = x86_64
echo "built $LIB"
