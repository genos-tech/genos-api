"""The card "How this project is managed" on the Project tab (MIP-4099): plain counts of the last
seven days and how many things there are to tidy, and the list behind each number. No model, no
credits, nothing is changed.

  * new      tasks made in the window, split by who made them: an AI app (an API key or a connected
             app, `write_via.RECORDED_KINDS`), a person, or nobody (a repeat, a rule, a command).
  * closed   tasks set to Closed in the window and still Closed.
  * placed   of the new ones, those with a parent or a milestone, or with sub-tasks of their own
             (`project_tidy`: a task with sub-tasks is a place itself).
  * to tidy  what the weekly tidy report would list for this member now (`tidy_check.found`).

Milestones and drafts are not tasks here. Only what the member may read is counted, so every number
is the length of its list.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Q
from django.utils import timezone

from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.label_acl import LabelAccess
from origin.search_engine.agent.tools.base import ToolContext
from origin.services import report_words
from origin.services.schedule_delivery import clean_report
from origin.services.schedule_jobs import tidy_check
from origin.services.schedule_jobs.report_kit import Links, in_order, more
from origin.services.user_time import zone_for_user_id
from origin.services.write_via import RECORDED_KINDS

DAYS = 7
LISTS = ("new", "closed", "placed", "tidy")
AI, PEOPLE, AUTO = "ai", "people", "auto"
#: A list is cut into sections this long (a section of a report holds no more), at most this many
#: for one group; the rest is said in a closing line.
PER_SECTION = 29
SECTIONS_PER_GROUP = 3


@dataclass
class Week:
    #: `{task_id: AI | PEOPLE | AUTO}` of the new tasks, newest first.
    new: dict[int, str]
    closed: list[int]
    placed: set[int]


def _tasks(project_id: int, team_id: str):
    return TaskMaster.objects.filter(
        project_id=project_id,
        team_id=team_id,
        is_deleted=False,
        is_init_task=False,
        is_milestone=False,
    ).exclude(status="Deleted")


def _made_by(metadata: Any, actor_id: Any) -> str:
    via = (metadata or {}).get("via")
    kind = via.get("kind") if isinstance(via, dict) else None
    if kind in RECORDED_KINDS:
        return AI
    return PEOPLE if actor_id is not None and kind in (None, "", "app", "agent") else AUTO


def week(ctx: ToolContext, project_id: int, *, now: datetime) -> Week:
    """The counts of the window. A fixed number of queries."""
    since = now - timedelta(days=DAYS)
    live = _tasks(project_id, ctx.team_id)
    access = LabelAccess(ctx)
    made = list(
        live.filter(ts_created_at__gte=since)
        .order_by("-task_id")
        .values_list("task_id", "parent_task_id", "milestone_id")
    )
    closed_q = Q(
        task_id__in=TaskActivity.objects.filter(
            action_type=TaskActivityActionType.STATUS.value,
            new_value="Closed",
            ts_created_at__gte=since,
            task__project_id=project_id,
        ).values("task_id")
    )
    # Work that was logged already finished has no status change of its own.
    closed_q |= Q(ts_created_at__gte=since, task_id__in=_born_closed(project_id, since))
    closed = list(
        live.filter(closed_q, status="Closed")
        .order_by("-task_id")
        .values_list("task_id", flat=True)
    )
    readable = access.tasks({row[0] for row in made} | set(closed), listing=True)
    made = [row for row in made if row[0] in readable]

    by = {
        task_id: _made_by(metadata, actor_id)
        for task_id, metadata, actor_id in TaskActivity.objects.filter(
            task_id__in=[row[0] for row in made],
            action_type=TaskActivityActionType.CREATED.value,
        ).values_list("task_id", "metadata", "actor_id")
    }
    parents = set(
        live.filter(parent_task_id__in=[row[0] for row in made]).values_list(
            "parent_task_id", flat=True
        )
    )
    return Week(
        new={task_id: by.get(task_id, AUTO) for task_id, _parent, _milestone in made},
        closed=[task_id for task_id in closed if task_id in readable],
        placed={
            task_id
            for task_id, parent, milestone in made
            if parent is not None or milestone is not None or task_id in parents
        },
    )


def _born_closed(project_id: int, since: datetime):
    return TaskActivity.objects.filter(
        action_type=TaskActivityActionType.CREATED.value,
        new_value__status="Closed",
        ts_created_at__gte=since,
        task__project_id=project_id,
    ).values("task_id")


def counts(ctx: ToolContext, project_id: int) -> dict[str, Any]:
    now = timezone.now()
    today = now.astimezone(zone_for_user_id(ctx.user_id)).date()
    seen = week(ctx, project_id, now=now)
    _check, _readable, findings, _answers = tidy_check.found(
        ctx, [project_id], today=today, now=now
    )
    made_by = list(seen.new.values())
    return {
        "days": DAYS,
        "new": {"total": len(made_by), **{who: made_by.count(who) for who in (AI, PEOPLE, AUTO)}},
        "closed": len(seen.closed),
        "placed": len(seen.placed),
        "to_tidy": len(findings),
        # What the member's last weekly report counted, if there was one.
        "before": tidy_check.last_total(ctx, project_id),
    }


def listing(ctx: ToolContext, project_id: int, which: str) -> dict[str, Any]:
    """The list behind one number, as a report body a report card draws."""
    words = report_words.owner(ctx.user_id)
    if which == "tidy":
        # The weekly report itself, made now: the same lines, answers and buttons.
        report = tidy_check.run(ctx, {"project_id": project_id})
        return clean_report(report, words("card_title"), words.locale)

    now = timezone.now()
    today = now.astimezone(zone_for_user_id(ctx.user_id)).date()
    seen = week(ctx, project_id, now=now)
    if which == "closed":
        said = words("card_closed", n=len(seen.closed))
        groups = [("h_card_closed", seen.closed)]
    elif which == "placed":
        said = words("card_placed", n=len(seen.placed), total=len(seen.new))
        groups = [
            ("h_card_no_place", [t for t in seen.new if t not in seen.placed]),
            ("h_card_placed", [t for t in seen.new if t in seen.placed]),
        ]
    else:
        said = words("card_new", n=len(seen.new))
        groups = [
            (f"h_card_{who}", [t for t, by in seen.new.items() if by == who])
            for who in (AI, PEOPLE, AUTO)
        ]

    cap = PER_SECTION * SECTIONS_PER_GROUP
    shown = [task_id for _heading, ids in groups for task_id in ids[:cap]]
    readable = LabelAccess(ctx).tasks(shown, listing=True)
    links = Links(ctx)
    links.preload(tasks=shown)
    sections = []
    for heading, ids in groups:
        items = [
            links.task_item(
                f"{readable[t].display_id} · {readable[t].title or words('untitled')}", t
            )
            for t in ids[:cap]
        ]
        for start in range(0, len(items), PER_SECTION):
            part = in_order(items[start : start + PER_SECTION], today)
            if start + PER_SECTION >= len(items) and len(ids) > cap:
                part.append(more(len(ids) - cap, "tasks", words))
            sections.append({"heading": words(heading) if not start else "", "items": part})
    return clean_report(
        {"title": words("card_title"), "summary": said, "sections": sections},
        words("card_title"),
        words.locale,
    )
