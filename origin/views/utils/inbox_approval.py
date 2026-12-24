"""Which inbox item may authorize an approval (MIP-940).

Approving a join request adds a person to a team or a project, so the item that
asks for it is the whole authorization and cannot be taken on trust. It used to
be: the lookup was `receiver=request.user` and nothing else, and `POST /inbox/`
let the caller choose both the receiver and the type, so a "request" addressed
to yourself was enough to add yourself to any project in your team, or to
another team given its id.

An item is a request only if it is addressed to the caller, is not deleted, and
is of the type the endpoint answers. Every failure is the same 404, so nothing
says which item ids exist.

What the item may be used for is the view's to check, because only the view
knows the thing it names:

* the team and the project are the ITEM's, never what the request body says;
* the caller must be allowed to add people to that team or project; and
* the item must still be pending (`is_still_open`), so an old approval cannot
  put someone back who has since left.

The first `is_still_open` only picks the answer to send. What is written is decided by a
second one, on the row `locked` returns, in the same transaction as the write.
"""

from __future__ import annotations

from collections.abc import Callable

from django.db import transaction
from rest_framework import status
from rest_framework.response import Response

from origin.models.common.inbox_models import InboxItems
from origin.services.inbox_rows import update_inbox_rows

REQUEST_PENDING = "pending"

# `item_type`s of the requests an approval answers (see `InboxItems`).
JOIN_TEAM_REQUEST = 1
JOIN_PROJECT_REQUEST = 2
JOIN_GM_REQUEST = 3
NOTE_ACCESS_REQUEST = 4

# The join and access requests: approved by an approval call, which gives what was asked and
# closes the request together.
REQUEST_TYPES = (JOIN_TEAM_REQUEST, JOIN_PROJECT_REQUEST, JOIN_GM_REQUEST, NOTE_ACCESS_REQUEST)


def put_may_answer(item_type: int, answer: str) -> bool:
    """May `PUT /inbox/` turn a pending row of `item_type` into `answer`? Only to reject a join
    or note access request. Every other request is answered by its own endpoint."""
    return item_type in REQUEST_TYPES and answer == "rejected"


def answered_elsewhere() -> Response:
    return Response(
        {"error": "This request cannot be answered this way."},
        status=status.HTTP_400_BAD_REQUEST,
    )


def not_found() -> Response:
    return Response({"error": "Inbox item not found."}, status=status.HTTP_404_NOT_FOUND)


def already_answered() -> Response:
    return Response(
        {"error": "This request was already answered."}, status=status.HTTP_409_CONFLICT
    )


def refuse_or_repeat(
    item: InboxItems | None, user, data: dict, *, still_granted: Callable[[], bool]
) -> Response:
    """For an approval of a request that is no longer open. When it was approved, was addressed
    to `user` and the requester still has what it gave, this repeats their approval and is
    answered as one, with `answeredNow: false`; otherwise it is the 409."""
    if (
        item is not None
        and item.request_status == "approved"
        and str(item.receiver_id) == str(user.id)
        and still_granted()
    ):
        return Response(
            {**data, "answeredNow": False, "noticeSent": True}, status=status.HTTP_201_CREATED
        )
    return already_answered()


def find_request_item(user, item_id: int, *, item_type: int) -> InboxItems | None:
    """The request of `item_type` addressed to `user` that `item_id` names, or None.

    The one place that says what counts as a request, for the pages (through
    `load_request_item`) and for the agent's tools (MIP-882)."""
    item = InboxItems.objects.filter(
        item_id=item_id, receiver=user, item_type=item_type, is_deleted=False
    ).first()
    if item is None or item.sender_id is None or item.team_id is None:
        return None
    return item


def parse_item_id(request) -> tuple[int | None, Response | None]:
    """`request.data["item_id"]` as an int, or the 400 to send."""
    try:
        return int(request.data.get("item_id")), None
    except (TypeError, ValueError):
        return None, Response({"error": "item_id is required."}, status=status.HTTP_400_BAD_REQUEST)


def load_request_item(request, *, item_type: int) -> tuple[InboxItems | None, Response | None]:
    """The request item `request.data["item_id"]` names, or the response to send."""
    item_id, error = parse_item_id(request)
    if error is not None:
        return None, error

    item = find_request_item(request.user, item_id, item_type=item_type)
    if item is None:
        return None, not_found()
    return item, None


def load_approvable_item(request, *, item_type: int) -> tuple[InboxItems | None, Response | None]:
    """The request item `request.data["item_id"]` names, for an approval whose
    view authorizes the caller itself, or the response to send.

    The GM-join and note-access approvals (MIP-1014) decide who may approve
    from the thing the item names (the GM's owner or a member, the note's
    owner), not from the item's `receiver`, so this does not filter on it:
    doing so would refuse approvals that work today. Everything else that
    makes an item a request still holds: it exists, is not deleted, is of the
    endpoint's type and has a sender to admit. Each failure is the same 404.
    Whether it is still pending is the view's to ask (`is_still_open`), after
    its own authorization, so a stranger learns nothing from a 409.
    """
    item_id, error = parse_item_id(request)
    if error is not None:
        return None, error

    item = InboxItems.objects.filter(item_id=item_id, item_type=item_type, is_deleted=False).first()
    if item is None or item.sender_id is None:
        return None, not_found()
    return item, None


def is_still_open(item: InboxItems | None) -> bool:
    """May this item still add someone? Only while nobody has answered it."""
    return item is not None and item.request_status == REQUEST_PENDING


def locked(item: InboxItems) -> InboxItems | None:
    """The item again, locked until the caller's transaction ends, so it is answered once.
    None if the row is gone."""
    return InboxItems.objects.select_for_update().filter(pk=item.pk).first()


def mark_approved(item: InboxItems) -> None:
    """Close the request as approved. Inside the transaction that granted what it asked."""
    update_inbox_rows(
        InboxItems.objects.filter(pk=item.pk), request_status="approved", is_read=True
    )


def mark_approved_if_open(item: InboxItems) -> bool:
    """For an approval that finds the person already in: close the request, if nobody has.
    True if this call closed it."""
    with transaction.atomic():
        if not is_still_open(locked(item)):
            return False
        mark_approved(item)
        return True
