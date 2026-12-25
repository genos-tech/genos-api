"""How the caller's own AI apps' task changes held up (MIP-2834): `get_my_agent_track_record`.

Per app over a window (7, 14 or 31 days), from what Genos already records:

1. **closes reopened by a person**: an app moved a task to Closed and the next status change on
   that task, at any time up to now, is a person moving it away from Closed;
2. **status changed back by a person within 2 days**: an app changed a status (to anything but
   Closed, which is 1) and the next status change on that task is a person, within 48 hours,
   setting the status the app replaced;
3. **due date changed back by a person within 2 days**: the same for the due date;
4. **bodies restored by a person**: a later description row by a person names the app's rewrite
   in `restoredFrom` (`task_body_restore`); the marker exists from this release on;
5. **bodies edited by a person within 2 days**: the next description row after an app's rewrite
   is a person's, within 48 hours;
6. **calls refused**: the app's calls in the call log that were refused;
7. **sessions with no completion comment**: the rule of `agent_sessions` (changed something, left
   no comment).

A person's later change can be new information rather than a correction, so nothing here says
"wrong": the words are "changed by a person".

**Whose rows.** An app's write is a task-history row whose `actor` is the caller and whose
`via.kind` is `oauth` or `api_key`, on a task the caller can open now (`agent_work`'s rule). The
call-log rows are the caller's own (`user`). There is no argument naming anyone else. A person is a
later row from the web app (`via.kind == "app"`, an Undo click included) by anyone; a row with no
`via` (older rows, commands, webhooks) and the in-app Genos AI are not a person. Rows a pull
request merge, a dependency flip or a bulk move wrote are not an app's change, and the last two are
skipped when looking for the next change.

**Bounded.** The same number of queries whatever the volume: the access rule's project lookups,
the caller's app rows (capped at `SCAN_LIMIT`), the later rows of those tasks (capped at
`LATER_LIMIT`), the call-log totals, the sessions, and the display ids of the listed items. No AI
calls, no writes.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Case, Count, F, JSONField, Q, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone

from origin.models.common.agent_call_models import (
    APP_CHATGPT,
    APP_CLAUDE,
    OP_DELETE,
    OP_WRITE,
    OUTCOME_OK,
    AgentCall,
)
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskMaster
from origin.services import agent_sessions
from origin.services.agent_calls import REST_TOOLS
from origin.services.agent_work import _visible_tasks

A = TaskActivityActionType

WINDOWS = (7, 14, 31)
DEFAULT_DAYS = 31
AGENTS = ("claude", "chatgpt", "api_key", "other_app")
SCAN_LIMIT = 5000
LATER_LIMIT = 20000
MAX_ITEMS = 20
CHANGED_BACK_WITHIN = timedelta(days=2)
# Under this many changes a rate says little, so no percentage is given.
MIN_FOR_PERCENT = 10

_TRACKED = (A.STATUS, A.DUE_DATE, A.DESCRIPTION)
_APP_KINDS = ("oauth", "api_key")
_PERSON_KIND = "app"
_CLOSED = "Closed"

MEASURES = (
    "closes_reopened",
    "status_changed_back",
    "due_date_changed_back",
    "bodies_restored",
    "bodies_edited",
    "calls_refused",
    "sessions_without_completion_comment",
)
# The measures that are a person changing an app's change; the summary line adds these up.
_CHANGED_BY_PERSON = MEASURES[:5]

WORDING = (
    "A later change by a person may be new information rather than a correction: say "
    "'changed by a person', never 'wrong'. Only the member's own apps are counted."
)


class BadArgument(ValueError):
    pass


def label_of(via: Any) -> str | None:
    """The app a `via` names, as the Agent Activity tab labels it, or None (not an app)."""
    if not isinstance(via, dict):
        return None
    kind = via.get("kind")
    if kind == "api_key":
        return "api_key"
    if kind == "oauth":
        app = via.get("app")
        return app if app in (APP_CLAUDE, APP_CHATGPT) else "other_app"
    return None


def window_days(value: Any) -> int:
    if value in (None, ""):
        return DEFAULT_DAYS
    try:
        days = int(value)
    except (TypeError, ValueError):
        days = -1
    if days not in WINDOWS:
        raise BadArgument(f"days must be one of {', '.join(str(w) for w in WINDOWS)}.")
    return days


def agent_arg(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if value not in AGENTS:
        raise BadArgument(f"agent must be one of {', '.join(AGENTS)}.")
    return value


def _empty_row(agent: str) -> dict[str, Any]:
    return {"agent": agent, **{m: {"count": 0, "of": 0} for m in MEASURES}}


def _value(raw: Any) -> Any:
    """A stored status or date as compared: JSON scalars as they are, '' and None as None."""
    return None if raw in ("", None) else raw


def build(
    *,
    viewer_id: Any,
    team_id: str,
    days: int = DEFAULT_DAYS,
    agent: str | None = None,
    project_id: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or timezone.now()
    since = now - timedelta(days=days)
    rows: dict[str, dict[str, Any]] = {}

    def row(label: str) -> dict[str, Any]:
        return rows.setdefault(label, _empty_row(label))

    own, later, capped = _task_rows(viewer_id, team_id, since, project_id)
    changed_ids: dict[str, set] = defaultdict(set)
    items = _score(own, later, row, agent, changed_ids)
    if project_id is None:
        # The call log has no project, so a project filter leaves refused calls and sessions out.
        _calls(viewer_id, team_id, since, row, agent)

    out_rows = [rows[a] for a in AGENTS if a in rows and (agent is None or a == agent)]
    for r in out_rows:
        r["changes"] = _base(r)
        r["changed"] = len(changed_ids[r["agent"]])
        r["summary"] = _summary(r, r["changed"])
    items.sort(key=lambda i: i["changed_by_person_at"], reverse=True)
    items = items[:MAX_ITEMS]
    _add_display_ids(items)
    for item in items:
        for key in ("agent_changed_at", "changed_by_person_at"):
            item[key] = item[key].isoformat()
    return {
        "window": {"days": days, "since": since.isoformat(), "until": now.isoformat()},
        "agents": out_rows,
        "items": items,
        "capped": capped,
        "wording": WORDING,
    }


def _task_rows(viewer_id: Any, team_id: str, since: datetime, project_id: int | None = None):
    """The caller's app rows in the window, and the later rows of the same tasks, per task."""
    small = Case(
        When(action_type=A.DESCRIPTION, then=Value(None)),
        default=F("old_value"),
        output_field=JSONField(),
    )
    small_new = Case(
        When(action_type=A.DESCRIPTION, then=Value(None)),
        default=F("new_value"),
        output_field=JSONField(),
    )
    visible = _visible_tasks(viewer_id, team_id)
    if project_id is not None:
        visible = visible.filter(project_id=project_id)
    own = list(
        TaskActivity.objects.filter(
            Q(team_id=team_id) | Q(team__isnull=True),
            actor_id=viewer_id,
            ts_created_at__gte=since,
            action_type__in=_TRACKED,
            metadata__via__kind__in=_APP_KINDS,
            task_id__in=visible.values("task_id"),
        )
        .exclude(metadata__has_key="closedByPrMerge")
        .exclude(metadata__has_key="derivedFromDependencies")
        .exclude(metadata__has_key="cascade")
        .annotate(
            old=small,
            new=small_new,
            kept=KeyTextTransform("previousBodyKept", "metadata"),
        )
        .order_by("-ts_created_at", "-activity_id")
        .values(
            "activity_id",
            "task_id",
            "action_type",
            "old",
            "new",
            "kept",
            "metadata__via",
            "ts_created_at",
        )[: SCAN_LIMIT + 1]
    )
    capped = len(own) > SCAN_LIMIT
    own = own[:SCAN_LIMIT]
    if not own:
        return [], {}, capped
    later_rows = list(
        TaskActivity.objects.filter(
            task_id__in={r["task_id"] for r in own},
            ts_created_at__gte=since,
            action_type__in=_TRACKED,
        )
        .exclude(metadata__has_key="derivedFromDependencies")
        .exclude(metadata__has_key="cascade")
        .annotate(
            new=small_new,
            k_kind=KeyTextTransform("kind", KeyTextTransform("via", "metadata")),
            restored_from=KeyTextTransform("restoredFrom", "metadata"),
        )
        .order_by("task_id", "ts_created_at", "activity_id")
        .values(
            "activity_id",
            "task_id",
            "action_type",
            "new",
            "k_kind",
            "restored_from",
            "actor_id",
            "ts_created_at",
        )[: LATER_LIMIT + 1]
    )
    capped = capped or len(later_rows) > LATER_LIMIT
    later: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for r in later_rows[:LATER_LIMIT]:
        later[(r["task_id"], r["action_type"])].append(r)
    return own, later, capped


def _next_after(seq: list[dict], activity: dict) -> dict | None:
    """The first row of `seq` (in time order) after `activity`; a binary search, so a busy task
    costs log n per row."""
    i = bisect_right(
        seq,
        (activity["ts_created_at"], activity["activity_id"]),
        key=lambda r: (r["ts_created_at"], r["activity_id"]),
    )
    return seq[i] if i < len(seq) else None


def _score(
    own: list[dict], later: dict, row, agent: str | None, changed_ids: dict[str, set]
) -> list[dict]:
    """Count each measure on the rows, fill `changed_ids` (per app, the app's rows a person
    changed in any of the ways counted) and return the counted items."""
    items: list[dict] = []
    restores: dict[int, dict] = {}
    for seq in later.values():
        for r in seq:
            if r["k_kind"] == _PERSON_KIND and str(r["restored_from"] or "").isdigit():
                restores.setdefault(int(r["restored_from"]), r)

    def hit(measure: str, label: str, mine: dict, fix: dict) -> None:
        row(label)[measure]["count"] += 1
        changed_ids[label].add(mine["activity_id"])
        gap = fix["ts_created_at"] - mine["ts_created_at"]
        items.append(
            {
                "measure": measure,
                "agent": label,
                "task_id": mine["task_id"],
                "agent_activity_id": mine["activity_id"],
                "person_activity_id": fix["activity_id"],
                "agent_changed_at": mine["ts_created_at"],
                "changed_by_person_at": fix["ts_created_at"],
                "hours_between": round(gap.total_seconds() / 3600, 1),
            }
        )

    for mine in own:
        label = label_of(mine["metadata__via"])
        if label is None or (agent is not None and label != agent):
            continue
        seq = later.get((mine["task_id"], mine["action_type"]), [])
        nxt = _next_after(seq, mine)
        by_person = nxt is not None and nxt["k_kind"] == _PERSON_KIND
        soon = by_person and nxt["ts_created_at"] - mine["ts_created_at"] <= CHANGED_BACK_WITHIN
        action = mine["action_type"]
        if action == A.STATUS and mine["new"] == _CLOSED:
            row(label)["closes_reopened"]["of"] += 1
            if by_person and nxt["new"] != _CLOSED:
                hit("closes_reopened", label, mine, nxt)
        elif action in (A.STATUS, A.DUE_DATE):
            measure = "status_changed_back" if action == A.STATUS else "due_date_changed_back"
            row(label)[measure]["of"] += 1
            if soon and _value(nxt["new"]) == _value(mine["old"]):
                hit(measure, label, mine, nxt)
        elif action == A.DESCRIPTION and str(mine["kept"]).lower() == "true":
            row(label)["bodies_restored"]["of"] += 1
            row(label)["bodies_edited"]["of"] += 1
            if (fix := restores.get(mine["activity_id"])) is not None:
                hit("bodies_restored", label, mine, fix)
            if soon:
                hit("bodies_edited", label, mine, nxt)
    return items


def _calls(viewer_id: Any, team_id: str, since: datetime, row, agent: str | None) -> None:
    # Reads over REST are left out: they are only recorded when they succeed, so they would make the
    # share of refused calls look smaller.
    calls = AgentCall.objects.filter(user_id=viewer_id, team_id=team_id, ts__gte=since).exclude(
        tool__in=REST_TOOLS
    )
    totals = calls.values("credential_kind", "app_family").annotate(
        n=Count("pk"), refused=Count("pk", filter=Q(outcome__in=agent_sessions.REFUSED))
    )
    for t in totals:
        label = agent_sessions.agent_label(t["credential_kind"], t["app_family"])
        if agent is not None and label != agent:
            continue
        row(label)["calls_refused"]["of"] += t["n"]
        row(label)["calls_refused"]["count"] += t["refused"]
    ok = Q(outcome=OUTCOME_OK)
    sessions = (
        calls.exclude(run_id="")
        .values("run_id", "credential_kind", "app_family")
        .annotate(
            changed=Count("pk", filter=ok & Q(op__in=(OP_WRITE, OP_DELETE))),
            commented=Count("pk", filter=ok & Q(tool__in=agent_sessions.COMMENT_TOOLS)),
        )
        .filter(changed__gt=0)
    )
    for s in sessions:
        label = agent_sessions.agent_label(s["credential_kind"], s["app_family"])
        if agent is not None and label != agent:
            continue
        slot = row(label)["sessions_without_completion_comment"]
        slot["of"] += 1
        if s["commented"] == 0:
            slot["count"] += 1


def _base(r: dict[str, Any]) -> int:
    """The app's changes: each counted once (a body rewrite is the base of two measures)."""
    return sum(r[m]["of"] for m in _CHANGED_BY_PERSON if m != "bodies_restored")


def _summary(r: dict[str, Any], changed: int) -> str:
    """`changed` is the number of distinct app changes a person changed in any counted way."""
    of = _base(r)
    line = f"Changed by a person soon after: {changed} of {of} changes"
    if of >= MIN_FOR_PERCENT:
        line += f" ({round(100 * changed / of)}%)"
    return line + "."


def _add_display_ids(items: list[dict]) -> None:
    if not items:
        return
    tasks = {
        t.task_id: t
        for t in TaskMaster.objects.filter(
            task_id__in={i["task_id"] for i in items}
        ).select_related("project")
    }
    for item in items:
        task = tasks.get(item["task_id"])
        item["display_id"] = task.display_id if task else f"#{item['task_id']}"
        item["project_id"] = task.project_id if task else None
