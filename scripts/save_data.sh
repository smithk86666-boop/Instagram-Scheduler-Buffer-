#!/usr/bin/env bash
# Commit changes under data/ back to the repo, retrying if Kate pushed meanwhile.
set -euo pipefail
git config user.name "ig-scheduler-bot"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
mkdir -p data
git add -A data/
if git diff --cached --quiet; then
  echo "No changes to save."
  exit 0
fi
git commit -m "${1:-Update scheduler log}"
for i in 1 2 3 4 5; do
  if git pull --rebase --quiet && git push --quiet; then
    echo "Saved."
    exit 0
  fi
  sleep $((i * 5))
done
echo "::error::Could not save data/ after 5 tries"
exit 1
