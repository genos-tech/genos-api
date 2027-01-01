"""Where every open task of a milestone, a milestone folder or a project stands (MIP-4215): what
`get_open_work` answers. Facts that are recorded, by fixed rules: no model, no credits, and nothing
is written.

A fixed number of queries, whatever the number of tasks. The caller has checked that the reader may
open the project.

**Scope.** A milestone's tasks, its backing row's sub-tasks and everything below them, in the
milestone's own project: deeper than `get_milestone_summary` counts, so that no open grandchild is
lost. A task under a finished parent or milestone reads as finished (`task_ancestry`) and is only
counted.

**Blockers and parents** are judged over the whole project by the tidy report's rules
(`project_tidy`); a blocker of another project is never named.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from django.db.models import F, Max, Q, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from origin.models.common.agent_call_models import OUTCOME_OK, AgentCall
from origin.models.note.common_note_models import NoteTagLink
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_delivery_models import TaskDelivery
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.agent.tools.blocknote_render import blocks_to_markdown
from origin.services import agent_calls, handoff_text, project_tidy, task_ancestry, task_questions
from origin.services.task_status_values import FINISHED_STATUSES

#: Comments read for each task first, and again only for a task with no hand-off among them.
COMMENTS_FIRST = 8
COMMENTS_DEEP = 40
#: Open tasks of one scope whose comments are read, newest first: a bound on one call's work.
MAX_READ = 300
#: A decision window is never narrower than this: another window of the same app may have looked a
#: minute ago, and must not hide a decision from a session that knows nothing.
DECISION_DAYS = 7
MAX_DECISIONS = 15
#: Project members whose names are read as labels of a hand-off.
MAX_PEOPLE = 200
_LOG_ROWS = 2000
_DECISION_TITLE = r"^\s*(decision|決定)\s*[:：]"
_NOTE_TYPE_TASK = 2


@dataclass
class Handoff:
    at: datetime
    by: str | None
    slots: dict[str, str]
    text: str


@dataclass
class Item:
    row: project_tidy.Row
    custom_status: str | None = None
    number: int | None = None
    #: `(code, values)`: the facts that look wrong. The tool words them.
    wrong: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    handoff: Handoff | None = None
    #: `(time, author id, words)` of the comments after the hand-off, oldest first.
    newer: list[tuple[datetime, str, str]] = field(default_factory=list)
    status_changed: datetime | None = None
    #: The newest status comment's reason, for a task with no hand-off.
    reason: tuple[datetime, str] | None = None
    #: Every comment was read and none was a hand-off; False when the read stopped first.
    read_all: bool = True
    question: tuple[str, str, date | None] | None = None
    waits: list[project_tidy.Row] = field(default_factory=list)


@dataclass
class OpenWork:
    #: Open tasks in scope, by milestone then age; a milestone's own row is not among them.
    tasks: list[Item]
    #: `{milestone_id: its backing row}` for the open milestones in scope, and of the tasks.
    milestones: dict[int, Item]
    milestone_rows: dict[int, MilestoneMaster]
    #: Tasks whose own status is open but that read as finished under a parent or milestone.
    under_closed: list[project_tidy.Row]
    #: Open tasks of the project that were not read (more than `project_tidy.MAX_OPEN`).
    unread: int = 0


def _scope(
    tree: list[tuple], milestone_ids: set[int] | None
) -> tuple[set[int], dict[int, int | None]]:
    """The task ids in scope (backing rows included) and each one's milestone: its own, or that of
    the nearest parent that has one."""
    by_id = {node[0]: node for node in tree}

    def milestone_of(task_id: int) -> int | None:
        seen: set[int] = set()
        while task_id in by_id and task_id not in seen:
            seen.add(task_id)
            _id, milestone_id, parent_id, _is_milestone, _status = by_id[task_id]
            if milestone_id is not None:
                return milestone_id
            task_id = parent_id
        return None

    of = {task_id: milestone_of(task_id) for task_id in by_id}
    if milestone_ids is None:
        return set(by_id), of
    return {task_id for task_id, m in of.items() if m in milestone_ids}, of


def _comments(task_ids: list[int], first: int, last: int) -> dict[int, list[tuple]]:
    """`{task_id: [(comment_id, sender_id, sent, body), ...]}`, newest first: the comments ranked
    `first`..`last` of each task. One query."""
    rows = (
        TaskComments.objects.filter(task_id__in=task_ids, is_deleted=False)
        .annotate(
            n=Window(
                RowNumber(),
                partition_by=[F("task_id")],
                order_by=[F("ts_sent_at").desc(), F("comment_id").desc()],
            )
        )
        .filter(n__gte=first, n__lte=last)
        .order_by("task_id", "n")
        .values_list("task_id", "comment_id", "sender_id", "ts_sent_at", "comment_body")
    )
    found: dict[int, list[tuple]] = defaultdict(list)
    for task_id, *rest in rows:
        found[task_id].append(tuple(rest))
    return found


def _people(project_id: int) -> tuple[str, ...]:
    """The names a hand-off may put as a label ("**Sam:** try it"): the project's members, by
    their name and its first word. One query."""
    names: set[str] = set()
    for name in ProjectMembers.objects.filter(project_id=project_id).values_list(
        "attendee__username", flat=True
    )[:MAX_PEOPLE]:
        if words := (name or "").split():
            names |= {" ".join(words), words[0]}
    return tuple(sorted(names))


def _read_comments(item: Item, comments: list[tuple], people: tuple[str, ...]) -> None:
    """Fill the hand-off, what came after it and the status reason from comments newest first."""
    for _comment_id, sender_id, sent, body in comments:
        if item.handoff:
            return
        if sender_id is None:
            continue  # Genos's own note (a merged pull request), nobody's hand-off
        text = handoff_text.plain(blocks_to_markdown(_body(body)))
        status_line = handoff_text.is_status_comment(text)
        slots = handoff_text.parse(text, people)
        if slots or handoff_text.is_titled(text):
            item.handoff = Handoff(sent, str(sender_id), slots, text)
        else:
            if status_line and item.reason is None:
                item.reason = (sent, handoff_text.status_reason(text))
            item.newer.insert(0, (sent, str(sender_id), handoff_text.one_line(text)))


def _body(body: Any) -> Any:
    """A comment body is stored as blocks, or as the JSON text of them."""
    if isinstance(body, str) and body[:1] in "[{":
        try:
            return json.loads(body)
        except ValueError:
            return body
    return body


def _delivered(task_ids: list[int]) -> dict[int, tuple[int, datetime | None]]:
    """`{task_id: (merged pull requests, the last merge)}` where every linked pull request or
    branch is merged or closed, and at least one merged. One query."""
    rows: dict[int, list[tuple]] = defaultdict(list)
    for task_id, state, merged_at in TaskDelivery.objects.filter(task_id__in=task_ids).values_list(
        "task_id", "state", "merged_at"
    ):
        rows[task_id].append((state, merged_at))
    done = {}
    for task_id, deliveries in rows.items():
        states = {state for state, _at in deliveries}
        if "merged" in states and states <= {"merged", "closed"}:
            merged = [at for state, at in deliveries if state == "merged" and at]
            done[task_id] = (
                sum(state == "merged" for state, _at in deliveries),
                max(merged) if merged else None,
            )
    return done


def gather(
    project_id: int,
    team_id: str,
    milestone_ids: set[int] | None,
    *,
    today: date,
    now: datetime | None = None,
) -> OpenWork:
    """The open work of the project, or of these milestones of it."""
    now = now or timezone.now()
    tree = task_ancestry.project_rows([project_id], team_id, own_team_only=True)
    in_scope, milestone_of = _scope(tree, milestone_ids)
    verdicts = task_ancestry.ancestor_verdicts(tree)
    open_qs = (
        TaskMaster.objects.filter(
            project_id=project_id, team_id=team_id, is_deleted=False, is_init_task=False
        )
        .exclude(status__in=(*FINISHED_STATUSES, "Deleted"))
        .order_by("-task_id")
    )
    rows = [
        project_tidy.Row(*values)
        for values in open_qs.values_list(*project_tidy._FIELDS)[: project_tidy.MAX_OPEN + 1]
    ]
    unread = 0
    if len(rows) > project_tidy.MAX_OPEN:
        rows = rows[: project_tidy.MAX_OPEN]
        unread = open_qs.filter(task_id__lt=rows[-1].task_id).count()
    rows.reverse()
    by_id = {r.task_id: r for r in rows if r.task_id not in verdicts}
    children = project_tidy.children_of(tree)

    mine = [r for r in rows if r.task_id in in_scope and r.task_id not in verdicts]
    under_closed = [
        r for r in rows if r.task_id in in_scope and r.task_id in verdicts and not r.is_milestone
    ]
    if len(mine) > MAX_READ:
        unread += len(mine) - MAX_READ
        mine = mine[-MAX_READ:]
    wanted = {milestone_of.get(r.task_id) for r in mine} | (milestone_ids or set())
    milestone_rows = {
        m.milestone_id: m
        for m in MilestoneMaster.objects.filter(
            milestone_id__in=wanted - {None}, project_id=project_id, is_deleted=False
        )
    }
    items = {r.task_id: Item(r) for r in mine}
    # A milestone's own row, also when only its tasks were asked for.
    for row in by_id.values():
        if row.is_milestone and row.milestone_id in milestone_rows:
            items.setdefault(row.task_id, Item(row))
    ids = list(items)
    if not ids:
        return OpenWork([], {}, milestone_rows, under_closed, unread)

    # Every open row, those under a finished parent too: a blocker not among them is elsewhere.
    waits, elsewhere = project_tidy.open_waits({r.task_id for r in rows} | set(ids))
    working = set(by_id)
    waits = {t: [b for b in found if b in working or b in elsewhere] for t, found in waits.items()}
    for finding in project_tidy.status_rules(
        [items[i].row for i in ids],
        by_id=by_id,
        names={},
        verdicts={},
        waits=waits,
        children=children,
        now=now,
    ):
        item = items[finding.task.task_id]
        item.wrong.append((finding.code, {**finding.values, "other": finding.other}))

    for task_id, number, name in TaskMaster.objects.filter(task_id__in=ids).values_list(
        "task_id", "project_task_number", "custom_status__name"
    ):
        items[task_id].number = number
        items[task_id].custom_status = name

    people = _people(project_id)
    for task_id, comments in _comments(ids, 1, COMMENTS_FIRST).items():
        _read_comments(items[task_id], comments, people)
        items[task_id].read_all = len(comments) < COMMENTS_FIRST
    deep = [i for i, item in items.items() if not item.handoff and not item.read_all]
    if deep:
        older = _comments(deep, COMMENTS_FIRST + 1, COMMENTS_DEEP)
        for task_id in deep:
            comments = older.get(task_id, [])
            _read_comments(items[task_id], comments, people)
            items[task_id].read_all = len(comments) < COMMENTS_DEEP - COMMENTS_FIRST

    for task_id, at in (
        TaskActivity.objects.filter(
            task_id__in=ids, action_type=TaskActivityActionType.STATUS.value
        )
        .values("task_id")
        .annotate(at=Max("ts_created_at"))
        .values_list("task_id", "at")
    ):
        items[task_id].status_changed = at

    if task_questions.enabled():
        questions = list(
            TaskQuestion.objects.filter(task_id__in=ids, answered_at__isnull=True).order_by(
                "created_at"
            )
        )
        asked = set(
            TaskComments.objects.filter(
                task_id__in=[q.task_id for q in questions],
                comment_id__in=[q.comment_id for q in questions],
                is_deleted=False,
            ).values_list("task_id", "comment_id")
        )
        for q in questions:
            if (q.task_id, q.comment_id) in asked:
                items[q.task_id].question = (str(q.decider_id), q.question, q.due_date)

    delivered = _delivered(ids)
    for task_id, item in items.items():
        row = item.row
        item.waits = [by_id[b] for b in waits.get(task_id, ()) if b in by_id]
        open_below = any(
            c[4] not in (*FINISHED_STATUSES, "Deleted") for c in children.get(task_id, ())
        )
        if task_id in delivered and not open_below and not row.is_milestone:
            count, last = delivered[task_id]
            after = bool(item.handoff and last and item.handoff.at > last)
            item.wrong.insert(0, ("merged", {"n": count, "at": last, "after": after}))
        if item.handoff:
            check = _check_date(item)
            if check and check.on <= today:
                values = {"on": check.on, "today": check.on == today, "named": check.named}
                item.wrong.append(("check", values))
        if row.due_date and row.due_date < today:
            item.wrong.append(("due", {"on": row.due_date, "unstarted": row.status == "Open"}))
        if item.question and item.question[2] and item.question[2] < today:
            item.wrong.append(("question", {"on": item.question[2]}))
        if row.assignee_id is None and not row.is_milestone:
            item.wrong.append(("nobody", {}))
        # A task Blocked by an open blocker says why by itself.
        explained = row.status == "Blocked" and waits.get(task_id)
        # "None" is said only when every comment was read.
        waiting = row.status in ("Pending", "Blocked")
        if not item.handoff and item.read_all and waiting and not explained:
            item.wrong.append(("no_handoff", {}))

    tasks = sorted(
        (items[r.task_id] for r in mine if not r.is_milestone),
        key=lambda i: (
            milestone_of.get(i.row.task_id) is None,
            milestone_of.get(i.row.task_id) or 0,
            i.row.task_id,
        ),
    )
    for item in tasks:
        item.row = _in_milestone(item.row, milestone_of.get(item.row.task_id))
    backing = {i.row.milestone_id: i for i in items.values() if i.row.is_milestone}
    return OpenWork(tasks, backing, milestone_rows, under_closed, unread)


def _check_date(item: Item) -> handoff_text.CheckDate | None:
    """The hand-off's date to look again, moved on by a later comment that names a further one
    ("Check again: 2031-05-09")."""
    check = handoff_text.check_date(item.handoff.slots, item.handoff.text)
    for sent, _sender, words in item.newer:
        on = max(handoff_text.named_check_dates(words), default=None)
        # Only a date that was still ahead when it was written: never one being reported on.
        if on and on >= sent.date() and (check is None or on > check.on):
            check = handoff_text.CheckDate(on, True)
    return check


def _in_milestone(row: project_tidy.Row, milestone_id: int | None) -> project_tidy.Row:
    return row if row.milestone_id == milestone_id else replace(row, milestone_id=milestone_id)


# --- decisions since the reader's last visit ----------------------------------------------------


def last_visit(
    user_id: str,
    team_id: str,
    credential: tuple[str, str, str],
    *,
    project_id: int,
    task_ids: set[int],
    milestone_ids: set[int],
    run_id: str | None,
) -> datetime | None:
    """When this app of this person last opened something of the scope, in another session: a task
    or milestone in it, or the open work of the project. One query."""
    kind, ident, family = credential
    rows = AgentCall.objects.filter(
        user_id=user_id,
        team_id=team_id,
        credential_kind=kind,
        credential_id=ident,
        app_family=family,
        outcome=OUTCOME_OK,
    )
    if run_id:
        rows = rows.exclude(run_id=run_id)
    wanted = {("task", str(i)) for i in task_ids}
    wanted |= {("milestone", str(i)) for i in milestone_ids}
    project = ("project", str(project_id))
    for ts, tool, targets in rows.order_by("-ts", "-id").values_list("ts", "tool", "targets")[
        :_LOG_ROWS
    ]:
        found = {(t.get("type"), str(t.get("id"))) for t in targets or () if isinstance(t, dict)}
        if found & wanted or (tool == "get_open_work" and project in found):
            return ts
    return None


def decision_window(visit: datetime | None, now: datetime) -> datetime:
    floor = now - timedelta(days=DECISION_DAYS)
    return min(visit, floor) if visit else floor


def log_on() -> bool:
    return agent_calls.enabled()


def decision_notes(project_id: int, owner_team_id: str, since: datetime, readable: Q | None):
    """The task notes of the project that record a decision, made or edited since `since`, newest
    first. `readable` narrows to what a guest of a shared project may open."""
    tagged = NoteTagLink.objects.filter(
        note_type=_NOTE_TYPE_TASK, tag__default_key="decision", tag__team_id=owner_team_id
    ).values("note_id")
    notes = TaskNoteMaster.objects.filter(
        Q(task__isnull=True) | Q(task__is_deleted=False),
        Q(title__iregex=_DECISION_TITLE) | Q(note_id__in=tagged),
        Q(ts_created_at__gte=since) | Q(ts_updated_at__gte=since),
        project_id=project_id,
        team_id=owner_team_id,
    )
    if readable is not None:
        notes = notes.filter(readable)
    return notes.order_by("-ts_updated_at", "-note_id")
