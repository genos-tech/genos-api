"""Job `tidy_check` (MIP-4097): what can be tidied in the member's projects, by fixed rules.

"09:00 every Monday": the five most useful fixes first, then the rest folded, and a count for each
rule. The rules are `services.project_tidy`. No model, no credits, nothing is changed: each line says
what is wrong and opens the task. A run that finds nothing is `quiet` and files nothing.

With `project_id` it is about that project (and may be posted in a chat of its people); without, about
every project of the team the member is in, which makes the suggestion on the Schedules page one tap.

What the member can answer: "On it" and "Not important" on a task (`report_memory`, as in the other
reports), and "Not the same" on two tasks (`tidy_pairs`). An answered line is left out.

Behind `TIDY_REPORT_ENABLED`: while it is off the job is not offered and a schedule cannot have it.
"""

from __future__ import annotations

from collections import Counter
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
from origin.services import project_tidy, report_memory, report_words
from origin.services.project_tidy import RULES, SAME, Finding, stamp
from origin.services.report_words import Words
from origin.services.schedule_jobs import SHARED_KEY, Job, Report, ReportItem, register_job
from origin.services.schedule_jobs.report_kit import Links, clip, in_order, more
from origin.services.user_time import zone_for_user_id

JOB_KEY = "tidy_check"
#: What a person sees first. A long list feels like homework, so the rest is folded.
FIRST = 5
MAX_REST = 25
#: The skill "Look deeper" opens, and what a run of it is expected to cost, in thousandths of an AI
#: credit. An estimate from the credit rules, not a measurement; the report shows it as one.
DEEPER_SKILL = "tidy-board"
DEEPER_MILLI = (200, 1000)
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


def _in_turn(findings: list[Finding], viewer: str) -> list[Finding]:
    """One of each rule, then the second of each, and so on: five lines of one kind would hide the
    others. The pairs keep their own order, the surest first."""
    lanes = []
    for rule in RULES:
        lane = [f for f in findings if f.rule == rule]
        lanes.append(lane if rule == SAME else sorted(lane, key=lambda f: _rank(f, viewer)))
    out = []
    while any(lanes):
        out += [lane.pop(0) for lane in lanes if lane]
    return out


def _said(finding: Finding, words: Words, name_of) -> str:
    values: dict[str, Any] = {
        key: value.isoformat() if isinstance(value, date) else value
        for key, value in finding.values.items()
    }
    if "status" in values:
        values["status"] = words.value("status", values["status"])
    if finding.other is not None:
        values["other"] = name_of(finding.other)
    if finding.code in ("quiet", "under_finished", "all_done"):
        values["now"] = words.value("status", finding.task.status)
    return words(f"tidy_{finding.code}", **values)


#: The status a line's button sets, by the sentence of the line (`under_finished` takes the
#: status of what is above).
_FIX_TO = {"nothing_blocks": "Open", "still_waits": "Blocked", "all_done": "Closed"}


def _fix(finding: Finding, readable: dict[int, Any]) -> dict[str, Any] | None:
    """The one press that fixes this line (MIP-4100), or None: dates, a task that waits quietly,
    one with no place to offer and two milestones are fixed in the task itself."""
    task, other = finding.task, finding.other
    out: dict[str, Any] = {"code": finding.code, "seen": stamp(task)}
    if finding.rule == SAME:
        if task.is_milestone:
            return None
        return {**out, "code": "same", "other_seen": stamp(other)}
    if finding.code == "under_finished":
        to = finding.values["status"]
    elif finding.code == "quiet":
        to = "Open" if task.status == "WIP" else None
    elif finding.code == "no_place":
        if other is None:
            return None
        parent = readable[other.task_id]
        out["parent"] = {
            "task_id": parent.task_id,
            "display_id": parent.display_id,
            "title": parent.title or "",
        }
        return out
    else:
        to = _FIX_TO.get(finding.code)
    return {**out, "to": to} if to else None


def last_total(ctx: ToolContext, project_id: int | None) -> int | None:
    """How many things the member's last report about the same projects counted."""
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
    ordered = _in_turn(findings, "" if shared else str(ctx.user_id))
    first, rest = ordered[:FIRST], ordered[FIRST:]
    if len(projects) > 1:
        # One header per project on the card.
        first.sort(key=lambda f: (projects[f.task.project_id][0].casefold(), f.task.project_id))
        rest.sort(key=lambda f: (projects[f.task.project_id][0].casefold(), f.task.project_id))

    links = Links(ctx)
    listed = [*first, *rest[:MAX_REST]]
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
    fixes = {} if shared else {f.task.task_id: fix for f in listed if (fix := _fix(f, readable))}
    viewer = str(ctx.user_id)
    owners = {
        f.task.task_id: f.task.assignee_id
        for f in listed
        if f.task.task_id in fixes and str(f.task.assignee_id or viewer) != viewer
    }
    names = dict(
        CustomUser.objects.filter(id__in=set(owners.values())).values_list("id", "username")
    )
    for task_id, owner in owners.items():
        fixes[task_id]["owner"] = names.get(owner) or ""

    def line(finding: Finding) -> ReportItem:
        said = _said(finding, words, name_of)
        task = readable[finding.task.task_id]
        links.can_answer = can_answer and finding.rule != SAME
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
    counts = Counter(f.rule for f in findings)
    if project_id is not None:
        title = words("tidy_title", name=projects[project_id][0] or words("project_word"))
    else:
        title = words("tidy_title_all")
    said = words("tidy_total", n=total) if total else words("tidy_none")
    # A chat gets no Inbox item to compare with, and the owner's own report leaves out what they
    # answered: another count.
    before = None if shared else last_total(ctx, project_id)
    if total and before is not None and before != total:
        key = "tidy_fewer" if total < before else "tidy_more"
        said = f"{said} {words(key, n=abs(total - before))}"
    if check.unread:
        said = f"{said} {words('tidy_unread', n=check.unread)}"

    sections = []
    if first:
        sections.append(
            {
                "heading": words("h_tidy_first"),
                "key": "tidy_first",
                "items": in_order([line(f) for f in first], today),
            }
        )
    if rest:
        items = in_order([line(f) for f in rest[:MAX_REST]], today)
        if len(rest) > MAX_REST:
            items.append(more(len(rest) - MAX_REST, "tasks", words))
        sections.append({"heading": words("h_tidy_rest"), "key": "tidy_rest", "items": items})

    tidy: dict[str, Any] = {"total": total}
    if project_id is not None:
        name, code = projects[project_id]
        tidy["project"] = {"id": project_id, "name": name, "code": code}
    if settings.GENOS_SKILLS:
        tidy["deeper"] = {"skill": DEEPER_SKILL, "from": DEEPER_MILLI[0], "to": DEEPER_MILLI[1]}
    return {
        "title": title,
        "summary": clip(said, 280),
        "sections": sections,
        "quiet": not total,
        "stats": [{"key": f"tidy_{rule}", "count": counts[rule]} for rule in RULES if counts[rule]],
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
