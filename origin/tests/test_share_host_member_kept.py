"""A person in BOTH teams of a share keeps what their own (host) team gave them (MIP-2707).

`participant_ids` took every row holder who belongs to the GUEST team, so ending a share removed a
person who was on the object as a member of the host team too. The other half: nothing stopped the
guest team admitting such a person, and the rows do not record where they came from, so a share
now writes nothing for a host-team member, and never leaves one behind for a person who was
admitted before they joined the host team.
"""

from datetime import timedelta

from django.utils import timezone

from origin.models.chat.unified_models import ChannelMember
from origin.models.common.team_models import ExternalGrant, TeamMembers
from origin.models.note.common_note_models import NoteFolderPermission
from origin.models.project.prj_models import ProjectMembers
from origin.services.external_grants import (
    add_external_participants,
    offer_grant,
    participant_ids,
    remove_external_participants,
    revoke_grant,
    set_role_ceiling,
)
from origin.services.member_roles import EDITOR, VIEWER
from origin.services.team_connection import revoke_connection
from origin.services.team_membership import add_team_member, remove_team_member

from .cross_team_fixtures import CrossTeamTestCase


class _Base(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        # `dual` belongs to the host team A and to the guest team B.
        self.dual = self._member(self.team_a, "dual", EDITOR)
        TeamMembers.objects.create(team=self.team_b, attendee=self.dual)

    def host_rows(self, user):
        """Put `user` on the project and the folder the way the host team does."""
        ProjectMembers.objects.create(
            team=self.team_a, project=self.project, attendee=user, member_role=EDITOR
        )
        NoteFolderPermission.objects.create(
            team=self.team_a, folder=self.folder, user=user, role_id=2, granted_by=self.a_owner
        )

    def host_chat_with(self, user):
        """A shared external chat with `user` added by the host (the row, not the share)."""
        channel, grant = self.shared_chat()
        ChannelMember.objects.create(channel=channel, user=user, role="admin")
        return channel, grant

    def on_chat(self, channel, user):
        return ChannelMember.objects.filter(channel=channel, user=user, is_deleted=False).exists()

    def project_role(self, user):
        row = ProjectMembers.objects.filter(project=self.project, attendee=user).first()
        return row and row.member_role

    def folder_row(self, user):
        return NoteFolderPermission.objects.filter(folder=self.folder, user=user).first()

    def all_shares(self):
        channel, chat = self.host_chat_with(self.dual)
        self.host_rows(self.dual)
        project = self.active_project_grant()
        folder = self.active_folder_grant()
        return channel, [chat, project, folder]

    def assert_host_access_intact(self, channel):
        self.assertTrue(self.on_chat(channel, self.dual))
        self.assertEqual(ChannelMember.objects.get(channel=channel, user=self.dual).role, "admin")
        self.assertEqual(self.project_role(self.dual), EDITOR)
        row = self.folder_row(self.dual)
        self.assertEqual((row.role_id, row.via_group_type), (2, None))


class HostMemberKeepsOwnAccessTests(_Base):
    def test_revoking_each_share_keeps_the_host_rows_and_removes_the_guest(self):
        channel, grants = self.all_shares()
        for grant in grants:
            add_external_participants(grant, [self.b_viewer.id], self.b_owner)
        for grant in grants:
            self.assertNotIn(str(self.dual.id), participant_ids(grant))
            revoke_grant(grant, self.a_owner)

        self.assert_host_access_intact(channel)
        self.assertFalse(self.on_chat(channel, self.b_viewer))
        self.assertFalse(self._in_project(self.b_viewer))
        self.assertIsNone(self.folder_row(self.b_viewer))

    def test_ending_the_connection_keeps_the_host_rows_with_a_pending_offer_too(self):
        channel, _ = self.host_chat_with(self.dual)
        self.host_rows(self.dual)
        connection = self.connect_a_and_b()
        offer_grant(
            owner_team_id=self.team_a.team_id,
            guest_team_id=self.team_b.team_id,
            object_type=ExternalGrant.ObjectType.PROJECT,
            object_id=self.project.project_id,
            role_ceiling=VIEWER,
            actor=self.a_owner,
        )
        self.active_folder_grant()

        revoke_connection(connection, self.a_owner)

        self.assert_host_access_intact(channel)

    def test_leaving_the_guest_team_keeps_the_host_rows(self):
        channel, _ = self.all_shares()

        remove_team_member(self.team_b.team_id, self.dual.id)

        self.assert_host_access_intact(channel)

    def test_raising_the_ceiling_does_not_rewrite_the_host_rows(self):
        channel, _ = self.host_chat_with(self.dual)
        self.host_rows(self.dual)
        project = self.active_project_grant(role_ceiling=VIEWER)
        folder = self.active_folder_grant(role_ceiling=VIEWER)
        chat = ExternalGrant.objects.get(object_id=str(channel.id))
        set_role_ceiling(chat, VIEWER, self.a_owner)

        for grant in (chat, project, folder):
            set_role_ceiling(grant, EDITOR, self.a_owner)

        self.assert_host_access_intact(channel)

    def test_the_guest_team_cannot_remove_the_hosts_person(self):
        channel, grants = self.all_shares()
        for grant in grants:
            self.assertEqual(remove_external_participants(grant, [self.dual.id], self.b_owner), 0)

        self.assert_host_access_intact(channel)

    def test_the_host_can_add_a_person_who_is_in_both_teams_to_its_chat(self):
        channel, _ = self.shared_chat()
        self.authenticate(self.a_owner)

        res = self.client.post(
            f"/api/v3/channels/{channel.id}/members/",
            {"user_ids": [str(self.dual.id)]},
            format="json",
        )

        self.assertLess(res.status_code, 300, res.content)
        self.assertTrue(self.on_chat(channel, self.dual))


class ShareGivesAHostMemberNothingTests(_Base):
    def test_admitting_a_host_member_writes_nothing(self):
        channel, chat = self.shared_chat()
        project = self.active_project_grant()
        folder = self.active_folder_grant()

        for grant in (chat, project, folder):
            admitted = add_external_participants(
                grant, [self.dual.id, self.b_viewer.id], self.b_owner
            )
            self.assertEqual(admitted, [str(self.b_viewer.id)])

        self.assertFalse(self.on_chat(channel, self.dual))
        self.assertFalse(self._in_project(self.dual))
        self.assertIsNone(self.folder_row(self.dual))

    def test_a_host_member_who_accepts_for_the_guest_team_is_not_put_on_the_object(self):
        TeamMembers.objects.filter(team=self.team_b, attendee=self.dual).update(member_role=EDITOR)
        connection = self.connect_a_and_b()
        grant = offer_grant(
            owner_team_id=self.team_a.team_id,
            guest_team_id=self.team_b.team_id,
            object_type=ExternalGrant.ObjectType.PROJECT,
            object_id=self.project.project_id,
            role_ceiling=EDITOR,
            actor=self.a_owner,
        )
        from origin.services.external_grants import respond_to_grant

        respond_to_grant(grant, self.dual, accept=True)

        self.assertIsNotNone(connection)
        self.assertEqual(grant.status, "active")
        self.assertFalse(self._in_project(self.dual))


class JoinedTheHostTeamAfterAdmissionTests(_Base):
    """Admitted as a guest, hired by the host later: the rows are still the share's."""

    def setUp(self):
        super().setUp()
        self.channel, self.chat = self.shared_chat()
        self.project_grant = self.active_project_grant()
        self.folder_grant = self.active_folder_grant()
        self.grants = (self.chat, self.project_grant, self.folder_grant)
        for grant in self.grants:
            add_external_participants(grant, [self.b_viewer.id], self.b_owner)
        # The rows are older than the membership that follows.
        ChannelMember.objects.filter(user=self.b_viewer).update(
            ts_joined_at=timezone.now() - timedelta(days=1)
        )
        add_team_member(self.team_a.team_id, self.b_viewer.id, announce=False)

    def assert_share_rows_gone(self):
        self.assertFalse(self.on_chat(self.channel, self.b_viewer))
        self.assertFalse(self._in_project(self.b_viewer))
        self.assertIsNone(self.folder_row(self.b_viewer))

    def test_revoking_removes_them(self):
        for grant in self.grants:
            self.assertIn(str(self.b_viewer.id), participant_ids(grant))
            revoke_grant(grant, self.a_owner)

        self.assert_share_rows_gone()

    def test_leaving_the_guest_team_removes_them(self):
        remove_team_member(self.team_b.team_id, self.b_viewer.id)

        self.assert_share_rows_gone()

    def test_a_row_the_host_gave_afterwards_is_kept(self):
        NoteFolderPermission.objects.filter(user=self.b_viewer).update(via_group_type=None)
        ProjectMembers.objects.filter(attendee=self.b_viewer).update(member_role=VIEWER)

        for grant in self.grants:
            revoke_grant(grant, self.a_owner)

        self.assertTrue(self._in_project(self.b_viewer))
        self.assertIsNotNone(self.folder_row(self.b_viewer))
