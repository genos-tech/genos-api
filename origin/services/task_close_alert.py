"""Tell the assignee and the reporter that a task was closed (MIP-3057).

A close is the event a reporter waits for, and until now nobody was told of it: not the assignee,
not the reporter. The card in the project chat shows the new status, and the thread the task was
made from gets a silent closing line (`task_close_notice`, flag off), but neither rings anyone. Ken
decided (2026-12-10) that the people the task is FOR hear about a close, and only about a close:
a status change, a due date, a priority, a rename or a reassignment stay as they are, and a
Rejected task is not told.

WHO
  The task's assignee and its reporter (for a milestone, every assignee of the milestone), who can
  still open the task (`task_readers_among`: an assignee who left the team, or a reporter who is
  no longer on the project, is not told about something they cannot follow). NOT its
  collaborators, who were not part of the decision. NEVER the person who closed it. A person who
  is both the assignee and the reporter is told once.

  The audience is `CLOSE_TOLD`, one place, so that adding Rejected or the collaborators later is a
  line here and nothing else.

WHAT
  A channel-less task-body activity (`v3_activity.create_task_closed_activities`), then, as every
  activity gets, Web Push (and email) and the live `activity.created` to the open app. Both are
  sent after the transaction commits, so a rolled-back close tells nobody.

WHEN
  Called from the `TaskMaster` post_save handler, in the same transaction as the status row, at
  the moment the status becomes Closed. A task that is reopened and closed again is told again:
  the idempotency key is the status row, so it is new news. A bulk `QuerySet.update` skips
  signals, as it skips every other audit row.

  A PR-merge close has no actor (the unauthenticated GitHub webhook): everyone is told, and the
  row says Genos closed it (`meta.closedByPrMerge` keeps the reason).

Best effort, like every observer of a write: the task is already closed, so a failure is logged
and costs the notice, never the close.
"""

from __future__ import annotations

import logging

from django.db import transaction

from origin.models.common.user_models import CustomUser
from origin.models.task.task_models import TaskMaster
from origin.services import realtime_push, v3_activity, webpush_dispatch
from origin.services.task_collaborators import assignee_and_reporter_ids, task_readers_among

log = logging.getLogger(__name__)

# The statuses that tell the people the task is for, read by the hook in `task_signals`. One
# entry: Rejected is NOT told (Ken, 2026-12-10, "close only"). Adding one is a line here.
CLOSE_TOLD = frozenset({"Closed"})


def closed_audience(task_id) -> set[str]:
    """Who a close of `task_id` is for, before the person who closed it is left out: its
    assignee and reporter (a milestone's assignees) who can open it. As strings."""
    return task_readers_among(task_id, assignee_and_reporter_ids(task_id))


def notify_task_closed(task, *, closing_activity_id, actor_id=None, by_pr_merge=False):
    """Tell `task`'s assignee and reporter it was closed. `closing_activity_id` is the status
    row that closed it; `actor_id` is who closed it (None for a webhook or a system close), who
    is never told. Returns the activities written (for tests). Never raises."""
    try:
        # A savepoint: this runs inside the close's own transaction, and a failed write here
        # must roll back the notice alone, not poison the close.
        with transaction.atomic():
            task = TaskMaster.objects.select_related("project").filter(task_id=task.task_id).first()
            if (
                task is None
                or task.is_deleted
                or task.is_init_task
                or task.project_id is None
                or task.status not in CLOSE_TOLD
            ):
                return []
            recipients = closed_audience(task.task_id)
            if actor_id:
                recipients.discard(str(actor_id))
            if not recipients:
                return []
            actor = CustomUser.objects.filter(id=actor_id).first() if actor_id else None
            activities = v3_activity.create_task_closed_activities(
                task=task,
                actor=actor,
                closing_activity_id=closing_activity_id,
                recipient_ids=recipients,
                by_pr_merge=by_pr_merge,
            )
        # Both defer to the commit of the close, so a rolled-back close tells nobody.
        webpush_dispatch.schedule_push_for_activities(activities)
        realtime_push.push_activities(activities)
        return activities
    except Exception:  # noqa: BLE001 — the task is closed; an observer must not fail the write
        log.warning(
            "task close alert failed task=%s", getattr(task, "task_id", None), exc_info=True
        )
        return []
