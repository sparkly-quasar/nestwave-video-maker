#!/usr/bin/env bash
# Build libprojectM 4.1.8 (patched for offline rendering) and the pm_render tool.
#   milkdrop/build.sh      -> build/projectm/pm_render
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
if ! grep -q projectm_set_frame_time src/src/api/include/projectM-4/render_opengl.h; then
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
echo "Built $WORK/pm_render"
