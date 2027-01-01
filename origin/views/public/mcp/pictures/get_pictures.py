"""`get_pictures`: the pictures of a task or a note, as images (MIP-4212).

The caller names a task or a note and picks pictures by NUMBER. No address is taken from the
caller: the addresses are read from that text on the server. Reading the text is checked by the
tool that reads it (`fetch_task` / `fetch_note`), and each picture is checked again by
`read.may_open`, since a body can hold any address.
"""

from __future__ import annotations

import base64
from typing import Any

from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine.agent.tools import Tool, ToolContext, ToolError
from origin.search_engine.agent.tools.base import wrap_workspace_content
from origin.search_engine.agent.tools.fetch_note import FETCH_NOTE
from origin.search_engine.agent.tools.fetch_task import FETCH_TASK
from origin.views.public.mcp.pictures.find import Picture, pictures_in
from origin.views.public.mcp.pictures.read import Unreadable, may_open, small_picture

MAX_PER_ANSWER = 4
# How many pictures an answer lists by number and name; the rest are counted.
_LISTED = 40
_NAME_CHARS = 100
#: Popped by `tools.call` and sent as image content, never as JSON.
IMAGES_KEY = "__pictures__"

_NOTE_MODELS = {"personal": PersonalNoteMaster, "task": TaskNoteMaster, "chat": ChatNoteMaster}


def task_pictures(task_id: int, comment_id: int | None = None) -> list[tuple[dict, Picture]]:
    """(where it stands, picture) for a task the caller may read: description first, then the
    comments in the order written. The numbers count from this list."""
    out: list[tuple[dict, Picture]] = []
    if comment_id is None:
        body = TaskMaster.objects.filter(task_id=task_id).values_list("content", flat=True)
        out += [({"in": "description"}, p) for p in pictures_in(body.first())]
    comments = TaskComments.objects.filter(
        task_id=task_id, is_deleted=False, comment_body__icontains="/media/"
    )
    if comment_id is not None:
        comments = comments.filter(comment_id=comment_id)
    for number, body in comments.order_by("comment_id").values_list("comment_id", "comment_body"):
        out += [({"in": "comment", "comment_id": number}, p) for p in pictures_in(body)]
    return out


def note_pictures(note_type: str, note_id: int) -> list[tuple[dict, Picture]]:
    body = _NOTE_MODELS[note_type].objects.filter(note_id=note_id).values_list("body", flat=True)
    return [({"in": "note"}, p) for p in pictures_in(body.first())]


def _whole(value: Any, name: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):  # 1e999 is a number too
        raise ToolError(f"`{name}` must be a whole number (got {value!r}).") from None
    if number < 1:
        raise ToolError(f"`{name}` must be 1 or more.")
    return number


def _wanted(raw: Any, total: int) -> list[int]:
    if raw in (None, []):
        return list(range(1, min(total, MAX_PER_ANSWER) + 1))
    numbers = raw if isinstance(raw, list) else [raw]
    wanted = list(dict.fromkeys(_whole(n, "numbers") for n in numbers))
    if len(wanted) > MAX_PER_ANSWER:
        raise ToolError(f"Ask for at most {MAX_PER_ANSWER} pictures in one call.")
    if missing := [n for n in wanted if n > total]:
        raise ToolError(f"There is no picture {missing[0]}: there are {total}.")
    return wanted


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    task_id, note_id = args.get("task_id"), args.get("note_id")
    if (task_id is None) == (note_id is None):
        raise ToolError("Pass `task_id`, or `note_id` with `note_type`: one of the two.")
    if task_id is not None:
        task_id = _whole(task_id, "task_id")
        # The reader's own access rule, refusing in its own words.
        FETCH_TASK.run({"task_id": task_id}, ctx)
        comment_id = args.get("comment_id")
        if comment_id not in (None, ""):
            comment_id = _whole(comment_id, "comment_id")
        else:
            comment_id = None
        found = task_pictures(task_id, comment_id)
    else:
        note_id = _whole(note_id, "note_id")
        note_type = str(args.get("note_type") or "").lower().strip()
        FETCH_NOTE.run({"note_type": note_type, "note_id": note_id}, ctx)
        found = note_pictures(note_type, note_id)

    wanted = _wanted(args.get("numbers"), len(found))
    listing, images = [], []
    for number, (where, picture) in enumerate(found, start=1):
        if number > _LISTED and number not in wanted:
            continue
        row: dict[str, Any] = {"number": number, **where}
        if picture.name:
            row["name"] = wrap_workspace_content(picture.name[:_NAME_CHARS])
        if picture.path is None:
            row["not_sent"] = "it is not stored in Genos, and Genos does not fetch it"
        elif number in wanted:
            try:
                if not may_open(picture.path, ctx):
                    raise Unreadable("it is not available to you")
                data, mime = small_picture(picture.path)
                images.append((number, mime, base64.b64encode(data).decode("ascii")))
                row["sent"] = True
            except Unreadable as why:
                row["not_sent"] = str(why)
        listing.append(row)
    out: dict[str, Any] = {"pictures_total": len(found), "pictures": listing}
    if images:
        out[IMAGES_KEY] = images
    out["__summary__"] = (
        f"{len(images)} of {len(found)} picture(s), each after its number"
        if found
        else "No pictures there"
    )
    return out


GET_PICTURES = Tool(
    name="get_pictures",
    description="See the pictures in a task, its comments, or a note.",
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "task_id": {"type": "INTEGER", "description": "Task id."},
            "comment_id": {
                "type": "INTEGER",
                "description": "With task_id: only this comment's pictures.",
            },
            "note_id": {"type": "INTEGER", "description": "Note id."},
            "note_type": {
                "type": "STRING",
                "enum": ["personal", "task", "chat"],
            },
            "numbers": {
                "type": "ARRAY",
                "items": {"type": "INTEGER"},
                "description": f"Which ones, at most {MAX_PER_ANSWER}. Default: the first.",
            },
        },
    },
    run=_run,
    mcp_only=True,
)
