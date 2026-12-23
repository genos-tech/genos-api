"""Your own chat drafts (MIP-3525): read them, discard one.

Both routes answer 404 while `CHAT_DRAFTS_ENABLED` is off. No route creates or sends a draft.
The session token only: an API key or a connected app cannot read drafts here.
"""

from django.http import Http404
from rest_framework import status
from rest_framework.response import Response

from origin.services import chat_drafts
from origin.views.common.base_auth_api_view import AuthenticatedAPIView


def _row(draft) -> dict:
    return {
        "id": str(draft.id),
        "channel_id": str(draft.channel_id),
        "thread_root_id": str(draft.thread_root_id) if draft.thread_root_id else None,
        "body": draft.body,
        "body_text": draft.body_text,
        "app": draft.app,
        "updated_at": draft.ts_updated_at.isoformat(),
        "expires_at": draft.expires_at.isoformat(),
    }


def _require_switch() -> None:
    if not chat_drafts.enabled():
        raise Http404("Not found.")


class ChatDraftListView(AuthenticatedAPIView):
    """GET /api/v3/chat/drafts/ - every draft waiting for the caller (at most 20)."""

    def get(self, request):
        _require_switch()
        return Response({"drafts": [_row(d) for d in chat_drafts.waiting_drafts(request.user.id)]})


class ChatDraftView(AuthenticatedAPIView):
    """DELETE /api/v3/chat/drafts/{id}/ - discard one of the caller's drafts."""

    def delete(self, request, draft_id):
        _require_switch()
        if not chat_drafts.discard(request.user.id, draft_id):
            raise Http404("Draft not found.")
        return Response(status=status.HTTP_204_NO_CONTENT)
