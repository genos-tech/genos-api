"""`compact: true` on `get_task_history` and `get_progress_history` (MIP-2802): a check that costs little.

Agents are told to look at what changed before they act on a task, close it or report on it, so the
answer to that check should be small. Compact keeps what says WHAT changed, WHEN, by WHOM and HOW
it arrived, and drops what a check does not use: user ids, key ids and prefixes, empty values, the
column name that repeats the action, and, in the progress answer, the task's title on every row
(it is listed once per task in `tasks`).

An `augment`, so the in-app agent, which shares the task history tool, is untouched. It runs AFTER
`via_privacy.with_via_owner_only`, which needs `actor.user_id`: what another member may read is
decided there, and this only shortens what is left.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from origin.search_engine.agent.fence import WORKSPACE_TAG, unwrap, wrap

if TYPE_CHECKING:
    from origin.search_engine.agent.tools import ToolContext

ARG = {
    "compact": {
        "type": "boolean",
        "description": (
            "Shorter rows, for a check of what changed: no user or key ids, no empty values. "
            "Default false."
        ),
    }
}

#: Row keys that pass through unchanged when they hold something.
_KEPT = (
    "action",
    "action_type",
    "old_value",
    "new_value",
    "comment_id",
    "reason",
    "cascade",
    "pr_url",
    "repo",
    "branch",
)
_CUSTOM_FIELD = "custom_field_changed"


def _short_via(via: Any) -> str | None:
    """`kind`, with the one name that tells writers apart (a key, an app, a rule), on one line.

    A typed name arrives fenced. The fence then goes around the WHOLE line (MIP-4250): the MCP
    layer takes off a fence only when it is the whole string, and says what it meant."""
    if not isinstance(via, dict) or not via.get("kind"):
        return None
    name = via.get("key_name") or via.get("client_name") or via.get("app") or via.get("rule_name")
    if not name:
        return via["kind"]
    typed = unwrap(name)
    line = f"{via['kind']}: {' '.join(str(name if typed is None else typed).split())}"
    return line if typed is None else wrap(WORKSPACE_TAG, line)


def _short_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"at": row.get("at") or row.get("ts")}
    for key in _KEPT:
        if row.get(key) is not None:
            out[key] = row[key]
    if (row.get("action") or row.get("action_type")) == _CUSTOM_FIELD:
        out["field"] = row.get("field")
    actor = row.get("actor")
    if isinstance(actor, dict):
        out["by"] = actor.get("username")
    via = row.get("via")
    if short := _short_via(via):
        out["via"] = short
        if "pr_url" not in out and via.get("pr_url"):
            out["pr_url"] = via["pr_url"]
    if row.get("restorable"):
        # what `restore_task_body` takes
        out["restorable"] = True
        out["activity_id"] = row.get("activity_id")
    return out


def compact_history(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    wanted = mcp_args.get("compact")
    if not (wanted is True or str(wanted).lower() == "true"):
        return payload
    out = dict(payload)
    if isinstance(payload.get("history"), list):
        out["history"] = [_short_row(r) for r in payload["history"]]
    if isinstance(payload.get("entries"), list):
        tasks: dict[int, dict[str, Any]] = {}
        rows = []
        for entry in payload["entries"]:
            tasks.setdefault(
                entry["task_id"],
                {k: entry.get(k) for k in ("task_id", "display_id", "title")},
            )
            # `task`, not `task_id` + `display_id`: that pair gets a link on every row.
            rows.append({"task": entry.get("display_id"), **_short_row(entry)})
        out["entries"] = rows
        out["tasks"] = list(tasks.values())
    return out
