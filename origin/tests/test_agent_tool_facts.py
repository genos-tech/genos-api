"""Names, statuses and user ids in the assistant's tool results (MIP-3770, MIP-3835).

Three switches in `SEARCH_ENGINE`, each off by default:

  * `AGENT_FETCH_TASK_NAMES`: `fetch_task` carries `assignee_name`, `reporter_name` and each
    comment's `sender_name`;
  * `AGENT_SEARCH_TASK_STATUS`: a task hit of `search_knowledge_base` carries `status`;
  * `AGENT_TIMELINE_USER_IDS`: a named person of `get_timeline` carries `user_id`.

With a switch off the result is the same object it always was, and MCP never changes. A person or a
task the caller may not read gains nothing.
"""

from __future__ import annotations

from unittest import mock

from django.conf import settings

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine.agent.fence import unwrap
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.fetch_task import FETCH_TASK
from origin.search_engine.agent.tools.get_timeline import GET_TIMELINE_INAPP
from origin.search_engine.agent.tools.search_kb import SEARCH_KNOWLEDGE_BASE
from origin.tests.test_mcp_endpoint import McpBase, User

NAMES = "AGENT_FETCH_TASK_NAMES"
STATUS = "AGENT_SEARCH_TASK_STATUS"
USER_IDS = "AGENT_TIMELINE_USER_IDS"


def switch(key: str, on: bool):
    return mock.patch.dict(settings.SEARCH_ENGINE, {key: on})


class _Base(McpBase):
    def setUp(self):
        super().setUp()
        self.gone = User.objects.create_user(
            username="gone_person", email="gone@example.com", password="x"
        )
        TeamMembers.objects.create(team=self.team, attendee=self.gone, is_deleted=True)
        self.task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="Fix the export",
            status="WIP",
            assignee=self.user,
            reporter=self.gone,
        )
        for comment_id, sender in enumerate((self.user, self.gone), start=1):
            TaskComments.objects.create(
                task=self.task,
                comment_id=comment_id,
                sender=sender,
                comment_body=[
                    {"type": "paragraph", "content": [{"type": "text", "text": "Looked."}]}
                ],
            )

    def ctx(self, **more):
        return ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id), **more)


class FetchTaskNamesTests(_Base):
    def fetch(self, **more):
        return FETCH_TASK.run({"task_id": self.task.task_id}, self.ctx(**more))

    def test_the_default_is_off(self):
        self.assertFalse(settings.SEARCH_ENGINE[NAMES])

    def test_off_the_result_carries_no_name(self):
        with switch(NAMES, False):
            result = self.fetch()
        self.assertNotIn("assignee_name", result)
        self.assertNotIn("reporter_name", result)
        self.assertTrue(result["comments"])
        self.assertFalse(any("sender_name" in c for c in result["comments"]))

    def test_on_the_people_are_named_beside_their_ids(self):
        with switch(NAMES, True):
            result = self.fetch()
        self.assertEqual(unwrap(result["assignee_name"]), self.user.username)
        self.assertEqual(unwrap(result["comments"][0]["sender_name"]), self.user.username)

    def test_on_a_person_the_caller_may_not_see_stays_unnamed(self):
        with switch(NAMES, True):
            result = self.fetch()
        self.assertEqual(result["reporter_id"], str(self.gone.id))
        self.assertIsNone(result["reporter_name"])
        self.assertIsNone(result["comments"][1]["sender_name"])
        self.assertNotIn("gone_person", str(result))

    def test_mcp_is_unchanged(self):
        with switch(NAMES, False):
            off = self.fetch(surface="mcp")
        with switch(NAMES, True):
            self.assertEqual(self.fetch(surface="mcp"), off)


class SearchTaskStatusTests(_Base):
    def setUp(self):
        super().setUp()
        hidden = ProjectMaster.objects.create(
            team=self.team, owner=self.gone, project_name="Hidden", code="HID"
        )
        self.hidden = TaskMaster.objects.create(
            team=self.team, project=hidden, title="Not yours", status="Pending"
        )

    def search(self, **more):
        hits = [
            {"entity_type": "task", "entity_id": f"task:{t.task_id}", "task_id": str(t.task_id)}
            for t in (self.task, self.hidden)
        ]
        hits.append({"entity_type": "note", "entity_id": "note:1", "task_id": self.task.task_id})
        with mock.patch(
            "origin.search_engine.agent.tools.search_kb.search", return_value={"results": hits}
        ):
            return SEARCH_KNOWLEDGE_BASE.run({"query": "export"}, self.ctx(**more))["matches"]

    def test_the_default_is_off(self):
        self.assertFalse(settings.SEARCH_ENGINE[STATUS])

    def test_off_no_hit_carries_a_status(self):
        with switch(STATUS, False):
            self.assertFalse(any("status" in m for m in self.search()))

    def test_on_a_task_the_caller_may_read_carries_its_status(self):
        with switch(STATUS, True):
            readable, hidden, note = self.search()
        self.assertEqual(readable["status"], "WIP")
        self.assertNotIn("status", hidden)
        self.assertNotIn("status", note)

    def test_mcp_is_unchanged(self):
        with switch(STATUS, True):
            self.assertFalse(any("status" in m for m in self.search(surface="mcp")))


class TimelineUserIdTests(_Base):
    def people(self):
        result = GET_TIMELINE_INAPP.run(
            {"anchor_type": "task", "anchor_id": str(self.task.task_id)}, self.ctx()
        )
        return list(result["people"].values())

    def test_the_default_is_off(self):
        self.assertFalse(settings.SEARCH_ENGINE[USER_IDS])

    def test_off_no_person_carries_an_id(self):
        with switch(USER_IDS, False):
            people = self.people()
        self.assertTrue(people)
        self.assertFalse(any("user_id" in p for p in people))

    def test_on_a_named_person_carries_the_id_and_an_unnamed_one_does_not(self):
        with switch(USER_IDS, True):
            people = self.people()
        named = [p for p in people if p["name"] != "someone"]
        unnamed = [p for p in people if p["name"] == "someone"]
        self.assertEqual([p["user_id"] for p in named], [str(self.user.id)])
        self.assertTrue(unnamed)
        self.assertFalse(any("user_id" in p for p in unnamed))

    def test_the_service_keeps_mcp_unchanged(self):
        from origin.services import timeline  # noqa: PLC0415

        with switch(USER_IDS, True):
            result = timeline.timeline(self.ctx(surface="mcp"), "task", self.task.task_id)
        self.assertFalse(any("user_id" in p for p in result["people"].values()))
