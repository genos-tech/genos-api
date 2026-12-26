"""A create request that can be sent again (MIP-3600).

A client that sent a create and got no answer cannot know whether the item was made. It may give
the request a `correlation_id` (a UUID, the name `message.send` uses) and send the same request
again: the answer is then the item the first one made.

A view takes part in three places:

    def post(self, request):
        # An id used before answers here, without reaching `_create`.
        return create_once(request, KIND_TODO, replay=_replay_item, create=self._create)

    def _create(self, request, correlation):
        ...every check...
        with transaction.atomic():
            correlation.take()                     # before the first write
            item = ...create...
            correlation.done(item.pk, team_id)

`take` writes the row under a unique key on (person, correlation id), so of two requests with one
id the second waits on the first's transaction: if that commits, the second rolls back and gets the
first item; if it rolls back, the second creates. Without an id `take` and `done` do nothing.

`replay(request, item_id)` builds the answer for an item that exists, or returns None when the
person cannot open it any more. It applies the access rule of the item's own read route.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import timedelta

from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.response import Response

from origin.models.common.create_correlation_models import CreateCorrelation

FIELD = "correlation_id"
# `prune_housekeeping` removes a row after this; a client has long stopped sending by then.
KEEP = timedelta(days=30)

KIND_TODO = "todo"
KIND_TASK = "task"
KIND_NOTE = "note"
KIND_ATTACHMENT = "task_attachment"
KIND_COMMENT = "task_comment"


class Taken(Exception):
    """Another request with this id created its item first. Raised out of the view's transaction,
    which rolls back; `create_once` then answers with that item."""


class Claim:
    """This request's hold on its `correlation_id`. Without one, both methods do nothing."""

    def __init__(self, user_id, correlation_id: uuid.UUID | None, kind: str):
        self.user_id = user_id
        self.correlation_id = correlation_id
        self.kind = kind
        self.row = None

    def atomic(self):
        """For a create that is not one transaction already: one when there is an id, so the id
        and the item are written together; nothing changes without one."""
        if self.correlation_id is None:
            return contextlib.nullcontext()
        return transaction.atomic()

    def take(self) -> None:
        """Call inside the transaction that creates the item, before its first write."""
        if self.correlation_id is None:
            return
        if not transaction.get_connection().in_atomic_block:
            raise RuntimeError("Claim.take() needs the transaction that creates the item.")
        try:
            with transaction.atomic():
                self.row = CreateCorrelation.objects.create(
                    user_id=self.user_id, correlation_id=self.correlation_id, kind=self.kind
                )
        except IntegrityError as exc:
            raise Taken from exc

    def done(self, item_id, team_id) -> None:
        """Record the item, in the same transaction."""
        if self.row is None:
            return
        self.row.item_id = item_id
        self.row.team_id = team_id
        self.row.save(update_fields=["item_id", "team"])


def _find(user_id, correlation_id):
    return CreateCorrelation.objects.filter(user_id=user_id, correlation_id=correlation_id).first()


def made_already(claim: Claim) -> bool:
    """For a create that is not a request of the person's own session (a notification's answer):
    whether this person's id has made an item of this kind."""
    row = _find(claim.user_id, claim.correlation_id)
    return row is not None and row.kind == claim.kind


def _earlier_answer(request, claim: Claim, replay) -> Response | None:
    """The answer for an id this person has used, or None for one they have not."""
    row = _find(claim.user_id, claim.correlation_id)
    if row is None:
        return None
    if row.kind != claim.kind:
        return Response(
            {
                "error": "This correlation_id was used to create something else.",
                "code": "correlation_id_reused",
            },
            status=status.HTTP_409_CONFLICT,
        )
    answer = replay(request, row.item_id)
    if answer is None:
        return Response(
            {
                "error": "The item this request created is no longer available.",
                "code": "correlation_item_unavailable",
            },
            status=status.HTTP_410_GONE,
        )
    return answer


def create_once(request, kind: str, *, replay, create) -> Response:
    """Answer a create request: `create(request, claim)` makes the item, unless this person's
    `correlation_id` has made it already."""
    raw = request.data.get(FIELD)
    if raw is None or raw == "":
        return create(request, Claim(request.user.id, None, kind))
    try:
        correlation_id = uuid.UUID(raw)
    except (AttributeError, TypeError, ValueError):
        return Response({"error": f"{FIELD} must be a UUID."}, status=status.HTTP_400_BAD_REQUEST)
    claim = Claim(request.user.id, correlation_id, kind)
    # Before `create`: a replay is not judged again as a new create, so no quota,
    # archived-project or one-task-per-thread check stands between it and its item.
    if (answer := _earlier_answer(request, claim, replay)) is not None:
        return answer
    try:
        response = create(request, claim)
    except Taken:
        answer = _earlier_answer(request, claim, replay)
        if answer is None:
            raise
        return answer
    # A refusal may come from what a request with the same id has created meanwhile (the last
    # unit of a quota, the thread's one task).
    if response.status_code >= 400:
        return _earlier_answer(request, claim, replay) or response
    return response
