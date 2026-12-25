"""The legacy GitHub OAuth grants: which can be revoked, and revoking one (MIP-2091, design MIP-2057
section 6; the command is `revoke_legacy_github_grants`).

A legacy grant is the never-expiring `repo` token Connect GitHub used to store on a person's `github`
row (the sign-in row, which is the same row). A person who moved to the GitHub App needs it no more.

Rules this keeps (genos-security, design section 8):

  * **Nothing here prints or logs a token or GitHub's answer.** Logs carry an outcome word; an
    exception is logged by class only.
  * **Idempotent.** A grant GitHub no longer knows counts as done.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Iterable

from django.db.models import Exists, OuterRef

from origin.models.common.user_models import ConnectedAccount
from origin.services import crypto
from origin.services.oauth.github import GITHUB_LOGIN_SCOPES
from origin.services.oauth.revoke import Grant, revoke_grant

log = logging.getLogger(__name__)

# Why a grant was not revoked, besides the outcomes of `revoke_grant`.
UNREADABLE = "unreadable"
STALE = "changed_meanwhile"


@dataclass
class GrantPlan:
    """The legacy `github` rows that can be revoked."""

    eligible: list[ConnectedAccount] = field(default_factory=list)
    unmoved: int = 0  # `repo` rows of people with no GitHub App connection: not touched by default


def plan_grant_revocation(*, include_unmoved: bool = False) -> GrantPlan:
    """The `github` rows whose stored token holds the `repo` scope and whose person has moved (has a
    `github_app` connection), or all of them with `include_unmoved`."""
    moved = Exists(ConnectedAccount.objects.filter(user=OuterRef("user"), provider="github_app"))
    candidates = ConnectedAccount.objects.filter(
        provider="github", scopes__contains=["repo"]
    ).order_by("ts_created_at")
    unmoved = candidates.exclude(moved).count()
    if not include_unmoved:
        candidates = candidates.filter(moved)
    return GrantPlan(eligible=list(candidates), unmoved=unmoved)


def revoke_legacy_grant(account: ConnectedAccount) -> str:
    """Revoke one legacy grant at GitHub and clear the stored token. Returns an outcome word
    (`revoked`, `already_invalid`, `failed`, `not_configured`, `unreadable`, `changed_meanwhile`);
    never raises.

    The row stays (it is the sign-in identity; deleting it would lock the person out and orphan
    their account), but loses the token and the `repo` scope: the stored token is dead anyway, and
    Genos keeps nothing it does not need. The row then reads like a sign-in-only connection (login
    scopes, no usable token), which GitHub already answers 401 or 404 for private repositories.
    The clear is a compare-and-swap on the ciphertext we read, so a token stored by a sign-in in
    the meantime is not erased from the database. (GitHub's grant delete kills every token of the
    grant, so a token issued during the run is dead at GitHub too: that person signs in again.)
    """
    try:
        token = crypto.decrypt(account.access_token_encrypted)
    except Exception as exc:  # noqa: BLE001 - a key problem or a corrupt value: leave the row
        log.warning("[github-grant-revoke] outcome=unreadable error=%s", type(exc).__name__)
        return UNREADABLE
    outcome = revoke_grant(Grant(provider="github", access_token=token))
    if outcome not in ("revoked", "already_invalid"):
        return outcome
    cleared = ConnectedAccount.objects.filter(
        pk=account.pk, access_token_encrypted=account.access_token_encrypted
    ).update(
        access_token_encrypted=crypto.encrypt(""),
        refresh_token_encrypted=None,
        access_token_expires_at=None,
        scopes=list(GITHUB_LOGIN_SCOPES),
    )
    if not cleared:
        return STALE
    return outcome


def summarize(outcomes: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for outcome in outcomes:
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts
