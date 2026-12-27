"""Job `ai_dashboard` (MIP-2353): one living HTML page per dashboard, kept up to date by a schedule.

"Every Monday 08:00: the dashboard of milestone X for the last month." The job reads numbers the
same way the other report jobs do (the agent's own summary tools and the member's access rules) and
returns a normal `Report` plus a `dashboard` (`services/dashboard_page`). The delivery step
(`services/schedule_dashboard_note.deliver_note`) renders the page, saves it as ONE HTML note and
replaces that note on every later run (decision D2), then the report is filed or posted as any
other with a link to the note.

* `kind` is `milestone`, `project` or `mine` (my progress). `period` is the data window
  (week 7 days, month 30, quarter 91, year 365 days): a window on the existing frequencies, not a
  new recurrence (D4). `this_quarter` and `last_quarter` are calendar quarters (MIP-661): with them
  "my progress" and a project are drawn as a look back (`dashboard_recap`), not as today's work.
* The plain page needs no model. `ai_sentences` (off by default, an opt-in as everywhere) adds
  ONE short summary written by the model; the page is never model-written (D3).
* What the page names is limited to what EVERY reader of the saved note may open (MIP-2354): the
  runner hands the job the note's readers (`AUDIENCE_KEY`: the place's people, as the note sits
  now). A project or milestone dashboard is refused when a reader is off the project; "my
  progress" counts only projects every reader is on; every task title goes through `visible_tasks`.
  Checked when the schedule is saved and before every run. A refusal names nobody.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

from django.db.models import Q
from django.db.models.functions import TruncDay, TruncWeek
from django.utils import timezone

from origin.models.common.schedule_models import MemberSchedule
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.label_acl import LabelAccess
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.get_milestone_summary import GET_MILESTONE_SUMMARY
from origin.search_engine.agent.tools.get_my_throughput import GET_MY_THROUGHPUT
from origin.search_engine.agent.tools.get_project_summary import GET_PROJECT_SUMMARY
from origin.search_engine.agent.tools.project_gone import live_tasks_q
from origin.search_engine.agent.tools.project_scope import member_or_owned_project_ids
from origin.search_engine.agent.tools.task_closes import (
    CLOSE_Q,
    CLOSED_COUNT,
    CREATED_COUNT,
    THROUGHPUT_Q,
    throughput_of,
)
from origin.services import dashboard_links, dashboard_strings, report_words, schedule_audience
from origin.services.dashboard_page import Dashboard, DashPoint, DashRow, row_text
from origin.services.milestone_rollup import milestone_work_q
from origin.services.report_ai.llm import DASHBOARD_PURPOSE
from origin.services.report_words import Words
from origin.services.schedule_jobs import (
    AUDIENCE_KEY,
    Job,
    Report,
    dashboard_blocks,
    dashboard_recap,
    quarter,
    register_job,
)
from origin.services.schedule_jobs.report_kit import (
    AI_SUMMARY_PARAM,
    SUMMARY_EFFORT_DEFAULT,
    add_narrative,
    ai_sentences_on,
    clip,
    item,
)
from origin.services.task_status_values import UNCOUNTED_STATUSES
from origin.services.user_time import zone_for_user_id


def dashboards_ai_enabled() -> bool:
    """The operator switch for the AI summary of a dashboard (MIP-2355): off unless
    `REPORT_AI_DASHBOARDS` is "true", on top of `REPORT_AI_SENTENCES`. A deploy of this code spends
    nothing; a plain dashboard needs neither."""
    return os.environ.get("REPORT_AI_DASHBOARDS", "").strip().lower() in ("true", "1", "on", "yes")


KINDS = ("milestone", "project", "mine")
# Where the page's content comes from (MIP-2399): the built-in kinds above, or one of the member's
# skills. Parameters that belong to only one of the two.
SOURCES = ("template", "skill")
_TEMPLATE_ONLY = ("kind", "milestone_id", "project_id", "period", "focus", "ai_sentences")
_SKILL_ONLY = ("skill_id", "version_no", "input")
PERIOD_DAYS = {"week": 7, "month": 30, "quarter": 91, "year": 365}
PERIODS = (*PERIOD_DAYS, *quarter.PERIODS)
MAX_FOCUS_CHARS = 200
MAX_LIST = 10
# A member keeps at most this many dashboard schedules (MIP-2359). Each run saves a note, and an AI
# one spends credits; a schedule runs at most once a day (the recurrence has nothing finer).
MAX_DASHBOARD_SCHEDULES = 10
_FINGERPRINT_KEYS = (
    "title",
    "kind",
    "stats",
    "breakdown",
    "series",
    "lists",
    "blocks",
    "focus",
    "note",
)
# A week or a month is read per day, a quarter or a year per week.
_DAILY = ("week", "month")


def _public(message: str):
    from origin.services.schedules import ScheduleRunError  # noqa: PLC0415 (import cycle)

    return ScheduleRunError(message)


def audience(ctx: ToolContext, params: dict[str, Any]) -> set[str]:
    """Everyone who reads the saved page: the owner and the readers the runner found
    (`AUDIENCE_KEY`). Without them (a direct call) the owner alone."""
    return {str(ctx.user_id), *(str(i) for i in params.get(AUDIENCE_KEY) or [])}


def visible_tasks(
    ctx: ToolContext, task_ids: Iterable[int], readers: set[str] | None = None
) -> dict[int, Any]:
    """The tasks of `task_ids` the page may NAME: the ones EVERY reader of the note may open
    (the owner alone when `readers` is not given). Every task title, count of listed rows and
    link on the page goes through here, nowhere else."""
    ids = list(task_ids)
    found = LabelAccess(ctx).tasks(ids)
    for reader in sorted((readers or set()) - {str(ctx.user_id)}):
        if not found:
            break
        theirs = LabelAccess(ToolContext(team_id=ctx.team_id, user_id=reader)).tasks(list(found))
        found = {i: t for i, t in found.items() if i in theirs}
    return found


def audience_problem(params: dict[str, Any], readers: set[str], team_id: Any) -> str | None:
    """Why a dashboard with these `params` may not be saved where `readers` read it; None when
    it may. The sentences name nobody."""
    if len(readers) > schedule_audience.MAX_NOTE_READERS:
        return schedule_audience.NOTE_TOO_MANY
    if params.get("source") == "skill" and len(readers) > 1:
        # The page is whatever a model made of the OWNER's view: the every-reader limit (MIP-2354)
        # cannot be applied to it, so nobody else may read it (MIP-2399, decision E3).
        return SKILL_OWNER_ONLY
    if len(readers) > 1 and params.get("kind") in ("project", "milestone"):
        project_id = _share_project(params, str(team_id))
        if project_id is not None and schedule_audience.outside_project(readers, project_id):
            return NOT_EVERYONE_ON_PROJECT
    return None


# Under 200 characters: a failed run's error is kept to that, and this one is the whole answer.
SKILL_OWNER_ONLY = (
    "A dashboard made by a skill shows your own view of your data, so only you may read it. Save "
    "it in My notes or an unshared folder of yours, and do not share the page."
)
NOT_EVERYONE_ON_PROJECT = (
    "Not everyone who can read the place you chose for this page is on that project, so not "
    "everyone could open what it shows. Save it in a place only the project's people read."
)


def _closed_in(period: str) -> str:
    """The label of "closed in this window" (`report_words` has each in the page's language)."""
    if period in quarter.PERIODS:
        return f"closed {period.replace('_', ' ')}"
    return f"closed this {period}"


def _series(task_ids, since, period: str, zone, until=None) -> list[DashPoint]:
    """Closed and created tasks per day (week, month) or per week (quarter, year), the days and
    weeks of `zone` (the schedule owner's, as the page's `today` is)."""
    trunc = TruncDay if period in _DAILY else TruncWeek
    window = Q(ts_created_at__gte=since) & (Q(ts_created_at__lt=until) if until else Q())
    rows = (
        TaskActivity.objects.filter(THROUGHPUT_Q, window, task_id__in=task_ids)
        .annotate(bucket_start=trunc("ts_created_at", tzinfo=zone))
        .values("bucket_start")
        .annotate(
            created=CREATED_COUNT,
            closed=CLOSED_COUNT,
        )
        .order_by("bucket_start")
    )
    return [
        {
            "label": r["bucket_start"].date().isoformat(),
            "closed": r["closed"],
            "created": r["created"],
        }
        for r in rows
        if r["bucket_start"] is not None
    ]


def _task_row(display_id: Any, title: Any, task_id: Any) -> DashRow:
    """One named task: its words, and what it is (the link is added by `link_page`)."""
    return dashboard_blocks.row_of(display_id, title, task_id)  # type: ignore[return-value]


def _locale(user_id: Any) -> str:
    """The UI language of the schedule's owner: the page's own words are written in it."""
    from origin.models.common.user_models import CustomUser  # noqa: PLC0415

    value = CustomUser.objects.filter(pk=user_id).values_list("language", flat=True).first()
    return dashboard_strings.locale_of(value)


def _recently_closed(
    ctx: ToolContext, task_ids, since, readers: set[str] | None = None, until=None
) -> list[DashRow]:
    window = Q(ts_created_at__gte=since) & (Q(ts_created_at__lt=until) if until else Q())
    seen = list(
        TaskActivity.objects.filter(CLOSE_Q, window, task_id__in=task_ids)
        .order_by("-ts_created_at")
        .values_list("task_id", flat=True)[: MAX_LIST * 3]
    )
    readable = visible_tasks(ctx, seen, readers)
    shown = [readable[i] for i in seen if i in readable][:MAX_LIST]
    return [_task_row(t.display_id, t.title, t.task_id) for t in shown]


def _focus(params: dict[str, Any]) -> str:
    return " ".join(str(params.get("focus") or "").split())[:MAX_FOCUS_CHARS]


def _stand(summary: dict[str, Any]) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    breakdown = [
        {"label": s, "count": n}
        for s, n in (summary.get("status_breakdown") or {}).items()
        # The page's status bar has no segment for Rejected or Deleted: one such label turns
        # it into generic bars (MIP-2494, MIP-2527).
        if n and s not in UNCOUNTED_STATUSES
    ]
    total = summary.get("total_tasks") or 0
    closed = (summary.get("status_breakdown") or {}).get("Closed", 0)
    stats = [{"label": "tasks", "value": str(total)}]
    if total:
        stats.append({"label": "closed", "value": f"{round(100 * closed / total)}%"})
    stats.append({"label": "overdue", "value": str(summary.get("overdue_count") or 0)})
    return stats, breakdown


def _mine(ctx: ToolContext, days: int, bucket: str, readers: set[str]) -> dict[str, Any]:
    """ "My progress". Alone: the agent tool's own numbers. With other readers of the page: the same
    numbers over the projects EVERY reader is on, so no other project's work is counted or named."""
    if readers <= {str(ctx.user_id)}:
        return GET_MY_THROUGHPUT.run({"days": days, "bucket": bucket}, ctx)
    projects = schedule_audience.common_project_ids(readers, ctx.team_id)
    trunc = TruncDay if bucket == "day" else TruncWeek
    base = TaskActivity.objects.filter(
        throughput_of(ctx.user_id),
        ts_created_at__gte=timezone.now() - timedelta(days=days),
        task__team_id=ctx.team_id,
        task__project_id__in=projects,
        task__is_deleted=False,
        task__is_init_task=False,
    )
    totals = base.aggregate(created=CREATED_COUNT, closed=CLOSED_COUNT)
    buckets = [
        {
            "bucket_start": r["b"].date().isoformat() if r["b"] is not None else None,
            "created": r["created"] or 0,
            "closed": r["closed"] or 0,
        }
        for r in base.annotate(b=trunc("ts_created_at", tzinfo=zone_for_user_id(ctx.user_id)))
        .values("b")
        .annotate(created=CREATED_COUNT, closed=CLOSED_COUNT)
        .order_by("b")
    ]
    ids = list(
        base.filter(CLOSE_Q)
        .order_by("-ts_created_at")
        .values_list("task_id", flat=True)[: MAX_LIST * 3]
    )
    readable = visible_tasks(ctx, ids, readers)
    return {
        "created_total": totals["created"] or 0,
        "closed_total": totals["closed"] or 0,
        "net": (totals["created"] or 0) - (totals["closed"] or 0),
        "buckets": buckets,
        "recently_closed": [
            {"task_id": i, "display_id": readable[i].display_id, "title": readable[i].title or ""}
            for i in ids
            if i in readable
        ][:MAX_LIST],
    }


def _project_tasks(ctx: ToolContext, project_id: int):
    return TaskMaster.objects.filter(
        live_tasks_q(),
        team_id=ctx.team_id,
        project_id=project_id,
        is_deleted=False,
        is_init_task=False,
        is_milestone=False,
    )


def _quarter_line(q: quarter.Quarter, today: date) -> str:
    return f"Q{q.number} {q.year}, as of {today.isoformat()}"


def _look_back(
    ctx: ToolContext,
    params: dict[str, Any],
    q: quarter.Quarter,
    zone,
    now,
    readers: set[str],
) -> Report:
    """A calendar quarter of the member's own work or of a project (MIP-661)."""
    kind, today = params["kind"], now.astimezone(zone).date()
    name = note_key = note = ""
    if kind == "project":
        if params.get("project_id") is None:
            raise _public("This dashboard needs a project: choose one in the schedule.")
        try:
            # The summary tool's own checks decide whether the member may read this project.
            summary = GET_PROJECT_SUMMARY.run(
                {"project_id": params["project_id"]}, replace(ctx, own_team_only=True)
            )
        except ToolError as exc:
            raise _public(str(exc)[:200]) from None
        projects = {summary["project_id"]}
        tasks = _project_tasks(ctx, summary["project_id"])
        name = summary.get("project_name") or "Project"
    else:
        alone = readers <= {str(ctx.user_id)}
        projects = (
            member_or_owned_project_ids(ctx)
            if alone
            else set(schedule_audience.common_project_ids(readers, ctx.team_id))
        )
        tasks = dashboard_blocks.my_tasks(ctx, projects)
        if not alone:
            note_key = "note_common"
            note = "Only projects everyone who reads this page is on are counted here."
    blocks, hidden = dashboard_recap.layout(
        ctx, q, zone, readers, project_ids=projects, tasks=tasks, mine=kind == "mine"
    )
    if hidden and not note:
        note_key = "note_hidden"
        note = "Some tasks are not named here because not everyone can open them."
    by_type = {b["type"]: b for b in blocks}
    recap = by_type["recap"]
    lists = [
        {
            "heading": heading,
            "rows": [{k: r[k] for k in ("text", "ref")} for r in by_type[block]["rows"][:MAX_LIST]],
        }
        for heading, block in (
            ("Milestones finished", "won"),
            ("Large tasks finished", "large"),
            ("Due, not finished", "missed"),
        )
        if by_type.get(block, {}).get("rows")
    ]
    dashboard: Dashboard = {
        "title": f"Project dashboard: {name}" if kind == "project" else "My progress",
        "kind": kind,
        "subtitle": _quarter_line(q, today),
        "stats": [
            {"label": "milestones finished", "value": str(recap["milestones"])},
            {"label": "large tasks finished", "value": str(recap["large"])},
            {"label": "closed", "value": str(recap["closed"])},
        ],
        "lists": lists,
        "blocks": blocks,
        "locale": _locale(ctx.user_id),
        "today": today.isoformat(),
        "days": q.days,
        "quarter": q.as_data(),
    }
    if name:
        dashboard["name"] = name
        dashboard["subject"] = {
            "ref": {"kind": dashboard_links.KIND_PROJECT, "id": params["project_id"]}
        }
    if note:
        dashboard["note_key"], dashboard["note"] = note_key, note
    if focus := _focus(params):
        dashboard["focus"] = focus
    dashboard_links.link_page(dashboard, ctx, readers)
    return report_of(dashboard)


def _report(ctx: ToolContext, params: dict[str, Any]) -> Report:
    kind, period = params.get("kind"), params.get("period", "month")
    readers = audience(ctx, params)
    if (why := audience_problem(params, readers, ctx.team_id)) is not None:
        raise _public(why)
    now = timezone.now()
    zone = zone_for_user_id(ctx.user_id)
    if period in quarter.PERIODS:
        q = quarter.quarter_of(period, now, zone)
        if kind in ("mine", "project"):
            return _look_back(ctx, params, q, zone, now, readers)
        days, since, until = q.days, q.since, q.until
    else:
        q = until = None
        days = PERIOD_DAYS[period]
        since = now - timedelta(days=days)
    today: date = now.astimezone(zone).date()
    focus = _focus(params)
    lists: list[dict[str, Any]] = []
    note = note_key = name = ""
    subject: dict[str, Any] | None = None
    locale = _locale(ctx.user_id)
    someone = dashboard_strings.text(locale, "someone")

    try:
        if kind == "milestone":
            if params.get("milestone_id") is None:
                raise _public("This dashboard needs a milestone: choose one in the schedule.")
            summary = GET_MILESTONE_SUMMARY.run(
                {"milestone_id": params["milestone_id"]}, replace(ctx, own_team_only=True)
            )
            milestone = MilestoneMaster.objects.get(milestone_id=params["milestone_id"])
            work = TaskMaster.objects.filter(milestone_work_q(milestone)).values("task_id")
            name = summary.get("title") or "Milestone"
            title = f"Milestone dashboard: {name}"
            subject = {"kind": dashboard_links.KIND_MILESTONE, "id": milestone.milestone_id}
            stats, breakdown = _stand(summary)
            if summary.get("due_date"):
                stats.append({"label": "due", "value": str(summary["due_date"])})
            listed = [*summary.get("blocked", []), *summary.get("ready_now", [])]
            readable = visible_tasks(ctx, [r["task_id"] for r in listed], readers)
            if len(readable) < len(listed):
                note_key = "note_hidden"
                note = "Some tasks are not named here because not everyone can open them."
            for heading, key in (
                ("Waiting on blockers", "blocked"),
                ("Ready to start", "ready_now"),
            ):
                rows = [r for r in summary.get(key, []) if r["task_id"] in readable]
                if rows:
                    lists.append(
                        {
                            "heading": heading,
                            "rows": [
                                _task_row(r.get("display_id"), r.get("title"), r["task_id"])
                                for r in rows[:MAX_LIST]
                            ],
                        }
                    )
        elif kind == "project":
            if params.get("project_id") is None:
                raise _public("This dashboard needs a project: choose one in the schedule.")
            summary = GET_PROJECT_SUMMARY.run(
                {"project_id": params["project_id"]}, replace(ctx, own_team_only=True)
            )
            work = _project_tasks(ctx, summary["project_id"]).values("task_id")
            name = summary.get("project_name") or "Project"
            title = f"Project dashboard: {name}"
            subject = {"kind": dashboard_links.KIND_PROJECT, "id": summary["project_id"]}
            stats, breakdown = _stand(summary)
        else:
            summary = _mine(ctx, days, "day" if period in _DAILY else "week", readers)
            if len(readers) > 1:
                note_key = "note_common"
                note = "Only projects everyone who reads this page is on are counted here."
            work = None
            title = "My progress"
            stats = [
                {"label": "closed", "value": str(summary["closed_total"])},
                {"label": "created", "value": str(summary["created_total"])},
                {"label": "net", "value": f"{summary['net']:+d}"},
            ]
            breakdown = []
    except ToolError as exc:
        # The tools' sentences name no content ("not found", "not a member of that project").
        raise _public(str(exc)[:200]) from None

    if work is not None:
        series = _series(work, since, period, zone, until)
        closed_rows = _recently_closed(ctx, work, since, readers, until)
        stats.append(
            {
                "label": _closed_in(period),
                "value": str(sum(p["closed"] for p in series)),
            }
        )
    else:
        series = [
            {"label": b["bucket_start"], "closed": b["closed"], "created": b["created"]}
            for b in summary.get("buckets", [])
            if b.get("bucket_start")
        ]
        closed_rows = [
            _task_row(r["display_id"], r["title"], r.get("task_id"))
            for r in summary.get("recently_closed", [])
        ]
    if closed_rows:
        lists.append({"heading": "Recently closed", "rows": closed_rows})

    window = {"now": now, "since": since, "today": today, "days": days}
    if kind == "milestone":
        blocks, hidden = dashboard_blocks.milestone_layout(
            ctx,
            summary,
            milestone,
            readers,
            series=series,
            closed_rows=closed_rows,
            someone=someone,
            **window,
        )
    elif kind == "project":
        blocks, hidden = dashboard_blocks.project_layout(
            ctx,
            summary,
            work,
            readers,
            period=period,
            series=series,
            closed_rows=closed_rows,
            someone=someone,
            **window,
        )
    else:
        projects = (
            dashboard_blocks.member_projects(ctx)
            if readers <= {str(ctx.user_id)}
            else schedule_audience.common_project_ids(readers, ctx.team_id)
        )
        del window["now"]
        blocks, hidden = dashboard_blocks.mine_layout(
            ctx,
            summary,
            projects,
            readers,
            period=period,
            series=series,
            closed_rows=closed_rows,
            **window,
        )

    if hidden and not note:
        note_key = "note_hidden"
        note = "Some tasks are not named here because not everyone can open them."

    subtitle = f"Last {days} days, as of {today.isoformat()}"
    dashboard: Dashboard = {
        "title": title,
        "kind": kind,
        "subtitle": subtitle,
        "stats": stats,
        "series": series,
        "lists": lists,
        "blocks": blocks,
        "locale": locale,
        "today": today.isoformat(),
        "days": days,
    }
    if q is not None:
        dashboard["quarter"] = q.as_data()
        dashboard["subtitle"] = _quarter_line(q, today)
    if name:
        dashboard["name"] = name
    if note_key:
        dashboard["note_key"] = note_key
    if breakdown:
        dashboard["breakdown"] = breakdown
    if focus:
        dashboard["focus"] = focus
    if note:
        dashboard["note"] = note
    if subject:
        dashboard["subject"] = {"ref": subject}
    dashboard_links.link_page(dashboard, ctx, readers)

    return report_of(dashboard)


def report_of(dashboard: Dashboard) -> Report:
    """The report the Inbox or the chat shows: a short statement and the same numbers, so a reader
    that never opens the page still learns where things stand. Its words are in the language of
    `dashboard["locale"]`; the page's data is left as it is."""
    words = Words(dashboard.get("locale"))
    title, subtitle = report_words.dashboard_head(dashboard, words)
    stats, lists = dashboard["stats"], dashboard.get("lists") or []
    # A skill names its own numbers and lists: those are its words, not ours.
    ours = not words.english and dashboard.get("kind") != "skill"

    def heading(text: str) -> str:
        key = {
            "Waiting on blockers": "h_waiting_on_blockers",
            "Ready to start": "h_ready",
            "Recently closed": "h_recently_closed",
            "Milestones finished": "h_milestones_finished",
            "Large tasks finished": "h_large_finished",
            "Due, not finished": "h_not_finished",
        }.get(text)
        return words(key) if ours and key else text

    said = [report_words.dashboard_stat(dashboard, s, words) for s in stats]
    line = words("list_join").join(said[:4])
    sections = [
        {
            "heading": words("h_numbers"),
            "key": "where_it_stands",
            "items": [item(s) for s in said],
        }
    ]
    for block in lists:
        sections.append(
            {
                "heading": heading(block["heading"]),
                "key": "items",
                "items": [item(row_text(r)) for r in block["rows"]],
            }
        )
    return {
        "title": title,
        "summary": clip(words("with_quote", line=subtitle, text=line) + words("full_stop")),
        "sections": sections,
        "stats": [],
        "dashboard": dashboard,
    }


# Left out of the fingerprint. References and links are not what a reader sees. The others move
# with the calendar alone while nothing happens: a block's columns are labelled by the window's
# days (the `series` already holds what was closed and created), and the two counts are of windows
# that roll forward. With them every AI dashboard would pay for a new summary each day.
# `owner` and `more_rows` are what the page's filters and "+N more" hold (MIP-2452): the summary is
# written from the report's numbers and lists, never from them, so they must move no hash.
# The `*_before` counts of a running quarter are the same: they cover as many days of the quarter
# before, one more each day.
_NOT_FINGERPRINTED = (
    *("ref", "href", "points", "previous", "closed_recently", "owner", "more_rows"),
    *("milestones_before", "large_before", "closed_before"),
)


def _words_only(value: Any) -> Any:
    """The page's data as the fingerprint reads it. A list row that had only a reference besides
    its words is the plain string it was, so adding links (MIP-2417) moved no list's hash."""
    if isinstance(value, list):
        return [_words_only(v) for v in value]
    if not isinstance(value, dict):
        return value
    kept = {k: _words_only(v) for k, v in value.items() if k not in _NOT_FINGERPRINTED}
    return kept["text"] if list(kept) == ["text"] else kept


def data_fingerprint(dashboard: Dashboard) -> str:
    """A hash of what the page SHOWS (numbers, series, lists, the focus), not of the date line.

    The summary is cached on it (MIP-2359): a dashboard whose data did not move since the last run
    reuses the last summary and makes no model call. The title is in it (another milestone is
    another page); the subtitle is not (it holds today's date)."""
    shown = {k: _words_only(dashboard.get(k)) for k in _FINGERPRINT_KEYS}
    if q := dashboard.get("quarter"):
        # Two quiet quarters have the same numbers, and a summary may name its quarter.
        shown["quarter"] = [q["year"], q["number"], q["running"]]
    raw = json.dumps(shown, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _run_from_skill(ctx: ToolContext, params: dict[str, Any]) -> Report:
    """A page made by a skill (MIP-2399): the skill reads the owner's data, read only, and answers
    with data; the server cleans it and draws the page (`skill_dashboard`). A run that gives no
    usable page FAILS in words and the previous page stays (`deliver_note` saves only a report that
    carries a dashboard). Not run at all when the page has a reader other than the owner, before
    a model is called, so nothing is spent on a page that could not be saved."""
    from origin.services.schedule_jobs import run_skill, skill_dashboard  # noqa: PLC0415

    readers = audience(ctx, params)
    if (why := audience_problem(params, readers, ctx.team_id)) is not None:
        raise _public(why)
    seen: set[dashboard_links.Ref] = set()
    got = run_skill.run_for_answer(
        ctx,
        params,
        answer_rules=f"{run_skill.UNATTENDED_RULES} {skill_dashboard.DIRECTIVE}",
        # This job's default, not "Run a skill"'s: what the form and the catalog show is what runs.
        effort_default=SUMMARY_EFFORT_DEFAULT,
        on_tool_result=lambda name, out: dashboard_links.refs_in_result(name, out, seen),
    )
    if got.skipped:
        return run_skill.skipped_report(got, _locale(ctx.user_id))
    if got.failed:
        raise _public(got.failed)
    try:
        dashboard = skill_dashboard.parse_dashboard(got.answer, default_title=got.title)
    except skill_dashboard.DashboardAnswerError as exc:
        if got.credits_ran_out:
            raise _public(
                "Your AI credits ran out before the page was finished, so it was not changed."
            ) from None
        raise _public(f"{exc} The page was not changed.") from None
    today = timezone.now().astimezone(zone_for_user_id(ctx.user_id)).date()
    # The page's own words (status names, "days left") are in the owner's language.
    dashboard["locale"], dashboard["today"] = _locale(ctx.user_id), today.isoformat()
    if not dashboard["subtitle"]:
        dashboard["subtitle"] = f"As of {today.isoformat()}"
    # A link only to something this run read AND the owner (the page's one reader) may open.
    dashboard_links.keep_seen(dashboard, seen)
    dashboard_links.link_page(dashboard, ctx, readers)
    report = report_of(dashboard)
    report["ai_request_id"] = got.request_id
    return report


def run(ctx: ToolContext, params: dict[str, Any]) -> Report:
    """The report and the page's data, with a written summary when the member turned AI on AND
    the operator allowed it (`REPORT_AI_DASHBOARDS`, MIP-2355). With `source` of `skill` the page is
    made by one of the member's skills instead (`_run_from_skill`)."""
    if params.get("source") == "skill":
        return _run_from_skill(ctx, params)
    report = _report(ctx, params)
    if ai_sentences_on(params) and not dashboards_ai_enabled():
        # No call, nothing read: filed plain with the reason, as when REPORT_AI_SENTENCES is off.
        report["ai_skipped"] = "operator_off"  # llm.SKIP_OFF
        return report
    report = add_narrative(
        ctx,
        params,
        report,
        effort_default=SUMMARY_EFFORT_DEFAULT,
        purpose=DASHBOARD_PURPOSE,
        fingerprint=data_fingerprint(report["dashboard"]) if ai_sentences_on(params) else "",
    )
    if report.get("narrative"):
        report["dashboard"]["narrative"] = report["narrative"]
    return report


def _share_project(params: dict[str, Any], team_id: str) -> int | None:
    """The one project the dashboard is about, for a chat of its people (MIP-1420). `mine` has none."""
    if params.get("kind") == "project":
        project_id = params.get("project_id")
        return (
            project_id if isinstance(project_id, int) and not isinstance(project_id, bool) else None
        )
    milestone_id = params.get("milestone_id")
    if params.get("kind") != "milestone" or not isinstance(milestone_id, int):
        return None
    return (
        MilestoneMaster.objects.filter(milestone_id=milestone_id, team_id=team_id, is_deleted=False)
        .values_list("project_id", flat=True)
        .first()
    )


def _check_params(ctx: ToolContext, params: dict[str, Any], schedule_id: Any) -> dict[str, Any]:
    """On save: the plan allows HTML notes (Free is not offered this job), and the parameters fit
    the kind. A schedule that cannot make its page is told so now, not at its first run."""
    from origin.services import html_note_limits  # noqa: PLC0415
    from origin.services.schedules import ScheduleError  # noqa: PLC0415 (import cycle)

    try:
        html_note_limits.limits_for(ctx.user_id)
    except html_note_limits.HtmlNotesNotOnPlan as not_on_plan:
        raise ScheduleError(
            f"{not_on_plan} Dashboards are saved as HTML notes, so this report needs a Core plan."
        ) from None
    source = params.get("source") or "template"
    if source == "skill":
        # A page made by one of the member's skills (MIP-2399): the skill is pinned like "Run a
        # skill" pins it, and nothing of the built-in kinds may ride along.
        from origin.services.schedule_jobs import run_skill  # noqa: PLC0415

        for key in _TEMPLATE_ONLY:
            if params.get(key) not in (None, "", False):
                raise ScheduleError(
                    f"`{key}` is for a built-in dashboard, not one made by a skill."
                )
        if not params.get("skill_id"):
            raise ScheduleError("A dashboard made by a skill needs `skill_id`: the skill to use.")
        pinned = run_skill.pin_skill(ctx, params)
        params = {k: v for k, v in params.items() if k not in _SKILL_ONLY}
        params.update(pinned)
    else:
        for key in _SKILL_ONLY:
            if params.get(key) not in (None, ""):
                raise ScheduleError(f"`{key}` is only for a dashboard made by a skill.")
        # Not stored: a built-in dashboard is the default, so the rows made before `source` existed
        # and the ones made after read the same.
        params = {k: v for k, v in params.items() if k != "source"}
        kind = params.get("kind")
        if kind is None:
            raise ScheduleError("A dashboard needs `kind`: milestone, project or mine.")
        needs = {"milestone": "milestone_id", "project": "project_id"}
        for other_kind, key in needs.items():
            if kind == other_kind and params.get(key) is None:
                raise ScheduleError(f"A {kind} dashboard needs `{key}`.")
            if kind != other_kind and params.get(key) is not None:
                raise ScheduleError(f"`{key}` is only for a {other_kind} dashboard.")
    # Counted inside the member's row lock the caller holds, so two saves at once cannot both pass.
    others = MemberSchedule.objects.filter(user_id=ctx.user_id, job="ai_dashboard")
    if schedule_id is not None:
        # An edit of a dashboard the member already has is never refused for the count.
        if not others.filter(pk=schedule_id).exists():
            if others.count() >= MAX_DASHBOARD_SCHEDULES:
                raise ScheduleError(_CAP_MESSAGE)
    elif others.count() >= MAX_DASHBOARD_SCHEDULES:
        raise ScheduleError(_CAP_MESSAGE)
    kept = {k: v for k, v in params.items() if v not in (None, "")}
    save_to, folder_id = kept.get("save_to", "me"), kept.get("folder_id")
    if (save_to == "me") != (folder_id is None):
        raise ScheduleError(
            "`folder_id` goes with `save_to` of `personal_folder` or `team_folder`."
        )
    # Who will read the page, asked now so the member is told at once (and again before every run).
    readers, folder_of_note = _readers_at_save(ctx, kept, schedule_id)
    if folder_of_note is not _NO_NOTE and folder_of_note != folder_id:
        old = MemberSchedule.objects.filter(pk=schedule_id).values_list("params", flat=True).first()
        if (old or {}).get("save_to", "me") != save_to or (old or {}).get("folder_id") != folder_id:
            raise ScheduleError(
                "This dashboard's note is already saved in another place. Delete the schedule to "
                "save a new page somewhere else, or move the note itself."
            )
    if (why := audience_problem(kept, readers, ctx.team_id)) is not None:
        raise ScheduleError(why)
    return kept


_CAP_MESSAGE = (
    f"You can keep {MAX_DASHBOARD_SCHEDULES} dashboard schedules, and you have that many. "
    "Delete one you no longer need first."
)
_NO_NOTE = object()


def _readers_at_save(
    ctx: ToolContext, params: dict[str, Any], schedule_id: Any
) -> tuple[set[str], Any]:
    """Who reads the page, and the folder its note sits in now (`_NO_NOTE` before the first run)."""
    from origin.models.note.personal_note_models import PersonalNoteMaster  # noqa: PLC0415
    from origin.services.schedules import ScheduleError  # noqa: PLC0415 (import cycle)

    output = (
        MemberSchedule.objects.filter(pk=schedule_id).values_list("output", flat=True).first()
        if schedule_id
        else None
    ) or {}
    note_id = output.get("note_id") if output.get("target") == "note" else None
    try:
        if isinstance(note_id, int):
            folder = (
                PersonalNoteMaster.objects.filter(note_id=note_id)
                .values_list("folder_id", flat=True)
                .first()
            )
            exists = PersonalNoteMaster.objects.filter(note_id=note_id).exists()
            if exists:
                found = schedule_audience.saved_note_readers(ctx.user_id, ctx.team_id, note_id)
                return found, folder
        return (
            schedule_audience.note_readers(ctx.user_id, ctx.team_id, note_target(params)),
            _NO_NOTE,
        )
    except schedule_audience.NoteTargetError as exc:
        raise ScheduleError(str(exc)) from None


def note_target(params: dict[str, Any]) -> dict[str, Any]:
    """The place the page is saved: my notes (`me`), or one of my personal folders, or a team
    folder."""
    return {"kind": params.get("save_to") or "me", "id": params.get("folder_id")}


def placement(params: dict[str, Any]) -> dict[str, Any]:
    """The `save_page` arguments that put a NEW note in its place."""
    kind = params.get("save_to") or "me"
    if kind == "team_folder":
        return {"note_type": "team", "folder_id": params.get("folder_id")}
    if kind == "personal_folder":
        return {"note_type": "personal", "folder_id": params.get("folder_id")}
    return {"note_type": "personal"}


register_job(
    Job(
        key="ai_dashboard",
        title="Dashboard page",
        description=(
            "One living dashboard page for a milestone, a project or your own progress: counts by "
            "status, what was closed and created over the last week, month, 91 days or year, and "
            "what is ready or blocked, or a look back at a calendar quarter. The page is saved as "
            "one note and replaced each run."
        ),
        agent_note=(
            "`kind` is `milestone`, `project` or `mine`; give `milestone_id` (from `list_milestones`) "
            "or `project_id` (from `list_projects`) with it. `period` is a data window, not how "
            "often it runs: `quarter` is the last 91 days, `this_quarter` and `last_quarter` are "
            "calendar quarters, which for `mine` and `project` make a review page (finished "
            "milestones and large tasks first). For a page made by one of the member's skills, give `source` `skill` and "
            "`skill_id` (a skill's `id` from `list_my_skills`), plus `input` if the skill needs words, "
            "and no `kind`, `milestone_id`, `project_id`, `period`, `focus` or `ai_sentences`; "
            "prefer a skill whose `tags` in `list_my_skills` include `dashboard` (made for this), "
            "but never require it: an untagged one is accepted too. Only the member may read such "
            "a page (keep it where nobody else reads), and every run uses their AI credits. The "
            "note is made by the server on the first run."
        ),
        run=run,
        share_project=_share_project,
        params_schema={
            "properties": {
                "source": {"type": "string", "enum": list(SOURCES)},
                "skill_id": {"type": "string"},
                "version_no": {"type": "integer", "minimum": 1},
                "input": {"type": "string"},
                "kind": {"type": "string", "enum": list(KINDS)},
                "milestone_id": {"type": "integer", "minimum": 1},
                "project_id": {"type": "integer", "minimum": 1},
                "period": {"type": "string", "enum": list(PERIODS)},
                "focus": {"type": "string"},
                "save_to": {"type": "string", "enum": ["me", "personal_folder", "team_folder"]},
                "folder_id": {"type": "integer", "minimum": 1},
                "ai_sentences": AI_SUMMARY_PARAM,
            },
            # `kind` is required of a built-in dashboard and absent from one made by a skill, so
            # `_check_params` asks for it, not the schema.
        },
        check_params=_check_params,
        uses_ai=True,
        # A page made by a skill always uses the model; a built-in one only with its summary on.
        ai_when=lambda p: p.get("source") == "skill" or ai_sentences_on(p),
        # A skill's loop is long and records its spend as it goes: not inside a savepoint that a
        # failed run would roll back (`schedules._execute`, MIP-1210). Built-in runs are unaffected.
        unwrapped=True,
        effort_default=SUMMARY_EFFORT_DEFAULT,
        cost_basis="narrative",
        delivers_note=True,
        note_target=note_target,
    )
)
