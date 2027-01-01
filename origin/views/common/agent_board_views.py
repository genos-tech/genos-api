"""`GET /api/v2/agent/board/?team_id=&summary=` (MIP-4201): the Inbox's "Agent work" tab.

The viewer's own AI apps in one team: what is active now, finished today, planned and not
confirmed. What each list means, and what it never claims, is in `services/agent_board`.

`summary=1` answers only `{connected, trial_ends_at}`, which the Inbox needs before the tab is
open. The full answer adds `active`, `finished`, `planned` and `unconfirmed`, each
`{items, total}`. A viewer outside the team gets the sibling endpoints' 404. Read only.
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response

from origin.services import agent_board
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_uuid
from origin.views.utils.scope_guards import require_team_member_or_response


class AgentBoardView(AuthenticatedAPIView):
    def get(self, request):
        team = as_uuid(request.GET.get("team_id"))
        if team is None:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if res := require_team_member_or_response(request.user, str(team)):
            return res
        if request.GET.get("summary") == "1":
            body = agent_board.summary(request.user)
        else:
            body = agent_board.build(request.user, str(team))
        return Response(body, status=status.HTTP_200_OK)
