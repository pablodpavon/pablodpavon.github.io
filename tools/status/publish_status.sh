#!/bin/zsh
# Regenerate assets/data/status.json and the cards inside status.html and es/status.html, and publish them
# (commit + push of those three files only).
# Runs on a Mac from launchd (daily 09:30 Berlin): com.pablodpavon.site-status.plist.
# The repo path comes from the script location, so the clone can live anywhere.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO"
echo "=== $(date '+%Y-%m-%d %H:%M:%S') publish_status"

# Only ever publish from main, with a clean index, so no unrelated change rides along.
BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [[ "$BRANCH" != "main" ]]; then echo "not on main ($BRANCH): nothing published"; exit 0; fi
if ! git diff --cached --quiet; then echo "staged changes present: nothing published"; exit 0; fi
# Generated files left by a run that could not clean up: put them back, or the pull refuses when origin changed them too.
DAILY=(assets/data/status.json status.html es/status.html)
if ! git diff --quiet -- "${DAILY[@]}" && /usr/bin/env python3 tools/status/build_status.py --pages-edited; then
  git restore --worktree -- "${DAILY[@]}"
fi
git pull --ff-only --quiet origin main

# The pages also hold hand-made content. If either one differs from the last commit (somebody is working on it),
# publish the data only: this script goes out every day with no review and must never carry a half-made page.
FILES=(assets/data/status.json)
PAGES=(status.html es/status.html)

# If the run fails before the commit, put the generated files back as they were in the last one: staged leftovers
# would stop every later run. TERM, INT and HUP have to end in exit, or zsh skips the EXIT trap.
trap 'rc=$?; if (( rc )); then git restore --staged --worktree -- "${FILES[@]}" || echo "leftovers not cleaned"; fi' EXIT
trap 'exit 143' TERM INT HUP

# Cards left by a run that could not clean up (power cut, git lock) are not local edits: they are written again.
if git diff --quiet HEAD -- "${PAGES[@]}" || /usr/bin/env python3 tools/status/build_status.py --pages-edited; then
  FILES+=("${PAGES[@]}")
  /usr/bin/env python3 tools/status/build_status.py --pages
else
  echo "local edits in the status pages: publishing the data only"
  /usr/bin/env python3 tools/status/build_status.py
fi

if git diff --quiet -- "${FILES[@]}" && git ls-files --error-unmatch -- "${FILES[@]}" >/dev/null 2>&1; then
  echo "status unchanged"; exit 0
fi
git add -- "${FILES[@]}"
git commit --quiet -m "Status: $(date -u '+%Y-%m-%d %H:%M') UTC" -- "${FILES[@]}"
git push --quiet origin main
echo "published"
