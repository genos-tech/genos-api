"""The facts the project chat's filter reads, per task card (MIP-3053).

`GET /api/v3/channels/{channel_id}/card-facets/`

For a PM (project) chat only: one entry per task or milestone that has a live card in it, with the
task's own fields (status, priority, tags, milestone, sprint, assignee, due date), the status it
reads as under the closed-ancestor rule, and the roles the CALLER has in it (`mine`). The filter
runs in the browser, over the cards the browser already holds; this is what it filters by. See
`services/pm_card_facets` for what each role means and why the facts are not on the messages.
"""

from rest_framework import status
from rest_framework.response import Response

from origin.models.chat.unified_models import ChannelKind
from origin.services.pm_card_facets import card_facets
from origin.views.chat.message_views import _verify_member_or_404
from origin.views.common.base_auth_api_view import AuthenticatedAPIView


class PmCardFacetsView(AuthenticatedAPIView):
    """GET /api/v3/channels/{channel_id}/card-facets/"""

    def get(self, request, channel_id):
        channel = _verify_member_or_404(channel_id, request.user)
        if channel.kind != ChannelKind.PM:
            return Response(
                {"error": "Only a project chat has task cards."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({"facets": card_facets(channel, request.user)})
