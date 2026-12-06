"""`GET /api/v2/agent/track-record/?team_id=&days=&project_id=&agent=&user_id=` (MIP-2834).

The "Changed by a person soon after" block of the Agent Activity tab: per app of the CALLER, how
many of its changes a person changed soon after. The numbers come from `services/agent_track_record`
(the same aggregation as the MCP tool `get_my_agent_track_record`); this view only checks the team,
reads the tab's filters, and names the listed items (task title, the person, the values).

Per member only: the service reads the caller's own app rows and call log, and nothing here can name
another member's app. `user_id` of someone else, or `agent=person`, answers with no apps. Gated by
`AGENT_TRACK_RECORD`: switched off it answers with no apps, so the tab shows no block.

Query: `days` 1 to 31 (default 7, as the tab); `project_id`; `agent` one of claude, chatgpt, api_key,
other_app, person; `user_id`.
"""

from __future__ import annotations

import uuid

from django.conf import settings
from rest_framework import status
from rest_framework.response import Response

from origin.models.common.user_models import CustomUser
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskMaster
from origin.services import agent_track_record
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import require_team_member_or_response

DEFAULT_DAYS = 7
MAX_DAYS = 31
# A value shown in an item: a status or a date, never a body.
_VALUE_MEASURES = ("closes_reopened", "status_changed_back", "due_date_changed_back")


def _bad(message: str) -> Response:
    return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)


def _empty(days: int) -> dict:
    return {
        "enabled": bool(settings.AGENT_TRACK_RECORD),
        "window": {"days": days},
        "agents": [],
        "items": [],
        "capped": False,
    }


def _scalar(raw):
    return raw if isinstance(raw, str) and len(raw) <= 60 else None


def _name(user: CustomUser | None) -> str:
    if user is None:
        return ""
    return (user.username or "").strip()


def _name_items(items: list[dict]) -> None:
    """Add the task title, the person's name and the two values to each item (3 queries)."""
    if not items:
        return
    ids = {i["agent_activity_id"] for i in items} | {i["person_activity_id"] for i in items}
    rows = {
        r.activity_id: r
        for r in TaskActivity.objects.filter(activity_id__in=ids).only(
            "activity_id", "actor_id", "action_type", "old_value", "new_value"
        )
    }
    users = {
        u.id: u
        for u in CustomUser.objects.filter(id__in={r.actor_id for r in rows.values() if r.actor_id})
    }
    titles = dict(
        TaskMaster.objects.filter(task_id__in={i["task_id"] for i in items}).values_list(
            "task_id", "title"
        )
    )
    for item in items:
        mine, fix = rows.get(item["agent_activity_id"]), rows.get(item["person_activity_id"])
        item["title"] = titles.get(item["task_id"], "")
        item["person"] = _name(users.get(fix.actor_id)) if fix else ""
        if item["measure"] in _VALUE_MEASURES and mine and fix:
            item["agent_value"] = _scalar(mine.new_value)
            item["person_value"] = _scalar(fix.new_value)


class AgentTrackRecordView(AuthenticatedAPIView):
    def get(self, request):
        team_id = request.GET.get("team_id")
        if not team_id:
            return _bad("team_id is required.")
        if res := require_team_member_or_response(request.user, team_id):
            return res
        try:
            raw_days = request.GET.get("days")
            days = int(raw_days) if raw_days not in (None, "") else DEFAULT_DAYS
            if not 1 <= days <= MAX_DAYS:
                raise ValueError("days")
            raw_project = request.GET.get("project_id")
            project_id = int(raw_project) if raw_project not in (None, "") else None
            agent = request.GET.get("agent") or None
            if agent is not None and agent not in (*agent_track_record.AGENTS, "person"):
                raise ValueError("agent")
            user_id = request.GET.get("user_id") or None
            if user_id is not None:
                user_id = str(uuid.UUID(user_id))
        except (ValueError, TypeError, AttributeError):
            return _bad("Invalid query: days, project_id, agent or user_id.")

        if not settings.AGENT_TRACK_RECORD:
            return Response(_empty(days), status=status.HTTP_200_OK)
        # The block holds the caller's own apps: another person's filter, or "a person", has none.
        if agent == "person" or (user_id is not None and user_id != str(request.user.id)):
            return Response(_empty(days), status=status.HTTP_200_OK)

        payload = agent_track_record.build(
            viewer_id=request.user.id,
            team_id=team_id,
            days=days,
            agent=agent,
            project_id=project_id,
        )
        _name_items(payload["items"])
        payload.pop("wording", None)
        payload["enabled"] = True
        return Response(payload, status=status.HTTP_200_OK)
