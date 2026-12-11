"""Passkey registration (MIP-2980, plan sections 6.2 and 6.3).

    POST /api/v2/user/passkeys/register/options/   {recent_auth_token}      -> {challenge_id, publicKey}
    POST /api/v2/user/passkeys/register/verify/    {challenge_id, credential, label?} -> the new passkey
    GET    /api/v2/user/passkeys/                  -> [{id, label, created_at, last_used_at, synced, suspended}]
    PATCH  /api/v2/user/passkeys/<id>/             {label}
    DELETE /api/v2/user/passkeys/<id>/             {recent_auth_token}  -> {accepted}
    POST   /api/v2/user/passkeys/<id>/confirm/     {recent_auth_token}  -> the passkey, usable again

Everything answers 404 until `PASSKEYS_ENABLED`, before authentication is even looked at, so a
switch that is off reveals nothing. JWT sessions only: an API key or an AI app cannot plant a
sign-in method. Adding a passkey is a lasting foothold like an API key, so it asks for the
password again (or, for an account with no password, a fresh provider sign-in).

A removal answers with `accepted`: the RP ID, the owner's user handle and the credential ids still
on the account, which the page passes to the password manager. It is the only answer that lists
them to a signed-in page outside a ceremony, and it sits behind the same fresh confirmation as the
removal. A DELETE answer is not cached.
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.response import Response

from origin.models.common.passkey_models import UserPasskey
from origin.models.common.security_event_models import SecurityAction
from origin.services import (
    passkey_alert,
    passkey_challenges,
    passkey_register,
    passkeys,
    recent_auth,
)
from origin.services.security_events import record_security_event
from origin.services.session_auth import SessionJWTAuthentication
from origin.services.session_tokens import end_other_sessions, family_of
from origin.services.throttles import WindowRateThrottle, with_defaults
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import body_object

logger = logging.getLogger(__name__)


class _AuditNotWritten(Exception):
    pass


class PasskeyManageThrottle(WindowRateThrottle):
    """Add, rename and remove, per person. Each asks for the password or a fresh sign-in, so a
    hijacked session must not get to guess at it: refuse with the cache down rather than allow."""

    rate = "30/hour"
    scope = "passkey_manage"
    fail_closed = True


def serialize(passkey) -> dict:
    """Never the credential id or the key."""
    return {
        "id": str(passkey.id),
        "label": passkey.label,
        "created_at": passkey.ts_created_at.isoformat(),
        "last_used_at": passkey.last_used_at.isoformat() if passkey.last_used_at else None,
        "synced": bool(passkey.backup_state),
        "suspended": passkey.is_suspended,
        "suspended_reason": passkey.suspended_reason if passkey.is_suspended else None,
    }


def refusal(code: str, message: str, http_status: int, **extra) -> Response:
    return Response({"code": code, "error": message, **extra}, status=http_status)


def unavailable() -> Response:
    return refusal(
        "passkey_unavailable", "Passkeys are unavailable right now. Try again shortly.", 503
    )


class PasskeyView(AuthenticatedAPIView):
    """Base: 404 while the switch is off (checked before authentication), JWT only."""

    authentication_classes = [SessionJWTAuthentication]

    def initial(self, request, *args, **kwargs):
        if not passkeys.enabled():
            raise Http404
        super().initial(request, *args, **kwargs)


class PasskeyRegisterOptionsView(PasskeyView):
    throttle_classes = with_defaults(PasskeyManageThrottle)

    def post(self, request):
        if gate := recent_auth.passkey_refusal(request):
            return gate
        try:
            challenge_id, options = passkey_register.begin(request.user)
        except passkey_register.PasskeyError as exc:
            return refusal(exc.code, exc.message, exc.http_status)
        except passkey_challenges.ChallengeStoreUnavailable:
            return unavailable()
        response = Response({"challenge_id": challenge_id, "publicKey": options})
        response["Cache-Control"] = "no-store"
        return response


class PasskeyRegisterVerifyView(PasskeyView):
    throttle_classes = with_defaults(PasskeyManageThrottle)

    def post(self, request):
        body = body_object(request)
        try:
            passkey = passkey_register.finish(
                request.user,
                challenge_id=body.get("challenge_id"),
                credential=body.get("credential"),
                label=body.get("label"),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
            )
        except passkey_register.PasskeyError as exc:
            return refusal(exc.code, exc.message, exc.http_status)
        except passkey_challenges.ChallengeStoreUnavailable:
            return unavailable()
        record_security_event(
            SecurityAction.PASSKEY_ADDED,
            request=request,
            actor=request.user,
            target_type="passkey",
            target_id=passkey.id,
            metadata={"passkey_id": str(passkey.id)},
        )
        passkey_alert.notify(request.user, event=passkey_alert.ADDED, label=passkey.label)
        return Response(serialize(passkey), status=status.HTTP_201_CREATED)


class PasskeyListView(PasskeyView):
    """The caller's own passkeys, newest first. Never the credential id or the key."""

    def get(self, request):
        rows = UserPasskey.objects.filter(user=request.user).order_by("-ts_created_at")
        return Response([serialize(row) for row in rows])


class PasskeyDetailView(PasskeyView):
    throttle_classes = with_defaults(PasskeyManageThrottle)

    def _row(self, request, passkey_id):
        # Scoped to the caller: another person's id is a 404, not a 403.
        return get_object_or_404(UserPasskey, pk=passkey_id, user=request.user)

    def patch(self, request, passkey_id):
        row = self._row(request, passkey_id)
        label = passkeys.clean_label(body_object(request).get("label"))
        if label is None:
            return refusal("invalid_label", "Use 1 to 64 characters for the name.", 400)
        # The audit row is written in the row's own transaction, and a failed write undoes the
        # rename: a name never changes without leaving its trace.
        try:
            with transaction.atomic():
                row.label = label
                row.save(update_fields=["label"])
                event = record_security_event(
                    SecurityAction.PASSKEY_RENAMED,
                    request=request,
                    actor=request.user,
                    target_type="passkey",
                    target_id=row.id,
                    metadata={"passkey_id": str(row.id)},
                )
                if event is None:
                    raise _AuditNotWritten
        except _AuditNotWritten:
            return unavailable()
        return Response(serialize(row))

    def delete(self, request, passkey_id):
        row = self._row(request, passkey_id)
        if gate := recent_auth.passkey_refusal(request):
            return gate
        label, row_id = row.label, row.id
        with transaction.atomic():
            row.delete()
            # Whatever signed in with it, or alongside it, ends; this session stays.
            end_other_sessions(request.user, keep_family=family_of(request))
        record_security_event(
            SecurityAction.PASSKEY_REMOVED,
            request=request,
            actor=request.user,
            target_type="passkey",
            target_id=row_id,
            metadata={"passkey_id": str(row_id)},
        )
        passkey_alert.notify(request.user, event=passkey_alert.REMOVED, label=label)
        # The passkey is gone by now: failing to read the rest must not report a failed removal.
        try:
            accepted = passkeys.accepted_credentials(request.user)
        except Exception:
            logger.exception("passkey removal: could not read the remaining credentials")
            accepted = None
        if accepted is None:
            return Response(status=status.HTTP_204_NO_CONTENT)
        response = Response({"accepted": accepted})
        response["Cache-Control"] = "no-store"
        return response


class PasskeyConfirmView(PasskeyView):
    """Re-enable a passkey that a password reset paused (MIP-3018). It takes the typed password:
    a token earned with another passkey is not enough here."""

    throttle_classes = with_defaults(PasskeyManageThrottle)

    def post(self, request, passkey_id):
        row = get_object_or_404(UserPasskey, pk=passkey_id, user=request.user)
        if not recent_auth.required_for(request.user):
            return _not_confirmable()
        if gate := recent_auth.refusal(request, by=recent_auth.BY_PASSWORD):
            return gate
        if not row.is_suspended:
            return Response(serialize(row))  # a repeated call: nothing to do, nothing to record
        # The audit row is written in the same transaction: no passkey comes back untraced.
        try:
            with transaction.atomic():
                changed = UserPasskey.objects.filter(
                    pk=row.pk, suspended_reason=passkeys.RESET_REVIEW
                ).update(suspended_at=None, suspended_reason="")
                if not changed:
                    return _not_confirmable()
                event = record_security_event(
                    SecurityAction.PASSKEY_RESUMED,
                    request=request,
                    actor=request.user,
                    target_type="passkey",
                    target_id=row.id,
                    metadata={"passkey_id": str(row.id)},
                )
                if event is None:
                    raise _AuditNotWritten
        except _AuditNotWritten:
            return unavailable()
        row.suspended_at, row.suspended_reason = None, ""
        return Response(serialize(row))


def _not_confirmable() -> Response:
    return refusal(
        "passkey_not_confirmable",
        "This passkey cannot be confirmed. Remove it and add it again.",
        409,
    )
