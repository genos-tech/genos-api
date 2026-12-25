"""Mint refresh tokens, and end a person's other sessions (MIP-3093)."""

from __future__ import annotations

import uuid

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.common.user_models import CustomUser
from origin.services import huddles, push_registrations
from origin.services.realtime_push import push_user_disconnect
from origin.services.session_auth import FAMILY_CLAIM, VERSION_CLAIM


class SessionRefreshToken(RefreshToken):
    """`RefreshToken.for_user` plus the login family and the account's token version.

    Use this, not `RefreshToken`, wherever a person is signed in.
    """

    @classmethod
    def for_user(cls, user):
        token = super().for_user(user)
        # Family id of this login session (MIP-1907): copied by every rotation, so signout can
        # revoke the siblings a grace-window replay minted.
        token[FAMILY_CLAIM] = uuid.uuid4().hex
        token[VERSION_CLAIM] = user.token_version
        # simplejwt stored the token before these claims: keep the row the same as the cookie,
        # so a session can be found by its family.
        OutstandingToken.objects.filter(jti=token[api_settings.JTI_CLAIM]).update(token=str(token))
        return token


def _blacklist_refresh_rows(user_id, *, keep_family: str) -> None:
    rows = OutstandingToken.objects.filter(
        user_id=user_id, expires_at__gt=timezone.now(), blacklistedtoken__isnull=True
    )
    ended = []
    for row in rows.iterator():
        if keep_family:
            try:
                payload = RefreshToken(row.token, verify=False).payload
            except Exception:  # noqa: BLE001 - unreadable: end it
                payload = {}
            if (payload.get(FAMILY_CLAIM) or payload.get(api_settings.JTI_CLAIM)) == keep_family:
                continue
        ended.append(BlacklistedToken(token=row))
    BlacklistedToken.objects.bulk_create(ended, ignore_conflicts=True)


def end_other_sessions(user, *, keep_family: str = "") -> None:
    """End every session of `user`, except the one whose login family is `keep_family`.

    Access tokens stop at their next request, refresh tokens cannot renew, and open sockets are
    closed after the commit. Their browsers get no more pushes. API keys and connected AI apps are
    not sessions and are left alone.
    """
    keep_family = keep_family or ""
    with transaction.atomic():
        CustomUser.objects.filter(pk=user.pk).update(
            token_version=F("token_version") + 1, token_version_kept_family=keep_family
        )
        # A later `save()` of this instance must not put the old version back.
        user.refresh_from_db(fields=["token_version", "token_version_kept_family"])
        _blacklist_refresh_rows(user.pk, keep_family=keep_family)
        push_registrations.end_all(user.pk, keep_family=keep_family)
        push_user_disconnect(user.pk)
        huddles.after_sessions_ended(user.pk)


def family_of(request) -> str:
    """The login family of the session making `request`, or "" when it has none."""
    token = getattr(request, "auth", None)
    try:
        return (token.get(FAMILY_CLAIM) if token is not None else "") or ""
    except AttributeError:
        return ""
