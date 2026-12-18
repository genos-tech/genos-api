"""`GET /api/v2/task/questions/open/?team_id=` (MIP-3285): the questions agents asked the caller.

For the app (an Inbox card): the questions the logged-in person decides that are still open, on
tasks they can open, due date first then oldest, at most 50. Answer shape:

    {"questions": [{"task_id", "display_id", "task_title", "project_id", "comment_id", "question",
                    "options": [..], "recommendation", "due_date", "asked_by": {"id", "name"},
                    "asked_at", "path"}], "count"}

`path` is the app path of the question's comment. While `AGENT_QUESTIONS` is off the answer is
`{"questions": [], "count": 0}`. The person answers wherever they are; the card only shows what is
open, and an agent that hears the answer elsewhere records it, which removes the question here.
"""

from __future__ import annotations

from django.conf import settings
from rest_framework import status
from rest_framework.response import Response

from origin.search_engine.agent.tools.base import ToolContext
from origin.services.task_questions import open_for_decider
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
        out = []
        for q in open_for_decider(ctx):
            out.append(
                {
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
                        {"id": str(q.asked_by_id), "name": q.asked_by.username}
                        if q.asked_by
                        else None
                    ),
                    "asked_at": q.created_at.isoformat(),
                    "path": (f"/workspace/tasks/project/{q.task.project_id}/task/{q.task_id}"),
                }
            )
        return Response({"questions": out, "count": len(out)}, status=status.HTTP_200_OK)
