#!/usr/bin/env bash
# usage: propose_scam_links.sh <folder with the new scam_links.bin and scam_links.json>
# Opens the one pull request into `main` with that list, or brings the open one up to date. Run from a
# checkout of `main` by .github/workflows/scam-links.yml. It never merges (MIP-3689).
set -euo pipefail
new="$1"
data=origin/services/content_filter/data
branch=automation/scam-links

before=$(jq -er .entries "$data/scam_links.json")
cp "$new/scam_links.bin" "$new/scam_links.json" "$data/"
# The list is the .bin file: the date in the .json changes on every run.
if git diff --quiet HEAD -- "$data/scam_links.bin"; then
  echo "main already has this list: no pull request"
  exit 0
fi
after=$(jq -er .entries "$data/scam_links.json")
made=$(jq -er .made "$data/scam_links.json")

# A fork's branch of the same name is not ours.
open=$(gh pr list --head "$branch" --base main --state open --json number,isCrossRepository \
  --jq 'map(select(.isCrossRepository | not)) | .[0].number // empty')
if [ -n "$open" ] && git fetch -q --depth=1 origin "$branch" \
  && git diff --quiet FETCH_HEAD -- "$data/scam_links.bin"; then
  echo "pull request #$open already has this list: nothing to do"
  exit 0
fi

title="Scam-link list of $made: $after entries"
body="Made by the weekly job ([this run]($GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID)).

- Entries: $after (on \`main\`: $before).
- The downloads matched their published checksums, the leave-out rules are those of \`manage.py refresh_scam_links\`, and the tests of the shipped list pass on the new files.
- Only the two files of the list change. The licence text stays in \`$data/NOTICE.md\`.

**To merge:** press **Approve workflows to run** on this page (the checks of a pull request opened by a job wait for a person), and merge when they are green. Merging releases the new list. The job never merges, and a later run rewrites this branch, so do not push to it."

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git checkout -q -B "$branch"
git commit -q -m "$title" -- "$data/scam_links.bin" "$data/scam_links.json"
git push -q --force origin "$branch"

if [ -n "$open" ]; then
  gh api --silent -X PATCH "repos/$GITHUB_REPOSITORY/pulls/$open" -f title="$title" -f body="$body"
  echo "pull request #$open updated: $title"
elif ! gh pr create --base main --head "$branch" --title "$title" --body "$body"; then
  echo "::error::The new list is on the branch $branch, but GitHub did not open the pull request. Check Settings > Actions > General > 'Allow GitHub Actions to create and approve pull requests'."
  exit 1
fi
