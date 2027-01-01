"""MIP-4267: a person with only sample projects, or none, still gets a first record.

`list_projects` on MCP says so and names a personal note, which needs no project. Pinned: the
suggestion is there only then, it creates nothing, and the note an app writes after it is the first
record the first-steps page waits for.
"""

from __future__ import annotations

import json

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.list_projects import LIST_PROJECTS
from origin.services.starter_seeder import create_starter_workspace
from origin.tests.test_mcp_endpoint import McpBase, _mcp_enabled_everywhere
from origin.views.public.mcp import own_project

FIRST_STEPS = "/api/v2/agent/first-steps/"


@override_settings(SEARCH_ENGINE=_mcp_enabled_everywhere())
class OwnProjectMIP4267(McpBase):
    def _mcp(self, name, arguments):
        self._key()
        text, failed = self._tool_text(self._call(name, arguments))
        self.assertFalse(failed, text)
        return json.loads(text[text.index("{") :])

    def _suggestion(self, **args):
        found = self._mcp("list_projects", args).get("suggestions") or []
        self.assertLessEqual(len(found), 1)
        if not found:
            return None
        self.assertEqual(found[0]["kind"], own_project.KIND)
        return found[0]["message"]

    def _only_samples(self):
        """What a new person has: the seeder's projects and none of their own."""
        ProjectMembers.objects.filter(attendee=self.user).delete()
        ProjectMaster.objects.filter(team=self.team).update(is_deleted=True)
        create_starter_workspace(self.user, self.team)

    def test_a_project_of_their_own_and_nothing_is_said(self):
        self.assertIsNone(self._suggestion())

    def test_only_sample_projects_says_save_a_personal_note_and_create_nothing(self):
        self._only_samples()
        before = ProjectMaster.objects.count()
        message = self._suggestion()
        self.assertTrue(message.startswith(own_project.ONLY_SAMPLES), message)
        for phrase in ('`note_type` "personal"', "Do not create a project", "without asking"):
            self.assertIn(phrase, message)
        self.assertEqual(ProjectMaster.objects.count(), before)
        # The sample projects are still listed: a person who uses one may name it.
        self.assertTrue(self._mcp("list_projects", {})["projects"])

    def test_no_project_at_all_says_so_without_speaking_of_samples(self):
        ProjectMembers.objects.filter(attendee=self.user).delete()
        ProjectMaster.objects.filter(team=self.team).update(is_deleted=True)
        message = self._suggestion()
        self.assertTrue(message.startswith(own_project.NO_PROJECT), message)
        self.assertNotIn("sample", message)

    def test_one_project_of_their_own_beside_the_samples_ends_it(self):
        self._only_samples()
        mine = ProjectMaster.objects.create(
            team=self.team,
            project_name="My site",
            code="SITE",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=mine, attendee=self.user)
        self.assertIsNone(self._suggestion())

    def test_an_archived_project_of_their_own_is_not_one_to_file_in(self):
        self._only_samples()
        old = ProjectMaster.objects.create(
            team=self.team,
            project_name="Old site",
            code="OLD",
            owner=self.user,
            project_system_user=self.user,
            archived_at=timezone.now(),
        )
        ProjectMembers.objects.create(team=self.team, project=old, attendee=self.user)
        self.assertTrue(self._suggestion().startswith(own_project.ONLY_SAMPLES))

    def test_a_filter_that_matches_nothing_does_not_mean_they_have_none(self):
        self.assertIsNone(self._suggestion(name_filter="no such name"))

    def test_the_in_app_agent_sees_none_of_it(self):
        self._only_samples()
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        self.assertNotIn("suggestions", LIST_PROJECTS.run({}, ctx))

    def test_the_note_the_answer_names_becomes_the_first_record(self):
        self._only_samples()
        client = APIClient()
        client.force_authenticate(user=self.user)
        query = {"team_id": str(self.team.team_id)}
        self.assertIsNone(client.get(FIRST_STEPS, query).data["record"])

        self._mcp(
            "create_note",
            {
                "note_type": "personal",
                "title": "Plan: dark mode",
                "content_text": "1. Colour tokens. 2. A switch. 3. Check the contrast.",
            },
        )

        record = client.get(FIRST_STEPS, query).data["record"]
        self.assertEqual((record["kind"], record["title"]), ("note", "Plan: dark mode"))
        self.assertEqual(record["note"]["note_type"], 1)
        self.assertIn("Colour tokens", record["preview"])
