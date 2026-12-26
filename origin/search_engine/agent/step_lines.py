"""The line the assistant's step list shows a person, where the tool's own sentence is not it
(MIP-3758).

A tool's `__summary__` and its refusals are also read by a model: `__summary__` leads the answer a
connected app gets (MCP), and a refusal goes back to the assistant. They name rows by id and say
what to call next, which the model needs and a person does not. So the tools keep their words, and
the loop puts these on the `tool_call_result` / `tool_call_error` events, which only the app reads.
Nothing here is ever on a tool result, a stored step or a model turn.

A rewrite takes out exactly the words the tool's template put in, with the ids the result carries,
so a title or a name a person typed is left as typed.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from origin.search_engine.agent.fence import unwrap
from origin.search_engine.agent.tools.base import ToolContext

log = logging.getLogger(__name__)

_NAME_CHARS = 80
# An id standing alone, with the quotes or brackets around it. One that is part of a link or a
# path is left: cutting it would leave a link that opens nothing.
_UUID = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"
_LONE_ID = re.compile(
    rf" ?(?:'{_UUID}'|\"{_UUID}\"|`{_UUID}`|\({_UUID}\)|(?<![\w/=?&:.#-]){_UUID}(?![\w/-]))"
)

Rewrite = Callable[[str, dict[str, Any], ToolContext], str]


def step_line(tool_name: str, summary: str, result: dict[str, Any], ctx: ToolContext) -> str:
    """What the step list shows for a finished call. `summary` is the tool's `__summary__`.

    "" when there is no line to show (the tool wrote none, or it cannot be written): the app then
    shows the tool's name in the person's language, never the sentence this replaces."""
    rewrite = _REWRITES.get(tool_name)
    try:
        said = summary if rewrite is None else rewrite(summary, result, ctx)
    except Exception:  # noqa: BLE001 - a line never breaks the loop
        log.exception("Could not write the step line of %s", tool_name)
        return ""
    # "ok" is what the loop holds for a result with no `__summary__`.
    return "" if said == "ok" else said


def step_error(error: str) -> str:
    """A refusal as the step list shows it: without an id that stands alone."""
    return _LONE_ID.sub("", error)


def _task_label(task_id: Any, ctx: ToolContext) -> str:
    """The display id of a task of this team, or "" when it has none to show."""
    from origin.models.task.task_models import TaskMaster  # noqa: PLC0415

    task = (
        TaskMaster.objects.select_related("project")
        .filter(task_id=task_id, team_id=ctx.team_id)
        .first()
    )
    label = task.display_id if task else ""
    return "" if label.startswith("#") else label


# --------------------------------------------------------------------------- #
# Chats                                                                       #
# --------------------------------------------------------------------------- #


def _chat_name(channel_id: Any, ctx: ToolContext) -> str:
    """How the person knows a chat: its name in quotes, or whom it is with; "a chat" when it has
    none to show."""
    from origin.models.chat.unified_models import Channel, ChannelKind  # noqa: PLC0415
    from origin.services.channel_scope import can_read_chat, channel_titles  # noqa: PLC0415

    channel = Channel.objects.filter(id=channel_id).first()
    name = ""
    if channel is not None and can_read_chat(channel, ctx.team_id, ctx.user_id):
        name = channel_titles([channel], str(ctx.user_id)).get(channel.id, "")
    if len(name) > _NAME_CHARS:
        name = f"{name[:_NAME_CHARS]}…"
    if not name:
        return "a chat"
    if channel.kind in (ChannelKind.DM, ChannelKind.MDM):
        return f"the chat with {name}"
    return f'"{name}"'


def _chat_read(_summary: str, result: dict[str, Any], ctx: ToolContext) -> str:
    where = _chat_name(result["chat_id"], ctx)
    in_thread = bool(result.get("thread_id"))
    if in_thread:
        where = f"a thread in {where}"
    count, more = len(result["messages"]), result.get("has_more")
    if not count:
        line = f"No messages in {where}"
        return f"{line} (older messages exist)" if more else line
    line = f"Loaded {count} message{'' if count == 1 else 's'} from {where}"
    if more:
        line += " (not every reply)" if in_thread else " (older messages exist)"
    return line


def _members(_summary: str, result: dict[str, Any], ctx: ToolContext) -> str:
    where = _chat_name(result["channel_id"], ctx)
    return f"{len(result['members'])} member(s) in {where}"


_CHAT_KINDS = {
    "dm": "a direct message",
    "gm": "a group chat",
    "pm": "a project chat",
    "mdm": "a group message",
}


def _mentions(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    if not result["mentions"]:
        return summary
    kind = result["mentions"][0]["chat_type_label"]
    return summary.replace(f"latest in a {kind} chat.", f"latest in {_CHAT_KINDS[kind]}.")


# --------------------------------------------------------------------------- #
# Field names                                                                 #
# --------------------------------------------------------------------------- #

# The fields a change names by their column, in words. One that is not here reads as it is.
_FIELD_WORDS = {
    "content": "description",
    "custom_status": "status",
    "effort_level": "effort",
    "start_date": "start date",
    "due_date": "due date",
    "custom_fields": "custom fields",
}
_EVENT_FIELD_WORDS = {
    "summary": "title",
    "start": "start time",
    "end": "end time",
    "attendees": "guests",
    "conferenceData": "video link",
}


def _field_words(fields: list[str], words: dict[str, str]) -> str:
    said = []
    for field in fields:
        name, cleared, _ = field.partition("(cleared)")
        said.append(words.get(name, name) + (" cleared" if cleared else ""))
    return ", ".join(dict.fromkeys(said))


def _with_field_words(summary: str, fields: list[str]) -> str:
    """`summary` with its list of column names said in words. A milestone that moved lists the
    fields after the first."""
    for listed in (fields, fields[1:]):
        if not listed:
            continue
        head, found, tail = summary.partition(f": {', '.join(listed)}")
        # The list ends the sentence or is followed by another clause, never by more of a name.
        if found and tail[:1] in ("", ";", " "):
            return f"{head}: {_field_words(listed, _FIELD_WORDS)}{tail}"
    return summary


def _updated_task(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    return _with_field_words(summary, result.get("changed_fields") or [])


def _updated_tasks(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    counts: dict[str, int] = {}
    for row in result["updated"]:
        for field in row["changed_fields"]:
            name = field.removesuffix("(cleared)")
            counts[name] = counts.get(name, 0) + 1
    listed = ", ".join(f"{n} {name}" for name, n in sorted(counts.items())) or "no-op"
    said: dict[str, int] = {}
    for name, n in sorted(counts.items()):
        word = _FIELD_WORDS.get(name, name)
        said[word] = said.get(word, 0) + n
    words = ", ".join(f"{n} {word}" for word, n in said.items()) or "no changes"
    return summary.replace(f": {listed}", f": {words}", 1)


# --------------------------------------------------------------------------- #
# Lists                                                                       #
# --------------------------------------------------------------------------- #


def _milestone_list(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    if result.get("folder_not_found"):
        summary = summary.replace(" `folders` lists the folders that exist.", "")
    more = " More follow: pass `next_offset` as `offset`."
    if summary.endswith(more):
        summary = summary.removesuffix(more) + " (more not shown)"
    return summary


_RANKED_BY = {
    "task_count": "number of tasks",
    "open_task_count": "number of open tasks",
    "note_count": "number of notes",
}


def _ranking(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    metric = result["metric"]
    return summary.replace(f" by {metric}:", f" by {_RANKED_BY[metric]}:", 1).replace(
        f"with {metric} data", "to rank", 1
    )


def _schedule(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    status = result.get("calendar_status")
    words = {"not_connected": "calendar not connected", "error": "calendar could not be read"}
    if status not in words:
        return summary
    return summary.replace(f"calendar: {status}", words[status])


def _blockers(summary: str, _result: dict[str, Any], _ctx: ToolContext) -> str:
    return re.sub(r"(\d+) (?:edge\(s\) )?redacted$", r"\1 you can't see", summary)


def _no_linked_task(summary: str, _result: dict[str, Any], _ctx: ToolContext) -> str:
    return summary.replace(
        "carries no display id of a task you can see.", "has no task id you can see."
    )


def _reminder(summary: str, result: dict[str, Any]) -> str:
    """The reminder's time as a person writes it, in the time zone it is already in."""
    if not (at := result.get("reminder_at")):
        return summary
    said = datetime.fromisoformat(at).strftime("%Y-%m-%d %H:%M")
    return summary.replace(f"reminder set for {at}", f"reminder set for {said}", 1)


def _new_todo(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    return _reminder(summary, result)


# --------------------------------------------------------------------------- #
# Tasks, comments, to-dos                                                     #
# --------------------------------------------------------------------------- #


def _added_comment(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    return summary.replace(f"comment #{result['comment_id']}", "a comment", 1)


def _deleted_comment(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    cid = result["comment_id"]
    return summary.replace(f"Comment #{cid}", "The comment", 1).replace(
        f"comment #{cid}", "a comment", 1
    )


def _assigned(summary: str, result: dict[str, Any], ctx: ToolContext) -> str:
    label = _task_label(result["task_id"], ctx)
    return summary.replace(f" #{result['task_id']}", f" {label}" if label else "", 1)


def _todo(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    return _reminder(summary.replace(f"todo {result['item_id']}:", "todo:", 1), result)


def _restored_body(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    return summary.replace(f"from history entry {result['restored_from']}", "from its history")


def _history(summary: str, _result: dict[str, Any], _ctx: ToolContext) -> str:
    return summary.replace(" (older ones not shown — raise `limit`)", " (older ones not shown)")


def _delivery(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    return summary.replace(
        "; check it is the right task: neither the branch nor the title names "
        f"{result['display_id']}",
        f"; neither the branch nor the title names {result['display_id']}",
    )


def _dependencies(summary: str, _result: dict[str, Any], ctx: ToolContext) -> str:
    from origin.models.project.prj_models import ProjectMaster  # noqa: PLC0415

    scoped = re.search(r" in project (\d+)$", summary)
    if scoped is None:  # a milestone, named by its title
        return summary
    name = (
        ProjectMaster.objects.filter(project_id=int(scoped[1]), team_id=ctx.team_id)
        .values_list("project_name", flat=True)
        .first()
    )
    return summary[: scoped.start()] + (f' in "{name}"' if name else " in the project")


# --------------------------------------------------------------------------- #
# Milestones                                                                  #
# --------------------------------------------------------------------------- #


def _milestone(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    summary = _with_field_words(summary, result.get("changed_fields") or [])
    summary = summary.replace(
        "new display ids, sprint, folder and tags cleared",
        "tasks got new ids, and their sprint, folder and tags were cleared",
        1,
    )
    if retired := result.get("converted_milestone_id"):
        return summary.replace(f"milestone {retired} ", "milestone ", 1)
    if not (mid := result.get("milestone_id")):
        return summary
    summary = summary.replace(f" (milestone {mid})", "", 1)
    if result.get("display_id"):
        return summary
    # One with no row of its own is named by its id.
    if summary.startswith(f"milestone {mid} "):
        return summary.replace(f"milestone {mid}", "The milestone", 1)
    return summary.replace(f"milestone milestone {mid}", "milestone", 1).replace(
        f"milestone {mid}", "the milestone", 1
    )


# --------------------------------------------------------------------------- #
# Notes and folders                                                           #
# --------------------------------------------------------------------------- #


def _created_note(summary: str, result: dict[str, Any], ctx: ToolContext) -> str:
    if why := result.get("tags_error"):
        summary = summary.replace(f"were not added: {why}", "were not added")
    summary = summary.replace(f" #{result['note_id']}", "", 1)
    if folder_id := result.get("folder_id"):
        summary = summary.replace(f'" in folder #{folder_id}', '"', 1)
    if task_id := result.get("task_id"):
        label = _task_label(task_id, ctx)
        summary = summary.replace(
            f'" (attached to task #{task_id})', f'" (attached to {label})' if label else '"', 1
        )
    return summary


def _named_note(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    """`fetch_note` and `update_note`: "<type> note #<id>" becomes the note's title."""
    typed = f"{result['note_type']} note #{result['note_id']}"
    title = str(result.get("title") or "")[:_NAME_CHARS]
    # A read already quotes the title after the id.
    if title and f'{typed} "' in summary:
        return summary.replace(typed, "the note", 1)
    return summary.replace(typed, f'the note "{title}"' if title else "the note", 1)


def _note_comment(_summary: str, _result: dict[str, Any], _ctx: ToolContext) -> str:
    return "Started a comment thread on a note."


def _note_block(_summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    return {
        "replace": "Replaced a block of a note.",
        "insert_after": "Added a block to a note.",
        "delete": "Removed a block from a note.",
    }[result["op"]]


def _folder_list(summary: str, _result: dict[str, Any], _ctx: ToolContext) -> str:
    if summary.endswith("; pass next_cursor for more."):
        return summary.removesuffix("; pass next_cursor for more.") + "; there are more."
    if summary.endswith(": add `path` to narrow."):
        return summary.removesuffix(": add `path` to narrow.") + "."
    return summary


def _folder_change(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    # A move names both parents by name and id, or by id alone when one is gone.
    for folder_id in (result.get("previous_parent_folder_id"), result.get("parent_folder_id")):
        if folder_id:
            summary = summary.replace(f" (folder {folder_id})", "", 1)
            for word in ("from", "to"):
                summary = summary.replace(
                    f" {word} folder {folder_id}", f" {word} another folder", 1
                )
    return summary.replace("; this tool can't share a folder or change who sees it", "")


# --------------------------------------------------------------------------- #
# Timelines                                                                   #
# --------------------------------------------------------------------------- #


def _timeline(_summary: str, result: dict[str, Any], ctx: ToolContext) -> str:
    """`get_timeline` writes no sentence of its own: the line is made from its result."""
    anchor = result["anchor"]
    kind = anchor["anchor_type"]
    title = str(anchor.get("title") or "")
    inner = unwrap(title)
    title = " ".join((title if inner is None else inner).split())
    if len(title) > _NAME_CHARS:
        title = f"{title[:_NAME_CHARS]}…"
    where = _task_label(anchor["anchor_id"], ctx) if kind == "task" else ""
    if not where:
        where = f'the {kind} "{title}"' if title else f"a {kind}"
    count = len(result["events"])
    events = f"Read {count} event{'' if count == 1 else 's'}" if count else "No events"
    older = " (older ones not shown)" if result.get("older_events") else ""
    return f"{events} in the timeline of {where}{older}"


# --------------------------------------------------------------------------- #
# Calendar                                                                    #
# --------------------------------------------------------------------------- #


def _event_name(result: dict[str, Any]) -> str:
    """'the event "<title>"', or "the event" when the result carries no title."""
    title = str(result.get("summary") or "")
    inner = unwrap(title)
    title = (title if inner is None else inner)[:_NAME_CHARS]
    return f'the event "{title}"' if title else "the event"


def _read_event(_summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    return f"Read {_event_name(result)}"


def _updated_event(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    # A change carries the event's own `id`; a call that changed nothing carries `event_id`.
    event_id = result.get("event_id") or result["id"]
    if fields := result.get("changed_fields"):
        summary = summary.replace(
            f": {', '.join(fields)}.", f": {_field_words(fields, _EVENT_FIELD_WORDS)}.", 1
        )
    return summary.replace(f"event {event_id}", _event_name(result), 1)


def _deleted_event(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    event_id = result["event_id"]
    return summary.replace(f"Event {event_id}", "The event", 1).replace(
        f"event {event_id}", "the event", 1
    )


def _on_calendar(summary: str, result: dict[str, Any], _ctx: ToolContext) -> str:
    """The calendar's id, which each of these sentences has after the last title in it."""
    before, found, after = summary.rpartition(f" on `{result['calendar_id']}`")
    return before + after if found else summary


_REWRITES: dict[str, Rewrite] = {
    "fetch_chat_thread": _chat_read,
    "list_channel_members": _members,
    "list_my_mentions": _mentions,
    "update_task": _updated_task,
    "update_tasks_bulk": _updated_tasks,
    "list_milestones": _milestone_list,
    "get_project_activity_ranking": _ranking,
    "get_my_schedule": _schedule,
    "get_my_blockers": _blockers,
    "get_task_blockers": _blockers,
    "find_task_by_delivery": _no_linked_task,
    "create_todo_item": _new_todo,
    "add_comment": _added_comment,
    "update_comment": _added_comment,
    "delete_comment": _deleted_comment,
    "assign_task": _assigned,
    "update_todo_item": _todo,
    "delete_todo_item": _todo,
    "restore_task_body": _restored_body,
    "get_task_history": _history,
    "get_timeline": _timeline,
    "add_task_delivery": _delivery,
    "list_task_dependencies": _dependencies,
    "manage_milestone": _milestone,
    "delete_milestone": _milestone,
    "create_note": _created_note,
    "fetch_note": _named_note,
    "update_note": _named_note,
    "comment_on_note": _note_comment,
    "edit_note_block": _note_block,
    "list_note_folders": _folder_list,
    "manage_note_folder": _folder_change,
    "get_calendar_event": _read_event,
    "update_calendar_event": _updated_event,
    "delete_calendar_event": _deleted_event,
    "create_calendar_event": _on_calendar,
    "list_calendar_events": _on_calendar,
}

#: The tools whose sentence is written here.
REWRITTEN = tuple(_REWRITES)
