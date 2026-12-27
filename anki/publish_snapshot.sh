#!/usr/bin/env bash
# Commit the snapshot in $SNAP to the anki-stats branch, retrying brief GitHub connection errors.
# Every attempt starts again from the branch's current state, so a retry cannot add a snapshot twice.
# Env: SNAP (path to latest.json), RUNNER_TEMP. Optional: RETRY_WAITS (seconds between attempts).
set -euo pipefail

publish() (
  set -e
  out="$RUNNER_TEMP/out"
  git worktree remove --force "$out" 2>/dev/null || true
  rm -rf "$out"
  git worktree prune

  # Exit code 2 means the branch does not exist; anything else non-zero is a connection failure.
  found=0
  git ls-remote --exit-code --heads origin anki-stats >/dev/null || found=$?
  if [ "$found" -eq 0 ]; then
    git fetch --depth 1 origin anki-stats
    git worktree add --detach "$out" FETCH_HEAD
  elif [ "$found" -eq 2 ]; then
    git branch -D anki-stats 2>/dev/null || true
    git worktree add --orphan -b anki-stats "$out"
  else
    exit "$found"
  fi

  cd "$out"
  if [ -f latest.json ] && cmp -s "$SNAP" latest.json; then
    echo "This snapshot is already published"
    exit 0
  fi
  cp "$SNAP" latest.json
  python3 -c "import json;print(json.dumps(json.load(open('latest.json'))))" >> history.jsonl
  git add latest.json history.jsonl
  git commit -m "Anki stats $(date -u +%Y-%m-%dT%H:%MZ)"
  git push origin HEAD:refs/heads/anki-stats
)

git config user.name "anki-stats-bot"
git config user.email "actions@users.noreply.github.com"

for wait in ${RETRY_WAITS:-10 30} last; do
  # Not "if publish": bash ignores set -e inside a function called as a condition.
  set +e
  publish
  status=$?
  set -e
  if [ "$status" -eq 0 ]; then exit 0; fi
  if [ "$wait" = last ]; then exit "$status"; fi
  echo "Publishing failed (exit $status); retrying in ${wait}s" >&2
  sleep "$wait"
done
