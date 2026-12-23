"""Team pairs are ordered as UUIDs, and a chat deleted for good ends its pending shares (MIP-3472)."""

import uuid

from django.db import transaction

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import ExternalGrant, ShareStatus, TeamConnection
from origin.services import external_grants
from origin.services.channel_delete import HARD, SOFT, delete_group_chat
from origin.services.cross_team_notices import ITEM_TYPE_EXTERNAL_SHARE
from origin.services.team_connection import (
    TeamConnectionError,
    are_connected,
    normalize_team_pair,
    request_connection,
)
from origin.tests.test_team_connection import CrossTeamTestCase

# As raw text "B0..." sorts before "a0..."; as UUIDs it sorts after.
LOW = uuid.UUID("a0000000-0000-4000-8000-000000000000")
HIGH = uuid.UUID("b0000000-0000-4000-8000-000000000000")


class TeamPairTests(CrossTeamTestCase):
    def test_the_spelling_of_an_id_does_not_change_the_order(self):
        self.assertEqual(normalize_team_pair(str(HIGH).upper(), LOW), (str(LOW), str(HIGH)))
        self.assertEqual(normalize_team_pair(HIGH.hex, str(LOW)), (str(LOW), str(HIGH)))

    def test_a_malformed_id_is_ordered_as_the_text_it_is(self):
        self.assertEqual(normalize_team_pair("zz", "AA"), ("AA", "zz"))
        self.assertEqual(normalize_team_pair("zz", HIGH), (str(HIGH), "zz"))

    def test_another_spelling_finds_the_one_connection(self):
        self.connect_a_and_b()
        a, b = self.team_a.team_id, self.team_b.team_id
        for first, second in ((str(a).upper(), b), (b, str(a).upper()), (str(b).upper(), a)):
            with self.subTest(first=first):
                self.assertTrue(are_connected(first, second))
                with self.assertRaisesMessage(TeamConnectionError, "already_connected"):
                    request_connection(a, str(b).upper(), self.a_owner)
        self.assertEqual(TeamConnection.objects.count(), 1)

    def test_a_team_is_itself_in_any_spelling(self):
        with self.assertRaisesMessage(TeamConnectionError, "same_team"):
            request_connection(self.team_a.team_id, str(self.team_a.team_id).upper(), self.a_owner)


class PendingShareOfADeletedChatTests(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        self.connect_a_and_b()
        self.chat = Channel.objects.create(
            team=self.team_a,
            kind=ChannelKind.GM,
            title="Joint",
            is_private=True,
            is_external=True,
            owner=self.a_owner,
        )
        ChannelMember.objects.create(channel=self.chat, user=self.a_owner, role="owner")
        self.grant = external_grants.offer_grant(
            owner_team_id=self.team_a.team_id,
            guest_team_id=self.team_b.team_id,
            object_type=ExternalGrant.ObjectType.CHANNEL,
            object_id=self.chat.id,
            role_ceiling="editor",
            actor=self.a_owner,
        )

    def _notice(self):
        return InboxItems.objects.get(
            item_type=ITEM_TYPE_EXTERNAL_SHARE, item_optionals__grant_id=str(self.grant.id)
        )

    def _assert_ended(self):
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.status, ShareStatus.REVOKED)
        self.assertEqual(self._notice().request_status, "rejected")

    def test_deleting_for_good_ends_the_offer(self):
        delete_group_chat(self.chat, mode=HARD)

        self._assert_ended()

    def test_an_offer_filed_under_another_spelling_ends_too(self):
        for spelled in (str(self.chat.id).upper(), self.chat.id.hex, f"{{{self.chat.id}}}"):
            with self.subTest(spelled=spelled):
                self.assertNotEqual(spelled, str(self.chat.id))
                ExternalGrant.objects.filter(pk=self.grant.pk).update(object_id=spelled)
                chat = Channel.objects.get(pk=self.chat.pk)
                with transaction.atomic():
                    delete_group_chat(chat, mode=HARD)
                    self._assert_ended()
                    transaction.set_rollback(True)

    def test_a_chat_that_can_be_restored_keeps_its_offer(self):
        delete_group_chat(self.chat, mode=SOFT)

        self.grant.refresh_from_db()
        self.assertEqual(self.grant.status, ShareStatus.PENDING)
        self.assertEqual(self._notice().request_status, "pending")
