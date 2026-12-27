"""`POST /api/v2/task/titleHint/` (MIP-4098): is there already a task like the title being typed?

    {"projectId", "title", "parentTaskId"?, "milestoneId"?}
    -> {"task": null | {taskId, displayId, title, status, customStatusId, isMilestone}}

It writes nothing. It is a POST so that a half-written title is not in an address, which logs keep.
404 while the switch is off, and for a project the caller is not on. The rule is
`services.task_title_hint`.
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response

from origin.models.project.prj_models import ProjectMaster
from origin.services import task_title_hint
from origin.services.throttles import TitleHintThrottle, with_defaults
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import is_project_member

#: The largest id the database holds.
_MAX_ID = 2**63 - 1


def _id(value) -> int | None:
    """A positive whole number, else None. True is not one."""
    ok = isinstance(value, int) and not isinstance(value, bool) and 0 < value <= _MAX_ID
    return value if ok else None


class TaskTitleHintView(AuthenticatedAPIView):
    throttle_classes = with_defaults(TitleHintThrottle)

    def post(self, request):
        if not task_title_hint.enabled():
            return Response({"error": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        project_id = _id(request.data.get("projectId"))
        title = request.data.get("title")
        if project_id is None or not isinstance(title, str):
            return Response(
                {"error": "projectId and title are required."}, status=status.HTTP_400_BAD_REQUEST
            )
        # Every member may open every task of the project, so this is the whole access rule.
        if not is_project_member(project_id, request.user.id, live_only=True):
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        team_id = ProjectMaster.objects.values_list("team_id", flat=True).get(project_id=project_id)
        task = task_title_hint.hint_for_title(
            project_id=project_id,
            team_id=team_id,
            title=title,
            parent_task_id=_id(request.data.get("parentTaskId")),
            milestone_id=_id(request.data.get("milestoneId")),
        )
        return Response({"task": task})
