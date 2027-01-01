"""The Inbox's "Agent work" tab (MIP-4201), `GET /api/v2/agent/board/`.

The viewer's own AI apps in one team, as five short lists. The rule behind every list: say nothing
Genos does not know. It knows when an app last CHANGED a task, not that the app is still running.

* **needs you** is not here. It is the open agent questions (`services/task_questions`), which the
  client already holds; their tasks are only left out of the lists below.
* **active**: tasks the viewer's apps changed in the last `LIVE` minutes, not finished. Reading is
  not working on a task, and neither is filing it: a creation alone does not count while the task is
  still Open.
* **finished**: tasks set to Closed today (the viewer's day) by the viewer's apps, still closed.
* **unconfirmed**: the viewer's tasks in progress whose last sign from an app is older than `LIVE`.
* **planned**: the viewer's open tasks that their app created, due today or earlier, or set to the
  status "Ready".

A task is in one list only, in that order (needs you, active, finished, unconfirmed, planned). A
milestone's own row is left out, and so is a task in progress whose sub-task is in progress.

**Whose signals.** Only the viewer's: their rows of the agent call log (`services/agent_calls`,
private to them) and the task history rows they wrote through an app (`metadata.via`). A
colleague's app is never read. In a row's updates, a colleague's change carries their name, never
their app.

**Which tasks.** Only tasks the viewer may open (`agent_work.visible_tasks`) of this team's own
projects. A task of a project another team shares is left out, as in the Agent Activity feed.

**Not a side effect.** History rows a cascade, a dependency or a merged pull request wrote carry the
app's `via` but are nobody's work, and are not read.

**The call log may be off.** Then the task history alone says when an app changed a task.

**Bounded.** A fixed number of queries whatever the workspace holds, and the history is always
reached from the tasks (its index is by task), never by reading all of one person's rows. Each list
is cut at `ITEMS_CAP` rows and says its full `total`.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

from django.db.models import F, Q, Window
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import RowNumber
from django.utils import timezone

from origin.models.common.agent_call_models import OP_DELETE, OP_WRITE, OUTCOME_OK, AgentCall
from origin.models.common.api_key_models import ApiKey
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.user_models import CustomUser
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskMaster
from origin.search_engine import quota
from origin.search_engine.agent.tools.base import ToolContext
from origin.services import task_presence, task_questions
from origin.services.agent_calls import REST_TOOLS
from origin.services.agent_sessions import COMMENT_TOOLS, agent_label
from origin.services.agent_work import comment_bodies, label_of, one_line, visible_tasks
from origin.services.plain_text import body_text
from origin.services.task_ancestry import (
    CLOSED,
    DELETED,
    MAX_DEPTH,
    REJECTED,
    effective_statuses,
)
from origin.services.user_time import user_zone

A = TaskActivityActionType

#: A change this recent is "active now": the same window as the presence hint on a task.
LIVE = task_presence.WINDOW
#: How far back the call log is read. Older signs come from the task history, which keeps them all.
CALL_LOOKBACK = timedelta(days=7)
CALL_SCAN = 2000
ITEMS_CAP = 50
UPDATES = 3
TEXT_CHARS = 160
#: `via.kind` of a write that came from an AI app or an API key.
APP_KINDS = ("oauth", "api_key")
CREATE_TOOLS = frozenset({"create_task", "create_task_plan"})
_FINISHED = (CLOSED, REJECTED, DELETED)
_UPDATE_ACTIONS = (A.COMMENT_ADDED, A.STATUS, A.REOPENED)
_PRIORITY_RANK = {"Critical": 0, "High": 1, "Normal": 2, "Low": 3, "Minimal": 4}
#: Edits a person could call working on a task. A status change alone is not: Genos moves a parent
#: to WIP because its sub-task is.
_NOT_DIRECT = frozenset({A.STATUS, A.CUSTOM_STATUS, A.CREATED})


class _Signs:
    """The newest sign of each task from the viewer's apps. `worked` leaves creations out, and
    `direct` holds the tasks an app did more to than change their status."""

    def __init__(self) -> None:
        self.worked: dict[int, tuple[datetime, str]] = {}
        self.any: dict[int, tuple[datetime, str]] = {}
        self.direct: set[int] = set()

    def add(
        self,
        task_id: int,
        at: datetime,
        app: str,
        *,
        creation: bool = False,
        direct: bool = False,
    ) -> None:
        if direct:
            self.direct.add(task_id)
        for held in (self.any,) if creation else (self.any, self.worked):
            if task_id not in held or held[task_id][0] < at:
                held[task_id] = (at, app)


def summary(user: CustomUser, *, now: datetime | None = None) -> dict[str, Any]:
    """`{connected, trial_ends_at}`: what the Inbox needs before the tab is open.

    `connected`: this person has connected an AI app at some time: a connection (revoked ones too),
    an API key that was used, or a call in the log. `trial_ends_at`: the end of the free first
    month, only while it runs for a person with no plan of their own.
    """
    now = now or timezone.now()
    connected = (
        McpConnection.objects.filter(user_id=user.id).exists()
        or ApiKey.objects.filter(user_id=user.id, last_used_at__isnull=False).exists()
        or AgentCall.objects.filter(user_id=user.id).exclude(tool__in=REST_TOOLS).exists()
    )
    # Set only while the free first month is what gives the person their plan.
    trial_ends_at = (
        None if connected else quota.resolve_effective_tier(str(user.id))["trial_ends_at"]
    )
    return {"connected": connected, "trial_ends_at": trial_ends_at}


def _via_app(metadata: Any, actor_id: Any) -> str | None:
    """The app of a history row, from its metadata, or None when no app wrote it."""
    via = metadata.get("via") if isinstance(metadata, dict) else None
    if not isinstance(via, dict) or via.get("kind") not in APP_KINDS:
        return None
    return label_of(via, actor_id)


#: A history row a cascade, a dependency or a merged pull request wrote: nobody's work.
_SIDE_EFFECT_KEYS = ("cascade", "derivedFromDependencies", "closedByPrMerge")


def _history(task_ids):
    """The history of these tasks that somebody meant: no cascade, dependency or merge rows."""
    rows = TaskActivity.objects.filter(task_id__in=task_ids)
    for key in _SIDE_EFFECT_KEYS:
        rows = rows.exclude(metadata__has_key=key)
    return rows


def _own_app_rows(viewer_id: Any, task_ids):
    """Of that history, what the viewer wrote through an AI app."""
    return _history(task_ids).filter(actor_id=viewer_id, metadata__via__kind__in=APP_KINDS)


def _call_signs(signs: _Signs, viewer_id: Any, team_id: str, now: datetime) -> set[int]:
    """Add the call log's writes to `signs`; return the tasks written in the live window."""
    rows = (
        AgentCall.objects.filter(
            user_id=viewer_id,
            team_id=team_id,
            ts__gte=now - CALL_LOOKBACK,
            outcome=OUTCOME_OK,
            op__in=(OP_WRITE, OP_DELETE),
        )
        .exclude(tool__in=REST_TOOLS)
        .order_by("-ts", "-id")
        .values_list("ts", "targets", "credential_kind", "app_family", "tool")[:CALL_SCAN]
    )
    live: set[int] = set()
    for at, targets, kind, family, tool in rows:
        for target in targets if isinstance(targets, list) else ():
            if not isinstance(target, dict) or target.get("type") != "task":
                continue
            try:
                task_id = int(target.get("id"))
            except (TypeError, ValueError):
                continue
            signs.add(
                task_id,
                at,
                agent_label(kind, family),
                creation=tool in CREATE_TOOLS,
                direct=at > now - LIVE and tool in COMMENT_TOOLS,
            )
            if at > now - LIVE:
                live.add(task_id)
    return live


def _live_history(signs: _Signs, viewer_id: Any, task_ids: set[int], now: datetime) -> None:
    for task_id, at, action, metadata in (
        _own_app_rows(viewer_id, task_ids)
        .filter(ts_created_at__gt=now - LIVE)
        .values_list("task_id", "ts_created_at", "action_type", "metadata")
    ):
        app = _via_app(metadata, viewer_id)
        if app is not None:
            signs.add(
                task_id,
                at,
                app,
                creation=action == A.CREATED,
                direct=action not in _NOT_DIRECT,
            )


def _done_today(
    viewer_id: Any, task_ids: list[int], day_start: datetime
) -> dict[int, tuple[datetime, str]]:
    """Of these closed tasks, the ones whose LATEST move to Closed was the viewer's app, today:
    when and by which app. A task a person closed again by hand is not reported by the app."""
    closing = Q(action_type=A.STATUS, new_value=CLOSED) | Q(
        action_type=A.CREATED, new_value__status=CLOSED
    )
    done: dict[int, tuple[datetime, str]] = {}
    # The latest move to Closed of ALL history, side effects too: a task that a merged pull request
    # or a cascade closed again is not reported by the app's older close.
    for task_id, at, actor_id, metadata in (
        TaskActivity.objects.filter(closing, task_id__in=task_ids)
        .order_by("task_id", "-ts_created_at", "-activity_id")
        .distinct("task_id")
        .values_list("task_id", "ts_created_at", "actor_id", "metadata")
    ):
        app = _via_app(metadata, actor_id)
        side_effect = any(key in (metadata or {}) for key in _SIDE_EFFECT_KEYS)
        if app is not None and not side_effect and actor_id == viewer_id and at >= day_start:
            done[task_id] = (at, app)
    return done


def _above_work_in_progress(project_ids: set[int]) -> set[int]:
    """The tasks of these projects that have a sub-task (at any depth) in progress. One query."""
    links = {
        task_id: (parent_id, status)
        for task_id, parent_id, status in TaskMaster.objects.filter(
            project_id__in=project_ids, is_deleted=False, parent_task_id__isnull=False
        ).values_list("task_id", "parent_task_id", "status")
    }
    above: set[int] = set()
    for parent_id, status in links.values():
        if status != "WIP":
            continue
        # Up the chain; it ends at a finished sub-task (the work under it no longer counts), at
        # what is already marked, or at a bad link.
        for _ in range(MAX_DEPTH):
            if parent_id is None or parent_id in above:
                break
            above.add(parent_id)
            parent_id, status = links.get(parent_id, (None, None))
            if status in _FINISHED:
                break
    return above


def _is_ready(row: dict) -> bool:
    """The task's status is "Ready": by name, or the built-in not-started status under a name the
    team gave it ("In Review" is that row's old default and does not mean ready)."""
    name = (row["custom_status__name"] or "").casefold()
    if row["custom_status__category"] != "Open":
        return False
    return name == "ready" or (
        row["custom_status__builtin_key"] == "In Review" and name != "in review"
    )


def build(user: CustomUser, team_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    """The whole tab for `user` in `team_id` (the caller has checked the team membership)."""
    now = now or timezone.now()
    viewer_id = user.id
    zone = user_zone(user)
    today = now.astimezone(zone).date()
    day_start = datetime.combine(today, time.min, tzinfo=zone)

    signs = _Signs()
    written = _call_signs(signs, viewer_id, team_id, now)

    # One query for every task any list can hold. The history is read for these tasks only.
    ready = Q(custom_status__category="Open") & (
        Q(custom_status__name__iexact="ready") | Q(custom_status__builtin_key="In Review")
    )
    mine = Q(assignee_id=viewer_id) & (
        Q(status="WIP") | (Q(status="Open") & (Q(due_date__lte=today) | ready))
    )
    tasks = {
        row["task_id"]: row
        for row in visible_tasks(viewer_id, team_id)
        .filter(
            Q(project__team_id=team_id) | Q(project__isnull=True, team_id=team_id),
            Q(task_id__in=written)
            | Q(last_progress_at__gt=now - LIVE)
            | Q(status=CLOSED, ts_updated_at__gte=day_start)
            | mine,
            is_milestone=False,
        )
        .values(
            "task_id",
            "title",
            "status",
            "assignee_id",
            "due_date",
            "priority",
            "project_id",
            "project__project_name",
            "project__code",
            "project_task_number",
            "last_progress_at",
            "custom_status__name",
            "custom_status__category",
            "custom_status__builtin_key",
        )
    }

    recent = written | {
        t for t, r in tasks.items() if r["last_progress_at"] and r["last_progress_at"] > now - LIVE
    }
    _live_history(signs, viewer_id, recent & set(tasks), now)
    done = _done_today(viewer_id, [t for t, r in tasks.items() if r["status"] == CLOSED], day_start)

    asked: set[int] = set()
    if task_questions.enabled():
        ctx = ToolContext(team_id=str(team_id), user_id=str(viewer_id))
        asked = {q.task_id for q in task_questions.open_for_decider(ctx)}
    effective = {tid: e.status for tid, e in effective_statuses(set(tasks), str(team_id)).items()}

    def status_of(tid: int) -> str:
        return effective.get(tid, tasks[tid]["status"])

    # The last sign of my tasks in progress, however old: the newest history row per task.
    wip = [t for t, r in tasks.items() if r["status"] == "WIP" and r["assignee_id"] == viewer_id]
    for task_id, at, metadata in (
        _own_app_rows(viewer_id, wip)
        .order_by("task_id", "-ts_created_at", "-activity_id")
        .distinct("task_id")
        .values_list("task_id", "ts_created_at", "metadata")
    ):
        app = _via_app(metadata, viewer_id)
        if app is not None:
            signs.add(task_id, at, app)
    # In progress only because a sub-task is: the sub-task is the work.
    parents = _above_work_in_progress(
        {r["project_id"] for r in tasks.values() if r["status"] == "WIP" and r["project_id"]}
    )

    taken = set(asked)

    def take(ids) -> list[int]:
        out = [t for t in ids if t in tasks and t not in taken]
        taken.update(out)
        return out

    active: list[tuple[int, datetime, str]] = []
    for tid, row in tasks.items():
        if status_of(tid) in _FINISHED or (tid in parents and tid not in signs.direct):
            continue
        held = signs.worked if row["status"] == "Open" else signs.any
        sign = held.get(tid)
        if sign and sign[0] > now - LIVE:
            active.append((tid, *sign))
    active.sort(key=lambda s: (s[1], s[0]), reverse=True)
    sections: dict[str, list[tuple[int, datetime | None, str | None]]] = {}
    keep = set(take([s[0] for s in active]))
    sections["active"] = [s for s in active if s[0] in keep]

    finished = sorted(
        ((tid, at, app) for tid, (at, app) in done.items() if tid in tasks),
        key=lambda s: (s[1], s[0]),
        reverse=True,
    )
    keep = set(take([s[0] for s in finished if status_of(s[0]) == CLOSED]))
    sections["finished"] = [s for s in finished if s[0] in keep]

    unconfirmed = sorted(
        (
            (tid, *signs.any[tid])
            for tid in wip
            if tid in signs.any
            and signs.any[tid][0] <= now - LIVE
            and status_of(tid) == "WIP"
            and tid not in parents
        ),
        key=lambda s: (s[1], s[0]),
        reverse=True,
    )
    keep = set(take([s[0] for s in unconfirmed]))
    sections["unconfirmed"] = [s for s in unconfirmed if s[0] in keep]

    planned = [
        tid
        for tid, row in tasks.items()
        if row["assignee_id"] == viewer_id
        and row["status"] == "Open"
        and status_of(tid) == "Open"
        and ((row["due_date"] is not None and row["due_date"] <= today) or _is_ready(row))
    ]
    creators: dict[int, str] = {}
    for task_id, metadata in (
        _own_app_rows(viewer_id, planned)
        .filter(action_type=A.CREATED)
        .values_list("task_id", "metadata")
    ):
        app = _via_app(metadata, viewer_id)
        if app is not None:
            creators[task_id] = app
    planned = [t for t in planned if t in creators]
    planned.sort(
        key=lambda t: (
            tasks[t]["due_date"] is None,
            tasks[t]["due_date"] or today,
            _PRIORITY_RANK.get(tasks[t]["priority"], len(_PRIORITY_RANK)),
            t,
        )
    )
    sections["planned"] = [(t, None, creators[t]) for t in take(planned)]

    shown = [s[0] for rows in sections.values() for s in rows[:ITEMS_CAP]]
    updates = _updates(viewer_id, shown)

    def public(tid: int, at: datetime | None, app: str | None) -> dict[str, Any]:
        row = tasks[tid]
        code, number = row["project__code"], row["project_task_number"]
        return {
            "task_id": tid,
            "display_id": f"{code}-{number}" if code and number is not None else f"#{tid}",
            "title": row["title"],
            "project_id": row["project_id"],
            "project_name": row["project__project_name"],
            "app": app,
            "at": at.isoformat() if at else None,
            "due_date": row["due_date"].isoformat() if row["due_date"] else None,
            "updates": updates.get(tid, []),
        }

    return {
        **summary(user, now=now),
        "today": today.isoformat(),
        **{
            name: {"items": [public(*s) for s in rows[:ITEMS_CAP]], "total": len(rows)}
            for name, rows in sections.items()
        },
    }


def _updates(viewer_id: Any, task_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Per task, its newest `UPDATES` comments and status changes, newest first. Three queries."""
    if not task_ids:
        return {}
    rows = list(
        TaskActivity.objects.filter(task_id__in=task_ids, action_type__in=_UPDATE_ACTIONS)
        .annotate(
            nth=Window(
                RowNumber(),
                partition_by=F("task_id"),
                order_by=[F("ts_created_at").desc(), F("activity_id").desc()],
            ),
            comment_id=KeyTransform("commentId", "metadata"),
        )
        # A few more than are shown: a deleted comment keeps its row and has no text.
        .filter(nth__lte=UPDATES * 2)
        .order_by("task_id", "nth")
        .values(
            "task_id",
            "ts_created_at",
            "actor_id",
            "action_type",
            "new_value",
            "metadata",
            "comment_id",
        )
    )
    comments = comment_bodies(rows)
    names = dict(
        CustomUser.objects.filter(
            id__in={r["actor_id"] for r in rows if r["actor_id"]}
        ).values_list("id", "username")
    )
    out: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        held = out.setdefault(r["task_id"], [])
        if len(held) >= UPDATES:
            continue
        if r["action_type"] == A.COMMENT_ADDED:
            body = comments.get((r["task_id"], r["comment_id"]))
            text = one_line(body_text(body), TEXT_CHARS) if body else ""
            if not text:
                continue
            entry: dict[str, Any] = {"kind": "comment", "text": text}
        else:
            if not isinstance(r["new_value"], str):
                continue
            entry = {"kind": "status", "status": r["new_value"]}
        # My own app by its name; anyone else, and me by hand, by the person's name.
        own = r["actor_id"] == viewer_id
        app = _via_app(r["metadata"], r["actor_id"]) if own else None
        entry.update(
            at=r["ts_created_at"].isoformat(),
            app=app,
            name=None if app else names.get(r["actor_id"]),
        )
        held.append(entry)
    return out
