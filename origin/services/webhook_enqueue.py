"""Putting events into the webhook outbox.

Mirrors `email_enqueue` in posture: **best-effort, post-commit, and it
never raises.** A webhook subscriber must not be able to break the write
that triggered it — an integration is an observer, and an observer that
can fail the observed action is a liability.

## Why this hangs off the task signal rather than `Activity`

The obvious hook is the `schedule_push_for_activities` fan-out, which
already reaches ~20 call sites. But `Activity` is **recipient-scoped**:
one row per person notified. A subscriber to `task.created` would get one
delivery per recipient of the same event and have to de-duplicate them,
which is a contract nobody wants to document.

The task signal is closer, and it already skips `is_init_task`
placeholder rows — the empty create-form draft — so integrators never see
a task that does not exist yet.

But it is **not** one signal per user action, which is the trap here.
Creating a task writes the row, then writes it again to set
`root_task_id`, and the milestone bridge can write it a third time. A
naive per-save hook therefore sent THREE webhooks for one thing
happening, two of them `task.updated` for a task that had just been
created. `_pending_for_transaction` collapses them.

The app does not run a request in one transaction (`ATOMIC_REQUESTS` is
off), so a transaction is not one user action on its own. A request, or a
worker's `batch()`, therefore HOLDS what has committed and queues it when
it ends, one event per task (MIP-2586). A rolled-back write never gets
there: its `on_commit` callback is discarded.

## Delivery rows are created, not sent

Enqueue is a DB insert. `webhook_deliver_tick` does the sending, which
is what keeps a slow customer endpoint out of the request path.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar

from django.core.signals import request_finished, request_started
from django.db import transaction

from origin.models.common.webhook_models import (
    EVENT_MESSAGE_CREATED,
    EVENT_TASK_COMMENT_CREATED,
    EVENT_TASK_COMPLETED,
    EVENT_TASK_CREATED,
    EVENT_TASK_REJECTED,
    EVENT_TASK_UPDATED,
    SUBSCRIBABLE_CHANNEL_KINDS,
    WebhookDelivery,
    WebhookEndpoint,
)
from origin.services import webhook_reach
from origin.services.project_statuses import custom_status_ref

log = logging.getLogger("origin.webhooks")

# Statuses that mean "done". Mirrors the closed set used by the burndown
# and milestone views; kept as a literal here because the webhook event
# name is a public contract and should not silently change meaning when
# somebody adds an internal status.
CLOSED_STATUSES = {"Closed", "Deleted"}


def _iso(value):
    """Dates and datetimes as ISO 8601 strings.

    The payload is stored in a `JSONField` before it is ever sent, and
    Django's default encoder refuses a `datetime` — so coercing only at
    send time (where `json.dumps(default=str)` would have hidden it)
    fails at the INSERT instead. Doing it here also means the row in the
    outbox is byte-for-byte what the receiver gets, which is what makes
    a delivery log worth reading.
    """
    return value.isoformat() if hasattr(value, "isoformat") else value


def task_payload(task) -> dict:
    """The public shape of a task in a webhook body.

    Deliberately the SAME KEY SET the public API returns, so an
    integrator who reads `/api/public/v1/tasks/` and one who receives
    `task.created` are looking at the same object.

    That was a claim before it was a fact: this payload carried
    `team_id` and no `start_date`, while the REST serializer carried
    `start_date` and no `team_id`. Neither omission was deliberate.
    `test_api_contract.test_the_webhook_task_shape_matches_the_rest_one`
    now compares the two key sets, so the next divergence fails rather
    than quietly making this docstring untrue.
    """
    return {
        "id": task.task_id,
        "display_id": task.display_id,
        "title": task.title,
        "status": task.status,
        # The project's own label for `status`, `{id, name, category}` or null (MIP-2492).
        "custom_status": custom_status_ref(task),
        "priority": task.priority,
        "project_id": task.project_id,
        "team_id": str(task.team_id) if task.team_id else None,
        "assignee_id": str(task.assignee_id) if task.assignee_id else None,
        "reporter_id": str(task.reporter_id) if task.reporter_id else None,
        "due_date": _iso(task.due_date),
        "start_date": _iso(task.start_date),
        "created_at": _iso(task.ts_created_at),
        "updated_at": _iso(task.ts_updated_at),
    }


def comment_payload(comment, task) -> dict:
    """A task comment. Carries the text — a comment is content the
    subscriber is expected to act on, and unlike chat it is scoped to a
    project the endpoint already receives task events for."""
    return {
        "id": comment.comment_id,
        "task_id": task.task_id,
        "task_display_id": task.display_id,
        "project_id": task.project_id,
        "team_id": str(task.team_id) if task.team_id else None,
        "author_id": str(comment.sender_id) if comment.sender_id else None,
        "body": comment.comment_body,
        # `ts_sent_at`, not `ts_created_at`. Both this model and `Message`
        # name it that way, and a defensive `getattr(..., None)` here
        # silently published `"created_at": null` on every delivery
        # rather than failing. Attribute access, so the next rename is a
        # test failure instead of a quiet hole in the payload.
        "created_at": _iso(comment.ts_sent_at),
    }


def message_payload(message, channel) -> dict:
    """A chat message.

    Carries `body_text` — the plain-text projection the client already
    derives for previews — rather than the BlockNote `body` array. The
    array is an editor format whose inline node types change (custom
    emoji and GIFs each added one), so publishing it would make an
    internal schema into a public contract.

    Only ever built for channels an endpoint explicitly named, and never
    for a DM: see `CHAT_EVENTS_REQUIRE_CHANNELS`.
    """
    return {
        "id": message.seq,
        "channel_id": str(channel.id),
        "channel_kind": channel.kind,
        "channel_title": channel.title or "",
        "team_id": str(channel.team_id) if channel.team_id else None,
        "author_id": str(message.sender_id) if message.sender_id else None,
        "body_text": message.body_text or "",
        "thread_root_id": message.thread_root_id,
        "is_thread_reply": bool(message.is_thread_reply),
        "created_at": _iso(message.ts_sent_at),
    }


class _CommitEndpoints:
    """The active endpoints of each team, read once for one commit's task events (MIP-2573).

    A move or a bulk write flushes one callback per task, and each read the team's endpoints
    again. The callbacks of one transaction share this; the first to flush sets `flushed`, so
    the next transaction gets a new one and sees an endpoint added, switched off or re-filtered
    since. One that is still unflushed has read nothing (its transaction rolled back), so
    handing it on carries nothing over.
    """

    def __init__(self) -> None:
        self.flushed = False
        self.by_team: dict = {}


def _endpoints_for_transaction() -> _CommitEndpoints:
    conn = transaction.get_connection()
    read = getattr(conn, "_genos_webhook_endpoints", None)
    if read is None or read.flushed:
        read = conn._genos_webhook_endpoints = _CommitEndpoints()
    return read


def _active_endpoints(team_id, read: dict | None) -> list:
    if read is not None and team_id in read:
        return read[team_id]
    endpoints = webhook_reach.running(
        team_id, list(WebhookEndpoint.objects.filter(team_id=team_id, is_active=True))
    )
    if read is not None:
        read[team_id] = endpoints
    return endpoints


def enqueue_event(
    team_id,
    event: str,
    payload: dict,
    scope: dict | None = None,
    *,
    endpoints_read: dict | None = None,
) -> None:
    """Queue `event` for every active endpoint in `team_id` that wants it.

    `scope` is `{"project_id": …}` / `{"channel_id": …}` describing the
    object the event is about, matched against each endpoint's filters by
    `WebhookEndpoint.subscribes_to`, and against what the endpoint's maker
    may see (`webhook_reach`). Resolved by the caller because the
    caller has the object; this function only ever sees ids.

    `endpoints_read` is a `{team_id: endpoints}` shared by the events of one commit, filled
    here, so the team's endpoints are read once however many events there are.

    Best-effort: any failure is logged at WARNING and swallowed. WARNING
    rather than ERROR because this runs inside a request, and because
    `CronCommand` treats ERROR on the `origin` logger as a failed run.
    """
    try:
        wanted = [
            e for e in _active_endpoints(team_id, endpoints_read) if e.subscribes_to(event, scope)
        ]
        endpoints = webhook_reach.allowed(wanted, event, scope)
        if not endpoints:
            return
        WebhookDelivery.objects.bulk_create(
            [WebhookDelivery(endpoint=e, event=event, payload=payload) for e in endpoints]
        )
    except Exception:  # noqa: BLE001 — never break the caller's write
        log.warning("webhook enqueue failed for team=%s event=%s", team_id, event, exc_info=True)


# Most specific wins when one transaction produces several. Creating a
# task must not also announce that it was updated.
_EVENT_PRECEDENCE = {
    EVENT_TASK_CREATED: 3,
    EVENT_TASK_COMPLETED: 2,
    EVENT_TASK_REJECTED: 2,
    EVENT_TASK_UPDATED: 1,
}


# Committed task events of the request or `batch()` running in this context, as
# `{task_pk: (team_id, event, payload, scope)}`; None outside one.
_held: ContextVar[dict | None] = ContextVar("webhook_held", default=None)


def _keep_specific(existing, event: str) -> str:
    """The event to announce when `event` joins an `existing` entry of the same task."""
    if existing is not None and _EVENT_PRECEDENCE.get(existing[1], 0) >= _EVENT_PRECEDENCE.get(
        event, 0
    ):
        return existing[1]
    return event


def _flush_held() -> None:
    held = _held.get()
    if not held:
        return
    _held.set({})
    read: dict = {}
    for team_id, event, payload, scope in held.values():
        enqueue_event(team_id, event, payload, scope, endpoints_read=read)


@contextmanager
def batch():
    """Collapse the task events of a block that serves no request: one per task, queued at the
    end (even if the block raised: what committed is still true)."""
    token = _held.set({})
    try:
        yield
    finally:
        try:
            _flush_held()
        finally:
            _held.reset(token)


def _on_request_started(**kwargs) -> None:
    _held.set({})


def _on_request_finished(**kwargs) -> None:
    try:
        _flush_held()
    finally:
        _held.set(None)


request_started.connect(_on_request_started, dispatch_uid="webhook_request_started")
request_finished.connect(_on_request_finished, dispatch_uid="webhook_request_finished")


def _pending_for_transaction() -> dict:
    """Per-transaction `{task_id: (team_id, event, payload)}`.

    ONE USER ACTION IS SEVERAL MODEL SAVES. Creating a task writes the
    row, then writes it again to set `root_task_id`, and the milestone
    bridge can write it a third time — so a naive per-save hook sends
    three webhooks for one thing happening, two of them `task.updated`
    for a task that was just created.

    Collapsing per transaction is the fix, and the transaction is the
    right boundary because it is exactly what "one user action" means
    here. The registry hangs off the DB connection so it is scoped
    correctly under concurrency and test isolation.

    **The rollback case is why this is not just a dict.** Django discards
    `on_commit` callbacks when a transaction rolls back, so the doomed
    task is never sent by its OWN callback — but a stale entry left on
    the connection would be picked up by the NEXT transaction's flush,
    announcing a task that never existed. An empty `run_on_commit` means
    the previous batch either ran (and cleared itself) or was discarded;
    either way anything still here is stale.
    """
    conn = transaction.get_connection()
    registry = getattr(conn, "_genos_webhook_pending", None)
    if registry is None:
        registry = {}
        conn._genos_webhook_pending = registry
    elif registry and not conn.run_on_commit:
        registry.clear()
    return registry


def _flush_one(registry: dict, task_pk, read: _CommitEndpoints) -> None:
    """Send exactly the entry this callback owns.

    Per task rather than draining the whole registry: a callback must
    never be able to deliver an entry belonging to a transaction that
    rolled back, and "flush everything pending" is precisely how that
    happens under nested atomics, where an inner rollback leaves outer
    callbacks queued.
    """
    read.flushed = True
    entry = registry.pop(task_pk, None)
    if entry is None:
        return
    team_id, event, payload, scope = entry
    held = _held.get()
    if held is not None:
        held[task_pk] = (team_id, _keep_specific(held.get(task_pk), event), payload, scope)
        return
    enqueue_event(team_id, event, payload, scope, endpoints_read=read.by_team)


def schedule_task_event(task, *, created: bool, status_changed_to=None) -> None:
    """Queue the right task event AFTER the transaction commits.

    `on_commit` matters more here than for email: a webhook body carries
    the task's fields, and firing inside the transaction could deliver a
    state that then rolls back — leaving an integrator holding a task
    that never existed.

    One event per task per transaction (per request or `batch()`, see
    `_held`), never one per save and never one per changed field.

    Outside a transaction `on_commit` runs at once, so the entry is stored
    BEFORE its callback is registered (MIP-2586).
    """
    if getattr(task, "is_init_task", False):
        return
    team_id = task.team_id
    if not team_id or task.pk is None:
        return

    if created:
        event = EVENT_TASK_CREATED
    elif status_changed_to == "Rejected":
        # Finished but not done (MIP-2494): its own event, never `task.completed`.
        event = EVENT_TASK_REJECTED
    elif status_changed_to is not None and status_changed_to in CLOSED_STATUSES:
        event = EVENT_TASK_COMPLETED
    else:
        event = EVENT_TASK_UPDATED

    registry = _pending_for_transaction()
    existing = registry.get(task.pk)
    # Keep the more specific event, but always refresh the payload: the later
    # save is the more complete picture of the row. Scope refreshed alongside
    # it: a task moved between projects mid-transaction must be filtered by
    # where it ended up.
    registry[task.pk] = (
        team_id,
        _keep_specific(existing, event),
        task_payload(task),
        {"project_id": task.project_id},
    )
    if existing is None:
        # Only the FIRST event for this TASK registers a callback, so it
        # runs once no matter how many saves follow — and it owns only
        # this task, so a rolled-back sibling can never ride along.
        task_pk = task.pk
        read = _endpoints_for_transaction()
        transaction.on_commit(lambda: _flush_one(registry, task_pk, read))


def schedule_comment_event(comment, task) -> None:
    """Queue `task.comment_created` after commit.

    Not collapsed per transaction the way task saves are: a comment is
    created once, by one deliberate user action, so the multi-save
    problem `_pending_for_transaction` exists for does not arise here.
    Filtered on the comment's TASK's project, which is the scope an
    integrator subscribing to a project means.
    """
    if task is None or not task.team_id:
        return
    try:
        payload = comment_payload(comment, task)
    except Exception:  # noqa: BLE001 — never break the comment write
        log.warning("webhook comment payload failed for task=%s", task.pk, exc_info=True)
        return
    team_id = task.team_id
    project_id = task.project_id
    transaction.on_commit(
        lambda: enqueue_event(
            team_id, EVENT_TASK_COMMENT_CREATED, payload, {"project_id": project_id}
        )
    )


def schedule_message_event(message, channel) -> None:
    """Queue `message.created` after commit.

    Returns early for DM channels before a payload is ever built, so a
    private one-to-one's text is not assembled into a dict that then has
    to be discarded by a filter further down. `subscribes_to` would also
    refuse it — an endpoint cannot hold a DM id — but the two checks
    guard different mistakes: this one keeps DM content out of the code
    path, that one keeps it out of the outbox.
    """
    if channel is None or channel.kind not in SUBSCRIBABLE_CHANNEL_KINDS:
        return
    if not channel.team_id:
        return
    try:
        payload = message_payload(message, channel)
    except Exception:  # noqa: BLE001 — never break the message write
        log.warning("webhook message payload failed for channel=%s", channel.id, exc_info=True)
        return
    team_id = channel.team_id
    channel_id = str(channel.id)
    transaction.on_commit(
        lambda: enqueue_event(team_id, EVENT_MESSAGE_CREATED, payload, {"channel_id": channel_id})
    )
