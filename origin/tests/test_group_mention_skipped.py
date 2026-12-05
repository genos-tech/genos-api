"""MIP-2759: a group mention in a chat notifies only the group's people who are in that chat; the
send response names the others to the sender, with whether they may add them."""

from origin.models.chat.unified_models import Activity, Channel, ChannelKind, ChannelMember
from origin.models.common.mention_group_models import MentionGroupMaster, MentionGroupMembers
from origin.models.common.user_models import CustomUser as User
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.mention_membership import non_member_mentions


class GroupMentionSkippedTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.gm = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="design-chat")
        ChannelMember.objects.create(channel=self.gm, user=self.user)
        self.group = MentionGroupMaster.objects.create(
            team=self.team, group_name="design", created_by=self.user
        )
        MentionGroupMembers.objects.create(group=self.group, user=self.user2)

    def _body(self):
        chip = {"type": "mentionGroup", "props": {"groupId": str(self.group.group_id)}}
        return [{"type": "paragraph", "content": [chip]}]

    def _send(self, channel):
        self.authenticate(self.user)
        response = self.client.post(
            f"/api/v3/channels/{channel.id}/messages/",
            {"body": self._body(), "body_text": "@design"},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_the_sender_is_told_who_was_skipped_and_they_get_nothing(self):
        data = self._send(self.gm)

        report = data["nonMemberMentions"]
        self.assertEqual([u["userId"] for u in report["users"]], [str(self.user2.id)])
        self.assertEqual(report["scopeKind"], "channel")
        self.assertIs(report["canAdd"], True)
        self.assertFalse(Activity.objects.filter(recipient=self.user2).exists())
        self.assertFalse(ChannelMember.objects.filter(channel=self.gm, user=self.user2).exists())

    def test_a_guest_sender_is_not_told_who_is_in_a_group(self):
        guest = User.objects.create_user(username="guest2759", email="g@2759.test", password="x")
        project = ProjectMaster.objects.create(team=self.team, project_name="P", owner=self.user)
        ProjectMembers.objects.create(team=self.team, project=project, attendee=guest)
        channel = Channel.objects.filter(project=project, kind=ChannelKind.PM).first()
        channel = channel or Channel.objects.create(
            team=self.team, kind=ChannelKind.PM, project=project
        )
        self.authenticate(guest)

        response = self.client.post(
            f"/api/v3/channels/{channel.id}/messages/",
            {"body": self._body(), "body_text": "@design"},
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(response.data["nonMemberMentions"])

    def test_a_dm_offers_no_add(self):
        dm = Channel.objects.create(team=self.team, kind=ChannelKind.DM)
        report = non_member_mentions([self.user2.id], channel_id=dm.id, actor_id=self.user.id)
        self.assertIs(report["canAdd"], False)

    def test_a_project_chat_reports_the_project(self):
        project = ProjectMaster.objects.create(team=self.team, project_name="Proj", owner=self.user)
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        channel = Channel.objects.filter(project=project, kind=ChannelKind.PM).first()
        channel = channel or Channel.objects.create(
            team=self.team, kind=ChannelKind.PM, project=project
        )

        report = non_member_mentions([self.user2.id], channel_id=channel.id, actor_id=self.user.id)

        self.assertEqual(report["scopeKind"], "project")
        self.assertEqual(report["scopeId"], str(project.project_id))
        self.assertEqual(report["scopeName"], "Proj")
        self.assertIs(report["canAdd"], True)

    def test_without_an_actor_nothing_is_claimed_about_adding(self):
        report = non_member_mentions([self.user2.id], channel_id=self.gm.id)
        self.assertNotIn("canAdd", report)
