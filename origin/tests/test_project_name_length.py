"""A project name may be 120 characters on every route that takes one (MIP-3536).

The project's system user takes the name as its username (50 characters) and in its
address (a local part of 64), so both are cut; the project and its chat keep the
whole name. A longer name is a 400, never a server error.
"""

from django.contrib.auth import get_user_model
from django.core.validators import validate_email

from origin.models.chat.unified_models import Channel, ChannelKind
from origin.models.common.api_key_models import SCOPE_WRITE
from origin.models.project.prj_models import ProjectMaster
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.manage_project import MANAGE_PROJECT
from origin.services.project_manage import create_project
from origin.tests.test_base import BaseAPITestCase
from origin.tests.test_mcp_endpoint import McpBase

User = get_user_model()

PROJECT = "/api/v2/project/"
LONG = ("Quarterly customer onboarding " * 4)[:59] + "x"
LONGEST = "n" * 120
TOO_LONG = "n" * 121


class _Checks:
    def assert_made_whole(self, project_id, name):
        project = ProjectMaster.objects.get(project_id=project_id)
        self.assertEqual(project.project_name, name)
        system_user = project.project_system_user
        self.assertEqual(system_user.username, name[:50])
        validate_email(system_user.email)
        self.assertLessEqual(len(system_user.email.split("@")[0]), 64)
        self.assertEqual(Channel.objects.get(project=project, kind=ChannelKind.PM).title, name)


class PageProjectNameLengthTests(_Checks, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        self.project = create_project(team=self.team, owner=self.user, name="Website")

    def _create(self, name):
        body = {"team": str(self.team.team_id), "project_name": name, "owner": str(self.user.id)}
        return self.client.post(PROJECT, body, format="json")

    def _counts(self):
        return ProjectMaster.objects.count(), User.objects.count()

    def _rename(self, name):
        return self.client.put(
            PROJECT, {"project_id": self.project.project_id, "project_name": name}, format="json"
        )

    def _rename_from_the_chat(self, name):
        channel = Channel.objects.get(project=self.project, kind=ChannelKind.PM)
        return self.client.patch(f"/api/v3/channels/{channel.id}/", {"title": name}, format="json")

    def test_a_long_name_creates_the_project(self):
        for name in (LONG, LONGEST):
            with self.subTest(length=len(name)):
                res = self._create(name)
                self.assertEqual(res.status_code, 201, res.data)
                self.assert_made_whole(res.data["project_id"], name)

    def test_a_name_over_the_limit_is_refused_and_nothing_is_made(self):
        before = self._counts()
        res = self._create(TOO_LONG)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("120", res.data["project_name"][0])
        # The create dialog shows `hint` alone.
        self.assertIn("120", res.data["hint"])
        self.assertEqual(self._counts(), before)

    def test_a_number_as_the_name_has_the_same_limit(self):
        before = self._counts()
        res = self._create(int("7" * 121))
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(self._counts(), before)
        res = self._create(2027)
        self.assertEqual(res.status_code, 201, res.data)
        self.assert_made_whole(res.data["project_id"], "2027")

    def test_the_limit_counts_the_trimmed_name(self):
        res = self._create(f"  {LONGEST}  ")
        self.assertEqual(res.status_code, 201, res.data)

    def test_a_rename_to_a_long_name(self):
        for rename in (self._rename, self._rename_from_the_chat):
            with self.subTest(route=rename.__name__):
                res = rename(LONGEST)
                self.assertEqual(res.status_code, 200, res.data)
                self.project.refresh_from_db()
                self.assertEqual(self.project.project_name, LONGEST)
                self.assertEqual(self._rename("Short").status_code, 200)

    def test_a_rename_over_the_limit_is_refused(self):
        was = self.project.project_name
        for rename in (self._rename, self._rename_from_the_chat):
            for name in (TOO_LONG, "n" * 300):
                with self.subTest(route=rename.__name__, length=len(name)):
                    res = rename(name)
                    self.assertEqual(res.status_code, 400, res.data)
                    self.project.refresh_from_db()
                    self.assertEqual(self.project.project_name, was)


class AgentProjectNameLengthTests(_Checks, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = create_project(team=self.team, owner=self.user, name="Website")

    def _run(self, **args):
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        return MANAGE_PROJECT.run(args, ctx)

    def test_the_agent_creates_and_renames_with_a_long_name(self):
        made = self._run(action="create", name=LONG)
        self.assert_made_whole(made["project_id"], LONG)
        renamed = self._run(action="update", project_id=made["project_id"], name=LONGEST)
        self.assertEqual(renamed["name"], LONGEST)

    def test_the_agent_is_told_the_limit(self):
        for args in (
            {"action": "create", "name": TOO_LONG},
            {"action": "update", "project_id": self.project.project_id, "name": TOO_LONG},
        ):
            with self.subTest(action=args["action"]), self.assertRaisesRegex(ToolError, "120"):
                self._run(**args)


class McpProjectNameLengthTests(_Checks, McpBase):
    def _tool(self, arguments):
        self._key(scope=SCOPE_WRITE)
        return self._result(self._call("manage_project", arguments))

    def test_a_long_name_creates_the_project(self):
        result = self._tool({"action": "create", "name": LONG})
        self.assertFalse(result.get("isError"), result)
        self.assert_made_whole(result["structuredContent"]["project_id"], LONG)

    def test_a_name_over_the_limit_is_a_tool_error(self):
        result = self._tool({"action": "create", "name": TOO_LONG})
        self.assertTrue(result.get("isError"), result)
        self.assertIn("120", result["content"][0]["text"])
