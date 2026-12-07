"""The answers say who can change a group's members (MIP-2975, rule 1).

`whoCanChangeMembers` = {owners: [userId], managers: [userId], membersPolicy (effective),
anyoneCanChange, editorsActAsOwners}. It is on the group state, the link create / list answers and
the preview answer (the preview as if the link existed). Only while the switch is on; fields are
only added.
"""

from django.contrib.auth import get_user_model
from django.test import override_settings

from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupMaster,
    MentionGroupRole,
)
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()

GROUPS = "/api/v2/mention-group/"
LINKS = "/api/v2/mention-group/links/"
PREVIEW = "/api/v2/mention-group/preview/"
KEY = "whoCanChangeMembers"


def _mk_user(name):
    return User.objects.create_user(username=name, email=f"{name}@example.com", password="pw")


class WhoBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.owner = _mk_user("glwowner")
        self.manager = _mk_user("glwmanager")
        self.plain = _mk_user("glwplain")
        for u in (self.owner, self.manager, self.plain):
            TeamMembers.objects.create(team=self.team, attendee=u, member_role="viewer")
        self.group = MentionGroupMaster.objects.create(
            team=self.team, group_name="design", created_by=self.owner
        )
        MentionGroupRole.objects.create(group=self.group, user=self.owner, role="owner")
        MentionGroupRole.objects.create(group=self.group, user=self.manager, role="manager")
        # self.user is the team Owner and manages this private project
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Secret", owner=self.user, is_private=True
        )
        self.open_project = ProjectMaster.objects.create(
            team=self.team, project_name="Open", owner=self.user, is_private=False
        )

    def expect_open(self, who):
        self.assertEqual(who["owners"], [str(self.owner.id)])
        self.assertEqual(who["managers"], [str(self.manager.id)])
        self.assertEqual(who["membersPolicy"], "anyone")
        self.assertTrue(who["anyoneCanChange"])
        self.assertTrue(who["editorsActAsOwners"])


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class WhoCanChangeTests(WhoBase):
    def test_group_list_payload_names_them(self):
        self.authenticate(self.plain)
        res = self.client.get(GROUPS, {"team_id": str(self.team.team_id)})
        self.assertEqual(res.status_code, 200)
        self.expect_open(res.data["mentionGroups"][0][KEY])

    def test_locked_group_says_managers_only_and_no_editor_acts(self):
        MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(self.project.project_id),
            role="viewer",
        )
        self.authenticate(self.plain)
        res = self.client.get(GROUPS, {"team_id": str(self.team.team_id)})
        rows = res.data["mentionGroups"]
        who = rows[0][KEY]
        self.assertEqual(who["membersPolicy"], "managers")
        self.assertFalse(who["anyoneCanChange"])
        self.assertFalse(who["editorsActAsOwners"])

    def test_link_create_answer_names_them(self):
        self.authenticate(self.user)
        res = self.client.post(
            LINKS,
            {
                "group_id": self.group.group_id,
                "target_type": "project",
                "target_id": str(self.project.project_id),
                "role": "viewer",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        who = res.data[KEY]
        self.assertEqual(who["owners"], [str(self.owner.id)])
        self.assertEqual(who["managers"], [str(self.manager.id)])
        self.assertEqual(who["membersPolicy"], "managers")
        self.assertFalse(who["editorsActAsOwners"])

    def test_preview_answer_names_them_as_if_linked(self):
        self.authenticate(self.user)
        res = self.client.post(
            PREVIEW,
            {
                "group_id": self.group.group_id,
                "target_type": "project",
                "target_id": str(self.project.project_id),
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        who = res.data[KEY]
        self.assertEqual(who["owners"], [str(self.owner.id)])
        self.assertEqual(who["membersPolicy"], "managers")
        self.assertFalse(who["editorsActAsOwners"])
        # Nothing was linked by looking.
        self.assertFalse(MentionGroupLink.objects.exists())

    def test_preview_of_an_open_place_changes_nothing(self):
        self.authenticate(self.user)
        res = self.client.post(
            PREVIEW,
            {
                "group_id": self.group.group_id,
                "target_type": "project",
                "target_id": str(self.open_project.project_id),
            },
            format="json",
        )
        self.expect_open(res.data[KEY])

    def test_links_of_a_group_answer_names_them(self):
        MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(self.project.project_id),
            role="viewer",
        )
        self.authenticate(self.owner)
        res = self.client.get(LINKS, {"group_id": self.group.group_id})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data[KEY]["managers"], [str(self.manager.id)])
        self.assertIn("links", res.data)

    def test_a_person_without_access_to_the_place_learns_nothing_new(self):
        # preview of a place the caller cannot see is still the same 404
        hidden = ProjectMaster.objects.create(
            team=self.team, project_name="Hidden", owner=self.owner, is_private=True
        )
        self.authenticate(self.plain)
        res = self.client.post(
            PREVIEW,
            {
                "group_id": self.group.group_id,
                "target_type": "project",
                "target_id": str(hidden.project_id),
            },
            format="json",
        )
        self.assertEqual(res.status_code, 404)
        self.assertNotIn(KEY, res.data)


class WhoSwitchOffTests(WhoBase):
    def test_switch_off_answers_have_no_new_field(self):
        self.authenticate(self.plain)
        res = self.client.get(GROUPS, {"team_id": str(self.team.team_id)})
        rows = res.data["mentionGroups"]
        self.assertNotIn(KEY, rows[0])
