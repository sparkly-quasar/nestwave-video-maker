#!/usr/bin/env bash
# Build libprojectM 4.1.8 (patched for offline rendering) and the pm_render tool.
#   milkdrop/build.sh      -> build/projectm/pm_render and build/projectm/Nestwave Live.app (pm_live)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
WORK="$ROOT/build/projectm"
mkdir -p "$WORK"
cd "$WORK"

if [[ ! -d src ]]; then
  git clone -q --depth 1 --branch v4.1.8 --recurse-submodules --shallow-submodules \
    https://github.com/projectM-visualizer/projectm.git src
fi
if ! grep -q TransitionSeconds src/src/libprojectM/ProjectM.cpp; then
  git -C src checkout -q -- src  # drop an older version of the patch, if any
  git -C src apply "$HERE/projectm-4.1.8-offline-render.patch"
fi

cmake -S src -B out -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DENABLE_SYSTEM_PROJECTM_EVAL=OFF -DENABLE_PLAYLIST=OFF -DBUILD_SHARED_LIBS=OFF \
  -DCMAKE_OSX_DEPLOYMENT_TARGET=11.0 -DCMAKE_INSTALL_PREFIX="$WORK/install" >/dev/null
cmake --build out
cmake --install out >/dev/null

clang -O2 -Wall -mmacosx-version-min=11.0 -o "$WORK/pm_render" "$HERE/pm_render.c" \
  -I"$WORK/install/include" "$WORK/install/lib/libprojectM-4.a" \
  $(find "$WORK/out" -iname 'libprojectM_eval*.a' | head -1) \
  -framework OpenGL -framework CoreFoundation -lc++
# pm_live is a window app, so it goes in a small bundle of its own: macOS then
# shows its name in the menu bar and asks permission to record audio by it.
LIVE="$WORK/Nestwave Live.app"
rm -rf "$LIVE"
mkdir -p "$LIVE/Contents/MacOS" "$LIVE/Contents/Resources"
cp "$HERE/pm_live-Info.plist" "$LIVE/Contents/Info.plist"
[[ -f "$ROOT/build/macos/AppIcon.icns" ]] && cp "$ROOT/build/macos/AppIcon.icns" "$LIVE/Contents/Resources/AppIcon.icns"
clang -O2 -Wall -fobjc-arc -mmacosx-version-min=11.0 -o "$LIVE/Contents/MacOS/pm_live" "$HERE/pm_live.m" \
  -I"$WORK/install/include" "$WORK/install/lib/libprojectM-4.a" \
  $(find "$WORK/out" -iname 'libprojectM_eval*.a' | head -1) \
  -framework Cocoa -framework OpenGL -framework CoreAudio -lc++
codesign --force --sign - "$LIVE" >/dev/null 2>&1 || true
echo "Built $WORK/pm_render and $LIVE"
