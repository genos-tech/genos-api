"""Shared fixtures for the huddle tests (MIP-3530): a chat, its people, and a pretend LiveKit.

The bodies in `webhook()` have the shape a real livekit-server 1.14 sends (captured from one), and
`signed()` signs them the way it does.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from datetime import datetime, timezone
from unittest import mock

import jwt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient

from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.models.chat.unified_models import (
    Channel,
    ChannelDirectPair,
    ChannelKind,
    ChannelMember,
)
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.services import livekit
from origin.services.session_tokens import SessionRefreshToken

KEY = "test-livekit-key"
SECRET = "a-livekit-secret-for-tests-of-32-chars-or-more"

ON = {
    "HUDDLES_ENABLED": True,
    "HUDDLES_ONLY_TEAMS": None,
    "LIVEKIT_URL": "wss://livekit.example.test",
    "LIVEKIT_API_KEY": KEY,
    "LIVEKIT_API_SECRET": SECRET,
    "HUDDLES_TOTAL_MONTHLY_MINUTES": 1_000_000,
}
LIVE_URL = "/api/v3/huddles/live/"
WEBHOOK_URL = "/api/v3/huddles/webhook/"
# When people came in: a whole second. It is fixed when this module is imported, and a whole suite
# can reach a test much later, so a test that depends on how recent a time is takes its own.
NOW = int(time.time()) - 600


def plan_minutes(minutes=None, **by_plan) -> override_settings:
    """The minutes a month of the plans: `minutes` for all of them, or `free=10, core=20`."""
    table = {
        plan: {**row, "huddle_minutes_month": by_plan.get(plan, minutes)}
        for plan, row in settings.SEARCH_ENGINE["TIER_QUOTAS"].items()
    }
    return override_settings(SEARCH_ENGINE={**settings.SEARCH_ENGINE, "TIER_QUOTAS": table})


def join_url(channel_id) -> str:
    return f"/api/v3/channels/{channel_id}/huddle/join/"


def stay_url(huddle_id) -> str:
    return f"/api/v3/huddles/{huddle_id}/stay/"


def signed(body: bytes, *, key=KEY, secret=SECRET, drop=(), **claims) -> str:
    """The `Authorization` value LiveKit sends for `body`."""
    now = int(time.time())
    payload = {
        "iss": key,
        "nbf": now,
        "iat": now,
        "exp": now + 300,
        "sha256": base64.b64encode(hashlib.sha256(body).digest()).decode(),
        **claims,
    }
    for name in drop:
        payload.pop(name)
    return jwt.encode(payload, secret, algorithm="HS256")


def webhook(event, huddle, participant=None, *, sid="PA_1", joined=NOW, at=NOW, room_sid=None):
    """One webhook body. `joined` and `at` are seconds."""
    body = {
        "event": event,
        "room": {
            "sid": room_sid or huddle.room_sid,
            "name": huddle.room_name,
            "maxParticipants": 25,
            "creationTime": str(NOW),
            "turnPassword": "not-for-the-logs",
        },
        "id": f"EV_{uuid.uuid4().hex[:12]}",
        "createdAt": str(at),
    }
    if participant is not None:
        body["participant"] = {
            "sid": sid,
            "identity": str(participant.pk),
            "state": "ACTIVE",
            "joinedAt": str(joined),
            "joinedAtMs": str(joined * 1000),
        }
    return body


def moment(second) -> datetime:
    return datetime.fromtimestamp(second, tz=timezone.utc)


class FreshLiveKitMixin:
    """No memory of an earlier test's LiveKit that did not answer, and none left behind."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(livekit, "_quiet_until", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)


class HuddleMixin:
    """Mix in before a test case that makes `self.user`, `self.user2` and `self.team`."""

    def setUp(self):
        super().setUp()
        cache.clear()
        settings_on = override_settings(**ON)
        settings_on.enable()
        self.addCleanup(settings_on.disable)
        self.room_sid = "RM_first"
        patcher = mock.patch.object(
            livekit, "create_room", side_effect=lambda name: self.room_sid, autospec=True
        )
        self.create_room = patcher.start()
        self.addCleanup(patcher.stop)
        # What Genos asked LiveKit to do, in order, and what LiveKit says is running.
        self.asked = []
        self.rooms, self.inside = [], {}
        for name, answer in (
            ("remove_participant", lambda room, who: self.asked.append(("remove", room, who))),
            ("delete_room", lambda room: self.asked.append(("delete", room))),
            ("list_rooms", lambda: list(self.rooms)),
            ("list_participants", lambda room: list(self.inside.get(room, []))),
        ):
            patcher = mock.patch.object(livekit, name, side_effect=answer, autospec=True)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        patcher = mock.patch("origin.services.huddles.push_huddle")
        self.push = patcher.start()
        self.addCleanup(patcher.stop)
        self.chat = self.make_chat(self.user, self.user2)

    def make_user(self, name):
        return get_user_model().objects.create_user(
            username=name, email=f"{name}@example.com", password="pw-12345-x"
        )

    def make_team(self, owner, name="Other Team"):
        team = TeamMaster.objects.create(
            team_name=name, team_email=f"{uuid.uuid4().hex}@example.com", owner=owner
        )
        TeamMembers.objects.create(team=team, attendee=owner)
        return team

    def make_chat(self, *people, kind=ChannelKind.GM, team=None, **fields):
        chat = Channel.objects.create(
            team=team or self.team, kind=kind, title="secret plans", owner=people[0], **fields
        )
        for person in people:
            ChannelMember.objects.create(channel=chat, user=person, role="member")
        return chat

    def make_self_chat(self, person):
        chat = self.make_chat(person, kind=ChannelKind.DM)
        ChannelDirectPair.objects.create(channel=chat, user_lo=person.id, user_hi=person.id)
        return chat

    def as_user(self, person) -> APIClient:
        client = APIClient()
        person.refresh_from_db(fields=["token_version"])
        token = SessionRefreshToken.for_user(person).access_token
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    def join(self, person, chat=None):
        return self.as_user(person).post(join_url((chat or self.chat).id), {}, format="json")

    def post_hook(self, body, **signature):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return APIClient().post(
            WEBHOOK_URL,
            data=raw,
            content_type="application/webhook+json",
            HTTP_AUTHORIZATION=signed(raw, **signature),
        )

    def enter(self, person, chat=None, *, sid=None, at=NOW):
        """The person joins and LiveKit reports that they are in. Returns their row."""
        answer = self.join(person, chat)
        assert answer.status_code == 200, answer.content
        row = HuddleParticipant.objects.get(pk=answer.json()["participantId"])
        self.post_hook(
            webhook(
                "participant_joined",
                row.huddle,
                row,
                sid=sid or f"PA_{row.pk}",
                joined=at,
                at=at,
            )
        )
        row.refresh_from_db()
        return row

    def leave(self, row, *, sid=None, joined=NOW, at=NOW + 60):
        return self.post_hook(
            webhook(
                "participant_left",
                row.huddle,
                row,
                sid=sid or f"PA_{row.pk}",
                joined=joined,
                at=at,
            )
        )

    def finish(self, huddle, *, at=NOW + 120, room_sid=None):
        return self.post_hook(webhook("room_finished", huddle, at=at, room_sid=room_sid))

    def runs(self, huddle, *people):
        """LiveKit has the huddle's room open, with `(row, connection sid, since)` in it."""
        self.rooms.append({"name": huddle.room_name, "sid": huddle.room_sid})
        self.inside[huddle.room_name] = [
            {
                "identity": str(getattr(row, "pk", row)),
                "sid": sid,
                "state": "ACTIVE",
                "joined_at": str(since),
                "joined_at_ms": str(since * 1000),
            }
            for row, sid, since in people
        ]

    @staticmethod
    def open_huddles(chat):
        return Huddle.objects.filter(channel=chat, ended_at__isnull=True)
