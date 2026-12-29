#!/bin/bash
# venvs36.sh: $RUNNER_TEMP/old is the published version he comes from, $RUNNER_TEMP/new the wheel of a run, checked by its sum.
set -euo pipefail
source way-back/row5.env
gh release download "$OLD_TAG" --repo "$GITHUB_REPOSITORY" --pattern '*.whl' --dir old-wheel
if [[ $NEW_RUN == gh-v* ]]; then gh release download "$NEW_RUN" --repo "$GITHUB_REPOSITORY" --pattern '*.whl' --dir new-wheel
elif [[ $NEW_RUN == same ]]; then cp -r old-wheel new-wheel; else
  gh run download "$NEW_RUN" --repo "$GITHUB_REPOSITORY" --name "$NEW_ARTIFACT" --dir all-of-it
  mkdir new-wheel && find all-of-it -name "$NEW_PATTERN" -exec cp {} new-wheel/ \;
  echo "$NEW_SHA  $(ls new-wheel/*.whl)" | sha256sum -c -
fi
sha256sum old-wheel/*.whl new-wheel/*.whl
for one in old new; do
  uv venv -q --python 3.12 "$RUNNER_TEMP/$one"
  uv pip install -q --python "$RUNNER_TEMP/$one/bin/python" $one-wheel/*.whl
  echo "$one: $("$RUNNER_TEMP/$one/bin/vibe" --version 2>/dev/null || true), last migration $(ls "$RUNNER_TEMP/$one"/lib/python*/site-packages/storage/alembic/versions/2*.py | tail -1 | xargs basename)"
done
