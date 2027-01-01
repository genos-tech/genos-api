"""`manage_task_repeat` (MIP-4107): set, pause, resume and stop the repeat of a project task.

The same rights and limits as the app: who can edit the task (`task_access.load_task`, as
`update_task`), the archive and View only guard (`ARCHIVE_GUARDED_TOOLS`), and the rules in
`services.task_repeats`, which this calls as `views/task/task_repeat_views.py` does. The catalog
entry is behind `TASK_REPEATS_ENABLED`.
"""

from __future__ import annotations

from typing import Any

from origin.models.common.user_models import CustomUser
from origin.search_engine.agent.tools import register_tool
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.task_access import load_task
from origin.services import task_repeats
from origin.views.public.mcp.task_repeat.read import repeat_of

ACTIONS = ("set", "pause", "resume", "stop")
# The rule's arguments here, and the names the service takes them by.
RULE_ARGS = {
    "frequency": "frequency",
    "weekdays": "weekdays",
    "month_day": "monthDay",
    "days_before": "daysBefore",
}
# The service drops these under another frequency. From the app that cannot happen; from here it
# would save another calendar than the one asked for, and say nothing.
ONLY_WITH = {"weekdays": "weekly", "month_day": "monthly"}


def _in_these_names(message: str) -> str:
    for ours, theirs in RULE_ARGS.items():
        message = message.replace(theirs, ours)
    return message


def _require_matching(given: dict[str, Any]) -> None:
    for name, frequency in ONLY_WITH.items():
        if name in given and given.get("frequency") not in (None, frequency):
            raise ToolError(
                f"`{name}` goes with `frequency: {frequency}`. Send that frequency, or leave "
                f"`{name}` out. Nothing was changed."
            )


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    action = args.get("action")
    if action not in ACTIONS:
        raise ToolError("`action` must be set, pause, resume or stop.")
    task = load_task(args.get("task_id"), ctx, action="change the repeat of")
    # A client may send null or "" for what it does not use.
    given = {name: args[name] for name in RULE_ARGS if args.get(name) not in (None, "", [])}
    before = task_repeats.of_task(task)
    before_state = before.state if before is not None else None
    try:
        if action == "set":
            _require_matching(given)
            user = CustomUser.objects.get(pk=ctx.user_id)
            data = {RULE_ARGS[name]: value for name, value in given.items()}
            task_repeats.set_rule(task.task_id, user, data)
        elif action == "pause":
            task_repeats.pause(task.task_id)
        elif action == "resume":
            task_repeats.resume(task.task_id, CustomUser.objects.get(pk=ctx.user_id))
        else:
            task_repeats.stop(task.task_id)
    except task_repeats.RepeatRefused as exc:
        refusal = ToolForbidden if exc.code == "not_on_project" else ToolError
        raise refusal(_in_these_names(exc.message))

    rule = repeat_of(task.task_id, ctx)
    result: dict[str, Any] = {
        "task_id": task.task_id,
        "display_id": task.display_id,
        "repeat": rule,
        "__summary__": _summary(action, task.display_id, rule, before_state),
    }
    if action != "set" and given:
        result["ignored"] = f"{', '.join(given)}: only `set` changes the rule."
    return result


def _summary(
    action: str, display_id: str, rule: dict[str, Any] | None, before_state: str | None
) -> str:
    if action == "stop":
        if before_state is None:
            return f"{display_id} has no repeat to stop."
        return f"Stopped the repeat of {display_id}. Its tasks stay."
    if rule is None:  # somebody stopped or moved it just after this change
        return f"{display_id} has no repeat now: it was changed at the same time."
    if rule["state"] != "active":
        return f"The repeat of {display_id} is paused: no new task is created until it is resumed."
    if action == "resume" and before_state == "active":
        return f"The repeat of {display_id} was not paused: nothing changed, its owner included."
    return f"{display_id} repeats ({rule['frequency']}). The next task is for {rule['next_date']}."


MANAGE_TASK_REPEAT = Tool(
    name="manage_task_repeat",
    description="Set, pause, resume or stop the repeat of a project task.",
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "task_id": {"type": "INTEGER", "description": "The task."},
            "action": {"type": "STRING", "enum": list(ACTIONS)},
            "frequency": {
                "type": "STRING",
                "enum": ["daily", "weekdays", "weekly", "monthly"],
                "description": (
                    "For `set`. daily = every day; weekdays = Monday to Friday; weekly = the "
                    "days in `weekdays`; monthly = the day in `month_day`."
                ),
            },
            "weekdays": {
                "type": "ARRAY",
                "items": {"type": "INTEGER"},
                "description": "For weekly: 0 (Monday) to 6 (Sunday), such as [0, 3].",
            },
            "month_day": {
                "type": "INTEGER",
                "description": "For monthly: 1 to 31. A shorter month uses its last day.",
            },
            "days_before": {
                "type": "INTEGER",
                "description": (
                    "For weekly and monthly: create each task 0, 1, 3 or 7 days before its date. "
                    "Default 0."
                ),
            },
        },
        "required": ["task_id", "action"],
    },
    run=_run,
    requires_approval=True,
    mcp_only=True,
)

register_tool(MANAGE_TASK_REPEAT)
