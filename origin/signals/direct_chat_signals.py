"""A project seat decides whether somebody who left a team counts as on it again
(`channel_scope.departures`), so taking or ending one can change what their direct chats and the
team's chat notes on them are open to (MIP-3736).

The time somebody leaves a team, and before they come back the time they were off it, is kept on
their direct chats the team hosts (`services/direct_chat_host`, MIP-3738, MIP-3741).

Seats are written from many places (project removal and leaving, a team departure, account
deletion, a closed team), so this hangs on the row itself.
"""

from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from origin.models.chat.unified_models import Message
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMembers

# `direct_chat_membership` and `direct_chat_host` are imported where they are used: they reach
# back into code that is still loading when the app registers its signals.


def _left_the_team_once(seat) -> bool:
    # A new seat was asked before it was saved (`_seat_coming`).
    known = seat.__dict__.pop("_left_the_team_once", None)
    if known is not None:
        return known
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


@receiver(pre_save, sender=TeamMembers)
def _member_coming(sender, instance, raw=False, update_fields=None, **kwargs):
    # A new row, or an ended one brought back. A change of role or a stamp is neither.
    arriving = instance._state.adding or update_fields is None or "is_deleted" in update_fields
    if raw or not arriving or instance.is_deleted:
        return
    if instance.team_id and instance.attendee_id:
        from origin.services.direct_chat_host import record_return

        record_return(instance.team_id, instance.attendee_id)


@receiver(post_save, sender=TeamMembers)
def _member_left(sender, instance, raw=False, update_fields=None, **kwargs):
    # The save that ends a membership. A queryset update sends no signal: its writer records.
    if raw or not instance.is_deleted or "is_deleted" not in (update_fields or ()):
        return
    if instance.team_id and instance.attendee_id:
        from origin.services.direct_chat_host import record_departure

        record_departure(instance.team_id, instance.attendee_id)


@receiver(pre_save, sender=ProjectMembers)
def _seat_coming(sender, instance, raw=False, **kwargs):
    if raw or not instance._state.adding or not instance.project_id or not instance.attendee_id:
        return
    team_id = instance.project.team_id
    if not team_id:
        return
    from origin.services.direct_chat_host import seat_coming

    left = seat_coming(team_id, instance.attendee_id)
    if str(instance.team_id) == str(team_id):
        instance._left_the_team_once = left


@receiver(pre_save, sender=Message)
def _new_message(sender, instance, **kwargs):
    from origin.services.direct_chat_host import AWAY_KEY

    # The mark is the server's to write: one a client sends with a new message is dropped.
    metadata = instance.metadata
    if instance._state.adding and isinstance(metadata, dict) and AWAY_KEY in metadata:
        instance.metadata = {k: v for k, v in metadata.items() if k != AWAY_KEY}


@receiver(post_save, sender=ProjectMembers)
def _seat_taken(sender, instance, created, **kwargs):
    if created and _left_the_team_once(instance):
        _mark_team_notes(instance)


@receiver(post_delete, sender=ProjectMembers)
def _seat_ended(sender, instance, **kwargs):
    if instance.project_id and instance.attendee_id:
        from origin.services.direct_chat_host import record_seat_ended

        record_seat_ended(instance.project_id, instance.attendee_id)
    if not _left_the_team_once(instance):
        return
    _mark_team_notes(instance)
    # After commit: a team departure ends seats before it has finished with the chats itself.
    transaction.on_commit(lambda: _end_unshared(instance.attendee_id), robust=True)
