"""`GET /api/v3/channels/ids/` (MIP-2884): the chats the realtime service joins at connect.

It must name exactly the chats `GET /api/v3/channels/` lists: a chat it leaves out is a chat whose
live messages never arrive, and one it adds would be a room the caller has no right to.
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v3/channels/ids/"
FULL = "/api/v3/channels/"


class ChannelIdsTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        self.group = self._chat(ChannelKind.GM)
        self.direct = self._chat(ChannelKind.DM)
        self.theirs = self._chat(ChannelKind.GM, members=[self.user2])
        self.deleted = self._chat(ChannelKind.GM, is_deleted=True)
        self.archived = self._chat(ChannelKind.GM, archived_at=timezone.now())
        self.hidden = self._chat(ChannelKind.DM)
        ChannelMember.objects.filter(channel=self.hidden, user=self.user).update(
            hidden_at=timezone.now()
        )
        self.left = self._chat(ChannelKind.GM)
        ChannelMember.objects.filter(channel=self.left, user=self.user).update(is_deleted=True)

    def _chat(self, kind, members=None, **fields):
        channel = Channel.objects.create(
            team=self.team, kind=kind, title="c", owner=self.user2, **fields
        )
        for user in members or [self.user, self.user2]:
            ChannelMember.objects.create(channel=channel, user=user)
        return channel

    def _rows(self, url, **params):
        res = self.client.get(url, params)
        self.assertEqual(res.status_code, 200, res.content[:300])
        return {(row["kind"], row["id"]) for row in res.json()["channels"]}

    def test_lists_the_callers_live_chats_with_their_kind(self):
        self.assertEqual(
            self._rows(URL),
            {(ChannelKind.GM, str(self.group.id)), (ChannelKind.DM, str(self.direct.id))},
        )

    def test_agrees_with_the_full_list_for_every_parameter(self):
        for params in (
            {},
            {"team_id": str(self.team.team_id)},
            {"team_id": "00000000-0000-0000-0000-000000000000"},
            {"team_id": "not-an-id"},
            {"include_archived": "1"},
            {"include_hidden": "1"},
        ):
            with self.subTest(params=params):
                self.assertEqual(self._rows(URL, **params), self._rows(FULL, **params))

    def test_a_row_carries_only_id_and_kind(self):
        rows = self.client.get(URL).json()["channels"]
        self.assertEqual({frozenset(row) for row in rows}, {frozenset({"id", "kind"})})

    def test_requires_authentication(self):
        self.client.credentials()
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(URL).status_code, 401)

    def test_query_count_does_not_grow_with_the_number_of_chats(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(URL)
            return len(ctx)

        before = count()
        for _ in range(5):
            self._chat(ChannelKind.GM)
        self.assertEqual(count(), before)
        self.assertLessEqual(before, 3)
