"""The signed-in phones in Settings > Security (MIP-3538). See `services/app_sessions.py`.

    GET    /api/v2/user/app-sessions/                          -> [{id, app, signed_in_at, last_used_at}]
    DELETE /api/v2/user/app-sessions/        {recent_auth_token}  -> {signed_out}   all of them
    DELETE /api/v2/user/app-sessions/<id>/   {recent_auth_token}  -> 204            one

The caller's own only: another person's id is a 404, like one that never was. Signing out asks to
confirm like the other security settings (`recent_auth`). Signed-in people only: no API key and no
connected app. Every route answers 404 while `APP_SESSION_ENABLED` is off.
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from origin.models.common.security_event_models import SecurityAction
from origin.services import app_sessions, recent_auth
from origin.services.app_signin import PHONE
from origin.services.security_events import record_security_event
from origin.services.session_auth import SessionJWTAuthentication
from origin.services.throttles import WindowRateThrottle, with_defaults
from origin.views.common.base_auth_api_view import AuthenticatedAPIView


class SignedInPhonesThrottle(WindowRateThrottle):
    """Open when the counter store is down: a person must be able to sign a phone out."""

    rate = "60/hour"
    scope = "signed_in_phones"
    methods = frozenset({"DELETE"})


class _PhonesView(AuthenticatedAPIView):
    authentication_classes = [SessionJWTAuthentication]
    throttle_classes = with_defaults(SignedInPhonesThrottle)

    def initial(self, request, *args, **kwargs):
        if not app_sessions.is_enabled():
            raise NotFound()
        super().initial(request, *args, **kwargs)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def sign_out(self, request, session_id=None) -> int:
        count = app_sessions.sign_out(request.user, session_id)
        if count:
            record_security_event(
                SecurityAction.PHONE_SIGNED_OUT,
                request=request,
                actor=request.user,
                target_type="app_session",
                target_id=session_id or "",
                metadata={"app": PHONE, "count": count},
            )
        return count


class SignedInPhonesView(_PhonesView):
    def get(self, request):
        return Response(
            [
                {
                    "id": str(session.id),
                    "app": session.client_id,
                    "signed_in_at": session.ts_created_at.isoformat(),
                    "last_used_at": session.ts_renewed_at.isoformat(),
                }
                for session in app_sessions.signed_in(request.user)
            ]
        )

    def delete(self, request):
        if gate := recent_auth.sensitive_refusal(request):
            return gate
        return Response({"signed_out": self.sign_out(request)})


class SignedInPhoneView(_PhonesView):
    def delete(self, request, session_id):
        if session_id not in {session.id for session in app_sessions.signed_in(request.user)}:
            raise NotFound()
        if gate := recent_auth.sensitive_refusal(request):
            return gate
        self.sign_out(request, session_id)
        return Response(status=status.HTTP_204_NO_CONTENT)
