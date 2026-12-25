"""`get_task_history` tool — one task's change history, newest first.

Reads `TaskActivity`, which the task signals already write for every
change (`origin/signals/task_signals.py`). Each entry says what changed,
from what to what, who did it, when, and **how it arrived** — the app,
the in-app agent, or an API key (named on the asking user's own writes only:
another member's key shows by its kind), so an unattended MCP write
can be told apart from a UI edit by the same person. Changes nobody made by
hand are labelled too: a PR-merge auto-close (no actor, the webhook is
unauthenticated) and the dependency-derived Open↔Blocked flip.

A description edit is recorded without a diff (the body lives on the task
itself), so it reads "description edited" with no old/new values.

A custom-field change is one entry per field: `field` is the field's name
as it was when the change was made, and the values are resolved — option
labels for a tag field, the username for a member field.

Which `old_value` / `new_value` are fenced (MIP-867): the text a person typed
— a title, a username, an attachment's file name, a custom-field value, a tag,
a relation's label, and a status / priority / effort outside the product's own
set. What the model passes back to a write tool stays bare: ids, display ids,
dates, booleans and the known enum values. The model-side fence can't tell the
two apart by key, so it is done here (`model_fence.FENCED_IN_TOOL`).

A change a project rule made (MIP-2498) is `via: {kind: "rule", rule_name}` behind
`SEARCH_ENGINE["AGENT_HISTORY_RULES"]` (MIP-2522, default off; off, it reads `unknown` as before),
and a rule that was not applied says why in `reason`. The name is the one the history rows
snapshotted (`metadata.ruleName`), which the app's own history shows every reader of the task;
the rule's current row is never read. The reason is the public code the row holds
(`automation_rules.public_reason`), in the app's words.

ACL contract: same gate as `fetch_task` — tenant guard on
`ctx.team_id`, then `task_acl_user_ids` (project member, assignee or
reporter).
"""

from __future__ import annotations

from datetime import datetime, time
from datetime import timezone as dt_timezone
from typing import Any

from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.acl import task_acl_user_ids
from origin.search_engine.agent.parity import flag_on
from origin.search_engine.agent.tools import task_access
from origin.search_engine.agent.tools.base import (
    Tool,
    ToolContext,
    ToolError,
    ToolForbidden,
    wrap_workspace_content,
)
from origin.search_engine.agent.tools.project_gone import in_deleted_project
from origin.search_engine.agent.tools.project_scope import open_from_here
from origin.search_engine.agent.tools.task_enums import (
    VALID_EFFORTS,
    VALID_PRIORITIES,
    VALID_STATUSES,
)
from origin.services.history_labels import HistoryLabels
from origin.views.public.mcp.via_privacy import via_for_viewer

RULES_FLAG = "AGENT_HISTORY_RULES"
_AUTOMATION_ACTIONS = (
    TaskActivityActionType.AUTOMATION_APPLIED,
    TaskActivityActionType.AUTOMATION_REFUSED,
)
# Why a rule was not applied, by the code the history row holds: the app's English words
# (`automation.reasons` in genos-frontend), so the model and the member are told the same.
_REFUSAL_REASONS = {
    "destination": "the task cannot move to the rule's destination project",
    "owner": "the rule's owner can no longer run it",
    "plan": "the rule owner's plan does not include automation rules",
    "nested": "a sub-task only moves with its parent",
    "rate_limited": "rules have acted on this task too often in a short time",
    "error": "something went wrong",
    "bad_status": "the status the rule sets is no longer available",
    "assignee_not_allowed": "the person the rule assigns cannot be assigned there",
    "too_many_tasks": "the milestone has more than 200 tasks, too many for a rule to move",
}
# A milestone's row carries `milestoneId`: "the task" would be wrong there.
_MILESTONE_REFUSAL_REASONS = {
    "destination": "the milestone cannot move to the rule's destination project",
    "rate_limited": "rules have acted on this milestone too often in a short time",
}

_DEFAULT_LIMIT = 30
_MAX_LIMIT = 100

# Relation-id fields: the raw values are primary keys, so prefer the
# label the signal stored alongside them in `metadata`.
_LABELLED_FIELDS = {"parent_task_id", "milestone_id", "sprint_id", "project_id"}
# Rows whose old/new values are user-authored text. Wrapped so the model
# treats them as data, never as instructions.
_FREE_TEXT_ACTIONS = {TaskActivityActionType.TITLE, TaskActivityActionType.CREATED}
# Rows whose old/new values are raw user ids, shown as usernames. A username
# is typed by its owner (up to 50 characters), so it is wrapped; an id that
# resolves to no one stays a bare id.
_USER_ACTIONS = {TaskActivityActionType.ASSIGNEE, TaskActivityActionType.REPORTER}
# Rows whose old/new value is the uploaded file's name, typed by the uploader.
_FILENAME_ACTIONS = {
    TaskActivityActionType.ATTACHMENT_ADDED,
    TaskActivityActionType.ATTACHMENT_REMOVED,
}
# Rows whose values are enums the model passes back to `update_task` /
# `create_task` verbatim, so they stay bare. But the column is a plain
# CharField and the REST API saves a value outside the set (see the note in
# `update_task`), so a member can put free text here: anything outside the
# product's own vocabulary is wrapped like any other user text.
_ENUM_VOCABULARY = {
    TaskActivityActionType.STATUS: VALID_STATUSES | {"Deleted"},
    TaskActivityActionType.PRIORITY: VALID_PRIORITIES,
    TaskActivityActionType.EFFORT: VALID_EFFORTS,
}


def _enum_or_fenced(action_type: str, value: Any) -> Any:
    """`value` as it is when it is one of the action's known enum values (the
    model passes those back), wrapped when it is any other string."""
    if isinstance(value, str) and value not in _ENUM_VOCABULARY[action_type]:
        return wrap_workspace_content(value)
    return value


# The kinds of `via` the in-app model has always been shown. A new kind of credential
# (a connected app, MIP-1078) is stored as its own kind, but anything that changes what
# this tool returns changes what the model sees, and that waits for the December eval:
# until then it is shown as the nearest thing it already knows, an API key.
_SHOWN_VIA_KINDS = frozenset({"app", "agent", "api_key", "pr_merge", "dependencies", "github"})


def _shown_via(via: dict[str, Any]) -> dict[str, Any]:
    kind = via.get("kind")
    if kind == "api_key":
        # The app family is for the web client's icon; the model reads what it always did.
        return {k: v for k, v in via.items() if k != "app"}
    if kind in _SHOWN_VIA_KINDS:
        return via
    if kind == "oauth":
        # The name a client gave itself when it registered: not ours, so fenced like any
        # other text a stranger wrote, and short.
        name = str(via.get("client_name") or "connected app")[:60]
        return {
            "kind": "api_key",
            "key_id": via.get("connection_id"),
            "key_name": wrap_workspace_content(name),
            "key_prefix": None,
        }
    return {"kind": "unknown"}


def _rule_id(row: TaskActivity) -> int | None:
    """The rule that wrote `row`, when one did."""
    via = (row.metadata or {}).get("via")
    if isinstance(via, dict) and via.get("kind") == "rule":
        rule_id = via.get("rule_id")
        return rule_id if isinstance(rule_id, int) else None
    return None


def rule_names(rows: list[TaskActivity]) -> dict[int, str]:
    """`{activity_id: name}` for the rows a rule wrote that do not carry its name themselves (the
    ordinary status, assignee, … rows), read from the same task's `automation_applied` rows. One
    query at most, none when the flag is off or no row needs it.

    The rule's row is never read: a reader of the task may not be on the rule's project, and the
    history already holds the name it had. A row whose task has no such snapshot (a sub-task a
    rule moved along with its parent) stays unnamed."""
    if not flag_on(RULES_FLAG):
        return {}
    need = [r for r in rows if _rule_id(r) is not None and not (r.metadata or {}).get("ruleName")]
    if not need:
        return {}
    snapshots: dict[tuple[int, int], list[tuple[int, str]]] = {}
    for task_id, activity_id, metadata in (
        TaskActivity.objects.filter(
            task_id__in={r.task_id for r in need},
            action_type__in=_AUTOMATION_ACTIONS,
            metadata__ruleId__in=list({_rule_id(r) for r in need}),
        )
        .order_by("activity_id")
        .values_list("task_id", "activity_id", "metadata")
    ):
        if name := metadata.get("ruleName"):
            snapshots.setdefault((task_id, metadata["ruleId"]), []).append((activity_id, name))
    out = {}
    for row in need:
        seen = snapshots.get((row.task_id, _rule_id(row)))
        if seen:
            # The run's own row is written after its changes; a renamed rule keeps the old name
            # on the changes it made under it.
            out[row.activity_id] = next(
                (name for activity_id, name in seen if activity_id > row.activity_id), seen[-1][1]
            )
    return out


def _via(row: TaskActivity, names: dict[int, str] | None = None) -> dict[str, Any]:
    """How the change arrived. `metadata.via` is stamped by `_record`;
    rows written before it existed, and system writes, have none. `names` is `rule_names`."""
    meta = row.metadata or {}
    if meta.get("closedByPrMerge"):
        return {"kind": "pr_merge", "pr_url": meta.get("prUrl")}
    if meta.get("derivedFromDependencies"):
        return {"kind": "dependencies"}
    if row.action_type in (
        TaskActivityActionType.PR_LINKED,
        TaskActivityActionType.PR_COMMENT_ADDED,
    ):
        return {"kind": "github", "github_user": meta.get("github_username")}
    via = meta.get("via")
    if isinstance(via, dict) and via.get("kind"):
        if via["kind"] == "rule" and flag_on(RULES_FLAG):
            name = meta.get("ruleName") or (names or {}).get(row.activity_id)
            # The name is typed by whoever manages the rule, so it is fenced.
            return {
                "kind": "rule",
                **({"rule_name": wrap_workspace_content(str(name))} if name else {}),
            }
        return _shown_via(via)
    return {"kind": "unknown"}


def _custom_field_value(row: TaskActivity, side: str) -> Any:
    """The resolved value the signal snapshotted. Every custom value is
    user-authored — free text, a date typed in, option labels, a
    username — so each string is wrapped."""
    meta = row.metadata or {}
    raw = row.old_value if side == "old" else row.new_value
    label = meta.get(f"{side}Label", raw)
    if label is None:
        return None
    if isinstance(label, list):
        return [wrap_workspace_content(str(item)) for item in label]
    return wrap_workspace_content(str(label))


def _value(row: TaskActivity, side: str, usernames: dict[str, str]) -> Any:
    meta = row.metadata or {}
    raw = row.old_value if side == "old" else row.new_value
    # A description row may carry the whole PREVIOUS body (MIP-738), kept so it
    # can be restored. It is never handed to the model: it is a document, and
    # one that was replaced, possibly because it held an injection. The entry
    # says the body changed and that a previous one is `restorable`, nothing
    # more.
    if row.action_type == TaskActivityActionType.DESCRIPTION:
        return None
    if row.action_type == TaskActivityActionType.CUSTOM_FIELD:
        return _custom_field_value(row, side)
    if row.field_name in _LABELLED_FIELDS and raw is not None:
        if display_id := meta.get(f"{side}DisplayId"):
            return display_id
        # A title / sprint name — user-authored, so wrapped like one.
        if label := meta.get(f"{side}Label"):
            return wrap_workspace_content(label)
    if row.action_type in _USER_ACTIONS and raw is not None:
        username = usernames.get(str(raw))
        return wrap_workspace_content(username) if username else raw
    if isinstance(raw, str) and row.action_type in _FREE_TEXT_ACTIONS:
        return wrap_workspace_content(raw)
    if isinstance(raw, str) and row.action_type in _FILENAME_ACTIONS:
        return wrap_workspace_content(raw)
    if row.action_type in _ENUM_VOCABULARY:
        return _enum_or_fenced(row.action_type, raw)
    if isinstance(raw, dict) and row.action_type == TaskActivityActionType.CREATED:
        return {
            k: (
                wrap_workspace_content(v)
                if k == "title" and isinstance(v, str)
                else _enum_or_fenced(TaskActivityActionType.STATUS, v)
                if k == "status"
                else v
            )
            for k, v in raw.items()
        }
    # Tag names are typed by users; flatten `[{"tagName": …}]` to the
    # names, each wrapped like any other user-authored text.
    if isinstance(raw, list) and row.action_type == TaskActivityActionType.TAGS:
        return [
            wrap_workspace_content(str(tag.get("tagName") if isinstance(tag, dict) else tag))
            for tag in raw
        ]
    return raw


def _field(row: TaskActivity) -> Any:
    if row.action_type == TaskActivityActionType.CUSTOM_FIELD:
        # A project's own field name — typed by a user, so wrapped.
        name = (row.metadata or {}).get("fieldName")
        return wrap_workspace_content(str(name)) if name else row.field_name
    return row.field_name


def _entry(
    row: TaskActivity,
    usernames: dict[str, str],
    viewer_id: Any = None,
    names: dict[int, str] | None = None,
) -> dict[str, Any]:
    actor = row.actor
    entry: dict[str, Any] = {
        "at": row.ts_created_at.isoformat() if row.ts_created_at else None,
        "action": row.action_type,
        "field": _field(row),
        "old_value": _value(row, "old", usernames),
        "new_value": _value(row, "new", usernames),
        "actor": (
            {"user_id": str(actor.id), "username": actor.username} if actor is not None else None
        ),
        # A key or a connected app writes as its owner, so the row's actor is the owner: anyone
        # else reads the kind only (MIP-1470).
        "via": via_for_viewer(_via(row, names), row.actor_id, viewer_id),
    }
    if row.action_type == TaskActivityActionType.AUTOMATION_REFUSED and flag_on(RULES_FLAG):
        meta = row.metadata or {}
        code = meta.get("reason")
        if code:
            words = _REFUSAL_REASONS.get(code, str(code))
            if meta.get("milestoneId") is not None:
                words = _MILESTONE_REFUSAL_REASONS.get(code, words)
            entry["reason"] = words
    if row.action_type in (
        TaskActivityActionType.COMMENT_ADDED,
        TaskActivityActionType.COMMENT_EDITED,
        TaskActivityActionType.COMMENT_DELETED,
    ):
        entry["comment_id"] = (row.metadata or {}).get("commentId")
    if row.action_type in (
        TaskActivityActionType.PR_LINKED,
        TaskActivityActionType.PR_UNLINKED,
    ):
        entry["pr_url"] = (row.metadata or {}).get("pr_url")
    if row.action_type == TaskActivityActionType.PR_UNLINKED:
        # A branch-only link has no PR; the repo and branch say which one went.
        meta = row.metadata or {}
        entry["repo"] = meta.get("repo")
        entry["branch"] = meta.get("branch")
    if row.action_type == TaskActivityActionType.DESCRIPTION:
        # Whether the body from before this edit was kept, so it can be put
        # back from the task's history in the app (MIP-738).
        entry["restorable"] = bool((row.metadata or {}).get("previousBodyKept"))
        if entry["restorable"]:
            # What `restore_task_body` takes: the OLD text of this edit is the
            # one that comes back.
            entry["activity_id"] = row.activity_id
    # Carried along by a change to another row (a milestone move, a
    # project move, …) rather than edited on this task directly.
    if cascade := (row.metadata or {}).get("cascade"):
        entry["cascade"] = cascade
    return entry


def parse_since(raw: Any) -> datetime | None:
    """`since` as an aware datetime: a date (start of that day, UTC) or a datetime. Shared with
    `get_progress_history`."""
    if raw in (None, ""):
        return None
    text = str(raw).strip()
    try:
        when = parse_datetime(text)
        if when is None:
            day = parse_date(text)
            when = datetime.combine(day, time.min) if day else None
    except ValueError:  # well formed, but no such day
        when = None
    if when is None:
        raise ToolError(f"`since` must be an ISO date or datetime (got {raw!r}).")
    return when if timezone.is_aware(when) else timezone.make_aware(when, dt_timezone.utc)


def history_entries(
    rows: list[TaskActivity], viewer_id: Any, project_id: int | None
) -> list[dict[str, Any]]:
    """The entries the history answer shows for `rows` (with `actor` loaded), as `viewer_id` may read
    them. Shared with MCP `get_task`'s "changed since your last read" block (MIP-3287)."""
    from origin.models.common.user_models import CustomUser  # noqa: PLC0415

    user_ids = {
        str(v)
        for r in rows
        if r.action_type in _USER_ACTIONS
        for v in (r.old_value, r.new_value)
        if v
    }
    usernames = (
        {
            str(uid): name
            for uid, name in CustomUser.objects.filter(id__in=user_ids).values_list(
                "id", "username"
            )
        }
        if user_ids
        else {}
    )
    # A name this reader may not see (a relation's, a custom field's, a custom status's) is not
    # handed to the model either (MIP-2523, MIP-2532); in memory only.
    labels = HistoryLabels(rows, viewer_id=viewer_id, task_project_id=project_id)
    for r in rows:
        labels.cut(r)
    names = rule_names(rows)
    history = [_entry(r, usernames, viewer_id, names) for r in rows]
    return history


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    raw_task_id = args.get("task_id")
    try:
        task_id = int(raw_task_id)
    except (TypeError, ValueError):
        raise ToolError(f"`task_id` must be an integer (got {raw_task_id!r}).")

    raw_limit = args.get("limit", _DEFAULT_LIMIT)
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        raise ToolError(f"`limit` must be an integer (got {raw_limit!r}).")
    limit = max(1, min(limit, _MAX_LIMIT))
    # MIP-2802: published over MCP only (`McpTool.surface_args`), so the in-app declaration stays.
    since = parse_since(args.get("since")) if ctx.surface == "mcp" else None

    try:
        task = TaskMaster.objects.select_related("project").get(task_id=task_id)
    except TaskMaster.DoesNotExist:
        raise ToolError(f"Task {task_id} not found.")
    # Tenant guard first — never leak data across teams.
    if not open_from_here(ctx, task.team_id, task.project_id):
        # The words of a missing one, so a guessed id does not say which tasks exist in other
        # teams (MIP-1531); the class still counts toward the MCP refusal alarm.
        raise ToolForbidden(f"Task {task_id} not found.")
    # MIP-1590 item 5 (flag `AGENT_PARITY_FOLLOWUPS`): a task of a soft-deleted project reads like a missing one.
    if in_deleted_project(task):
        raise ToolError(f"Task {task_id} not found.")
    allowed = task_acl_user_ids(
        getattr(task, "project_id", None),
        getattr(task, "assignee_id", None),
        getattr(task, "reporter_id", None),
    )
    if ctx.user_id not in allowed:
        raise task_access.unreadable(task, ctx, f"Not authorized to view task {task_id}.")

    # A deleted task's history is still readable — "who deleted this" is
    # exactly the question an audit read exists for.
    activity = TaskActivity.objects.filter(task_id=task_id)
    if since is not None:
        activity = activity.filter(ts_created_at__gte=since)
    rows = list(
        activity.select_related("actor").order_by("-ts_created_at", "-activity_id")[: limit + 1]
    )
    has_more = len(rows) > limit
    rows = rows[:limit]

    history = history_entries(rows, ctx.user_id, task.project_id)

    return {
        "task_id": task.task_id,
        "display_id": task.display_id,
        "history": history,
        "returned_count": len(history),
        "has_more": has_more,
        "__summary__": (
            f"{len(history)} change(s) on {task.display_id}, newest first"
            + (f" since {since.isoformat()}" if since else "")
            + (" (older ones not shown — raise `limit`)" if has_more else "")
        ),
    }


GET_TASK_HISTORY = Tool(
    name="get_task_history",
    description=(
        "One task's change history, newest first: each entry's action and "
        "field, old and new value, who made the change, when, and `via` — "
        "how it arrived (`app`, `agent` for Spotlight, `api_key` (with the "
        "key's name and prefix on your own writes; on other people's writes only "
        "the kind), `pr_merge`, `dependencies` for an automatic Blocked "
        "flip, `github` for a linked PR or PR comment, or `unknown` for "
        "older rows). An entry with `cascade` was carried along by a change "
        "to another row — a milestone or project move, a milestone delete or "
        "sprint change — not edited on this task. Use it for 'who changed this', "
        "'when did this close', or 'why is this Blocked'. A description edit "
        "is listed without its old/new text. A custom-field change "
        "(`custom_field_changed`) names the field in `field`, one entry per field."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "task_id": {"type": "INTEGER", "description": "The task's numeric id."},
            "limit": {
                "type": "INTEGER",
                "description": f"Max entries (default {_DEFAULT_LIMIT}, max {_MAX_LIMIT}).",
            },
        },
        "required": ["task_id"],
    },
    run=_run,
)
