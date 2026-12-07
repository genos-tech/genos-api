"""A team Editor acts as owner of a group only while the group is not locked (MIP-2975, rule 3).

A group linked to a private place (or by a write-role link) is locked. On such a group a team Editor
who is not an owner or manager of the group no longer changes members, roles, links or the policy.
The team Owner still acts as owner; unlinked groups behave as before; switch off changes nothing.
"""

from django.contrib.auth import get_user_model
from django.test import override_settings

from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupMaster,
    MentionGroupMembers,
    MentionGroupRole,
)
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster
from origin.services import mention_group_access as access
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()

GROUPS = "/api/v2/mention-group/"
MEMBERS = "/api/v2/mention-group/members/"
ROLES = "/api/v2/mention-group/roles/"
LINKS = "/api/v2/mention-group/links/"


def _mk_user(name):
    return User.objects.create_user(username=name, email=f"{name}@example.com", password="pw")


class EditorBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        # self.user = team owner
        self.owner = _mk_user("gleowner")
        self.editor = _mk_user("gleeditor")
        self.plain = _mk_user("gleplain")
        TeamMembers.objects.create(team=self.team, attendee=self.owner, member_role="viewer")
        TeamMembers.objects.create(team=self.team, attendee=self.editor, member_role="editor")
        TeamMembers.objects.create(team=self.team, attendee=self.plain, member_role="viewer")
        self.group = MentionGroupMaster.objects.create(
            team=self.team, group_name="design", created_by=self.owner
        )
        MentionGroupRole.objects.create(group=self.group, user=self.owner, role="owner")

    def lock(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Secret", owner=self.owner, is_private=True
        )
        return MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(project.project_id),
            role="viewer",
        )

    def add(self, as_user, target):
        self.authenticate(as_user)
        return self.client.post(
            MEMBERS, {"group_id": self.group.group_id, "user_ids": [str(target.id)]}, format="json"
        )


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class EditorLimitTests(EditorBase):
    def test_editor_still_acts_as_owner_of_an_unlinked_group(self):
        self.assertEqual(self.add(self.editor, self.plain).status_code, 201)
        self.authenticate(self.editor)
        res = self.client.post(
            ROLES,
            {"group_id": self.group.group_id, "user_id": str(self.plain.id), "role": "manager"},
            format="json",
        )
        self.assertEqual(res.status_code, 200)

    def test_editor_cannot_change_members_of_a_locked_group(self):
        self.lock()
        res = self.add(self.editor, self.plain)
        self.assertEqual(res.status_code, 403)
        self.assertFalse(MentionGroupMembers.objects.filter(user=self.plain).exists())

    def test_editor_cannot_change_roles_policy_or_see_links_of_a_locked_group(self):
        self.lock()
        self.authenticate(self.editor)
        res = self.client.post(
            ROLES,
            {"group_id": self.group.group_id, "user_id": str(self.editor.id), "role": "owner"},
            format="json",
        )
        self.assertEqual(res.status_code, 403)
        self.assertFalse(MentionGroupRole.objects.filter(user=self.editor).exists())
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "members_policy": "managers"}, format="json"
        )
        self.assertEqual(res.status_code, 403)
        res = self.client.get(LINKS, {"group_id": self.group.group_id})
        self.assertEqual(res.status_code, 403)

    def test_editor_cannot_rename_or_delete_a_linked_group(self):
        self.lock()
        self.authenticate(self.editor)
        res = self.client.put(
            GROUPS, {"group_id": self.group.group_id, "description": "d"}, format="json"
        )
        self.assertEqual(res.status_code, 403)
        res = self.client.delete(GROUPS, {"group_id": self.group.group_id}, format="json")
        self.assertEqual(res.status_code, 403)

    def test_team_owner_group_owner_and_group_manager_still_act_on_a_locked_group(self):
        self.lock()
        MentionGroupRole.objects.create(group=self.group, user=self.plain, role="manager")
        for actor, target in ((self.user, self.owner), (self.owner, self.plain)):
            self.assertEqual(self.add(actor, target).status_code, 201, actor.username)
        self.assertEqual(self.add(self.plain, self.user2).status_code, 201)

    def test_editor_who_owns_the_group_keeps_the_rights(self):
        self.lock()
        MentionGroupRole.objects.create(group=self.group, user=self.editor, role="owner")
        self.assertEqual(self.add(self.editor, self.plain).status_code, 201)

    def test_state_for_an_editor(self):
        link = self.lock()
        state = access.group_state(self.group, self.editor.id)
        self.assertIsNone(state["myRole"])
        self.assertFalse(state["editorsActAsOwners"])
        self.assertFalse(access.may_change_members(state))
        self.assertFalse(access.may_administer(state))
        link.delete()
        state = access.group_state(self.group, self.editor.id)
        self.assertEqual(state["myRole"], "admin")
        self.assertTrue(state["editorsActAsOwners"])
        self.assertTrue(access.may_change_members(state))

    def test_write_role_link_to_an_open_place_limits_the_editor_too(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Open", owner=self.owner, is_private=False
        )
        MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(project.project_id),
            role="editor",
        )
        self.assertEqual(self.add(self.editor, self.plain).status_code, 403)

    def test_public_place_link_without_write_leaves_the_editor_alone(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Open", owner=self.owner, is_private=False
        )
        MentionGroupLink.objects.create(
            team=self.team,
            group=self.group,
            target_type="project",
            target_id=str(project.project_id),
            role="viewer",
        )
        self.assertEqual(self.add(self.editor, self.plain).status_code, 201)


class EditorSwitchOffTests(EditorBase):
    def test_switch_off_editor_is_unchanged(self):
        self.lock()
        self.assertEqual(self.add(self.editor, self.plain).status_code, 201)
