"""Group links: a person taken out of a place by hand is not put back by a group (MIP-2942)."""

from django.test import override_settings

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupMaster,
    MentionGroupMembers,
    MentionGroupRole,
)
from origin.models.project.prj_models import ProjectMembers
from origin.services import project_manage
from origin.tests.test_mention_group_links import LINKS, LinkBase

CHANNELS = "/api/v3/channels/"


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class LeftPeopleStayOutTests(LinkBase):
    def remove_from_project(self, user):
        project_manage.remove_member(self.project, user.id, actor_id=self.owner.id, unassign=False)

    def second_group(self):
        g2 = MentionGroupMaster.objects.create(
            team=self.team, group_name="eng", created_by=self.owner
        )
        MentionGroupRole.objects.create(group=g2, user=self.owner, role="owner")
        return g2

    def test_chat_member_removed_by_hand_is_not_revived_when_added_to_the_group(self):
        chat = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, owner=self.owner, title="Crew", is_private=True
        )
        ChannelMember.objects.create(channel=chat, user=self.owner, role="owner")
        ChannelMember.objects.create(channel=chat, user=self.a, role="member")
        self.assertEqual(self.link(target_type="channel", target_id=chat.id).status_code, 201)
        self.authenticate(self.owner)
        self.assertEqual(
            self.client.delete(f"{CHANNELS}{chat.id}/members/{self.a.id}/").status_code, 204
        )
        self.assertEqual(self.add_member(self.owner, self.a).status_code, 201)
        self.assertTrue(ChannelMember.objects.get(channel=chat, user=self.a).is_deleted)

    def test_project_member_removed_by_hand_is_not_put_back_when_added_to_the_group(self):
        ProjectMembers.objects.create(project=self.project, attendee=self.a, member_role="viewer")
        self.assertEqual(self.link().status_code, 201)
        self.remove_from_project(self.a)
        self.assertFalse(self.in_project(self.a))
        self.assertEqual(self.add_member(self.owner, self.a).status_code, 201)
        self.assertFalse(self.in_project(self.a))

    def test_the_exclusion_survives_unlinking_the_group_that_held_the_person(self):
        g2 = self.second_group()
        MentionGroupMembers.objects.create(team=self.team, group=self.group, user=self.a)
        self.assertEqual(self.link().status_code, 201)
        self.assertEqual(self.link(group=g2).status_code, 201)
        self.remove_from_project(self.a)
        link = MentionGroupLink.objects.get(group=self.group)
        self.authenticate(self.owner)
        self.assertEqual(
            self.client.delete(
                LINKS, {"link_id": link.pk, "keep_people": True}, format="json"
            ).status_code,
            200,
        )
        self.assertEqual(self.add_member(self.owner, self.a, group=g2).status_code, 201)
        self.assertFalse(self.in_project(self.a))
