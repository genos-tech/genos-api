"""`GET /api/v2/task/questions/open/?team_id=` (MIP-3285): the questions agents asked the caller.

For the app (an Inbox card): the questions the logged-in person decides that are still open, on
tasks they can open, due date first then oldest, at most 50. Answer shape:

    {"questions": [{"task_id", "display_id", "task_title", "project_id", "comment_id", "question",
                    "options": [..], "recommendation", "recommended_option", "due_date",
                    "asked_by": {"id", "name"}, "asked_at", "asked_via", "path"}], "count"}

`recommended_option` is the option the recommendation names, or `null` when that is not certain
(`task_questions.recommended_option`, the rule that also records a click on it as "took the
recommendation"). The app highlights that button.

`asked_via` names the app that asked (MIP-3618), as `get_task` does, or is `null` when that is not
known: `{"kind": "oauth" | "api_key", "app"?: "claude" | "chatgpt"}`, and for the asker's own app
also what was stored about the connection (`client_name`) or key (`key_name`), by `via_for_viewer`.

With `include_answered=1` the answer also carries `"answered": [...]`: the caller's questions answered
in the last 14 days, wherever (card, terminal, a reply comment, another app), newest answer first, at
most 20, each the same shape plus `"answer": {"choice", "text", "by", "where", "at", "picked_up"}` (`by` is the
answerer's name; `picked_up` is `{"app": "claude" | "chatgpt" | "other", "at"}` once one of the
asker's AI apps was given the answer, else `null`, MIP-4196). A question whose task reads as Closed, Rejected or Deleted (also through a closed parent or
milestone) is not open (MIP-3348): it leaves `questions` and `count` and, when the task changed in the
last 14 days, comes in `answered` with `"closed_with_task": true`, `"closed_at"` and `"answer": null`.
Reopening the task brings it back; answering it is still accepted. They are not counted in `count`, which stays the open ones.

`path` is the app path of the question's comment. While `AGENT_QUESTIONS` is off the answer is
`{"questions": [], "count": 0}`. The person answers wherever they are; the card only shows what is
open, and an agent that hears the answer elsewhere records it, which removes the question here.

`GET /api/v2/task/questions/by-task/?team_id=&task_id=` (MIP-3352) is the same data for one task's
comment list, for anyone who can open the task (the decider answers, the others read). No time
window, no 50 cap (the newest 200): every question on the task whose comment is still there.

    {"questions": [{"comment_id", "question", "options", "recommendation", "recommended_option",
                    "due_date", "decider": {"id", "name"}, "asked_by": {"id", "name"} | null, "asked_at",
                    "state": "open" | "answered" | "closed_with_task", "can_answer",
                    "answer": {"choice", "text", "by", "where", "at", "picked_up"} | null,
                    "closed_at"?: only when closed with the task}]}

`can_answer` is true for the decider of a question that is still open, unless a View only share
forbids posting on the task. It is false once the question is answered or closed with its task: the
app shows a quiet line there, though the answer route would still accept an answer on a closed one
(MIP-3348). Read only. 404 when the caller is not in the team or cannot open the
task; `{"questions": []}` while `AGENT_QUESTIONS` is off.
"""

from __future__ import annotations

from django.conf import settings
from rest_framework import status
from rest_framework.response import Response

from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.services import task_questions
from origin.services.share_roles import view_only_task_response
from origin.services.task_answer_pickup import APP_OTHER
from origin.services.task_questions import (
    STATE_CLOSED_WITH_TASK,
    closed_when,
    open_for_decider,
    questions_on_task,
    recently_answered_for_decider,
)
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.public.mcp.via_privacy import via_for_viewer
from origin.views.utils.request_validators import as_uuid
from origin.views.utils.scope_guards import is_live_team_member


class OpenTaskQuestionsView(AuthenticatedAPIView):
    def get(self, request):
        team = as_uuid(request.GET.get("team_id"))
        if team is None:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not getattr(settings, "AGENT_QUESTIONS", False):
            return Response({"questions": [], "count": 0}, status=status.HTTP_200_OK)
        ctx = ToolContext(team_id=str(team), user_id=str(request.user.id))
        out = [_row(q, ctx.user_id) for q in open_for_decider(ctx)]
        body: dict = {"questions": out, "count": len(out)}
        if request.GET.get("include_answered") == "1":
            body["answered"] = [
                _row(q, ctx.user_id, answered=True) for q in recently_answered_for_decider(ctx)
            ]
        return Response(body, status=status.HTTP_200_OK)


def _answer(q) -> dict:
    return {
        "choice": q.answer_option or None,
        "text": q.answer_text or None,
        "by": q.answered_by.username if q.answered_by else None,
        "where": q.answered_where or None,
        "at": q.answered_at.isoformat() if q.answered_at else None,
        "picked_up": (
            {"app": q.picked_up_app or APP_OTHER, "at": q.picked_up_at.isoformat()}
            if q.picked_up_at
            else None
        ),
    }


def _row(q, viewer_id: str, answered: bool = False) -> dict:
    row = {
        "task_id": q.task_id,
        "display_id": q.task.display_id,
        "task_title": q.task.title,
        "project_id": q.task.project_id,
        "comment_id": q.comment_id,
        "question": q.question,
        "options": q.options,
        "recommendation": q.recommendation,
        "recommended_option": task_questions.recommended_option(q.options, q.recommendation),
        "due_date": q.due_date.isoformat() if q.due_date else None,
        "asked_by": (
            {"id": str(q.asked_by_id), "name": q.asked_by.username} if q.asked_by else None
        ),
        "asked_at": q.created_at.isoformat(),
        "asked_via": via_for_viewer(q.ask_via, q.asked_by_id, viewer_id) if q.ask_via else None,
        "path": f"/workspace/tasks/project/{q.task.project_id}/task/{q.task_id}",
    }
    if answered and not q.answered_at:
        # Closed with its task (MIP-3348): no answer, only when it closed.
        row["closed_with_task"] = True
        row["closed_at"] = closed_when(q).isoformat()
        row["answer"] = None
    elif answered:
        row["answer"] = _answer(q)
    return row


NOT_FOUND = {"error": "Task not found."}


class TaskQuestionsOfTaskView(AuthenticatedAPIView):
    def get(self, request):
        team = as_uuid(request.GET.get("team_id"))
        if team is None:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not getattr(settings, "AGENT_QUESTIONS", False):
            return Response({"questions": []}, status=status.HTTP_200_OK)
        if not is_live_team_member(team, request.user.id):
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        ctx = ToolContext(team_id=str(team), user_id=str(request.user.id))
        try:
            task = task_questions._readable_task(request.GET.get("task_id"), ctx)
        except ToolError:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        rows, closed = questions_on_task(task)
        # A View only share reads but may not answer (the answer posts a comment): looked up once,
        # and only when this person decides a question that is still open.
        mine_open = any(not q.answered_at and str(q.decider_id) == ctx.user_id for q in rows)
        may_answer = (
            mine_open
            and not closed
            and view_only_task_response(task.task_id, request.user.id) is None
        )
        return Response(
            {"questions": [_task_row(q, task, closed, may_answer, ctx.user_id) for q in rows]},
            status=status.HTTP_200_OK,
        )


def _who(user_id, user) -> dict | None:
    return {"id": str(user_id), "name": user.username} if user_id and user else None


def _task_row(q, task, closed: bool, may_answer: bool, viewer_id: str) -> dict:
    """One question on the task, for the task's comment list (MIP-3352): the question, who decides,
    and where it stands. `state` is `open`, `answered` or `closed_with_task`; `can_answer` is true
    only for the decider of a question that is still open, who is allowed to post on the task."""
    state = "answered" if q.answered_at else STATE_CLOSED_WITH_TASK if closed else "open"
    row = {
        "comment_id": q.comment_id,
        "question": q.question,
        "options": q.options,
        "recommendation": q.recommendation,
        "recommended_option": task_questions.recommended_option(q.options, q.recommendation),
        "due_date": q.due_date.isoformat() if q.due_date else None,
        "decider": _who(q.decider_id, q.decider),
        "asked_by": _who(q.asked_by_id, q.asked_by),
        "asked_at": q.created_at.isoformat(),
        "state": state,
        "can_answer": state == "open" and may_answer and str(q.decider_id) == viewer_id,
        "answer": _answer(q) if state == "answered" else None,
    }
    if state == STATE_CLOSED_WITH_TASK:
        row["closed_at"] = task.ts_updated_at.isoformat()
    return row
