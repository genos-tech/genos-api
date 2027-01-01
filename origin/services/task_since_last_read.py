"""What changed on a task since the caller's own AI app last read it (MIP-3287), for MCP `get_task`.

An agent is told to look at what changed before it acts on a task. This answers that without the
agent keeping anything: the time of the caller's last read of the task is taken from the agent call
log (`AgentCall`), and the task's own history is read from there.

**Whose reads count.** Only the caller's: the same person, team, credential (kind and id) and app
family, tool `get_task`, a successful read of this task. A teammate's reads, another app's, another
key's and `get_task_history` reads are not used (MIP-2833 decision D3: a session's reads are private
to the person whose agent made them). The call being answered has no row yet (the log writes after
the response), so it never counts as its own earlier read.

**States.** `first_look` (no earlier read on record, which is also what a read older than
`RETENTION_DAYS` looks like), `no_read_log` (the log is off, so nothing is known), `no_changes`,
`changes`.

**Honest limits.** The log keeps one row for repeated reads of a task within ten minutes
(`agent_calls.COLLAPSE_WINDOW`) and that row holds the FIRST read's time: when it stood for several
reads the answer says `approximate` (a change made in those minutes may be listed again). The row's
time is also written just after the read, so `SLACK` is taken off it.

**Shown as `get_task_history` shows it.** Rows go through `history_entries` (fenced text, names a
reader may not see cut, another member's key name reduced to its kind) and are then shortened like
`compact: true`. Every row says who made it: `made_by` is `person`, `agent` (an AI app, or Genos's
own assistant) or `automation` (a rule, a PR merge, a dependency flip, GitHub, a comment Genos posted
itself).

**Bounded.** At most `MAX_COMMENTS` comments and `MAX_CHANGES` field changes are listed; body edits
are one line; anything else is counted. `more` says how many rows were left out and `rest` names the
history call for them. A constant number of queries however long the history is.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from origin.middleware.current_user import get_current_source
from origin.models.common.agent_call_models import (
    APP_OTHER,
    CREDENTIAL_API_KEY,
    OP_READ,
    OUTCOME_OK,
    AgentCall,
)
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskComments
from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.agent.tools.base import ToolContext, wrap_workspace_content
from origin.search_engine.agent.tools.get_task_history import history_entries
from origin.search_engine.text_extraction import extract_text
from origin.services import agent_calls, briefing, task_questions
from origin.services.mcp_client_family import COUNTED_FAMILIES
from origin.views.public.mcp.history_compact import _short_row

#: The log row's time trails the read by a moment: look this far before it.
SLACK = timedelta(seconds=5)
MAX_COMMENTS = 5
MAX_CHANGES = 8
MAX_ANSWERS = 5
#: Rows looked at; a longer history is counted, not read.
SCAN_LIMIT = 40
READ_TOOL = "get_task"

STATE_FIRST_LOOK = "first_look"
STATE_NO_LOG = "no_read_log"
STATE_NO_CHANGES = "no_changes"
STATE_CHANGES = "changes"

_T = TaskActivityActionType
_CHANGE_ACTIONS = frozenset(
    {
        _T.STATUS,
        _T.CUSTOM_STATUS,
        _T.CLOSED,
        _T.REOPENED,
        _T.DELETED,
        _T.PRIORITY,
        _T.DUE_DATE,
        _T.START_DATE,
        _T.ASSIGNEE,
        _T.TITLE,
        _T.PARENT,
        _T.MILESTONE_LINK,
    }
)
_AGENT_VIA = frozenset({"api_key", "oauth", "agent"})
_AUTOMATION_VIA = frozenset({"rule", "pr_merge", "dependencies", "github"})

_REST = "Call `get_task_history` with `task_id` and `since` = `last_read_at` for the rest."
_NOTE_NO_LOG = (
    "Reads are not recorded here, so what changed since your last read is unknown: "
    "use `get_task_history` with `since`."
)
_NOTE_APPROXIMATE = (
    "Reads of this task within ten minutes of `last_read_at` are merged in the log, so a change "
    "made in that time may be listed again."
)


def caller_credential() -> tuple[str, str, str] | None:
    """`(credential_kind, credential_id, app_family)` of the MCP call in progress, in the words
    the call log writes them (`agent_calls._credential_facts`), or None when it is not a key or a
    connected app."""
    via = get_current_source()
    if not isinstance(via, dict):
        return None
    if via.get("kind") == "api_key" and via.get("key_id"):
        # A key's rows say `other` whatever app the key belongs to (see `_credential_facts`).
        return CREDENTIAL_API_KEY, str(via["key_id"])[:40], APP_OTHER
    if via.get("kind") == "oauth" and via.get("connection_id"):
        app = via.get("app")
        return (
            "oauth",
            str(via["connection_id"])[:40],
            app if app in COUNTED_FAMILIES else APP_OTHER,
        )
    return None


def last_read(
    task_id: int, user_id: str, team_id: str, credential: tuple[str, str, str]
) -> tuple[Any, int] | None:
    """`(time, count)` of the caller's newest successful read of the task by this credential."""
    kind, ident, family = credential
    return (
        AgentCall.objects.filter(
            user_id=user_id,
            team_id=team_id,
            credential_kind=kind,
            credential_id=ident,
            app_family=family,
            tool=READ_TOOL,
            op=OP_READ,
            outcome=OUTCOME_OK,
            targets=[{"type": "task", "id": str(task_id)}],
        )
        .order_by("-ts", "-id")
        .values_list("ts", "count")
        .first()
    )


def made_by(via: Any) -> str:
    kind = via.get("kind") if isinstance(via, dict) else None
    if kind in _AGENT_VIA:
        return "agent"
    if kind in _AUTOMATION_VIA:
        return "automation"
    return "person"


def _by_genos(metadata: Any) -> bool:
    """A comment no person sent: Genos's own note (a merged pull request, a report, a notice). Its
    history row records that it had no sender, and usually no `via` either: a webhook or a job wrote
    it. A row from before the sender was recorded says nothing."""
    return isinstance(metadata, dict) and metadata.get("senderId", "") is None


def _answers_since(task_id: int, since: Any, ctx: ToolContext) -> list[dict[str, Any]]:
    """Answers to agent questions on this task since `since` (MIP-3285, MIP-3306).

    The caller has already read the task, so its questions and answers are theirs to see, exactly
    as `get_task` shows them (`questions`): same row shape, text fenced, an answer's `via` reduced
    for anyone but whoever recorded it. Newest first, at most `MAX_ANSWERS + 1` (the extra one lets
    the caller count what it leaves out). One query. Nothing while `AGENT_QUESTIONS` is off.
    """
    if not task_questions.enabled():
        return []
    rows = list(
        task_questions._live(
            TaskQuestion.objects.filter(task_id=task_id, answered_at__gt=since - SLACK)
        ).order_by("-answered_at")[: MAX_ANSWERS + 1]
    )
    out = []
    for q in rows:
        row = task_questions._row(q, ctx, None)
        row["made_by"] = made_by(q.answer_via)
        out.append(row)
    return out


def _shape(entry: dict[str, Any], credential: tuple[str, str, str], viewer_id: str) -> dict:
    via = entry.get("via")
    out = _short_row(entry)
    out["made_by"] = made_by(via)
    actor = entry.get("actor") or {}
    own = (
        str(actor.get("user_id")) == str(viewer_id)
        and isinstance(via, dict)
        and credential[1] in (via.get("key_id"), via.get("connection_id"))
    )
    if own:
        out["yours"] = True
    return out


def _comment_excerpts(task_id: int, ids: list[int]) -> dict[int, str]:
    rows = TaskComments.objects.filter(task_id=task_id, comment_id__in=ids, is_deleted=False)
    return {
        cid: wrap_workspace_content(briefing._snippet(extract_text(body)))
        for cid, body in rows.values_list("comment_id", "comment_body")
    }


def since_last_read(
    task_id: int, project_id: int | None, ctx: ToolContext
) -> dict[str, Any] | None:
    """The block for `get_task`, or None when the caller is not an AI app credential."""
    credential = caller_credential()
    if credential is None:
        return None
    if not agent_calls.enabled():
        return {"state": STATE_NO_LOG, "last_read_at": None, "note": _NOTE_NO_LOG}
    found = last_read(task_id, ctx.user_id, ctx.team_id, credential)
    if found is None:
        return {"state": STATE_FIRST_LOOK, "last_read_at": None}
    read_at, count = found
    out: dict[str, Any] = {"state": STATE_NO_CHANGES, "last_read_at": read_at.isoformat()}
    if count > 1:
        out["approximate"] = True
        out["note"] = _NOTE_APPROXIMATE

    rows = list(
        TaskActivity.objects.filter(task_id=task_id, ts_created_at__gt=read_at - SLACK)
        .select_related("actor")
        .order_by("-ts_created_at", "-activity_id")[: SCAN_LIMIT + 1]
    )
    total = len(rows)
    if total > SCAN_LIMIT:
        rows = rows[:SCAN_LIMIT]
        total = TaskActivity.objects.filter(
            task_id=task_id, ts_created_at__gt=read_at - SLACK
        ).count()

    comment_rows: list[TaskActivity] = []
    change_rows: list[TaskActivity] = []
    body_rows: list[TaskActivity] = []
    other = 0
    for row in rows:
        if row.action_type == _T.COMMENT_ADDED:
            comment_rows.append(row)
        elif row.action_type in _CHANGE_ACTIONS:
            change_rows.append(row)
        elif row.action_type == _T.DESCRIPTION:
            body_rows.append(row)
        else:
            other += 1
    shown_comments = comment_rows[:MAX_COMMENTS]
    shown_changes = change_rows[:MAX_CHANGES]
    selected = shown_comments + shown_changes + body_rows
    shaped = {
        r.activity_id: _shape(e, credential, ctx.user_id)
        for r, e in zip(selected, history_entries(selected, ctx.user_id, project_id))
    }

    if shown_comments:
        ids = [
            int(c)
            for r in shown_comments
            if str(c := (r.metadata or {}).get("commentId")).isdigit()
        ]
        excerpts = _comment_excerpts(task_id, ids) if ids else {}
        comments = []
        for r in shown_comments:
            row = shaped[r.activity_id]
            if _by_genos(r.metadata):
                row["made_by"] = "automation"
            cid = row.get("comment_id")
            for key in ("action", "old_value", "new_value"):
                row.pop(key, None)
            if cid in excerpts:
                row["excerpt"] = excerpts[cid]
            else:
                row["deleted"] = True
            comments.append(row)
        out["comments"] = comments
    if shown_changes:
        out["changes"] = [shaped[r.activity_id] for r in shown_changes]
    if body_rows:
        newest = shaped[body_rows[0].activity_id]
        out["body_edited"] = {
            "at": newest["at"],
            "by": sorted(
                {
                    f"{shaped[r.activity_id].get('by')} ({shaped[r.activity_id]['made_by']})"
                    for r in body_rows
                }
            ),
        }
    answers = _answers_since(task_id, read_at, ctx)
    if answers:
        out["answers"] = answers[:MAX_ANSWERS]
    if other:
        out["other_changes"] = other

    left_out = (len(comment_rows) - len(shown_comments)) + (len(change_rows) - len(shown_changes))
    left_out += total - len(rows)
    left_out += len(answers) - len(answers[:MAX_ANSWERS])
    if left_out:
        out["more"] = left_out
        out["rest"] = _REST
    if comment_rows or change_rows or body_rows or answers or other or total > len(rows):
        out["state"] = STATE_CHANGES
    return out
