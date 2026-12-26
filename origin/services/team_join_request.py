"""Asking a team to be let in, and what became of it (MIP-3995).

The web app asks over the live connection: genos-sockets files the request to the owner and the
"request sent" notice. A person who is in no team yet has no live connection in the phone app, so
`ask_to_join` files the same two rows, in the same words (saving them tells the owner's open apps). A person
with a request that waits asks once: a second call finds the first request.

`my_requests` is what the person asked lately and has no place in yet: what still waits, and what
was declined. Their own requests only, and nothing of the team but its name.
"""

from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.views.utils.inbox_approval import JOIN_TEAM_REQUEST, REQUEST_PENDING

DECLINED = "rejected"
# A no from long ago is not news any more. A request that waits is told however old it is.
DECLINED_DAYS = 30
MAX_REQUESTS = 20


def _paragraph(*runs: dict) -> dict:
    return {
        "type": "paragraph",
        "props": {"textColor": "default", "textAlignment": "left", "backgroundColor": "default"},
        "content": list(runs),
        "children": [],
    }


def _text(text: str, **styles) -> dict:
    return {"text": text, "type": "text", "styles": styles}


def _request_body(team: TeamMaster, user: CustomUser) -> list[dict]:
    mention = {
        "type": "mention",
        "props": {
            "teamId": str(team.team_id),
            "userId": str(user.pk),
            "teamName": "N/A",
            "userName": user.username,
            "userEmail": "",
            "avatarImgPath": "",
            "tsLastSeen": "",
            "tsJoined": "",
            "customStatus": "",
        },
    }
    name = _text(team.team_name, bold=True, textColor="pink")
    return [
        _paragraph(mention, _text(" wants to join "), name, _text(" team.")),
        _paragraph(_text("Waiting for your approval...")),
        _paragraph(),
    ]


def _sent_body(team: TeamMaster) -> list[dict]:
    name = _text(team.team_name, bold=True, textColor="pink")
    return [
        _paragraph(_text("Has sent a request to join the team: "), name, _text(".")),
        _paragraph(),
    ]


def ask_to_join(team: TeamMaster, user: CustomUser) -> bool:
    """File the request with the team's owner. False when one waits already: nothing is written."""
    from origin.services.webpush_dispatch import schedule_push_for_inbox_item

    with transaction.atomic():
        # Two taps, or a retry after a slow answer, ask once.
        CustomUser.objects.select_for_update().get(pk=user.pk)
        waits = InboxItems.objects.filter(
            team=team,
            sender=user,
            receiver_id=team.owner_id,
            item_type=JOIN_TEAM_REQUEST,
            request_status=REQUEST_PENDING,
            is_deleted=False,
        )
        if waits.exists():
            return False
        item = InboxItems.objects.create(
            team=team,
            sender=user,
            receiver_id=team.owner_id,
            item_body=_request_body(team, user),
            item_type=JOIN_TEAM_REQUEST,
            item_optionals={"team_name": team.team_name},
            request_status=REQUEST_PENDING,
            is_read=False,
        )
        InboxItems.objects.create(
            team=team,
            sender=user,
            receiver=user,
            item_body=_sent_body(team),
            item_type=0,
            is_read=False,
        )
        schedule_push_for_inbox_item(item)
    return True


def my_requests(user: CustomUser) -> list[dict]:
    """The newest request of the person to each team they are not in, newest first."""
    rows = (
        InboxItems.objects.filter(
            sender=user,
            item_type=JOIN_TEAM_REQUEST,
            is_deleted=False,
            team__is_deleted=False,
        )
        .exclude(team__owner=user)
        .exclude(
            team__in=TeamMembers.objects.filter(attendee=user, is_deleted=False).values("team")
        )
        .order_by("-item_id")
        .values("team_id", "team__team_name", "request_status", "ts_created_at", "ts_updated_at")
    )
    oldest = timezone.now() - timedelta(days=DECLINED_DAYS)
    found: dict = {}
    for row in rows[: MAX_REQUESTS * 5]:
        found.setdefault(row["team_id"], row)
    return [
        {
            "teamId": str(row["team_id"]),
            "teamName": row["team__team_name"],
            "status": "waiting" if row["request_status"] == REQUEST_PENDING else "declined",
            "askedAt": row["ts_created_at"],
        }
        for row in found.values()
        if row["request_status"] == REQUEST_PENDING
        or (row["request_status"] == DECLINED and row["ts_updated_at"] >= oldest)
    ][:MAX_REQUESTS]
