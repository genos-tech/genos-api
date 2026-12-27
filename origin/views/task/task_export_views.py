"""GET /api/v2/task/export/?project_id= : the project's tasks as a CSV file (MIP-2743).

The file is `services/task_export`. Who may: a member of the project who is also on the project's
team (any role but guest). A guest, or a member of a connected team that the project is shared
with, reads tasks in the app but takes no copy of them all. A project that is not the caller's
answers 404, as for a missing one.
"""

import logging
import re

from django.http import StreamingHttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from origin.models.project.prj_models import ProjectMaster
from origin.services import task_export
from origin.services.member_roles import is_guest_role, resolve_project_role
from origin.services.throttles import TaskExportThrottle, with_defaults
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import is_project_member, is_team_member

logger = logging.getLogger(__name__)


def _refuse(code, http_status):
    return Response({"error": code, "code": code}, status=http_status)


class TaskExportView(AuthenticatedAPIView):
    throttle_classes = with_defaults(TaskExportThrottle)

    def get(self, request):
        project_id = request.query_params.get("project_id")
        project = None
        if project_id and is_project_member(project_id, request.user.id, live_only=True):
            project = ProjectMaster.objects.filter(project_id=project_id).first()
        if project is None:
            return _refuse("project_not_found", status.HTTP_404_NOT_FOUND)
        if not is_team_member(project.team_id, request.user.id) or is_guest_role(
            resolve_project_role(project, request.user.id)
        ):
            return _refuse("forbidden", status.HTTP_403_FORBIDDEN)

        response = StreamingHttpResponse(
            task_export.stream(project), content_type="text/csv; charset=utf-8"
        )
        code = re.sub(r"[^A-Za-z0-9_-]", "", project.code or "") or "project"
        stamp = timezone.now().strftime("%Y%m%d")
        response["Content-Disposition"] = f'attachment; filename="{code}-tasks-{stamp}.csv"'
        response["Cache-Control"] = "no-store"
        logger.info("[task] csv export user=%s project=%s", request.user.pk, project.project_id)
        return response
