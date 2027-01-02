"""Job `tidy_check` (MIP-4097, MIP-4100): what can be tidied in the member's projects, by fixed rules.

"09:00 every Monday": the findings in groups, each under the QUESTION it asks, and every line with
two answers. The rules are `services.project_tidy`. No model, no credits, nothing is changed by a
run: a line says in a few words why it is there. A run that finds nothing is `quiet` and files
nothing.

With `project_id` it is about that project (and may be posted in a chat of its people); without, about
every project of the team the member is in, which makes the suggestion on the Schedules page one tap.

What the member can answer is on the line itself (`services/tidy_fix.py`, and `report_memory` for
"Keep"). An answered line is left out of the next report.

Behind `TIDY_REPORT_ENABLED`: while it is off the job is not offered and a schedule cannot have it.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from django.conf import settings
from django.utils import timezone

from origin.models.common.inbox_models import ITEM_TYPE_GENOS_REPORT, InboxItems
from origin.models.common.user_models import CustomUser
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.label_acl import LabelAccess
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.project_scope import member_or_owned_projects
from origin.services import dashboard_strings, project_tidy, report_memory, report_words
from origin.services.project_tidy import SAME, Finding, stamp
from origin.services.report_words import Words
from origin.services.schedule_jobs import (
    SHARED_KEY,
    TIDY_DATE_CODES,
    TIDY_GROUPS,
    Job,
    Report,
    ReportItem,
    register_job,
)
from origin.services.schedule_jobs.report_kit import Links, clip, in_order, more
from origin.services.user_time import zone_for_user_id

JOB_KEY = "tidy_check"
#: How many lines one question lists. The rest is said as a number and comes back next time.
PER_GROUP = 15
#: The skill "Look deeper" opens. What a run of it costs grows with the number of tasks, so the
#: report names the most one request can be charged (MIP-4159). The lower figure is read by web apps
#: from before that, and is not shown by the current one.
DEEPER_SKILL = "tidy-board"
DEEPER_FROM_MILLI = 200
_PRIORITY = {"Critical": 0, "High": 1, "Normal": 2, "Low": 3, "Minimal": 4}


def _public(message: str):
    from origin.services.schedules import ScheduleRunError  # noqa: PLC0415 (import cycle)

    return ScheduleRunError(message)


def _projects(ctx: ToolContext, project_id: int | None) -> tuple[dict[int, tuple[str, str]], list]:
    """`{id: (name, code)}` of the projects this run is about, the member's own and never another
    team's, and which of them can be tidied: nothing in an archived one can be changed. A project
    they cannot open fails the run in words."""
    projects = member_or_owned_projects(ctx)
    if project_id is not None:
        projects = projects.filter(project_id=project_id)
    rows = list(projects.values_list("project_id", "project_name", "code", "archived_at"))
    if project_id is not None and not rows:
        raise _public("That project was not found, or you are not a member of it.")
    found = {pid: (name or "", code or "") for pid, name, code, _archived in rows}
    return found, [pid for pid, _name, _code, archived in rows if archived is None]


def _rank(finding: Finding, viewer: str) -> tuple:
    """Within a rule: the member's own tasks first, then by priority, then the longest untouched."""
    task = finding.task
    mine = 0 if str(task.assignee_id or "") == viewer else 1
    if mine and str(task.reporter_id or "") != viewer:
        mine = 2
    return (
        mine if viewer else 0,
        _PRIORITY.get(task.priority or "", 2),
        task.last_activity,
        task.task_id,
    )


def group_of(finding: Finding) -> str:
    """The question a line asks (`TIDY_GROUPS`): what its two answers answer."""
    if finding.rule == SAME:
        return "same"
    if finding.code == "quiet":
        return "in_progress" if finding.task.status == "WIP" else "still_needed"
    if finding.code in ("due_before_start", "due_before_blocker"):
        return "dates"
    return finding.code


def _said(finding: Finding, words: Words, today: date, name_of) -> str:
    """The one plain reason of a line."""
    code, other = finding.code, finding.other
    values: dict[str, Any] = {
        key: dashboard_strings.day(words.locale, value, today) if isinstance(value, date) else value
        for key, value in finding.values.items()
    }
    values["now"] = words.value("status", finding.task.status)
    if code == "under_finished":
        values["other"] = clip(other.title or words("untitled"), 60)
        if finding.values["status"] == "Rejected":
            code = "under_rejected"
    elif code in ("due_after_milestone", "no_place") and other is not None:
        values["other"] = clip(other.title or words("untitled"), 60)
        if code == "no_place":
            code = "no_place_fits"
    elif other is not None:
        values["other"] = name_of(other)
    return words(f"tidy_{code}", **values)


def _named(task) -> dict[str, Any]:
    return {"task_id": task.task_id, "display_id": task.display_id, "title": task.title or ""}


def _moves(finding: Finding, readable: dict[int, Any], today: date) -> list[dict[str, Any]]:
    """The two dates of which one has to move, each with the date it would take. A due date is
    never offered a day that is past: `to` is empty then and the person picks one."""
    task, other, values = finding.task, finding.other, finding.values

    def move(who: str, row, field: str, to: date) -> dict[str, Any]:
        picks = field == "due_date" and to < today
        return {
            "who": who,
            "task_id": row.task_id,
            "display_id": readable[row.task_id].display_id,
            "title": readable[row.task_id].title or "",
            "field": field,
            "to": "" if picks else to.isoformat(),
        }

    if finding.code == "due_before_start":
        return [
            move("start", task, "start_date", values["due"]),
            move("due", task, "due_date", values["start"]),
        ]
    who = "milestone" if finding.code == "due_after_milestone" else "other"
    return [
        move("task", task, "due_date", values["other_due"]),
        move(who, other, "due_date", values["due"]),
    ]


def _fix(finding: Finding, readable: dict[int, Any], today: date) -> dict[str, Any]:
    """What the two answers of a line need (MIP-4100). The app draws the buttons from `code`.

    `to` is the status the first answer sets. Under a finished parent it is always Closed and never
    the parent's own status: nothing is rejected because something above it was. `still_needed`
    (a task that waits quietly) has its own code so an older app, which draws one button from
    `code` and `to`, shows none rather than "Back to Rejected"."""
    task, code = finding.task, finding.code
    out: dict[str, Any] = {"code": code, "seen": stamp(task)}
    if finding.rule == SAME:
        return {**out, "code": "same", "other_seen": stamp(finding.other)}
    if code in TIDY_DATE_CODES:
        out["moves"] = _moves(finding, readable, today)
        return out
    if code == "no_place":
        if finding.other is not None:
            out["parent"] = _named(readable[finding.other.task_id])
        return out
    if code == "quiet" and task.status != "WIP":
        out["code"], out["to"] = "still_needed", "Rejected"
    else:
        out["to"] = {
            "quiet": "Open",
            "nothing_blocks": "Open",
            "still_waits": "Blocked",
            "under_finished": "Closed",
            "all_done": "Closed",
        }[code]
    if task.is_milestone:
        # A milestone has no parent to be moved to.
        out["milestone"] = True
    if below := finding.values.get("below"):
        out["below"] = below
    return out


def _name_owners(viewer: str, fixes: dict[int, dict], readable: dict[int, Any]) -> None:
    """Put the assignee's name on an answer that would change somebody else's task, so the app
    asks first. A date can be the milestone's or another task's: that one has its own name."""
    targets = []
    for task_id, fix in fixes.items():
        moves = fix.get("moves")
        if moves:
            targets += [(move, move["task_id"]) for move in moves]
        elif fix["code"] != "same":
            targets.append((fix, task_id))
    assignees = {task_id: readable[task_id].assignee_id for _into, task_id in targets}
    others = {a for a in assignees.values() if a and str(a) != viewer}
    names = dict(CustomUser.objects.filter(id__in=others).values_list("id", "username"))
    for into, task_id in targets:
        if name := names.get(assignees[task_id]):
            into["owner"] = name


def last_total(ctx: ToolContext, project_id: int | None) -> int | None:
    """How many things the member's last report about the same projects counted: the Project tab's
    card says what changed since (`tidy_card`)."""
    rows = InboxItems.objects.filter(
        receiver_id=ctx.user_id,
        team_id=ctx.team_id,
        item_type=ITEM_TYPE_GENOS_REPORT,
        item_optionals__job=JOB_KEY,
    ).order_by("-ts_created_at", "-item_id")
    for body in rows.values_list("item_body", flat=True)[:10]:
        tidy = body.get("tidy") if isinstance(body, dict) else None
        if isinstance(tidy, dict) and (tidy.get("project") or {}).get("id") == project_id:
            return tidy.get("total")
    return None


def _answered(ctx: ToolContext, tasks: dict[int, Any], today: date, now) -> tuple[set[int], bool]:
    """The tasks an answer of the member keeps out of the report now, and whether they can answer."""
    from origin.services import importance  # noqa: PLC0415 - it reads the reports' memory

    if not importance.enabled(ctx.user_id):
        return set(), False
    prefs = importance.load(ctx)
    return {
        task_id
        for task_id, task in tasks.items()
        if task_id in prefs.info
        and report_memory._answer_holds(
            prefs.info[task_id],
            prefs.marks.get(task_id),
            report_memory.signature_of_task(task, today),
            now,
        )
    }, True


def found(
    ctx: ToolContext, project_ids: list[int], *, today: date, now, shared: bool = False
) -> tuple[project_tidy.Check, dict[int, Any], list[Finding], bool]:
    """What a report to this member lists and counts: the check, the tasks of it they may read, the
    findings, and whether they can answer a line. The Project tab's card counts the same
    (MIP-4099)."""
    check = project_tidy.check(project_ids, str(ctx.team_id), today=today, now=now)
    readable = LabelAccess(ctx).tasks(
        {f.task.task_id for f in check.findings}
        | {f.other.task_id for f in check.findings if f.other},
        listing=True,
    )
    # In a chat other people read nobody's answers or tasks come first.
    held, can_answer = (set(), False) if shared else _answered(ctx, readable, today, now)
    findings = [
        f
        for f in check.findings
        if f.task.task_id in readable
        and (f.other is None or f.other.task_id in readable)
        and (f.rule == SAME or f.task.task_id not in held)
    ]
    return check, readable, findings, can_answer


def run(ctx: ToolContext, params: dict[str, Any]) -> Report:
    if not project_tidy.enabled():
        raise _public("The tidy check is not available right now.")
    shared = bool(params.get(SHARED_KEY))
    project_id = params.get("project_id")
    projects, to_check = _projects(ctx, project_id)
    words = report_words.owner(ctx.user_id)
    now = timezone.now()
    today = now.astimezone(zone_for_user_id(ctx.user_id)).date()

    check, readable, findings, can_answer = found(
        ctx, to_check, today=today, now=now, shared=shared
    )
    viewer = "" if shared else str(ctx.user_id)
    grouped: dict[str, list[Finding]] = {group: [] for group in TIDY_GROUPS}
    for finding in findings:
        grouped[group_of(finding)].append(finding)
    for group, lane in grouped.items():
        # The pairs keep their own order, the surest first.
        if group != "same":
            lane.sort(key=lambda f: _rank(f, viewer))
        if len(projects) > 1:
            # One header per project on the card.
            lane.sort(key=lambda f: (projects[f.task.project_id][0].casefold(), f.task.project_id))

    links = Links(ctx)
    listed = [f for lane in grouped.values() for f in lane[:PER_GROUP]]
    links.preload(tasks=[t.task_id for f in listed for t in (f.task, f.other) if t is not None])

    def name_of(task) -> str:
        display = readable[task.task_id].display_id
        return f"{display} {clip(task.title, 60)}" if task.title else display

    custom_status = dict(
        TaskMaster.objects.filter(
            task_id__in=[f.other.task_id for f in findings if f.rule == SAME],
            custom_status_id__isnull=False,
        ).values_list("task_id", "custom_status_id")
    )

    # No button in a chat: it is drawn for one reader, and names whose task it is.
    fixes = {} if shared else {f.task.task_id: _fix(f, readable, today) for f in listed}
    _name_owners(str(ctx.user_id), fixes, readable)

    def line(finding: Finding) -> ReportItem:
        said = _said(finding, words, today, name_of)
        task = readable[finding.task.task_id]
        links.can_answer = False  # a tidy line has its own two answers
        out = links.task_item(
            f"{task.display_id} · {task.title or words('untitled')}: {said}", task.task_id, said
        )
        out["tidy"] = finding.rule
        if fix := fixes.get(finding.task.task_id):
            out["fix"] = fix
        if finding.rule == SAME:
            other = readable[finding.other.task_id]
            out["other"] = {
                "task_id": other.task_id,
                "display_id": other.display_id,
                "title": other.title or words("untitled"),
                "status": other.status,
                "link": links.task(other.task_id) or "",
            }
            if (custom := custom_status.get(other.task_id)) is not None:
                out["other"]["custom_status_id"] = custom
        return out

    total = len(findings)
    if project_id is not None:
        title = words("tidy_title", name=projects[project_id][0] or words("project_word"))
    else:
        title = words("tidy_title_all")
    said = words("tidy_total", n=total) if total else words("tidy_none")
    if check.unread:
        said = f"{said} {words('tidy_unread', n=check.unread)}"

    sections = []
    for group, lane in grouped.items():
        if not lane:
            continue
        items = in_order([line(f) for f in lane[:PER_GROUP]], today)
        if len(lane) > PER_GROUP:
            items.append(more(len(lane) - PER_GROUP, "tasks", words))
        sections.append(
            {
                "heading": words(f"h_tidy_{group}"),
                "key": f"tidy_q_{group}",
                "total": len(lane),
                "items": items,
            }
        )

    tidy: dict[str, Any] = {"total": total}
    if project_id is not None:
        name, code = projects[project_id]
        tidy["project"] = {"id": project_id, "name": name, "code": code}
    if settings.GENOS_SKILLS:
        tidy["deeper"] = {
            "skill": DEEPER_SKILL,
            "from": DEEPER_FROM_MILLI,
            "to": settings.CREDIT_POLICY.request_max_credits_milli,
        }
    return {
        "title": title,
        "summary": clip(said, 280),
        "sections": sections,
        "quiet": not total,
        "tidy": tidy,
    }


def _share_project(params: dict[str, Any], team_id: str) -> int | None:
    """The one project the report is about: a chat of its people may read it (MIP-1420)."""
    project_id = params.get("project_id")
    return project_id if isinstance(project_id, int) and not isinstance(project_id, bool) else None


register_job(
    Job(
        key=JOB_KEY,
        title="Tidy check",
        description=(
            "What can be tidied in one project, or in all your projects: tasks that look like the "
            "same work, a status that is no longer true, impossible dates, quiet tasks and tasks "
            "with no place. Fixed rules, no AI. Sent only when there is something to tidy."
        ),
        agent_note=(
            "`project_id` is the project's numeric id, from `list_projects`. Leave it out for all "
            "the projects the owner is in."
        ),
        run=run,
        share_project=_share_project,
        params_schema={"properties": {"project_id": {"type": "integer", "minimum": 1}}},
        available=project_tidy.enabled,
    )
)
