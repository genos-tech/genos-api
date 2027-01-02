"""The first workspace of a person who has no team (MIP-3427).

A person who signs up with no invite used to land on a team page and had to name a team before they
could see anything. `start_first_workspace` makes one for them, once, and refuses everyone the
automatic path must not touch. The server decides, not the app, because only the server knows
whether the person ever had a team, was invited, or asked to join one.

Who is refused (`refusal_for`, one stable code each):

- `demo`: a demo account has its own seeded workspace.
- `had_team`: the person has, or ever had, a team: a membership row (a live one, or one soft-deleted
  by leaving or by being removed) or a team they owned. Someone who has just left their last team
  chose that; making them a new workspace would undo it.
- `guest`: the person holds a project in another team as a guest.
- `invite`: an invitation was ever made to their address (pending, accepted or revoked): they came
  for a team, or were refused one.
- `join_request`: they asked a team to let them in (a team or a project request).

Exactly one workspace: the check and the creation run in one transaction that first locks the
person's own user row (`SELECT ... FOR UPDATE`), so two requests for the same person (a double
effect, two tabs, a retry after a slow answer) run one after the other, and the second one finds the
team the first made and is refused `had_team`. It writes nothing then.
"""

import logging
import secrets
from dataclasses import dataclass

from django.db import IntegrityError, transaction

from origin.models.common.inbox_models import InboxItems
from origin.models.common.invite_models import TeamInvite
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMembers
from origin.serializers.common.team_serializers import TeamMasterSerializer
from origin.services import blind_index
from origin.services.external_grants import host_team_ids_for_user
from origin.services.team_setup import finish_new_team

logger = logging.getLogger(__name__)

NAME_MAX = 60
FALLBACK_NAME = "My workspace"
ADDRESS_DOMAIN = "teams.genosai.dev"
# Join team request, join project request (`InboxItems.item_type`).
JOIN_REQUEST_TYPES = (1, 2)
# A team name is unique across the product, so a taken name gets a short suffix; a few tries are
# plenty, and the last resort is a name that is the suffix alone.
NAME_TRIES = 4


@dataclass(frozen=True)
class Refused:
    """The person is not eligible. `reason` is one of the codes above."""

    reason: str


def clean_name(raw) -> str:
    """The name asked for, tidied: one line, trimmed, at most `NAME_MAX` characters."""
    text = " ".join(str(raw or "").split())
    text = "".join(ch for ch in text if ch.isprintable())[:NAME_MAX].strip()
    return text or FALLBACK_NAME


def refusal_for(user: CustomUser) -> str | None:
    """Why this person must not get an automatic workspace, or None when they may."""
    if user.is_demo:
        return "demo"
    if (
        TeamMembers.objects.filter(attendee=user).exists()
        or TeamMaster.objects.filter(owner=user).exists()
    ):
        return "had_team"
    if ProjectMembers.objects.filter(attendee=user).exists() or host_team_ids_for_user(user.id):
        return "guest"
    if (
        user.email
        and TeamInvite.objects.filter(blind_index.INVITE_EMAIL.matches(user.email)).exists()
    ):
        return "invite"
    if InboxItems.objects.filter(sender=user, item_type__in=JOIN_REQUEST_TYPES).exists():
        return "join_request"
    return None


def _team_address() -> str:
    return f"workspace-{secrets.token_hex(5)}@{ADDRESS_DOMAIN}"


def _save_team(owner: CustomUser, name: str):
    """Save the team, trying a short suffix when the name is taken. The savepoint keeps a refused
    insert from poisoning the surrounding transaction."""
    base = clean_name(name)
    for attempt in range(NAME_TRIES):
        candidate = base if attempt == 0 else f"{base[: NAME_MAX - 5]} {secrets.token_hex(2)}"
        serializer = TeamMasterSerializer(
            data={"team_name": candidate, "team_email": _team_address(), "owner": owner.pk}
        )
        if not serializer.is_valid():
            # Only the name can be taken; an address collision is a 1 in 10^12 event, retried too.
            continue
        try:
            with transaction.atomic():
                return serializer.save(), serializer
        except IntegrityError:
            continue
    return None, None


def start_first_workspace(
    user: CustomUser, *, name: str, with_starter: bool, language: str | None = None
):
    """Make the person's first workspace, or say why not. Returns `(team, serializer)` or
    `Refused`. Raises `RuntimeError` when no free name could be saved (a 500 for the caller to
    report; nothing was written)."""
    with transaction.atomic():
        # The lock that makes "exactly one" true: a second request for the same person waits here
        # until the first commits, then sees its team in `refusal_for`.
        locked = CustomUser.objects.select_for_update().get(pk=user.pk)
        reason = refusal_for(locked)
        if reason:
            return Refused(reason)
        team, serializer = _save_team(locked, name)
        if team is None:
            raise RuntimeError("no free workspace name")
        finish_new_team(
            team,
            locked,
            with_starter=with_starter,
            departments=[],
            savepoints=True,
            language=language,
        )
        return team, serializer
