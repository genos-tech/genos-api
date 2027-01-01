"""`GET /api/v2/agent/first-steps/?team_id=` (MIP-4187): what the first-steps page waits for.

`{connected, app, record}` about the asking person in one team; the rules are in
`services/first_steps`. Someone outside the team gets the sibling endpoints' 404.
"""

from __future__ import annotations

import uuid

from rest_framework import status
from rest_framework.response import Response

from origin.services import first_steps
from origin.services.session_auth import SessionJWTAuthentication
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import require_team_member_or_response


class FirstStepsView(AuthenticatedAPIView):
    # The signed-in app only: an API key has no use for it.
    authentication_classes = [SessionJWTAuthentication]

    def get(self, request):
        try:
            team_id = str(uuid.UUID(request.GET.get("team_id") or ""))
        except ValueError:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if res := require_team_member_or_response(request.user, team_id):
            return res
        return Response(first_steps.build(viewer_id=request.user.id, team_id=team_id))
