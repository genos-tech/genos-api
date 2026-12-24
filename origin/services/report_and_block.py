"""What reporting, blocking and allowed words share (MIP-3627): the switch, the refusal, and whom a
person can see."""

from __future__ import annotations

from django.conf import settings
from django.db.models import Exists, OuterRef, Q

from origin.models.chat.unified_models import Channel, Message
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.services.channel_scope import chat_member_q
from origin.services.external_grants import host_team_ids_for_user
from origin.views.utils.scope_guards import (
    external_people_for_member,
    external_visible_user_ids,
    guest_visible_user_ids,
    is_team_member,
    team_ids_for_user,
)


def enabled() -> bool:
    return bool(settings.REPORT_AND_BLOCK_ENABLED)


class Refused(Exception):
    """A request that cannot be done as asked: a sentence for the person, a status and a code."""

    def __init__(self, message: str, *, status: int = 400, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


class NotFound(Refused):
    """The one answer for what does not exist and for what the person may not know about."""

    def __init__(self) -> None:
        super().__init__("Not found.", status=404)


def _visible_in_team(viewer_id, person_id, team_id) -> bool:
    """Whether the roster this viewer gets for the team (`GetTeamMembersView`) has the person."""
    if is_team_member(team_id, viewer_id):
        if (
            TeamMembers.objects.filter(
                team_id=team_id, attendee_id=person_id, is_deleted=False
            ).exists()
            or TeamMaster.objects.filter(team_id=team_id, owner_id=person_id).exists()
        ):
            return True
        people = external_people_for_member(team_id, viewer_id)
    else:
        people = guest_visible_user_ids(team_id, viewer_id) | external_visible_user_ids(
            team_id, viewer_id
        )
    return str(person_id) in {str(uid) for uid in people}


def _met_in_a_chat(viewer_id, person_id, team_id=None) -> bool:
    """Whether they are in a chat together, or the viewer's chats hold something the person wrote."""
    chats = Channel.objects.filter(chat_member_q(viewer_id), is_deleted=False)
    if team_id is not None:
        chats = chats.filter(team_id=team_id)
    wrote = Message.objects.filter(
        channel=OuterRef("pk"), sender_id=person_id, deleted_at__isnull=True
    )
    return chats.filter(chat_member_q(person_id)).exists() or chats.filter(Exists(wrote)).exists()


def visible_person(viewer, person_id, team_id=None) -> CustomUser:
    """The live person with this id, when the viewer can see them (in one team, or anywhere);
    else `NotFound`."""
    person = CustomUser.objects.filter(
        pk=person_id, is_deleted=False, is_system_user=False, is_active=True
    ).first()
    if person is None:
        raise NotFound
    if team_id is not None:
        if not TeamMaster.objects.filter(team_id=team_id, is_deleted=False).exists():
            raise NotFound
        teams = [team_id]
    else:
        teams = [*team_ids_for_user(viewer.pk)]
        shared = TeamMaster.objects.filter(team_id__in=teams).filter(
            Q(owner_id=person.pk)
            | Exists(
                TeamMembers.objects.filter(
                    team_id=OuterRef("team_id"), attendee_id=person.pk, is_deleted=False
                )
            )
        )
        if shared.exists():
            return person
        teams += host_team_ids_for_user(viewer.pk)
    if _met_in_a_chat(viewer.pk, person.pk, team_id) or any(
        _visible_in_team(viewer.pk, person.pk, tid) for tid in teams
    ):
        return person
    raise NotFound
