"""`/api/v2/task/<task_id>/repeat/` (MIP-4105): read, set, change, pause, resume and stop the repeat of
a task. The rules are `services.task_repeats`. Every method answers 404 while the switch is off.

    GET     {"repeat": {...} | null, "planAllows": bool}
    PUT     {"frequency", "weekdays"?, "monthDay"?, "daysBefore"?}    sets it, or replaces the rule
    PATCH   {"paused": true | false}
    DELETE  stops it; the tasks stay

Whoever can edit the task may do each of them, on any task of the repeat. Setting and resuming also
take someone who can create tasks in the project, and the plan.
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response

from origin.models.task.task_models import TaskMaster
from origin.services import task_repeats
from origin.services.archive import archived_task_response
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import can_access_task


def _refused(exc: task_repeats.RepeatRefused) -> Response:
    return Response({"error": exc.message, "code": exc.code}, status=exc.status)


class TaskRepeatView(AuthenticatedAPIView):
    def _refusal(self, request, task_id: int, *, write: bool) -> Response | None:
        if not task_repeats.enabled():
            return Response({"error": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if not can_access_task(task_id, request.user.id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        return archived_task_response(task_id, request.user.id) if write else None

    def _answer(self, request, task_id: int) -> Response:
        task = TaskMaster.objects.select_related("repeat__owner").get(task_id=task_id)
        return Response(
            {
                "repeat": task_repeats.detail(task, request.user.id),
                "planAllows": task_repeats.plan_allows(request.user.id),
            }
        )

    def get(self, request, task_id: int):
        return self._refusal(request, task_id, write=False) or self._answer(request, task_id)

    def put(self, request, task_id: int):
        if res := self._refusal(request, task_id, write=True):
            return res
        try:
            task_repeats.set_rule(task_id, request.user, request.data)
        except task_repeats.RepeatRefused as exc:
            return _refused(exc)
        return self._answer(request, task_id)

    def patch(self, request, task_id: int):
        if res := self._refusal(request, task_id, write=True):
            return res
        paused = request.data.get("paused") if isinstance(request.data, dict) else None
        if not isinstance(paused, bool):
            return Response(
                {"error": "paused must be true or false.", "code": "invalid"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            if paused:
                task_repeats.pause(task_id)
            else:
                task_repeats.resume(task_id, request.user)
        except task_repeats.RepeatRefused as exc:
            return _refused(exc)
        return self._answer(request, task_id)

    def delete(self, request, task_id: int):
        if res := self._refusal(request, task_id, write=True):
            return res
        try:
            task_repeats.stop(task_id)
        except task_repeats.RepeatRefused as exc:
            return _refused(exc)
        return self._answer(request, task_id)
