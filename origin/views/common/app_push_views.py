"""Apple push for the Genos phone app (MIP-3487).

  GET    /api/v2/app/push/   {"enabled": bool}: whether this server sends to iPhones at all
  POST   /api/v2/app/push/   {token, environment, bundle_id, key, device_id?, language?, team_id?,
                              calls?}
  DELETE /api/v2/app/push/   this phone gets no more notifications

For the app's own session: a web session or a key has no phone to register. A registration ends
with its session (`services/app_push_devices`). While the server has no APNs key, `enabled` is
false, the app asks nobody for permission and a registration answers 404.
"""

from rest_framework import status
from rest_framework.response import Response

from origin.serializers.common.notification_serializers import AppPushDeviceSerializer
from origin.services import app_push_devices
from origin.services.apns_sender import apns_configured
from origin.services.session_auth import APP_GENERATION_CLAIM, FAMILY_CLAIM
from origin.views.common.base_auth_api_view import AuthenticatedAPIView


def _app_session_id(request) -> str:
    """The app session this request was made with, or "" when it is none."""
    token = request.auth
    try:
        if token is None or APP_GENERATION_CLAIM not in token:
            return ""
        return token.get(FAMILY_CLAIM) or ""
    except (AttributeError, TypeError):
        return ""


def _app_only() -> Response:
    return Response({"error": "app_only"}, status=status.HTTP_403_FORBIDDEN)


class AppPushView(AuthenticatedAPIView):
    def get(self, request):
        return Response({"enabled": apns_configured()}, status=status.HTTP_200_OK)

    def post(self, request):
        session_id = _app_session_id(request)
        if not session_id:
            return _app_only()
        if not apns_configured():
            return Response({"error": "push_off"}, status=status.HTTP_404_NOT_FOUND)
        serializer = AppPushDeviceSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        fields = dict(serializer.validated_data)
        fields["topic"] = fields.pop("bundle_id")
        if not app_push_devices.register(request.user, session_id, **fields):
            return _app_only()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def delete(self, request):
        session_id = _app_session_id(request)
        if not session_id:
            return _app_only()
        app_push_devices.unregister(session_id)
        return Response(status=status.HTTP_204_NO_CONTENT)
