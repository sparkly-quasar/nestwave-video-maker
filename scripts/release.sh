#!/usr/bin/env bash
# Publish a release that the built-in updater will offer:
#
#   1. set __version__ in nestwave_video_maker.py, commit, push main
#   2. scripts/release.sh 0.2.0
#      (NOTES_FILE=notes.md scripts/release.sh 0.2.0 to write the release notes
#      yourself; the app's "Update available" dialog shows them)
#
# Builds the Mac app, then creates GitHub release vX.Y.Z with:
#   Nestwave-Video-Maker-macOS.zip   (the updater installs this into the Mac app)
#   nestwave_video_maker.py          (the updater installs this for script users)
#   SHA256SUMS                       (the updater refuses downloads that don't match)
set -euo pipefail

VERSION="${1:?usage: scripts/release.sh X.Y.Z}"
TAG="v$VERSION"
REPO="sparkly-quasar/nestwave-video-maker"
GH_ACCOUNT="${GH_ACCOUNT:-sparkly-quasar}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

die() { echo "release: $*" >&2; exit 1; }

[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "version must look like 1.2.3"
grep -qx "__version__ = \"$VERSION\"" nestwave_video_maker.py \
  || die "set __version__ = \"$VERSION\" in nestwave_video_maker.py and commit it first"
[[ -z "$(git status --porcelain)" ]] || die "the working tree has uncommitted changes"
git fetch --quiet origin --tags
git merge-base --is-ancestor HEAD origin/main || die "push this commit to origin/main first"
! git rev-parse -q --verify "refs/tags/$TAG" >/dev/null || die "tag $TAG already exists"
NOTES_ARGS=(--generate-notes)
if [[ -n "${NOTES_FILE:-}" ]]; then
  [[ -f "$NOTES_FILE" ]] || die "NOTES_FILE not found: $NOTES_FILE"
  NOTES_ARGS=(--notes-file "$NOTES_FILE")
fi

# Use the right account without switching gh globally.
GH_TOKEN="$(gh auth token --user "$GH_ACCOUNT")" || die "gh isn't logged in as $GH_ACCOUNT"
export GH_TOKEN

PYTEST_PY="python3"
[[ -x .venv/bin/python ]] && PYTEST_PY=".venv/bin/python"
"$PYTEST_PY" -m pytest -q

scripts/build_macos_app.sh

OUT="$ROOT/dist/release-$VERSION"
rm -rf "$OUT" && mkdir -p "$OUT"
ditto -c -k --keepParent "dist/Nestwave Video Maker.app" "$OUT/Nestwave-Video-Maker-macOS.zip"
cp nestwave_video_maker.py "$OUT/"
(cd "$OUT" && shasum -a 256 Nestwave-Video-Maker-macOS.zip nestwave_video_maker.py > SHA256SUMS)
cat "$OUT/SHA256SUMS"

git tag -a "$TAG" -m "$TAG"
git push origin "$TAG"
gh release create "$TAG" --repo "$REPO" --title "$TAG" "${NOTES_ARGS[@]}" \
  "$OUT/Nestwave-Video-Maker-macOS.zip" "$OUT/nestwave_video_maker.py" "$OUT/SHA256SUMS"
echo "Released $TAG: https://github.com/$REPO/releases/tag/$TAG"
