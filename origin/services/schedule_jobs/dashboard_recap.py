"""The page that looks back over a calendar quarter (MIP-661): "My progress" and a project.

What was finished, biggest things first: milestones, then large tasks (effort High or Extensive),
and only then how many tasks in all, because a one-line fix counts there like a week of work. Then
the weeks, the large tasks by name, the projects (a personal page), and what was due in the quarter
and is not finished. No comparison of people: a project's page names nobody.

Every number is `task_closes`' rule: a finished task counts once, for its assignee. The audience
rule is `ai_dashboard`'s (MIP-2354): the page counts only the projects given to it (those every
reader is on), a task is named only when `visible_tasks` lets every reader open it, a milestone
only when `dashboard_links.paths_for` does.

The number of queries does not grow with the number of tasks, projects or finished milestones
(checking who may open a milestone costs a few per milestone NAMED, at most `MAX_NAMED`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import BooleanField, Case, Count, F, Q, Value, When
from django.db.models.functions import TruncWeek

from origin.models.project.prj_models import ProjectMaster
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.task_closes import CLOSE_Q, MILESTONE_CLOSE_Q
from origin.services import dashboard_links
from origin.services.milestone_rollup import MilestoneShare, milestone_shares
from origin.services.schedule_jobs import dashboard_blocks
from origin.services.schedule_jobs.quarter import Quarter
from origin.services.schedule_jobs.report_kit import plain
from origin.services.task_status_values import FINISHED_STATUSES

LARGE_EFFORTS = ("Extensive", "High")  # the biggest first
# How a task says an AI app filed it (`metadata.via.kind` of its first activity row).
_AI_KINDS = ("api_key", "oauth", "agent")
MAX_NAMED = 20
MAX_PROJECTS = 12


def _in_quarter(q: Quarter) -> Q:
    return Q(ts_created_at__gte=q.since, ts_created_at__lt=q.until)


def _in_both(q: Quarter) -> Q:
    return _in_quarter(q) | Q(ts_created_at__gte=q.before_since, ts_created_at__lt=q.before_until)


def _flag(condition: Q) -> Case:
    return Case(
        When(condition, then=Value(True)), default=Value(False), output_field=BooleanField()
    )


class _Closes:
    """The finished tasks of the quarter and of the one before, counted in one query."""

    def __init__(self, closes, q: Quarter, zone: ZoneInfo) -> None:
        self.total = self.large = self.before_total = self.before_large = self.no_effort = 0
        self.by_project: Counter = Counter()
        self.large_by_project: Counter = Counter()
        self.weeks: dict[date, list[int]] = {}
        day = q.first
        end = q.first + timedelta(days=q.days)
        while day < end:
            self.weeks.setdefault(self._week(day, q), [0, 0])
            day += timedelta(days=1)
        rows = (
            closes.filter(_in_both(q))
            .annotate(
                now=_flag(_in_quarter(q)),
                large=_flag(Q(task__effort_level__in=LARGE_EFFORTS)),
                unset=_flag(Q(task__effort_level__isnull=True) | Q(task__effort_level="")),
                week=TruncWeek("ts_created_at", tzinfo=zone),
                in_project=F("task__project_id"),
            )
            .values_list("now", "large", "unset", "week", "in_project")
            .annotate(n=Count("activity_id"))
            .order_by()
        )
        for now, large, unset, week, project_id, n in rows:
            if not now:
                self.before_total += n
                self.before_large += n if large else 0
                continue
            self.total += n
            self.by_project[project_id] += n
            self.no_effort += n if unset else 0
            column = self.weeks[self._week(week.date(), q)]
            column[1 - large] += n
            if large:
                self.large += n
                self.large_by_project[project_id] += n

    @staticmethod
    def _week(day: date, q: Quarter) -> date:
        """The Monday of its week; the first column starts with the quarter."""
        return max(day - timedelta(days=day.weekday()), q.first)


class _Milestones:
    """The milestones finished in the quarter and before it, and those due in it that are not."""

    def __init__(self, q: Quarter, project_ids: set[int], team_id: Any, user_id: Any) -> None:
        closed_at = dict(
            TaskActivity.objects.filter(
                _in_both(q),
                MILESTONE_CLOSE_Q,
                task__team_id=team_id,
                task__project_id__in=project_ids,
                task__is_deleted=False,
            ).values_list("task_id", "ts_created_at")
        )
        found = list(
            MilestoneMaster.objects.filter(
                Q(task_id__in=closed_at, status="Closed")
                | (Q(due_date__range=(q.first, q.due_until)) & ~Q(status__in=FINISHED_STATUSES)),
                team_id=team_id,
                project_id__in=project_ids,
                is_deleted=False,
            )
        )
        self.shares: dict[int, MilestoneShare] = milestone_shares(found, user_id)
        if user_id is not None:
            # Mine: I am one of its people, or I did (or hold) a task of it.
            held = set(
                MilestoneAssignees.objects.filter(milestone__in=found, user_id=user_id).values_list(
                    "milestone_id", flat=True
                )
            )
            found = [
                m
                for m in found
                if m.milestone_id in held or self._took_part(m, m.status == "Closed")
            ]
        self.closed_at = closed_at
        finished = [m for m in found if m.status == "Closed"]
        self.finished = sorted(
            (m for m in finished if closed_at[m.task_id] >= q.since),
            key=lambda m: (-self.shares[m.milestone_id].total, m.milestone_id),
        )
        self.before = len(finished) - len(self.finished)
        self.by_project = Counter(m.project_id for m in self.finished)
        self.unfinished = sorted(
            (m for m in found if m.status != "Closed"), key=lambda m: (m.due_date, m.milestone_id)
        )

    def _took_part(self, milestone, finished: bool) -> bool:
        share = self.shares[milestone.milestone_id]
        return bool(share.mine_closed if finished else share.mine)


def _milestone_row(milestone, **extra: Any) -> dict[str, Any]:
    ref = dashboard_links.Ref(dashboard_links.KIND_MILESTONE, milestone.milestone_id)
    return {
        "text": plain(milestone.title) or "untitled",
        "ref": dashboard_links.as_dict(ref),
        **extra,
    }


def _openable(ctx: ToolContext, milestones: list[Any], readers: set[str]) -> list[Any]:
    """The first `MAX_NAMED` of `milestones`, those every reader may open."""
    refs = {
        m.milestone_id: dashboard_links.Ref(dashboard_links.KIND_MILESTONE, m.milestone_id)
        for m in milestones[:MAX_NAMED]
    }
    paths = dashboard_links.paths_for(ctx, refs.values(), readers)
    return [m for m in milestones[:MAX_NAMED] if refs[m.milestone_id] in paths]


def layout(
    ctx: ToolContext,
    q: Quarter,
    zone: ZoneInfo,
    readers: set[str],
    *,
    project_ids: Iterable[int],
    tasks,
    mine: bool,
) -> tuple[list[dict[str, Any]], bool]:
    """The blocks, and whether something is left out because a reader may not open it. `tasks` is
    the queryset of the tasks the page is about: the member's own, or a project's."""
    from origin.services.schedule_jobs.ai_dashboard import visible_tasks  # noqa: PLC0415 (cycle)

    projects = set(project_ids)
    closes = TaskActivity.objects.filter(CLOSE_Q, task_id__in=tasks.values("task_id"))
    done = _Closes(closes, q, zone)
    in_quarter = closes.filter(_in_quarter(q))
    by_ai = (
        TaskActivity.objects.filter(
            action_type=TaskActivityActionType.CREATED.value,
            metadata__via__kind__in=_AI_KINDS,
            task_id__in=in_quarter.values("task_id"),
        )
        .values("task_id")
        .distinct()
        .count()
        if done.total
        else 0
    )
    goals = _Milestones(q, projects, ctx.team_id, ctx.user_id if mine else None)

    blocks: list[dict[str, Any]] = [
        {
            "type": "recap",
            "milestones": len(goals.finished),
            "milestones_before": goals.before,
            "large": done.large,
            "large_before": done.before_large,
            "closed": done.total,
            "closed_before": done.before_total,
            "by_ai": by_ai,
        }
    ]
    named = _openable(ctx, goals.finished, readers)
    hidden = len(named) < min(len(goals.finished), MAX_NAMED)
    won = []
    for milestone in named:
        share, closed_at = goals.shares[milestone.milestone_id], goals.closed_at[milestone.task_id]
        closed_on = closed_at.astimezone(zone).date()
        began = milestone.start_date or milestone.ts_created_at.astimezone(zone).date()
        won.append(
            _milestone_row(
                milestone,
                total=share.total,
                weeks=max(1, round((closed_on - began).days / 7)),
                closed_on=closed_on.isoformat(),
                **({"mine": share.mine_closed} if mine else {}),
            )
        )
    blocks.append({"type": "won", "mine": mine, "count": len(goals.finished), "rows": won})
    blocks.append(
        {
            "type": "weeks",
            "points": [
                {"label": day.isoformat(), "large": large, "other": other}
                for day, (large, other) in sorted(done.weeks.items())
            ],
        }
    )

    if done.large:
        order = Case(
            *(When(task__effort_level=e, then=Value(i)) for i, e in enumerate(LARGE_EFFORTS))
        )
        ids = list(
            in_quarter.filter(task__effort_level__in=LARGE_EFFORTS)
            .order_by(order, "-ts_created_at", "-activity_id")
            .values_list("task_id", flat=True)[:MAX_NAMED]
        )
        readable = visible_tasks(ctx, ids, readers)
        hidden = hidden or len(readable) < len(ids)
        rows = [
            dashboard_blocks.row_of(t.display_id, t.title, t.task_id, effort=t.effort_level)
            for t in (readable[i] for i in ids if i in readable)
        ]
        blocks.append({"type": "large", "mine": mine, "count": done.large, "rows": rows})

    if mine and len(done.by_project | goals.by_project) > 1:
        blocks.append(_projects(done, goals))

    unfinished = _openable(ctx, goals.unfinished, readers)
    hidden = hidden or len(unfinished) < min(len(goals.unfinished), MAX_NAMED)
    rule = dashboard_blocks.rule_of(projects, ctx.team_id)
    due = tasks.filter(due_date__range=(q.first, q.due_until)).exclude(status__in=FINISHED_STATUSES)
    work = dashboard_blocks.Open(ctx, dashboard_blocks.statuses_of(due, rule), readers)
    hidden = hidden or work.hidden
    rows = [
        _milestone_row(
            m,
            due=m.due_date.isoformat(),
            done=goals.shares[m.milestone_id].closed,
            total=goals.shares[m.milestone_id].total,
        )
        for m in unfinished
    ]
    rows += [work.row(t) for t in work.ordered()[: MAX_NAMED - len(rows)]]
    count = len(goals.unfinished) + len(work.tasks)
    if count:
        blocks.append({"type": "missed", "count": count, "rows": rows})
    if done.no_effort:
        blocks.append({"type": "no_effort", "count": done.no_effort})
    return blocks, hidden


def _projects(done: _Closes, goals: _Milestones) -> dict[str, Any]:
    counted = set(done.by_project) | set(goals.by_project)
    names = dict(
        ProjectMaster.objects.filter(project_id__in=counted).values_list(
            "project_id", "project_name"
        )
    )
    rows = [
        {
            "text": plain(names.get(i)) or "untitled",
            "ref": {"kind": dashboard_links.KIND_PROJECT, "id": i},
            "milestones": goals.by_project[i],
            "large": done.large_by_project[i],
            "closed": done.by_project[i],
        }
        for i in counted
    ]
    rows.sort(key=lambda r: (-r["milestones"], -r["large"], -r["closed"], r["text"].casefold()))
    return {
        "type": "projects",
        "rows": rows[:MAX_PROJECTS],
        "more": max(0, len(rows) - MAX_PROJECTS),
    }
