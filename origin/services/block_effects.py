"""What a block changes on the server (MIP-3628). `user_blocks` keeps the blocks themselves.

While A blocks B, A gets no notification from B: no feed row, push, email, digest line or unread
number. The rules, for whoever adds a producer or a reader:

* **Before telling people** something `actor` did, take out those who block `actor`
  (`without_blockers`).
* **Before listing** rows for a viewer, take out those of the people the viewer blocks
  (`blocked_ids`, then `not_from`). Rows from before the block are left out while it lasts and are
  back after it.
* **What is said in a shared place stays**, and the reader's app folds it. A read made for one
  person marks it `fromBlocked` (`BlockedMark`); a payload for a whole room never does, and the
  app compares its sender with the person's own list (`GET /api/v3/blocks/`).
* **Nobody but the person who blocked learns of it.** An answer to the person who acted never says
  who was told, so it has the same shape for everyone (`rows_for_response`).

Everything here is a no-op, with no query, while `REPORT_AND_BLOCK_ENABLED` is off.
"""

from __future__ import annotations

from typing import Iterable

from django.conf import settings
from django.db.models import BooleanField, Case, Exists, OuterRef, Q, When
from django.utils import timezone

from origin.models.common.content_report_models import UserBlock
from origin.models.common.inbox_models import ACTIVITY_INBOX_ITEM_TYPES, InboxItems
from origin.models.common.team_models import TeamMaster
from origin.services.ownership_claim import ITEM_TYPE_OWNERSHIP_CLAIM

# In `InboxItems.item_optionals`: Genos wrote this notice about something the reader asked for.
# The server's to set (`InboxItemsSerializer` drops a client's).
ANSWER_KEY = "genos_answer"
# In an answer to genos-sockets only: do not deliver this Inbox row live.
QUIET_KEY = "_quiet"
# On something the reader sees, written by a person they block. Absent on everything else.
MARK_KEY = "fromBlocked"


def enabled() -> bool:
    return bool(settings.REPORT_AND_BLOCK_ENABLED)


def blocked_ids(viewer_id) -> frozenset:
    """The ids of the people `viewer_id` blocks. One query; none while the switch is off."""
    if not enabled() or not viewer_id:
        return frozenset()
    return frozenset(
        UserBlock.objects.filter(blocker_id=viewer_id).values_list("blocked_id", flat=True)
    )


class BlockedMark:
    """`{"fromBlocked": True}` for what a person `viewer_id` blocks wrote, `{}` for the rest. One
    query for a whole answer, when the first row by somebody else comes."""

    def __init__(self, viewer_id, blocked: frozenset | None = None):
        self.viewer_id = viewer_id
        self._blocked = blocked

    def __call__(self, author_id) -> dict:
        if not enabled() or not author_id or str(author_id) == str(self.viewer_id):
            return {}
        if self._blocked is None:
            self._blocked = blocked_ids(self.viewer_id)
        return {MARK_KEY: True} if author_id in self._blocked else {}


def mark_hits(rows: list[dict], viewer_id) -> None:
    """Mark the search results whose shown text a blocked person wrote. Takes the private
    `_written_by` out of every row: an author's id, or `(task id, comment id)`."""
    from origin.models.task.task_models import TaskComments  # noqa: PLC0415

    writers = [row.pop("_written_by", None) for row in rows]
    blocked = {str(uid) for uid in blocked_ids(viewer_id)} if any(writers) else set()
    if not blocked:
        return
    comments = {w for w in writers if isinstance(w, tuple)}
    senders = (
        {
            (task_id, comment_id): str(sender_id)
            for task_id, comment_id, sender_id in TaskComments.objects.filter(
                task_id__in={task_id for task_id, _ in comments},
                comment_id__in={comment_id for _, comment_id in comments},
            ).values_list("task_id", "comment_id", "sender_id")
        }
        if comments
        else {}
    )
    for row, writer in zip(rows, writers):
        if (senders.get(writer) if isinstance(writer, tuple) else writer) in blocked:
            row[MARK_KEY] = True


def without_blockers(person_ids: Iterable, actor_id) -> list[str]:
    """`person_ids`, in order, without those who block `actor_id`."""
    ids = [str(uid) for uid in person_ids]
    if not ids or not actor_id or not enabled():
        return ids
    blockers = {
        str(uid)
        for uid in UserBlock.objects.filter(blocked_id=actor_id, blocker_id__in=ids).values_list(
            "blocker_id", flat=True
        )
    }
    return [uid for uid in ids if uid not in blockers] if blockers else ids


def not_from(queryset, people: frozenset, field: str = "sender_id"):
    """`queryset` without the rows whose `field` is one of `people`. A row with nobody there
    stays."""
    return queryset.exclude(**{f"{field}__in": people}) if people else queryset


def rows_for_response(request, activities) -> list:
    """The activity rows of a write that the answer to `request` may carry, for genos-sockets to
    deliver. With blocking on, only a verified genos-sockets is handed them; for anyone else they
    are delivered from here and the answer has none, whoever was told."""
    from origin.services.realtime_push import push_activities, signed_by_sockets  # noqa: PLC0415

    rows = list(activities)
    if not rows or not enabled() or signed_by_sockets(request):
        return rows
    push_activities(rows)
    return []


# --- Inbox --------------------------------------------------------------------
#
# A request stays in the Inbox, since somebody waits for its answer, but nobody is pushed or
# mailed about it. A notice of something that happened is not shown while the block lasts. Three
# kinds still arrive in full: a notice from the owner of the team it is in, what Genos writes
# about the reader's own request (`ANSWER_KEY`), and a request that is not between two people.

# A claim on the reader's team, which they lose if they do not answer in time; a connection
# request and a share offer, from one team to another.
_ALWAYS_ANNOUNCED = frozenset({ITEM_TYPE_OWNERSHIP_CLAIM, 7, 8})
_NOTICE = 0


def as_answer(optionals: dict | None) -> dict | None:
    """`item_optionals` of a notice Genos writes about something the receiver asked for. With the
    switch off nothing is added, so an answer from before it is an ordinary notice to a block."""
    return {**(optionals or {}), ANSWER_KEY: True} if enabled() else optionals


def without_answer(optionals):
    """`item_optionals` as a client sends or reads them: whether this is such a notice is only
    for the server."""
    if not isinstance(optionals, dict) or ANSWER_KEY not in optionals:
        return optionals
    return {k: v for k, v in optionals.items() if k != ANSWER_KEY}


def shown_inbox(queryset, viewer_id):
    """`viewer_id`'s Inbox rows without the notices of the people they block. One query more, and
    none while the switch is off."""
    shown = _shown_inbox_q(viewer_id)
    return queryset if shown is None else queryset.filter(shown)


def with_hidden(queryset, viewer_id):
    """For a sync of what changed: every row, each with `hidden_by_block`, so that a device takes
    off what it holds. `touch_inbox` makes the rows of a new block, or of one that ended, part of
    the next sync."""
    shown = _shown_inbox_q(viewer_id)
    if shown is None:
        return queryset
    return queryset.annotate(
        hidden_by_block=Case(When(shown, then=False), default=True, output_field=BooleanField())
    )


def touch_inbox(viewer_id, person_id) -> bool:
    """`viewer_id` blocked or unblocked `person_id`: their other devices sync these notices."""
    return bool(
        InboxItems.objects.filter(
            receiver_id=viewer_id, sender_id=person_id, item_type=_NOTICE, is_deleted=False
        ).update(ts_updated_at=timezone.now())
    )


def _shown_inbox_q(viewer_id) -> Q | None:
    """Which Inbox rows are shown; None for all of them."""
    people = blocked_ids(viewer_id)
    if not people:
        return None
    owned = TeamMaster.objects.filter(owner_id__in=people)
    by_the_owner = Exists(owned.filter(team_id=OuterRef("team_id"), owner_id=OuterRef("sender_id")))
    # What stays, spelled out: `NOT` over a column that may be null would lose rows.
    return (
        ~Q(item_type=_NOTICE)
        | Q(sender_id__isnull=True)
        | ~Q(sender_id__in=people)
        | Q(item_optionals__has_key=ANSWER_KEY)
        | Q(by_the_owner)
    )


def quiet_inbox_ids(items) -> set[int]:
    """The ids, among one receiver's Inbox rows `items`, of those that are not announced: no push,
    no email, no live card. At most two queries, however many rows."""
    items = [i for i in items if i is not None and i.sender_id and i.receiver_id]
    if not items or not enabled():
        return set()
    people = blocked_ids(items[0].receiver_id)
    quiet = [
        i
        for i in items
        if i.sender_id in people
        and i.item_type not in _ALWAYS_ANNOUNCED
        and ANSWER_KEY not in (i.item_optionals or {})
        # A reminder the reader set themselves names the message's author as its sender.
        and (i.item_type == _NOTICE or i.item_type not in ACTIVITY_INBOX_ITEM_TYPES)
    ]
    if not quiet:
        return set()
    owned = set(
        TeamMaster.objects.filter(team_id__in={i.team_id for i in quiet}).values_list(
            "team_id", "owner_id"
        )
    )
    return {i.item_id for i in quiet if (i.team_id, i.sender_id) not in owned}


def inbox_item_is_quiet(item) -> bool:
    return bool(quiet_inbox_ids([item]))


def quiet_mark(request, item) -> dict:
    """For genos-sockets, which delivers a new Inbox row live: whether to leave that out. Nothing
    is said to anybody else (the caller is the sender)."""
    from origin.services.realtime_push import signed_by_sockets  # noqa: PLC0415

    if not enabled() or not signed_by_sockets(request):
        return {}
    return {QUIET_KEY: True} if inbox_item_is_quiet(item) else {}
