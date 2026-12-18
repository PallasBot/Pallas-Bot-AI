#!/usr/bin/env bash
set -euo pipefail

manifest=release-manifest.json
jq -e -s 'length == 1 and (.[0] | .schema_version == 1 and
  (.requires.bot.min_commit | test("^[0-9a-f]{40}\\z")))' "$manifest" >/dev/null ||
  { echo "::error::Invalid Bot release manifest"; exit 1; }
commit=$(jq -r '.requires.bot.min_commit' "$manifest")
repo=$(mktemp -d)
trap 'rm -rf "$repo"' EXIT
git -C "$repo" init -q
git -C "$repo" fetch -q --filter=blob:none https://github.com/PallasBot/Pallas-Bot.git \
  refs/heads/main:refs/remotes/origin/main
if ! git -C "$repo" merge-base --is-ancestor "$commit" origin/main; then
  echo "::error::Bot commit $commit is not reachable from Pallas-Bot main"
  exit 1
fi
if [[ -n ${BOT_TAG:-} ]]; then
  [[ $BOT_TAG =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
  git -C "$repo" merge-base --is-ancestor "$commit" "refs/tags/$BOT_TAG"
fi
echo "Minimum Pallas-Bot commit: $commit"
if [[ -n ${GITHUB_OUTPUT:-} ]]; then
  first=$(git -C "$repo" tag --contains "$commit" --sort=version:refname |
    awk '/^v[0-9]+\.[0-9]+\.[0-9]+$/ && !found {print; found=1}')
  {
    echo "commit=$commit"
    echo "short=${commit:0:8}"
    echo "version=${first:+$first 已包含此提交。}"
  } >> "$GITHUB_OUTPUT"
fi
