"""A refused project update changes nothing (MIP-3541).

One update may carry several fields. When any of them is refused, none of them is written:
not the code, the name, the working days, the privacy or the owner.
"""

from origin.models.chat.unified_models import Channel, ChannelKind
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.project.workspace_change_models import WorkspaceChange
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.manage_project import MANAGE_PROJECT
from origin.services.project_manage import create_project
from origin.tests.test_base import BaseAPITestCase

PROJECT = "/api/v2/project/"


class _ProjectState(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = create_project(team=self.team, owner=self.user, name="Website")
        create_project(team=self.team, owner=self.user, name="Billing")
        self.taken_code = ProjectMaster.objects.get(project_name="Billing").code

    def _state(self):
        project = ProjectMaster.objects.get(project_id=self.project.project_id)
        return {
            "code": project.code,
            "name": project.project_name,
            "chat_title": Channel.objects.get(project=project, kind=ChannelKind.PM).title,
            "working_days": project.working_days,
            "private": project.is_private,
            "hidden": project.is_hidden,
            "owner": project.owner_id,
            "changes": WorkspaceChange.objects.count(),
        }


class PageProjectUpdateAllOrNothingTests(_ProjectState):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        TeamMembers.objects.get_or_create(team=self.team, attendee=self.user2)
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)

    def _put(self, **fields):
        return self.client.put(
            PROJECT, {"project_id": self.project.project_id, **fields}, format="json"
        )

    def _everything(self, **override):
        return {
            "code": "NEWC",
            "project_name": "Renamed",
            "working_days": [1, 2, 3],
            "is_private": True,
            "is_hidden": True,
            "owner_id": str(self.user2.id),
            **override,
        }

    def _assert_refused(self, status, **override):
        before = self._state()
        res = self._put(**self._everything(**override))
        self.assertEqual(res.status_code, status, res.data)
        self.assertEqual(self._state(), before)

    def test_every_field_is_applied_when_none_is_refused(self):
        res = self._put(**self._everything())
        self.assertEqual(res.status_code, 200, res.data)
        state = self._state()
        state.pop("changes")
        self.assertEqual(
            state,
            {
                "code": "NEWC",
                "name": "Renamed",
                "chat_title": "Renamed",
                "working_days": [1, 2, 3],
                "private": True,
                "hidden": True,
                "owner": self.user2.id,
            },
        )

    def test_a_new_owner_who_is_a_guest(self):
        # A guest: a seat on the project, no row on the team.
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).delete()
        self._assert_refused(400)

    def test_a_new_owner_who_has_left_the_team(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).update(is_deleted=True)
        self._assert_refused(400)

    def test_the_team_owner_can_be_the_new_owner(self):
        # The team's owner is on the team with or without a row there.
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).delete()
        self.team.owner = self.user2
        self.team.save(update_fields=["owner"])
        res = self._put(owner_id=str(self.user2.id))
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self._state()["owner"], self.user2.id)

    def test_an_invalid_code(self):
        self._assert_refused(400, code="!")

    def test_a_code_another_project_uses(self):
        self._assert_refused(409, code=self.taken_code)

    def test_an_empty_name(self):
        self._assert_refused(400, project_name="  ")

    def test_a_name_over_the_limit(self):
        self._assert_refused(400, project_name="n" * 121)

    def test_a_name_another_project_uses(self):
        self._assert_refused(409, project_name="Billing")

    def test_working_days_that_are_not_weekdays(self):
        self._assert_refused(400, working_days=[9])

    def test_no_working_day(self):
        self._assert_refused(400, working_days=[])

    def test_an_owner_who_is_not_a_project_member(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).delete()
        self._assert_refused(400)

    def test_a_privacy_value_that_is_not_a_boolean(self):
        self._assert_refused(400, is_private="yes")

    def test_hiding_a_public_project(self):
        self._assert_refused(400, is_private=False)


class AgentProjectUpdateAllOrNothingTests(_ProjectState):
    def _update(self, **args):
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        return MANAGE_PROJECT.run(
            {"action": "update", "project_id": self.project.project_id, **args}, ctx
        )

    def test_a_refused_name_keeps_the_old_code(self):
        for name in ("Billing", "n" * 121, "  "):
            with self.subTest(name=name[:10]):
                before = self._state()
                with self.assertRaises(ToolError):
                    self._update(code="NEWC", name=name)
                self.assertEqual(self._state(), before)
