"""Group links: checks on who can end up with access and what is recorded (MIP-2942)."""

from django.test import override_settings

from origin.models.common.mention_group_models import MentionGroupRole
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services.team_membership import join_team, remove_team_member
from origin.tests.test_mention_group_links import LinkBase, mk


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class RolesEndWithTheMembershipTests(LinkBase):
    def test_group_roles_do_not_come_back_when_someone_is_re_invited(self):
        manager = mk("lkmgr", self.team)
        MentionGroupRole.objects.create(group=self.group, user=manager, role="manager")
        remove_team_member(self.team.team_id, manager.id)
        join_team(self.team.team_id, manager.id)
        self.assertFalse(MentionGroupRole.objects.filter(group=self.group, user=manager).exists())

    def test_roles_end_with_the_membership_even_while_the_switch_is_off(self):
        manager = mk("lkmgr2", self.team)
        MentionGroupRole.objects.create(group=self.group, user=manager, role="manager")
        with override_settings(MENTION_GROUP_LINKS_ENABLED=False):
            remove_team_member(self.team.team_id, manager.id)
        self.assertFalse(MentionGroupRole.objects.filter(group=self.group, user=manager).exists())


@override_settings(MENTION_GROUP_LINKS_ENABLED=True)
class WriteRolesOnOpenPlacesTests(LinkBase):
    def open_project(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Open", owner=self.owner, is_private=False
        )
        ProjectMembers.objects.create(project=project, attendee=self.owner, member_role="editor")
        return project

    def test_link_with_write_role_to_an_open_project_locks_the_group(self):
        project = self.open_project()
        res = self.link(target_id=project.project_id, role="editor")
        self.assertEqual(res.status_code, 201, res.data)
        res = self.add_member(self.a, self.a)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["error_code"], "locked")
        self.assertFalse(
            ProjectMembers.objects.filter(project=project, attendee=self.a).exists()
        )

    def test_link_with_read_role_to_an_open_project_does_not_lock(self):
        project = self.open_project()
        self.assertEqual(self.link(target_id=project.project_id).status_code, 201)
        self.assertEqual(self.add_member(self.a, self.a).status_code, 201)
