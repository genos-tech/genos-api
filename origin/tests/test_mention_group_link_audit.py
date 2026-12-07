"""Group links: changes to links, roles and the members policy leave an audit row (MIP-2942)."""

from django.test import override_settings

from origin.models.common.mention_group_models import MentionGroupLink, MentionGroupMaster
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.tests.test_mention_group_links import LINKS, LinkBase

GROUPS = "/api/v2/mention-group/"
ROLES = "/api/v2/mention-group/roles/"


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class AuditTests(LinkBase):
    def events(self):
        return SecurityEvent.objects.filter(team_id=self.team.team_id)

    def test_linking_and_unlinking_are_recorded(self):
        self.join(self.a)
        res = self.link()
        self.assertEqual(res.status_code, 201, res.data)
        created = self.events().filter(
            action=SecurityAction.MEMBER_ADDED, metadata__via="group_link_created"
        )
        self.assertEqual(created.count(), 1)
        self.assertEqual(created.first().metadata["group_id"], self.group.group_id)
        link = MentionGroupLink.objects.get()
        self.client.delete(
            LINKS, {"link_id": link.pk, "keep_people": False}, format="json"
        )
        self.assertEqual(
            self.events()
            .filter(action=SecurityAction.MEMBER_REMOVED, metadata__via="group_link_removed")
            .count(),
            1,
        )

    def test_role_and_policy_changes_are_recorded(self):
        self.authenticate(self.owner)
        res = self.client.post(
            ROLES,
            {"group_id": self.group.group_id, "user_id": str(self.a.id), "role": "manager"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        res = self.client.put(
            GROUPS,
            {"group_id": self.group.group_id, "members_policy": "managers"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            self.events()
            .filter(action=SecurityAction.ROLE_CHANGED, metadata__group_id=self.group.group_id)
            .count(),
            2,
        )

    def test_a_new_group_alone_writes_no_event(self):
        other = MentionGroupMaster.objects.create(
            team=self.team, group_name="other", created_by=self.owner
        )
        self.assertTrue(other.group_id)
        self.assertEqual(self.events().count(), 0)
