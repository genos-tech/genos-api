"""`GET /api/v2/task/questions/open/?team_id=` (MIP-3285): the questions agents asked the caller.

For the app (an Inbox card): the questions the logged-in person decides that are still open, on
tasks they can open, due date first then oldest, at most 50. Answer shape:

    {"questions": [{"task_id", "display_id", "task_title", "project_id", "comment_id", "question",
                    "options": [..], "recommendation", "due_date", "asked_by": {"id", "name"},
                    "asked_at", "path"}], "count"}

With `include_answered=1` the answer also carries `"answered": [...]`: the caller's questions answered
in the last 14 days, wherever (card, terminal, a reply comment, another app), newest answer first, at
most 20, each the same shape plus `"answer": {"choice", "text", "by", "where", "at"}` (`by` is the
answerer's name). A question whose task reads as Closed, Rejected or Deleted (also through a closed parent or
milestone) is not open (MIP-3348): it leaves `questions` and `count` and, when the task changed in the
last 14 days, comes in `answered` with `"closed_with_task": true`, `"closed_at"` and `"answer": null`.
Reopening the task brings it back; answering it is still accepted. They are not counted in `count`, which stays the open ones.

`path` is the app path of the question's comment. While `AGENT_QUESTIONS` is off the answer is
`{"questions": [], "count": 0}`. The person answers wherever they are; the card only shows what is
open, and an agent that hears the answer elsewhere records it, which removes the question here.
"""

from __future__ import annotations

from django.conf import settings
from rest_framework import status
from rest_framework.response import Response

from origin.search_engine.agent.tools.base import ToolContext
from origin.services.task_questions import (
    closed_when,
    open_for_decider,
    recently_answered_for_decider,
)
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_uuid


class OpenTaskQuestionsView(AuthenticatedAPIView):
    def get(self, request):
        team = as_uuid(request.GET.get("team_id"))
        if team is None:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not getattr(settings, "AGENT_QUESTIONS", False):
            return Response({"questions": [], "count": 0}, status=status.HTTP_200_OK)
        ctx = ToolContext(team_id=str(team), user_id=str(request.user.id))
        out = [_row(q) for q in open_for_decider(ctx)]
        body: dict = {"questions": out, "count": len(out)}
        if request.GET.get("include_answered") == "1":
            body["answered"] = [_row(q, answered=True) for q in recently_answered_for_decider(ctx)]
        return Response(body, status=status.HTTP_200_OK)


def _row(q, answered: bool = False) -> dict:
    row = {
        "task_id": q.task_id,
        "display_id": q.task.display_id,
        "task_title": q.task.title,
        "project_id": q.task.project_id,
        "comment_id": q.comment_id,
        "question": q.question,
        "options": q.options,
        "recommendation": q.recommendation,
        "due_date": q.due_date.isoformat() if q.due_date else None,
        "asked_by": (
            {"id": str(q.asked_by_id), "name": q.asked_by.username} if q.asked_by else None
        ),
        "asked_at": q.created_at.isoformat(),
        "path": f"/workspace/tasks/project/{q.task.project_id}/task/{q.task_id}",
    }
    if answered and not q.answered_at:
        # Closed with its task (MIP-3348): no answer, only when it closed.
        row["closed_with_task"] = True
        row["closed_at"] = closed_when(q).isoformat()
        row["answer"] = None
    elif answered:
        row["answer"] = {
            "choice": q.answer_option or None,
            "text": q.answer_text or None,
            "by": q.answered_by.username if q.answered_by else None,
            "where": q.answered_where or None,
            "at": q.answered_at.isoformat() if q.answered_at else None,
        }
    return row
