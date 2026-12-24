"""`GET /api/v2/task/activity/reads/`: the card behind the Claude mark on a history row (MIP-2833).

Answers "why did my agent do this?" for one activity row of a task: the items the same AI app session
read just before the change, as links. The rules and the join are `origin.services.change_reads`
(shared with the MCP tool `get_change_reads`): only the caller's own change shows reads, only items the
caller can open now, a teammate's change gets no reads and no count, only the task's own anchors.

Switch `AGENT_CHANGE_READS`: off, the endpoint answers like a change with nothing to show (same shape,
no anchors), never an error, so the answer tells nobody anything and the card falls back to the plain
tooltip text.
"""

from __future__ import annotations

from django.conf import settings
from rest_framework import status
from rest_framework.response import Response

from origin.models.chat.unified_models import Channel, ChannelKind
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext, ToolError, ToolForbidden
from origin.services.change_reads import change_reads
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import can_access_task

EMPTY = {
    "change": None,
    "read_before": [],
    "earlier_in_session": 0,
    "anchors": [],
}


def _with_labels(anchors: list[dict], task: TaskMaster) -> list[dict]:
    """Give each anchor (already checked against the caller) the label the card shows: the task
    note's title, or the name of the chat. Never any message text."""
    note_ids = [
        int(a["anchor_id"].split(":", 1)[1])
        for a in anchors
        if a["anchor_type"] == "note" and a["anchor_id"].startswith("task:")
    ]
    titles = dict(
        TaskNoteMaster.objects.filter(task_id=task.task_id, note_id__in=note_ids).values_list(
            "note_id", "title"
        )
    )
    channel_ids = {a["anchor_id"] for a in anchors if a["anchor_type"] == "chat"}
    thread_ids = [a["anchor_id"] for a in anchors if a["anchor_type"] == "thread"]
    if thread_ids:
        from origin.models.chat.unified_models import Message  # noqa: PLC0415

        channel_for_thread = dict(
            Message.all_rows.filter(id__in=thread_ids).values_list("id", "channel_id")
        )
        channel_ids |= {str(c) for c in channel_for_thread.values()}
    else:
        channel_for_thread = {}
    names = {
        str(i): t for i, t in Channel.objects.filter(id__in=channel_ids).values_list("id", "title")
    }
    out = []
    for a in anchors:
        row = dict(a)
        if a["anchor_type"] == "note":
            note_id = a["anchor_id"].split(":", 1)[-1]
            row["title"] = titles.get(int(note_id), "") if note_id.isdigit() else ""
        elif a["anchor_type"] == "chat":
            row["title"] = names.get(a["anchor_id"], "")
        else:
            channel = channel_for_thread.get(a["anchor_id"])
            row["chat_id"] = str(channel) if channel else ""
            row["title"] = names.get(row["chat_id"], "")
        out.append(row)
    return out


def _chat_path(chat_id: str, thread_id: str = "") -> str:
    kind = Channel.objects.filter(id=chat_id).values_list("kind", flat=True).first()
    slug = ChannelKind(kind).label if kind else "gm"
    path = f"/workspace/chat/{slug}/{chat_id}"
    return f"{path}/thread/{thread_id}" if thread_id else path


def _with_paths(rows: list[dict]) -> list[dict]:
    """Give each item the app path its link opens (the same shapes as the `#` mention chips).
    Items were checked against the caller already; this only reads their own address fields."""
    out = []
    for row in rows:
        row = dict(row)
        kind = row.get("type")
        if kind == "task":
            row["path"] = f"/workspace/tasks/project/{row['project_id']}/task/{row['task_id']}"
        elif kind == "chat_thread":
            row["path"] = _chat_path(row["chat_id"], row.get("thread_id", ""))
        elif kind == "note":
            nid, ntype = row["note_id"], row["note_type"]
            if ntype == "personal":
                row["path"] = f"/workspace/notes/my/{nid}"
            elif ntype == "task":
                n = (
                    TaskNoteMaster.objects.filter(note_id=nid)
                    .values("project_id", "task_id")
                    .first()
                )
                if n:
                    row["path"] = (
                        f"/workspace/notes/task/project/{n['project_id']}"
                        f"/task/{n['task_id']}/note/{nid}"
                    )
            else:
                n = (
                    ChatNoteMaster.objects.filter(note_id=nid)
                    .values("channel_id", "thread_root_id", "chat_type")
                    .first()
                )
                if n:
                    slug = (
                        ChannelKind(n["chat_type"]).label
                        if n["chat_type"] in (1, 2, 3, 4)
                        else "gm"
                    )
                    row["path"] = (
                        f"/workspace/notes/chat/{slug}/{n['channel_id']}"
                        f"/thread/{n['thread_root_id'] or 0}/note/{nid}"
                    )
        out.append(row)
    return out


class TaskChangeReadsView(AuthenticatedAPIView):
    """`GET /api/v2/task/activity/reads/?task_id=&activity_id=`"""

    def get(self, request):
        raw_task_id = request.GET.get("task_id")
        raw_activity_id = request.GET.get("activity_id")
        try:
            task_id = int(raw_task_id)
            activity_id = int(raw_activity_id)
        except (TypeError, ValueError):
            return Response(
                {"error": "task_id and activity_id are required integers."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # The same gate as the task's activity list.
        if not can_access_task(task_id, request.user.id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        if not getattr(settings, "AGENT_CHANGE_READS", False):
            return Response(EMPTY, status=status.HTTP_200_OK)
        task = TaskMaster.objects.filter(task_id=task_id).first()
        if task is None or not task.team_id:
            return Response(EMPTY, status=status.HTTP_200_OK)
        ctx = ToolContext(team_id=str(task.team_id), user_id=str(request.user.id))
        try:
            out = change_reads({"task_id": task_id, "activity_id": activity_id}, ctx)
        except (ToolError, ToolForbidden):
            return Response({"error": "Change not found."}, status=status.HTTP_404_NOT_FOUND)
        out["anchors"] = _with_labels(out.get("anchors", []), task)
        for anchor in out["anchors"]:
            if anchor["anchor_type"] == "note":
                anchor["path"] = (
                    f"/workspace/notes/task/project/{task.project_id}/task/{task.task_id}"
                    f"/note/{anchor['anchor_id'].split(':', 1)[1]}"
                )
            elif anchor["anchor_type"] == "chat":
                anchor["path"] = _chat_path(anchor["anchor_id"])
            elif anchor.get("chat_id"):
                anchor["path"] = _chat_path(anchor["chat_id"], anchor["anchor_id"])
        out["read_before"] = _with_paths(out.get("read_before", []))
        # The card words these itself; the MCP notes are for an AI app.
        out.pop("note", None)
        return Response(out, status=status.HTTP_200_OK)
