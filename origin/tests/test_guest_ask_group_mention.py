"""MIP-2811: a guest sees no mention groups, so a group mention in their ask must not put the
group's members into the prompt or onto the run."""

from origin.models.common.mention_group_models import MentionGroupMaster, MentionGroupMembers
from origin.models.common.team_models import TeamMembers
from origin.models.common.user_models import CustomUser as User
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.agent.mentions import parse_mentions, resolve_mentions
from origin.search_engine.agent.tools.base import ToolContext
from origin.tests.test_base import BaseAPITestCase


class GuestAskGroupMentionTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.guest = User.objects.create_user(
            username="guest2811", email="g@2811.test", password="x"
        )
        project = ProjectMaster.objects.create(
            team=self.team, project_name="P", owner=self.user, project_system_user=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.guest)
        self.left = User.objects.create_user(username="left2811", email="l@2811.test", password="x")
        TeamMembers.objects.get_or_create(team=self.team, attendee=self.user2)
        self.group = MentionGroupMaster.objects.create(
            team=self.team, group_name="design", created_by=self.user
        )
        for member in (self.user2, self.left):
            MentionGroupMembers.objects.create(
                team=self.team, group=self.group, user=member, added_by=self.user
            )

    def resolve(self, user):
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(user.id))
        return resolve_mentions(
            parse_mentions([{"type": "group", "group_id": self.group.group_id}]), ctx
        )

    def test_guest_gets_nothing(self):
        self.assertEqual(self.resolve(self.guest), [])

    def test_member_gets_the_people_still_in_the_team(self):
        (mention,) = self.resolve(self.user)
        self.assertEqual(mention.member_ids, (str(self.user2.id),))
        self.assertEqual(mention.member_names, (self.user2.username,))
