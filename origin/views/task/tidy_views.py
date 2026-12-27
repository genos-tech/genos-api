"""`/api/v2/task/<task_id>/not-same/<other_id>/` (MIP-4097): two tasks that look like the same work
are not. The rules are `services.tidy_pairs`. Every method answers 404 while the switch is off.

    POST    remembers it, for everyone in the project; neither task changes
    DELETE  takes it back

Whoever can edit both tasks may do each of them. Saying it twice is the same as once.
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response

from origin.services import project_tidy, tidy_pairs
from origin.services.archive import archived_task_response
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import can_access_task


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
