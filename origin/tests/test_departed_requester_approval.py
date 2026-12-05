"""A request left pending by someone who left the team cannot be approved (MIP-2831).

Before: leaving (`LeaveTeamView`) ran `remove_team_member` only, so the leaver's pending join
requests stayed open (a removal withdrew them), and neither the group-chat approval nor the
note-access approval asked whether the requester was still in the team: approving gave a departed
person a `ChannelMember` row, or a folder grant on a team note. Now every departure withdraws the
person's pending requests (note-access ones too), and both approvals refuse a requester who is no
longer a member or a guest of the team, by the rule the request was filed under.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMembers
from origin.models.note.common_note_models import NoteFolderPermission
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_role import ROLE_OWNER

User = get_user_model()

LEAVE_TEAM = "/api/v2/team/leave/"
GM_REQUEST = "/api/v2/inbox/joinGMRequest/"
GM_APPROVE = "/api/v2/gm/join/fromInbox/"
NOTE_REQUEST = "/api/v2/inbox/noteAccessRequest/"
NOTE_APPROVE = "/api/v2/note/role/fromInbox/"


class Base(BaseAPITestCase):
    """`user` owns the team, the group chat and the private team folder; `user2` asks."""

    def setUp(self):
        super().setUp()
        self.gm = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Crew", is_private=True, owner=self.user
        )
        ChannelMember.objects.create(channel=self.gm, user=self.user, role="owner")
        self.folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user,
            name="Private",
            scope=PersonalNoteFolder.SCOPE_TEAM,
            visibility=PersonalNoteFolder.VISIBILITY_PRIVATE,
        )
        NoteFolderPermission.objects.create(
            team=self.team, folder=self.folder, user=self.user, role_id=ROLE_OWNER
        )
        self.note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="Plan", body=[], folder_id=self.folder.folder_id
        )

    def _ask_gm(self):
        self.authenticate(self.user2)
        res = self.client.post(
            GM_REQUEST,
            {
                "team_id": str(self.team.team_id),
                "item_body": "let me in",
                "item_optionals": {"gm_id": str(self.gm.id), "gm_name": self.gm.title},
            },
            format="json",
        )
        self.assertIn(res.status_code, (200, 201), res.data)
        return InboxItems.objects.get(sender=self.user2, item_type=3)

    def _ask_note(self):
        self.authenticate(self.user2)
        res = self.client.post(
            NOTE_REQUEST,
            {"team_id": str(self.team.team_id), "note_type": 1, "note_id": self.note.note_id},
            format="json",
        )
        self.assertIn(res.status_code, (200, 201), res.data)
        return InboxItems.objects.get(sender=self.user2, item_type=4)

    def _leave(self):
        self.authenticate(self.user2)
        res = self.client.post(
            LEAVE_TEAM,
            {"team_id": str(self.team.team_id), "attendee_id": str(self.user2.id)},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)

    def _approve(self, url, item):
        self.authenticate(self.user)
        return self.client.post(url, {"item_id": item.item_id}, format="json")

    def _in_gm(self, user):
        return ChannelMember.objects.filter(channel=self.gm, user=user, is_deleted=False).exists()

    def _folder_grant(self, user):
        return NoteFolderPermission.objects.filter(folder=self.folder, user=user).exists()


class LeavingWithdrawsRequestsTests(Base):
    def test_a_leavers_group_chat_request_is_withdrawn_and_cannot_be_approved(self):
        item = self._ask_gm()
        self._leave()

        item.refresh_from_db()
        self.assertEqual(item.request_status, "rejected")
        res = self._approve(GM_APPROVE, item)
        self.assertNotIn(res.status_code, (200, 201), res.data)
        self.assertFalse(self._in_gm(self.user2))

    def test_a_leavers_note_access_request_is_withdrawn_and_cannot_be_approved(self):
        item = self._ask_note()
        self._leave()

        item.refresh_from_db()
        self.assertEqual(item.request_status, "rejected")
        res = self._approve(NOTE_APPROVE, item)
        self.assertNotIn(res.status_code, (200, 201), res.data)
        self.assertFalse(self._folder_grant(self.user2))


class ApprovalChecksTheRequesterTests(Base):
    """A request still pending for someone off the team (written before this fix, or by any path
    that missed the withdrawal) is refused at approval and adds nothing."""

    def _depart_without_withdrawal(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).update(is_deleted=True)

    def test_group_chat_approval_refuses_a_departed_requester(self):
        item = self._ask_gm()
        self._depart_without_withdrawal()

        res = self._approve(GM_APPROVE, item)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertFalse(self._in_gm(self.user2))
        item.refresh_from_db()
        self.assertEqual(item.request_status, "rejected")

    def test_note_access_approval_refuses_a_departed_requester(self):
        item = self._ask_note()
        self._depart_without_withdrawal()

        res = self._approve(NOTE_APPROVE, item)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertFalse(self._folder_grant(self.user2))

    def test_a_current_member_is_still_approved(self):
        item = self._ask_gm()
        res = self._approve(GM_APPROVE, item)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(self._in_gm(self.user2))

    def test_a_current_members_note_request_is_still_approved(self):
        item = self._ask_note()
        res = self._approve(NOTE_APPROVE, item)
        self.assertIn(res.status_code, (200, 201), res.data)
        self.assertTrue(self._folder_grant(self.user2))

    def test_a_guest_of_the_team_may_still_be_approved_into_a_group(self):
        guest = User.objects.create_user(username="g", email="g@agency.example", password="pw")
        project = ProjectMaster.objects.create(team=self.team, project_name="P", owner=self.user)
        ProjectMembers.objects.create(
            team=self.team, project=project, attendee=guest, member_role="guest"
        )
        item = InboxItems.objects.create(
            team=self.team,
            sender=guest,
            receiver=self.user,
            item_type=3,
            item_optionals={"gm_id": str(self.gm.id), "gm_name": self.gm.title},
            request_status="pending",
        )
        res = self._approve(GM_APPROVE, item)
        self.assertEqual(res.status_code, 201, res.data)
