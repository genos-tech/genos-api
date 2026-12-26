"""The phone app's question before AI is used (MIP-3489). See `services/ai_consent.py`.

GET /api/v2/ai-consent/  -> {required, agreed, version}
PUT /api/v2/ai-consent/     {agreed, version}  -> the same

`required` is true when this request is one the question applies to, so a client shows it only
then. A yes names the version of the wording that was shown; another one is refused.
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response

from origin.services import ai_consent, app_words
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import body_object


class AiConsentView(AuthenticatedAPIView):
    def get(self, request):
        return self._state(request)

    def put(self, request):
        body = body_object(request)
        agreed = body.get("agreed")
        if not isinstance(agreed, bool):
            return Response({"error": "agreed_required"}, status=status.HTTP_400_BAD_REQUEST)
        # A no is a no whatever was shown.
        if agreed and body.get("version") != ai_consent.VERSION:
            return Response({"error": "version_outdated"}, status=status.HTTP_409_CONFLICT)
        ai_consent.record(request.user, agreed=agreed)
        return self._state(request)

    def _state(self, request) -> Response:
        return Response(
            {
                "required": ai_consent.is_required() and app_words.from_app(request),
                "agreed": ai_consent.has_agreed(request.user),
                "version": ai_consent.VERSION,
            }
        )
