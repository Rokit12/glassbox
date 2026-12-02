#!/usr/bin/env bash
# Publish this project to GitHub as its own public repo.
#   bash scripts/push.sh <github-user-or-org> [repo-name]
# Uses the GitHub CLI if it is signed in, otherwise a plain git remote
# (create the empty repo on github.com first).
set -euo pipefail
cd "$(dirname "$0")/.."
OWNER=${1:?usage: bash scripts/push.sh <github-user-or-org> [repo-name]}
NAME=${2:-glassbox}
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
  gh repo create "$OWNER/$NAME" --public --source . --remote origin --push \
    --description "$(sed -n 's/^\*\*One line:\*\* //p' SUBMISSION.md)"
else
  git remote add origin "https://github.com/$OWNER/$NAME.git" 2>/dev/null || git remote set-url origin "https://github.com/$OWNER/$NAME.git"
  git push -u origin main
fi
