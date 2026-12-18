"""`agents_recently_on_it` on `get_task` (MIP-3283), MCP only.

An `augment` of `get_task`: it runs after the registry tool, so the tool's access check has already
decided that the caller may read the task, and it only adds a field. The in-app agent shares
`get_task` and is left as it was. The rules (who is shown, the window, privacy) are
`origin/services/task_presence.py`. The field is absent when no other AI session worked on the task
in the last 30 minutes. The caller's own current session is left out, and so is any call of the
caller's own credential that cannot clearly be told from another window (MIP-3293).
"""

from __future__ import annotations

from origin.middleware.current_user import get_current_run_id, get_current_run_scope
from origin.search_engine.agent.tools import ToolContext
from origin.services import agent_calls, task_presence

FIELD = "agents_recently_on_it"
#: Added to `get_task`'s description.
DESCRIPTION = (
    "`agents_recently_on_it` (only when there is one) lists AI sessions that touched this task in "
    "the last 30 minutes (`app`, `user_name`, `last_seen`, `last_op`, `is_you` for your own other "
    "session): a hint from the call log, not a lock, and a session may have stopped. If unsure "
    "whether someone is still on it, ask the person; do not wait, and never change the task's "
    "status because of it."
)


def with_agents_recently_on_it(payload: dict, args: dict, mcp_args: dict, ctx: ToolContext) -> dict:
    """`get_task`: the other sessions on the task. Never fails the read."""
    if "comment_id" in mcp_args or not isinstance(payload, dict):
        return payload
    try:
        run_id = get_current_run_id()
        scope = get_current_run_scope()
        own_credential = live_runs = None
        if scope is not None and not scope[3]:
            # A synthetic session (no conversation id): the run id is only as stable as the cache
            # entry, so the caller's own credential shows only for a clearly other window.
            kind, credential_id, client, _by_conversation = scope
            own_credential = (kind, str(credential_id))
            live_runs = agent_calls.window_runs(kind, credential_id, client) - {run_id}
        sessions = task_presence.presence_for_task(
            payload.get("task_id"),
            ctx.user_id,
            ctx.team_id,
            exclude_run_id=run_id,
            own_credential=own_credential,
            live_runs=live_runs,
            already_readable=True,
        )
    except Exception:  # noqa: BLE001 - a hint must never break the read
        return payload
    return {**payload, FIELD: sessions} if sessions else payload
