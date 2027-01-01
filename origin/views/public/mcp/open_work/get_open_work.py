"""`get_open_work` (MIP-4215): the tool. `services/open_work.py` reads, this checks access, words
the facts and keeps the answer inside one result.

**Access** is `get_milestone_summary`'s, in its order, with its words: another team, a deleted
project, a hidden one and a project the caller is not on read as not found.

**No ids in the rows**, on purpose: `result_links` adds two links to every row that carries them,
and one link per row, with the display id in its words, is what `get_task` takes.

**Size.** The whole answer stays under `BUDGET` characters as the model reads it: long hand-offs
are shortened to a common length, and rows that still do not fit are left for `next_offset`.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

from django.utils import timezone

from origin.middleware.current_user import get_current_run_id
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.milestone_models import MilestoneFolder, MilestoneMaster
from origin.search_engine.agent.tools import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.base import wrap_workspace_content
from origin.search_engine.agent.tools.get_task_history import parse_since
from origin.search_engine.agent.tools.project_scope import open_from_here, read_reach
from origin.services import app_links, handoff_text, open_work, read_scope
from origin.services.hidden_scope import project_hidden_from
from origin.services.note_scope import readable_note_rows
from origin.services.task_since_last_read import caller_credential
from origin.services.user_time import today_for_user_id, zone_for_user_id
from origin.views.public.mcp.result_links import web_link
from origin.views.utils.scope_guards import shared_task_notes_q

BUDGET = 22_000
#: The longest and the shortest a hand-off is shown.
HANDOFF_MOST = 600
HANDOFF_LEAST = 140
MAX_ROWS = 60
MAX_EMPTY_MILESTONES = 12
NEWER_CHARS = 60
TITLE_CHARS = 56
_NOTE_TYPE_TASK = 2
_POINT_NAMES = {"why": "Why", "who": "Who", "what": "What", "when": "When", "next": "Next"}


def _int(args: dict[str, Any], key: str) -> int | None:
    raw = args.get(key)
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ToolError(f"`{key}` must be an integer (got {raw!r}).")


def _scope(args: dict[str, Any], ctx: ToolContext):
    """`(project, milestone ids or None, what to call it)`, checked."""
    asked = [
        (k, v)
        for k in ("milestone_id", "folder_id", "project_id")
        if (v := _int(args, k)) is not None
    ]
    if len(asked) != 1:
        raise ToolError("Give exactly one of `milestone_id`, `folder_id` or `project_id`.")
    key, value = asked[0]
    kind = key.removesuffix("_id")
    missing = f"{kind.capitalize()} {value} not found."

    milestone_ids: set[int] | None = None
    if kind == "milestone":
        found = MilestoneMaster.objects.select_related("project").filter(
            milestone_id=value, is_deleted=False
        )
        row = found.first()
        project = row.project if row else None
        milestone_ids = {value}
        label = None
    elif kind == "folder":
        row = MilestoneFolder.objects.select_related("project").filter(folder_id=value).first()
        project = row.project if row else None
        label = f"folder {row.name}" if row else None
    else:
        project = ProjectMaster.objects.filter(project_id=value).first()
        row, label = project, f"project {project.project_name}" if project else None
    if row is None or project is None:
        raise ToolError(missing)
    if not open_from_here(ctx, project.team_id, project.project_id):
        raise ToolForbidden(missing)
    if project.is_deleted:
        raise ToolError(missing)
    if project_hidden_from(project, ctx.user_id):
        raise ToolForbidden(missing)
    if project.project_id not in read_reach(ctx, with_deleted=True).project_ids:
        raise ToolForbidden(missing)
    if kind == "folder":
        milestone_ids = set(
            MilestoneMaster.objects.filter(
                folder_id=value, project_id=project.project_id, is_deleted=False
            ).values_list("milestone_id", flat=True)
        )
    return project, milestone_ids, label or f"milestone {row.title}"


def _user_text(text: str) -> str:
    return wrap_workspace_content(handoff_text.one_line(text))


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(limit - 1, 0)].rstrip() + "…"


def _handoff(item: open_work.Item, limit: int, names: dict[str, str], zone) -> str | None:
    """The hand-off in at most about `limit` characters: every point it has, each cut to one common
    length, and the points it lacks named."""
    found = item.handoff
    if found is None:
        if item.reason:
            head = f"none found; status reason {_day(item.reason[0], zone)}: "
            return head + _cut(item.reason[1], max(limit - len(head), 40))
        if item.row.status in ("Pending", "Blocked", "WIP"):
            return "none found" if item.read_all else "none in the newest comments"
        return None
    head = f"{_day(found.at, zone)} {names.get(found.by, 'someone')}"
    if not found.slots:  # It calls itself a hand-off; its points carry no labels we know.
        return f"{head} | {_cut(handoff_text.one_line(found.text), max(limit - len(head), 40))}"
    values = [(k, found.slots[k]) for k in handoff_text.SLOTS if found.slots.get(k)]
    if "who" in found.slots and found.slots.get("what") == "":
        values = [(("who+what" if k == "who" else k), v) for k, v in values]
    missing = [_POINT_NAMES[k] for k in handoff_text.SLOTS if k not in found.slots]
    tail = f" (no {', '.join(missing)})" if missing else ""
    room = max(limit - len(head) - len(tail) - 12 * len(values), 20 * len(values))
    each = _common_length([len(v) for _k, v in values], room, 20)
    # A "when" that does not fit keeps its date, not its first words.
    if check := handoff_text.check_date(found.slots):
        values = [
            (k, f"check {check.on}" if k == "when" and check.named and len(v) > each else v)
            for k, v in values
        ]
        each = _common_length([len(v) for _k, v in values], room, 20)
    parts = [
        f"{'Who and what' if k == 'who+what' else _POINT_NAMES[k]}: {_cut(v, each)}"
        for k, v in values
    ]
    return " | ".join([head, *parts]) + tail


def _common_length(lengths: list[int], room: int, least: int) -> int:
    """The largest length to cut every item to so that their total fits `room` (not under `least`)."""
    low, high = least, max([least, *lengths])
    while low < high:
        middle = (low + high + 1) // 2
        if sum(min(n, middle) for n in lengths) <= room:
            low = middle
        else:
            high = middle - 1
    return low


def _day(at: datetime, zone) -> str:
    return at.astimezone(zone).date().isoformat()


def _link(item: open_work.Item, project) -> str:
    row = item.row
    number = (
        f"{project.code}-{item.number}"
        if project.code and item.number is not None
        else f"#{row.task_id}"
    )
    url = app_links.task_url(project.project_id, row.task_id)
    return web_link(f"{number} {_cut(row.title or '', TITLE_CHARS)}", url) or url


def _wrong(item: open_work.Item, zone) -> list[str]:
    status = item.custom_status or item.row.status
    said = []
    for code, v in item.wrong:
        if code == "merged":
            n = v["n"]
            prs = "the pull request is" if n == 1 else f"all {n} pull requests are"
            text = f"{prs} merged" + (f" (last {_day(v['at'], zone)})" if v["at"] else "")
            text += f", still {status}" + ("; hand-off written after" if v["after"] else "")
        elif code == "check":
            name = "check date" if v["named"] else "date under When,"
            text = f"{name} is today" if v["today"] else f"{name} {v['on']} passed"
        elif code == "due":
            text = f"due date {v['on']} passed" + (", not started" if v["unstarted"] else "")
        elif code == "question":
            text = f"question unanswered, due {v['on']}"
        elif code == "nobody":
            text = "nobody assigned"
        elif code == "no_handoff":
            text = f"{status} with no hand-off"
        elif code == "nothing_blocks":
            text = "Blocked, but no open task blocks it"
        elif code == "still_waits":
            text = "Open, but waits for an open task"
        elif code == "all_done":
            text = f"all {v['n']} sub-tasks are done, still open"
        else:
            continue
        said.append(text)
    return said


def _row(item, project, names, zone, items, limit) -> dict[str, Any]:
    row = item.row
    state = [
        item.custom_status or row.status,
        names.get(str(row.assignee_id), "someone") if row.assignee_id else "nobody",
    ]
    if row.due_date:
        state.append(f"due {row.due_date}")
    out: dict[str, Any] = {"task": _link(item, project), "state": ", ".join(state)}
    if wrong := _wrong(item, zone):
        out["wrong"] = wrong
    if item.waits:
        out["waits_for"] = [
            _link(items[w.task_id], project) for w in item.waits[:3] if w.task_id in items
        ]
        if not out["waits_for"]:
            del out["waits_for"]
    if handoff := _handoff(item, limit, names, zone):
        out["handoff"] = wrap_workspace_content(handoff)
    after = []
    # A status is set just before its hand-off is written: only a later change counts.
    slack = timedelta(minutes=5)
    if item.handoff and item.status_changed and item.status_changed > item.handoff.at + slack:
        after.append(f"status changed {_day(item.status_changed, zone)}, after the hand-off")
    if item.handoff and item.newer:
        at, who, text = item.newer[-1]
        count = len(item.newer)
        after.append(f"{count} later, last {_day(at, zone)}: {_cut(text, NEWER_CHARS)}")
    if after:
        out["newer"] = wrap_workspace_content("; ".join(after))
    if item.question:
        decider, question, due = item.question
        by = f" by {due}" if due else ""
        out["question"] = wrap_workspace_content(
            f"for {names.get(decider, 'someone')}{by}: {_cut(question, 160)}"
        )
    return out


def _size(value: Any) -> int:
    """Characters as the model reads them: indented JSON, without the fences `tools.call` drops."""
    text = json.dumps(value, indent=2, ensure_ascii=False, default=str)
    return len(text.replace("<workspace_content>\\n", "").replace("\\n</workspace_content>", ""))


def _decisions(args, ctx, project, work, now, zone) -> dict[str, Any]:
    since = parse_since(args.get("since"))
    visit, why_none = None, None
    credential = caller_credential()
    if not open_work.log_on() or credential is None:
        why_none = "reads are not recorded"
    else:
        visit = open_work.last_visit(
            ctx.user_id,
            ctx.team_id,
            credential,
            project_id=project.project_id,
            task_ids={i.row.task_id for i in [*work.tasks, *work.milestones.values()]},
            milestone_ids=set(work.milestone_rows),
            run_id=get_current_run_id(),
        )
        why_none = None if visit else "no earlier visit on record"
    start = since or open_work.decision_window(visit, now)

    owner_team = str(project.team_id)
    own = owner_team == ctx.team_id
    readable = None
    if not own:
        readable = shared_task_notes_q(ctx.user_id, ctx.team_id)
        if readable is None:
            return {"since": _day(start, zone), "notes": []}
    notes = open_work.decision_notes(project.project_id, owner_team, start, readable)
    rows = list(
        notes.values_list("note_id", "task_id", "title", "ts_created_at", "ts_updated_at")[:100]
    )
    if own and rows:
        allowed = readable_note_rows(ctx, [(_NOTE_TYPE_TASK, r[0]) for r in rows])
        rows = [r for r in rows if (_NOTE_TYPE_TASK, r[0]) in allowed]
    listed = []
    for note_id, task_id, title, created, updated in rows[: open_work.MAX_DECISIONS]:
        url = app_links.task_note_url(project.project_id, task_id, note_id) if task_id else None
        name = _cut(title or "Untitled", 110)
        entry = (web_link(name, url) if url else name) or name
        entry += f" ({_day(created, zone)}"
        if _day(updated, zone) != _day(created, zone):
            entry += f", edited {_day(updated, zone)}"
        if visit and updated > visit:
            entry += ", new since your last visit"
        listed.append(wrap_workspace_content(entry + ")"))
    out: dict[str, Any] = {"since": _day(start, zone), "notes": listed}
    if visit:
        out["your_last_visit"] = visit.astimezone(zone).isoformat(timespec="minutes")
    if why_none:
        out["last_visit_unknown"] = why_none
    if len(rows) > len(listed):
        out["more"] = len(rows) - len(listed)
    return out


def _names(ctx, work, extra: set[str]) -> dict[str, str]:
    from origin.search_engine.agent.label_acl import LabelAccess  # noqa: PLC0415 - as in progress

    wanted = set(extra)
    for item in [*work.tasks, *work.milestones.values()]:
        wanted.add(str(item.row.assignee_id or ""))
        if item.handoff:
            wanted.add(item.handoff.by or "")
        if item.question:
            wanted.add(item.question[0])
    return LabelAccess(ctx).usernames(wanted - {""})


def _milestone(work, milestone_id, project, names, zone, items, limit) -> dict[str, Any]:
    if milestone_id is None:
        return {"milestone": "none"}
    row = work.milestone_rows.get(milestone_id)
    if row is None:
        return {"milestone": "none"}
    url = app_links.milestone_url(project.project_id, milestone_id)
    out: dict[str, Any] = {"milestone": web_link(_cut(row.title or "", 70), url) or url}
    item = work.milestones.get(milestone_id)
    if item:
        own = _row(item, project, names, zone, items, limit)
        own.pop("task")
        if not item.handoff and item.row.status not in ("Pending", "Blocked"):
            own.pop("handoff", None)
        own["state"] = item.custom_status or item.row.status
        if row.due_date:
            own["state"] += f", due {row.due_date}"
        out.update(own)
    return out


def _render(work, page, empty, project, names, zone, items, limit) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    current: object = object()
    for item in page:
        if item.row.milestone_id != current:
            current = item.row.milestone_id
            groups.append(
                {**_milestone(work, current, project, names, zone, items, limit), "tasks": []}
            )
        groups[-1]["tasks"].append(_row(item, project, names, zone, items, limit))
    for milestone_id in empty:
        groups.append(_milestone(work, milestone_id, project, names, zone, items, limit))
    return groups


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    offset = max(_int(args, "offset") or 0, 0)
    now = timezone.now()
    with read_scope.reading():
        project, milestone_ids, label = _scope(args, ctx)
        today: date = today_for_user_id(ctx.user_id)
        zone = zone_for_user_id(ctx.user_id)
        work = open_work.gather(
            project.project_id, str(project.team_id), milestone_ids, today=today, now=now
        )
        decisions = _decisions(args, ctx, project, work, now, zone)
        names = _names(ctx, work, set())

    items = {i.row.task_id: i for i in [*work.tasks, *work.milestones.values()]}
    every = [*work.tasks, *work.milestones.values()]
    head: dict[str, Any] = {
        "scope": wrap_workspace_content(label),
        "today": today.isoformat(),
        "open_tasks": len(work.tasks),
        "looks_wrong": sum(bool(i.wrong) for i in every),
        "without_handoff": sum(i.handoff is None and i.read_all for i in work.tasks),
        "decisions": decisions,
    }
    if work.under_closed:
        head["open_under_a_closed_parent"] = len(work.under_closed)
    if work.unread:
        head["not_read"] = work.unread

    # An open milestone with no open task still has its own state: with the last page.
    taken = {t.row.milestone_id for t in work.tasks}
    empty = [m for m in sorted(work.milestones) if m not in taken]
    if len(empty) > MAX_EMPTY_MILESTONES:
        head["more_open_milestones_with_no_open_task"] = len(empty) - MAX_EMPTY_MILESTONES
        empty = empty[:MAX_EMPTY_MILESTONES]

    page = work.tasks[offset : offset + MAX_ROWS]
    while True:

        def build(limit: int, rows=page) -> dict[str, Any]:
            body = dict(head)
            last = offset + len(rows) >= len(work.tasks)
            body["milestones"] = _render(
                work, rows, empty if last else [], project, names, zone, items, limit
            )
            if not last:
                body["next_offset"] = offset + len(rows)
            return body

        low, high = HANDOFF_LEAST, HANDOFF_MOST
        while low < high:
            middle = (low + high + 1) // 2
            if _size(build(middle)) <= BUDGET:
                low = middle
            else:
                high = middle - 1
        result = build(low)
        if _size(result) <= BUDGET or len(page) <= 1:
            break
        page = page[: max(len(page) * 9 // 10, 1)]

    if low < HANDOFF_MOST and any("…" in str(v) for v in result["milestones"]):
        result["cut"] = "Text ending … is cut: pass `milestone_id` for longer hand-offs."

    result["__summary__"] = (
        f"{len(work.tasks)} open task(s), {len(page)} shown; {head['looks_wrong']} with something "
        f"that looks wrong, {head['without_handoff']} with no hand-off; "
        f"{len(decisions['notes'])} decision note(s) since {decisions['since']}"
    )
    return result


def with_open_work_pointer(payload: dict, args: dict, mcp_args: dict, ctx: ToolContext) -> dict:
    """`get_milestone_summary`: where the hand-offs are, for a session that resumes work."""
    waiting = sum(
        (payload.get("status_breakdown") or {}).get(k, 0)
        for k in ("Open", "WIP", "Blocked", "Pending")
    )
    if waiting < 3:
        return payload
    return {
        **payload,
        "open_work": (
            "To resume this work, `get_open_work` gives each open task's latest hand-off and what "
            "looks wrong, in one call."
        ),
    }


GET_OPEN_WORK = Tool(
    name="get_open_work",
    description="Where every open task of a milestone, milestone folder or project stands.",
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "milestone_id": {"type": "INTEGER", "description": "Give one of the three ids."},
            "folder_id": {"type": "INTEGER", "description": "From `list_milestones`."},
            "project_id": {"type": "INTEGER"},
            "since": {"type": "STRING", "description": "List decisions from this ISO date on."},
            "offset": {"type": "INTEGER", "description": "The `next_offset` of the last call."},
        },
    },
    run=_run,
    mcp_only=True,
)
