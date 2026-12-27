"""Repeating project tasks (MIP-4105): "on the 25th of every month, make this task again".

**The rule** is a `TaskRepeat`, set on a task. That task is its first; each one made later points at
the same rule and carries the date it is for. A new task is a copy of the NEWEST one that is not
deleted, so a better checklist or a new assignee carries on by itself. Existing tasks are never
changed.

**The run** is `run_due`, called by the 5-minute tick before the scheduled reports. A date's task is
made soon after midnight, `days_before` days ahead, in the rule's time zone. The rule moves to its
next date in the same transaction that writes the task, and one task per repeat and date is also a
constraint, so a double run makes nothing twice. After an outage the last `MAX_CATCH_UP` dates are
made and older ones are skipped.

**In whose name.** The owner's: whoever set the repeat, or resumed it. They are checked as for a task
made by hand. When they can no longer make tasks in the project, the project's owner takes over, so
a repeat does not stop silently. The tasks count in the owner's monthly number, which never stops one.

**Pausing itself.** With `MAX_OPEN_TASKS` open, with nothing left to copy, without the plan, or with
nobody to make the task as. The owner is told in the Inbox. A pause for the plan ends with the plan.

**Moved tasks** leave the repeat; it stays in its project.

**Archived project.** Nothing is made, and the dates that pass are not made up after a restore.

Nothing here rings a phone: it runs at night.
"""

from __future__ import annotations

import copy
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from datetime import timezone as dt_timezone
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Prefetch
from django.utils import timezone

from origin.middleware.current_user import acting_as
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectCustomField, ProjectMaster
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.repeat_models import TaskRepeat
from origin.models.task.task_models import TaskBodyAttachmentFact, TaskMaster
from origin.services import automation_engine, report_notices, schedules, task_ancestry
from origin.services.task_blocking import CLOSED_STATUSES
from origin.services.task_cache import invalidate_project_tasks_cache
from origin.services.task_card_post import schedule_list_refresh
from origin.services.task_collaborators import (
    may_name_person,
    ordered_collaborators,
    people_allowed_on,
)
from origin.services.task_create import (
    CreatePermit,
    CreateRefused,
    TaskPlace,
    create_task,
    permit_create,
    place_task,
)
from origin.services.user_time import resolve_zone, user_zone
from origin.services.webpush_dispatch import no_push
from origin.views.utils.scope_guards import can_access_task

log = logging.getLogger(__name__)

State = TaskRepeat.State
Frequency = TaskRepeat.Frequency
Reason = TaskRepeat.PausedReason

MAX_ACTIVE_PER_PROJECT = 20
MAX_OPEN_TASKS = 10
MAX_CATCH_UP = 7
DAYS_BEFORE = (0, 1, 3, 7)
#: The tick has 300 seconds and gives the reports 240.
BUDGET_SECONDS = 45

_SOON_AFTER_MIDNIGHT = dtime(0, 5)
_NOON = dtime(12, 0)
_PULL_REQUEST = re.compile(r"^https?://(www\.)?github\.com/[^/]+/[^/]+/pull/\d+", re.IGNORECASE)
_LONG_AGO = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)


def enabled() -> bool:
    return bool(settings.TASK_REPEATS_ENABLED)


class RepeatRefused(Exception):
    """A person may not do this to a repeat. `status` and `code` are the REST answer."""

    def __init__(self, message: str, *, code: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


# ── dates ───────────────────────────────────────────────────────────────


def date_after(rule: TaskRepeat, after: date) -> date:
    """The rule's first date after `after`. Dates have no clock: read at noon UTC, no change of
    the clocks can touch them."""
    moment = schedules.next_run_after(
        {
            "frequency": rule.frequency,
            "weekdays": rule.weekdays,
            "month_day": rule.month_day,
            "time_of_day": _NOON,
        },
        datetime.combine(after, _NOON, tzinfo=dt_timezone.utc),
        ZoneInfo("UTC"),
    )
    if moment is None:  # pragma: no cover - every valid rule has a date within a year
        raise ValueError(f"repeat {rule.pk} has no next date")
    return moment.date()


def made_at(rule: TaskRepeat, day: date) -> datetime:
    """The moment the task for `day` is made."""
    return schedules.next_run_after(
        {
            "frequency": "once",
            "run_date": day - timedelta(days=rule.days_before),
            "time_of_day": _SOON_AFTER_MIDNIGHT,
        },
        _LONG_AGO,
        resolve_zone(rule.time_zone),
    )


def _today(rule: TaskRepeat, now: datetime) -> date:
    return now.astimezone(resolve_zone(rule.time_zone)).date()


def _schedule(rule: TaskRepeat, now: datetime) -> None:
    """Set the next date: the first one after the newest task's that has not passed. Not saved."""
    newest = rule.tasks.aggregate(day=Max("repeat_date"))["day"]
    yesterday = _today(rule, now) - timedelta(days=1)
    rule.next_date = date_after(rule, max(newest or yesterday, yesterday))
    rule.next_run_at = made_at(rule, rule.next_date)


# ── reading ─────────────────────────────────────────────────────────────


def of_task(task: TaskMaster) -> TaskRepeat | None:
    """The task's repeat, unless it was stopped. One of another project is never this task's."""
    rule = task.repeat if task.repeat_id is not None else None
    if rule is None or rule.state == State.STOPPED or rule.project_id != task.project_id:
        return None
    return rule


def row_columns() -> tuple[str, ...]:
    """What a task list's `.only()` adds for `row_fields`."""
    return ("repeat", "repeat_date") if enabled() else ()


def with_repeats(tasks):
    """A task list's queryset with the repeats of its rows, read once each."""
    if not enabled():
        return tasks
    return tasks.prefetch_related(Prefetch("repeat", queryset=TaskRepeat.objects.all()))


def row_fields(task: TaskMaster) -> dict[str, Any]:
    """`{"repeat": ...}` for one row of a task list; nothing while the switch is off."""
    if not enabled():
        return {}
    rule = of_task(task)
    return {"repeat": _brief(rule, task) if rule is not None else None}


def changed_since(project_id, since: datetime) -> list[int]:
    """The repeats of the project a list has to show anew. Their tasks were not touched, so the
    tasks' own time stamps do not say it."""
    if not enabled():
        return []
    return list(
        TaskRepeat.objects.filter(project_id=project_id, ts_changed_at__gt=since).values_list(
            "pk", flat=True
        )
    )


def _brief(rule: TaskRepeat, task: TaskMaster) -> dict[str, Any]:
    return {
        "id": rule.pk,
        "frequency": rule.frequency,
        "weekdays": rule.weekdays or [],
        "monthDay": rule.month_day,
        "daysBefore": rule.days_before,
        "state": rule.state,
        "date": str(task.repeat_date) if task.repeat_date else None,
    }


def detail(task: TaskMaster, viewer_id) -> dict[str, Any] | None:
    """The task's repeat in full, or None."""
    rule = of_task(task)
    if rule is None:
        return None
    earlier = []
    if task.repeat_date is not None:
        earlier = list(
            _open_tasks(rule)
            .filter(repeat_date__lt=task.repeat_date)
            .order_by("-repeat_date")
            .values_list("task_id", flat=True)
        )
    # The newest of them, for a link; not to somebody who could not open it.
    link = earlier[0] if earlier and can_access_task(earlier[0], viewer_id) else None
    return {
        **_brief(rule, task),
        "timeZone": rule.time_zone,
        "pausedReason": rule.paused_reason or None,
        "nextDate": str(rule.next_date) if rule.next_date else None,
        "owner": (
            {"userId": str(rule.owner_id), "userName": rule.owner.username} if rule.owner else None
        ),
        "earlierOpen": {"count": len(earlier), "taskId": link},
    }


def _live_tasks(rule: TaskRepeat):
    return TaskMaster.objects.filter(
        repeat=rule, project_id=rule.project_id, is_deleted=False, is_milestone=False
    ).exclude(status="Deleted")


def _open_tasks(rule: TaskRepeat):
    return _live_tasks(rule).exclude(status__in=CLOSED_STATUSES)


def _newest(rule: TaskRepeat) -> TaskMaster | None:
    return _live_tasks(rule).order_by("-repeat_date", "-task_id").first()


# ── what a person does ──────────────────────────────────────────────────


def clean_rule(data: Any) -> dict[str, Any]:
    """The rule a client sent, or `RepeatRefused`. The whole rule: what is left out is the default."""
    if not isinstance(data, dict):
        raise RepeatRefused("The body must be an object.", code="invalid")
    frequency = data.get("frequency")
    if frequency not in Frequency.values:
        raise RepeatRefused(
            "frequency must be daily, weekdays, weekly or monthly.", code="invalid_frequency"
        )
    out: dict[str, Any] = {
        "frequency": frequency,
        "weekdays": [],
        "month_day": None,
        "days_before": 0,
    }
    if frequency == Frequency.WEEKLY:
        days = data.get("weekdays")
        if not isinstance(days, list) or not days or not all(_whole(d, 0, 6) for d in days):
            raise RepeatRefused(
                "weekdays must be a list of numbers from 0 (Monday) to 6 (Sunday).",
                code="invalid_weekdays",
            )
        out["weekdays"] = sorted(set(days))
    if frequency == Frequency.MONTHLY:
        if not _whole(data.get("monthDay"), 1, 31):
            raise RepeatRefused("monthDay must be from 1 to 31.", code="invalid_month_day")
        out["month_day"] = data["monthDay"]
    ahead = data.get("daysBefore", 0)
    if not _whole(ahead, 0, 7) or ahead not in DAYS_BEFORE:
        raise RepeatRefused("daysBefore must be 0, 1, 3 or 7.", code="invalid_days_before")
    if ahead and frequency not in (Frequency.WEEKLY, Frequency.MONTHLY):
        raise RepeatRefused(
            "Only a weekly or monthly repeat can be created days before.",
            code="invalid_days_before",
        )
    out["days_before"] = ahead
    return out


def _whole(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def plan_allows(user_id) -> bool:
    """Core and up, as scheduled reports."""
    return schedules.plan_allows(user_id)


def _require_maker(project: ProjectMaster, user: CustomUser) -> None:
    """Only somebody who could make the tasks by hand sets a repeat or takes it on."""
    try:
        permit_create(project, user.id)
    except CreateRefused as refused:
        raise RepeatRefused(
            "Only people on the project can repeat its tasks.", code="not_on_project", status=403
        ) from refused
    if not plan_allows(user.id):
        raise RepeatRefused(
            "Repeating tasks are part of the Core plan and up.", code="plan_required", status=403
        )


def _locked(task_id) -> tuple[ProjectMaster, TaskMaster, TaskRepeat | None]:
    """The task and its rule for a change. The project's row is the lock: changes of its repeats
    come one after the other, so two of them cannot both be the twentieth."""
    project_id = (
        TaskMaster.objects.filter(task_id=task_id).values_list("project_id", flat=True).first()
    )
    project = (
        # `no_key`: a task being written in the project does not wait for it.
        ProjectMaster.objects.select_for_update(of=("self",), no_key=True)
        .filter(project_id=project_id)
        .first()
    )
    task = TaskMaster.objects.filter(task_id=task_id).first()
    if project is None or task is None or task.project_id != project.project_id:
        raise RepeatRefused("Task not found.", code="not_found", status=404)
    rule = of_task(task)
    if rule is not None:
        # After a run that is making this rule's next task, which holds the row.
        rule = TaskRepeat.objects.select_for_update(of=("self",)).get(pk=rule.pk)
        rule = rule if rule.state != State.STOPPED else None
    return project, task, rule


def _require_room(project: ProjectMaster) -> None:
    active = TaskRepeat.objects.filter(project=project, state=State.ACTIVE).count()
    if active >= MAX_ACTIVE_PER_PROJECT:
        raise RepeatRefused(
            f"This project already has {MAX_ACTIVE_PER_PROJECT} active repeats.",
            code="too_many_repeats",
            status=409,
        )


def _changed(project: ProjectMaster, task: TaskMaster, rule: TaskRepeat, now: datetime) -> None:
    rule.ts_changed_at = now
    rule.save()
    transaction.on_commit(lambda: _refresh_lists(project, [task.task_id]))


def _refresh_lists(project: ProjectMaster, task_ids: list) -> None:
    invalidate_project_tasks_cache(project.team_id, project.project_id)
    schedule_list_refresh(project.project_id, task_ids)


@transaction.atomic
def set_rule(task_id, user: CustomUser, data: Any, *, now: datetime | None = None) -> TaskRepeat:
    """Set the task to repeat, or change the repeat it has (a paused one stays paused)."""
    now = now or timezone.now()
    values = clean_rule(data)
    project, task, rule = _locked(task_id)
    if task.is_milestone or task.is_init_task or task.is_deleted:
        raise RepeatRefused("Only a saved task can repeat.", code="cannot_repeat")
    _require_maker(project, user)
    if rule is None:
        _require_room(project)
        rule = TaskRepeat.objects.create(
            project=project, owner=user, time_zone=user_zone(user).key, ts_changed_at=now, **values
        )
        task.repeat = rule
        task.repeat_date = task.due_date or _today(rule, now)
        # Not `save()`: the task is as it was, and nobody has changed it.
        TaskMaster.objects.filter(pk=task.pk).update(repeat=rule, repeat_date=task.repeat_date)
    else:
        for name, value in values.items():
            setattr(rule, name, value)
    if rule.state == State.ACTIVE:
        _schedule(rule, now)
    _changed(project, task, rule, now)
    return rule


@transaction.atomic
def pause(task_id, *, now: datetime | None = None) -> TaskRepeat:
    project, task, rule = _locked(task_id)
    if rule is None:
        raise _no_repeat()
    if rule.state == State.ACTIVE or rule.paused_reason != Reason.MANUAL:
        # Also one that paused itself: a person's own pause does not end with the plan's return.
        rule.state, rule.paused_reason = State.PAUSED, Reason.MANUAL
        rule.next_date = rule.next_run_at = None
        _changed(project, task, rule, now or timezone.now())
    return rule


@transaction.atomic
def resume(task_id, user: CustomUser, *, now: datetime | None = None) -> TaskRepeat:
    """Go on from the next date; what passed meanwhile is not made up. Whoever resumes a repeat
    takes it on: the new tasks are made in their name."""
    now = now or timezone.now()
    project, task, rule = _locked(task_id)
    if rule is None:
        raise _no_repeat()
    if rule.state == State.ACTIVE:
        return rule
    _require_maker(project, user)
    _require_room(project)
    if _open_tasks(rule).count() >= MAX_OPEN_TASKS:
        raise RepeatRefused(
            f"{MAX_OPEN_TASKS} tasks of this repeat are open. Close some of them first.",
            code="too_many_open",
            status=409,
        )
    rule.state, rule.paused_reason, rule.owner = State.ACTIVE, "", user
    _schedule(rule, now)
    _changed(project, task, rule, now)
    return rule


@transaction.atomic
def stop(task_id, *, now: datetime | None = None) -> None:
    """End the repeat. Its tasks stay. Stopping one that has ended is not an error."""
    project, task, rule = _locked(task_id)
    if rule is not None:
        _end(rule)
        _changed(project, task, rule, now or timezone.now())


def _end(rule: TaskRepeat) -> None:
    rule.state, rule.paused_reason = State.STOPPED, ""
    rule.next_date = rule.next_run_at = None


def _no_repeat() -> RepeatRefused:
    return RepeatRefused("This task does not repeat.", code="no_repeat", status=404)


# ── what follows other changes ──────────────────────────────────────────


def stop_for_milestone(task: TaskMaster) -> None:
    """A task that becomes a milestone does not repeat any more."""
    rule = of_task(task)
    if rule is not None:
        TaskRepeat.objects.filter(pk=rule.pk).update(
            state=State.STOPPED,
            paused_reason="",
            next_date=None,
            next_run_at=None,
            ts_changed_at=timezone.now(),
        )


def leave_on_move(task_ids) -> None:
    """Tasks moved to another project leave their repeat, which stays where it was set: it goes on
    from the newest task still there. A rule that files closed tasks elsewhere, or somebody with no
    access to the first project, must not carry it off or end it."""
    TaskMaster.objects.filter(task_id__in=task_ids, repeat__isnull=False).update(
        repeat=None, repeat_date=None
    )


def assignee_left(task_ids) -> None:
    """These tasks lost their assignee because the person left: where one is the newest of an active
    repeat, the next has no assignee either, and the repeat's owner is told."""
    if not enabled():
        return
    ids = set(
        TaskRepeat.objects.filter(tasks__task_id__in=task_ids, state=State.ACTIVE).values_list(
            "pk", flat=True
        )
    )
    for rule in TaskRepeat.objects.filter(pk__in=ids).select_related("owner", "project__owner"):
        newest = _newest(rule)
        # The one who left may be the owner too: then the project's owner has the repeat now.
        if newest is not None and newest.task_id in task_ids and _maker(rule) is not None:
            _tell_owner(rule, "no_assignee", newest)


def hand_over_from(user: CustomUser) -> None:
    """An account that is being deleted: its repeats go to their projects' owners."""
    for rule in TaskRepeat.objects.filter(owner=user).select_related("project"):
        heir = rule.project.owner_id
        rule.owner_id = heir if heir != user.pk else None
        rule.save(update_fields=["owner"])


# ── the run ─────────────────────────────────────────────────────────────


@dataclass
class RepeatSummary:
    due: int = 0
    created: int = 0
    skipped: int = 0
    paused: int = 0
    resumed: int = 0
    failed: int = 0
    deferred: int = 0


class _Gone(Exception):
    """Another run, or a person, was here first."""


@dataclass
class _Slot:
    """The hold on one date of a rule (`create_task(claim=...)`): the rule moves to its next date in
    the transaction that writes the task."""

    rule: TaskRepeat
    day: date
    source: TaskMaster | None = None
    held: TaskRepeat | None = field(default=None, init=False)

    def atomic(self):
        return transaction.atomic()

    def take(self) -> None:
        self.held = (
            TaskRepeat.objects.select_for_update(of=("self",))
            .filter(pk=self.rule.pk, state=State.ACTIVE, next_date=self.day)
            .first()
        )
        if self.held is None:
            raise _Gone

    def done(self, task_id=None, team_id=None) -> None:
        # From the row under the lock: the rule may have been changed since it was read.
        self.held.next_date = date_after(self.held, self.day)
        self.held.next_run_at = made_at(self.held, self.held.next_date)
        self.held.save(update_fields=["next_date", "next_run_at"])
        if task_id is not None and self.source is not None:
            _share_pictures(self.source, task_id)


def _share_pictures(source: TaskMaster, task_id) -> None:
    """The files in `source`'s text are in the copy's text too. A row of its own for each lets who
    can open the new task see them (`media_views`) and keeps the files when the first task is
    purged (`task_files.named_by_other_rows`). The bytes are counted once, with the first."""
    TaskBodyAttachmentFact.objects.bulk_create(
        TaskBodyAttachmentFact(
            task_id=task_id,
            uploader_id=fact.uploader_id,
            body_attachment_url=fact.body_attachment_url.name,
            size_bytes=0,
        )
        for fact in TaskBodyAttachmentFact.objects.filter(task_id=source.task_id)
    )


def run_due(
    now: datetime | None = None, budget_seconds: float = BUDGET_SECONDS, limit: int = 200
) -> RepeatSummary:
    """Make every task whose moment has come, the longest waiting first. What does not fit in the
    budget is due again on the next tick."""
    out = RepeatSummary()
    if not enabled():
        return out
    now = now or timezone.now()
    deadline = time.monotonic() + budget_seconds
    try:
        out.resumed = _resume_for_plan(now, deadline)
    except Exception:  # noqa: BLE001 - never stops the tasks that are due
        log.exception("task repeats: could not resume the ones paused for the plan")
    ids = list(
        TaskRepeat.objects.filter(state=State.ACTIVE, next_run_at__lte=now)
        .order_by("next_run_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )
    out.due = len(ids)
    for index, pk in enumerate(ids):
        if time.monotonic() >= deadline:
            out.deferred = len(ids) - index
            break
        try:
            _run_one(pk, now, deadline, out)
        except Exception:  # noqa: BLE001 - the others still get their turn; this one is due again
            out.failed += 1
            log.exception("task repeat failed repeat=%s", pk)
    return out


def _run_one(pk, now: datetime, deadline: float, out: RepeatSummary) -> None:
    rule = TaskRepeat.objects.select_related("project__owner", "owner").get(pk=pk)
    if rule.state != State.ACTIVE or rule.next_date is None:
        return
    if rule.project.is_deleted:
        TaskRepeat.objects.filter(pk=pk).update(
            state=State.STOPPED, next_date=None, next_run_at=None
        )
        return
    due = _due_dates(rule, now)
    keep = 0 if rule.project.archived_at is not None else MAX_CATCH_UP
    passed_over = due[:-keep] if keep else due
    if passed_over:
        out.skipped += len(passed_over)
        log.info("task repeat skipped repeat=%s dates=%d", pk, len(passed_over))
        _skip_to(rule, passed_over[-1])
    for day in due[len(passed_over) :]:
        if time.monotonic() >= deadline:
            return
        if not _make(rule, day, out):
            return


def _due_dates(rule: TaskRepeat, now: datetime) -> list[date]:
    out = []
    day = rule.next_date
    while made_at(rule, day) <= now:
        out.append(day)
        day = date_after(rule, day)
    return out


def _skip_to(rule: TaskRepeat, last: date) -> None:
    """Leave out the dates up to and with `last`."""
    day = date_after(rule, last)
    TaskRepeat.objects.filter(pk=rule.pk, state=State.ACTIVE, next_date=rule.next_date).update(
        next_date=day, next_run_at=made_at(rule, day)
    )


def _make(rule: TaskRepeat, day: date, out: RepeatSummary) -> bool:
    """The task for `day`. False when the rule is done for now: paused, or taken by somebody."""
    # First, so that what follows is told to somebody who is still on the project.
    permit = _maker(rule)
    if permit is None:
        return _pause_itself(rule, day, Reason.NO_OWNER, out)
    source = _newest(rule)
    if source is None:
        return _pause_itself(rule, day, Reason.NO_TASKS, out)
    if not plan_allows(permit.user_id):
        return _pause_itself(rule, day, Reason.PLAN, out, source)
    if _open_tasks(rule).count() >= MAX_OPEN_TASKS:
        return _pause_itself(rule, day, Reason.TOO_MANY_OPEN, out, source)
    slot = _Slot(rule, day, source)
    try:
        if TaskMaster.objects.filter(repeat=rule, repeat_date=day).exists():
            # Made already; the person may have deleted it since.
            with slot.atomic():
                slot.take()
                slot.done()
            return True
        fields, collaborators, left = _copy(rule, source, day)
        via = {"kind": "repeat", "repeat_id": rule.pk}
        # Automation rules see it as any new task.
        with no_push(), acting_as(rule.owner, via), automation_engine.batch():
            create_task(
                permit, fields, collaborator_ids=collaborators, claim=slot, self_assign=True
            )
    except _Gone:
        return False
    out.created += 1
    if left:
        _tell_owner(rule, "no_assignee", source)
    return True


def _maker(rule: TaskRepeat) -> CreatePermit | None:
    """The permit of who makes the task: the rule's owner, else the project's, who then has it."""
    for person in (rule.owner, rule.project.owner):
        if person is None or not person.is_active or person.is_deleted:
            continue
        try:
            permit = permit_create(rule.project, person.id)
        except CreateRefused:
            continue
        if rule.owner_id != person.pk:
            rule.owner = person
            TaskRepeat.objects.filter(pk=rule.pk).update(owner=person)
            log.info("task repeat handed to the project owner repeat=%s", rule.pk)
        return permit
    return None


def _copy(rule: TaskRepeat, source: TaskMaster, day: date) -> tuple[dict[str, Any], list, bool]:
    """`(fields, collaborator ids, the assignee left)` of the next task: what describes the work,
    and nothing of what happened to `source`."""
    project = rule.project
    assignee = source.assignee
    left = assignee is not None and not (_live(assignee) and may_name_person(project, assignee.pk))
    if left:
        assignee = None
    people = [person.pk for person in ordered_collaborators(source) if _live(person)]
    fields = {
        "title": source.title,
        "content": unticked(source.content),
        # The people an `@` in the text names were told by the first task.
        "mentioned_user_ids": source.mentioned_user_ids,
        "status": "Open",
        "priority": source.priority,
        "priority_code": source.priority_code,
        "effort_level": source.effort_level,
        "effort_level_code": source.effort_level_code,
        "tags": copy.deepcopy(source.tags),
        "links": [link for link in source.links or [] if not _is_pull_request(link)],
        "custom_field_values": _custom_values(source),
        "assignee": assignee,
        "reporter": rule.owner,
        "due_date": day,
        "repeat": rule,
        "repeat_date": day,
        **_place(source).fields(),
    }
    readers = (assignee.pk if assignee else None, rule.owner_id)
    return fields, people_allowed_on(project, people, readers), left


def _live(person: CustomUser) -> bool:
    return person.is_active and not person.is_deleted


def unticked(content: Any) -> Any:
    """A copy of a task text with every check box empty."""
    if isinstance(content, list):
        return [unticked(part) for part in content]
    if not isinstance(content, dict):
        return content
    out = {key: unticked(value) for key, value in content.items()}
    if out.get("type") == "checkListItem" and isinstance(out.get("props"), dict):
        out["props"]["checked"] = False
    return out


def _is_pull_request(link: Any) -> bool:
    url = link.get("url") if isinstance(link, dict) else link
    return isinstance(url, str) and _PULL_REQUEST.match(url.strip()) is not None


def _custom_values(source: TaskMaster) -> dict | None:
    """The project's own fields, but not its dates: they were the last task's."""
    values = source.custom_field_values
    if not values:
        return values
    dates = ProjectCustomField.objects.filter(
        project_id=source.project_id, field_type="date"
    ).values_list("pk", flat=True)
    stale = {str(pk) for pk in dates}
    return {key: value for key, value in values.items() if str(key) not in stale}


def _place(source: TaskMaster) -> TaskPlace:
    """Where `source` is, or outside what is finished: a task under a closed parent or in a closed
    milestone reads as closed from the start (`task_ancestry`)."""
    parent_id = source.parent_task_id
    if parent_id is None and source.milestone_id is None:
        return TaskPlace()
    rows = task_ancestry.project_rows([source.project_id], source.team_id)
    live = {row[0] for row in rows}
    finished = task_ancestry.ancestor_verdicts(rows, only={source.task_id})
    if parent_id in live and source.task_id not in finished:
        return place_task(milestone_id=source.milestone_id, parent_task_id=parent_id)
    milestone = MilestoneMaster.objects.filter(
        milestone_id=source.milestone_id, is_deleted=False
    ).first()
    if milestone is None or milestone.status in CLOSED_STATUSES:
        return TaskPlace()
    return place_task(milestone_id=milestone.milestone_id)


# ── pausing itself, and telling the owner ───────────────────────────────


def _pause_itself(
    rule: TaskRepeat, day: date, reason: str, out: RepeatSummary, source: TaskMaster | None = None
) -> bool:
    # Only while `day` is still its next: another run may have made that task a moment ago.
    paused = TaskRepeat.objects.filter(pk=rule.pk, state=State.ACTIVE, next_date=day).update(
        state=State.PAUSED,
        paused_reason=reason,
        next_date=None,
        next_run_at=None,
        ts_changed_at=timezone.now(),
    )
    if paused:
        out.paused += 1
        log.info("task repeat paused repeat=%s reason=%s", rule.pk, reason)
        last = source or rule.tasks.order_by("-repeat_date", "-task_id").first()
        _refresh_lists(rule.project, [last.task_id] if last else [])
        if reason != Reason.NO_OWNER:  # its owner is not on the project any more
            _tell_owner(rule, reason, last)
    return False


def _resume_for_plan(now: datetime, deadline: float, limit: int = 200) -> int:
    """A repeat that paused because its owner's plan did not include it goes on when it does. Owners
    are asked in no fixed order, so that with many of them each has a turn."""
    waiting = TaskRepeat.objects.filter(
        state=State.PAUSED,
        paused_reason=Reason.PLAN,
        project__is_deleted=False,
        project__archived_at__isnull=True,
    )
    owners = CustomUser.objects.filter(pk__in=waiting.values("owner_id")).order_by("?")
    resumed = 0
    for owner_id in list(owners.values_list("pk", flat=True)[:limit]):
        if time.monotonic() >= deadline:
            break
        if not plan_allows(owner_id):
            continue
        for pk in list(waiting.filter(owner_id=owner_id).values_list("pk", flat=True)):
            resumed += _resume_one(waiting, pk, now)
    return resumed


@transaction.atomic
def _resume_one(waiting, pk, now: datetime) -> int:
    project = (
        ProjectMaster.objects.select_for_update(of=("self",), no_key=True)
        .filter(task_repeats=pk)
        .first()
    )
    # Read under the lock: its owner may have changed the rule a moment ago.
    rule = waiting.select_for_update(of=("self",)).filter(pk=pk).first()
    active = TaskRepeat.objects.filter(project=project, state=State.ACTIVE).count()
    if rule is None or active >= MAX_ACTIVE_PER_PROJECT:
        return 0
    rule.state, rule.paused_reason, rule.ts_changed_at = State.ACTIVE, "", now
    _schedule(rule, now)
    rule.save()
    transaction.on_commit(
        lambda: invalidate_project_tasks_cache(project.team_id, project.project_id)
    )
    return 1


# Read by every app as it is stored; `item_optionals` lets one say it in its own language.
_NOTICES = {
    "en": {
        Reason.TOO_MANY_OPEN: (
            "A repeating task was paused",
            "“{title}” has {count} open tasks, so no new one was created. "
            "Close some of them, then resume it.",
        ),
        Reason.NO_TASKS: (
            "A repeating task was paused",
            "All tasks of “{title}” were deleted or moved, so there is nothing to copy.",
        ),
        Reason.PLAN: (
            "A repeating task was paused",
            "Your plan does not include repeating tasks. “{title}” is kept and goes on when it does.",
        ),
        "no_assignee": (
            "A repeating task has no assignee",
            "The assignee of “{title}” left. New tasks have no assignee until you choose one.",
        ),
    },
    "ja": {
        Reason.TOO_MANY_OPEN: (
            "繰り返しタスクを一時停止しました",
            "「{title}」の未完了タスクが {count} 件あるため、新しいタスクは作成されませんでした。"
            "いくつか完了してから再開してください。",
        ),
        Reason.NO_TASKS: (
            "繰り返しタスクを一時停止しました",
            "「{title}」のタスクがすべて削除または移動されたため、コピー元がありません。",
        ),
        Reason.PLAN: (
            "繰り返しタスクを一時停止しました",
            "現在のプランでは繰り返しタスクを利用できません。「{title}」の設定は残り、"
            "利用できるプランになると再開します。",
        ),
        "no_assignee": (
            "繰り返しタスクの担当者がいません",
            "「{title}」の担当者がいなくなりました。担当者を選ぶまで、新しいタスクは担当者なしで"
            "作成されます。",
        ),
    },
}
NOTICE_KIND = "task_repeat"


def _tell_owner(rule: TaskRepeat, what: str, task: TaskMaster | None) -> None:
    """One Inbox line for the repeat's owner. A failure costs the line, never the run."""
    owner = rule.owner
    if owner is None or not _live(owner):
        return
    try:
        title, line = _NOTICES[report_notices.language_of(owner)][what]
        name = task.title if task is not None else ""
        with transaction.atomic(), no_push():
            report_notices.write_row(
                receiver=owner,
                team_id=rule.project.team_id,
                title=title,
                lines=[line.format(title=name, count=MAX_OPEN_TASKS)],
                item_type=0,
                item_optionals={
                    "kind": NOTICE_KIND,
                    "reason": str(what),
                    "repeat_id": rule.pk,
                    "project_id": rule.project_id,
                    "task_id": task.task_id if task is not None else None,
                    "task_title": name,
                },
                request_status="",
            )
    except Exception:  # noqa: BLE001 - an observer of what is already done
        log.warning("task repeat notice failed repeat=%s", rule.pk, exc_info=True)
