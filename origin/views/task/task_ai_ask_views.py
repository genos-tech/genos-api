"""The app's side of "ask your AI app" (MIP-4335). Session sign-in only: no key reaches these.

`GET /api/v2/task/asks/by-task/?task_id=` for anyone who can read the task:
    {"supported": bool,   # offer the "AI app" row in this comment box
     "asks": [{"ask_id", "comment_id", "asker_id", "asker_name", "mine",
               "state": "waiting" | "seen" | "done" | "closed",
               "asked_at", "seen_at", "seen_app", "done_at", "done_app", "done_comment_id"}]}
`seen_app` and `done_app` are `claude`, `chatgpt`, `other`; `done_app` is null when the person
marked it done. Off: `{"supported": false, "asks": []}`.

`POST /api/v2/task/asks/act/` `{"task_id", "ask_id", "action": "done" | "cancel" | "again"}`, the
asker only.

Comments on a note or on a task's description (MIP-4343), `/api/v2/task/asks/comment/`. The target
is `surface` = `note` (with `note_type` 1, 2, 3 and `note_id`) or `task_body` (with `task_id`):
- `GET`: `{"supported", "asks": [...]}`, the rows above with `thread_id` and `comment_ref` (and
  `done_comment_ref`) in place of the comment numbers. Anyone who can read the document.
- `POST` a comment the person just saved: `{..target, "thread_id", "comment_id", "body",
  "before"}`, `body` its blocks and `before` the blocks it had (an edit only).
- `POST` `{..target, "deleted": [comment ids]}` after deleting comments.
- `POST` `{..target, "ask_id", "action"}`, the asker's buttons.

Chat messages (MIP-4344), `/api/v2/task/asks/chat/`, for a member of the chat and only their own
asks:
- `GET ?channel_id=`: `{"supported", "asks": [{"ask_id", "message_id", "state", "asked_at",
  "seen_at", "seen_app", "done_at", "done_app", "result"}]}`.
- `POST` `{"channel_id", "ask_id", "action"}`, the asker's buttons.
The asks themselves are made by the message send and edit routes.
"""

from __future__ import annotations

import json
import uuid

from rest_framework import status
from rest_framework.response import Response

from origin.models.task.task_ai_ask_models import TaskAiAsk
from origin.services import ai_asks, ai_chat_asks, ai_surface_asks
from origin.services.archive import archived_task_response
from origin.services.channel_scope import is_chat_member
from origin.services.task_comment_fanout import task_team_id
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_int
from origin.views.utils.scope_guards import can_access_task


def _no_task() -> Response:
    return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)


def _row(a: TaskAiAsk, state: str, viewer_id) -> dict:
    return {
        "ask_id": a.pk,
        "comment_id": a.comment_id,
        "asker_id": str(a.asker_id),
        "asker_name": a.asker.username,
        "mine": str(a.asker_id) == str(viewer_id),
        "state": state,
        "asked_at": a.asked_at.isoformat(),
        "seen_at": a.seen_at.isoformat() if a.seen_at else None,
        "seen_app": a.seen_app or None,
        "done_at": a.done_at.isoformat() if a.done_at else None,
        "done_app": a.done_app or None,
        "done_comment_id": a.done_comment_id,
    }


class TaskAiAsksView(AuthenticatedAPIView):
    def get(self, request):
        task_id = as_int(request.GET.get("task_id"))
        if task_id is None or not can_access_task(task_id, request.user.id):
            return _no_task()
        if not ai_asks.enabled():
            return Response({"supported": False, "asks": []})
        rows = ai_asks.asks_of_task(task_id, task_team_id(task_id))
        return Response(
            {
                "supported": ai_asks.plan_allows(request.user.id),
                "asks": [_row(a, state, request.user.id) for a, state in rows],
            }
        )


class TaskAiAskActView(AuthenticatedAPIView):
    def post(self, request):
        task_id = as_int(request.data.get("task_id"))
        ask_id = as_int(request.data.get("ask_id"))
        action = request.data.get("action")
        if task_id is None or ask_id is None or action not in ai_asks.ACTIONS:
            return Response(
                {"error": "task_id, ask_id and action (done, cancel, again) are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not can_access_task(task_id, request.user.id):
            return _no_task()
        if res := archived_task_response(task_id):
            return res
        ask = TaskAiAsk.objects.filter(
            pk=ask_id,
            surface="",
            task_id=task_id,
            asker_id=request.user.id,
            cancelled_at__isnull=True,
        ).first()
        if ask is None or not ai_asks.enabled() or not ai_asks.typed_by_person(request):
            return Response({"error": "Ask not found."}, status=status.HTTP_404_NOT_FOUND)
        ai_asks.act(ask, action)
        return Response({"ok": True})


# A comment is a few lines: this is far above any of them.
MAX_BODY_BYTES = 100_000
MAX_DELETED = 200


def _no_document() -> Response:
    return Response({"error": "Not found."}, status=status.HTTP_404_NOT_FOUND)


def _bad(message: str) -> Response:
    return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)


def _target(source, user_id) -> ai_surface_asks.Target | None:
    surface = source.get("surface")
    if surface == ai_surface_asks.SURFACE_NOTE:
        note_type, note_id = as_int(source.get("note_type")), as_int(source.get("note_id"))
        if note_type is None or note_id is None:
            return None
        return ai_surface_asks.note_target(note_type, note_id, user_id)
    if surface == ai_surface_asks.SURFACE_TASK_BODY:
        task_id = as_int(source.get("task_id"))
        return None if task_id is None else ai_surface_asks.task_target(task_id, user_id)
    return None


def _ref(value) -> str | None:
    ok = isinstance(value, str) and 0 < len(value) <= ai_surface_asks.REF_CHARS
    return value if ok else None


def _surface_row(a: TaskAiAsk, state: str, viewer_id) -> dict:
    row = _row(a, state, viewer_id)
    del row["comment_id"], row["done_comment_id"]
    return {
        **row,
        "thread_id": a.thread_ref,
        "comment_ref": a.comment_ref,
        "done_comment_ref": a.done_comment_ref or None,
    }


class CommentAiAsksView(AuthenticatedAPIView):
    def get(self, request):
        target = _target(request.GET, request.user.id)
        if target is None:
            return _no_document()
        if not ai_asks.enabled():
            return Response({"supported": False, "asks": []})
        return Response(
            {
                "supported": ai_asks.plan_allows(request.user.id),
                "asks": [
                    _surface_row(a, state, request.user.id)
                    for a, state in ai_surface_asks.asks_of(target)
                ],
            }
        )

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        target = _target(data, request.user.id)
        if target is None:
            return _no_document()
        # A key or a connected app never reaches this far; anything else that writes in a
        # person's name is answered as if nothing was here.
        if not ai_asks.enabled() or not ai_asks.typed_by_person(request):
            return _no_document()
        if target.task_id is not None:
            if res := archived_task_response(target.task_id):
                return res

        if "action" in data:
            ask_id = as_int(data.get("ask_id"))
            if ask_id is None or data["action"] not in ai_asks.ACTIONS:
                return _bad("ask_id and action (done, cancel, again) are required.")
            ask = (
                target.rows()
                .filter(pk=ask_id, asker_id=request.user.id, cancelled_at__isnull=True)
                .first()
            )
            if ask is None:
                return _no_document()
            ai_surface_asks.act(ask, data["action"])
        elif "deleted" in data:
            refs = data["deleted"]
            if not isinstance(refs, list) or len(refs) > MAX_DELETED:
                return _bad("deleted is a list of comment ids.")
            ai_surface_asks.forget(target, request.user.id, [r for r in refs if _ref(r)])
        else:
            thread_ref, comment_ref = _ref(data.get("thread_id")), _ref(data.get("comment_id"))
            body, before = data.get("body"), data.get("before")
            if not thread_ref or not comment_ref or not isinstance(body, list):
                return _bad("thread_id, comment_id and body are required.")
            if before is not None and not isinstance(before, list):
                return _bad("before is the comment's earlier blocks.")
            try:
                size = len(json.dumps([body, before]))
            except (RecursionError, ValueError):
                return _bad("body is too large.")
            if size > MAX_BODY_BYTES:
                return _bad("body is too large.")
            ai_surface_asks.write(target, request.user.id, thread_ref, comment_ref, body, before)
        return Response({"ok": True})


def _chat(value, user_id) -> str | None:
    """The chat's id, when `user_id` is in it."""
    try:
        channel_id = str(uuid.UUID(str(value)))
    except ValueError:
        return None
    return channel_id if is_chat_member(channel_id, user_id) else None


def _chat_row(a: TaskAiAsk, state: str) -> dict:
    return {
        "ask_id": a.pk,
        "message_id": a.comment_ref,
        "state": state,
        "asked_at": a.asked_at.isoformat(),
        "seen_at": a.seen_at.isoformat() if a.seen_at else None,
        "seen_app": a.seen_app or None,
        "done_at": a.done_at.isoformat() if a.done_at else None,
        "done_app": a.done_app or None,
        "result": a.done_text or None,
    }


class ChatAiAsksView(AuthenticatedAPIView):
    def get(self, request):
        channel_id = _chat(request.GET.get("channel_id"), request.user.id)
        if channel_id is None:
            return _no_document()
        if not ai_asks.enabled():
            return Response({"supported": False, "asks": []})
        return Response(
            {
                "supported": ai_asks.plan_allows(request.user.id),
                "asks": [
                    _chat_row(a, state)
                    for a, state in ai_chat_asks.own_asks(channel_id, request.user.id)
                ],
            }
        )

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        channel_id = _chat(data.get("channel_id"), request.user.id)
        if channel_id is None or not ai_asks.enabled() or not ai_asks.typed_by_person(request):
            return _no_document()
        ask_id = as_int(data.get("ask_id"))
        if ask_id is None or data.get("action") not in ai_asks.ACTIONS:
            return _bad("channel_id, ask_id and action (done, cancel, again) are required.")
        ask = TaskAiAsk.objects.filter(
            pk=ask_id,
            surface=ai_chat_asks.SURFACE_CHAT,
            thread_ref=channel_id,
            asker_id=request.user.id,
            cancelled_at__isnull=True,
        ).first()
        if ask is None:
            return _no_document()
        ai_chat_asks.act(ask, data["action"])
        return Response({"ok": True})
