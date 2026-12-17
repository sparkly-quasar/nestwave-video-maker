#!/usr/bin/env bash
# Build "Nestwave Video Maker.app" with PyInstaller.
#
#   scripts/build_macos_app.sh            # -> dist/Nestwave Video Maker.app
#   PYTHON=/path/to/python3 scripts/build_macos_app.sh
#
# PyInstaller is only needed to build. The app bundles its own Python and Tk,
# the pm_render helper (libprojectM, for the Milkdrop visualizer) with the
# built-in presets, and Nestwave Live.app (pm_live, for live mode) in
# Contents/Helpers. ffmpeg is NOT bundled: the app finds it on PATH or in
# Homebrew/MacPorts.
#
# Building pm_render needs cmake and ninja (brew install cmake ninja). To build
# without Milkdrop: NESTWAVE_SKIP_MILKDROP=1 scripts/build_macos_app.sh
set -euo pipefail

if [[ "$(uname)" != "Darwin" ]]; then
  echo "This script builds a macOS .app; run it on a Mac." >&2
  exit 1
fi

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
APP_NAME="Nestwave Video Maker"
BUILD="$ROOT/build/macos"
VENV="$BUILD/venv"

# Pick a Python whose tkinter has Tk 8.6 or newer (the system Python's Tk 8.5
# freezes on current macOS).
tk_ok() { "$1" -c 'import sys, tkinter; sys.exit(0 if tkinter.TkVersion >= 8.6 else 1)' >/dev/null 2>&1; }
PY="${PYTHON:-}"
if [[ -z "$PY" ]]; then
  for cand in python3 python3.14 python3.13 python3.12 python3.11 python3.10 \
              /opt/homebrew/bin/python3.1{4,3,2,1,0} /usr/local/bin/python3 \
              /Library/Frameworks/Python.framework/Versions/Current/bin/python3; do
    if command -v "$cand" >/dev/null 2>&1 && tk_ok "$cand"; then PY="$(command -v "$cand")"; break; fi
  done
fi
if [[ -z "$PY" ]] || ! tk_ok "$PY"; then
  cat >&2 <<'EOF'
No Python with Tk 8.6+ found. Install one, then re-run:
  brew install python python-tk        (Homebrew)
  or the installer from https://www.python.org/downloads/macos/
Or point at one: PYTHON=/path/to/python3 scripts/build_macos_app.sh
EOF
  exit 1
fi
echo "Using $PY ($("$PY" -c 'import sys, tkinter; print(sys.version.split()[0], "with Tk", tkinter.TkVersion)'))"

VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' nestwave_video_maker.py)"
[[ -n "$VERSION" ]] || { echo "Couldn't read __version__" >&2; exit 1; }

mkdir -p "$BUILD"
if [[ ! -x "$VENV/bin/python" ]] || ! tk_ok "$VENV/bin/python"; then
  rm -rf "$VENV"
  "$PY" -m venv "$VENV"
fi
"$VENV/bin/python" -m pip install --quiet --upgrade pip "pyinstaller>=6.10"

# App icon: a wave on a navy-to-purple rounded square, drawn with ffmpeg.
ICON="$BUILD/AppIcon.icns"
if [[ ! -f "$ICON" ]]; then
  ICONSET="$BUILD/AppIcon.iconset"
  rm -rf "$ICONSET" && mkdir -p "$ICONSET"
  WAVE='(H/2+H*0.13*sin(2*PI*2*X/W)*sin(PI*X/W))'
  MIX="clip(1-(abs(Y-$WAVE)-16)/5\,0\,1)"
  ALPHA='255*clip(185.5-hypot(max(abs(X-512)-227\,0)\,max(abs(Y-512)-227\,0))\,0\,1)'
  ffmpeg -v error -y -f lavfi -i color=black:s=1024x1024 -frames:v 1 \
    -vf "format=rgba,geq=r='lerp(22\,112\,Y/H)*(1-$MIX)+120*$MIX':g='lerp(26\,40\,Y/H)*(1-$MIX)+245*$MIX':b='lerp(70\,170\,Y/H)*(1-$MIX)+215*$MIX':a='$ALPHA'" \
    "$BUILD/icon-1024.png"
  for size in 16 32 128 256 512; do
    sips -z $size $size "$BUILD/icon-1024.png" --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
    sips -z $((size * 2)) $((size * 2)) "$BUILD/icon-1024.png" --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET" -o "$ICON"
fi

MILKDROP_ARGS=()
if [[ -z "${NESTWAVE_SKIP_MILKDROP:-}" ]]; then
  "$ROOT/milkdrop/build.sh"
  PM="$ROOT/build/projectm"
  mkdir -p "$BUILD/licenses"
  cp "$PM/src/COPYING" "$BUILD/licenses/projectM-COPYING.txt"
  cp "$PM/src/LICENSE.txt" "$BUILD/licenses/projectM-LGPL-2.1.txt"
  cp "$ROOT/LICENSE" "$BUILD/licenses/Nestwave-Video-Maker-LICENSE.txt"
  MILKDROP_ARGS=(
    --add-binary "$PM/pm_render:."
    --add-data "$ROOT/milkdrop/presets:milkdrop-presets"
    --add-data "$BUILD/licenses:licenses"
  )
else
  echo "Skipping the Milkdrop visualizer (NESTWAVE_SKIP_MILKDROP is set)."
fi

"$VENV/bin/pyinstaller" \
  --noconfirm --clean --windowed --log-level WARN \
  ${MILKDROP_ARGS[@]+"${MILKDROP_ARGS[@]}"} \
  --name "$APP_NAME" \
  --icon "$ICON" \
  --osx-bundle-identifier "local.nestwave.videomaker" \
  --distpath "$ROOT/dist" \
  --workpath "$BUILD/pyinstaller" \
  --specpath "$BUILD" \
  "$ROOT/nestwave_video_maker.py"

APP="$ROOT/dist/$APP_NAME.app"
PLIST="$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $VERSION" "$PLIST"
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion $VERSION" "$PLIST" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Add :CFBundleVersion string $VERSION" "$PLIST"
/usr/libexec/PlistBuddy -c "Add :LSApplicationCategoryType string public.app-category.video" "$PLIST" 2>/dev/null || true
# Live mode records the Mac's sound (or an audio input) from a helper this app
# starts, so macOS asks this app for permission, with these words.
/usr/libexec/PlistBuddy -c "Add :NSAudioCaptureUsageDescription string Live mode plays the visualizer to the music your Mac is playing." "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSMicrophoneUsageDescription string Live mode plays the visualizer to the audio input you choose." "$PLIST" 2>/dev/null || true
if [[ -z "${NESTWAVE_SKIP_MILKDROP:-}" ]]; then
  mkdir -p "$APP/Contents/Helpers"
  rm -rf "$APP/Contents/Helpers/Nestwave Live.app"
  cp -R "$ROOT/build/projectm/Nestwave Live.app" "$APP/Contents/Helpers/"
  codesign --force --sign - "$APP/Contents/Helpers/Nestwave Live.app"
fi
# Re-sign ad hoc after editing Info.plist; the updater verifies this signature.
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict "$APP"

echo
echo "Built dist/$APP_NAME.app (version $VERSION)"
echo "Drag it to /Applications, or run: open \"dist/$APP_NAME.app\""
