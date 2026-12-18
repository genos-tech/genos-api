"""`GET /api/v2/task/agentPresence/?team_id=&task_ids=1,2,3`: AI sessions on tasks, a hint (MIP-3283).

For the chip next to a task: which AI sessions (Claude, ChatGPT, other) touched each task in the last
30 minutes. Answers `{"tasks": {"<task id>": [{app, userId, userName, lastSeen, lastOp, isYou}, ...]}}`
and names only the tasks that have a session. The rules (the viewer's own agents from reads and
writes, a teammate's agent from writes only, the viewer's current access) are
`origin/services/task_presence`.

It is a route of its own, not a field of the task list rows: the project list is cached for every
viewer and synced to browsers as a delta, and what an agent did a minute ago is neither the same for
two viewers nor a change of the task row.
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response

from origin.services import task_presence
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import require_team_member_or_response

MAX_IDS = 200


class TaskAgentPresenceView(AuthenticatedAPIView):
    def get(self, request):
        team_id = request.GET.get("team_id")
        if not team_id:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if res := require_team_member_or_response(request.user, team_id):
            return res
        ids = []
        for raw in (request.GET.get("task_ids") or "").split(",")[:MAX_IDS]:
            raw = raw.strip()
            if raw.isdigit():
                ids.append(int(raw))
        found = task_presence.presence_for_tasks(ids, request.user.id, team_id)
        return Response(
            {"tasks": {str(k): task_presence.rest_rows(v) for k, v in found.items()}},
            status=status.HTTP_200_OK,
        )
