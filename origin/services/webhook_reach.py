"""A webhook sends only what the person who made it may see, and only while they manage the team
(MIP-3805, decided by Ken on 2026-12-25).

Task and comment events: of the projects that person is a member of. Messages: of the group chats
they are in. It is asked at every event, so a project or chat they leave stops at once.

When they leave the team, or are no longer its owner or an editor, their webhooks are paused and
the team owner is mailed (`webhook_pause_alert`). `pause_if_not_managing` runs where that happens;
`running` asks again when an event is queued, for any way it could have been missed. A paused one
stays off: a manager who still needs it makes it again.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from django.db import transaction
from django.utils import timezone

from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.webhook_models import CHANNEL_SCOPED_EVENTS, WebhookEndpoint
from origin.services.member_roles import can_manage

logger = logging.getLogger(__name__)


def host_of(url: str) -> str:
    """What a webhook is named by: the path and query of its address often hold a secret."""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def allowed(endpoints: list, event: str, scope: dict | None) -> list:
    """Those of `endpoints` whose maker may see what the event is about."""
    makers = {str(e.created_by_id) for e in endpoints if e.created_by_id}
    if not makers:
        return []
    scope = scope or {}
    if event in CHANNEL_SCOPED_EVENTS:
        seen_by = _in_channel(scope.get("channel_id"), makers)
    else:
        from origin.views.utils.scope_guards import project_reader_ids  # noqa: PLC0415

        seen_by = project_reader_ids(scope.get("project_id"), makers)
    return [e for e in endpoints if str(e.created_by_id) in seen_by]


def _in_channel(channel_id, user_ids: set[str]) -> set[str]:
    from origin.models.chat.unified_models import Channel  # noqa: PLC0415
    from origin.services.channel_scope import chat_member_q  # noqa: PLC0415

    if channel_id is None:
        return set()
    return {
        user_id
        for user_id in user_ids
        if Channel.objects.filter(chat_member_q(user_id), id=channel_id).exists()
    }


def running(team_id, endpoints: list) -> list:
    """Those of the team's active `endpoints` whose maker still manages it. The others are paused."""
    makers = {str(e.created_by_id) for e in endpoints if e.created_by_id}
    managing = _managing(team_id, makers) if endpoints else set()
    stopped = [e for e in endpoints if str(e.created_by_id) not in managing]
    if stopped:
        _pause(team_id, stopped)
    return [e for e in endpoints if str(e.created_by_id) in managing]


def pause_if_not_managing(team_id, user_id) -> None:
    """`user_id` left the team, or got another role in it. Never raises: a webhook must not keep
    anybody on a team, and the next event asks again."""
    if not team_id or not user_id:
        return
    try:
        with transaction.atomic():  # a savepoint: the caller may be in a transaction
            theirs = WebhookEndpoint.objects.filter(
                team_id=team_id, created_by_id=user_id, is_active=True
            )
            running(team_id, list(theirs))
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("webhooks of a former manager not paused")


def _managing(team_id, user_ids: set[str]) -> set[str]:
    if not user_ids:
        return set()
    # Only accounts in use: one that was cut off or deleted may still have its row in the team.
    owner_id = (
        TeamMaster.objects.filter(team_id=team_id, owner__is_active=True, owner__is_deleted=False)
        .values_list("owner_id", flat=True)
        .first()
    )
    rows = TeamMembers.objects.filter(
        team_id=team_id,
        attendee_id__in=user_ids,
        is_deleted=False,
        attendee__is_active=True,
        attendee__is_deleted=False,
    ).values_list("attendee_id", "member_role")
    managing = {str(user_id) for user_id, role in rows if can_manage(role)}
    return managing | ({str(owner_id)} & user_ids)


def _pause(team_id, endpoints: list) -> None:
    from origin.services import webhook_pause_alert  # noqa: PLC0415 - it sends mail
    from origin.services.security_events import record_security_event  # noqa: PLC0415

    paused = [
        e
        for e in endpoints
        # Only the one that switches it off tells the owner: two events can come at once.
        if WebhookEndpoint.objects.filter(pk=e.pk, is_active=True).update(
            is_active=False, disabled_at=timezone.now()
        )
    ]
    for e in paused:
        e.is_active = False
        record_security_event(
            SecurityAction.WEBHOOK_PAUSED,
            team_id=team_id,
            target_type="webhook",
            target_id=e.pk,
            target_label=host_of(e.url),
            metadata={"reason": "maker_no_longer_manages"},
        )
    by_maker: dict = {}
    for e in paused:
        by_maker.setdefault(e.created_by_id, []).append(host_of(e.url))
    for maker_id, hosts in by_maker.items():
        webhook_pause_alert.notify_owner(team_id, maker_id=maker_id, hosts=hosts)
