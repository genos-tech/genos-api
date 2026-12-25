"""Reading GitHub repositories and pull request addresses, and which team a repository's events
reach.

The events themselves come in through the GitHub App (`github_app_webhook`): an installation linked
to a team sends them, and nothing is set up per repository.
"""

from __future__ import annotations

import re
from typing import Optional

from origin.services.github_app_webhook import app_team_ids_for_repo

GITHUB_API_BASE = "https://api.github.com"

# Same shape the frontend's parsePrUrl uses — keep them in sync.
_PR_URL_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/pull/([0-9]{1,9})/?\Z")

# GitHub's own shapes: a login is letters, digits, hyphen (and underscore for
# managed accounts), 39 chars at most; a repo name adds dots, 100 at most. The
# names go into a GitHub API path with the caller's token, so "." and ".."
# (which would walk out of /repos/) are refused.
_OWNER_RE = re.compile(r"^[A-Za-z0-9_-]{1,39}\Z")
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}\Z")


def is_valid_repo_ref(owner: str, repo: str) -> bool:
    return (
        bool(_OWNER_RE.match(owner or ""))
        and bool(_REPO_NAME_RE.match(repo or ""))
        and repo not in (".", "..")
    )


def parse_pr_url(url) -> Optional[tuple[str, str]]:
    """Return (owner, repo) for a valid PR URL, None otherwise."""
    ref = parse_pr_url_full(url)
    return ref[:2] if ref else None


def parse_pr_url_full(url) -> Optional[tuple[str, str, int]]:
    """Return (owner, repo, number) for a valid PR URL, None otherwise.
    Used when the PR number is needed in addition to (owner, repo) —
    e.g. to fetch the PR's detail by id without scraping it back out
    of the URL elsewhere. The names go into a GitHub API path, so only
    ones GitHub itself could have are taken (`is_valid_repo_ref`)."""
    if not isinstance(url, str):
        return None
    m = _PR_URL_RE.match(url)
    if not m or not is_valid_repo_ref(m.group(1), m.group(2)):
        return None
    return m.group(1), m.group(2), int(m.group(3))


def github_api_headers(token: str) -> dict:
    """The headers of one GitHub REST call with `token` (a person's or an installation's)."""
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def app_serves_team(owner: str, repo: str, team_id) -> bool:
    """Whether the GitHub App sends `owner/repo`'s events to `team_id`."""
    return str(team_id) in {str(t) for t in app_team_ids_for_repo(owner, repo)}
