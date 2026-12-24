"""What the tests of a block's effects share (MIP-3628): a team with somebody who blocks, somebody
who is blocked and a third person, and a comparison of everything the blocked person is answered."""

import re
import time
import uuid

from django.conf import settings
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.content_report_models import UserBlock
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.services import realtime_push

SECRET = "test-sockets-secret"
_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_WHEN = re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:\d\d)")


# Numbers that go up with every row.
_COUNTERS = {"seq", "itemId", "comment_id"}


def said(text: str) -> list:
    return [{"type": "paragraph", "content": [{"type": "text", "text": text, "styles": {}}]}]


def shape(value):
    """An answer with what differs from one call to the next (ids, times, counters) taken out."""
    if isinstance(value, dict):
        return {k: "<n>" if k in _COUNTERS else shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(v) for v in value]
    if isinstance(value, str):
        return _WHEN.sub("<when>", _UUID.sub("<id>", value))
    return value


@override_settings(
    REPORT_AND_BLOCK_ENABLED=True,
    SOCKETS_INTERNAL_URL="http://sockets.test",
    SOCKETS_INTERNAL_SECRET=SECRET,
)
class BlockTestCase(TestCase):
    """`self.anna` blocks `self.bob` in some tests; `self.cleo` blocks nobody. `self.owner` owns
    the team."""

    def setUp(self):
        self.owner = self.person("owner")
        self.anna = self.person("anna")
        self.bob = self.person("bob")
        self.cleo = self.person("cleo")
        self.team = TeamMaster.objects.create(
            team_id=str(uuid.uuid4()), team_name="Team", owner=self.owner
        )
        for user in (self.owner, self.anna, self.bob, self.cleo):
            TeamMembers.objects.create(team=self.team, attendee=user)

    def person(self, name):
        return CustomUser.objects.create_user(
            username=name, email=f"{name}-{uuid.uuid4().hex[:6]}@example.com", password="pw"
        )

    def chat(self, kind, *people, title="Chat", **fields):
        channel = Channel.objects.create(team=self.team, kind=kind, title=title, **fields)
        for user in people:
            ChannelMember.objects.create(channel=channel, user=user, role="member")
        return channel

    def group(self, *people):
        return self.chat(ChannelKind.GM, *(people or (self.anna, self.bob, self.cleo)))

    def client_of(self, user, *, sockets=False):
        """A signed-in client; with `sockets`, one whose calls genos-sockets made."""
        client = APIClient()
        token = f"token-{user.username}"
        client.force_authenticate(user=user, token=token)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        if sockets:
            now = str(int(time.time()))
            client.credentials(
                HTTP_AUTHORIZATION=f"Bearer {token}",
                HTTP_X_GENOS_TIMESTAMP=now,
                HTTP_X_GENOS_SIGNATURE=realtime_push._sign(
                    settings.SOCKETS_INTERNAL_SECRET, now, realtime_push.relay_body(token)
                ),
            )
        return client

    def block(self, blocker=None, blocked=None):
        return UserBlock.objects.create(blocker=blocker or self.anna, blocked=blocked or self.bob)

    def unblock(self, blocker=None, blocked=None):
        UserBlock.objects.filter(blocker=blocker or self.anna, blocked=blocked or self.bob).delete()

    def assert_same_answer(self, call):
        """`call()` as the blocked person, before the block and during it: the same status and the
        same answer."""
        before = call()
        self.block()
        during = call()
        self.assertEqual(before.status_code, during.status_code)
        self.assertEqual(
            shape(before.json() if before.content else None),
            shape(during.json() if during.content else None),
        )
        return before, during
