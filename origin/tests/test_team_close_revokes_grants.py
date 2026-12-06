"""A team that closes with its last member ends the shares it gave to other teams (MIP-2713).

Team A shares a chat with team B and B's person is admitted. When A's last member goes, A closes;
the guest must lose the participation row, get the `membership.removed` push and be refused over
REST, not wait for the daily purge. One test per way a team can close.
"""

from unittest import mock

from origin.models.chat.unified_models import ChannelMember
from origin.models.common.team_models import ShareStatus, TeamMaster, TeamMembers
from origin.services.account_deletion import delete_account
from origin.services.external_grants import add_external_participants
from origin.services.team_membership import remove_team_member
from origin.tests.cross_team_fixtures import CrossTeamTestCase

PUSH = "origin.services.external_grants.push_memberships_removed"


class ClosingTeamRevokesItsGrantsTests(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        self.guest = self.b_editor
        self.channel, self.grant = self.shared_chat()
        add_external_participants(self.grant, [self.guest.id], self.b_owner)

    def _guest_row(self):
        return ChannelMember.objects.filter(channel=self.channel, user=self.guest, is_deleted=False)

    def _guest_reads(self):
        self.authenticate(self.guest)
        return self.client.get(f"/api/v3/channels/{self.channel.id}/messages/")

    def _assert_cut_off(self, push):
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.status, ShareStatus.REVOKED)
        self.assertFalse(self._guest_row().exists())
        self.assertIn(
            str(self.guest.id),
            [str(item["user_id"]) for call in push.call_args_list for item in call.args[0]],
        )
        self.assertIn(self._guest_reads().status_code, (403, 404))

    def test_the_setup_really_admitted_the_guest(self):
        self.assertTrue(self._guest_row().exists())
        self.assertEqual(self._guest_reads().status_code, 200)

    def test_last_member_removed_cuts_the_guest_off(self):
        members = list(
            TeamMembers.objects.filter(team=self.team_a, is_deleted=False).values_list(
                "attendee_id", flat=True
            )
        )
        with mock.patch(PUSH) as push:
            for attendee_id in members:
                remove_team_member(self.team_a.team_id, attendee_id)
        self.assertTrue(TeamMaster.objects.get(pk=self.team_a.pk).is_deleted)
        self._assert_cut_off(push)

    def test_a_team_that_still_has_a_member_keeps_its_grants(self):
        with mock.patch(PUSH):
            remove_team_member(self.team_a.team_id, self.a_editor.id)
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.status, ShareStatus.ACTIVE)
        self.assertTrue(self._guest_row().exists())

    def test_account_deletion_of_the_last_member_cuts_the_guest_off(self):
        TeamMembers.objects.filter(team=self.team_a).exclude(attendee=self.a_owner).update(
            is_deleted=True
        )
        with mock.patch(PUSH) as push:
            delete_account(self.a_owner)
        self.assertTrue(TeamMaster.objects.get(pk=self.team_a.pk).is_deleted)
        self._assert_cut_off(push)
