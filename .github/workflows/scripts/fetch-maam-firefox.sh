#!/usr/bin/env bash
# CI only: start with an empty gitlink, never replace a developer checkout.
set -euo pipefail
stage='validate Firefox pin'
trap 'echo "::error::Failed to $stage (line $LINENO)"' ERR
src=engine/firefox
tag=$(tr -d '\r\n' < engine/release.txt)
[[ $tag =~ ^FIREFOX_[0-9_]+_RELEASE$ ]]
pin=$(git rev-parse --verify "HEAD:$src")
[[ $(git ls-tree HEAD -- "$src") == "160000 commit $pin"* ]]
echo "Firefox $tag: expecting $pin"

stage='initialize an empty Firefox checkout'
git submodule init -- "$src"
mkdir -p "$src"
[[ ! -L $src && -z $(ls -A "$src") ]]
git init -q "$src"
git -C "$src" remote add origin https://github.com/mozilla-firefox/firefox.git

# Fetch only this release, not the default branch and then the release.
stage='fetch the Firefox release tag'
ref="refs/tags/$tag"
for attempt in 1 2 3; do
  if git -C "$src" fetch --no-tags --depth=1 origin "$ref:$ref"; then
    break
  fi
  if [[ $attempt == 3 ]]; then
    echo "::error::Firefox tag fetch failed after three attempts: $tag"
    exit 1
  fi
  sleep "$((attempt * 5))"
done

stage='verify the release against the wrapper gitlink'
actual=$(git -C "$src" rev-parse --verify "$ref^{commit}")
if [[ $actual != "$pin" ]]; then
  echo "::error::Firefox $tag points to $actual; expected $pin"
  exit 1
fi
stage='check out the pinned Firefox tree'
git -C "$src" checkout --detach "$pin"
[[ $(git -C "$src" rev-parse HEAD) == "$pin" ]]
git submodule status -- "$src"
df -h .
