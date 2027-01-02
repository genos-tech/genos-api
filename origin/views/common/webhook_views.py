"""Managing webhook endpoints.

    GET    /api/v2/webhooks/          list this team's endpoints
    POST   /api/v2/webhooks/          create — the ONLY time the secret is shown
    DELETE /api/v2/webhooks/<id>/     delete

JWT only, and owner/editor only. A webhook is a standing instruction to
send this team's data to an address somebody chose, so creating one is
management, not membership — and a leaked API key must not be able to
add an exfiltration target.
"""

import uuid
from datetime import timedelta
from urllib.parse import urlsplit

from django.db import transaction
from rest_framework import status
from rest_framework.response import Response

from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.models.common.team_models import TeamMaster
from origin.models.common.webhook_models import (
    ALL_EVENTS,
    CHANNEL_SCOPED_EVENTS,
    SUBSCRIBABLE_CHANNEL_KINDS,
    WebhookEndpoint,
    generate_secret,
)
from origin.search_engine import quota
from origin.services import credential_alert, recent_auth
from origin.services.channel_scope import chat_member_q
from origin.services.member_roles import can_manage, resolve_team_role
from origin.services.security_events import record_security_event
from origin.services.session_auth import SessionJWTAuthentication
from origin.services.webhook_delivery import WebhookUrlError, validate_webhook_url
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.scope_guards import is_team_member, member_project_ids


def _host_label(url: str) -> str:
    """The host of a webhook URL, for the security log (MIP-1789). The path and
    query of these URLs often hold the secret that authorises the sender, and the
    log is kept for a year; the host says where the data was sent."""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def _limit_response(plan: str, used: int, limit: int) -> Response:
    """The plan's count of webhook endpoints is reached (MIP-1960): 429 like the other plan
    limits, NOT 403, which the page reads as "not a manager". The sentence is English; the page
    words it in the member's language from `code` and the two numbers."""
    if limit == 0:
        sentence = (
            f"Webhooks are not included in the {plan.capitalize()} plan. Upgrade the team's plan "
            "to add one."
        )
    else:
        sentence = (
            f"Your team's plan allows {limit} webhook endpoint{'s' if limit != 1 else ''}, and it "
            f"has {used}. Delete one, or upgrade the team's plan. Existing endpoints keep "
            "delivering."
        )
    return Response(
        {
            "error": sentence,
            "code": "plan_limit",
            "limit_reached": True,
            "used": used,
            "limit": limit,
            "category": "webhooks",
        },
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )


def _paused_by(team_id, endpoints: list) -> dict:
    """`{webhook id: "support" | "maker"}` for those the security log says were paused: by Genos
    support at a shell, or because their maker stopped managing the team (`webhook_reach`). One
    with no such row (switched off by hand) gets no reason rather than a wrong one."""
    off = [e for e in endpoints if not e.is_active and e.disabled_at]
    if not off:
        return {}
    rows = (
        SecurityEvent.objects.filter(
            team_id=team_id,
            action=SecurityAction.WEBHOOK_PAUSED,
            target_type="webhook",
            target_id__in=[str(e.id) for e in off],
            # Written right after `disabled_at`: this keeps the read off the team's older rows.
            ts_created_at__gte=min(e.disabled_at for e in off) - timedelta(minutes=5),
        )
        .order_by("event_id")
        .values_list("target_id", "source")
    )
    return {
        webhook_id: "support" if source == SecuritySource.OPERATOR else "maker"
        for webhook_id, source in rows
    }


def _serialize(e: WebhookEndpoint, paused_by: str | None = None) -> dict:
    return {
        "id": str(e.id),
        "url": e.url,
        "description": e.description,
        "events": e.events,
        "project_ids": e.project_ids,
        "channel_ids": e.channel_ids,
        "is_active": e.is_active,
        "consecutive_failures": e.consecutive_failures,
        "disabled_at": e.disabled_at,
        "paused_by": paused_by,
        "created_at": e.ts_created_at,
    }


def _validate_scope(team, user, events, request_data):
    """`(project_ids, channel_ids, None)` or `(None, None, Response)`.

    Two different rules, because the two axes mean different things:

    **Projects** are an optional narrowing. Empty is legitimate and means
    every project of the team that the person is a member of. A named one is
    such a project too: any other, of this team or another, is answered like
    an id that does not exist.

    **Channels are mandatory for chat events, and DMs are never allowed.**
    A chat payload carries what people wrote, and this endpoint is
    configured by one admin on behalf of everyone who talks there. So
    there is no "all channels" and no way to name a private one-to-one.
    The person who names a chat is a member of it, as for sharing one with
    a guest; any other chat is answered like an id that does not exist.
    Enforced here rather than trusted from the client because the UI is
    not the only caller.
    """
    from origin.models.chat.unified_models import Channel  # noqa: PLC0415
    from origin.models.project.prj_models import ProjectMaster  # noqa: PLC0415

    project_ids = request_data.get("project_ids") or []
    channel_ids = request_data.get("channel_ids") or []
    if not isinstance(project_ids, list) or not isinstance(channel_ids, list):
        return (
            None,
            None,
            Response(
                {"error": "project_ids and channel_ids must be lists."},
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    # Parse FIRST, then compare parsed-to-parsed. Comparing raw input
    # against ids read back from the database mixes types: a JSON client
    # sending `["12"]` — which is ordinary — had its own project reported
    # as unknown, because `"12" not in {12}`. And a value that is not a
    # scalar at all (`[{"id": 1}]`) raised `unhashable type` out of the
    # membership test — a 500 on request input.
    parsed_projects = []
    for raw in project_ids:
        try:
            parsed_projects.append(int(raw))
        except (TypeError, ValueError):
            return (
                None,
                None,
                Response(
                    {"error": "project_ids must be a list of project ids."},
                    status=status.HTTP_400_BAD_REQUEST,
                ),
            )

    if parsed_projects:
        valid = set(
            ProjectMaster.objects.filter(
                team=team, project_id__in=set(member_project_ids(user.pk)) & set(parsed_projects)
            ).values_list("project_id", flat=True)
        )
        missing = [p for p in parsed_projects if p not in valid]
        if missing:
            return (
                None,
                None,
                Response(
                    {"error": f"Unknown projects for this team: {missing}."},
                    status=status.HTTP_400_BAD_REQUEST,
                ),
            )

    wants_chat = any(e in CHANNEL_SCOPED_EVENTS for e in events)
    if wants_chat and not channel_ids:
        return (
            None,
            None,
            Response(
                {
                    "error": (
                        "Chat events require an explicit channel_ids list. "
                        "There is no subscribe-to-all-chat: the payload carries "
                        "message text, so every channel has to be named."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )
    if channel_ids and not wants_chat:
        return (
            None,
            None,
            Response(
                {"error": "channel_ids only applies to chat events."},
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    if channel_ids:
        rows = list(
            Channel.objects.filter(
                chat_member_q(user.pk), team=team, id__in=[str(c) for c in channel_ids]
            ).values_list("id", "kind")
        )
        found = {str(cid) for cid, _ in rows}
        missing = [c for c in channel_ids if str(c) not in found]
        if missing:
            # Same 404-flavoured vagueness as everywhere else: a channel
            # in another team is reported exactly like one that does not
            # exist, so this cannot enumerate channel ids.
            return (
                None,
                None,
                Response(
                    {"error": f"Unknown channels for this team: {missing}."},
                    status=status.HTTP_400_BAD_REQUEST,
                ),
            )
        forbidden = [str(cid) for cid, kind in rows if kind not in SUBSCRIBABLE_CHANNEL_KINDS]
        if forbidden:
            return (
                None,
                None,
                Response(
                    {
                        "error": (
                            f"Direct messages cannot be subscribed to: {forbidden}. "
                            "Only group, project and multi-DM channels are eligible."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                ),
            )

    return parsed_projects, [str(c) for c in channel_ids], None


def _require_manager(request, team_id):
    """`(team, None)` when allowed, `(None, Response)` otherwise.

    `team_id` is parsed first: it is a UUIDField, and an unparseable
    value raised `ValidationError` out of the ORM rather than answering
    "no such team". Same 404 as a team that does not exist — a malformed
    id names nothing.
    """
    try:
        team_id = str(uuid.UUID(str(team_id)))
    except (ValueError, AttributeError, TypeError):
        return None, Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
    team = TeamMaster.objects.filter(team_id=team_id, is_deleted=False).first()
    if team is None or not is_team_member(team_id, request.user.id):
        return None, Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
    if not can_manage(resolve_team_role(team, request.user.id)):
        return None, Response(
            {"error": "Only the team owner or an editor can manage webhooks."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return team, None


class WebhookListCreateView(AuthenticatedAPIView):
    authentication_classes = [SessionJWTAuthentication]

    def get(self, request):
        team_id = request.GET.get("team_id")
        if not team_id:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        team, err = _require_manager(request, team_id)
        if err:
            return err
        endpoints = list(WebhookEndpoint.objects.filter(team=team))
        paused_by = _paused_by(team.team_id, endpoints)
        return Response(
            {"webhooks": [_serialize(e, paused_by.get(str(e.id))) for e in endpoints]},
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        # A webhook keeps receiving the team's chat and task payloads after the owner's password
        # reset, so a stolen session must not be able to add one: ask for the password (MIP-2240).
        if refused := recent_auth.sensitive_refusal(request):
            return refused
        team_id = request.data.get("team_id")
        if not team_id:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        team, err = _require_manager(request, team_id)
        if err:
            return err

        try:
            url = validate_webhook_url(request.data.get("url"))
        except WebhookUrlError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        events = request.data.get("events") or []
        if not isinstance(events, list) or not events:
            return Response(
                {"error": f"events must be a non-empty list from {ALL_EVENTS}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        unknown = [e for e in events if e not in ALL_EVENTS]
        if unknown:
            return Response(
                {"error": f"Unknown events: {unknown}. Known events: {ALL_EVENTS}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project_ids, channel_ids, scope_err = _validate_scope(
            team, request.user, events, request.data
        )
        if scope_err:
            return scope_err

        raw_secret = generate_secret()
        # The plan's count per team (MIP-1960), by the team's tier (`quota.get_team_tier`). The
        # clicker's own tier does not count: an endpoint belongs to the team and outlives whoever
        # made it. Only a NEW endpoint is refused; the ones that exist (also after a downgrade) keep
        # delivering. Auto-disabled endpoints count: deleting one is how a slot is freed. The team
        # row is locked so two creates at once cannot both slip under the cap.
        with transaction.atomic():
            locked = TeamMaster.objects.select_for_update().get(pk=team.pk)
            tier = quota.get_team_tier(locked)
            cap = quota.get_webhooks_max(tier)
            used = WebhookEndpoint.objects.filter(team=locked).count()
            if cap is not None and used >= cap:
                return _limit_response(tier, used, cap)
            endpoint = WebhookEndpoint(
                team=team,
                url=url,
                description=(request.data.get("description") or "")[:200],
                events=events,
                project_ids=project_ids,
                channel_ids=channel_ids,
                created_by=request.user,
            )
            endpoint.set_secret(raw_secret)
            endpoint.save()
        record_security_event(
            SecurityAction.WEBHOOK_CREATED,
            request=request,
            team_id=team.team_id,
            target_type="webhook",
            target_id=endpoint.id,
            target_label=_host_label(url),
            metadata={
                "events": events,
                "project_ids": project_ids,
                "channel_ids": [str(c) for c in channel_ids],
            },
        )
        credential_alert.notify_created(
            request.user, kind=credential_alert.KIND_WEBHOOK, label=_host_label(url)
        )

        payload = _serialize(endpoint)
        # Shown once. The receiver needs it to verify signatures, and we
        # keep it encrypted rather than hashed precisely so we can sign
        # with it — but there is still no reason to hand it back twice.
        payload["secret"] = raw_secret
        return Response(payload, status=status.HTTP_201_CREATED)


class WebhookDetailView(AuthenticatedAPIView):
    authentication_classes = [SessionJWTAuthentication]

    def delete(self, request, webhook_id):
        endpoint = WebhookEndpoint.objects.filter(id=webhook_id).first()
        if endpoint is None:
            return Response({"error": "Webhook not found."}, status=status.HTTP_404_NOT_FOUND)
        _, err = _require_manager(request, endpoint.team_id)
        if err:
            # 404 rather than the manager 403 when the caller is not even
            # in the team — don't confirm the id names a real endpoint.
            return err
        team_id, url, events = endpoint.team_id, endpoint.url, endpoint.events
        endpoint.delete()
        record_security_event(
            SecurityAction.WEBHOOK_DELETED,
            request=request,
            team_id=team_id,
            target_type="webhook",
            target_id=webhook_id,
            target_label=_host_label(url),
            metadata={"events": events},
        )
        return Response({"id": str(webhook_id)}, status=status.HTTP_200_OK)
