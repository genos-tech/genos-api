"""`POST /api/v2/task/questions/answer/` (MIP-3306): answer an agent's question from the app.

Body `{team_id, task_id, comment_id, choice | answer_text, answered_where}`; `answered_where`
defaults to "Genos". The logged-in person is the answerer and the one who records it. The work is
`task_questions.record_answer`, the same call an agent makes when it hears the answer elsewhere.

    200  {"answered", "task_id", "question_comment_id", "answer_comment_id"}
    400  no team, no choice or text, a choice that is not one of the options, text too long
    404  while `AGENT_QUESTIONS` is off; the caller is not in the team; the task is missing or not
         openable by the caller; the comment is not a question (one answer for all of these, so the
         route says nothing about what the caller may not see)
    409  already answered: {"error", "answer": {"choice", "text", "by", "where", "at"}} (by = name)

The people who may answer are everyone who can open the task (the decider included), as for an
agent recording the answer, except a person with a View only share (403, `view_only`). Task status is never touched.
"""

from __future__ import annotations

from django.conf import settings
from rest_framework import status
from rest_framework.response import Response

from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.services import task_questions
from origin.services.share_roles import view_only_task_response
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_uuid
from origin.views.utils.scope_guards import is_live_team_member

DEFAULT_WHERE = "Genos"
NOT_FOUND = {"error": "Question not found."}


def _already(q: TaskQuestion) -> Response:
    who = q.answered_by.username if q.answered_by else None
    return Response(
        {
            "error": "This question was already answered.",
            "answer": {
                "choice": q.answer_option or None,
                "text": q.answer_text or None,
                "by": who,
                "where": q.answered_where or None,
                "at": q.answered_at.isoformat() if q.answered_at else None,
            },
        },
        status=status.HTTP_409_CONFLICT,
    )


class AnswerTaskQuestionView(AuthenticatedAPIView):
    def post(self, request):
        data = request.data
        team = as_uuid(data.get("team_id"))
        if team is None:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not getattr(settings, "AGENT_QUESTIONS", False):
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        if not is_live_team_member(team, request.user.id):
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        ctx = ToolContext(team_id=str(team), user_id=str(request.user.id))

        try:
            task = task_questions._readable_task(data.get("task_id"), ctx)
        except ToolError:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        # The answer posts a comment on the task, so a View only share may not answer.
        if (refused := view_only_task_response(task.task_id, request.user.id)) is not None:
            return refused
        try:
            comment_id = int(data.get("comment_id"))
        except (TypeError, ValueError):
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        q = (
            TaskQuestion.objects.select_related("answered_by")
            .filter(task_id=task.task_id, comment_id=comment_id)
            .first()
        )
        if q is None:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        if q.answered_at:
            return _already(q)

        try:
            done = task_questions.record_answer(
                ctx,
                task_id=task.task_id,
                question_comment_id=comment_id,
                choice=data.get("choice"),
                answer_text=data.get("answer_text"),
                answered_where=data.get("answered_where") or DEFAULT_WHERE,
            )
        except ToolError as exc:
            # Answered by someone else between the check and the write: say who, not "bad request".
            q.refresh_from_db()
            if q.answered_at:
                return _already(q)
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        done.pop("__summary__", None)
        return Response(done, status=status.HTTP_200_OK)
