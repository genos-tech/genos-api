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
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response

from origin.models.task.task_ai_ask_models import TaskAiAsk
from origin.services import ai_asks
from origin.services.archive import archived_task_response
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
            pk=ask_id, task_id=task_id, asker_id=request.user.id, cancelled_at__isnull=True
        ).first()
        if ask is None or not ai_asks.enabled() or not ai_asks.typed_by_person(request):
            return Response({"error": "Ask not found."}, status=status.HTTP_404_NOT_FOUND)
        ai_asks.act(ask, action)
        return Response({"ok": True})
