"""The sign-in check for access and refresh tokens (MIP-3093).

simplejwt checks the signature, expiry, the account being active and the password hash. This adds
the account's token version: `CustomUser.token_version` is stamped on every token as `tv`
(`session_tokens.SessionRefreshToken`), and raising it ends the tokens already out.

One login family (`fam`) can be kept through a raise: the session that made the change. A token
with no `tv` was minted before the claim existed and counts as version 0.

Every view that reads a bearer token uses `SessionJWTAuthentication`; a test pins that.
"""

from __future__ import annotations

from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed

VERSION_CLAIM = "tv"
FAMILY_CLAIM = "fam"
# Only on the access tokens of an app session: which renewal made it (`services/app_sessions.py`).
APP_GENERATION_CLAIM = "app_gen"


def session_is_current(user, token) -> bool:
    """Whether `token` (a validated token or its payload) belongs to a session still open."""
    if token.get(VERSION_CLAIM, 0) == user.token_version:
        return True
    family = token.get(FAMILY_CLAIM)
    return bool(family) and family == user.token_version_kept_family


class SessionJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        # The user row is already loaded: this costs no query.
        if not session_is_current(user, validated_token):
            raise AuthenticationFailed("This session has ended.", code="session_ended")
        if APP_GENERATION_CLAIM in validated_token:
            from origin.services import app_sessions  # noqa: PLC0415 - it imports this module

            if app_sessions.was_signed_out(validated_token):
                raise AuthenticationFailed("This session has ended.", code="session_ended")
            app_sessions.note_delivered(validated_token, user)
        return user
