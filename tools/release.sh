#!/usr/bin/env bash
# The atelier runs from a release, not from the working tree (since 2026-12-05): launchd's three jobs and the
# operator's `atelier` point at RELEASE, a checkout of one commit with an engine installed beside the store. An
# edit, a cargo build or a half-done merge in the working tree no longer changes what paints tonight.
#
#   tools/release.sh            release the working tree's HEAD (committed; the engine as tools/build-engine.sh built it)
#   tools/release.sh --force    also while a work is open (its runner keeps the code it loaded; scripts it starts
#                               later, the export and the replay check, are the new ones)
#
# RELEASE (~/atelier-release): a git worktree of this repository, detached at the commit.
# DATA/engines/<id>/: release/easel, painter/boxes/ and node_modules as they were at that moment, cloned (APFS: no
# bytes copied); RELEASE/engine/target and RELEASE/easel-mcp/node_modules link to it. Engines no release uses any
# more are removed, but for the one before (to go back: `git -C ~/atelier-release checkout --detach <commit>` and
# relink).
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
DATA="${ATELIER_DATA:-$HOME/atelier-data}"
REL="${ATELIER_RELEASE:-$HOME/atelier-release}"
[ "$repo" != "$REL" ] || { echo "release: run it from the working tree, not from the release" >&2; exit 1; }
git -C "$repo" diff --quiet HEAD || { echo "release: the working tree has uncommitted changes; commit first" >&2; exit 1; }
if [ -f "$DATA/run/current" ] && [ "${1:-}" != --force ]; then
  echo "release: a work is open ($(cat "$DATA/run/current")); wait for it or use --force" >&2; exit 1
fi
t="$repo/engine/target"
for f in "$t/release/easel" "$t/painter/boxes" "$repo/easel-mcp/node_modules"; do
  [ -e "$f" ] || { echo "release: $f is missing (tools/build-engine.sh; npm ci in easel-mcp)" >&2; exit 1; }
done
commit=$(git -C "$repo" rev-parse HEAD)
id=$(cat "$t/release/easel" "$t"/painter/boxes/*/easel | shasum -a 256 | cut -c1-12)-$(shasum -a 256 "$repo/easel-mcp/package-lock.json" | cut -c1-8)
eng="$DATA/engines/$id"
if [ ! -d "$eng" ]; then
  tmp="$eng.tmp.$$"; rm -rf "$tmp"; mkdir -p "$tmp/release" "$tmp/painter"
  cp -c "$t/release/easel" "$tmp/release/easel"
  cp -cR "$t/painter/boxes" "$tmp/painter/boxes"
  cp -cR "$repo/easel-mcp/node_modules" "$tmp/node_modules"
  mv "$tmp" "$eng"
fi
# the links are not the repository's: `git status` in the release stays clean (works.py repo_commit)
ex="$(git -C "$repo" rev-parse --git-common-dir)/info/exclude"
for l in /engine/target /easel-mcp/node_modules; do grep -qxF "$l" "$ex" 2>/dev/null || echo "$l" >> "$ex"; done
prev=$(readlink "$REL/engine/target" 2>/dev/null || true)
if [ -d "$REL" ]; then git -C "$REL" checkout -q --detach "$commit"; else git -C "$repo" worktree add -q --detach "$REL" "$commit"; fi
ln -sfn "$eng" "$REL/engine/target"
ln -sfn "$eng/node_modules" "$REL/easel-mcp/node_modules"
for old in "$DATA"/engines/*/; do
  old=${old%/}
  [ "$old" = "$eng" ] || [ "$old" = "$prev" ] || rm -rf "$old"
done
echo "released $(git -C "$REL" log --oneline -1 | cut -c1-80)"
echo "engine $id; $(/opt/homebrew/opt/python@3.13/libexec/bin/python3 "$REL/runner/atelier.py" doctor 2>&1 | tail -1)"
