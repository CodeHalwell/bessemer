#!/usr/bin/env bash
set -euo pipefail

mode=${1:?expected reserve or verify}
tag=${2:?expected a version tag}
commit=$(git rev-parse --verify 'HEAD^{commit}')
ref=refs/tags/$tag
git check-ref-format "$ref"

case "$mode" in
  reserve)
    # A regular tag push refuses to replace any existing tag.
    if git push origin "$commit:$ref"; then exit 0; fi
    ;;
  verify) ;;
  *) exit 2 ;;
esac
git fetch --no-tags origin "$ref"
actual=$(git rev-parse --verify 'FETCH_HEAD^{commit}')
if [[ $actual != "$commit" ]]; then
  echo "$tag points to $actual, expected tested commit $commit" >&2
  exit 1
fi
