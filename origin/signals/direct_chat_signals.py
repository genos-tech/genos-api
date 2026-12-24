"""A project seat decides whether somebody who left a team counts as on it again
(`channel_scope.departures`), so taking or ending one can change what their direct chats and the
team's chat notes on them are open to (MIP-3736).

Seats are written from many places (project removal and leaving, a team departure, account
deletion, a closed team), so this hangs on the row itself.
"""

from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMembers

# `direct_chat_membership` is imported where it is used: it reaches back into code that is still
# loading when the app registers its signals.


def _left_the_team_once(seat) -> bool:
    return TeamMembers.objects.filter(
        team_id=seat.team_id, attendee_id=seat.attendee_id, is_deleted=True
    ).exists()


def _mark_team_notes(seat) -> None:
    from origin.services.direct_chat_membership import mark_chats_with_team_notes

    mark_chats_with_team_notes(seat.team_id, seat.attendee_id)


def _end_unshared(user_id) -> None:
    from origin.services.direct_chat_membership import end_unshared

    with transaction.atomic():
        end_unshared(user_id)


@receiver(post_save, sender=ProjectMembers)
def _seat_taken(sender, instance, created, **kwargs):
    if created and _left_the_team_once(instance):
        _mark_team_notes(instance)


@receiver(post_delete, sender=ProjectMembers)
def _seat_ended(sender, instance, **kwargs):
    if not _left_the_team_once(instance):
        return
    _mark_team_notes(instance)
    # After commit: a team departure ends seats before it has finished with the chats itself.
    transaction.on_commit(lambda: _end_unshared(instance.attendee_id), robust=True)
