#!/usr/bin/env bash
set -euo pipefail

manifest=release-manifest.json
jq -e -s 'length == 1 and (.[0] | .schema_version == 1 and
  (.requires.bot.min_version | test("^[0-9]+\\.[0-9]+\\.[0-9]+\\z")) and
  (.requires.bot.min_commit | test("^[0-9a-f]{40}\\z")))' "$manifest" >/dev/null ||
  { echo "::error::Invalid Bot release manifest"; exit 1; }
version=$(jq -r '.requires.bot.min_version' "$manifest")
commit=$(jq -r '.requires.bot.min_commit' "$manifest")
repo=$(mktemp -d)
trap 'rm -rf "$repo"' EXIT
git -C "$repo" init -q
git -C "$repo" fetch --filter=blob:none --no-tags https://github.com/PallasBot/Pallas-Bot.git \
  refs/heads/main:refs/remotes/origin/main "refs/tags/v$version:refs/tags/v$version"
if [[ $(git -C "$repo" rev-parse "refs/tags/v$version^{commit}") != "$commit" ]] ||
   ! git -C "$repo" merge-base --is-ancestor "$commit" origin/main; then
  echo "::error::Bot v$version must point to $commit on Pallas-Bot main"
  exit 1
fi
echo "Minimum Pallas-Bot: v$version ($commit)"
