"""MIP-4187: `GET /api/v2/agent/first-steps/`, what the first steps of a new person wait for.

Records are written the way a real AI app writes them, through the MCP endpoint, so a change to how
a write is stamped is caught here. Pinned: nothing is answered that was not written by the asking
person's AI app in this team, and nothing they may not open.
"""

from __future__ import annotations

import json

from django.db import connection as db_connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from oauth2_provider.models import get_application_model
from rest_framework.test import APIClient

from origin.models.common.api_key_models import ApiKey
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services.first_steps import PREVIEW_CHARS, preview
from origin.tests.test_mcp_endpoint import McpBase, _mcp_enabled_everywhere

Application = get_application_model()
URL = "/api/v2/agent/first-steps/"


@override_settings(SEARCH_ENGINE=_mcp_enabled_everywhere())
class FirstStepsMIP4187(McpBase):
    def _get(self, user=None, team=None):
        client = APIClient()
        client.force_authenticate(user=user or self.user)
        return client.get(URL, {"team_id": str((team or self.team).team_id)})

    def _record(self, **kw):
        res = self._get(**kw)
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["record"]

    def _mcp(self, name, arguments, user=None):
        self._key(user=user)
        text, failed = self._tool_text(self._call(name, arguments))
        self.assertFalse(failed, text)
        # A line for a person, then the data.
        return json.loads(text[text.index("{") :])

    def _connect(self, *, user=None, team=None, client_id="one", uri=None, **fields):
        app = Application.objects.create(
            client_id=client_id,
            name="An app",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=uri or "https://claude.ai/api/mcp/auth_callback",
        )
        team = team or self.team
        return McpConnection.objects.create(
            user=user or self.user,
            application=app,
            default_team=team,
            team_ids=[str(team.team_id)],
            scope="write",
            **fields,
        )

    # ---- connected --------------------------------------------------------------------------

    def test_a_new_person_has_neither(self):
        # The project's own task was typed by the person: it is not a record.
        self.assertEqual(self._get().data, {"connected": False, "app": None, "record": None})

    def test_a_live_connection_to_this_team_is_connected(self):
        self._connect()
        data = self._get().data
        self.assertTrue(data["connected"])
        self.assertEqual(data["app"], "claude")

    def test_another_app_is_connected_without_a_name(self):
        self._connect(uri="https://example.com/callback")
        self.assertEqual(self._get().data["app"], None)
        self.assertTrue(self._get().data["connected"])

    def test_ended_paused_other_team_or_other_person_is_not_connected(self):
        other = TeamMaster.objects.create(
            team_name="Elsewhere", team_email="else@example.com", owner=self.user
        )
        self._connect(client_id="a", revoked_at=timezone.now())
        self._connect(client_id="b", suspended_at=timezone.now())
        self._connect(client_id="c", team=other)
        self._connect(client_id="d", user=self.user2)
        self.assertFalse(self._get().data["connected"])

    def test_cursor_and_windsurf_are_connected_and_record_without_a_name(self):
        # Marked elsewhere, but these steps name only what the web app knows.
        self._connect(uri="https://www.cursor.com/agents/mcp/oauth/callback")
        self.assertEqual(self._get().data, {"connected": True, "app": None, "record": None})
        for name, title in (("Cursor", "By Cursor"), ("Windsurf", "By Windsurf")):
            TaskMaster.objects.filter(title__startswith="By ").delete()
            self._key()
            ApiKey.objects.filter(name="mcp").update(name=name)
            res = self._call("create_task", {"project_id": self.project.project_id, "title": title})
            self.assertFalse(self._tool_text(res)[1])
            record = self._record()
            self.assertEqual((record["title"], record["app"]), (title, None))

    # ---- the record -------------------------------------------------------------------------

    def test_a_task_the_app_created_is_the_record_with_its_sub_tasks_as_steps(self):
        head = self._mcp(
            "create_task", {"project_id": self.project.project_id, "title": "Plan the launch"}
        )
        first = self._mcp(
            "create_task",
            {
                "project_id": self.project.project_id,
                "title": "Look at what is there",
                "parent_task_id": str(head["task_id"]),
            },
        )
        self._mcp(
            "create_task",
            {
                "project_id": self.project.project_id,
                "title": "Decide what comes first",
                "parent_task_id": str(head["task_id"]),
            },
        )
        TaskMaster.objects.filter(task_id=first["task_id"]).update(status="Closed")

        record = self._record()
        self.assertEqual(record["kind"], "task")
        self.assertEqual(record["title"], "Plan the launch")
        self.assertEqual(
            record["task"], {"task_id": head["task_id"], "project_id": self.project.project_id}
        )
        self.assertTrue(record["display_id"].startswith("WRD-"), record["display_id"])
        self.assertEqual(
            record["steps"],
            [
                {"title": "Look at what is there", "done": True},
                {"title": "Decide what comes first", "done": False},
            ],
        )
        self.assertEqual(record["counts"], {"tasks": 1, "steps": 2, "notes": 0, "decisions": 0})

    def test_a_plan_shows_the_milestone_with_its_tasks(self):
        self._mcp(
            "create_task_plan",
            {
                "project_id": self.project.project_id,
                "milestone": {"title": "Newsletter", "start_date": "2027-03-01"},
                "tasks": [{"ref": "a", "title": "Pick a tool"}, {"ref": "b", "title": "Write it"}],
            },
        )
        record = self._record()
        self.assertEqual(record["title"], "Newsletter")
        self.assertEqual([s["title"] for s in record["steps"]], ["Pick a tool", "Write it"])
        self.assertEqual(record["counts"]["tasks"], 1)

    def test_check_list_lines_are_the_steps_of_a_task_with_no_sub_tasks(self):
        self._mcp(
            "create_task",
            {
                "project_id": self.project.project_id,
                "title": "Trip",
                "content_text": "Intro\n\n- [x] Book the hotel\n- [ ] Send the dates",
            },
        )
        self.assertEqual(
            self._record()["steps"],
            [
                {"title": "Book the hotel", "done": True},
                {"title": "Send the dates", "done": False},
            ],
        )

    def test_a_note_is_the_record_while_there_is_no_task(self):
        self._mcp(
            "create_note",
            {"note_type": "personal", "title": "Why apps fail", "content_text": "They are slow."},
        )
        record = self._record()
        self.assertEqual(record["kind"], "note")
        self.assertEqual(record["title"], "Why apps fail")
        self.assertEqual(record["preview"], "They are slow.")
        note = PersonalNoteMaster.objects.get(title="Why apps fail")
        self.assertEqual(
            record["note"], {"note_type": 1, "note_id": note.note_id, "team_folder": False}
        )
        self.assertEqual(record["counts"], {"tasks": 0, "steps": 0, "notes": 1, "decisions": 0})

    def test_a_long_note_is_previewed_to_a_whole_word(self):
        self._mcp(
            "create_note",
            {"note_type": "personal", "title": "Plan", "content_text": "colours " * 60},
        )
        shown = self._record()["preview"]
        self.assertTrue(shown.endswith("colours…"), shown)
        self.assertLessEqual(len(shown), PREVIEW_CHARS)

    def test_a_skills_own_text_is_not_a_record(self):
        self._mcp(
            "create_note",
            {"note_type": "personal", "title": "My skill", "content_text": "Do this."},
        )
        folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user,
            name="skills",
            scope=PersonalNoteFolder.SCOPE_SKILL,
        )
        PersonalNoteMaster.objects.filter(title="My skill").update(folder_id=folder.folder_id)
        self.assertIsNone(self._record())

    def test_a_project_note_says_where_it_is(self):
        self._mcp(
            "create_note",
            {
                "note_type": "task",
                "project_id": self.project.project_id,
                "task_id": str(self.task.task_id),
                "title": "Findings",
                "content_text": "x",
            },
        )
        where = self._record()["note"]
        self.assertEqual(where["note_type"], 2)
        self.assertEqual(
            (where["project_id"], str(where["task_id"])),
            (self.project.project_id, str(self.task.task_id)),
        )

    def test_a_task_comes_before_an_earlier_note_and_decisions_are_counted(self):
        self._mcp(
            "create_note",
            {"note_type": "personal", "title": "Decision: ship Friday", "content_text": "Why."},
        )
        self._mcp("create_task", {"project_id": self.project.project_id, "title": "Ship"})
        record = self._record()
        self.assertEqual((record["kind"], record["title"]), ("task", "Ship"))
        self.assertEqual(record["counts"], {"tasks": 1, "steps": 0, "notes": 0, "decisions": 1})

    def test_the_app_is_named_from_how_the_write_came(self):
        self._key()
        res = self._call(
            "create_task",
            {"project_id": self.project.project_id, "title": "By Claude Code"},
            headers={"User-Agent": "claude-code/2.1.201"},
        )
        self.assertFalse(self._tool_text(res)[1])
        self.assertEqual(self._record()["app"], "claude")

    # ---- whose ------------------------------------------------------------------------------

    def test_another_persons_record_is_not_mine(self):
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)
        self._mcp(
            "create_task",
            {"project_id": self.project.project_id, "title": "Theirs"},
            user=self.user2,
        )
        self._mcp(
            "create_note",
            {"note_type": "personal", "title": "Their note", "content_text": "x"},
            user=self.user2,
        )
        self.assertIsNone(self._record())
        self.assertEqual(self._record(user=self.user2)["title"], "Theirs")

    def test_a_task_of_a_project_i_left_or_deleted_is_not_shown(self):
        made = self._mcp(
            "create_task", {"project_id": self.project.project_id, "title": "Mine once"}
        )
        TaskMaster.objects.filter(task_id=made["task_id"]).update(is_deleted=True)
        self.assertIsNone(self._record())

    def test_outside_the_team_is_404_and_a_bad_id_is_400(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).delete()
        self.assertEqual(self._get(user=self.user2).status_code, 404)
        client = APIClient()
        client.force_authenticate(user=self.user)
        self.assertEqual(client.get(URL).status_code, 400)
        self.assertEqual(client.get(URL, {"team_id": "nope"}).status_code, 400)
        self.assertEqual(APIClient().get(URL, {"team_id": str(self.team.team_id)}).status_code, 401)

    def test_waiting_costs_a_handful_of_queries(self):
        self._connect()
        client = APIClient()
        client.force_authenticate(user=self.user)
        with CaptureQueriesContext(db_connection) as queries:
            client.get(URL, {"team_id": str(self.team.team_id)})
        self.assertLessEqual(len(queries), 12, [q["sql"][:80] for q in queries])


class PreviewCutTests(SimpleTestCase):
    """MIP-4308: the cut ends at a whole word and says that more follows."""

    def test_a_short_text_is_shown_whole(self):
        for text in ("", "They are slow.", "a" * PREVIEW_CHARS):
            with self.subTest(length=len(text)):
                self.assertEqual(preview(text), text)

    def test_the_word_that_does_not_fit_is_left_out(self):
        text = "word " * 55 + "colourful, and more after it"
        self.assertEqual(preview(text), ("word " * 55).rstrip() + "…")

    def test_a_word_that_ends_at_the_limit_is_kept(self):
        head = "x" * (PREVIEW_CHARS - 10) + " eight888"
        self.assertEqual(preview(head + " and more"), head + "…")

    def test_text_without_spaces_is_cut_at_a_character(self):
        for text in ("設定を確認する。" * 60, "see " + "a" * 400):
            with self.subTest(text=text[:10]):
                self.assertEqual(preview(text), text[: PREVIEW_CHARS - 1] + "…")
