"""What a tidy report's lines can be answered with. Every route answers 404 while the switch is
off.

`/api/v2/task/<task_id>/not-same/<other_id>/` (MIP-4097), the rules in `services.tidy_pairs`: two
tasks that look like the same work are not.

    POST    remembers it, for everyone in the project; neither task changes
    DELETE  takes it back

Whoever can edit both tasks may do each of them. Saying it twice is the same as once.

The buttons (MIP-4100), the rules in `services.tidy_fix`. A press carries what the report saw
(`seen`); a task that differs is not touched and the answer is 409 `changed`.

    POST /api/v2/task/<task_id>/tidy-fix/          {code, seen, to? | parent_id? (0: under nothing)}
    POST /api/v2/task/<task_id>/tidy-date/         {code, seen, task_id, field, date, picked, was?}
    GET  /api/v2/task/<task_id>/tidy-places/       ?q: where "Move it" can put the task
    GET  /api/v2/task/<task_id>/same-as/<keep_id>/ ?seen&other_seen: what marking would do
    POST /api/v2/task/<task_id>/same-as/<keep_id>/ {seen, other_seen}: <task_id> is the same work
    POST /api/v2/task/tidy-undo/                   {undo}

The card "How this project is managed" (MIP-4099), `services.tidy_card`, for a member of the
project:

    GET  /api/v2/task/tidy-card/<project_id>/            the counts
    GET  /api/v2/task/tidy-card/<project_id>/?list=tidy  the list behind one: new, closed, placed, tidy
"""

from __future__ import annotations

from datetime import date

from rest_framework import status
from rest_framework.response import Response

from origin.models.project.prj_models import ProjectMaster
from origin.search_engine.agent.tools.base import ToolContext
from origin.services import project_tidy, tidy_card, tidy_fix, tidy_pairs
from origin.services.archive import archived_task_response
from origin.services.schedule_jobs import TIDY_DATE_CODES
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import can_access_task, is_project_member


class TaskNotSameView(AuthenticatedAPIView):
    def _write(self, request, task_id: int, other_id: int, act) -> Response:
        not_found = Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        if not project_tidy.enabled() or not can_access_task(task_id, request.user.id):
            return not_found
        if res := archived_task_response(task_id, request.user.id):
            return res
        try:
            act(request.user.id, task_id, other_id)
        except tidy_pairs.PairNotFound:
            return not_found
        return Response(status=status.HTTP_204_NO_CONTENT)

    def post(self, request, task_id: int, other_id: int):
        return self._write(request, task_id, other_id, tidy_pairs.say_not_same)

    def delete(self, request, task_id: int, other_id: int):
        return self._write(request, task_id, other_id, tidy_pairs.take_back)


def _answer(act) -> Response:
    """`act`'s result, or why nothing was changed."""
    if not project_tidy.enabled():
        return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
    try:
        return Response(act())
    except tidy_fix.Refused as refused:
        return Response(
            {"error": "Nothing was changed.", "code": refused.code}, status=refused.http
        )


def _bad_request() -> Response:
    return Response({"error": "The request is not valid."}, status=status.HTTP_400_BAD_REQUEST)


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _id(value: object, low: int = 1) -> int | None:
    return value if type(value) is int and low <= value < 2**63 else None


def _day(value: object) -> date | None:
    text = _text(value)
    if len(text) != 10:
        return None
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return None
    # A year typed short ("0202") is a slip, not a date.
    return day if 2000 <= day.year <= 2200 else None


class TidyFixView(AuthenticatedAPIView):
    def post(self, request, task_id: int):
        data = request.data if isinstance(request.data, dict) else {}
        parent_id = data.get("parent_id")
        if parent_id is not None and _id(parent_id, low=0) is None:
            return _bad_request()
        return _answer(
            lambda: tidy_fix.apply_fix(
                request.user.id,
                task_id,
                code=_text(data.get("code")),
                seen=_text(data.get("seen")),
                to=_text(data.get("to")) or None,
                parent_id=parent_id,
            )
        )


class TidyDateView(AuthenticatedAPIView):
    def post(self, request, task_id: int):
        data = request.data if isinstance(request.data, dict) else {}
        target, day = _id(data.get("task_id")), _day(data.get("date"))
        code, name = _text(data.get("code")), _text(data.get("field"))
        if (
            target is None
            or day is None
            or code not in TIDY_DATE_CODES
            or name not in ("due_date", "start_date")
        ):
            return _bad_request()
        return _answer(
            lambda: tidy_fix.move_date(
                request.user.id,
                task_id,
                code=code,
                seen=_text(data.get("seen")),
                target_id=target,
                name=name,
                to=day,
                picked=data.get("picked") is True,
                was=_day(data.get("was")),
            )
        )


class TidyPlacesView(AuthenticatedAPIView):
    def get(self, request, task_id: int):
        return _answer(
            lambda: tidy_fix.places(request.user.id, task_id, request.query_params.get("q", ""))
        )


class TaskSameAsView(AuthenticatedAPIView):
    def get(self, request, task_id: int, other_id: int):
        return _answer(
            lambda: tidy_fix.preview_same(
                request.user.id,
                task_id,
                other_id,
                seen=request.query_params.get("seen", ""),
                other_seen=request.query_params.get("other_seen", ""),
            )
        )

    def post(self, request, task_id: int, other_id: int):
        data = request.data if isinstance(request.data, dict) else {}
        return _answer(
            lambda: tidy_fix.mark_same(
                request.user.id,
                task_id,
                other_id,
                seen=_text(data.get("seen")),
                other_seen=_text(data.get("other_seen")),
            )
        )


class TidyUndoView(AuthenticatedAPIView):
    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        return _answer(lambda: tidy_fix.undo(request.user.id, _text(data.get("undo"))))


class TidyCardView(AuthenticatedAPIView):
    def get(self, request, project_id: int):
        not_found = Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if not project_tidy.enabled() or not is_project_member(
            project_id, request.user.id, live_only=True
        ):
            return not_found
        # Nothing in an archived project can be tidied.
        project = (
            ProjectMaster.objects.filter(project_id=project_id, archived_at__isnull=True)
            .values("team_id")
            .first()
        )
        if project is None or project["team_id"] is None:
            return not_found
        ctx = ToolContext(team_id=str(project["team_id"]), user_id=str(request.user.id))
        which = request.query_params.get("list")
        if which is None:
            return Response(tidy_card.counts(ctx, project_id))
        if which not in tidy_card.LISTS:
            return _bad_request()
        return Response(tidy_card.listing(ctx, project_id, which))
