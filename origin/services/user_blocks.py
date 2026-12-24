"""One person blocks another (MIP-3627). For the whole account, not per team.

Only the person who blocked ever learns of a block. No answer to anybody else may depend on this
table in a way they can see: not a status, a field, a count or an error. What a block changes is in
`block_effects`.
"""

from __future__ import annotations

from django.db import transaction

from origin.models.common.content_report_models import UserBlock
from origin.models.common.user_models import CustomUser
from origin.services import block_effects
from origin.services.email_enqueue import erase_queued_message_emails_from
from origin.services.realtime_push import push_blocks_changed, push_inbox_changed
from origin.services.report_and_block import Refused, visible_person

MAX_BLOCKS = 1000


def list_blocks(user) -> list[UserBlock]:
    """The people `user` blocked, the newest first."""
    return list(
        UserBlock.objects.filter(blocker_id=user.pk)
        .select_related("blocked")
        .order_by("-created_at", "-id")
    )


def block(user, person_id) -> tuple[UserBlock, bool]:
    """Block a person `user` can see; `(row, created)`. Blocking twice is the same block."""
    if person_id == user.pk:
        raise Refused("You cannot block yourself.", code="own_account")
    mine = UserBlock.objects.filter(blocker_id=user.pk)
    existing = mine.filter(blocked_id=person_id).select_related("blocked").first()
    if existing is not None:
        return existing, False
    person = visible_person(user, person_id)
    with transaction.atomic():
        # Two requests of one person wait for each other here, so the count below holds.
        CustomUser.objects.select_for_update(no_key=True).get(pk=user.pk)
        existing = mine.filter(blocked_id=person_id).select_related("blocked").first()
        if existing is not None:
            return existing, False
        if mine.count() >= MAX_BLOCKS:
            raise Refused(
                f"You can block at most {MAX_BLOCKS:,} people.", status=409, code="block_limit"
            )
        row = UserBlock.objects.create(blocker=user, blocked=person)
        erase_queued_message_emails_from(user.pk, person.pk)
        push_blocks_changed(user.pk)
        _sync_inbox(user, person.pk)
        return row, True


def unblock(user, person_id) -> None:
    """Undo a block. No block is no error."""
    removed, _ = UserBlock.objects.filter(blocker_id=user.pk, blocked_id=person_id).delete()
    if removed:
        push_blocks_changed(user.pk)
        _sync_inbox(user, person_id)


def _sync_inbox(user, person_id) -> None:
    if block_effects.touch_inbox(user.pk, person_id):
        push_inbox_changed(user.pk)
