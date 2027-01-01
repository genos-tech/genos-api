"""`GET /api/v2/note/decisions/` (MIP-4234): the Decisions list of a team the caller is in.

Read-only. Which notes it names, and what it says about each, is `services/note_decisions.py`.
"""

from rest_framework import status
from rest_framework.response import Response

from origin.services import note_decisions
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_int, as_uuid, validate_request_data
from origin.views.utils.scope_guards import is_live_team_member


class NoteDecisionListView(AuthenticatedAPIView):
    def get(self, request):
        data = {"team_id": as_uuid(request.GET.get("team_id"))}
        if res := validate_request_data(data):
            return res
        if not is_live_team_member(data["team_id"], request.user.id):
            return Response(
                {"error": "You are not a member of this team."}, status=status.HTTP_403_FORBIDDEN
            )

        offset = as_int(request.GET.get("offset")) or 0
        limit = as_int(request.GET.get("limit")) or note_decisions.PAGE_SIZE
        return Response(
            note_decisions.list_decisions(
                team_id=data["team_id"],
                user_id=request.user.id,
                view=request.GET.get("view"),
                project_id=as_int(request.GET.get("project_id")),
                query=request.GET.get("q", "")[:200],
                offset=max(offset, 0),
                limit=min(max(limit, 1), note_decisions.MAX_PAGE_SIZE),
            ),
            status=status.HTTP_200_OK,
        )
