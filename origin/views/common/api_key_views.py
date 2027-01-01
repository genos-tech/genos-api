"""Managing API keys — your own, and your team's.

    GET    /api/v2/api-keys/                         list (never the key itself)
    POST   /api/v2/api-keys/                         create — the ONLY time the key is shown
    PATCH  /api/v2/api-keys/<id>/                    rename (the name only)
    DELETE /api/v2/api-keys/<id>/                    revoke
    GET    /api/v2/team/api-keys/?team_id=<uuid>     every live team key (owner or editor)
    DELETE /api/v2/team/api-keys/<id>/?team_id=<uuid>  revoke a member's team key (owner; an
                                                     editor only a viewer's)

Authenticated with a JWT, deliberately not with an API key: a leaked key
must not be able to mint further keys or revoke the ones that would let
you notice. Key management is a session-only surface. (Since MIP-718 a
key authenticates nowhere outside `/api/public/v1/` anyway; the explicit
`authentication_classes` here stay so that remains true if the default
ever widens again.)
"""

import uuid

from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from origin.models.common.api_key_models import (
    DISPLAY_PREFIX_LEN,
    SCOPE_CHOICES,
    SCOPE_READ,
    SCOPE_WRITE,
    ApiKey,
    generate_key,
    hash_key,
)
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import TeamMaster
from origin.services import (
    credential_alert,
    credential_guard,
    mcp_notice,
    mcp_tier_limits,
    recent_auth,
)
from origin.services.api_keys import key_label, revoke_api_key
from origin.services.member_roles import OWNER, can_manage, can_remove_member, resolve_team_role
from origin.services.security_events import record_security_event
from origin.services.session_auth import SessionJWTAuthentication
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import is_team_member

# Every key expires (MIP-718). A key used to default to never expiring,
# with an optional cap of ten years, so the keys that leak — the ones
# pasted into a CI config and forgotten — were the ones that never
# stopped working. An integrator who still needs one after a year mints
# a replacement, which is also the moment they find out who holds it.
_DEFAULT_EXPIRY_DAYS = 90
_MAX_EXPIRY_DAYS = 365


def _serialize(key: ApiKey) -> dict:
    return {
        "id": str(key.id),
        "name": key.name,
        "prefix": key.prefix,
        "scope": key.scope,
        "allowDestructive": key.allow_destructive,
        "teamId": str(key.team_id) if key.team_id else None,
        "lastUsedAt": key.last_used_at,
        "expiresAt": key.expires_at,
        "revokedAt": key.revoked_at,
        # Paused by the detector (MIP-2259); the owner re-enables it with POST .../resume/.
        "suspendedAt": key.suspended_at,
        "suspendedReason": key.suspended_reason,
        "createdAt": key.ts_created_at,
    }


def _active_key_count(user) -> int:
    """The person's keys that still work: not revoked, not expired."""
    return (
        ApiKey.objects.filter(user=user, revoked_at__isnull=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .count()
    )


def _clean_name(raw) -> tuple[str, Response | None]:
    """(the name to store, or the 400 that says why not). The body is JSON, so the type is the
    caller's to choose: `{"name": 123}` must be a refusal, not a 500."""
    if raw is not None and not isinstance(raw, str):
        error = "name must be a string."
    elif name := (raw or "").strip():
        return name[:100], None
    else:
        error = "name is required."
    return "", Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)


class ApiKeyListCreateView(AuthenticatedAPIView):
    # JWT only — see the module docstring.
    authentication_classes = [SessionJWTAuthentication]

    def get(self, request):
        keys = ApiKey.objects.filter(user=request.user, revoked_at__isnull=True)
        return Response({"api_keys": [_serialize(k) for k in keys]}, status=status.HTTP_200_OK)

    def post(self, request):
        # A stolen session must not be enough to mint a key that outlives the owner's password
        # reset: the password is asked for again first (MIP-2240).
        if refused := recent_auth.sensitive_refusal(request):
            return refused
        name, refused = _clean_name(request.data.get("name"))
        if refused:
            return refused

        scope = request.data.get("scope") or SCOPE_READ
        if scope not in dict(SCOPE_CHOICES):
            return Response(
                {"error": f"scope must be one of {sorted(dict(SCOPE_CHOICES))}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Strictly a JSON boolean: `"false"` is truthy, and a string that
        # reads as no while granting deletes is the one mistake this flag
        # can't afford. Meaningless without write scope, so refused there
        # rather than stored as a grant that would wake up on its own if
        # scope ever became editable. Omitted or `null` is the default, off,
        # as with `expires_in_days` below.
        allow_destructive = request.data.get("allow_destructive")
        if allow_destructive is None:
            allow_destructive = False
        if not isinstance(allow_destructive, bool):
            return Response(
                {"error": "allow_destructive must be true or false."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if allow_destructive and scope != SCOPE_WRITE:
            return Response(
                {"error": "allow_destructive needs a write-scoped key."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        team = None
        team_id = request.data.get("team_id")
        if team_id:
            # Parsed before the query: `team_id` is a UUIDField, so a
            # malformed value raised out of the ORM instead of answering
            # "no such team". Same 404 either way.
            try:
                team_id = str(uuid.UUID(str(team_id)))
            except (ValueError, AttributeError, TypeError):
                return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
            team = TeamMaster.objects.filter(team_id=team_id, is_deleted=False).first()
            if team is None or not is_team_member(team_id, request.user.id):
                return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
            # A team-scoped key acts on the team's behalf and outlives
            # the creator's involvement, so minting one is management —
            # the same gate as inviting a member.
            if not can_manage(resolve_team_role(team, request.user.id)):
                return Response(
                    {"error": "Only the team owner or an editor can create a team API key."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        # Omitted (or `null`) means the default, never "no expiry" — that
        # option is gone. `bool` is refused before `int()`, which would
        # otherwise read `true` as a one-day key.
        raw_days = request.data.get("expires_in_days")
        days = _DEFAULT_EXPIRY_DAYS
        if raw_days is not None:
            try:
                if isinstance(raw_days, bool):
                    raise TypeError
                days = int(raw_days)
            except (TypeError, ValueError):
                return Response(
                    {"error": "expires_in_days must be an integer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if days < 1 or days > _MAX_EXPIRY_DAYS:
                return Response(
                    {"error": f"expires_in_days must be between 1 and {_MAX_EXPIRY_DAYS}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        expires_at = timezone.now() + timezone.timedelta(days=days)

        # The plan's limit on how many keys a person has (MIP-1367 phase 3): dark, so `off` and a
        # plan with no limit make no query. Only a NEW key is refused; the ones that exist keep
        # working. Team keys count too: they are the creator's to revoke.
        if hit := mcp_tier_limits.check_new_credential(
            request.user.id, mcp_tier_limits.MAX_API_KEYS, lambda: _active_key_count(request.user)
        ):
            return Response(
                {
                    "error": (
                        f"Your plan allows {hit.limit} active API keys, and you have {hit.used}. "
                        "Revoke a key you no longer use in Settings → Developer, or upgrade "
                        "your plan. Your existing keys keep working."
                    ),
                    "limit_reached": True,
                    "used": hit.used,
                    "limit": hit.limit,
                    "category": hit.category,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        raw = generate_key()
        key = ApiKey.objects.create(
            user=request.user,
            team=team,
            name=name,
            key_hash=hash_key(raw),
            prefix=raw[:DISPLAY_PREFIX_LEN],
            scope=scope,
            allow_destructive=allow_destructive,
            expires_at=expires_at,
            created_by=request.user,
        )
        record_security_event(
            SecurityAction.API_KEY_CREATED,
            request=request,
            team_id=key.team_id,
            target_type="api_key",
            target_id=key.id,
            target_label=key_label(key),
            metadata={
                "scope": key.scope,
                "allow_destructive": key.allow_destructive,
                "expires_at": key.expires_at.isoformat() if key.expires_at else None,
            },
        )
        # A new key on the account is a risky kind (MIP-2063): tell its owner (the account's own
        # settings page made it; the notice is for the day it was not them).
        mcp_notice.notify_credential_event(
            credential=key,
            notice=mcp_notice.connected_notice(key, action="api_key"),
            tool_name="api_key_created",
        )
        # And an email to the owner, where a stolen session cannot dismiss it (MIP-2240).
        credential_alert.notify_created(
            request.user, kind=credential_alert.KIND_API_KEY, label=key.name
        )
        payload = _serialize(key)
        # The one and only time the plaintext exists in a response. The
        # client must tell the user so before they close the dialog —
        # there is no recovery path, by design.
        payload["key"] = raw
        return Response(payload, status=status.HTTP_201_CREATED)


def _revoke(request, key: ApiKey, *, by: str) -> None:
    revoke_api_key(key, by=by, request=request)


class ApiKeyResumeView(AuthenticatedAPIView):
    """POST /api/v2/api-keys/<id>/resume/ (MIP-2259): the owner re-enables a key the detector paused.
    Only the key's own owner, JWT only (a key must not be able to re-enable itself); an unknown,
    someone else's or revoked key is the same 404. Asks for the password again, as making a key
    does (MIP-2697): a stolen session must not be able to undo the pause."""

    authentication_classes = [SessionJWTAuthentication]

    def post(self, request, key_id):
        key = ApiKey.objects.filter(id=key_id, user=request.user, revoked_at__isnull=True).first()
        if key is None:
            return Response({"error": "API key not found."}, status=status.HTTP_404_NOT_FOUND)
        if refused := recent_auth.sensitive_refusal(request):
            return refused
        credential_guard.resume(key, request=request, actor=request.user)
        return Response(_serialize(key), status=status.HTTP_200_OK)


class ApiKeyDetailView(AuthenticatedAPIView):
    authentication_classes = [SessionJWTAuthentication]

    def patch(self, request, key_id):
        """Rename (MIP-4243). The name only: the key, its scope and its expiry are what its owner
        saw when they made it, so any other field in the body is ignored. No password asked: a name
        grants nothing. Rows an AI app already wrote keep the name they were written under."""
        key = ApiKey.objects.filter(id=key_id, user=request.user, revoked_at__isnull=True).first()
        if key is None:
            return Response({"error": "API key not found."}, status=status.HTTP_404_NOT_FOUND)
        name, refused = _clean_name(request.data.get("name"))
        if refused:
            return refused
        if name != key.name:
            key.name = name
            key.save(update_fields=["name", "ts_updated_at"])
        return Response(_serialize(key), status=status.HTTP_200_OK)

    def delete(self, request, key_id):
        # Scoped to the caller's own keys: 404 rather than 403 so the id
        # space isn't a probe for which keys exist.
        key = ApiKey.objects.filter(id=key_id, user=request.user).first()
        if key is None:
            return Response({"error": "API key not found."}, status=status.HTTP_404_NOT_FOUND)
        _revoke(request, key, by="self")
        return Response({"id": str(key.id), "revokedAt": key.revoked_at}, status=status.HTTP_200_OK)


def _managed_team(request):
    """(team, the caller's role) for the team named by `?team_id=`, iff the caller is its
    owner or an editor; else `(None, None)`.

    MIP-1371 widened this from owner-only. It was owner-only because an editor revoking
    another editor's integration is a dispute between peers with nobody above them to
    appeal to; that is kept by `can_remove_member` in the revoke, not by hiding the list:
    owner and editors see every team key, the owner revokes any of them, an editor only a
    viewer's or guest's (and any member their own, from their own list). One `None` for "no
    such team", "not a member" and "not a manager" — a member asking about a team's keys
    learns nothing either way.
    """
    raw = request.query_params.get("team_id")
    try:
        team_id = str(uuid.UUID(str(raw)))
    except (ValueError, AttributeError, TypeError):
        return None, None
    team = TeamMaster.objects.filter(team_id=team_id, is_deleted=False).first()
    if team is None:
        return None, None
    role = resolve_team_role(team, request.user.id)
    if not can_manage(role):
        return None, None
    return team, role


def _owned_team(request):
    """The team named by `?team_id=`, iff the caller OWNS it; else `None`.

    Still owner-only for the security log (`security_event_views`), which MIP-1371 left as
    it was; the team's keys and connected apps use `_managed_team`."""
    team, role = _managed_team(request)
    return team if role == "owner" else None


def _team_not_found():
    return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)


class TeamApiKeyListView(AuthenticatedAPIView):
    """Every live key bound to the team, whoever minted it.

    The owner otherwise had no way to see them: `ApiKeyListCreateView`
    lists the caller's own keys only, so a team key an editor minted —
    which acts on the team for up to a year — was invisible to the person
    answerable for it. Expired keys are left out alongside revoked ones:
    they authenticate nothing, and listing them would bury the ones that
    do. Each row says whether THIS caller may revoke it (`revocable`). `userEmail` is in a row
    only for the team's owner.
    """

    authentication_classes = [SessionJWTAuthentication]

    def get(self, request):
        team, role = _managed_team(request)
        if team is None:
            return _team_not_found()
        keys = (
            ApiKey.objects.filter(team=team, revoked_at__isnull=True)
            .exclude(expires_at__lte=timezone.now())
            .select_related("user")
        )
        return Response(
            {"api_keys": [_team_key_row(request, team, role, k) for k in keys]},
            status=status.HTTP_200_OK,
        )


def _team_key_row(request, team, role, key: ApiKey) -> dict:
    row = {
        **_serialize(key),
        "userId": str(key.user_id),
        "userName": key.user.username,
        "revocable": _may_revoke(request, team, role, key),
    }
    # The holder's address is the owner's to see, not an editor's (same rule as the connected
    # AI apps list): an editor needs the key's name, prefix and the holder's name to judge and
    # revoke it, not a way to contact the person. The key is ABSENT (not null, not "") for an
    # editor, their own rows included, so there is nothing to render by accident.
    if role == OWNER:
        row["userEmail"] = key.user.email
    return row


def _may_revoke(request, team, role, key: ApiKey) -> bool:
    """Is `key`, bound to `team`, one this manager may revoke? Their own always; someone
    else's by `can_remove_member` against the key holder's role in the team."""
    if str(key.user_id) == str(request.user.id):
        return True
    return can_remove_member(role, resolve_team_role(team, key.user_id))


class TeamApiKeyDetailView(AuthenticatedAPIView):
    authentication_classes = [SessionJWTAuthentication]

    def delete(self, request, key_id):
        team, role = _managed_team(request)
        if team is None:
            return _team_not_found()
        # Bound to THIS team. A personal token, or another team's key, is
        # not the manager's to revoke — same 404 as a key that doesn't exist.
        key = ApiKey.objects.filter(id=key_id, team=team).first()
        if key is None:
            return Response({"error": "API key not found."}, status=status.HTTP_404_NOT_FOUND)
        if not _may_revoke(request, team, role, key):
            return Response(
                {"error": "Only the team owner can revoke an editor's key."},
                status=status.HTTP_403_FORBIDDEN,
            )
        _revoke(request, key, by="team_owner" if role == "owner" else "team_editor")
        return Response({"id": str(key.id), "revokedAt": key.revoked_at}, status=status.HTTP_200_OK)
