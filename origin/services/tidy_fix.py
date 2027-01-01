"""The buttons of a tidy report (MIP-4100): one press, one fix, with Undo. No model, no credits.

A line asks a question and has two answers. Here are the ones that change something: a status, the
place a task is under, one of two dates, and "the same work". "Keep" changes nothing and is the
report memory's own answer (`report_memory`); "Different" is `tidy_pairs`.

A press carries what the task looked like when the report read it (`project_tidy.stamp`). The task is
read again under its lock, and one that differs, or whose finding is no longer true, is not touched.
Nothing is changed that the person could not change by hand: the same access checks, and the same
writes, so the history, the notices, the rules and the blocked statuses follow as they always do.

Undo is a signed note of what the press changed, handed to the client. It works for the person who
pressed, while the tasks are still as the press left them.

"Mark as the same" is not a merge. The kept task gets the other's open sub-tasks, blockers and pull
requests, both get a comment with the other's link, and the other is Rejected. Between two projects
nothing moves. Where moving is not possible (a second project, a finished kept task, or a waiting
task the person cannot open) and something would be left behind, the two are only linked.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from django.core import signing
from django.db import transaction
from django.db.models import Q

from origin.models.common.user_models import CustomUser
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_delivery_models import TaskDelivery, TaskDeliverySource
from origin.models.task.task_models import TaskComments, TaskDependency, TaskMaster
from origin.search_engine.agent.label_acl import LabelAccess
from origin.search_engine.agent.tools.base import ToolContext
from origin.services import project_tidy, report_words, task_ancestry
from origin.services.archive import archived_task_response
from origin.services.milestone_manage import update_milestone
from origin.services.milestone_service import sync_backing_task
from origin.services.task_blocking import _has_open_blocker
from origin.services.task_cache import invalidate_for_task
from origin.services.task_comment_manage import soft_delete_comment
from origin.services.task_delivery import record_delivery, remove_delivery
from origin.services.task_dependency_loops import path_along_blocks
from origin.services.task_milestone_move import milestone_move_error, move_task_to_milestone
from origin.services.task_reparent import (
    collect_descendant_task_ids,
    move_task_to_parent,
    parent_move_error,
)
from origin.services.task_status_reason import ReasonReferences, post_comment_line
from origin.services.task_status_values import FINISHED_STATUSES
from origin.views.utils.scope_guards import can_access_task, is_project_member

UNDO_SALT = "origin.tidy-fix.undo"
UNDO_MAX_AGE = 7 * 24 * 60 * 60

_STATUS_ROWS = (TaskActivityActionType.STATUS, TaskActivityActionType.CUSTOM_STATUS)
_PARENT = TaskActivityActionType.PARENT
_DATE_ROWS = (TaskActivityActionType.DUE_DATE, TaskActivityActionType.START_DATE)
#: The places a search for one lists at most.
MOST_PLACES = 30

#: The answers that set a status (`_status_wanted`).
_STATUS_FIXES = (
    "under_finished",
    "nothing_blocks",
    "still_waits",
    "all_done",
    "quiet",
    "still_needed",
)


class Refused(Exception):
    """Nothing was changed. `code` is for the client: `not_found`, `changed`, `archived`,
    `view_only`, `members_only`."""

    def __init__(self, code: str, http: int = 409):
        super().__init__(code)
        self.code = code
        self.http = http


def _changed() -> Refused:
    return Refused("changed")


def _open_to(user_id: Any, *task_ids: int) -> None:
    """The person may edit each of these tasks now: the guards of a change by hand."""
    for task_id in task_ids:
        if not can_access_task(task_id, user_id):
            raise Refused("not_found", 404)
        if res := archived_task_response(task_id, user_id):
            raise Refused("archived" if res.status_code == 409 else "view_only", res.status_code)


def _read(task_id: int, seen: str | None = None) -> project_tidy.Row:
    """The task as it is now, locked to the end of the transaction. With `seen`, only as the
    report saw it."""
    row = project_tidy.read_row(task_id, lock=True)
    if row is None or (seen is not None and project_tidy.stamp(row) != seen):
        raise _changed()
    return row


def _may_write(user_id: Any, task_id: int) -> bool:
    try:
        _open_to(user_id, task_id)
    except Refused:
        return False
    return True


def _last_change(task_id: int, *actions: str) -> int:
    """The newest history row of these kinds, 0 without one. Undo compares it with what the press
    left: a later change by hand, also one that ends in the same value, moves it on."""
    return (
        TaskActivity.objects.filter(task_id=task_id, action_type__in=actions)
        .order_by("-activity_id")
        .values_list("activity_id", flat=True)
        .first()
        or 0
    )


def _verdicts(rows: list[project_tidy.Row], team_id: Any) -> dict[int, task_ancestry.Verdict]:
    tree = task_ancestry.project_rows({r.project_id for r in rows}, team_id, own_team_only=True)
    return task_ancestry.ancestor_verdicts(tree, only={r.task_id for r in rows})


def _token(user_id: Any, **note: Any) -> str:
    return signing.dumps({"u": str(user_id), **note}, salt=UNDO_SALT, compress=True)


def _set_status(task_id: int, status: str, custom_status_id: int | None, user_id: Any) -> None:
    """One status, written as a change by hand is: a milestone's on the milestone, which its row
    mirrors. The save drops a custom status that does not fit (`drop_stale_custom_status`)."""
    task = TaskMaster.objects.get(task_id=task_id)
    milestone = (
        MilestoneMaster.objects.filter(task_id=task_id, is_deleted=False).first()
        if task.is_milestone
        else None
    )
    if milestone is not None:
        if not is_project_member(milestone.project_id, user_id):
            raise Refused("members_only", 403)
        milestone.status = status
        milestone.custom_status_id = custom_status_id
        milestone.save()
        sync_backing_task(milestone)
        task.refresh_from_db()
    else:
        task.status = status
        task.custom_status_id = custom_status_id
        task.save(update_fields=["status", "custom_status", "ts_updated_at"])
    invalidate_for_task(task)


def _status_wanted(code: str, row: project_tidy.Row, team_id: Any) -> str | None:
    """The status this fix sets on the task as it is now, or None when its line is no longer
    true."""
    verdict = _verdicts([row], team_id).get(row.task_id)
    if row.status in FINISHED_STATUSES:
        return None
    if code == "under_finished":
        # Done, whatever became of what is above: nothing is rejected because its parent was.
        return "Closed" if verdict and verdict.status != "Deleted" else None
    if verdict is not None:
        return None
    if code == "still_needed":
        quiet = row.status in ("Open", "Pending") and not row.is_milestone
        return "Rejected" if quiet else None
    if code == "nothing_blocks":
        held = row.status == "Blocked" and not _has_open_blocker(row.task_id, team_id)
        return "Open" if held else None
    if code == "still_waits":
        return (
            "Blocked" if row.status == "Open" and _has_open_blocker(row.task_id, team_id) else None
        )
    if code == "quiet":
        return "Open" if row.status == "WIP" else None
    below = Q(parent_task_id=row.task_id)
    if row.is_milestone and row.milestone_id:
        below |= Q(milestone_id=row.milestone_id, is_milestone=False)
    statuses = set(
        TaskMaster.objects.filter(below, is_deleted=False, is_init_task=False)
        .exclude(task_id=row.task_id)
        .exclude(status__in=("Rejected", "Deleted"))
        .values_list("status", flat=True)
    )
    return "Closed" if statuses == {"Closed"} else None


def apply_fix(
    user_id: Any,
    task_id: int,
    *,
    code: str,
    seen: str,
    to: str | None = None,
    parent_id: int | None = None,
) -> dict[str, Any]:
    """One line's answer that sets a status or a place. Returns what the task is now, and the
    Undo. `parent_id` is where the task goes (0: under nothing)."""
    _open_to(user_id, task_id)
    with transaction.atomic():
        row = _read(task_id, seen)
        task = TaskMaster.objects.get(task_id=task_id)
        team_id = task.team_id
        if code == "no_place" or (code == "under_finished" and parent_id is not None):
            was = (row.parent_task_id, row.milestone_id)
            _move(user_id, task, row, code, parent_id)
            n = _last_change(task_id, _PARENT)
            return {"undo": _token(user_id, k="move", t=task_id, to=parent_id, was=was, n=n)}
        if code not in _STATUS_FIXES:
            raise _changed()
        want = _status_wanted(code, row, team_id)
        if want is None or to != want:
            raise _changed()
        custom = task.custom_status_id
        _set_status(task_id, want, None, user_id)
        n = _last_change(task_id, *_STATUS_ROWS)
    return {
        "status": want,
        "undo": _token(user_id, k="status", t=task_id, old=row.status, custom=custom, to=want, n=n),
    }


def _move(
    user_id: Any, task: TaskMaster, row: project_tidy.Row, code: str, parent_id: int | None
) -> None:
    """Put the task of a line somewhere else: under a task or a milestone's own row, or, for one
    under a finished parent, under nothing (0)."""
    if parent_id is None or row.is_milestone or row.status in FINISHED_STATUSES:
        raise _changed()
    finished_above = row.task_id in _verdicts([row], task.team_id)
    if code == "no_place":
        if not parent_id or row.parent_task_id or row.milestone_id:
            raise _changed()
    elif not finished_above:
        raise _changed()
    if parent_id == 0:
        move_task_to_parent(task, None)
        # A task filed in a milestone with no parent edge keeps the milestone: take that too.
        move_task_to_milestone(task, None)
        invalidate_for_task(task)
        return
    _open_to(user_id, parent_id)
    parent = project_tidy.read_row(parent_id)
    if parent is None or parent.status in FINISHED_STATUSES:
        raise _changed()
    if parent_id in _open_ends(blocked_task_id=task.task_id):
        raise _changed()
    if parent_id in _verdicts([parent], task.team_id) or parent_move_error(
        task, parent_id, task.team_id
    ):
        raise _changed()
    move_task_to_parent(task, parent_id)
    invalidate_for_task(task)


def places(user_id: Any, task_id: int, query: str = "") -> dict[str, Any]:
    """Where "Move it" can put this task: the open milestones and tasks of its project that
    `_move` would take, milestones first, then the tasks last worked on."""
    _open_to(user_id, task_id)
    task = TaskMaster.objects.get(task_id=task_id)
    if task.is_milestone or not task.project_id:
        return {"places": [], "more": False}
    tree = task_ancestry.project_rows([task.project_id], task.team_id, own_team_only=True)
    closed = set(task_ancestry.ancestor_verdicts(tree))
    # Never itself, nothing under it, nothing it waits for, and not where it is now.
    closed |= {task_id, task.parent_task_id, *collect_descendant_task_ids(task_id)}
    closed |= set(_open_ends(blocked_task_id=task_id))
    found = (
        TaskMaster.objects.filter(
            project_id=task.project_id,
            team_id=task.team_id,
            is_deleted=False,
            is_init_task=False,
        )
        .exclude(status__in=(*FINISHED_STATUSES, "Deleted"))
        .exclude(task_id__in=closed - {None})
    )
    if query := query.strip()[:80]:
        match = Q(title__icontains=query)
        number = query.rsplit("-", 1)[-1].lstrip("#")
        if number.isdecimal() and len(number) < 10:
            match |= Q(project_task_number=int(number))
        found = found.filter(match)
    ids = list(
        found.order_by("-is_milestone", "-ts_updated_at", "-task_id").values_list(
            "task_id", flat=True
        )[: MOST_PLACES + 1]
    )
    ctx = ToolContext(team_id=str(task.team_id), user_id=str(user_id))
    readable = LabelAccess(ctx).tasks(ids[:MOST_PLACES], listing=True)
    return {
        "places": [
            {
                "task_id": i,
                "display_id": readable[i].display_id,
                "title": readable[i].title or "",
                "milestone": bool(readable[i].is_milestone),
            }
            for i in ids[:MOST_PLACES]
            if i in readable
        ],
        # Counted before the read filter: told to members only, who may read all of them.
        "more": len(ids) > MOST_PLACES and is_project_member(task.project_id, user_id),
    }


# --- dates -----------------------------------------------------------------------------------


def _date_answers(
    code: str, row: project_tidy.Row, team_id: Any, user_id: Any
) -> dict[tuple[int, str], set[date]]:
    """`{(task, field): the days a button may name for it}` of the two dates a line asks about, as
    they are now; empty when the two no longer contradict each other."""
    if row.due_date is None or row.status in FINISHED_STATUSES or _verdicts([row], team_id):
        return {}
    me = row.task_id
    if code == "due_before_start":
        if not row.start_date or row.start_date <= row.due_date:
            return {}
        return {(me, "start_date"): {row.due_date}, (me, "due_date"): {row.start_date}}
    if code == "due_after_milestone":
        backing = (
            MilestoneMaster.objects.filter(milestone_id=row.milestone_id, is_deleted=False)
            .values_list("task_id", flat=True)
            .first()
            if row.milestone_id and not row.is_milestone
            else None
        )
        end = project_tidy.read_row(backing) if backing else None
        if end is None or end.due_date is None or end.due_date >= row.due_date:
            return {}
        return {(me, "due_date"): {end.due_date}, (end.task_id, "due_date"): {row.due_date}}
    if code != "due_before_blocker":
        return {}
    # Only blockers the person may open: an answer must not tell a hidden one's date.
    ends = (i for i in _open_ends(blocked_task_id=me) if can_access_task(i, user_id))
    late = [
        b
        for b in (project_tidy.read_row(i) for i in ends)
        if b is not None and b.due_date is not None and b.due_date > row.due_date
    ]
    if not late:
        return {}
    answers = {(b.task_id, "due_date"): {row.due_date} for b in late}
    answers[(me, "due_date")] = {b.due_date for b in late}
    return answers


def _set_date(task_id: int, name: str, value: date | None, user_id: Any) -> None:
    """One date, written as a change by hand is: a milestone's on the milestone, which its row
    mirrors."""
    task = TaskMaster.objects.get(task_id=task_id)
    milestone = (
        MilestoneMaster.objects.filter(task_id=task_id, is_deleted=False).first()
        if task.is_milestone
        else None
    )
    if milestone is not None:
        if not is_project_member(milestone.project_id, user_id):
            raise Refused("members_only", 403)
        update_milestone(milestone, fields={}, **{name: value})
        task.refresh_from_db()
    else:
        setattr(task, name, value)
        task.save(update_fields=[name, "ts_updated_at"])
    invalidate_for_task(task)


def move_date(
    user_id: Any,
    task_id: int,
    *,
    code: str,
    seen: str,
    target_id: int,
    name: str,
    to: date,
    picked: bool,
    was: date | None = None,
) -> dict[str, Any]:
    """One of a line's two date answers: `name` of `target_id` becomes `to`. Without `picked`
    the day is the one the button named, which must still be the other end's; `still` says that
    the two dates do not fit even after it. `was` is what the report showed for a picked day's
    date: one that somebody has changed since is not written over."""
    _open_to(user_id, task_id)
    if target_id != task_id:
        _open_to(user_id, target_id)
    with transaction.atomic():
        row = _read(task_id, seen)
        team_id = TaskMaster.objects.values_list("team_id", flat=True).get(task_id=task_id)
        answers = _date_answers(code, row, team_id, user_id)
        if (target_id, name) not in answers or (
            not picked and to not in answers[(target_id, name)]
        ):
            raise _changed()
        target = _read(target_id)
        old = getattr(target, name)
        if picked and was is not None and old != was:
            raise _changed()
        _set_date(target_id, name, to, user_id)
        n = _last_change(target_id, *_DATE_ROWS)
        now = project_tidy.read_row(task_id)
        still = bool(_date_answers(code, now, team_id, user_id))
    note = {"k": "date", "t": task_id, "w": target_id, "f": name, "n": n}
    return {
        "date": to.isoformat(),
        "still": still,
        "undo": _token(user_id, old=old and old.isoformat(), new=to.isoformat(), **note),
    }


# --- mark as the same ------------------------------------------------------------------------


@dataclass
class _Plan:
    drop: project_tidy.Row
    keep: project_tidy.Row
    team_id: Any
    mode: str = "mark"
    #: Why only a link: `other_project`, `kept_finished`, `hidden_waiting` or `would_loop`.
    why: str = ""
    subtasks: list[int] = field(default_factory=list)
    #: Open tasks that wait for the dropped one, and what it waits for.
    waiting: list[int] = field(default_factory=list)
    blockers: list[int] = field(default_factory=list)
    deliveries: list[TaskDelivery] = field(default_factory=list)
    #: Across projects: the tasks that stop waiting once the dropped one is rejected.
    freed: list[int] = field(default_factory=list)


def _open_ends(**filters: Any) -> list[int]:
    end = "blocked_task" if "blocker_task_id" in filters else "blocker_task"
    return list(
        TaskDependency.objects.filter(**filters, **{f"{end}__is_deleted": False})
        .exclude(**{f"{end}__status__in": FINISHED_STATUSES})
        .values_list(f"{end}_id", flat=True)
    )


def _addable(team_id: Any, blocker: int, blocked: int) -> bool:
    """A new "blocker blocks blocked" that says something new and closes no loop."""
    if blocker == blocked:
        return False
    if TaskDependency.objects.filter(
        Q(blocker_task_id=blocker, blocked_task_id=blocked)
        | Q(blocker_task_id=blocked, blocked_task_id=blocker)
    ).exists():
        return False
    return not path_along_blocks(team_id, blocked, blocker)


def _plan(user_id: Any, drop: project_tidy.Row, keep: project_tidy.Row) -> _Plan:
    teams = dict(
        TaskMaster.objects.filter(task_id__in=[drop.task_id, keep.task_id]).values_list(
            "task_id", "team_id"
        )
    )
    team_id = teams[drop.task_id]
    if teams[keep.task_id] != team_id:
        raise Refused("not_found", 404)
    verdicts = _verdicts([drop, keep], team_id)
    kept_as = verdicts[keep.task_id].status if keep.task_id in verdicts else keep.status
    if drop.task_id in verdicts or drop.status in FINISHED_STATUSES:
        raise _changed()
    if drop.is_milestone or keep.is_milestone or kept_as in ("Rejected", "Deleted"):
        raise _changed()
    # One under the other is a task and its step, not two copies.
    if keep.task_id in task_ancestry.descendant_ids(
        drop.task_id, drop.project_id
    ) or drop.task_id in task_ancestry.descendant_ids(keep.task_id, keep.project_id):
        raise _changed()

    plan = _Plan(drop, keep, team_id)
    finished = kept_as in FINISHED_STATUSES
    elsewhere = drop.project_id != keep.project_id
    subtasks = list(
        TaskMaster.objects.filter(parent_task_id=drop.task_id, is_deleted=False, is_init_task=False)
        .exclude(status__in=FINISHED_STATUSES)
        .values_list("task_id", "project_id")
    )
    if subtasks and (finished or elsewhere or any(p != keep.project_id for _t, p in subtasks)):
        plan.mode, plan.why = "link_only", "other_project" if elsewhere else "kept_finished"
        return plan
    if elsewhere:
        # Only the link and the rejection: what waits for the dropped one is set free.
        plan.freed = [t for t in _open_ends(blocker_task_id=drop.task_id) if t != keep.task_id]
        return plan
    # A finished task blocks nothing and waits for nothing.
    waiting = [] if finished else _open_ends(blocker_task_id=drop.task_id)
    blockers = [] if finished else _open_ends(blocked_task_id=drop.task_id)
    waiting = [t for t in waiting if t != keep.task_id]
    blockers = [t for t in blockers if t != keep.task_id]
    moved = [task_id for task_id, _project in subtasks]
    # Every task that gets a new link or a new parent: the guards of a change by hand.
    if not all(_may_write(user_id, t) for t in (*moved, *waiting, *blockers)):
        plan.mode, plan.why = "link_only", "hidden_waiting"
        return plan
    parents = project_tidy.parent_links(
        task_ancestry.project_rows([keep.project_id], team_id, own_team_only=True)
    )

    def above(high: int, low: int) -> bool:
        return project_tidy.is_above(high, low, parents)

    # A sub-task must never wait for the task it would hang under, nor for one above it.
    under = [t for m in moved for t in (m, *collect_descendant_task_ids(m))]
    if under and any(
        blocker == keep.task_id or above(blocker, keep.task_id)
        for blocker in TaskDependency.objects.filter(
            blocked_task_id__in=under, blocker_task__is_deleted=False
        ).values_list("blocker_task_id", flat=True)
    ):
        plan.mode, plan.why = "link_only", "would_loop"
        return plan
    plan.subtasks = moved
    plan.waiting = [
        t for t in waiting if not above(keep.task_id, t) and _addable(team_id, keep.task_id, t)
    ]
    plan.blockers = [
        t for t in blockers if not above(t, keep.task_id) and _addable(team_id, t, keep.task_id)
    ]
    # Never a branch or PR the kept task has already: recording it would change that row, and
    # Undo removes rows, it does not put old values back.
    held = TaskDelivery.objects.filter(task_id=keep.task_id)
    branches = {(d.repo_owner, d.repo_name, d.branch) for d in held if d.branch}
    pulls = {d.pr_url for d in held if d.pr_url}
    plan.deliveries = [
        d
        for d in TaskDelivery.objects.filter(task_id=drop.task_id).order_by("pk")
        if (d.repo_owner, d.repo_name, d.branch) not in branches and d.pr_url not in pulls
    ]
    return plan


def _pair(
    user_id: Any, drop_id: int, keep_id: int, seen: str, other_seen: str
) -> tuple[project_tidy.Row, project_tidy.Row]:
    if drop_id == keep_id:
        raise Refused("not_found", 404)
    _open_to(user_id, drop_id, keep_id)
    # Locked in one order, so that two presses on one pair take turns.
    stamps = {drop_id: seen, keep_id: other_seen}
    rows = {task_id: _read(task_id, stamps[task_id]) for task_id in sorted(stamps)}
    return rows[drop_id], rows[keep_id]


def preview_same(
    user_id: Any, drop_id: int, keep_id: int, *, seen: str, other_seen: str
) -> dict[str, Any]:
    """What "mark as the same" would do, for the person to read before the press."""
    with transaction.atomic():
        drop, keep = _pair(user_id, drop_id, keep_id, seen, other_seen)
        plan = _plan(user_id, drop, keep)
    ids = [drop_id, keep_id]
    tasks = {
        t.task_id: t for t in TaskMaster.objects.filter(task_id__in=ids).select_related("project")
    }
    names = dict(
        CustomUser.objects.filter(id__in=[drop.assignee_id, keep.assignee_id]).values_list(
            "id", "username"
        )
    )

    def about(row: project_tidy.Row) -> dict[str, Any]:
        mine = str(row.assignee_id or user_id) == str(user_id)
        return {
            "task_id": row.task_id,
            "display_id": tasks[row.task_id].display_id,
            "title": row.title or "",
            "status": row.status,
            "owner": "" if mine else names.get(row.assignee_id) or "",
            "comments": TaskComments.objects.filter(task_id=row.task_id, is_deleted=False).count(),
            "sub_tasks": TaskMaster.objects.filter(
                parent_task_id=row.task_id, is_deleted=False, is_init_task=False
            )
            .exclude(status="Deleted")
            .count(),
        }

    return {
        "mode": plan.mode,
        "why": plan.why,
        "keep": about(keep),
        "drop": about(drop),
        "sub_tasks": len(plan.subtasks),
        "waiting": len(plan.waiting),
        "blockers": len(plan.blockers),
        "pull_requests": len(plan.deliveries),
        "freed": len(plan.freed),
    }


def mark_same(
    user_id: Any, drop_id: int, keep_id: int, *, seen: str, other_seen: str
) -> dict[str, Any]:
    """`drop` and `keep` are the same work: keep one. Returns what was done, and the Undo."""
    with transaction.atomic():
        drop, keep = _pair(user_id, drop_id, keep_id, seen, other_seen)
        plan = _plan(user_id, drop, keep)
        words = report_words.owner(user_id)
        references = ReasonReferences(team_id=plan.team_id, user_id=user_id)
        custom = TaskMaster.objects.values_list("custom_status_id", flat=True).get(task_id=drop_id)
        display = {
            t.task_id: t.display_id
            for t in TaskMaster.objects.filter(task_id__in=[drop_id, keep_id]).select_related(
                "project"
            )
        }

        # These can change status by themselves as links come and go (`task_blocking`).
        watched = [] if plan.mode == "link_only" else [keep_id, *plan.waiting, *plan.freed]
        before = {
            task_id: (status, custom_id)
            for task_id, status, custom_id in TaskMaster.objects.filter(
                task_id__in=watched
            ).values_list("task_id", "status", "custom_status_id")
        }
        # What waits moves first: rejecting first would set the waiting tasks free.
        for task_id in plan.subtasks:
            child = TaskMaster.objects.get(task_id=task_id)
            if parent_move_error(child, keep_id, plan.team_id):
                raise _changed()
            move_task_to_parent(child, keep_id)
        edges = [(keep_id, t) for t in plan.waiting] + [(t, keep_id) for t in plan.blockers]
        dependencies = [
            TaskDependency.objects.create(
                blocker_task_id=blocker,
                blocked_task_id=blocked,
                team_id=plan.team_id,
                created_by_id=user_id,
            ).pk
            for blocker, blocked in edges
            if _addable(plan.team_id, blocker, blocked)
        ]
        kept_task = TaskMaster.objects.get(task_id=keep_id)
        deliveries = []
        for row in plan.deliveries:
            linked, outcome = record_delivery(
                task=kept_task,
                owner=row.repo_owner,
                repo=row.repo_name,
                branch=row.branch,
                pr_number=row.pr_number,
                pr_title=row.pr_title,
                state=row.state,
                merged_at=row.merged_at,
                source=TaskDeliverySource.MANUAL,
                created_by_id=user_id,
            )
            if outcome == "created":
                deliveries.append(linked.pk)

        linked_only = plan.mode == "link_only"
        comments = []
        for task_id, other_id, key in (
            (keep_id, drop_id, "tidy_mark_linked" if linked_only else "tidy_mark_kept"),
            (drop_id, keep_id, "tidy_mark_linked" if linked_only else "tidy_mark_rejected"),
        ):
            comment = post_comment_line(
                task_id=task_id,
                actor_id=user_id,
                line=words(key, other=f"#{display[other_id].lstrip('#')}"),
                references=references,
            )
            comments.append([task_id, comment.comment_id])
        if not linked_only:
            _set_status(drop_id, "Rejected", None, user_id)
            invalidate_for_task(kept_task)
        after = dict(
            TaskMaster.objects.filter(task_id__in=watched).values_list("task_id", "status")
        )
        was = [
            [task_id, status, custom_id, _last_change(task_id, *_STATUS_ROWS)]
            for task_id, (status, custom_id) in before.items()
            if after.get(task_id) != status
        ]
        n = _last_change(drop_id, *_STATUS_ROWS)
    return {
        "mode": plan.mode,
        "undo": _token(
            user_id,
            k="same",
            t=drop_id,
            keep=keep_id,
            mode=plan.mode,
            old=drop.status,
            custom=custom,
            moved=plan.subtasks,
            deps=dependencies,
            prs=deliveries,
            comments=comments,
            was=was,
            n=n,
        ),
    }


# --- undo ------------------------------------------------------------------------------------


def undo(user_id: Any, token: str) -> dict[str, Any]:
    """Put back what one press changed. Refused, with nothing changed, once the task has moved on
    or for anyone but the person who pressed."""
    try:
        note = signing.loads(token, salt=UNDO_SALT, max_age=UNDO_MAX_AGE)
    except signing.BadSignature as exc:
        raise Refused("not_found", 404) from exc
    if not isinstance(note, dict) or note.get("u") != str(user_id):
        raise Refused("not_found", 404)
    task_id = note["t"]
    second = note["keep"] if note["k"] == "same" else note.get("w", task_id)
    _open_to(user_id, *dict.fromkeys((task_id, second)))
    with transaction.atomic():
        row = _read(task_id)
        if note["k"] == "status":
            if row.status != note["to"] or _last_change(task_id, *_STATUS_ROWS) != note["n"]:
                raise _changed()
            _set_status(task_id, note["old"], note["custom"], user_id)
        elif note["k"] == "move":
            _unmove(task_id, row, note)
        elif note["k"] == "date":
            target = _read(note["w"])
            now = getattr(target, note["f"])
            if (now and now.isoformat()) != note["new"] or _last_change(
                note["w"], *_DATE_ROWS
            ) != note["n"]:
                raise _changed()
            old = date.fromisoformat(note["old"]) if note["old"] else None
            _set_date(note["w"], note["f"], old, user_id)
        elif note["k"] == "parent":  # an Undo handed out before "move"
            if row.parent_task_id != note["to"] or _last_change(task_id, _PARENT) != note["n"]:
                raise _changed()
            task = TaskMaster.objects.get(task_id=task_id)
            move_task_to_parent(task, None)
            invalidate_for_task(task)
        else:
            _unmark(user_id, row, note)
    # What the tasks look like now, so that the line's button can be pressed again.
    ids = dict.fromkeys((task_id, second))
    return {"seen": {str(i): project_tidy.stamp(project_tidy.read_row(i)) for i in ids}}


def _unmove(task_id: int, row: project_tidy.Row, note: dict[str, Any]) -> None:
    """Back under what the task was under, while it is still where the press put it."""
    if (row.parent_task_id or 0) != note["to"] or _last_change(task_id, _PARENT) != note["n"]:
        raise _changed()
    parent_id, milestone_id = note["was"]
    task = TaskMaster.objects.get(task_id=task_id)
    if parent_id is not None and parent_move_error(task, parent_id, task.team_id):
        raise _changed()
    back_in = milestone_id if parent_id is None else None
    # The milestone may be gone, or in another project by now.
    if back_in is not None and milestone_move_error(task, back_in, task.team_id):
        raise _changed()
    move_task_to_parent(task, parent_id)
    if back_in is not None:
        move_task_to_milestone(task, back_in)
    invalidate_for_task(task)


def _unmark(user_id: Any, drop: project_tidy.Row, note: dict[str, Any]) -> None:
    keep_id = note["keep"]
    # Each link's two ends are written to: the guards again, a week may have passed.
    for ends in TaskDependency.objects.filter(pk__in=note["deps"]).values_list(
        "blocker_task_id", "blocked_task_id"
    ):
        _open_to(user_id, *ends)
    # Of the tasks whose status the press moved, those nobody has touched since.
    untouched = [
        (task_id, status, custom_id)
        for task_id, status, custom_id, n in note["was"]
        if _last_change(task_id, *_STATUS_ROWS) == n
    ]
    if note["mode"] == "mark":
        if drop.status != "Rejected" or _last_change(drop.task_id, *_STATUS_ROWS) != note["n"]:
            raise _changed()
        # Open again before the copies go, so nothing that waits is free in between.
        _set_status(drop.task_id, note["old"], note["custom"], user_id)
    # Only what is still where the press put it: a later change by hand stays.
    for child in TaskMaster.objects.filter(
        task_id__in=note["moved"], parent_task_id=keep_id, is_deleted=False
    ):
        if not parent_move_error(child, drop.task_id, child.team_id):
            move_task_to_parent(child, drop.task_id)
    for edge in TaskDependency.objects.filter(pk__in=note["deps"]):
        edge.delete()
    for task_id, status, custom_id in untouched:
        _open_to(user_id, task_id)
        _set_status(task_id, status, custom_id, user_id)
    user = CustomUser.objects.get(id=user_id)
    for row in TaskDelivery.objects.filter(
        pk__in=note["prs"], task_id=keep_id, source=TaskDeliverySource.MANUAL
    ):
        remove_delivery(row=row, removed_by=user)
    for task_id, comment_id in note["comments"]:
        comment = TaskComments.objects.filter(
            task_id=task_id, comment_id=comment_id, sender_id=user_id, is_deleted=False
        ).first()
        if comment is not None:
            soft_delete_comment(comment, index_after_commit=True)
