"""Apple push for the Genos phone app (MIP-3487).

  GET    /api/v2/app/push/   {"enabled": bool}: whether this server sends to iPhones at all
  POST   /api/v2/app/push/   {token, environment, bundle_id, key, device_id?, language?, team_id?,
                              calls?, voip_token?}
  DELETE /api/v2/app/push/   this phone gets no more notifications
  POST   /api/v2/app/push/reply/   {pass, text}: an answer typed inside a notification
  POST   /api/v2/app/push/ring/    {pass, decline?}: what became of a call the phone's screen shows

For the app's own session: a web session or a key has no phone to register. A registration ends
with its session (`services/app_push_devices`). While the server has no APNs key, `enabled` is
false, the app asks nobody for permission and a registration answers 404.
"""

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from origin.serializers.common.notification_serializers import AppPushDeviceSerializer
from origin.services import app_push_devices, push_replies, push_rings
from origin.services.apns_sender import apns_configured
from origin.services.session_auth import APP_GENERATION_CLAIM, FAMILY_CLAIM
from origin.services.throttles import AuthThrottle
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.common.object_body import ObjectBodyMixin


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


class AppPushReplyThrottle(AuthThrottle):
    """By address, and many phones can be behind one."""

    rate = "600/hour"
    scope = "app_push_reply"


class AppPushReplyView(ObjectBodyMixin, APIView):
    """An answer typed inside a notification. The pass in the notification says for whom, where and
    for how long (`services/push_replies`): the closed app has no session at hand. Whatever is not
    taken here, the app sends itself when it is opened, with the same id."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [AppPushReplyThrottle]

    def post(self, request):
        try:
            answer = push_replies.send(request.data.get("pass"), request.data.get("text"))
        except push_replies.ReplyRefused as refused:
            return Response(refused.payload, status=refused.status)
        return Response(answer, status=status.HTTP_201_CREATED)


class AppPushRingThrottle(AuthThrottle):
    """By address. A phone that rings asks every two seconds for half a minute, and an office with
    many phones is one address. Refused, a phone rings on until its time is over."""

    rate = "6000/hour"
    scope = "app_push_ring"


class AppPushRingView(ObjectBodyMixin, APIView):
    """What became of the call on the phone's own call screen (`services/push_rings`):
    `{"state": "rings" | "answered" | "declined" | "over"}`. With `decline: true` it is declined
    first. The pass in the push says which call and whose phone; a wrong or an old one is "over"."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [AppPushRingThrottle]

    def post(self, request):
        given = request.data.get("pass")
        if request.data.get("decline") is True:
            state = push_rings.DECLINED if push_rings.decline(given) else push_rings.OVER
        else:
            state = push_rings.state(given)
        return Response({"state": state}, status=status.HTTP_200_OK)
